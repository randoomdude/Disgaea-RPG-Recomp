"""Crosswalk verified resource-path constants against the offline bundle catalog."""

from collections import Counter, defaultdict
from contextlib import closing
import csv
from dataclasses import dataclass
from functools import lru_cache
from hashlib import file_digest, sha256
import gzip
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from time import perf_counter
import uuid

from base_trace import _definitions


paths = _definitions('compare_dmm', 'DEFAULT_CACHE', 'OUT', Path=Path)
catalog_source = _definitions('snapshot', 'CATALOG', 'catalog_from', gzip=gzip, json=json)
filters = _definitions('metadata_extract', 'DEFAULT_DATA', 'EXCLUDED', 'SENSITIVE',
                       Path=Path, re=re)
publication = _definitions('recover_media_and_ui', 'publish_atomic_set', 'readonly',
                           Path=Path, sqlite3=sqlite3, uuid=uuid)
publish_atomic_set = publication.publish_atomic_set
readonly = publication.readonly

VERSION = '4.6.4'
BUNDLE_COUNT = 57040
DB_NAME = 'resource_paths.sqlite3'
CSV_NAME = 'resource_path_coverage.csv'
SUMMARY_NAME = 'resource_paths_summary.json'
OUTPUTS = (DB_NAME, CSV_NAME, SUMMARY_NAME)
DATABASE_INPUTS = ('manifest_db', 'master_db')
OWNER = 'ResourcePath'
ROOTS = tuple(root + '/' for root in (
    'images', 'prefabs', 'atlas', 'sounds', 'masters', 'animations', 'fonts',
    'shaders', 'gametext', 'text',
))
SOURCE_COLUMNS = ('catalog', 'metadata', 'version', 'constants_sha256', 'manifest_summary_sha256')
COVERAGE_COLUMNS = ('owner', 'field', 'template', 'is_parameterized', 'placeholder_count',
                    'category', 'matched_bundles', 'newly_attributed_bundles')
PLACEHOLDER = re.compile(r'\{([0-9]+)(?::[^}]+)?\}')
BRACE = re.compile(r'[{}]')
ABSOLUTE_PATH = re.compile(r'[a-z]:[/\\]|\\\\|//|\bfile:|(?<![\w./\\~}\-])[/\\]', re.I)
DIGITS = re.compile(r'[0-9]+')
# The shared patterns use ASCII words and case-neutral regex operators. Folding
# ASCII text once avoids case-insensitive comparisons at every match position.
ASCII_FORBIDDEN = re.compile('|'.join(
    f'(?:{pattern.pattern.lower()})' for pattern in (filters.EXCLUDED, filters.SENSITIVE)
))

# These exact fields consume character or memory row IDs. The format guard
# requires review if a later export puts a different string on the same field.
ENTITY_RULES = {
    (OWNER, 'CharaIllustImage'): ('images/chara/illust/{0}', 'm_character'),
    (OWNER, 'CharaBattleIcon'): ('images/chara/ci/{0}', 'm_character'),
    (OWNER, 'CharaBattleFaceIcon'): ('images/chara/face/{0}', 'm_character'),
    (OWNER, 'CharaBattleSelectCommandIcon'): ('images/chara/command/{0}', 'm_character'),
    (OWNER, 'MemoryImageObjectPrefab'): ('prefabs/memory/memory_image/{0}', 'm_memory'),
    (OWNER, 'MemoryIconImage'): ('images/memory/icon/{0}', 'm_memory'),
    (OWNER, 'MemoryImage'): ('images/memory/large/{0}', 'm_memory'),
}

