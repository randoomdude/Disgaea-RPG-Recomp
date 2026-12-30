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


def exact_nonneg_int(mapping, key):
    value = mapping.get(key)
    if type(value) is not int or value < 0:
        raise ValueError('Protocol snapshot pin mismatch')
    return value


def strict_json_equal(a, b):
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(strict_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(strict_json_equal(x, y) for x, y in zip(a, b))
    return a == b


def read_inputs():
    root = api.OUT / 'recovery'
    paths = dict(code=api.OUT / 'code.json', catalog=api.CATALOG_PATH, metadata=api.METADATA,
                 declarations=root / 'declarations.json', listing=root / 'declarations.txt',
                 api_summary=root / api.SUMMARY, catalog_db=root / api.DATABASE,
                 semantics_summary=root / 'semantics_summary.json', semantics_db=root / 'semantics.sqlite3',
                 collections_summary=root / 'collections_summary.json', collections_db=root / 'collections.sqlite3')
    data = {key: path.read_bytes() for key, path in paths.items()}
    fingerprints = {k: sha256(v).hexdigest() for k, v in data.items()}
    pins = dict(catalog=fingerprints['catalog'], metadata=fingerprints['metadata'],
                version=api.VERSION, declarations_sha256=fingerprints['listing'])
    code, decl, catalog, semantics = (json.loads(data[k]) for k in
                                      ('code', 'declarations', 'api_summary', 'semantics_summary'))
    collection_summary = json.loads(data['collections_summary'])
    if (code.get('version') != api.VERSION or code.get('dmm_catalog') != pins['catalog']
            or code.get('dmm_metadata_sha256') != pins['metadata']
            or any(decl.get(k) != v for k, v in pins.items() if k != 'version')
            or any(s.get('errors') != [] or any(s.get(k) != v for k, v in pins.items())
                   for s in (catalog, semantics, collection_summary))
            or exact_nonneg_int(semantics, 'sync_define_runtime_known') != 0
            or exact_nonneg_int(collection_summary, 'ambiguous_collection_indices') != 0):
        raise ValueError('Protocol snapshot pin mismatch')
    accepted_count = exact_nonneg_int(collection_summary, 'accepted_collection_indices')

    # Query the exact bytes fingerprinted above, with no persistent database connection.
    groups = {}
    for key in ('catalog_db', 'semantics_db', 'collections_db'):
        with closing(sqlite3.connect(':memory:')) as db:
            db.deserialize(data[key])
            db.execute('PRAGMA query_only=ON')
            source_query = 'SELECT catalog,metadata,version,declarations_sha256'
            expected = tuple(pins.values())
            if key == 'collections_db' and any(row[1].casefold() == 'evidence_sha256'
                                                for row in db.execute('PRAGMA table_info(source)')):
                evidence = collection_summary.get('evidence_sha256')
                if not isinstance(evidence, str) or not evidence:
                    raise ValueError('Protocol snapshot pin mismatch')
                source_query += ',evidence_sha256'
                expected += (evidence,)
            if (db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                    or db.execute('PRAGMA foreign_key_check').fetchall()
                    or db.execute(source_query + ' FROM source').fetchall() != [expected]):
                raise ValueError('Protocol database pin or integrity mismatch')
            if key == 'catalog_db':
                for prefix in GROUPS:
                    types = db.execute(f'SELECT type_id,full_name FROM {prefix}_types ORDER BY type_id').fetchall()
                    fields = defaultdict(list)
                    for idx, *field in db.execute(f'SELECT type_id,ordinal,name,raw_type,resolved_type '
                                                  f'FROM {prefix}_fields ORDER BY type_id,ordinal'):
                        fields[idx].append(field)
                    if (len(types) != exact_nonneg_int(catalog, prefix + '_types')
                            or sum(map(len, fields.values())) != exact_nonneg_int(catalog, prefix + '_fields_total')
                            or sum(f[-1] is not None for rows in fields.values() for f in rows)
                            != exact_nonneg_int(catalog, prefix + '_fields_typed')):
                        raise ValueError('Protocol catalog count mismatch')
                    groups[prefix] = [(i, name, fields[i]) for i, name in types]
            elif key == 'semantics_db':
                # The audit CSV is backed by sync_define_fields in the current schema.
                table = 'sync_define_audit' if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_define_audit'"
                ).fetchone() else 'sync_define_fields'
                audit = db.execute(f'SELECT ordinal,field_name,metadata_type_index,resolved_type,'
                                   f'name_redacted,type_redacted FROM {table} ORDER BY ordinal').fetchall()
                if (len(audit) != exact_nonneg_int(semantics, 'sync_define_fields')
                        or not all(type(row[4]) is int and row[4] in (0, 1) for row in audit)
                        or sum(row[4] for row in audit) != exact_nonneg_int(semantics, 'sync_define_names_redacted')):
                    raise ValueError('Protocol audit count mismatch')
            else:
                if db.execute('SELECT count(*) FROM collection_types WHERE is_accepted NOT IN (0, 1) '
                              'OR is_accepted IS NULL').fetchone()[0]:
                    raise ValueError('Invalid protocol collection acceptance flag')
                collections = {}
                for idx, elem in db.execute('SELECT type_index, element_type FROM collection_types '
                                            'WHERE is_accepted = 1 ORDER BY type_index'):
                    if (type(idx) is not int or idx < 0 or idx in collections
                            or not isinstance(elem, str) or not elem or elem.strip() != elem):
                        raise ValueError('Invalid protocol collection entry')
                    collections[idx] = elem
                if len(collections) != accepted_count:
                    raise ValueError('Protocol collection count mismatch')
    pins['collections_sha256'] = fingerprints['collections_summary']
    return fingerprints, pins, groups, audit, collections


