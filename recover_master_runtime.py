"""Verify the pinned master-data snapshot with a standalone .NET 6 runtime."""

from collections import Counter, defaultdict
from contextlib import ExitStack, closing
import csv
from dataclasses import dataclass
from functools import lru_cache
import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
from tempfile import TemporaryDirectory

from recover_semantics import (
    ALTERNATE_TARGETS, VERSION, compare, metadata_extract, open_readonly,
    public_name, publish_atomic_set, quote,
)


ROOT = Path(__file__).resolve().parent
CATALOG = '24fe3ae0b11ae1f435e12fe3f94c05647c298e87833117d58d08a2ec90d38a99'
METADATA = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'
ARCHIVE = 'master_runtime.bin'
SUMMARY = 'master_runtime_summary.json'
DLL = 'MasterRuntime.dll'
PROJECT = 'MasterRuntime.csproj'
CONFIG = 'MasterRuntime.runtimeconfig.json'
SOURCES = ('MasterRuntime.cs', 'CheckMasterRuntime.cs')
ARTIFACTS = (*SOURCES, PROJECT, DLL, CONFIG, 'verified.json')
MAGIC = b'MSR1'
ENV = {'DOTNET_NOLOGO': '1', 'DOTNET_CLI_TELEMETRY_OPTOUT': '1'}
EXTRA = re.compile(r'key|crypt|sign|cert|license|dpoint', re.I)
ROOTS = (
    'etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    'private|volumes|system|applications|library'
)
EMBEDDED_PATH = re.compile(
    rf'\bfile:|[a-z]:[/\\]|[/\\]{{2}}[^\s]|/(?:{ROOTS})(?:[/\\]|\b)', re.I
)
ABSOLUTE_PATH = re.compile(r'(?<![\w./\\])/(?:[^\s]|$)')
DIGEST_LABELS = {'dll_sha256', 'declarations_sha256', 'schema_sha256'}
MASTER_STATES = {'no_list': 0, 'empty_list': 1, 'populated': 2}
REL_BASES = {'historical': 0, 'name': 1}
AUDIT_CLASSES = {
    'unmatched_orphan_in_master': 0, 'resolved_alternate_table': 1, 'sentinel_or_test_id': 2,
}
ENUM_CLASSES = {'exact_subset': 0, 'superset_with_extra_db_codes': 1, 'disjoint_or_shifted': 2}
ENUM_BASES = {'exact_column_name': 0, 'exact_column_suffix': 1}
DELTA_KINDS = {
    'exact': 0, 'plural': 1, 'id_ref': 2,
    'exact_table': 0, 'plural_table': 1, 'id_ref_table': 2,
}
EXPECTED = dict(
    master_tables=267, populated_master_tables=261, master_rows=1444743,
    master_bundle_lists=264, populated_master_bundle_lists=261, master_bundle_rows=1444743,
    relationships=227, unresolved_links=581, towerenemy_resolved=527, orphan_links=54,
    sentinel_links=0, enum_checks=78, enum_exact_subsets=51, enum_extra_db_codes=22,
    enum_disjoint=5, save_tables=50, delta_channels=202, all_defaults=2525,
    numeric_defaults=595, string_defaults=1930,
)


def safe_getpass_user():
    try:
        return getpass.getuser()
    except Exception:
        return None


def local_usernames():
    return {Path.home().name, os.getenv('USERNAME'), os.getenv('USER'), safe_getpass_user()}


@lru_cache(maxsize=64)
def username_pattern(name, binary=False):
    literal = re.escape(name)
    if len(name) >= 3:
        return re.compile(literal, re.I)
    if binary:
        return re.compile(rf'[/\\]{literal}(?:[/\\]|$)', re.I)
    return re.compile(rf'(?<![^\W_]){literal}(?![^\W_])', re.I)


def validate_text(value, usernames=None, *, source=False):
    if usernames is None:
        usernames = local_usernames()
    if (EMBEDDED_PATH.search(value) or (not source and ABSOLUTE_PATH.search(value))
            or metadata_extract.EXCLUDED.search(value) or metadata_extract.SENSITIVE.search(value)
            or EXTRA.search(value)
            or any(name and username_pattern(name).search(value) for name in usernames)):
        raise ValueError('Disallowed runtime text')


def validate_json(value, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, dict):
        for label, item in value.items():
            if label not in DIGEST_LABELS:
                validate_text(label, usernames)
            validate_json(item, usernames)
    elif isinstance(value, list):
        for item in value:
            validate_json(item, usernames)
    elif isinstance(value, str):
        validate_text(value, usernames)
    elif value is not None and type(value) not in (bool, float, int):
        raise TypeError('Expected JSON data')


