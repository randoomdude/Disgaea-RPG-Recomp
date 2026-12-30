"""Emit declaration-only DTOs and check their JSON round trips entirely offline."""
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile

import recover_api_catalog as api


TEMPLATE = Path(__file__).parent / 'recovery_templates/Recovery.csproj.in'
GROUPS = {'api': ('Api', 'ApiDtos.cs'), 'player_state': ('State', 'PlayerStateDtos.cs')}
SOURCES = ('ApiDtos.cs', 'PlayerStateDtos.cs', 'SyncDefineDto.cs', 'CheckProtocol.cs')
PROJECT = 'Protocol.csproj'
DLL = 'Protocol.dll'
CONFIG = 'Protocol.runtimeconfig.json'
VERIFIED = 'verified.json'
OUTPUTS = (*SOURCES, PROJECT, DLL, CONFIG, VERIFIED)
SCALARS = {'System.Int32': 'int', 'System.Int64': 'long', 'System.UInt32': 'uint',
           'System.UInt64': 'ulong', 'System.Single': 'float', 'System.Double': 'double',
           'System.Boolean': 'bool', 'System.Byte': 'byte', 'System.SByte': 'sbyte',
           'System.Int16': 'short', 'System.UInt16': 'ushort', 'System.Char': 'char',
           'System.String': 'string', 'System.DateTime': 'DateTime'}
OPAQUE = 'System.Text.Json.JsonElement?'


def read_inputs():
    root = api.OUT / 'recovery'
    paths = dict(code=api.OUT / 'code.json', catalog=api.CATALOG_PATH, metadata=api.METADATA,
                 declarations=root / 'declarations.json', listing=root / 'declarations.txt',
                 api_summary=root / api.SUMMARY, catalog_db=root / api.DATABASE,
                 semantics_summary=root / 'semantics_summary.json', semantics_db=root / 'semantics.sqlite3')
    data = {key: path.read_bytes() for key, path in paths.items()}
    fingerprints = {k: sha256(v).hexdigest() for k, v in data.items()}
    pins = dict(catalog=fingerprints['catalog'], metadata=fingerprints['metadata'],
                version=api.VERSION, declarations_sha256=fingerprints['listing'])
    code, decl, catalog, semantics = (json.loads(data[k]) for k in
                                      ('code', 'declarations', 'api_summary', 'semantics_summary'))
    if (code.get('version') != api.VERSION or code.get('dmm_catalog') != pins['catalog']
            or code.get('dmm_metadata_sha256') != pins['metadata']
            or any(decl.get(k) != v for k, v in pins.items() if k != 'version')
            or any(s.get('errors') != [] or any(s.get(k) != v for k, v in pins.items())
                   for s in (catalog, semantics)) or semantics.get('sync_define_runtime_known') != 0):
        raise ValueError('Protocol snapshot pin mismatch')

    # Query the exact bytes fingerprinted above, with no persistent database connection.
    groups = {}
    for key in ('catalog_db', 'semantics_db'):
        with closing(sqlite3.connect(':memory:')) as db:
            db.deserialize(data[key])
            db.execute('PRAGMA query_only=ON')
            if (db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                    or db.execute('PRAGMA foreign_key_check').fetchall()
                    or db.execute('SELECT catalog,metadata,version,declarations_sha256 FROM source'
                                  ).fetchall() != [tuple(pins.values())]):
                raise ValueError('Protocol database pin or integrity mismatch')
            if key == 'catalog_db':
                for prefix in GROUPS:
                    types = db.execute(f'SELECT type_id,full_name FROM {prefix}_types ORDER BY type_id').fetchall()
                    fields = defaultdict(list)
                    for idx, *field in db.execute(f'SELECT type_id,ordinal,name,raw_type,resolved_type '
                                                  f'FROM {prefix}_fields ORDER BY type_id,ordinal'):
                        fields[idx].append(field)
                    if (len(types) != catalog[prefix + '_types']
                            or sum(map(len, fields.values())) != catalog[prefix + '_fields_total']
                            or sum(f[-1] is not None for rows in fields.values() for f in rows)
                            != catalog[prefix + '_fields_typed']):
                        raise ValueError('Protocol catalog count mismatch')
                    groups[prefix] = [(i, name, fields[i]) for i, name in types]
            else:
                # The audit CSV is backed by sync_define_fields in the current schema.
                table = 'sync_define_audit' if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_define_audit'"
                ).fetchone() else 'sync_define_fields'
                audit = db.execute(f'SELECT ordinal,field_name,metadata_type_index,resolved_type,'
                                   f'name_redacted,type_redacted FROM {table} ORDER BY ordinal').fetchall()
                if (len(audit) != semantics['sync_define_fields']
                        or sum(row[4] for row in audit) != semantics['sync_define_names_redacted']):
                    raise ValueError('Protocol audit count mismatch')
    return fingerprints, pins, groups, audit


