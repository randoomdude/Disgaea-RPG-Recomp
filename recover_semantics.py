"""Audit declaration types, name-based enum candidates, and master ID links."""

import ast
from collections import Counter, defaultdict
from contextlib import closing
import csv
from dataclasses import dataclass
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import tempfile
from types import SimpleNamespace
import uuid

from metadata31 import GAME, Metadata31, qualified


def _definitions(module, *names, **dependencies):
    """Load pure sibling definitions without executing UnityPy imports."""
    path = Path(__file__).with_name(module + '.py')
    tree = ast.parse(path.read_bytes(), filename=str(path))
    selected = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            selected[node.name] = node
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            selected[node.targets[0].id] = node
    tree.body = [selected[name] for name in names]
    scope = dict(__name__=module, **dependencies)
    exec(compile(tree, str(path), 'exec'), scope)
    return SimpleNamespace(**{name: scope[name] for name in names})


metadata_extract = _definitions(
    'metadata_extract', 'DEFAULT_DATA', 'EXCLUDED', 'SENSITIVE', 'compressed_uint', 'decode',
    'Metadata', Path=Path, re=re, struct=struct, GAME=GAME, qualified=qualified, Metadata31=Metadata31,
)
compare = _definitions('compare_dmm', 'DEFAULT_CACHE', 'OUT', Path=Path)
catalog_source = _definitions('snapshot', 'CATALOG')
publish_atomic_set = _definitions('recover_media_and_ui', 'publish_atomic_set',
                                  Path=Path, uuid=uuid).publish_atomic_set

VERSION = '4.6.4'
SYNC_OWNER = 'Defines.SyncConstDefineData.SyncDefineData'
RUNTIME_STATUS = 'unknown_server_runtime'
DB_NAME = 'semantics.sqlite3'
SUMMARY_NAME = 'semantics_summary.json'
SOURCE_COLUMNS = ('catalog', 'metadata', 'version', 'declarations_sha256')
ABSOLUTE_PATH = re.compile(r'[a-z]:[/\\]|(?<![\w./\\~-])[/\\]|\bfile:', re.I)
TOKENS = re.compile(r'[A-Z]+(?=[A-Z][a-z]|\d|[^A-Za-z0-9]|$)|[A-Z]?[a-z]+|\d+')
QUANTITY_TOKENS = frozenset('hp atk exp price sort num count rate level lv'.split())
CODE_TOKENS = frozenset('type kind code category enum mode state status flag'.split())
PLURALS = {word + 's': word for word in (CODE_TOKENS | {'value', 'attribute', 'rank'}) - {'category'}}
PLURALS['categories'] = 'category'
THIRD_PARTY_ENUM_PREFIXES = (
    'YamlDotNet.', 'Newtonsoft.', 'DG.', 'TMPro.', 'System.', 'UnityEngine.',
    'Mono.', 'CriWare.', 'Google.', 'Firebase.', 'AppsFlyer.', 'Adjust.',
)
ID_PRIORITIES = (
    'm_towerenemy', 'm_raidboss', 'm_enemy', 'm_stage', 'm_raidspecialstage',
    'm_boardstage', 'm_divisionbattlestage', 'm_itemshop', 'm_product', 'm_story',
    'm_storycharacter', 'm_gacha', 'm_gachagroup', 'm_gachabonuscategory', 'm_trophy',
)
# These two source fields refer to tower enemy definitions as well as normal enemies.
ALTERNATE_TARGETS = {
    ('m_enemyleaderskill', 'm_enemy_id', 'm_enemy'): ('m_towerenemy',),
    ('m_enemyaicommand', 'm_enemy_id', 'm_enemy'): ('m_towerenemy',),
}
EXPECTED = {
    'sync_define_fields': 1084, 'sync_define_properties': 1081, 'sync_define_methods': 1083,
    'populated_enums': 621, 'master_tables_scanned': 261, 'relationships_total': 227,
    'unresolved_links_total': 581, 'gameplay_constants_audited': 2525,
}


@dataclass(frozen=True)
class Inputs:
    out: Path = compare.OUT
    cache: Path = compare.DEFAULT_CACHE
    data: Path = metadata_extract.DEFAULT_DATA
    master: Path = Path('.local/database/disgaea.sqlite3')
    defaults: Path = Path('offline_server/data/sync_define_defaults.json')

    @property
    def destination(self):
        return self.out / 'recovery'

    def files(self):
        return {
            'code': self.out / 'code.json',
            'catalog': self.cache / catalog_source.CATALOG,
            'metadata': self.data / 'il2cpp_data/Metadata/global-metadata.dat',
            'declaration_pins': self.destination / 'declarations.json',
            'declarations': self.destination / 'declarations.txt',
            'evidence': self.destination / 'field_evidence.csv',
            'enums': self.out / 'extracted/enums.json',
            'constants': self.destination / 'gameplay/constants.csv',
            'defaults': self.defaults,
        }