def validate_dll(data, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    scans = [data.decode('utf-8', errors='replace')]
    scans.extend(data[offset:].decode('utf-16-le', errors='replace') for offset in (0, 1))
    for scan in scans:
        if EMBEDDED_PATH.search(scan):
            raise ValueError('Absolute path in runtime binary')
        for part in scan.split('\0'):
            if any(name and username_pattern(name, binary=True).search(part) for name in usernames):
                raise ValueError('Local username in runtime binary')


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            result.update(block)
    return result.hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


@dataclass(frozen=True)
class Inputs:
    out: Path = ROOT / '.local/dmm'
    master: Path = ROOT / '.local/database/disgaea.sqlite3'
    schema: Path = ROOT / 'offline_server/schema.sql'
    catalog: Path = compare.DEFAULT_CACHE / 'assetBundleList.txt'
    metadata: Path = metadata_extract.DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat'

    @property
    def recovery(self):
        return self.out / 'recovery'

    def paths(self):
        return {
            'catalog': self.catalog, 'metadata': self.metadata,
            'code': self.out / 'code.json', 'master': self.master, 'schema': self.schema,
            'semantics': self.recovery / 'semantics.sqlite3',
            'api': self.recovery / 'api_catalog.sqlite3',
            'enum_db': self.out / 'extracted/metadata.sqlite3',
            'extract_report': self.out / 'extracted/extract_summary.json',
            'sem_report': self.recovery / 'semantics_summary.json',
            'api_report': self.recovery / 'api_catalog_summary.json',
            'bundle_report': self.recovery / 'csharp/verified.json',
            'bundle_dll': self.recovery / 'csharp/Recovery.dll',
            'constants': self.recovery / 'gameplay/constants.csv',
            'defaults_report': self.recovery / 'gameplay/verified.json',
            'resource_report': self.recovery / 'resource_paths_summary.json',
            'declarations': self.recovery / 'declarations.txt',
        }


REPORT_FIELDS = {
    'sem_report': {
        'master_tables_scanned': 'populated_master_tables',
        'relationships_total': 'relationships',
        'unresolved_links_total': 'unresolved_links',
        'unresolved_towerenemy_links': 'towerenemy_resolved',
        'unresolved_resolved_alternate_table': 'towerenemy_resolved',
        'unresolved_orphan_links': 'orphan_links',
        'unresolved_sentinel_links': 'sentinel_links',
        'enum_column_matches': 'enum_checks',
        'enum_exact_subsets': 'enum_exact_subsets',
        'enum_extra_db_code_matches': 'enum_extra_db_codes',
        'enum_disjoint_matches': 'enum_disjoint',
        'gameplay_constants_audited': 'all_defaults',
    },
    'api_report': {'save_t_tables': 'save_tables', 'delta_fields_normalized_mapped': 'delta_channels'},
    'defaults_report': {kind: kind for kind in ('numeric_defaults', 'string_defaults', 'all_defaults')},
    'bundle_report': {'checked': 'master_bundle_lists', 'rows': 'master_bundle_rows'},
}


def pinned_files(paths):
    pins = {name: digest(path) for name, path in paths.items()}
    for name in ('master', 'semantics', 'api', 'enum_db'):
        wal = paths[name].with_name(paths[name].name + '-wal')
        require(not wal.exists() or wal.stat().st_size == 0, 'Active input database journal')
    return pins


def match_report(report, expected, label):
    require(all(type(report.get(name)) is type(value) and report[name] == value
                for name, value in expected.items()), f'{label} pin mismatch')


def read_pins(paths):
    pins = pinned_files(paths)
    reports = {}
    for name in (*REPORT_FIELDS, 'code', 'resource_report', 'extract_report'):
        raw = paths[name].read_bytes()
        require(hashlib.sha256(raw).hexdigest() == pins[name], 'Input report changed during read')
        reports[name] = json.loads(raw)

    match_report(pins, {'catalog': CATALOG, 'metadata': METADATA}, 'Installed files')
    match_report(reports['code'], dict(version=VERSION, dmm_catalog=CATALOG,
                                       dmm_metadata_sha256=METADATA), 'Code snapshot')
    source = dict(catalog=CATALOG, metadata=METADATA, version=VERSION,
                  declarations_sha256=pins['declarations'])
    for name in ('sem_report', 'api_report'):
        match_report(reports[name], dict(**source, errors=[]), name)
    match_report(reports['api_report'], {'schema_sha256': pins['schema']}, 'Save schema')
    match_report(reports['resource_report'], {'catalog': CATALOG, 'metadata': METADATA,
                                             'constants_sha256': pins['constants']}, 'Constants')
    match_report(reports['extract_report'], {'metadata_sha256': METADATA}, 'Metadata extract')
    match_report(reports['bundle_report'], {'metadata': METADATA, 'dll_sha256': pins['bundle_dll']},
                 'C# bundle')
    match_report(reports['defaults_report'], {'metadata': METADATA}, 'Gameplay defaults')
    for name, fields in REPORT_FIELDS.items():
        match_report(reports[name], {label: EXPECTED[metric] for label, metric in fields.items()}, name)
    return pins, reports, source


def verify_unchanged(paths, pins):
    require(pinned_files(paths) == pins, 'Inputs changed during runtime verification')


class Archive:
    """Write canonical little-endian records without collecting master row pairs in memory."""

    def __init__(self, stream, usernames=None):
        self.stream = stream
        self.usernames = local_usernames() if usernames is None else usernames
        self.aliases = {}
        self.redactions = Counter()

    def byte(self, value):
        self.stream.write(struct.pack('<B', value))

    def count(self, value):
        self.stream.write(struct.pack('<i', value))

    def number(self, value):
        require(type(value) is int, 'Expected integer input')
        self.stream.write(struct.pack('<q', value))

    def text(self, value):
        data = value.encode('utf-8')
        self.count(len(data))
        self.stream.write(data)

    def optional_text(self, value):
        self.byte(value is not None)
        if value is not None:
            self.text(value)

    def optional_id(self, value):
        self.byte(value is not None)
        if value is not None:
            self.number(value)

    def safe(self, value, group):
        try:
            validate_text(value, self.usernames)
        except ValueError:
            self.redactions[group] += 1
            if value not in self.aliases:
                alias = f'~{len(self.aliases) + 1}'
                validate_text(alias, self.usernames)
                self.aliases[value] = alias
            return self.aliases[value]
        return value

    def label(self, value, group):
        self.text(self.safe(value, group))

    def int_set(self, values):
        require(all(type(value) is int for value in values), 'Non-integer value in domain')
        ordered = sorted(set(values))
        self.count(len(ordered))
        for value in ordered:
            self.number(value)

    def link_rows(self, rows):
        self.count(len(rows))
        for source_id, ref_id, *classification in rows:
            self.optional_id(source_id)
            self.number(ref_id)
            if classification:
                self.byte(classification[0])


def master_inventory(archive, db, bundle_report):
    datasets = {name: (bundle, status, rows, pk) for name, bundle, status, rows, pk in db.execute(
        "SELECT table_name, bundle, status, row_count, key_field FROM datasets "
        "WHERE table_name GLOB 'm_*' ORDER BY table_name"
    )}
    tables = [name for name, in db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB 'm_*' ORDER BY name"
    )]
    require(tables == list(datasets), 'Master schema differs from dataset inventory')
    bundles = {row['bundle']: row['rows'] for row in bundle_report['tables']}
    require(len(bundles) == len(bundle_report['tables']) == bundle_report['checked']
            and all(name.startswith('masters/') for name in bundles)
            and sum(bundles.values()) == bundle_report['rows'], 'C# master bundle inventory mismatch')
    require({bundle: rows for bundle, status, rows, _ in datasets.values() if status != 'no_list'}
            == bundles, 'C# bundle rows differ from SQLite datasets')

    archive.count(len(tables))
    table_ids = {}
    for table_id, name in enumerate(tables, 1):
        table_ids[name] = table_id
        bundle, status, rows, _ = datasets[name]
        actual, = db.execute(f'SELECT count(*) FROM {quote(name)}').fetchone()
        require(actual == rows and (status == 'populated') == (actual > 0)
                and status in MASTER_STATES, 'Master dataset row count mismatch')
        archive.count(table_id)
        archive.label(name, 'master_tables')
        archive.count(actual)
        archive.byte(MASTER_STATES[status])
        archive.byte(bundle in bundles)
    return table_ids, datasets