def identifier(prefix, name):
    # A fixed prefix also escapes keywords, initial digits and Object member names.
    return prefix + '_' + re.sub('[^A-Za-z0-9_]', '_', name)


def unique(name, ordinal, used):
    while name in used:
        name += f'_{ordinal}'
    used.add(name)
    return name


def field_type(resolved, siblings):
    if resolved in SCALARS:
        return SCALARS[resolved], 'scalar_string_fields'
    if resolved in siblings:
        return siblings[resolved], 'dto_ref_fields'
    return OPAQUE, 'opaque_json_fields'


def sync_fields(audit, stats):
    fields = []
    for ordinal, name, index, resolved, hidden_name, hidden_type in audit:
        if hidden_name != 0 or hidden_type != 0:
            stats['sync_define_redacted_omitted'] += 1
        elif api.excluded(name) or api.excluded(resolved):
            stats['sync_define_filtered_omitted'] += 1
        else:
            fields.append((ordinal, name, f'Type#{index}', resolved))
    stats['sync_define_fields_emitted'] = len(fields)
    return fields


def emit_class(name, fields, siblings, stats):
    lines = [f'public sealed class {name}', '{']
    properties, labels = {name}, set()
    for ordinal, original, raw, resolved in fields:
        label = unique(original, ordinal, labels)
        prop = unique(identifier('Field', original), ordinal, properties)
        kind, bucket = field_type(resolved, siblings)
        stats[bucket] += 1
        provenance = f'resolved: {resolved}' if resolved else f'raw: {raw}'
        lines.extend([f'    // {provenance}',
                      f'    [System.Text.Json.Serialization.JsonPropertyName({json.dumps(label)})]',
                      f'    public {kind} {prop} {{ get; set; }}'])
    return '\n'.join([*lines, '}', ''])


def generate(stage, pins, groups, audit):
    stats = Counter(compiler_generated_skipped=0, sync_define_redacted_omitted=0,
                    sync_define_filtered_omitted=0, scalar_string_fields=0,
                    dto_ref_fields=0, opaque_json_fields=0, sync_define_classes=1)
    files = {'SyncDefineDto.cs': [('SyncDefineData', sync_fields(audit, stats))]}
    siblings = {'SyncDefineData': 'SyncDefineData'}
    for prefix, (tag, filename) in GROUPS.items():
        files[filename] = []
        for idx, full, fields in groups[prefix]:
            if api.excluded(full):
                continue
            if any(c in full for c in '<>`'):
                stats['compiler_generated_skipped'] += 1
                continue
            name = f'{identifier(tag, full)}_{idx}'
            # Four types occur in both catalogs. Use the API class for shared references.
            siblings.setdefault(full, name)
            files[filename].append((name, fields))
        stats[prefix + '_classes'] = len(files[filename])
    for filename, classes in files.items():
        source = ['namespace Recovered.Protocol;\n']
        source.extend(emit_class(name, fields, siblings, stats) for name, fields in classes)
        (stage / filename).write_text('\n'.join(source), encoding='utf-8')
    (stage / 'CheckProtocol.cs').write_text(CHECK, encoding='utf-8')
    shutil.copyfile(TEMPLATE, stage / PROJECT)
    stats['total_classes'] = sum(map(len, files.values()))
    stats['typed_fields'] = stats['scalar_string_fields'] + stats['dto_ref_fields']
    stats['total_fields'] = stats['typed_fields'] + stats['opaque_json_fields']
    return dict(pins, **stats, errors=[])


