"""Build the offline, declaration-only API catalog. Name matches imply no runtime calls.

Input type and member counts include inherited declarations. Unresolved fields
keep the original Type# in raw_type and a NULL resolved_type. Nested DTOs use
their declaring owner, never an endpoint candidate from the old JSON export.
"""
from collections import Counter, defaultdict
from contextlib import closing
import csv
import getpass
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import tempfile

from base_trace import (CATALOG_PATH, METADATA, OUT, VERSION, _definitions, compare,
                        metadata_extract, recover_media_and_ui)


# Reuse the same pure v31 reader, extraction rules and rollback implementation.
extract = _definitions('metadata_extract', 'API_NS', 'normalize', 'category', 'catalogs',
                       'compressed_uint', 'decode', struct=struct,
                       re=re, json=json, defaultdict=defaultdict, EXCLUDED=metadata_extract.EXCLUDED,
                       SENSITIVE=metadata_extract.SENSITIVE)
publish_atomic_set = recover_media_and_ui.publish_atomic_set
readonly = recover_media_and_ui.readonly
SCHEMA = Path(__file__).parent / 'offline_server/schema.sql'
DATABASE = 'api_catalog.sqlite3'
CSV = 'api_endpoints.csv'
SUMMARY = 'api_catalog_summary.json'
OUTPUTS = DATABASE, CSV, SUMMARY
EXTRA = re.compile(r'aes|key|buy[_-]?stone|(?:^|[/_.-])pay(?:[/_.-]|$)', re.I)
ROUTE = re.compile(r'[a-z][a-z0-9_-]*/[a-z][a-z0-9_-]*', re.I)
NON_ROUTES = frozenset(('application', 'text', 'image', 'multipart', 'audio', 'video',
                        'font', 'anchor_base', 'disgaea', 'equipment_house', 'innocent_farm',
                        'innocent_set_btn', 'item_case03', 'lift_button_case', 'mission_board',
                        'node', 'office', 'tubo_case'))
ROLES = ('request', 'response', 'connection')
END_COLUMNS = ('ordinal', 'literal', 'category', 'link_status', 'request_types',
               'response_types', 'connection_types', 'connections', 'controllers')


def excluded(s):
    return bool(s and (metadata_extract.EXCLUDED.search(s) or
                       metadata_extract.SENSITIVE.search(s) or EXTRA.search(s)))


def _getpass_user():
    try:
        return getpass.getuser()
    except Exception:
        return None


def usernames():
    return {s.casefold() for s in (Path.home().name, os.getenv('USERNAME'), os.getenv('USER'),
                                   _getpass_user()) if s}


def validate_text(s, users, *, route=False):
    """Only two-component relative route literals can contain slashes."""
    if not isinstance(s, str):
        return
    if (excluded(s) or any(user in s.casefold() for user in users)
            or '\\' in s or ('/' in s and not (route and ROUTE.fullmatch(s)))):
        raise ValueError('Unsafe catalog text')


def strings(value, *, keys=False):
    if isinstance(value, dict):
        for key, v in value.items():
            if keys:
                yield key
            yield from strings(v, keys=keys)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v, keys=keys)
    elif isinstance(value, str):
        yield value


def verify_index(db, meta):
    seen = set()
    for idx, image, name in db.execute('SELECT id,image,full_name FROM types'):
        if (idx in seen or idx not in meta.image or meta.image[idx] != image
                or meta.names[idx] != name):
            raise ValueError('Metadata type mismatch')
        seen.add(idx)
    if seen != meta.image.keys():
        raise ValueError('Incomplete metadata type index')
    if Counter(db.execute('SELECT type_id,name FROM methods')) != Counter(
            (m[1], meta.string(m[0])) for m in meta.methods):
        raise ValueError('Metadata method index mismatch')