def expected_links(db, sem, relations):
    original = defaultdict(list)
    reviewed = defaultdict(list)
    missing = db.execute(
        'SELECT source_table, source_field, source_id, missing_id FROM unresolved_links '
        'ORDER BY source_table, source_field, source_id, missing_id'
    ).fetchall()
    audit = sem.execute(
        'SELECT ordinal, source_table, source_field, source_id, missing_id, declared_target, '
        'alternate_tables, classification FROM unresolved_links_audit ORDER BY ordinal'
    )
    targets = {(table, column): target for table, column, target, *_ in relations}
    require(len(targets) == len(relations), 'Duplicate relationship')
    for ordinal, (row, check) in enumerate(zip(missing, audit, strict=True), 1):
        table, column, source_id, ref_id = row
        ref = table, column
        target = targets[ref]
        reason = check[7]
        alternates = (list(ALTERNATE_TARGETS.get((table, column, target), ()))
                      if reason == 'resolved_alternate_table' else [])
        require(check[:6] == (ordinal, public_name(table), public_name(column), source_id, ref_id,
                             public_name(target)) and json.loads(check[6]) == alternates,
                'Semantics audit differs from recorded unresolved rows')
        original[ref].append((source_id, ref_id))
        reviewed[ref].append((source_id, ref_id, AUDIT_CLASSES[reason]))
    return original, reviewed


def write_relationships(archive, db, sem, table_ids, datasets):
    relations = db.execute(
        'SELECT source_table, source_field, target_table, basis, linked, empty, '
        'unresolved, distinct_targets FROM relationships ORDER BY source_table, source_field'
    ).fetchall()
    original, reviewed = expected_links(db, sem, relations)
    archive.count(table_ids['m_towerenemy'])
    targets = sorted({row[2] for row in relations} | {'m_towerenemy'})
    archive.count(len(targets))
    for target in targets:
        require(datasets[target][3] == 'id', 'Unexpected master relationship target identifier')
        archive.count(table_ids[target])
        archive.int_set([value for value, in db.execute(f'SELECT id FROM {quote(target)}')])

    archive.count(len(relations))
    for source, column, target, basis, linked, empty, unresolved, distinct in relations:
        archive.count(table_ids[source])
        archive.label(column, 'rel_fields')
        archive.count(table_ids[target])
        alternates = ALTERNATE_TARGETS.get((source, column, target), ())
        require(alternates in ((), ('m_towerenemy',)), 'Unsupported alternate target')
        archive.byte(bool(alternates))
        archive.byte(REL_BASES[basis])
        for value in (linked, empty, unresolved, distinct):
            archive.count(value)
        archive.count(datasets[source][2])
        actual = 0
        for source_id, ref_id in db.execute(
            f'SELECT id, {quote(column)} FROM {quote(source)} ORDER BY _row'
        ):
            archive.optional_id(source_id)
            archive.optional_id(ref_id)
            actual += 1
        require(actual == datasets[source][2], 'Master relationship row count mismatch')
        archive.link_rows(original[source, column])
        archive.link_rows(reviewed[source, column])