def file_contents(inputs):
    return {name: path.read_bytes() for name, path in inputs.files().items()}


def verify_pins(contents):
    code = json.loads(contents['code'])
    if code.get('version') != VERSION:
        raise ValueError('Unexpected DMM version')
    source = {'version': VERSION}
    for name, key in (('catalog', 'dmm_catalog'), ('metadata', 'dmm_metadata_sha256')):
        digest = sha256(contents[name]).hexdigest()
        if code.get(key) != digest:
            raise ValueError(f'{name} pin mismatch')
        source[name] = digest
    source['declarations_sha256'] = sha256(contents['declarations']).hexdigest()
    declarations = json.loads(contents['declaration_pins'])
    if any(declarations.get(key) != source[key] for key in
           ('catalog', 'metadata', 'declarations_sha256')):
        raise ValueError('Declaration pins mismatch')
    return source


def is_excluded(value):
    return bool(value and (metadata_extract.EXCLUDED.search(value)
                           or metadata_extract.SENSITIVE.search(value)))


def public_name(value):
    return None if is_excluded(value) else value


def validate_public(values, label):
    """Validate dynamic values before they are encoded into any output format."""
    names = {Path.home().name, os.environ.get('USERNAME', ''), os.environ.get('USER', '')}
    usernames = [re.compile(rf'(?<![^\W_]){re.escape(name)}(?![^\W_])', re.I)
                 for name in names if name]

    def visit(value):
        if isinstance(value, str):
            if ABSOLUTE_PATH.search(value):
                raise ValueError(f'Absolute path in {label}')
            if any(pattern.search(value) for pattern in usernames):
                raise ValueError(f'Local username in {label}')
            if is_excluded(value):
                raise ValueError(f'Excluded or sensitive string in {label}')
        elif isinstance(value, dict):
            for key, item in value.items():
                visit(key)
                visit(item)
        elif isinstance(value, (tuple, list)):
            for item in value:
                visit(item)

    visit(values)


def tokens(name):
    return tuple(part.casefold() for part in TOKENS.findall(name))


def normalized(parts):
    return ''.join(PLURALS.get(part, part) for part in parts)


def leaf(name):
    return re.split(r'[.+]', name)[-1]


def prefix_keys(parts):
    return {normalized(parts[:end]) for end in range(1, len(parts) + 1)}


def csv_rows(contents):
    return csv.DictReader(io.StringIO(contents.decode('utf-8-sig'), newline=''))


def accepted_inferences(rows):
    accepted = {}
    for row in rows:
        if row['accepted'] != 'True':
            continue
        index = int(row['index'])
        candidate = row['candidate']
        if not candidate or candidate.startswith('Type#'):
            raise ValueError('Invalid accepted declaration type')
        if accepted.setdefault(index, candidate) != candidate:
            raise ValueError('Conflicting accepted declaration types')
    return accepted


def verify_sync_inferences(declarations, owner, fields, inferred):
    """The unpinned evidence CSV must agree with the pinned declaration export."""
    lines = declarations.decode('utf-8-sig').splitlines()
    heading = f'[{owner}] {SYNC_OWNER}'
    try:
        start = lines.index(heading) + 1
    except ValueError as exc:
        raise ValueError('SyncDefineData missing from pinned declarations') from exc
    for field, line in zip(fields, lines[start:start + len(fields)], strict=True):
        raw = field['type_name']
        kind, basis = type_resolution(raw, inferred)
        rendered = '~' + kind if basis == 'inferred' else raw
        former = metadata_extract.EXCLUDED.sub('[excluded]', f'    {rendered} {field["name"]};')
        if line != former:
            raise ValueError('SyncDefineData field evidence differs from pinned declarations')


def type_resolution(kind, inferred):
    if not kind:
        return None, 'unresolved'
    if not kind.startswith('Type#'):
        return kind, 'direct'
    candidate = inferred.get(int(kind[5:]))
    return (candidate, 'inferred') if candidate else (None, 'unresolved')