CHECK = """using System.Text.Json;
using System.Text.Json.Serialization;
using System.Reflection;

if (args.Length != 5) return 2;
var samples = new Dictionary<Type, object>
{
    [typeof(int)] = 37, [typeof(long)] = 37L, [typeof(uint)] = 37U, [typeof(ulong)] = 37UL,
    [typeof(float)] = 1.5f, [typeof(double)] = 2.5, [typeof(bool)] = true,
    [typeof(byte)] = (byte)37, [typeof(sbyte)] = (sbyte)37, [typeof(short)] = (short)37,
    [typeof(ushort)] = (ushort)37, [typeof(char)] = 'A', [typeof(string)] = "sample",
    [typeof(DateTime)] = new DateTime(2026, 1, 1, 0, 0, 0, DateTimeKind.Utc)
};
var types = Assembly.GetExecutingAssembly().GetTypes()
    .Where(t => t.IsClass && t.Namespace == "Recovered.Protocol").ToArray();
using var sampleDoc = JsonDocument.Parse(@"{""v"":1}");
int fields = 0, typed = 0, dtoRefs = 0, opaque = 0;

object Build(Type t, int depth)
{
    var instance = Activator.CreateInstance(t);
    foreach (var prop in t.GetProperties(BindingFlags.Public | BindingFlags.Instance))
    {
        if (samples.TryGetValue(prop.PropertyType, out var sample))
            prop.SetValue(instance, sample);
        else if (prop.PropertyType == typeof(JsonElement?))
            prop.SetValue(instance, sampleDoc.RootElement.Clone());
        else if (!types.Contains(prop.PropertyType))
            throw new InvalidOperationException("Unexpected property type");
        else if (depth == 0)
            prop.SetValue(instance, Build(prop.PropertyType, 1));
    }
    return instance;
}

void Verify(Type t, object expectedObj, object actualObj, JsonElement rootJson, int depth)
{
    foreach (var prop in t.GetProperties(BindingFlags.Public | BindingFlags.Instance))
    {
        var name = t.Name + "." + prop.Name;
        var attr = prop.GetCustomAttribute<JsonPropertyNameAttribute>();
        if (attr == null || !rootJson.TryGetProperty(attr.Name, out var jsonProp))
            throw new InvalidOperationException(name);
        var expected = prop.GetValue(expectedObj);
        var actual = prop.GetValue(actualObj);
        if (prop.PropertyType == typeof(JsonElement?))
        {
            if (actual is not JsonElement ae || expected is not JsonElement ee
                || ae.GetRawText() != ee.GetRawText())
                throw new InvalidOperationException(name);
            if (depth == 0) opaque++;
        }
        else if (samples.TryGetValue(prop.PropertyType, out var sample))
        {
            if (!Equals(sample, expected) || !Equals(expected, actual)
                || (actual is DateTime dt && dt.Kind != DateTimeKind.Utc))
                throw new InvalidOperationException(name);
        }
        else if (depth == 0)
        {
            if (expected == null || actual == null || jsonProp.ValueKind != JsonValueKind.Object)
                throw new InvalidOperationException(name);
            Verify(prop.PropertyType, expected, actual, jsonProp, 1);
            dtoRefs++;
        }
        else if (expected != null || actual != null || jsonProp.ValueKind != JsonValueKind.Null)
            throw new InvalidOperationException(name);
        if (depth == 0)
        {
            fields++;
            if (prop.PropertyType != typeof(JsonElement?)) typed++;
        }
    }
}

foreach (var type in types)
{
    var instance = Build(type, 0);
    var json = JsonSerializer.Serialize(instance, type);
    using var doc = JsonDocument.Parse(json);
    var copy = JsonSerializer.Deserialize(json, type) ?? throw new InvalidOperationException();
    Verify(type, instance, copy, doc.RootElement, 0);
}
return args.SequenceEqual(new[] { types.Length.ToString(), fields.ToString(), typed.ToString(),
                                  dtoRefs.ToString(), opaque.ToString() }) ? 0 : 1;
"""


