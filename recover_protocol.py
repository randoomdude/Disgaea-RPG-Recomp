"""Emit declaration-only DTOs and check their JSON round trips entirely offline."""
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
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
COMPANIONS = 'CompanionDtos.cs'
REGISTRIES = 'EndpointRegistry.cs'
SOURCES = ('ApiDtos.cs', 'PlayerStateDtos.cs', 'SyncDefineDto.cs', COMPANIONS, REGISTRIES,
           'CheckProtocol.cs')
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
GAME_IMAGE = 'Assembly-CSharp.dll'
ENUM_WIDTHS = {'System.SByte': (8, True), 'System.Byte': (8, False),
               'System.Int16': (16, True), 'System.UInt16': (16, False),
               'System.Int32': (32, True), 'System.UInt32': (32, False),
               'System.Int64': (64, True), 'System.UInt64': (64, False)}
DELTA_KINDS = {'exact_table': 'exact', 'plural_table': 'plural', 'id_ref_table': 'id_ref'}
FIELD_COUNTS = ('scalar_string_fields', 'dto_ref_fields', 'typed_array_fields',
                'enum_fields', 'opaque_json_fields')
CHECK_COUNTS = ('total_classes', 'total_fields', 'typed_fields', 'dto_ref_fields',
                'typed_array_fields', 'enum_fields', 'opaque_json_fields', 'companion_enums',
                'registered_endpoints', 'registered_delta_channels')
VERIFIED_COUNTS = dict(roundtrip_verified_classes='total_classes',
                       roundtrip_verified_fields='total_fields',
                       roundtrip_verified_dto_refs='dto_ref_fields',
                       roundtrip_verified_arrays='typed_array_fields',
                       roundtrip_verified_opaque='opaque_json_fields',
                       json_property_names_verified='total_fields',
                       roundtrip_verified_enums='companion_enums',
                       verified_endpoints='registered_endpoints',
                       verified_delta_channels='registered_delta_channels')


@dataclass
class Declarations:
    types: dict
    fields: dict
    enums: dict
    evidence: dict
    routes: list
    channels: list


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


def raw_fields(meta, idx):
    t = meta.types[idx]
    return [(ordinal, meta.string(f[0]), meta.resolve(f[1]))
            for ordinal, f in enumerate(meta.span(meta.fields, t[8], t[18]))]


def index_declarations(data, groups, evidence, routes, channels):
    """Check the index against the raw metadata already pinned by code.json."""
    meta = api.metadata_extract.Metadata(data['metadata'])
    raw_types = []
    for idx, image in sorted(meta.image.items()):
        t = meta.types[idx]
        raw_types.append((idx, image, meta.names[idx], meta.resolve(t[4]),
                          int(bool(t[24] & 1)), int(bool(t[24] & 2)),
                          meta.resolve(t[5]) if t[24] & 2 else None))
    types, fields, enums = {}, defaultdict(list), defaultdict(list)
    with closing(sqlite3.connect(':memory:')) as db:
        db.deserialize(data['metadata_db'])
        db.execute('PRAGMA query_only=ON')
        if (db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                or db.execute('PRAGMA foreign_key_check').fetchall()
                or db.execute('SELECT id,image,full_name,parent_type,is_value_type,is_enum,'
                              'enum_underlying_type FROM types ORDER BY id').fetchall() != raw_types):
            raise ValueError('Protocol metadata type index mismatch')
        for idx, image, name, parent, _, _, underlying in raw_types:
            if image == GAME_IMAGE:
                if name in types:
                    raise ValueError('Duplicate protocol metadata type')
                types[name] = (idx, parent, underlying)
        for idx, *field in db.execute('SELECT f.type_id,f.ordinal,f.name,f.type_name FROM fields f '
                                      'JOIN types t ON t.id=f.type_id WHERE t.image=? '
                                      'ORDER BY f.type_id,f.ordinal', (GAME_IMAGE,)):
            fields[idx].append(tuple(field))
        if any(fields.get(idx, []) != raw_fields(meta, idx) for idx in meta.game):
            raise ValueError('Protocol metadata field index mismatch')
        enum_rows = []
        for idx, image, name, _, _, is_enum, underlying in raw_types:
            if image != GAME_IMAGE or not is_enum:
                continue
            t = meta.types[idx]
            for ordinal, member, _ in fields[idx]:
                pos = meta.defaults.get(t[8] + ordinal)
                if member != 'value__' and pos is not None:
                    value = api.extract.decode(meta.section(8), pos, underlying)
                    enum_rows.append((idx, name, underlying, member, value))
        if Counter(db.execute('SELECT type_id,full_name,underlying_type,member_name,value FROM enums')) != Counter(
                enum_rows):
            raise ValueError('Protocol metadata enum index mismatch')
        for idx, _, _, member, value in enum_rows:
            enums[idx].append((member, value))

    for rows in groups.values():
        for idx, name, fields_read in rows:
            if name not in types or types[name][0] != idx:
                raise ValueError('Protocol catalog type mismatch')
            chain = list(meta.chain(idx))
            declared = [(meta.names[base], member, raw)
                        for base in reversed(chain) for _, member, raw in raw_fields(meta, base)
                        if not any(map(api.metadata_extract.EXCLUDED.search, (member, raw or '')))]
            if [tuple(f) for f in fields_read] != [
                    (ordinal, member, raw, api.resolve(raw, evidence)[0])
                    for ordinal, (owner, member, raw) in enumerate(declared)
                    if not any(map(api.excluded, (owner, member, raw)))]:
                raise ValueError('Protocol catalog field mismatch')
    return Declarations(types, fields, enums, evidence, routes, channels)