def getter_types(properties, methods, inferred):
    returns = defaultdict(set)
    for method in methods:
        if method['name'].startswith('get_') and not method['params']:
            result, _ = type_resolution(method['return_type'], inferred)
            if result and result != 'System.Void':
                returns[method['name'][4:]].add(result)
    getters = defaultdict(set)
    for prop in properties:
        result, _ = type_resolution(prop['getter_type'], inferred)
        if result and returns[prop['name']] == {result} and not is_excluded(prop['name']):
            getters[prop['name'].casefold()].add(result)
    return {name: next(iter(kinds)) for name, kinds in getters.items() if len(kinds) == 1}


JSON_TYPES = {bool: 'boolean', int: 'integer', float: 'number', str: 'string',
              list: 'array', dict: 'object', type(None): 'null'}


def sync_audit(fields, properties, methods, inferred, defaults, enum_index, master_index):
    getters = getter_types(properties, methods, inferred)
    rows = []
    families = set()
    withheld_families = set()
    for ordinal, field in enumerate(fields, 1):
        name = field['name']
        family = name.split('_')[0]
        families.add(family)
        kind, type_source = type_resolution(field['type_name'], inferred)
        if kind is None and name.casefold() in getters:
            kind, type_source = getters[name.casefold()], 'property_getter'
        safe_name = public_name(name)
        if not safe_name:
            withheld_families.add(family)
        keys = prefix_keys(tokens(safe_name)) if safe_name else ()
        has_default = name in defaults
        raw_type = field['type_name'] or ''
        rows.append(dict(
            ordinal=ordinal, field_name=safe_name, name_redacted=int(safe_name is None),
            prefix_family=public_name(family) if safe_name else None,
            metadata_type_index=int(raw_type[5:]) if raw_type.startswith('Type#') else None,
            resolved_type=public_name(kind), type_source=type_source,
            type_redacted=int(is_excluded(kind)), default_present=int(has_default),
            placeholder_type=JSON_TYPES[type(defaults[name])] if has_default else None,
            enum_candidates=candidates(enum_index, keys),
            master_candidates=candidates(master_index, keys),
            runtime_value_status=RUNTIME_STATUS,
        ))
    metrics = dict(
        sync_define_fields=len(fields), sync_define_properties=len(properties),
        sync_define_methods=len(methods),
        sync_define_typed=sum(row['type_source'] != 'unresolved' for row in rows),
        sync_define_defaults_matched=sum(row['default_present'] for row in rows),
        sync_define_families=len(families), sync_define_runtime_known=0,
        sync_define_names_redacted=sum(row['name_redacted'] for row in rows),
        sync_define_families_with_redactions=len(withheld_families),
    )
    return rows, families, metrics


def enum_inventory(export, meta):
    """Verify populated export rows against the pinned Assembly-CSharp declarations."""
    columns = ('type_id', 'full_name', 'underlying_type', 'member_name', 'value')
    supplied = [row for row in export if row['value'] is not None]
    keys = lambda rows: Counter(tuple(row[key] for key in columns) for row in rows)
    if any(type(row['value']) is not int for row in supplied) or keys(supplied) != keys(meta.enum_rows()):
        raise ValueError('Populated enum export differs from pinned metadata')

    ids = {row['type_id'] for row in supplied}
    if len(ids) != len({row['full_name'] for row in supplied}):
        raise ValueError('Ambiguous populated enum names')
    values = defaultdict(set)
    for row in supplied:
        name = row['full_name']
        if (is_excluded(name) or is_excluded(row['underlying_type'])
                or name.startswith(THIRD_PARTY_ENUM_PREFIXES)):
            continue
        # Compare integer codes only. Member labels are never part of the output.
        values[name].add(row['value'])
    return len(ids), values


def master_enum_stem(name):
    owner, separator, _ = name.partition('+')
    if separator:
        match = re.fullmatch(r'Master(.+)Data', leaf(owner), re.I)
        if match:
            return match[1]
    return None


def enum_names(name):
    """Return the leaf name and a nested name qualified by its master data owner."""
    parts = tokens(leaf(name))
    stem = master_enum_stem(name)
    if stem is not None:
        yield normalized(tokens(stem) + parts)
    yield normalized(parts)


def name_index(names, keys_for):
    index = defaultdict(set)
    for name in names:
        if not is_excluded(name):
            for key in keys_for(name):
                if key:
                    index[key].add(name)
    return index


def candidates(index, keys):
    return sorted({name for key in keys for name in index.get(key, ())})


