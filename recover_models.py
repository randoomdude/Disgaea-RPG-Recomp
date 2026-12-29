"""Generate and test C# storage models from local Unity serialization layouts."""
from collections import defaultdict
import csv
import gc
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile

import UnityPy

from asset_index import DEST, ROOT
from compare_dmm import OUT
from metadata_extract import DEFAULT_DATA, Metadata
from snapshot import sha

SCALARS = {
    'int': ('int', 'Int32'), 'unsigned int': ('uint', 'UInt32'),
    'UInt64': ('ulong', 'UInt64'), 'SInt64': ('long', 'Int64'),
    'float': ('float', 'Single'), 'UInt8': ('byte', 'Byte'), 'string': ('string', 'Text')
}
ENUM_TYPES = {'Int32': 'int', 'Int64': 'long', 'Byte': 'byte', 'UInt16': 'ushort', 'UInt32': 'uint'}


def identifier(s):
    if not re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]*', s):
        raise ValueError(f'Invalid identifier {s!r}')
    return '@' + s


def describe(node, models):
    kind = node.m_Type
    if kind in SCALARS:
        typ, suffix = SCALARS[kind]
        if kind == 'UInt8' and node.m_MetaFlag & 0x4000:
            suffix = 'AlignedByte'
        return typ, 'r.Read' + suffix + '()', 'w.Write' + suffix + '(VALUE);'
    if len(node.m_Children) == 1 and node.m_Children[0].m_Type == 'Array':
        typ, read, write = describe(node.m_Children[0].m_Children[-1], models)
        return (typ + '[]', f'r.Many(() => {read})',
                'w.Many(VALUE, item => ' + write.replace('VALUE', 'item')[:-1] + ');')
    if not node.m_Children:
        raise ValueError(f'Unsupported type {kind}')
    typ = identifier(kind)
    fields = [(identifier(c.m_Name), *describe(c, models)) for c in node.m_Children]
    if models.setdefault(typ, fields) != fields:
        raise ValueError(f'Conflicting layouts for {typ}')
    return typ, typ + '.Read(r)', 'VALUE.Write(w);'


def class_source(typ, fields):
    lines = [f'public sealed class {typ}', '{']
    for name, cs, _, _ in fields:
        lines.append(f'    public {cs} {name};')
    lines.extend(['', f'    internal static {typ} Read(Input r) => new {typ}', '    {'])
    for name, _, read, _ in fields:
        lines.append(f'        {name} = {read},')
    lines.extend(['    };', '', '    internal void Write(Output w)', '    {'])
    for name, _, _, write in fields:
        lines.append('        ' + write.replace('VALUE', 'this.' + name))
    return '\n'.join(lines + ['    }', '}', ''])


def enum_source(meta):
    rows = defaultdict(list)
    for row in meta.enum_rows():
        rows[row['type_id']].append(row)
    for idx in meta.game:
        t = meta.types[idx]
        if not t[24] & 2:
            continue
        name = re.sub('[^A-Za-z0-9_]', '_', meta.names[idx])
        kind = ENUM_TYPES[meta.resolve(t[5]).split('.')[-1]]
        yield f'public enum E{idx}_{name} : {kind}\n{{'
        for r in rows[idx]:
            yield f"    {identifier(r['member_name'])} = {r['value']},"
        yield '}\n'


def payload(data):
    # GameObject pointer, aligned enabled byte, script pointer and padded UTF-8 name.
    length, = struct.unpack_from('<I', data, 28)
    offset = (32 + length + 3) & ~3
    if offset + 4 > len(data):
        raise ValueError('Missing DataList')
    return data[offset:]


def generate(base):
    raw = (DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat').read_bytes()
    code = json.loads((OUT / 'code.json').read_text())
    if sha(raw) != code['dmm_metadata_sha256']:
        raise ValueError('Metadata changed, refresh the platform comparison first')
    meta = Metadata(raw)
    enums = list(enum_source(meta))
    template = Path(__file__).with_name('recovery_templates')
    (base / 'Enums.cs').write_text('namespace Recovered;\n' + '\n'.join(enums))
    models, cases, checks = {}, [], []
    with (OUT / 'tables.csv').open(encoding='utf-8-sig') as f:
        hashes = {r['bundle']: r['dmm_sha256'] for r in csv.DictReader(f)}
    with (OUT / 'extracted/models_resolved.csv').open(encoding='utf-8-sig') as f:
        catalog = list(csv.DictReader(f))
    for row in catalog:
        name = row['bundle']
        if not re.fullmatch(r'masters/[a-zA-Z0-9_. -]+', name) or '..' in name:
            raise ValueError(name)
        data = (ROOT / name).read_bytes()
        if sha(data) != hashes[name]:
            raise ValueError(f'Bundle changed: {name}')
        env = UnityPy.load(data)
        obj, = (o for o in env.objects if o.type.name == 'MonoBehaviour')
        fields = obj.serialized_type.node.m_Children[4:]
        if not fields and row['status'] == 'no_datalist':
            continue
        field, = fields
        if field.m_Name != 'DataList':
            raise ValueError(name)
        typ, read, write = describe(field, models)
        if typ != identifier(row['model']) + '[]':
            raise ValueError(name)
        index = len(cases)
        buffer = payload(obj.get_raw_data())
        (base / f'{index}.bin').write_bytes(buffer)
        count = int(row['row_count'])
        checks.append(dict(bundle=name, model=row['model'], rows=count, bytes=len(buffer)))
        cases.append(f'        Check({index}, {count}, (r, w) => {{ var rows = {read}; '
                     + write.replace('VALUE', 'rows') + ' return rows.Length; });')
        if index % 20 == 0:
            gc.collect()
    header = '// Recovered storage layouts. Reader/writer implementations are new.\nnamespace Recovered;\n\n'
    (base / 'Models.cs').write_text(header + '\n'.join(class_source(k, v) for k, v in sorted(models.items())))
    source = (template / 'RoundTrip.cs.in').read_text().replace('// CASES', '\n'.join(cases))
    (base / 'RoundTrip.cs').write_text(source)
    (base / 'Recovery.csproj').write_text((template / 'Recovery.csproj.in').read_text())
    return dict(metadata=sha(raw), classes=len(models), enums=sum(e.startswith('public enum') for e in enums),
                checked=len(checks), rows=sum(c['rows'] for c in checks), bytes=sum(c['bytes'] for c in checks),
                tables=checks)


def main():
    DEST.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=DEST) as tmp:
        base = Path(tmp)
        results = generate(base)
        env = dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1')
        subprocess.run(['dotnet', 'build', 'Recovery.csproj', '-c', 'Release', '--nologo',
                        '-p:RestoreSources=' + str(base.resolve())], cwd=base, env=env, check=True)
        dll = base / 'bin/Release/net6.0/Recovery.dll'
        subprocess.run(['dotnet', str(dll.resolve())], cwd=base, env=env, check=True)
        results['dll_sha256'] = sha(dll.read_bytes())
        (base / 'verified.json').write_text(json.dumps(results, indent=2))
        out = DEST / 'csharp'
        out.mkdir(exist_ok=True)
        for f in [*base.glob('*.cs'), base / 'Recovery.csproj', dll, base / 'verified.json']:
            f.replace(out / f.name)
        print({k: v for k, v in results.items() if k != 'tables'})


if __name__ == '__main__':
    main()
