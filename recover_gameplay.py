"""Recover metadata-backed automatic gameplay accessors and numeric literal defaults.

Output is an isolated behavioural reconstruction. No native instructions are read.
"""
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile

from asset_index import DEST
from compare_dmm import OUT, write_csv
from metadata_extract import DEFAULT_DATA, EXCLUDED, Metadata, decode
from recover_models import identifier
from snapshot import sha
from unity_code import GAME

# Scope by domain so UI frameworks, account and third-party code stay outside the export.
DOMAIN = re.compile(r'Battle|Chara|Command|StatusAilment|LeaderSkill|Party|Deck|Enemy|'
                    r'Equipment|Innocent|Weapon|Mastery|Rebirth|Gacha|Stage|Raid|Tower|'
                    r'Story|ItemWorld|Skill|Ability|Evility|Alchemy|Expedition|Dungeon|Mission')
IGNORE = re.compile(r'Payment|Secret|Token|Login|Purchase|Billing|Auth|Account|Cipher|Debug|'
                    r'Cookie|Guard|Password|Network|Receipt|Crypto|Request|Response|Connection')
SCALARS = {'System.Boolean': 'bool', 'System.Int32': 'int', 'System.Int64': 'long',
           'System.UInt64': 'ulong', 'System.UInt32': 'uint', 'System.Single': 'float',
           'System.Double': 'double', 'System.String': 'string', 'System.Byte': 'byte',
           'System.Int16': 'short', 'System.UInt16': 'ushort', 'System.SByte': 'sbyte'}
GENERATED = 'System.Runtime.CompilerServices.CompilerGeneratedAttribute'


def generated_tokens(meta):
    image, = (r for r in meta.images if meta.string(r[0]) == GAME + '.dll')
    ctor, = (idx for idx, m in enumerate(meta.methods)
             if meta.names[m[1]] == GENERATED and meta.string(m[0]) == '.ctor' and m[-1] == 0)
    # IL2CPP v31 attribute ranges are image-local. Accept only the complete encoding
    # of one parameterless CompilerGenerated attribute with no fields or properties.
    marker = struct.pack('<BI3x', 1, ctor)
    ranges = meta.records(25, '<II')
    raw = meta.section(24)
    result = set()
    for i in range(image[8], image[8] + image[9]):
        token, off = ranges[i]
        end = ranges[i+1][1] if i+1 < len(ranges) else len(raw)
        if not 0 <= off <= end <= len(raw):
            raise ValueError('Invalid attribute range')
        if raw[off:end] == marker:
            result.add(token)
    return result


def accessor(meta, owner, prop, fields, generated):
    name_idx, g, s, _, token = prop
    name = meta.string(name_idx)
    backing = fields.get('<' + name + '>k__BackingField')
    t = meta.types[owner]
    if (not backing or backing[2] not in generated or not 0 <= g < t[16] or
            not -1 <= s < t[16] or not re.fullmatch('[a-zA-Z_][a-zA-Z_0-9]*', name)):
        return None
    methods = []
    for offset, prefix, argc in [(g, 'get_', 0), (s, 'set_', 1)]:
        if offset < 0:
            continue
        m = meta.methods[t[9]+offset]
        if (m[1] != owner or m[6] not in generated or meta.string(m[0]) != prefix + name
                or m[-1] != argc or not m[7] & 0x800 or m[7] & (0x10 | 0x400)):
            return None  # Skip static, abstract and non-special methods.
        methods.append(m)
    if len(methods) == 2:
        setter = methods[1]
        param, = meta.span(meta.params, setter[4], 1)
        if meta.resolve(setter[2]) != 'System.Void' or param[2] != methods[0][2]:
            return None
    kind = meta.resolve(methods[0][2])
    if not kind or kind == 'System.Void':
        return None
    return dict(owner=meta.names[owner], type_id=owner, property=name, type=kind,
                property_token=token, field_token=backing[2], getter=methods[0][6],
                setter=methods[1][6] if len(methods) == 2 else None,
                representation=SCALARS.get(kind, 'opaque'))