def quote(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def open_readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    db.execute('PRAGMA query_only=ON')
    return db


def table_inventory(db):
    tables = {}
    for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB 'm_*' ORDER BY name"):
        if db.execute(f'SELECT 1 FROM {quote(name)} LIMIT 1').fetchone():
            tables[name] = db.execute(f'PRAGMA table_info({quote(name)})').fetchall()
    return tables


def enum_crosswalk(db, tables, enum_values, enum_index):
    rows = []
    integer_columns = 0
    owner_stems = {name: stem.casefold() for name in enum_values
                   if (stem := master_enum_stem(name)) is not None}
    strict_tables = {row[1] for row in db.execute('PRAGMA main.table_list') if row[5]}
    for table, schema in tables.items():
        table_stem = table.casefold().removeprefix('m_')
        for _, column, affinity, _, _, primary in schema:
            if column in ('_row', 'id') or primary:
                continue
            if table in strict_tables and affinity.upper() in {'TEXT', 'REAL', 'BLOB'}:
                continue
            parts = tokens(column)
            if not parts:
                continue
            key = normalized(parts)
            exact = enum_index.get(key, ())
            if not exact and ({parts[0], parts[-1]} & QUANTITY_TOKENS
                              and not set(parts) & CODE_TOKENS):
                continue
            # Require a whole-column name or an exact multi-token column suffix.
            # Generic one-token suffixes like "type" do not establish a match.
            suffixes = (normalized(parts[start:]) for start in range(1, len(parts) - 1))
            matches = set(exact) | set(candidates(enum_index, suffixes))
            quoted = quote(column)
            values = {value for value, in db.execute(
                f'SELECT DISTINCT {quoted} FROM {quote(table)} WHERE {quoted} IS NOT NULL'
            )}
            if not values or any(type(value) is not int for value in values):
                continue
            integer_columns += 1
            if is_excluded(table) or is_excluded(column):
                continue
            for name in sorted(matches):
                if owner_stems.get(name, table_stem) != table_stem:
                    continue
                covered = values & enum_values[name]
                extra = values - enum_values[name]
                if not covered:
                    classification = 'disjoint_or_shifted'
                elif extra:
                    classification = 'superset_with_extra_db_codes'
                else:
                    classification = 'exact_subset'
                rows.append(dict(
                    enum_name=name, master_table=table, column_name=column,
                    match_basis='exact_column_name' if name in exact else 'exact_column_suffix',
                    db_distinct_count=len(values), covered_db_count=len(covered),
                    covered_db_values=sorted(covered), extra_db_values=sorted(extra),
                    unused_enum_values=sorted(enum_values[name] - values),
                    classification=classification,
                ))
    return rows, integer_columns


def id_hits(db, tables, missing_ids):
    priority = {table: rank for rank, table in enumerate(ID_PRIORITIES)}
    hits = defaultdict(list)
    for table in sorted(tables, key=lambda name: (priority.get(name, len(priority)), name)):
        if 'id' not in {column[1] for column in tables[table]}:
            continue
        found = {value for value, in db.execute(f'SELECT DISTINCT id FROM {quote(table)}')
                 if type(value) is int and value in missing_ids}
        for value in found:
            hits[value].append(table)
    return hits


def unresolved_audit(db, tables):
    links = db.execute('SELECT source_table, source_field, source_id, missing_id '
                       'FROM unresolved_links ORDER BY source_table, source_field, source_id, missing_id').fetchall()
    relations = db.execute('SELECT source_table, source_field, target_table, unresolved '
                           'FROM relationships').fetchall()
    targets = {(table, field): target for table, field, target, _ in relations}
    expected = {(table, field): count for table, field, _, count in relations if count}
    actual = Counter((table, field) for table, field, _, _ in links)
    if len(targets) != len(relations) or expected != actual:
        raise ValueError('Unresolved rows disagree with relationship counts')
    if any(type(missing_id) is not int or (source_id is not None and type(source_id) is not int)
           for _, _, source_id, missing_id in links):
        raise ValueError('Expected integer unresolved-link IDs')
    hits = id_hits(db, tables, {missing_id for _, _, _, missing_id in links})
    rows = []
    for ordinal, (table, field, source_id, missing_id) in enumerate(links, 1):
        target = targets[table, field]
        valid = ALTERNATE_TARGETS.get((table, field, target), ())
        matches = hits[missing_id]
        alternates = [hit for hit in matches if hit in valid]
        other = [hit for hit in matches if hit not in valid and hit != target]
        if missing_id <= 0:
            classification = 'sentinel_or_test_id'
        elif target in matches:
            raise ValueError('A recorded unresolved link now exists in its declared target')
        elif alternates:
            classification = 'resolved_alternate_table'
        else:
            classification = 'unmatched_orphan_in_master'
        safe_other = [hit for hit in other if not is_excluded(hit)]
        rows.append(dict(
            ordinal=ordinal, source_table=public_name(table), source_field=public_name(field),
            source_id=source_id, missing_id=missing_id, declared_target=public_name(target),
            alternate_tables=[hit for hit in alternates if not is_excluded(hit)],
            other_table_hits=safe_other, other_table_hit_count=len(other),
            other_table_hits_redacted=len(other) - len(safe_other), classification=classification,
        ))
    return rows, len(relations)


def constants_audit(constants, families, enum_index):
    family_index = name_index(families, lambda name: (normalized(tokens(name)),))
    rows = []
    for ordinal, constant in enumerate(constants, 1):
        owner = public_name(constant['owner'])
        field = public_name(constant['field'])
        kind = public_name(constant['type'])
        keys = set()
        if owner and field and kind:
            parts = tokens(re.sub(r'^k(?=[A-Z_])', '', field))
            keys = prefix_keys(parts) | {normalized(tokens(leaf(owner)))}
        # The stored default itself is outside the crosswalk.
        rows.append(dict(
            ordinal=ordinal, owner=owner, field_name=field, declared_type=kind,
            sync_families=candidates(family_index, keys),
            enum_candidates=candidates(enum_index, keys),
        ))
    return rows


# SQLite column order also defines CSV column order.
OUTPUT_TABLES = {
    'sync_define_fields': ('sync_define_audit.csv', {
        'ordinal': 'INTEGER PRIMARY KEY', 'field_name': 'TEXT', 'name_redacted': 'INTEGER',
        'prefix_family': 'TEXT', 'metadata_type_index': 'INTEGER', 'resolved_type': 'TEXT',
        'type_source': 'TEXT', 'type_redacted': 'INTEGER', 'default_present': 'INTEGER',
        'placeholder_type': 'TEXT', 'enum_candidates': 'TEXT', 'master_candidates': 'TEXT',
        'runtime_value_status': f"TEXT NOT NULL CHECK(runtime_value_status = '{RUNTIME_STATUS}')",
    }),
    'enum_db_crosswalk': ('enum_db_crosswalk.csv', {
        'enum_name': 'TEXT', 'master_table': 'TEXT', 'column_name': 'TEXT', 'match_basis': 'TEXT',
        'db_distinct_count': 'INTEGER', 'covered_db_count': 'INTEGER', 'covered_db_values': 'TEXT',
        'extra_db_values': 'TEXT', 'unused_enum_values': 'TEXT', 'classification': 'TEXT',
    }),
    'unresolved_links_audit': ('unresolved_links_audit.csv', {
        'ordinal': 'INTEGER PRIMARY KEY', 'source_table': 'TEXT', 'source_field': 'TEXT',
        'source_id': 'INTEGER', 'missing_id': 'INTEGER', 'declared_target': 'TEXT',
        'alternate_tables': 'TEXT', 'other_table_hits': 'TEXT', 'other_table_hit_count': 'INTEGER',
        'other_table_hits_redacted': 'INTEGER', 'classification': 'TEXT',
    }),
    'constants_families': (None, {
        'ordinal': 'INTEGER PRIMARY KEY', 'owner': 'TEXT', 'field_name': 'TEXT',
        'declared_type': 'TEXT', 'sync_families': 'TEXT', 'enum_candidates': 'TEXT',
    }),
}


def stage_outputs(directory, summary, outputs):
    # Static source keys include the required digest label. Validate all dynamic data.
    validate_public({key: value for key, value in summary.items() if key != 'declarations_sha256'},
                    SUMMARY_NAME)
    validate_public(summary['declarations_sha256'], SUMMARY_NAME)
    if summary['errors']:
        raise ValueError('Semantics audit counts differ from the pinned snapshot')
    if summary['sync_define_runtime_known'] != 0:
        raise ValueError('Unexpected SyncDefineData runtime evidence')

    names = [DB_NAME]
    with closing(sqlite3.connect(directory / DB_NAME)) as db, db:
        db.execute('CREATE TABLE source(catalog TEXT, metadata TEXT, version TEXT, declarations_sha256 TEXT)')
        db.execute('INSERT INTO source VALUES (?, ?, ?, ?)', tuple(summary[key] for key in SOURCE_COLUMNS))
        for table, (csv_name, schema) in OUTPUT_TABLES.items():
            rows = outputs[table]
            validate_public([list(row.values()) for row in rows], table)
            db.execute(f"CREATE TABLE {table}({', '.join(f'{k} {v}' for k, v in schema.items())}) STRICT")
            packed = [tuple(json.dumps(row[key], ensure_ascii=False, separators=(',', ':'))
                            if isinstance(row[key], list) else row[key] for key in schema)
                      for row in rows]
            db.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' for _ in schema)})", packed)
            if csv_name:
                with (directory / csv_name).open('w', encoding='utf-8-sig', newline='') as stream:
                    writer = csv.writer(stream)
                    writer.writerow(schema)
                    writer.writerows(packed)
                names.append(csv_name)
    (directory / SUMMARY_NAME).write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    return [*names, SUMMARY_NAME]


def publish(inputs, contents, summary, outputs):
    with tempfile.TemporaryDirectory(prefix='.semantics-', dir=inputs.destination) as tmp:
        staged = Path(tmp)
        names = stage_outputs(staged, summary, outputs)
        pairs = [(staged / name, inputs.destination / name) for name in names]
        current = file_contents(inputs)
        verify_pins(current)
        if current != contents:
            raise ValueError('Audit inputs changed before publication')
        publish_atomic_set(pairs)


def run(inputs=Inputs()):
    contents = file_contents(inputs)
    source = verify_pins(contents)
    meta = metadata_extract.Metadata(contents['metadata'])
    owner, = [index for index in meta.game if meta.names[index] == SYNC_OWNER]
    fields, properties, methods = meta.members(owner)
    inferred = accepted_inferences(csv_rows(contents['evidence']))
    verify_sync_inferences(contents['declarations'], owner, fields, inferred)
    populated_enums, enum_values = enum_inventory(json.loads(contents['enums']), meta)
    enum_index = name_index(enum_values, enum_names)
    defaults = json.loads(contents['defaults'])
    with closing(open_readonly(inputs.master)) as db:
        db.execute('BEGIN')
        identity = dict(db.execute("SELECT key, value FROM metadata WHERE key IN ('version', 'base_sha256')"))
        if identity != {'version': VERSION, 'base_sha256': json.loads(contents['code']).get('android_base_sha256')}:
            raise ValueError('Android master identity differs from code snapshot')
        tables = table_inventory(db)
        master_index = name_index(tables, lambda name: (normalized(tokens(name[2:])),))
        sync, families, sync_metrics = sync_audit(
            fields, properties, methods, inferred, defaults, enum_index, master_index,
        )
        enums, integer_columns = enum_crosswalk(db, tables, enum_values, enum_index)
        unresolved, relationship_count = unresolved_audit(db, tables)
        constants = constants_audit(csv_rows(contents['constants']), families, enum_index)
        enum_counts = Counter(row['classification'] for row in enums)
        link_counts = Counter(row['classification'] for row in unresolved)
        summary = dict(
            **source, **sync_metrics, populated_enums=populated_enums, enums_audited=len(enum_values),
            master_tables_scanned=len(tables), master_integer_columns_scanned=integer_columns,
            enum_column_matches=len(enums),
            enum_unique_columns=len({(row['master_table'], row['column_name']) for row in enums}),
            enum_exact_subsets=enum_counts['exact_subset'],
            enum_extra_db_code_matches=enum_counts['superset_with_extra_db_codes'],
            enum_disjoint_matches=enum_counts['disjoint_or_shifted'], relationships_total=relationship_count,
            unresolved_links_total=len(unresolved),
            unresolved_resolved_alternate_table=link_counts['resolved_alternate_table'],
            unresolved_towerenemy_links=sum(row['classification'] == 'resolved_alternate_table'
                                            and 'm_towerenemy' in row['alternate_tables'] for row in unresolved),
            unresolved_orphan_links=link_counts['unmatched_orphan_in_master'],
            unresolved_sentinel_links=link_counts['sentinel_or_test_id'],
            gameplay_constants_audited=len(constants),
        )
        summary['errors'] = [
            f'{key}: expected {expected}, audited {summary[key]}'
            for key, expected in EXPECTED.items() if summary[key] != expected
        ]
        publish(inputs, contents, summary, dict(
            sync_define_fields=sync, enum_db_crosswalk=enums,
            unresolved_links_audit=unresolved, constants_families=constants,
        ))
    return summary


if __name__ == '__main__':
    print(json.dumps(run(), indent=2))