SCHEMA = """
CREATE TABLE source(
    catalog TEXT NOT NULL, metadata TEXT NOT NULL, version TEXT NOT NULL,
    constants_sha256 TEXT NOT NULL, manifest_summary_sha256 TEXT NOT NULL
);
CREATE TABLE templates(
    owner TEXT NOT NULL, field TEXT NOT NULL, template TEXT NOT NULL,
    is_parameterized INTEGER NOT NULL, placeholder_count INTEGER NOT NULL,
    category TEXT NOT NULL, matched_bundles INTEGER NOT NULL,
    newly_attributed_bundles INTEGER NOT NULL,
    PRIMARY KEY(owner, field)
);
CREATE TABLE bundle_matches(
    bundle TEXT NOT NULL, owner TEXT NOT NULL, field TEXT NOT NULL,
    param0 TEXT, param1 TEXT, was_manifest_linked INTEGER NOT NULL,
    PRIMARY KEY(bundle, owner, field),
    FOREIGN KEY(owner, field) REFERENCES templates(owner, field)
);
CREATE TABLE template_entity_links(
    bundle TEXT NOT NULL, owner TEXT NOT NULL, field TEXT NOT NULL,
    entity_table TEXT NOT NULL, entity_id INTEGER NOT NULL,
    PRIMARY KEY(bundle, owner, field, entity_table, entity_id),
    FOREIGN KEY(bundle, owner, field) REFERENCES bundle_matches(bundle, owner, field)
);
"""


@dataclass(frozen=True)
class Inputs:
    out: Path = paths.OUT
    cache: Path = paths.DEFAULT_CACHE
    data: Path = filters.DEFAULT_DATA
    master: Path = Path('.local/database/disgaea.sqlite3')
    expected_bundles: int = BUNDLE_COUNT

    @property
    def destination(self):
        return self.out / 'recovery'

    def files(self):
        return {
            'code': self.out / 'code.json',
            'catalog': self.cache / catalog_source.CATALOG,
            'metadata': self.data / 'il2cpp_data/Metadata/global-metadata.dat',
            'verified': self.destination / 'gameplay/verified.json',
            'constants': self.destination / 'gameplay/constants.csv',
            'manifest_summary': self.destination / 'images_manifest_summary.json',
            'manifest_db': self.destination / 'images_and_manifest.sqlite3',
            'master_db': self.master,
        }


class Privacy:
    def __init__(self, usernames=None):
        if usernames is None:
            usernames = {Path.home().name, os.environ.get('USERNAME'), os.environ.get('USER')}
        names = sorted(set(usernames) - {None, ''})
        self.substrings = tuple(name.casefold() for name in names if len(name) >= 3)
        short = '|'.join(re.escape(name) for name in names if 1 <= len(name) < 3)
        self.short_usernames = re.compile(rf'(?<![^\W_])(?:{short})(?![^\W_])', re.I) if short else None

    def permits(self, value, *, source_key=False):
        lowered = value.casefold()
        if any(u in lowered for u in self.substrings):
            return False
        if self.short_usernames and self.short_usernames.search(value):
            return False
        if ('/' in value or '\\' in value or ':' in value) and ABSOLUTE_PATH.search(value):
            return False
        # The two required checksum column/key names contain the algorithm name.
        if source_key and value in SOURCE_COLUMNS[-2:]:
            return True
        if value.isascii():
            return not ASCII_FORBIDDEN.search(lowered)
        return not (filters.EXCLUDED.search(value) or filters.SENSITIVE.search(value))

    def validate(self, value, label, *, source_key=False, source_keys=False):
        if isinstance(value, bytes) or (
                isinstance(value, str) and not self.permits(value, source_key=source_key)):
            raise ValueError(f'Private string in {label}')
        if isinstance(value, dict):
            for name, item in value.items():
                self.validate(name, label, source_key=source_keys)
                self.validate(item, label)
        elif isinstance(value, (list, tuple)):
            for item in value:
                self.validate(item, label, source_key=source_key)


@dataclass(frozen=True)
class Template:
    owner: str
    field: str
    value: str
    category: str
    placeholder_count: int
    prefix: tuple[str, ...]
    separators: int
    pattern: re.Pattern | None

    @property
    def key(self):
        return self.owner, self.field