def read_inputs():
    """Read from a single set of bytes and fingerprint even the unpinned sidecars."""
    dest, src = OUT / 'recovery', OUT / 'extracted'
    paths = dict(code=OUT / 'code.json', catalog=CATALOG_PATH, metadata=METADATA,
                 declarations=dest / 'declarations.json', listing=dest / 'declarations.txt',
                 extraction=src / 'extract_summary.json', evidence=dest / 'field_evidence.csv',
                 api=src / 'api_catalog.json', state=src / 'player_state.json',
                 literals=src / 'strings_categorized.json', schema=SCHEMA)
    data = {k: p.read_bytes() for k, p in paths.items()}
    digests = {k: sha256(v).hexdigest() for k, v in data.items()}
    code, decl, summary = (json.loads(data[k]) for k in ('code', 'declarations', 'extraction'))
    pins = dict(catalog=digests['catalog'], metadata=digests['metadata'], version=VERSION,
                declarations_sha256=digests['listing'])
    if (code.get('version') != VERSION or code.get('dmm_catalog') != pins['catalog']
            or code.get('dmm_metadata_sha256') != pins['metadata']
            or any(decl.get(k) != pins[k] for k in ('catalog', 'metadata', 'declarations_sha256'))
            or summary.get('metadata_sha256') != pins['metadata']):
        raise ValueError('Snapshot pin mismatch')
    return data, digests, pins


def verify_snapshot(meta, expected):
    with closing(readonly(OUT / 'extracted/metadata.sqlite3')) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        verify_index(db, meta)
    if read_inputs()[1] != expected:
        raise ValueError('Snapshot changed during catalog build')


def load_catalogs(data, meta):
    api, state = (json.loads(data[k]) for k in ('api', 'state'))
    literals = json.loads(data['literals'])['api_endpoints']
    raw = [s for _, s in meta.literals() if extract.category(s) == 'api_endpoints']
    if (len(api), len(state), len(literals)) != (1530, 101, 399):
        raise ValueError('Incomplete 4.6.4 extraction')
    if literals != raw or (api, state) != extract.catalogs(meta, raw):
        raise ValueError('Extracted catalogs disagree with raw metadata')
    return api, state, literals


def inferences(data):
    found = {}
    for row in csv.DictReader(io.StringIO(data.decode('utf-8-sig'))):
        if row['accepted'] != 'True':
            continue
        idx, candidate = int(row['index']), row['candidate']
        if idx in found and found[idx] != candidate:
            raise ValueError('Conflicting accepted type evidence')
        found[idx] = candidate
    return {i: t for i, t in found.items() if t and not t.startswith('Type#') and not excluded(t)}


def resolve(raw, accepted):
    if not raw or excluded(raw):
        return None, 'unresolved'
    if not raw.startswith('Type#'):
        return raw, 'direct'
    candidate = accepted.get(int(raw[5:]))
    if candidate and not excluded(candidate) and not candidate.startswith('Type#'):
        return candidate, 'inferred'
    return None, 'unresolved'


def identity(row):
    ns, _, name = row['full_name'].rpartition('.')
    owner, sep, leaf = name.rpartition('+')
    for role in ROLES:
        suffix = role.title() + 'Data'
        if leaf.endswith(suffix):
            stem = leaf.removesuffix(suffix)
            if not stem and sep:
                stem = owner.removesuffix('ConnectionData')
            elif sep:
                # A named nested type is scoped to its declaring type.
                ns = ns + '.' + owner if ns else owner
            return ns, extract.normalize(stem), role
    if not sep and 'Cloverlab.ConnectionDatas.ConnectionBase' in row['inheritance'][1:]:
        return ns, extract.normalize(name), 'connection'
    if not sep:
        for namespace, suffix in (('Request', 'Request'), ('Request', 'Connection'),
                                  ('Response', 'Response')):
            if ns == namespace and leaf.endswith(suffix) and len(leaf) > len(suffix):
                return ns, extract.normalize(leaf.removesuffix(suffix)), suffix.lower()
    return ns, '', 'other'