def identifier(prefix, name):
    # A fixed prefix also escapes keywords, initial digits and Object member names.
    return prefix + '_' + re.sub('[^A-Za-z0-9_]', '_', name)


def unique(name, ordinal, used):
    while name in used:
        name += f'_{ordinal}'
    used.add(name)
    return name


def field_type(resolved, raw, siblings, collections):
    if resolved in SCALARS:
        return SCALARS[resolved], 'scalar_string_fields', None
    if resolved in siblings:
        return siblings[resolved], 'dto_ref_fields', None
    if resolved is None and raw and raw.startswith('Type#') and raw[5:].isdecimal():
        elem = collections.get(int(raw[5:]))
        if elem in SCALARS:
            return SCALARS[elem] + '[]', 'typed_array_fields', elem
        if elem in siblings:
            return siblings[elem] + '[]', 'typed_array_fields', elem
        return OPAQUE, 'opaque_json_fields', elem
    return OPAQUE, 'opaque_json_fields', None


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


def emit_class(name, fields, siblings, collections, stats):
    lines = [f'public sealed class {name}', '{']
    properties, labels = {name}, set()
    for ordinal, original, raw, resolved in fields:
        label = unique(original, ordinal, labels)
        prop = unique(identifier('Field', original), ordinal, properties)
        kind, bucket, elem = field_type(resolved, raw, siblings, collections)
        stats[bucket] += 1
        if name == 'SyncDefineData' and kind != OPAQUE:
            stats['sync_define_typed_fields'] += 1
        provenance = f'resolved: {resolved}' if resolved else f'raw: {raw}'
        if elem and not api.excluded(elem):
            provenance = f'element: {elem}'
        lines.extend([f'    // {provenance}',
                      f'    [System.Text.Json.Serialization.JsonPropertyName({json.dumps(label)})]'])
        # System.Text.Json defaults to a base64 string for byte[].
        if kind == 'byte[]':
            lines.append('    [System.Text.Json.Serialization.JsonConverter(typeof(ByteArrayConverter))]')
        lines.append(f'    public {kind} {prop} {{ get; set; }}')
    return '\n'.join([*lines, '}', ''])