def write_enums(archive, db, sem, meta, table_ids):
    members = defaultdict(set)
    for name, value in meta.execute('SELECT full_name, value FROM enums WHERE value IS NOT NULL'):
        members[name].add(value)
    rows = sem.execute(
        'SELECT enum_name, master_table, column_name, match_basis, db_distinct_count, '
        'covered_db_count, covered_db_values, extra_db_values, unused_enum_values, classification '
        'FROM enum_db_crosswalk ORDER BY master_table, column_name, enum_name'
    ).fetchall()
    archive.count(len(rows))
    for name, table, column, basis, db_count, covered_count, covered, extra, unused, kind in rows:
        archive.count(table_ids[table])
        archive.label(column, 'enum_fields')
        archive.label(name, 'enum_names')
        archive.byte(ENUM_BASES[basis])
        require(bool(members[name]), 'Enum members missing from metadata')
        archive.int_set(members[name])
        ident = quote(column)
        archive.int_set([value for value, in db.execute(
            f'SELECT DISTINCT {ident} FROM {quote(table)} WHERE {ident} IS NOT NULL'
        )])
        archive.byte(ENUM_CLASSES[kind])
        archive.count(db_count)
        archive.count(covered_count)
        for values in (covered, extra, unused):
            archive.int_set(json.loads(values))


def write_save(archive, sql, api):
    with closing(sqlite3.connect(':memory:')) as schema:
        schema.executescript(sql)
        tables = [name for name, in schema.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB 't_*' ORDER BY name"
        )]
        archive.count(len(tables))
        ids = {name: index for index, name in enumerate(tables, 1)}
        for table, table_id in ids.items():
            archive.count(table_id)
            archive.label(table, 'save_tables')
            columns = schema.execute(f'PRAGMA table_xinfo({quote(table)})').fetchall()
            archive.count(len(columns))
            for ordinal, name, affinity, required, default, pk_ordinal, generated in columns:
                require(not generated, 'Generated save column is outside the archive schema')
                archive.count(ordinal)
                archive.label(name, 'save_fields')
                archive.label(affinity, 'save_types')
                archive.byte(required)
                archive.count(pk_ordinal)
                archive.optional_text(None if default is None else archive.safe(default, 'save_values'))
            indexes = schema.execute(f'PRAGMA index_list({quote(table)})').fetchall()
            archive.count(len(indexes))
            for _, name, unique, origin, partial in sorted(indexes, key=lambda row: row[1]):
                require(not partial, 'Partial save index is outside the archive schema')
                archive.label(name, 'save_indexes')
                archive.byte(unique)
                archive.byte({'c': 0, 'u': 1, 'pk': 2}[origin])
                terms = [row for row in schema.execute(f'PRAGMA index_xinfo({quote(name)})') if row[5]]
                archive.count(len(terms))
                for _, column_id, _, descending, collation, _ in terms:
                    require(column_id >= 0, 'Save index has an expression')
                    archive.count(column_id)
                    archive.byte(descending)
                    archive.label(collation, 'save_collations')

    channels = api.execute(
        'SELECT type_id, ordinal, field_name, table_name, status, match_kind FROM delta_channels '
        'WHERE match_kind IN (' + ','.join('?' for _ in DELTA_KINDS) + ') ORDER BY type_id, ordinal',
        tuple(DELTA_KINDS),
    ).fetchall()
    archive.count(len(channels))
    for type_id, ordinal, field, table, status, name in channels:
        kind = DELTA_KINDS[name]
        require(status == ('mapped' if kind == 0 else 'normalized_mapped'), 'Invalid delta status')
        archive.count(type_id)
        archive.count(ordinal)
        archive.label(field, 'delta_fields')
        archive.count(ids.get(table, 0))
        archive.label(table, 'delta_tables')
        archive.byte(kind)


def write_constants(archive, contents, report):
    rows = list(csv.DictReader(io.StringIO(contents.decode('utf-8-sig'), newline='')))
    archive.count(len(rows))
    archive.count(report['numeric_defaults'])
    archive.count(report['string_defaults'])
    for row in rows:
        archive.number(int(row['field_token']))
        archive.label(row['owner'], 'constant_owners')
        archive.label(row['field'], 'constant_fields')
        archive.label(row['type'], 'constant_types')
        value = row['value']
        if row['type'] == 'System.String':
            safe = archive.safe(value, 'constant_values')
        else:
            validate_text(value, archive.usernames)
            safe = value
        archive.byte(safe != value)
        archive.text(safe)