def pair_types(types):
    groups = defaultdict(dict)
    for idx, _, ns, stem, role, *_ in types:
        if not stem or role not in ROLES:
            continue
        roles = groups[ns, stem]
        # Never select a winner among duplicate normalized names.
        roles[role] = idx if role not in roles else None
    for (ns, stem), roles in sorted(groups.items()):
        if len(roles) >= 2 and None not in roles.values():
            yield ns, stem, *(roles.get(k) for k in ROLES)


def classify(literal):
    path = literal.lower().lstrip('/')
    root, _, action = path.partition('/')
    if root in NON_ROUTES or root == 'api':
        return 'mime_or_non_endpoint'
    if (root in {'ad', 'ads', 'adjust', 'advertisement', 'admob'} or
            action.startswith(('ad_', 'ads_')) or excluded(literal)):
        return 'ads_payment_excluded'
    if not ROUTE.fullmatch(literal):
        return 'mime_or_non_endpoint'
    return 'debug' if root == 'debug' else 'gameplay'


def expansion_matches(types):
    """Index only exact top-level names in the new match families."""
    full_stems, actions = defaultdict(lambda: defaultdict(list)), defaultdict(lambda: defaultdict(list))
    full_roles = {'Request': 'request', 'Response': 'response', 'Cloverlab.ConnectionDatas': 'connection'}
    for _, full, ns, *_ in types:
        _, _, leaf = full.rpartition('.')
        if '+' in leaf or any(c in full for c in '<>`') or excluded(full):
            continue
        stem = extract.normalize(leaf)
        if ns in full_roles:
            full_stems[stem][full_roles[ns]].append(full)
        if ns in ('ConnectionData', 'Cloverlab.ConnectionDatas'):
            actions[stem]['connection'].append(full)
        for suffix, suffix_role in (('RequestData', 'request'), ('ResponseData', 'response'),
                                    ('Request', 'request'), ('Response', 'response'),
                                    ('Connection', 'connection')):
            if not leaf.endswith(suffix) or len(leaf) == len(suffix):
                continue
            if suffix.endswith('Data') or (ns, suffix) in (
                    ('Request', 'Request'), ('Request', 'Connection'), ('Response', 'Response')):
                actions[extract.normalize(leaf.removesuffix(suffix))][suffix_role].append(full)
    return full_stems, actions


def endpoint_rows(literals, types, meta):
    types = list(types)
    full_stems, actions = expansion_matches(types)
    gameplay = {literal for literal in literals if classify(literal) == 'gameplay'}
    route_counts = Counter(map(extract.normalize, gameplay))
    action_counts = Counter(extract.normalize(literal.partition('/')[2]) for literal in gameplay)
    matches = defaultdict(lambda: defaultdict(list))
    for _, full, ns, stem, role, *_ in types:
        if role not in ROLES or excluded(full):
            continue
        if stem:
            matches[stem][role].append(full)
        top = full.rpartition('.')[2].partition('+')[0]
        if (ns in {'ConnectionData', 'Cloverlab.ConnectionDatas'}
                and top.startswith('Connect') and not top.startswith('Connection')):
            alt = extract.normalize(top.removeprefix('Connect').removesuffix('ConnectionData'))
            if alt:
                matches[alt][role].append(full)
    for i in meta.game:
        full = meta.names[i]
        name = full.rpartition('.')[2]
        if '+' in name or excluded(full):
            continue
        match = re.fullmatch(r'(.+)(Api|Controller|Connection)', name, re.I)
        if match:
            column = 'controllers' if match[2].lower() == 'controller' else 'connections'
            matches[extract.normalize(match[1])][column].append(full)
    for i, literal in enumerate(literals):
        category = classify(literal)
        status, links = 'non_gameplay', {}
        if category == 'gameplay':
            stem = extract.normalize(literal)
            links = matches.get(stem, {})
            if not any(links.get(k) for k in ROLES):
                extra = full_stems.get(stem) if route_counts[stem] == 1 else None
                action = literal.partition('/')[2]
                normalized = extract.normalize(action)
                if (not extra and len([part for part in action.split('_') if part]) >= 2
                        and action_counts[normalized] == 1):
                    extra = actions.get(normalized)
                if extra:
                    links = {**links, **extra}
            status = ('linked_dto' if any(links.get(k) for k in ROLES) else
                      'linked_connection' if links.get('connections') else
                      'linked_controller_only' if links.get('controllers') else 'literal_only')
        # Both long category labels trigger the shared filter (even "endpoint"
        # contains "dpoint"). Persist safe codes, never an excluded literal.
        if category == 'ads_payment_excluded':
            category, literal = 'excluded', None
        elif category == 'mime_or_non_endpoint':
            category = 'non_route'
            if excluded(literal) or not ROUTE.fullmatch(literal):
                literal = None
        yield (i, literal, category, status,
               *('|'.join(sorted(set(links.get(k, ())))) for k in (*ROLES, 'connections', 'controllers')))