def validate_sources(stage):
    users = api.usernames()
    for filename in SOURCES:
        source = (stage / filename).read_text(encoding='utf-8')
        # Only the fixed provenance comment delimiters may contain slashes.
        text = re.sub(r'^    // (?=resolved: |raw: )', '', source, flags=re.M)
        api.validate_text(text, users)
        for line in text.splitlines():
            if api.excluded(line.strip()):
                raise ValueError('Unsafe protocol source')


def validate_verified(stage, stats):
    saved = json.loads((stage / VERIFIED).read_bytes())
    if saved != stats or saved['errors'] or saved['dll_sha256'] != sha256((stage / DLL).read_bytes()).hexdigest():
        raise ValueError('Invalid protocol verification')
    users = api.usernames()
    for key, value in saved.items():
        # These required digest labels contain "sha256". No values are exempt.
        if key not in ('declarations_sha256', 'dll_sha256'):
            api.validate_text(key, users)
        for s in api.strings(value, keys=True):
            api.validate_text(s, users)


def stage_outputs(stage, pins, groups, audit):
    stats = generate(stage, pins, groups, audit)
    validate_sources(stage)
    env = dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1')
    subprocess.run(['dotnet', 'build', PROJECT, '-c', 'Release', '--nologo',
                    f'-p:RestoreSources={stage.resolve()}', '-p:DebugType=None', '-p:UseAppHost=false'],
                   cwd=stage, env=env, check=True)
    for filename in (DLL, CONFIG):
        shutil.copyfile(stage / 'bin/Release/net6.0' / filename, stage / filename)
    counts = [str(stats[key]) for key in ('total_classes', 'total_fields', 'typed_fields',
                                          'dto_ref_fields', 'opaque_json_fields')]
    subprocess.run(['dotnet', DLL, *counts], cwd=stage, env=env, check=True)
    stats.update(dll_sha256=sha256((stage / DLL).read_bytes()).hexdigest(),
                 roundtrip_verified_classes=stats['total_classes'],
                 roundtrip_verified_fields=stats['total_fields'],
                 roundtrip_verified_dto_refs=stats['dto_ref_fields'],
                 roundtrip_verified_opaque=stats['opaque_json_fields'],
                 json_property_names_verified=stats['total_fields'])
    (stage / VERIFIED).write_text(json.dumps(stats, indent=2) + '\n', encoding='utf-8')
    validate_sources(stage)
    validate_verified(stage, stats)
    return stats


def build():
    fingerprints, pins, groups, audit = read_inputs()
    root = api.OUT / 'recovery'
    dest = root / 'protocol'
    with tempfile.TemporaryDirectory(dir=root, prefix='.protocol-') as tmp:
        stage = Path(tmp)
        stats = stage_outputs(stage, pins, groups, audit)
        if read_inputs()[0] != fingerprints:
            raise ValueError('Protocol snapshot changed during build')
        dest.mkdir(exist_ok=True)
        api.publish_atomic_set([(stage / name, dest / name) for name in OUTPUTS])
    return stats


if __name__ == '__main__':
    print(json.dumps(build(), indent=2))