def generate(stage, pins, groups, audit, collections):
    stats = Counter(compiler_generated_skipped=0, sync_define_redacted_omitted=0,
                    sync_define_filtered_omitted=0, scalar_string_fields=0,
                    dto_ref_fields=0, typed_array_fields=0, opaque_json_fields=0,
                    sync_define_classes=1, sync_define_typed_fields=0)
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
        source.extend(emit_class(name, fields, siblings, collections, stats) for name, fields in classes)
        (stage / filename).write_text('\n'.join(source), encoding='utf-8')
    (stage / 'CheckProtocol.cs').write_text(CHECK, encoding='utf-8')
    shutil.copyfile(TEMPLATE, stage / PROJECT)
    stats['total_classes'] = sum(map(len, files.values()))
    stats['typed_fields'] = stats['scalar_string_fields'] + stats['dto_ref_fields'] + stats['typed_array_fields']
    stats['total_fields'] = stats['typed_fields'] + stats['opaque_json_fields']
    return dict(pins, **stats, errors=[])


CHECK = """using System.Text.Json;
using System.Text.Json.Serialization;
using System.Reflection;

if (args.Length != 6) return 2;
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
int fields = 0, typed = 0, dtoRefs = 0, arrays = 0, opaque = 0;

object Build(Type t, int depth)
{
    var instance = Activator.CreateInstance(t);
    foreach (var prop in t.GetProperties(BindingFlags.Public | BindingFlags.Instance))
    {
        if (samples.TryGetValue(prop.PropertyType, out var sample))
            prop.SetValue(instance, sample);
        else if (prop.PropertyType == typeof(JsonElement?))
            prop.SetValue(instance, sampleDoc.RootElement.Clone());
        else if (prop.PropertyType.IsArray)
        {
            var elemType = prop.PropertyType.GetElementType()!;
            if (samples.TryGetValue(elemType, out var elemSample))
            {
                var arr = Array.CreateInstance(elemType, 2);
                arr.SetValue(elemSample, 0);
                arr.SetValue(elemSample, 1);
                prop.SetValue(instance, arr);
            }
            else if (types.Contains(elemType))
            {
                var arr = Array.CreateInstance(elemType, depth == 0 ? 1 : 0);
                if (depth == 0) arr.SetValue(Build(elemType, 1), 0);
                prop.SetValue(instance, arr);
            }
            else throw new InvalidOperationException("Unexpected array element type");
        }
        else if (!types.Contains(prop.PropertyType))
            throw new InvalidOperationException("Unexpected property type");
        else if (depth == 0)
            prop.SetValue(instance, Build(prop.PropertyType, 1));
    }
    return instance;
}

void VerifyScalar(string name, object sample, object expected, object actual)
{
    if (!Equals(sample, expected) || !Equals(expected, actual)
        || (actual is DateTime dt && dt.Kind != DateTimeKind.Utc))
        throw new InvalidOperationException(name);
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
            VerifyScalar(name, sample, expected, actual);
        else if (prop.PropertyType.IsArray)
        {
            var elemType = prop.PropertyType.GetElementType()!;
            bool scalar = samples.TryGetValue(elemType, out var elemSample);
            if (jsonProp.ValueKind != JsonValueKind.Array || actual is not Array aa || expected is not Array ea
                || aa.Length != ea.Length || jsonProp.GetArrayLength() != ea.Length
                || ea.Length != (scalar ? 2 : depth == 0 ? 1 : 0))
                throw new InvalidOperationException(name);
            for (int k = 0; k < ea.Length; k++)
            {
                if (scalar)
                    VerifyScalar(name, elemSample, ea.GetValue(k), aa.GetValue(k));
                else
                {
                    if (depth != 0 || aa.GetValue(k) == null || jsonProp[k].ValueKind != JsonValueKind.Object)
                        throw new InvalidOperationException(name);
                    Verify(elemType, ea.GetValue(k)!, aa.GetValue(k)!, jsonProp[k], 1);
                }
            }
            if (depth == 0) arrays++;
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
                                  dtoRefs.ToString(), arrays.ToString(), opaque.ToString() }) ? 0 : 1;

sealed class ByteArrayConverter : JsonConverter<byte[]>
{
    public override byte[] Read(ref Utf8JsonReader reader, Type type, JsonSerializerOptions options)
        => JsonSerializer.Deserialize<List<byte>>(ref reader, options)!.ToArray();

    public override void Write(Utf8JsonWriter writer, byte[] value, JsonSerializerOptions options)
        => JsonSerializer.Serialize(writer, value.ToList(), options);
}
"""