def save_tables(sql):
    sql = re.sub(r'--[^\n]*|/\*.*?\*/', '', sql, flags=re.S)
    return set(re.findall(r'(?im)^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?'
                          r'["\[]?(t_\w+)["\]]?\s*\(', sql))


def delta(name, tables):
    if name == 'update_t_data':
        return None, 'wrapper', 'wrapper_common_response'
    if not name.startswith(('t_', 'after_')):
        return None
    base = name.removeprefix('after_')
    if base in tables:
        return base, 'mapped', 'exact_table'
    if base.startswith('t_'):
        if base.endswith('ies') and base[:-3] + 'y' in tables:
            return base[:-3] + 'y', 'normalized_mapped', 'plural_table'
        if base.endswith('s') and not base.endswith('ss') and base[:-1] in tables:
            return base[:-1], 'normalized_mapped', 'plural_table'
        if base.endswith(('_id', '_ids')) and base.rpartition('_')[0] in tables:
            return base.rpartition('_')[0], 'normalized_mapped', 'id_ref_table'
    return None, 'unmapped', 'unmapped'


def members(row, key):
    return [m for m in row.get(key, []) if not any(map(excluded, strings(m)))]


def catalog_rows(rows, accepted):
    types, fields = [], []
    for row in rows:
        name, idx = row['full_name'], row['type_id']
        if excluded(name) or any(map(excluded, row['inheritance'])):
            continue
        ns, stem, role = identity(row)
        if excluded(stem):
            continue
        types.append((idx, name, ns, stem, role,
                      json.dumps(members(row, 'properties'), ensure_ascii=False),
                      json.dumps(members(row, 'methods'), ensure_ascii=False)))
        for ordinal, field in enumerate(row['fields']):
            if any(map(excluded, strings(field))):
                continue
            raw = field['type_name']
            fields.append((idx, ordinal, field['declared_by'], field['name'], raw,
                           *resolve(raw, accepted)))
    return types, fields


def insert_catalog(db, prefix, types, fields, stats):
    db.executescript(f"""
        CREATE TABLE {prefix}_types(
            type_id INTEGER PRIMARY KEY, full_name TEXT, namespace TEXT, stem TEXT, role TEXT,
            properties_json TEXT, methods_json TEXT);
        CREATE TABLE {prefix}_fields(
            type_id INTEGER REFERENCES {prefix}_types, ordinal INTEGER, declared_by TEXT,
            name TEXT, raw_type TEXT, resolved_type TEXT, resolution_source TEXT,
            PRIMARY KEY(type_id, ordinal));
    """)
    db.executemany(f'INSERT INTO {prefix}_types VALUES(?,?,?,?,?,?,?)', types)
    db.executemany(f'INSERT INTO {prefix}_fields VALUES(?,?,?,?,?,?,?)', fields)
    counts = Counter(row[-1] for row in fields)
    stats[prefix + '_types'] = len(types)
    stats[prefix + '_fields_total'] = len(fields)
    for source in ('direct', 'inferred', 'unresolved'):
        stats[prefix + '_fields_' + source] = counts[source]
    stats[prefix + '_fields_typed'] = counts['direct'] + counts['inferred']