def compile_template(owner, field, value):
    """Use an exact literal match when any brace falls outside a valid placeholder."""
    category = value.partition('/')[0]
    placeholders = list(PLACEHOLDER.finditer(value))
    if (not placeholders or BRACE.search(PLACEHOLDER.sub('', value))
            or any('{' in match.group()[1:] for match in placeholders)):
        return Template(owner, field, value, category, 0, (), value.count('/'), None)

    parts = []
    end = 0
    for match in placeholders:
        parts.extend((re.escape(value[end:match.start()]), r'([^/]+)'))
        end = match.end()
    parts.append(re.escape(value[end:]))
    # The segment containing the first placeholder is incomplete even when it
    # starts with a literal, so only preceding complete segments index it.
    leading = value[:placeholders[0].start()]
    prefix = tuple(leading.split('/')[:-1][:2])
    separators = value.count('/') - sum(match.group().count('/') for match in placeholders)
    pattern = re.compile(r'\A' + ''.join(parts) + r'\Z')
    return Template(owner, field, value, category, len(placeholders), prefix, separators, pattern)


class TemplateIndex:
    def __init__(self, templates):
        self.literals = defaultdict(list)
        self.prefixes = defaultdict(list)
        for template in templates:
            if template.pattern is None:
                self.literals[template.value].append(template)
            else:
                self.prefixes[template.prefix, template.separators].append(template)

    def matches(self, bundle):
        for template in self.literals.get(bundle, ()):
            yield template, ()
        first, _, rest = bundle.partition('/')
        second = rest.partition('/')[0]
        separators = bundle.count('/')
        for prefix in ((first, second), (first,), ()):
            for template in self.prefixes.get((prefix, separators), ()):
                match = template.pattern.fullmatch(bundle)
                if match:
                    yield template, match.groups()


def extract_templates(raw, verified, privacy):
    reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig'), newline=''))
    if not {'owner', 'field', 'type', 'value'}.issubset(reader.fieldnames or ()):
        raise ValueError('Constants CSV lacks required columns')
    templates = {}
    filtered = strings = total = 0
    for row in reader:
        total += 1
        owner, field, kind, value = (row[name] for name in ('owner', 'field', 'type', 'value'))
        if None in (owner, field, kind, value):
            raise ValueError('Incomplete constants CSV row')
        if kind != 'System.String':
            continue
        strings += 1
        if not value or not (owner == OWNER or value.startswith(ROOTS)):
            continue
        if not all(privacy.permits(part) for part in (owner, field, value)):
            filtered += 1
            continue
        template = compile_template(owner, field, value)
        if template.key in templates:
            raise ValueError('Duplicate template field in constants CSV')
        templates[template.key] = template
    if verified.get('all_defaults') != total or verified.get('string_defaults') != strings:
        raise ValueError('Constants CSV counts disagree with gameplay receipt')
    return [templates[key] for key in sorted(templates)], filtered


def stable_file(path, database=False):
    if database:
        for suffix in ('-wal', '-journal'):
            journal = path.with_name(path.name + suffix)
            if journal.exists() and journal.stat().st_size:
                raise ValueError('Input database has a nonempty journal')
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def snapshot_files(files):
    contents = {name: path.read_bytes() for name, path in files.items()
                if name not in DATABASE_INPUTS}
    fingerprints = {name: sha256(raw).hexdigest() for name, raw in contents.items()}
    fingerprints.update((name, stable_file(files[name], database=True)) for name in DATABASE_INPUTS)
    return contents, fingerprints


def verify_unchanged(files, fingerprints):
    for name, path in files.items():
        if stable_file(path, database=name in DATABASE_INPUTS) != fingerprints[name]:
            raise ValueError(f'Input changed while staging: {name}')


def verify_pins(contents, fingerprints):
    code = json.loads(contents['code'])
    if code.get('version') != VERSION:
        raise ValueError('Unexpected code snapshot version')
    catalog, metadata = (fingerprints[name] for name in ('catalog', 'metadata'))
    if code.get('dmm_catalog') != catalog or code.get('dmm_metadata_sha256') != metadata:
        raise ValueError('Code snapshot pins disagree with catalog or metadata')
    verified = json.loads(contents['verified'])
    if verified.get('metadata') != metadata:
        raise ValueError('Gameplay receipt metadata pin mismatch')
    manifest = json.loads(contents['manifest_summary'])
    if (manifest.get('catalog'), manifest.get('version'), manifest.get('errors')) != (catalog, VERSION, []):
        raise ValueError('Manifest receipt pins or errors disagree with snapshot')
    source = dict(zip(SOURCE_COLUMNS, (
        catalog, metadata, VERSION, fingerprints['constants'], fingerprints['manifest_summary'],
    )))
    return source, verified, manifest