def validate_sources(stage):
    users = api.usernames()
    for filename in SOURCES:
        source = (stage / filename).read_text(encoding='utf-8')
        # Only the fixed provenance comment delimiters may contain slashes.
        text = re.sub(r'^    // (?:resolved|raw|element): ', '', source, flags=re.M)
        api.validate_text(text, users)
        for line in text.splitlines():
            if api.excluded(line.strip()):
                raise ValueError('Unsafe protocol source')


def validate_verified(stage, stats):
    saved = json.loads((stage / VERIFIED).read_bytes())
    if (not strict_json_equal(saved, stats) or saved['errors']
            or saved['dll_sha256'] != sha256((stage / DLL).read_bytes()).hexdigest()):
        raise ValueError('Invalid protocol verification')
    users = api.usernames()
    for key, value in saved.items():
        # These required digest labels contain "sha256". No values are exempt.
        if key not in ('declarations_sha256', 'collections_sha256', 'dll_sha256'):
            api.validate_text(key, users)
        for s in api.strings(value, keys=True):
            api.validate_text(s, users)


def stage_outputs(stage, pins, groups, audit, collections):
    stats = generate(stage, pins, groups, audit, collections)
    validate_sources(stage)
    env = dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1')
    subprocess.run(['dotnet', 'build', PROJECT, '-c', 'Release', '--nologo',
                    f'-p:RestoreSources={stage.resolve()}', '-p:DebugType=None', '-p:UseAppHost=false'],
                   cwd=stage, env=env, check=True)
    for filename in (DLL, CONFIG):
        shutil.copyfile(stage / 'bin/Release/net6.0' / filename, stage / filename)
    counts = [str(stats[key]) for key in ('total_classes', 'total_fields', 'typed_fields',
                                          'dto_ref_fields', 'typed_array_fields', 'opaque_json_fields')]
    subprocess.run(['dotnet', DLL, *counts], cwd=stage, env=env, check=True)
    stats.update(dll_sha256=sha256((stage / DLL).read_bytes()).hexdigest(),
                 roundtrip_verified_classes=stats['total_classes'],
                 roundtrip_verified_fields=stats['total_fields'],
                 roundtrip_verified_dto_refs=stats['dto_ref_fields'],
                 roundtrip_verified_arrays=stats['typed_array_fields'],
                 roundtrip_verified_opaque=stats['opaque_json_fields'],
                 json_property_names_verified=stats['total_fields'])
    (stage / VERIFIED).write_text(json.dumps(stats, indent=2) + '\n', encoding='utf-8')
    validate_sources(stage)
    validate_verified(stage, stats)
    return stats


def build():
    fingerprints, pins, groups, audit, collections = read_inputs()
    root = api.OUT / 'recovery'
    dest = root / 'protocol'
    with tempfile.TemporaryDirectory(dir=root, prefix='.protocol-') as tmp:
        stage = Path(tmp)
        stats = stage_outputs(stage, pins, groups, audit, collections)
        if read_inputs()[0] != fingerprints:
            raise ValueError('Protocol snapshot changed during build')
        dest.mkdir(exist_ok=True)
        api.publish_atomic_set([(stage / name, dest / name) for name in OUTPUTS])
    return stats


if __name__ == '__main__':
    print(json.dumps(build(), indent=2))