def write_archive(path, paths, pins, reports, source):
    with ExitStack() as resources:
        master, sem, api, meta = databases = [
            resources.enter_context(closing(open_readonly(paths[name])))
            for name in ('master', 'semantics', 'api', 'enum_db')
        ]
        for db in databases:
            db.execute('BEGIN')
        for db in (sem, api):
            stored = db.execute('SELECT catalog, metadata, version, declarations_sha256 FROM source')
            require(stored.fetchall() == [tuple(source.values())], 'Database source pin mismatch')
        match_report(dict(master.execute('SELECT "key", value FROM metadata')),
                     dict(version=VERSION, base_sha256=reports['code']['android_base_sha256']),
                     'Master dataset')
        enum_count, = meta.execute('SELECT count(*) FROM enums').fetchone()
        require(enum_count == reports['extract_report']['sqlite_rows']['enums'],
                'Metadata enum row count mismatch')
        schema, constants = (paths[name].read_bytes() for name in ('schema', 'constants'))
        for name, raw in (('schema', schema), ('constants', constants)):
            require(hashlib.sha256(raw).hexdigest() == pins[name], 'Pinned data changed during read')
        stream = resources.enter_context(path.open('wb'))
        stream.write(MAGIC)
        archive = Archive(stream)
        table_ids, datasets = master_inventory(archive, master, reports['bundle_report'])
        write_relationships(archive, master, sem, table_ids, datasets)
        write_enums(archive, master, sem, meta, table_ids)
        write_save(archive, schema.decode('utf-8-sig'), api)
        write_constants(archive, constants, reports['defaults_report'])
        return dict(redacted_strings=sum(archive.redactions.values()),
                    redacted_by_field=dict(archive.redactions), distinct_redactions=len(archive.aliases))


PROJECT_TEXT = '''<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net6.0</TargetFramework>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
    <Deterministic>true</Deterministic>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
    <UseAppHost>false</UseAppHost>
    <DebugType>none</DebugType>
  </PropertyGroup>
</Project>
'''


def compile_runtime(stage):
    stage = stage.resolve()
    (stage / SOURCES[0]).write_text(RUNTIME, encoding='utf-8', newline='\n')
    (stage / SOURCES[1]).write_bytes((ROOT / 'recovery_templates/CheckMasterRuntime.cs.in').read_bytes())
    (stage / PROJECT).write_text(PROJECT_TEXT, encoding='utf-8', newline='\n')
    for name in SOURCES:
        validate_text((stage / name).read_text('utf-8'), source=True)
    subprocess.run(
        ['dotnet', 'build', PROJECT, '-c', 'Release', '--nologo', '-v:q',
         '-p:UseSharedCompilation=false', f'-p:RestoreSources={stage}', f'-p:PathMap={stage}=.'],
        cwd=stage, env={**os.environ, **ENV}, check=True,
    )
    for name in (DLL, CONFIG):
        (stage / 'bin/Release/net6.0' / name).replace(stage / name)
    validate_dll((stage / DLL).read_bytes())
    validate_json(json.loads((stage / CONFIG).read_bytes()))
    return stage / DLL


def run_runtime(dll, archive):
    proc = subprocess.run(['dotnet', str(dll.resolve()), str(archive.resolve())],
                          env={**os.environ, **ENV}, capture_output=True)
    try:
        result = json.loads(proc.stdout)
    except ValueError as exc:
        raise ValueError('Runtime rejected master archive') from exc
    validate_json(result)
    if proc.returncode or result['parity_mismatches'] or result['errors']:
        raise ValueError(f'Master runtime verification failed: {result}')
    require(result['roundtrip_bytes'] == archive.stat().st_size > 0, 'Archive round-trip failed')
    return result


def publish(stage, recovery, summary):
    require(not (stage / ARCHIVE).exists(), 'Temporary master archive still present')
    require(digest(stage / DLL) == summary['dll_sha256'], 'Runtime assembly changed before publication')
    validate_dll((stage / DLL).read_bytes())
    validate_json(summary)
    payload = (json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + '\n').encode('utf-8')
    target = recovery / 'master_runtime'
    pairs = [(stage / name, target / name) for name in ARTIFACTS]
    pairs.append((stage / SUMMARY, recovery / SUMMARY))
    for path, _ in pairs:
        if path.name in (SUMMARY, 'verified.json'):
            path.write_bytes(payload)
        if path.suffix == '.json':
            validate_json(json.loads(path.read_bytes()))
        if path.suffix == '.cs':
            validate_text(path.read_text('utf-8'), source=True)
    target.mkdir(exist_ok=True)
    publish_atomic_set(pairs)


def build(inputs=Inputs()):
    paths = inputs.paths()
    pins, reports, source = read_pins(paths)
    with TemporaryDirectory(dir=inputs.recovery) as temp:
        stage = Path(temp)
        dll = compile_runtime(stage)
        archive = stage / ARCHIVE
        redactions = write_archive(archive, paths, pins, reports, source)
        result = run_runtime(dll, archive)
        archive.unlink()
        match_report(result, EXPECTED, 'Runtime coverage')
        require(result['missing_save_tables'] == 0, 'Uncovered save table')
        summary = dict(**source, **result, **redactions,
                       schema_sha256=pins['schema'], dll_sha256=digest(dll))
        verify_unchanged(paths, pins)
        publish(stage, inputs.recovery, summary)
    return summary