def populate(db, pins, catalogs, accepted, meta, tables):
    api, state, literals = catalogs
    stats = dict(pins, input_api_types=len(api), input_player_state_types=len(state), errors=[])
    db.execute('PRAGMA foreign_keys=ON')
    at, af = catalog_rows(api, accepted)
    insert_catalog(db, 'api', at, af, stats)
    insert_catalog(db, 'player_state', *catalog_rows(state, accepted), stats)
    db.executescript("""
        CREATE TABLE source(catalog TEXT, metadata TEXT, version TEXT, declarations_sha256 TEXT);
        CREATE TABLE api_pairs(
            namespace TEXT, stem TEXT, request_id INTEGER REFERENCES api_types,
            response_id INTEGER REFERENCES api_types, connection_id INTEGER REFERENCES api_types,
            PRIMARY KEY(namespace, stem));
        CREATE TABLE api_endpoints(
            ordinal INTEGER PRIMARY KEY, literal TEXT, category TEXT, link_status TEXT,
            request_types TEXT, response_types TEXT, connection_types TEXT,
            connections TEXT, controllers TEXT);
        CREATE TABLE delta_channels(
            type_id INTEGER, ordinal INTEGER, field_name TEXT, table_name TEXT, status TEXT, match_kind TEXT,
            PRIMARY KEY(type_id, ordinal), FOREIGN KEY(type_id, ordinal) REFERENCES api_fields);
    """)
    db.execute('INSERT INTO source VALUES(:catalog,:metadata,:version,:declarations_sha256)', pins)
    pairs = list(pair_types(at))
    db.executemany('INSERT INTO api_pairs VALUES(?,?,?,?,?)', pairs)
    endpoints = list(endpoint_rows(literals, at, meta))
    db.executemany('INSERT INTO api_endpoints VALUES(?,?,?,?,?,?,?,?,?)', endpoints)
    # Keep all API occurrences, including request identifiers and wrapper DTOs.
    # Consumers can join by type_id and filter by role or namespace.
    channels = [(idx, pos, name, *result) for idx, pos, _, name, *_ in af
                if (result := delta(name, tables))]
    db.executemany('INSERT INTO delta_channels VALUES(?,?,?,?,?,?)', channels)
    exact = [c[2] for c in channels if c[-1] == 'exact_table']
    mapped = [c[2] for c in channels if c[-1] in ('exact_table', 'plural_table', 'id_ref_table')]
    wrappers = sum(c[-1] == 'wrapper_common_response' for c in channels)
    roles = Counter(row[4] for row in at)
    for role in ROLES:
        stats[role + '_types'] = roles[role]
    statuses = Counter(e[3] for e in endpoints)
    categories = Counter(e[2] for e in endpoints)
    linked = {s + '_endpoints': statuses[s] for s in
              ('linked_dto', 'linked_connection', 'linked_controller_only')}
    stats.update(paired_stems=len(pairs),
                 request_response_stems=sum(r is not None and s is not None for _, _, r, s, _ in pairs),
                 total_endpoint_literals=len(endpoints), gameplay_endpoints=categories['gameplay'],
                 linked_gameplay_endpoints=sum(linked.values()), **linked,
                 literal_only_gameplay_endpoints=statuses['literal_only'],
                 non_gameplay_literals=statuses['non_gameplay'],
                 categories=dict(categories), link_statuses=dict(statuses), save_t_tables=len(tables),
                 delta_fields_total=len(channels),
                 delta_fields_mapped=len(exact), delta_fields_normalized_mapped=len(mapped),
                 delta_fields_wrapper=wrappers,
                 delta_distinct_fields_total=len({c[2] for c in channels}),
                 delta_distinct_fields_mapped=len(set(exact)),
                 delta_distinct_fields_normalized_mapped=len(set(mapped)))
    if not (len(exact) <= len(mapped) <= len(channels) - wrappers
            and len(set(exact)) <= len(set(mapped)) <= stats['delta_distinct_fields_total']):
        stats['errors'].append('Delta count mismatch')
    if len(tables) != 50:
        stats['errors'].append('Unexpected save table count')
    if (len(endpoints) != len(literals)
            or len(endpoints) - statuses['non_gameplay'] != categories['gameplay']
            or stats['linked_gameplay_endpoints'] + statuses['literal_only'] != categories['gameplay']):
        stats['errors'].append('Literal count mismatch')
    return stats