def manifest_links(db, names, source, receipt):
    if db.execute('SELECT catalog, version FROM source').fetchall() != [
            (source['catalog'], source['version'])]:
        raise ValueError('Manifest database source pin mismatch')
    manifest = dict(db.execute('SELECT bundle, link_count FROM manifest'))
    if manifest.keys() != names or receipt.get('manifest_bundles') != len(manifest):
        raise ValueError('Manifest bundle inventory mismatch')
    linked = {bundle for bundle, count in manifest.items() if count > 0}
    if receipt.get('manifest_linked_bundles') != len(linked):
        raise ValueError('Manifest link count mismatch')
    return linked


def master_ids(db):
    tables = {table for _, table in ENTITY_RULES.values()}
    return {table: {value for value, in db.execute(
        f'SELECT id FROM "{table}" WHERE typeof(id) = ?', ('integer',)
    )} for table in sorted(tables)}


def entity_link(template, captures, ids):
    rule = ENTITY_RULES.get(template.key)
    if rule is None or rule[0] != template.value or len(captures) != 1:
        return None
    capture = captures[0]
    if not DIGITS.fullmatch(capture):
        return None
    digits = capture.lstrip('0') or '0'
    if len(digits) > 19:  # SQLite INTEGER cannot store this identifier.
        return None
    entity_id = int(digits)
    table = rule[1]
    if entity_id in ids[table]:
        return table, entity_id
    return None


def match_bundles(names, templates, linked, ids, privacy):
    index = TemplateIndex(templates)
    public_capture = lru_cache(maxsize=8192)(privacy.permits)
    matches, entities = [], []
    for bundle in names:
        candidates = list(index.matches(bundle))
        if not candidates or not privacy.permits(bundle):
            continue
        was_linked = int(bundle in linked)
        for template, captures in candidates:
            if not all(public_capture(value) for value in captures):
                continue
            key = (bundle, *template.key)
            param0, param1 = (captures + (None, None))[:2]
            matches.append((*key, param0, param1, was_linked))
            entity = entity_link(template, captures, ids)
            if entity:
                entities.append((*key, *entity))
    return matches, entities


def report(source, templates, filtered, names, linked, matches, entities):
    counts = Counter((owner, field) for _, owner, field, *_ in matches)
    new_counts = Counter((owner, field) for _, owner, field, _, _, was_linked in matches
                         if not was_linked)
    coverage = [
        (*t.key, t.value, int(t.pattern is not None), t.placeholder_count, t.category,
         counts[t.key], new_counts[t.key])
        for t in templates
    ]
    matched = {row[0] for row in matches}
    already_linked = matched & linked
    newly_attributed = matched - linked
    summary = dict(
        source,
        templates_total=len(templates),
        resource_path_templates=sum(t.owner == OWNER for t in templates),
        other_path_templates=sum(t.owner != OWNER for t in templates),
        templates_filtered=filtered,
        templates_matched=len(counts),
        templates_unmatched=sum(t.key not in counts for t in templates),
        templates_parameterized=sum(t.pattern is not None for t in templates),
        templates_literal=sum(t.pattern is None for t in templates),
        bundles_total=len(names),
        bundles_matched=len(matched),
        bundles_already_manifest_linked=len(already_linked),
        bundles_newly_attributed=len(newly_attributed),
        combined_attributed_bundles=len(matched | linked),
        template_match_rows=len(matches),
        template_entity_links=len(entities),
        template_entity_bundles=len({row[0] for row in entities}),
        category_counts=dict(Counter(t.category for t in templates)),
        errors=[],
    )
    for parts, total in (
        (('templates_matched', 'templates_unmatched'), len(templates)),
        (('templates_parameterized', 'templates_literal'), len(templates)),
        (('resource_path_templates', 'other_path_templates'), len(templates)),
        (('bundles_already_manifest_linked', 'bundles_newly_attributed'), len(matched)),
        (('combined_attributed_bundles',), len(linked) + len(newly_attributed)),
    ):
        if sum(summary[part] for part in parts) != total:
            raise ValueError(f'Inconsistent attribution count: {parts[0]}')
    return coverage, summary