RUNTIME = r'''using System.Globalization;
using System.Text;

public sealed class MasterArchive : IDisposable
{
    private static readonly UTF8Encoding Utf8 = new(false, true);
    private readonly byte[] original;
    private readonly BinaryReader input;
    private readonly MemoryStream encoded = new();
    private readonly BinaryWriter output;

    public MasterArchive(string path)
    {
        original = File.ReadAllBytes(path);
        input = new BinaryReader(new MemoryStream(original, writable: false));
        output = new BinaryWriter(encoded, Utf8, leaveOpen: true);
        byte[] marker = { 77, 83, 82, 49 };
        if (!input.ReadBytes(marker.Length).AsSpan().SequenceEqual(marker))
            throw new InvalidDataException();
        output.Write(marker);
    }

    public static void Require(bool condition)
    {
        if (!condition)
            throw new InvalidDataException();
    }

    public byte Code(byte max)
    {
        byte value = input.ReadByte();
        Require(value <= max);
        output.Write(value);
        return value;
    }

    public bool Flag() => Code(1) == 1;

    public int Count()
    {
        int value = input.ReadInt32();
        Require(value is >= 0 and <= 5_000_000);
        output.Write(value);
        return value;
    }

    public long Number()
    {
        long value = input.ReadInt64();
        output.Write(value);
        return value;
    }

    public long? OptionalId() => Flag() ? Number() : null;
    public string? OptionalText() => Flag() ? Text() : null;

    public string Text()
    {
        int size = input.ReadInt32();
        Require(size is >= 0 and <= 1_048_576);
        byte[] data = input.ReadBytes(size);
        Require(data.Length == size);
        string value = Utf8.GetString(data);
        byte[] rebuilt = Utf8.GetBytes(value);
        output.Write(rebuilt.Length);
        output.Write(rebuilt);
        return value;
    }

    public long[] Domain()
    {
        int count = Count();
        Require(count <= (input.BaseStream.Length - input.BaseStream.Position) / sizeof(long));
        var values = new long[count];
        for (int index = 0; index < count; index++)
        {
            values[index] = Number();
            Require(index == 0 || values[index - 1] < values[index]);
        }
        return values;
    }

    public int Finish()
    {
        output.Flush();
        Require(input.BaseStream.Position == original.Length
            && original.AsSpan().SequenceEqual(encoded.GetBuffer().AsSpan(0, (int)encoded.Length)));
        return original.Length;
    }

    public void Dispose()
    {
        input.Dispose();
        output.Dispose();
        encoded.Dispose();
    }
}

public sealed class MasterRuntime
{
    private readonly MasterArchive data;
    private readonly Dictionary<string, long> totals = new(StringComparer.Ordinal);
    private readonly Dictionary<int, int> inventory = new();
    private readonly Dictionary<int, Dictionary<long, byte>> ids = new();
    private readonly List<string> errors = new();
    private int mismatches;

    private readonly record struct Link(long? Source, long Ref);
    private readonly record struct Audit(Link Pair, byte Outcome);

    private MasterRuntime(MasterArchive data) => this.data = data;

    public static Dictionary<string, object> Verify(string path)
    {
        using var archive = new MasterArchive(path);
        var runtime = new MasterRuntime(archive);
        runtime.ReadInventory();
        runtime.CheckRelationships();
        runtime.CheckEnums();
        runtime.CheckSave();
        runtime.CheckDefaults();
        var report = new Dictionary<string, object>(StringComparer.Ordinal);
        foreach (var (name, value) in runtime.totals)
            report.Add(name, value);
        report.Add("roundtrip_bytes", archive.Finish());
        report.Add("parity_mismatches", runtime.mismatches);
        report.Add("errors", runtime.errors);
        return report;
    }

    private void Add(string name, long amount = 1) => totals[name] = totals.GetValueOrDefault(name) + amount;

    private void Compare(bool equal, string failure)
    {
        if (equal)
            return;
        mismatches++;
        if (!errors.Contains(failure))
            errors.Add(failure);
    }

    private void ReadInventory()
    {
        int count = data.Count();
        Add("master_tables", count);
        for (int index = 1; index <= count; index++)
        {
            MasterArchive.Require(data.Count() == index && data.Text().Length != 0);
            int rows = data.Count();
            byte state = data.Code(2);
            bool bundled = data.Flag();
            MasterArchive.Require((state == 2) == (rows > 0) && bundled == (state > 0));
            inventory.Add(index, rows);
            Add("master_rows", rows);
            Add("populated_master_tables", rows > 0 ? 1 : 0);
            Add("master_tables_without_lists", state == 0 ? 1 : 0);
            Add("master_bundle_lists", bundled ? 1 : 0);
            Add("empty_master_bundle_lists", state == 1 ? 1 : 0);
            Add("populated_master_bundle_lists", bundled && rows > 0 ? 1 : 0);
            Add("master_bundle_rows", bundled ? rows : 0);
        }
    }

    private void CheckRelationships()
    {
        int tower = data.Count();
        int count = data.Count();
        Add("rel_target_tables", count);
        for (int index = 0; index < count; index++)
        {
            int table = data.Count();
            long[] members = data.Domain();
            MasterArchive.Require(inventory.TryGetValue(table, out int rows) && rows == members.Length);
            var found = new Dictionary<long, byte>(members.Length);
            foreach (long member in members)
                found.Add(member, 0);
            MasterArchive.Require(ids.TryAdd(table, found));
            Add("rel_target_ids", members.Length);
        }
        MasterArchive.Require(ids.TryGetValue(tower, out var towerIds));

        count = data.Count();
        Add("relationships", count);
        var seen = new Dictionary<(int, string), byte>();
        for (int index = 0; index < count; index++)
        {
            int source = data.Count();
            string column = data.Text();
            int target = data.Count();
            bool useTower = data.Flag();
            byte basis = data.Code(1);
            MasterArchive.Require(column.Length != 0 && seen.TryAdd((source, column), 0));
            MasterArchive.Require(ids.TryGetValue(target, out var targetIds));
            MasterArchive.Require(!useTower || target != tower);
            Add("historical_relationships", basis == 0 ? 1 : 0);
            Add("inferred_relationships", basis == 1 ? 1 : 0);
            Add("towerenemy_relationships", useTower ? 1 : 0);
            CheckRelationship(source, targetIds!, useTower ? towerIds : null);
        }
    }

    private void CheckRelationship(int source, Dictionary<long, byte> target, Dictionary<long, byte>? tower)
    {
        int predictedResolved = data.Count();
        int predictedEmpty = data.Count();
        int predictedUnresolved = data.Count();
        int predictedDistinct = data.Count();
        int count = data.Count();
        MasterArchive.Require(inventory.TryGetValue(source, out int rows) && count == rows);
        var missed = new Dictionary<Link, int>();
        var audited = new Dictionary<Audit, int>();
        var distinct = new Dictionary<long, byte>();
        int empty = 0, resolved = 0, alternate = 0, orphan = 0, sentinel = 0;
        for (int index = 0; index < count; index++)
        {
            long? sourceId = data.OptionalId();
            long? refId = data.OptionalId();
            if (refId is null or 0)
            {
                empty++;
                continue;
            }
            if (target.TryGetValue(refId.Value, out _))
            {
                resolved++;
                distinct.TryAdd(refId.Value, 0);
                continue;
            }

            var pair = new Link(sourceId, refId.Value);
            Increment(missed, pair);
            byte outcome = 0;
            if (refId.Value < 0)
            {
                outcome = 2;
                sentinel++;
            }
            else if (tower?.TryGetValue(refId.Value, out _) == true)
            {
                outcome = 1;
                alternate++;
            }
            else
                orphan++;
            Increment(audited, new Audit(pair, outcome));
        }
        int unresolved = alternate + orphan + sentinel;
        bool countsMatch = resolved == predictedResolved && empty == predictedEmpty
            && unresolved == predictedUnresolved && distinct.Count == predictedDistinct;
        bool missingMatch = CheckLinks(missed, () => new Link(data.OptionalId(), data.Number()));
        bool auditMatch = CheckLinks(audited, () => new Audit(
            new Link(data.OptionalId(), data.Number()), data.Code(2)));
        bool exact = countsMatch && missingMatch && auditMatch;
        Compare(exact, "relationship parity");
        Add("rel_checks", exact ? 1 : 0);
        Add("rel_mismatches", exact ? 0 : 1);
        Add("rel_rows", count);
        Add("empty_links", empty);
        Add("resolved_links", resolved);
        Add("unresolved_links", unresolved);
        Add("distinct_resolved_ids", distinct.Count);
        Add("towerenemy_resolved", alternate);
        Add("orphan_links", orphan);
        Add("sentinel_links", sentinel);
        Add("resolved_with_alternates", resolved + alternate);
    }

    private static void Increment<T>(Dictionary<T, int> counts, T item) where T : notnull
        => counts[item] = counts.GetValueOrDefault(item) + 1;

    private bool CheckLinks<T>(Dictionary<T, int> actual, Func<T> next) where T : notnull
    {
        int count = data.Count();
        bool exact = true;
        for (int index = 0; index < count; index++)
        {
            T item = next();
            if (!actual.TryGetValue(item, out int remaining))
                exact = false;
            else if (remaining == 1)
                actual.Remove(item);
            else
                actual[item] = remaining - 1;
        }
        return exact && actual.Count == 0;
    }

    private void CheckEnums()
    {
        int count = data.Count();
        Add("enum_checks", count);
        var seen = new Dictionary<(int, string, string), byte>();
        for (int index = 0; index < count; index++)
        {
            int table = data.Count();
            string field = data.Text();
            string name = data.Text();
            MasterArchive.Require(inventory.TryGetValue(table, out int rows) && rows > 0
                && field.Length != 0 && name.Length != 0 && seen.TryAdd((table, field, name), 0));
            data.Code(1);
            var members = data.Domain();
            var used = data.Domain();
            MasterArchive.Require(members.Length != 0 && used.Length != 0 && used.Length <= rows);

            long[] covered = used.Where(value => Array.BinarySearch(members, value) >= 0).ToArray();
            long[] extra = used.Where(value => Array.BinarySearch(members, value) < 0).ToArray();
            long[] unused = members.Where(value => Array.BinarySearch(used, value) < 0).ToArray();
            int result = covered.Length == 0 ? 2 : extra.Length == 0 ? 0 : 1;
            int expected = data.Code(2);
            int expectedDistinct = data.Count();
            int expectedCovered = data.Count();
            long[] expectedInside = data.Domain();
            long[] expectedExtra = data.Domain();
            long[] expectedUnused = data.Domain();
            bool equal = result == expected && used.Length == expectedDistinct
                && covered.Length == expectedCovered && covered.AsSpan().SequenceEqual(expectedInside)
                && extra.AsSpan().SequenceEqual(expectedExtra) && unused.AsSpan().SequenceEqual(expectedUnused);
            Compare(equal, "enum parity");
            Add("enum_mismatches", equal ? 0 : 1);
            Add("enum_exact_subsets", result == 0 ? 1 : 0);
            Add("enum_extra_db_codes", result == 1 ? 1 : 0);
            Add("enum_disjoint", result == 2 ? 1 : 0);
        }
    }

    private void CheckSave()
    {
        int count = data.Count();
        Add("save_tables", count);
        var tables = new Dictionary<int, string>();
        var names = new Dictionary<string, byte>(StringComparer.Ordinal);
        for (int index = 1; index <= count; index++)
        {
            int table = data.Count();
            string name = data.Text();
            MasterArchive.Require(table == index && name.Length != 0 && names.TryAdd(name, 0));
            tables.Add(table, name);
            ReadSaveSchema();
        }

        count = data.Count();
        Add("delta_channels", count);
        var channels = new Dictionary<(int, int), byte>();
        var missing = new Dictionary<string, byte>(StringComparer.Ordinal);
        var covered = new Dictionary<int, byte>();
        for (int index = 0; index < count; index++)
        {
            int type = data.Count();
            int ordinal = data.Count();
            string field = data.Text();
            int target = data.Count();
            string name = data.Text();
            byte kind = data.Code(2);
            MasterArchive.Require(field.Length != 0 && name.Length != 0 && channels.TryAdd((type, ordinal), 0));
            bool exists = tables.TryGetValue(target, out var declared) && declared == name;
            Compare(exists, "delta save coverage");
            if (exists)
                covered.TryAdd(target, 0);
            else
                missing.TryAdd(name, 0);
            Add("delta_exact", kind == 0 ? 1 : 0);
            Add("delta_plural", kind == 1 ? 1 : 0);
            Add("delta_id_ref", kind == 2 ? 1 : 0);
        }
        Add("delta_save_tables", covered.Count);
        Add("missing_save_tables", missing.Count);
    }

    private void ReadSaveSchema()
    {
        int columns = data.Count();
        MasterArchive.Require(columns > 0);
        Add("save_columns", columns);
        var fields = new Dictionary<string, byte>(StringComparer.Ordinal);
        var primary = new Dictionary<int, byte>();
        for (int index = 0; index < columns; index++)
        {
            int ordinal = data.Count();
            string name = data.Text();
            string affinity = data.Text();
            MasterArchive.Require(ordinal == index && name.Length != 0 && affinity.Length != 0
                && fields.TryAdd(name, 0));
            data.Flag();
            int position = data.Count();
            if (position > 0)
                MasterArchive.Require(primary.TryAdd(position, 0));
            data.OptionalText();
        }
        for (int position = 1; position <= primary.Count; position++)
            MasterArchive.Require(primary.TryGetValue(position, out _));

        int indexes = data.Count();
        Add("save_indexes", indexes);
        var names = new Dictionary<string, byte>(StringComparer.Ordinal);
        for (int index = 0; index < indexes; index++)
        {
            string name = data.Text();
            MasterArchive.Require(name.Length != 0 && names.TryAdd(name, 0));
            bool unique = data.Flag();
            byte origin = data.Code(2);
            int terms = data.Count();
            MasterArchive.Require(terms > 0 && (origin == 0 || unique));
            for (int term = 0; term < terms; term++)
            {
                MasterArchive.Require(data.Count() < columns);
                data.Flag();
                MasterArchive.Require(data.Text().Length != 0);
            }
        }
    }

    private void CheckDefaults()
    {
        int count = data.Count();
        int expectedNumeric = data.Count();
        int expectedStrings = data.Count();
        Add("all_defaults", count);
        var seen = new Dictionary<long, byte>();
        int numeric = 0, strings = 0, redactedStrings = 0;
        for (int index = 0; index < count; index++)
        {
            long id = data.Number();
            string owner = data.Text();
            string field = data.Text();
            string kind = data.Text();
            bool redacted = data.Flag();
            string value = data.Text();
            MasterArchive.Require(id > 0 && owner.Length != 0 && field.Length != 0 && seen.TryAdd(id, 0));
            if (kind == "System.String")
            {
                strings++;
                if (redacted)
                {
                    redactedStrings++;
                    Compare(value.StartsWith('~'), "invalid string substitute");
                }
            }
            else
            {
                numeric++;
                Compare(!redacted && ScalarFits(kind, value), "invalid numeric default");
            }
        }
        Compare(numeric == expectedNumeric && strings == expectedStrings, "default count parity");
        Add("numeric_defaults", numeric);
        Add("string_defaults", strings);
        Add("redacted_string_defaults", redactedStrings);
    }

    private static bool ScalarFits(string kind, string value)
    {
        if (value.Length == 0 || value.Trim().Length != value.Length)
            return false;
        const NumberStyles whole = NumberStyles.Integer;
        const NumberStyles real = NumberStyles.Float;
        var culture = CultureInfo.InvariantCulture;
        return kind switch
        {
            "System.Boolean" => bool.TryParse(value, out _),
            "System.Byte" => byte.TryParse(value, whole, culture, out _),
            "System.SByte" => sbyte.TryParse(value, whole, culture, out _),
            "System.Int16" => short.TryParse(value, whole, culture, out _),
            "System.UInt16" or "System.Char" => ushort.TryParse(value, whole, culture, out _),
            "System.Int32" => int.TryParse(value, whole, culture, out _),
            "System.UInt32" => uint.TryParse(value, whole, culture, out _),
            "System.Int64" => long.TryParse(value, whole, culture, out _),
            "System.UInt64" => ulong.TryParse(value, whole, culture, out _),
            "System.Single" => float.TryParse(value, real, culture, out float f) && float.IsFinite(f),
            "System.Double" => double.TryParse(value, real, culture, out double d) && double.IsFinite(d),
            _ => false,
        };
    }
}
'''


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