def extract(meta):
    generated = generated_tokens(meta)
    defaults = {i: (meta.resolve(k), p) for i, k, p in meta.records(7, '<iii') if p >= 0}
    buf = meta.section(8)
    props, literals = [], []
    for i in meta.game:
        t, owner = meta.types[i], meta.names[i]
        if (not DOMAIN.search(owner) or EXCLUDED.search(owner) or IGNORE.search(owner)
                or t[24] & 2 or '<' in owner):
            continue
        fields = {}
        for idx, f in enumerate(meta.span(meta.fields, t[8], t[18]), t[8]):
            name = meta.string(f[0])
            fields[name] = f
            if idx not in defaults or not re.fullmatch(r'k[A-Z]\w*', name):
                continue
            kind, pos = defaults[idx]
            if kind not in SCALARS or kind == 'System.String':
                continue
            fmt = {'System.Single': '<f', 'System.Double': '<d', 'System.Boolean': '<?'}.get(kind)
            value = struct.unpack_from(fmt, buf, pos)[0] if fmt else decode(buf, pos, kind)
            literals.append(dict(owner=owner, field=name, type=kind, value=value,
                                 field_token=f[2], data_offset=pos))
        for prop in meta.span(meta.props, t[11], t[17]):
            row = accessor(meta, i, prop, fields, generated)
            if row:
                props.append(row)
    return props, literals


def source(rows):
    by_class = defaultdict(list)
    for row in rows:
        by_class[row['type_id']].append(row)
    yield '// Isolated state transfer only. Original visibility and dependencies are not reproduced.'
    yield '// Opaque types use generic slots. Storage is exposed for independent verification.'
    yield 'namespace Recovered.Gameplay;'
    for i, group in by_class.items():
        owner = re.sub('[^a-zA-Z0-9_]', '_', group[0]['owner'])
        generic = {}
        for p in group:
            if p['representation'] == 'opaque':
                generic.setdefault(p['type'], 'T' + str(len(generic)))
        args = '<' + ', '.join(generic.values()) + '>' if generic else ''
        yield f'\npublic sealed class {owner}_{i}{args}\n{{'
        for p in group:
            key = identifier(p['property'])
            slot = 'slot_' + p['property']
            cs = generic.get(p['type'], p['representation'])
            setter = f"set => {slot} = value;" if p['setter'] else ''
            yield f"    // {p['type']} | field {p['field_token']} | get {p['getter']} | set {p['setter']}"
            yield f'    public {cs} {slot};'
            yield f'    public {cs} {key} {{ get => {slot}; {setter} }}'
        yield '}'


def build():
    data = (DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat').read_bytes()
    if sha(data) != json.loads((OUT / 'code.json').read_text())['dmm_metadata_sha256']:
        raise ValueError('Metadata has changed')
    props, constants = extract(Metadata(data))
    methods = [token for p in props for token in (p['getter'], p['setter']) if token]
    if not methods or len(set(methods)) != len(methods):
        raise ValueError('Missing or duplicate method tokens')
    templates = Path(__file__).with_name('recovery_templates')
    out = DEST / 'gameplay'
    out.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=DEST) as tmp:
        base = Path(tmp)
        (base / 'Gameplay.csproj').write_bytes((templates / 'Recovery.csproj.in').read_bytes())
        (base / 'Check.cs').write_bytes((templates / 'CheckAccessors.cs.in').read_bytes())
        (base / 'Accessors.cs').write_text('\n'.join(source(props)) + '\n', encoding='utf-8')
        env = dict(os.environ, DOTNET_NOLOGO='1', DOTNET_CLI_TELEMETRY_OPTOUT='1')
        subprocess.run(['dotnet', 'build', 'Gameplay.csproj', '-c', 'Release', '--nologo',
                        '-p:RestoreSources=' + str(base.resolve())], check=True, cwd=base, env=env)
        build_dir = base / 'bin/Release/net6.0'
        dll = build_dir / 'Gameplay.dll'
        subprocess.run(['dotnet', str(dll.resolve()), str(len(methods)), str(len(props))],
                       check=True, cwd=base, env=env)
        write_csv(base / 'accessors.csv', props)
        write_csv(base / 'constants.csv', constants)
        stats = dict(metadata=sha(data), assembly=sha(dll.read_bytes()), owners=len({p['owner'] for p in props}),
                     properties=len(props), methods=len(methods), numeric_defaults=len(constants),
                     scalar_methods=sum(1 + bool(p['setter']) for p in props if p['representation'] != 'opaque'),
                     per_class=dict(Counter(p['owner'] for p in props)))
        (base / 'verified.json').write_text(json.dumps(stats, indent=2))
        for f in [*base.glob('*.cs'), *base.glob('*.csv'), base / 'Gameplay.csproj',
                  build_dir / 'Gameplay.runtimeconfig.json', dll, base / 'verified.json']:
            f.replace(out / f.name)
        print({k: v for k, v in stats.items() if k != 'per_class'})


if __name__ == '__main__':
    build()