def validate_staged(stage, stats):
    """Check actual stored values, including decoded member text and CSV cells."""
    users = usernames()
    summary = json.loads((stage / SUMMARY).read_bytes())
    if summary != stats or summary['errors']:
        raise ValueError('Invalid summary')
    # These exact fixed labels contain "sha256" or "dpoint". Never exempt values.
    fixed = {'declarations_sha256', 'evidence_sha256', 'schema_sha256',
             'total_endpoint_literals', 'gameplay_endpoints',
             'linked_gameplay_endpoints', 'literal_only_gameplay_endpoints',
             'linked_dto_endpoints', 'linked_connection_endpoints', 'linked_controller_only_endpoints'}
    for key, value in summary.items():
        if key not in fixed:
            validate_text(key, users)
        for s in strings(value, keys=True):
            validate_text(s, users)
    with closing(readonly(stage / DATABASE)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or list(db.execute(
                'PRAGMA foreign_key_check')):
            raise ValueError('Catalog integrity failure')
        for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            cur = db.execute('SELECT * FROM "' + table.replace('"', '""') + '"')
            columns = [col[0] for col in cur.description]
            for row in cur:
                for key, value in zip(columns, row):
                    if not isinstance(value, str):
                        continue
                    validate_text(value, users, route=table == 'api_endpoints' and key == 'literal')
                    if key.endswith('_json'):
                        for s in strings(json.loads(value)):
                            validate_text(s, users)
                    elif '|' in value:
                        for name in value.split('|'):
                            validate_text(name, users)
        with (stage / CSV).open(encoding='utf-8-sig', newline='') as stream:
            reader = csv.reader(stream)
            if tuple(next(reader, ())) != END_COLUMNS:
                raise ValueError('Invalid CSV header')
            for key in END_COLUMNS:
                validate_text(key, users)
            for cells, row in zip(reader, db.execute('SELECT * FROM api_endpoints ORDER BY ordinal'),
                                  strict=True):
                if cells != ['' if v is None else str(v) for v in row]:
                    raise ValueError('CSV differs from catalog')
                for key, value in zip(END_COLUMNS, cells):
                    validate_text(value, users, route=key == 'literal')


def stage_outputs(stage, pins, catalogs, accepted, meta, tables):
    with closing(sqlite3.connect(stage / DATABASE)) as db, db:
        stats = populate(db, pins, catalogs, accepted, meta, tables)
        if stats['errors']:
            raise ValueError('API catalog audit failed')
        rows = db.execute('SELECT * FROM api_endpoints ORDER BY ordinal')
        compare.write_csv(stage / CSV, (dict(zip(END_COLUMNS, row)) for row in rows), END_COLUMNS)
    (stage / SUMMARY).write_text(json.dumps(stats, indent=2) + '\n', encoding='utf-8')
    validate_staged(stage, stats)
    return stats


def build():
    data, fingerprints, pins = read_inputs()
    pins.update(evidence_sha256=fingerprints['evidence'], schema_sha256=fingerprints['schema'])
    meta = metadata_extract.Metadata(data['metadata'])
    verify_snapshot(meta, fingerprints)
    catalogs = load_catalogs(data, meta)
    accepted = inferences(data['evidence'])
    tables = save_tables(data['schema'].decode('utf-8-sig'))
    dest = OUT / 'recovery'
    with tempfile.TemporaryDirectory(dir=dest, prefix='.api-') as tmp:
        stage = Path(tmp)
        stats = stage_outputs(stage, pins, catalogs, accepted, meta, tables)
        verify_snapshot(meta, fingerprints)
        publish_atomic_set([(stage / name, dest / name) for name in OUTPUTS])
    return stats


if __name__ == '__main__':
    print(json.dumps(build(), indent=2))
