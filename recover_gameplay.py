"""Recover metadata-backed automatic accessors and scalar or string field defaults.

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
from metadata_extract import DEFAULT_DATA, EXCLUDED, SENSITIVE, Metadata, decode
from recover_models import identifier
from snapshot import sha
from unity_code import GAME

# Preserve the old domain and naming convention as filters on the expanded CSV.
DOMAIN = re.compile(r'Battle|Chara|Command|StatusAilment|LeaderSkill|Party|Deck|Enemy|'
                    r'Equipment|Innocent|Weapon|Mastery|Rebirth|Gacha|Stage|Raid|Tower|'
                    r'Story|ItemWorld|Skill|Ability|Evility|Alchemy|Expedition|Dungeon|Mission')
IGNORE = re.compile(r'Debug|Account|Network|Request|Response|Connection|SDK|HTTP|WWWKit|'
                    r'Symmetric|Speck|AES|Credential|InitVector', re.I)
# These are integer state IDs, despite the words "Connection" and "Request".
STATE_IDS = {('TutorialSelectCharacter.TutorialSelectCharacterState', 'kConnection'),
             ('BattleResult.BattleResultState', 'kFriendRequestExec')}
SCALARS = {'System.Boolean': 'bool', 'System.Int32': 'int', 'System.Int64': 'long',
           'System.UInt64': 'ulong', 'System.UInt32': 'uint', 'System.Single': 'float',
           'System.Double': 'double', 'System.String': 'string', 'System.Byte': 'byte',
           'System.Int16': 'short', 'System.UInt16': 'ushort', 'System.SByte': 'sbyte',
           'System.Char': 'char'}
FIXED = {'System.Single': '<f', 'System.Double': '<d', 'System.Boolean': '<?',
         'System.Char': '<H', 'System.Byte': '<B', 'System.SByte': '<b',
         'System.Int16': '<h', 'System.UInt16': '<H', 'System.Int64': '<q', 'System.UInt64': '<Q'}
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
    if (private_string(name) or not backing or backing[2] not in generated or not 0 <= g < t[16] or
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
    if backing[1] != methods[0][2]:
        return None
    if len(methods) == 2:
        setter = methods[1]
        param, = meta.span(meta.params, setter[4], 1)
        if meta.resolve(setter[2]) != 'System.Void' or param[2] != methods[0][2]:
            return None
    kind = meta.resolve(methods[0][2])
    if not kind or kind == 'System.Void' or private_string(kind):
        return None
    return dict(owner=meta.names[owner], type_id=owner, property=name, type=kind,
                property_token=token, field_token=backing[2], getter=methods[0][6],
                setter=methods[1][6] if len(methods) == 2 else None,
                representation=SCALARS.get(kind, 'opaque'))


def decode_default(buf, pos, end, kind):
    """Decode exactly one v31 record. Char values retain their UTF-16 code unit."""
    if not 0 <= pos < end <= len(buf):
        raise ValueError('Invalid default data range')
    if kind in FIXED:
        fmt = FIXED[kind]
        if end - pos != struct.calcsize(fmt) or (kind == 'System.Boolean' and buf[pos] > 1):
            raise ValueError('Invalid fixed-size default')
        return struct.unpack_from(fmt, buf, pos)[0]

    # v31 uses a compressed *signed* Int32 byte count before string data.
    # Check the prefix width before decode() can read into the next record.
    first = buf[pos]
    if first < 0x80 or first >= 0xfe:
        width = 1
    elif first < 0xc0:
        width = 2
    elif first < 0xe0:
        width = 4
    elif first == 0xf0:
        width = 5
    else:
        raise ValueError('Invalid compressed default prefix')
    start = pos + width
    if start > end:
        raise ValueError('Truncated compressed default')
    if kind == 'System.String':
        length = decode(buf, pos, 'System.Int32')
        if length < 0 or length != end - start:
            raise ValueError('Invalid string default length')
        return bytes(buf[start:end]).decode('utf-8')
    if kind not in ('System.Int32', 'System.UInt32') or start != end:
        raise ValueError('Invalid compressed integer default')
    return decode(buf, pos, kind)


def private_string(text):
    if EXCLUDED.search(text) or IGNORE.search(text):
        return True
    # Do not turn a partial match across two components into a sensitive
    # word (e.g. LogInfo, ChallengedPoint). Keep Login and LogIn intact.
    for match in SENSITIVE.finditer(text):
        word = match.group()
        if word.lower() in ('login', 'dpoint', 'rsa') and re.search('[a-z][A-Z]', word):
            if ((match.start() and word[0].islower() and text[match.start()-1].islower())
                    or (match.end() < len(text) and text[match.end()].islower())):
                continue
        return True
    return False


def field_types(meta):
    # v31 attribute variants have distinct field indices. Infer a group only
    # along an uninterrupted run of field indices following a byval or return
    # index. A new byval or return (even an opaque one) always ends that run.
    anchors = set(meta.byval) | {m[2] for m in meta.methods if m[2] >= 0}
    result = {index: index for index in anchors}
    for index in sorted({f[1] for f in meta.fields} - anchors):
        if index - 1 in result:
            result[index] = result[index - 1]
    return result


def extract(meta):
    generated = generated_tokens(meta)
    defaults = {}
    for i, k, p in meta.records(7, '<iii'):
        if i in defaults:
            raise ValueError(f'Duplicate field default index {i}')
        defaults[i] = meta.resolve(k), p
    canonical = field_types(meta)
    buf = meta.section(8)
    # Parameter and field defaults share section 8. Bound each by the next
    # distinct offset, including records from other images and excluded types.
    offsets = {p for _, p in defaults.values() if p >= 0}
    offsets.update(p for _, _, p in meta.records(6, '<iii') if p >= 0)
    starts = sorted(offsets | {len(buf)})
    ends = dict(zip(starts, starts[1:]))
    props, literals = [], []
    for i in meta.game:
        t, owner = meta.types[i], meta.names[i]
        if private_string(owner) or t[24] & 2:
            continue
        in_domain = bool(DOMAIN.search(owner))
        fields = {}
        for idx, f in enumerate(meta.span(meta.fields, t[8], t[18]), t[8]):
            name = meta.string(f[0])
            fields[name] = (f[0], canonical.get(f[1], f[1]), f[2])
            if idx not in defaults:
                continue
            kind, pos = defaults[idx]
            if kind not in SCALARS or pos == -1:  # null/no data is not an empty string
                continue
            if pos not in ends or pos >= len(buf):
                raise ValueError('Invalid field default offset')
            # Compiler-generated RVA blobs can carry integer type indices but
            # contain raw array initializers, not serialized scalar constants.
            if owner == '<PrivateImplementationDetails>':
                continue
            if private_string(name) and not (kind == 'System.Int32' and (owner, name) in STATE_IDS):
                continue
            value = decode_default(buf, pos, ends[pos], kind)
            if kind == 'System.String' and private_string(value):
                continue
            literals.append(dict(owner=owner, field=name, type=kind, value=value,
                                 field_token=f[2], data_offset=pos, in_domain=in_domain,
                                 is_k_const=bool(re.fullmatch(r'k[A-Z]\w*', name))))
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
        # Flatten nested/generic names. The type index disambiguates identical
        # names after sanitizing, and the prefix also permits leading digits.
        owner = 'Owner_' + re.sub('[^a-zA-Z0-9_]', '_', group[0]['owner']) + f'_{i}'
        names = {p['property'] for p in group}
        while owner in names:
            owner = '_' + owner
        generic = {}
        for p in group:
            if p['representation'] == 'opaque' and p['type'] not in generic:
                arg = 'T' + str(len(generic))
                while arg in names:
                    arg = '_' + arg
                generic[p['type']] = arg
        args = '<' + ', '.join(generic.values()) + '>' if generic else ''
        reserved = names | {owner} | set(generic.values())
        yield f'\npublic sealed class {owner}{args}\n{{'
        for p in group:
            key = identifier(p['property'])
            slot = 'slot_' + p['property']
            while slot in reserved:
                slot = '_' + slot
            reserved.add(slot)
            cs = generic.get(p['type'], p['representation'])
            setter = f"set => {slot} = value;" if p['setter'] is not None else ''
            kind = p['type'].replace('\r', '').replace('\n', '')
            yield f"    // {kind} | field {p['field_token']} | get {p['getter']} | set {p['setter']}"
            yield f'    public {cs} {slot};'
            yield f'    public {cs} {key} {{ get => {slot}; {setter} }}'
        yield '}'


def build():
    data = (DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat').read_bytes()
    if sha(data) != json.loads((OUT / 'code.json').read_text())['dmm_metadata_sha256']:
        raise ValueError('Metadata has changed')
    props, constants = extract(Metadata(data))
    methods = [token for p in props for token in (p['getter'], p['setter']) if token is not None]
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
        # recovery_progress consumes all non-string scalars, including Boolean
        # and Char code units. The old k[A-Z] scan did not support Char.
        numeric = [c for c in constants if c['type'] != 'System.String']
        domain = [c for c in numeric if c['in_domain']]
        stats = dict(metadata=sha(data), assembly=sha(dll.read_bytes()), owners=len({p['owner'] for p in props}),
                     types_covered=len({p['type_id'] for p in props}),
                     properties=len(props), methods=len(methods), numeric_defaults=len(numeric),
                     all_defaults=len(constants), string_defaults=len(constants) - len(numeric),
                     domain_numeric_defaults=len(domain),
                     domain_k_numeric_defaults=sum(c['is_k_const'] for c in domain),
                     legacy_numeric_defaults=sum(c['is_k_const'] and c['type'] != 'System.Char'
                                                 for c in domain),
                     scalar_methods=sum(1 + (p['setter'] is not None) for p in props
                                        if p['representation'] != 'opaque'),
                     per_class=dict(Counter(p['owner'] for p in props)))
        (base / 'verified.json').write_text(json.dumps(stats, indent=2))
        for f in [*base.glob('*.cs'), *base.glob('*.csv'), base / 'Gameplay.csproj',
                  build_dir / 'Gameplay.runtimeconfig.json', dll, base / 'verified.json']:
            f.replace(out / f.name)
        print({k: v for k, v in stats.items() if k != 'per_class'})


if __name__ == '__main__':
    build()