def stage_outputs(stage, source, coverage, matches, entities, summary):
    with closing(sqlite3.connect(stage / DB_NAME)) as db, db:
        db.execute('PRAGMA foreign_keys=ON')
        db.executescript(SCHEMA)
        db.execute('INSERT INTO source VALUES (?, ?, ?, ?, ?)', tuple(source.values()))
        db.executemany('INSERT INTO templates VALUES (?, ?, ?, ?, ?, ?, ?, ?)', coverage)
        db.executemany('INSERT INTO bundle_matches VALUES (?, ?, ?, ?, ?, ?)', matches)
        db.executemany('INSERT INTO template_entity_links VALUES (?, ?, ?, ?, ?)', entities)
    with (stage / CSV_NAME).open('w', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(COVERAGE_COLUMNS)
        writer.writerows(coverage)
    (stage / SUMMARY_NAME).write_text(json.dumps(summary, indent=2, sort_keys=True) + '\n',
                                      encoding='utf-8')


def validate_outputs(stage, privacy):
    with closing(readonly(stage / DB_NAME)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('Resource paths database failed integrity check')
        if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise ValueError('Resource paths database failed foreign key check')
        for table, in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'"):
            privacy.validate(table, 'SQLite schema')
            quoted = table.replace('"', '""')
            rows = db.execute(f'SELECT * FROM "{quoted}"')
            privacy.validate(tuple(column[0] for column in rows.description), 'SQLite schema',
                             source_key=table == 'source')
            for row in rows:
                privacy.validate(row, 'SQLite row')
    with (stage / CSV_NAME).open(encoding='utf-8', newline='') as stream:
        for row in csv.reader(stream):
            privacy.validate(row, 'CSV cell')
    privacy.validate(json.loads((stage / SUMMARY_NAME).read_text(encoding='utf-8')), 'JSON summary',
                     source_keys=True)


def build(inputs=Inputs()):
    privacy = Privacy()
    files = inputs.files()
    contents, fingerprints = snapshot_files(files)
    source, verified, manifest = verify_pins(contents, fingerprints)
    names = catalog_source.catalog_from(contents['catalog']).keys()
    if len(names) != inputs.expected_bundles:
        raise ValueError('Unexpected catalog bundle count')
    templates, filtered = extract_templates(contents['constants'], verified, privacy)

    with closing(readonly(files['manifest_db'])) as manifest_db, \
            closing(readonly(files['master_db'])) as master_db:
        for db in (manifest_db, master_db):
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
        linked = manifest_links(manifest_db, names, source, manifest)
        if {name for name, in master_db.execute('SELECT path FROM resources')} != names:
            raise ValueError('Master database bundle inventory mismatch')
        ids = master_ids(master_db)

    start = perf_counter()
    matches, entities = match_bundles(names, templates, linked, ids, privacy)
    match_seconds = perf_counter() - start
    coverage, summary = report(source, templates, filtered, names, linked, matches, entities)
    verify_unchanged(files, fingerprints)
    with tempfile.TemporaryDirectory(prefix='.resource-paths-', dir=inputs.destination) as tmp:
        stage = Path(tmp)
        stage_outputs(stage, source, coverage, matches, entities, summary)
        validate_outputs(stage, privacy)
        verify_unchanged(files, fingerprints)
        publish_atomic_set([(stage / name, inputs.destination / name) for name in OUTPUTS])
    return summary, match_seconds


if __name__ == '__main__':
    summary, elapsed = build()
    print(f"Matched {summary['bundles_matched']:,} of {summary['bundles_total']:,} bundles "
          f"across {summary['templates_matched']} templates in {elapsed:.3f}s.")