def read_inputs():
    root = api.OUT / 'recovery'
    paths = dict(code=api.OUT / 'code.json', catalog=api.CATALOG_PATH, metadata=api.METADATA,
                 metadata_db=api.OUT / 'extracted/metadata.sqlite3', evidence=root / 'field_evidence.csv',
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
            or catalog.get('evidence_sha256') != fingerprints['evidence']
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
                if evidence != fingerprints['evidence']:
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
                routes = db.execute("SELECT literal,request_types,response_types,connection_types "
                                    "FROM api_endpoints WHERE category='gameplay' AND link_status='linked_dto' "
                                    "ORDER BY literal").fetchall()
                channels = db.execute("SELECT d.type_id,d.ordinal,d.field_name,d.table_name,d.match_kind "
                                      "FROM delta_channels d WHERE d.match_kind IN (?,?,?) "
                                      "ORDER BY d.type_id,d.ordinal", tuple(DELTA_KINDS)).fetchall()
                if (len(routes) != exact_nonneg_int(catalog, 'linked_dto_endpoints')
                        or len(channels) != exact_nonneg_int(catalog, 'delta_fields_normalized_mapped')):
                    raise ValueError('Protocol registry count mismatch')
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
    pins['metadata_db_sha256'] = fingerprints['metadata_db']
    declarations = index_declarations(data, groups, api.inferences(data['evidence']), routes, channels)
    return fingerprints, pins, groups, audit, collections, declarations


def identifier(prefix, name):
    # A fixed prefix also escapes keywords, initial digits and Object member names.
    return prefix + '_' + re.sub('[^A-Za-z0-9_]', '_', name)


def unique(name, ordinal, used):
    while name in used:
        name += f'_{ordinal}'
    used.add(name)
    return name


def collection_element(resolved, raw, collections):
    if resolved and resolved.endswith('[]'):
        return resolved[:-2]
    if resolved is None and raw and raw.startswith('Type#') and raw[5:].isdecimal():
        return collections.get(int(raw[5:]))
    return None


def field_type(resolved, raw, siblings, collections, enums=None):
    enums = enums or {}
    if resolved in SCALARS:
        return SCALARS[resolved], 'scalar_string_fields', None
    if resolved in enums:
        return enums[resolved], 'enum_fields', None
    if resolved in siblings:
        return siblings[resolved], 'dto_ref_fields', None
    elem = collection_element(resolved, raw, collections)
    kind = SCALARS.get(elem) or enums.get(elem) or siblings.get(elem)
    if kind:
        return kind + '[]', 'typed_array_fields', elem
    return OPAQUE, 'opaque_json_fields', elem


def clean_text(value, users):
    try:
        api.validate_text(value, users)
    except ValueError:
        return False
    return True


def data_ancestry(full, types, users):
    """Follow proved game bases and accept only data-type roots."""
    chain = {}
    while full in types:
        if (full in chain or full.startswith(('System.', 'UnityEngine.', 'Unity.'))
                or any(c in full for c in '<>`') or not clean_text(full, users)):
            return ()
        idx, parent, _ = types[full]
        chain[full] = idx
        if parent in ('System.Object', 'System.ValueType', 'System.Enum'):
            return tuple(reversed(chain.values()))
        # The checked snapshot cannot resolve this base. Only the type's own
        # declarations are available for this directly referenced data type.
        if full == 'UserInnocentData' and parent == 'Type#21598':
            return tuple(reversed(chain.values()))
        full = parent
    return ()


def enum_definition(name, underlying, members, users):
    width, signed = ENUM_WIDTHS[underlying]
    low, high = (-(1 << (width - 1)), (1 << (width - 1)) - 1) if signed else (0, (1 << width) - 1)
    suffix = {'System.UInt32': 'U', 'System.Int64': 'L', 'System.UInt64': 'UL'}.get(underlying, '')
    values = {}
    for member, value in members:
        if not clean_text(member, users):
            continue
        if (not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', member) or member in values
                or type(value) is not int or not low <= value <= high):
            raise ValueError('Invalid protocol enum member')
        values[member] = value
    if not values:
        return None, {}
    lines = [f'public enum {name} : {SCALARS[underlying]}', '{']
    lines.extend(f'    @{member} = {value}{suffix},' for member, value in values.items())
    return '\n'.join([*lines, '}', '']), dict(underlying=underlying,
                                            members={k: str(v) for k, v in values.items()})


def collect_companions(seeds, siblings, declarations, collections, users):
    """Close over referenced metadata declarations, visiting each name once."""
    def referenced(fields):
        for _, _, raw, resolved in fields:
            yield collection_element(resolved, raw, collections) or resolved

    seen, pending = set(), {name for fields in seeds for name in referenced(fields)}
    classes, enums = {}, {}
    while pending:
        frontier = pending - seen
        seen.update(frontier)
        pending = set()
        for full in sorted(frontier & declarations.types.keys()):
            idx, _, underlying = declarations.types[full]
            if full in siblings and underlying is None:
                continue
            chain = data_ancestry(full, declarations.types, users)
            if not chain:
                continue
            if underlying is not None:
                name = f'{identifier("Enum", full)}_{idx}'
                source, contract = enum_definition(name, underlying, declarations.enums.get(idx, ()), users)
                if source:
                    enums[full] = (name, source, contract)
                continue
            fields = []
            for base in chain:
                for _, member, raw in declarations.fields.get(base, ()):
                    if clean_text(member, users) and clean_text(raw, users):
                        resolved, _ = api.resolve(raw, declarations.evidence)
                        fields.append((len(fields), member, raw, resolved if clean_text(resolved, users) else None))
            name = f'{identifier("Companion", full)}_{idx}'
            classes[full] = (name, fields)
            pending.update(referenced(fields))
    return classes, enums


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


def emit_class(name, fields, siblings, collections, stats, enums=None, emitted_labels=None):
    lines = [f'public sealed class {name}', '{']
    properties, labels = {name}, set()
    users = api.usernames()
    for ordinal, original, raw, resolved in fields:
        label = unique(original, ordinal, labels)
        if emitted_labels is not None:
            emitted_labels[ordinal] = label
        prop = unique(identifier('Field', original), ordinal, properties)
        kind, bucket, elem = field_type(resolved, raw, siblings, collections, enums)
        stats[bucket] += 1
        if name == 'SyncDefineData' and kind != OPAQUE:
            stats['sync_define_typed_fields'] += 1
        provenance = f'resolved: {resolved}' if resolved else f'raw: {raw}'
        if elem and clean_text(elem, users):
            provenance = f'element: {elem}'
        lines.extend([f'    // {provenance}',
                      f'    [System.Text.Json.Serialization.JsonPropertyName({json.dumps(label)})]'])
        # System.Text.Json defaults to a base64 string for byte[].
        if kind == 'byte[]':
            lines.append('    [System.Text.Json.Serialization.JsonConverter(typeof(ByteArrayConverter))]')
        lines.append(f'    public {kind} {prop} {{ get; set; }}')
    return '\n'.join([*lines, '}', ''])


def registry_data(declarations, api_names, api_ids, labels, users):
    routes, channels = {}, []
    for route, *columns in declarations.routes:
        api.validate_text(route, users, route=True)
        if api.classify(route) != 'gameplay' or route in routes:
            raise ValueError('Invalid protocol route')
        roles = []
        for names in columns:
            items = names.split('|') if names else []
            for name in items:
                api.validate_text(name, users)
                if name not in api_names:
                    raise ValueError('Missing protocol route declaration')
            roles.append([api_names[name] for name in items if api_names[name] is not None])
        if any(roles):
            routes[route] = roles
    for idx, ordinal, field, table, kind in declarations.channels:
        api.validate_text(field, users)
        api.validate_text(table, users)
        name = api_ids.get(idx)
        if name and labels[name].get(ordinal) == field:
            channels.append([name, field, table, DELTA_KINDS[kind]])
    return routes, channels


def emit_registries(routes, channels):
    lines = ["""namespace Recovered.Protocol;

public sealed record EndpointBinding(string Route, Type[] RequestTypes, Type[] ResponseTypes, Type[] ConnectionTypes);

public static class EndpointRegistry
{
    public static readonly IReadOnlyDictionary<string, EndpointBinding> Routes = Build();

    private static IReadOnlyDictionary<string, EndpointBinding> Build()
    {
        var routes = new Dictionary<string, EndpointBinding>(StringComparer.Ordinal);
        foreach (var binding in new EndpointBinding[]
        {"""]
    for route, roles in routes.items():
        root, action = route.split('/')
        # Relative routes are validated as data before embedding them in C#.
        route_code = f'{json.dumps(root)} + (char)47 + {json.dumps(action)}'
        arrays = ', '.join('new Type[] { ' + ', '.join(f'typeof({n})' for n in role) + ' }'
                           if role else 'Array.Empty<Type>()' for role in roles)
        lines.append(f'            new({route_code}, {arrays}),')
    lines.append("""        })
            routes.Add(binding.Route, binding);
        return new System.Collections.ObjectModel.ReadOnlyDictionary<string, EndpointBinding>(routes);
    }
}

public sealed record DeltaChannelBinding(Type DtoType, string JsonPropertyName, string SaveTable, string MatchKind);

public static class DeltaChannelRegistry
{
    public static readonly IReadOnlyList<DeltaChannelBinding> Channels = Array.AsReadOnly(new DeltaChannelBinding[]
    {""")
    for name, *values in channels:
        data = ', '.join(map(json.dumps, values))
        lines.append(f'        new(typeof({name}), {data}),')
    return '\n'.join([*lines, '    });', '}', ''])


def generate(stage, pins, groups, audit, collections, declarations=None, *, contract=None):
    stats = Counter(compiler_generated_skipped=0, sync_define_redacted_omitted=0,
                    sync_define_filtered_omitted=0, sync_define_classes=1, sync_define_typed_fields=0,
                    **dict.fromkeys(FIELD_COUNTS, 0))
    files = {'SyncDefineDto.cs': [('SyncDefineData', sync_fields(audit, stats))]}
    siblings = {'SyncDefineData': 'SyncDefineData', 'Defines.SyncConstDefineData.SyncDefineData': 'SyncDefineData'}
    api_names, api_ids = {}, {}
    for prefix, (tag, filename) in GROUPS.items():
        files[filename] = []
        for idx, full, fields in groups[prefix]:
            if prefix == 'api':
                api_names[full] = None
            if api.excluded(full):
                continue
            if any(c in full for c in '<>`'):
                stats['compiler_generated_skipped'] += 1
                continue
            name = f'{identifier(tag, full)}_{idx}'
            # Four types occur in both catalogs. Use the API class for shared references.
            siblings.setdefault(full, name)
            files[filename].append((name, fields))
            if prefix == 'api':
                api_names[full], api_ids[idx] = name, name
        stats[prefix + '_classes'] = len(files[filename])
    users = api.usernames()
    declarations = declarations or Declarations({}, {}, {}, {}, [], [])
    seeds = (fields for _, filename in GROUPS.values() for _, fields in files[filename])
    companions, enums = collect_companions(seeds, siblings, declarations, collections, users)
    files[COMPANIONS] = list(companions.values())
    siblings.update((full, name) for full, (name, _) in companions.items())
    enum_names = {full: name for full, (name, _, _) in enums.items()}
    labels = {name: {} for name in api_ids.values()}
    for filename, classes in files.items():
        source = ['namespace Recovered.Protocol;\n']
        if filename == COMPANIONS:
            source.extend(text for _, text, _ in enums.values())
        source.extend(emit_class(name, fields, siblings, collections, stats,
                                 enum_names, labels.get(name)) for name, fields in classes)
        (stage / filename).write_text('\n'.join(source), encoding='utf-8')
    routes, channels = registry_data(declarations, api_names, api_ids, labels, users)
    (stage / REGISTRIES).write_text(emit_registries(routes, channels), encoding='utf-8')
    (stage / 'CheckProtocol.cs').write_text(CHECK, encoding='utf-8')
    shutil.copyfile(TEMPLATE, stage / PROJECT)
    stats.update(companion_classes=len(companions), companion_enums=len(enums),
                 registered_endpoints=len(routes), registered_delta_channels=len(channels))
    stats['total_classes'] = sum(map(len, files.values()))
    stats['typed_fields'] = sum(stats[bucket] for bucket in FIELD_COUNTS[:-1])
    stats['total_fields'] = stats['typed_fields'] + stats['opaque_json_fields']
    if contract is not None:
        contract.update(enums={name: entry for name, _, entry in enums.values()},
                        routes=routes, channels=channels)
    return dict(pins, **stats, errors=[])


CHECK = """using System.Text.Json;
using System.Text.Json.Serialization;
using System.Reflection;
using Recovered.Protocol;

if (args.Length != 10) return 2;
var samples = new Dictionary<Type, object>
{
    [typeof(int)] = 37, [typeof(long)] = 37L, [typeof(uint)] = 37U, [typeof(ulong)] = 37UL,
    [typeof(float)] = 1.5f, [typeof(double)] = 2.5, [typeof(bool)] = true,
    [typeof(byte)] = (byte)37, [typeof(sbyte)] = (sbyte)37, [typeof(short)] = (short)37,
    [typeof(ushort)] = (ushort)37, [typeof(char)] = 'A', [typeof(string)] = "sample",
    [typeof(DateTime)] = new DateTime(2026, 1, 1, 0, 0, 0, DateTimeKind.Utc)
};
var assembly = typeof(SyncDefineData).Assembly;
var types = assembly.GetTypes().Where(t => t.Namespace == "Recovered.Protocol").ToArray();
var dtoTypes = types.Where(t => t.IsClass && t.GetConstructor(Type.EmptyTypes) != null)
    .ToDictionary(t => t, _ => (byte)0);
var enumTypes = types.Where(t => t.IsEnum).ToArray();
var enums = new Dictionary<string, object>(StringComparer.Ordinal);
foreach (var type in enumTypes)
{
    var zero = Activator.CreateInstance(type);
    var sample = Enum.GetValues(type).Cast<object>().FirstOrDefault(value => !Equals(value, zero))
        ?? throw new InvalidOperationException("Missing nonzero enum sample");
    if (!Equals(sample, JsonSerializer.Deserialize(JsonSerializer.Serialize(sample, type), type)))
        throw new InvalidOperationException(type.Name);
    samples.Add(type, sample);
    enums.Add(type.Name, new {
        underlying = Enum.GetUnderlyingType(type).FullName,
        members = Enum.GetNames(type).ToDictionary(n => n, n => Enum.Format(type, Enum.Parse(type, n), "D"))
    });
}
using var sampleDoc = JsonDocument.Parse(@"{""v"":1}");
int fields = 0, typed = 0, dtoRefs = 0, arrays = 0, enumFields = 0, opaque = 0;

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
            else if (dtoTypes.TryGetValue(elemType, out _))
            {
                var arr = Array.CreateInstance(elemType, depth == 0 ? 1 : 0);
                if (depth == 0) arr.SetValue(Build(elemType, 1), 0);
                prop.SetValue(instance, arr);
            }
            else throw new InvalidOperationException("Unexpected array element type");
        }
        else if (!dtoTypes.TryGetValue(prop.PropertyType, out _))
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
        {
            VerifyScalar(name, sample, expected, actual);
            if (prop.PropertyType.IsEnum)
            {
                if (jsonProp.ValueKind != JsonValueKind.Number)
                    throw new InvalidOperationException(name);
                if (depth == 0) enumFields++;
            }
        }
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

foreach (var (type, _) in dtoTypes)
{
    var instance = Build(type, 0);
    var json = JsonSerializer.Serialize(instance, type);
    using var doc = JsonDocument.Parse(json);
    var copy = JsonSerializer.Deserialize(json, type) ?? throw new InvalidOperationException();
    Verify(type, instance, copy, doc.RootElement, 0);
}

var routes = new Dictionary<string, string[][]>(StringComparer.Ordinal);
foreach (var (route, binding) in EndpointRegistry.Routes)
{
    var roles = new[] { binding.RequestTypes, binding.ResponseTypes, binding.ConnectionTypes };
    if (route != binding.Route || roles.Any(role => role == null)
        || !roles.SelectMany(role => role).Any()
        || roles.SelectMany(role => role).Any(type => type == null || type.Assembly != assembly
                                                    || !dtoTypes.TryGetValue(type, out _)))
        throw new InvalidOperationException("Invalid route binding");
    routes.Add(route, roles.Select(role => role.Select(type => type.Name).ToArray()).ToArray());
}

var channels = new List<string[]>();
foreach (var binding in DeltaChannelRegistry.Channels)
{
    if (binding.DtoType == null || !dtoTypes.TryGetValue(binding.DtoType, out _)
        || binding.DtoType.GetProperties().Count(prop =>
            prop.GetCustomAttribute<JsonPropertyNameAttribute>()?.Name == binding.JsonPropertyName) != 1)
        throw new InvalidOperationException("Invalid delta binding");
    channels.Add(new[] { binding.DtoType.Name, binding.JsonPropertyName, binding.SaveTable, binding.MatchKind });
}

if (!args.SequenceEqual(new[] { dtoTypes.Count.ToString(), fields.ToString(), typed.ToString(),
                                dtoRefs.ToString(), arrays.ToString(), enumFields.ToString(),
                                opaque.ToString(), enums.Count.ToString(), routes.Count.ToString(),
                                channels.Count.ToString() }))
    return 1;
Console.WriteLine(JsonSerializer.Serialize(new { enums, routes, channels }));
return 0;

sealed class ByteArrayConverter : JsonConverter<byte[]>
{
    public override byte[] Read(ref Utf8JsonReader reader, Type type, JsonSerializerOptions options)
        => JsonSerializer.Deserialize<List<byte>>(ref reader, options)!.ToArray();

    public override void Write(Utf8JsonWriter writer, byte[] value, JsonSerializerOptions options)
        => JsonSerializer.Serialize(writer, value.ToList(), options);
}
"""


FIXED_REGISTRY_LINES = {
    REGISTRIES: {
        'public sealed record EndpointBinding(string Route, Type[] RequestTypes, Type[] ResponseTypes, Type[] ConnectionTypes);',
        'public static class EndpointRegistry',
        'public static readonly IReadOnlyDictionary<string, EndpointBinding> Routes = Build();',
        'private static IReadOnlyDictionary<string, EndpointBinding> Build()',
        'var routes = new Dictionary<string, EndpointBinding>(StringComparer.Ordinal);',
        'foreach (var binding in new EndpointBinding[]',
        'return new System.Collections.ObjectModel.ReadOnlyDictionary<string, EndpointBinding>(routes);',
    },
    'CheckProtocol.cs': {'foreach (var (route, binding) in EndpointRegistry.Routes)'},
}


def validate_sources(stage):
    users = api.usernames()
    for filename in SOURCES:
        source = (stage / filename).read_text(encoding='utf-8')
        # Only the fixed provenance comment delimiters may contain slashes.
        text = re.sub(r'^    // (?:resolved|raw|element): ', '', source, flags=re.M)
        # Allow the required fixed registry schema labels only in their exact code lines.
        fixed = FIXED_REGISTRY_LINES.get(filename, ())
        text = '\n'.join(line.replace('Endpoint', '') if line.strip() in fixed else line
                         for line in text.splitlines())
        api.validate_text(text, users)
        for line in text.splitlines():
            if api.excluded(line.strip()):
                raise ValueError('Unsafe protocol source')
        if filename == REGISTRIES:
            for root, action in re.findall(r'"([^"]*)" \+ \(char\)47 \+ "([^"]*)"', text):
                api.validate_text(root + '/' + action, users, route=True)
        if filename == COMPANIONS:
            for member in re.findall(r'^    @(\w+) = ', text, flags=re.M):
                api.validate_text(member, users)


def validate_verified(stage, stats):
    saved = json.loads((stage / VERIFIED).read_bytes())
    if (not strict_json_equal(saved, stats) or saved['errors']
            or saved['dll_sha256'] != sha256((stage / DLL).read_bytes()).hexdigest()):
        raise ValueError('Invalid protocol verification')
    class_keys = ('api_classes', 'player_state_classes', 'sync_define_classes', 'companion_classes')
    counts = {k: exact_nonneg_int(saved, k) for k in
              (*class_keys, *CHECK_COUNTS, *FIELD_COUNTS, *VERIFIED_COUNTS)}
    if (sum(counts[k] for k in class_keys) != counts['total_classes']
            or sum(counts[k] for k in FIELD_COUNTS[:-1]) != counts['typed_fields']
            or sum(counts[k] for k in FIELD_COUNTS) != counts['total_fields']
            or any(counts[k] != counts[v] for k, v in VERIFIED_COUNTS.items())):
        raise ValueError('Invalid protocol verification counts')
    users = api.usernames()
    for key, value in saved.items():
        # These required digest labels contain "sha256". No values are exempt.
        if key not in ('declarations_sha256', 'collections_sha256', 'metadata_db_sha256', 'dll_sha256',
                       'registered_endpoints', 'verified_endpoints'):
            api.validate_text(key, users)
        for s in api.strings(value, keys=True):
            api.validate_text(s, users)


def verify_roundtrip(stage, stats, contract, env=None):
    counts = [str(exact_nonneg_int(stats, key)) for key in CHECK_COUNTS]
    result = subprocess.run(['dotnet', DLL, *counts], cwd=stage, env=env, check=True,
                            stdout=subprocess.PIPE, text=True, encoding='utf-8')
    if not strict_json_equal(json.loads(result.stdout), contract):
        raise ValueError('Protocol compiled enum or binding mismatch')


def stage_outputs(stage, pins, groups, audit, collections, declarations=None):
    contract = {}
    stats = generate(stage, pins, groups, audit, collections, declarations, contract=contract)
    validate_sources(stage)
    env = dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1')
    subprocess.run(['dotnet', 'build', PROJECT, '-c', 'Release', '--nologo',
                    f'-p:RestoreSources={stage.resolve()}', '-p:DebugType=None', '-p:UseAppHost=false'],
                   cwd=stage, env=env, check=True)
    for filename in (DLL, CONFIG):
        shutil.copyfile(stage / 'bin/Release/net6.0' / filename, stage / filename)
    verify_roundtrip(stage, stats, contract, env)
    stats.update(dll_sha256=sha256((stage / DLL).read_bytes()).hexdigest(),
                 **{verified: stats[count] for verified, count in VERIFIED_COUNTS.items()})
    (stage / VERIFIED).write_text(json.dumps(stats, indent=2) + '\n', encoding='utf-8')
    validate_sources(stage)
    validate_verified(stage, stats)
    return stats


def build():
    fingerprints, pins, groups, audit, collections, declarations = read_inputs()
    root = api.OUT / 'recovery'
    dest = root / 'protocol'
    with tempfile.TemporaryDirectory(dir=root, prefix='.protocol-') as tmp:
        stage = Path(tmp)
        stats = stage_outputs(stage, pins, groups, audit, collections, declarations)
        if read_inputs()[0] != fingerprints:
            raise ValueError('Protocol snapshot changed during build')
        dest.mkdir(exist_ok=True)
        api.publish_atomic_set([(stage / name, dest / name) for name in OUTPUTS])
    return stats


if __name__ == '__main__':
    print(json.dumps(build(), indent=2))
