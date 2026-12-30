"""Recover serialized element types offline. Unity's Array cannot distinguish T[] from List<T>."""
from collections import Counter, defaultdict
from contextlib import ExitStack, closing, contextmanager
import csv
from dataclasses import dataclass
import getpass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from recover_semantics import (SYNC_OWNER, _definitions, accepted_inferences, catalog_source,
                               compare, csv_rows, is_excluded, metadata_extract, open_readonly,
                               publish_atomic_set, verify_pins)


SERIALIZED_TYPES = _definitions('recover_declarations', 'SERIALIZED_TYPES').SERIALIZED_TYPES
DB, CSV, SUMMARY = 'collections.sqlite3', 'collection_elements.csv', 'collections_summary.json'
SOURCE = ('catalog', 'metadata', 'version', 'declarations_sha256', 'evidence_sha256')
SCOPES = ('assembly_csharp', 'api', 'player_state', 'sync_define')
COLUMNS = ('type_index', 'wire_element_type', 'element_type', 'container_kind', 'witness_count',
           'game_fields', 'api_fields', 'player_state_fields', 'sync_define_fields')


@dataclass(frozen=True)
class Inputs:
    out: Path = compare.OUT
    catalog: Path = compare.DEFAULT_CACHE / catalog_source.CATALOG
    metadata: Path = metadata_extract.DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat'

    @property
    def dest(self):
        return self.out / 'recovery'

    def files(self):
        return dict(code=self.out / 'code.json', catalog=self.catalog, metadata=self.metadata,
                    declaration_pins=self.dest / 'declarations.json',
                    declarations=self.dest / 'declarations.txt', evidence=self.dest / 'field_evidence.csv',
                    api_catalog=self.dest / 'api_catalog_summary.json',
                    semantics=self.dest / 'semantics_summary.json')


@contextmanager
def snapshot(inputs):
    """Validate upstream pins and hold read transactions while using each database."""
    data = {k: p.read_bytes() for k, p in inputs.files().items()}
    fingerprints = {k: sha256(v).hexdigest() for k, v in data.items()}
    source = verify_pins(data)
    source['evidence_sha256'] = fingerprints['evidence']
    dbs = {}
    with ExitStack() as stack:
        for name in ('assets', 'api_catalog', 'semantics'):
            path = inputs.dest / (name + '.sqlite3')
            db = dbs[name] = stack.enter_context(closing(open_readonly(path)))
            db.execute('BEGIN')
            keys = SOURCE[:1] if name == 'assets' else SOURCE[:4]
            if db.execute(f"SELECT {', '.join(keys)} FROM source").fetchall() != [
                    tuple(source[k] for k in keys)]:
                raise ValueError(f'{name} source mismatch')
            if Path(str(path) + '-wal').exists():
                raise ValueError('Expected a standalone snapshot database')
            with path.open('rb') as stream:
                digest = sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
                fingerprints[path.name] = digest.hexdigest()
            if name == 'assets':
                continue
            summary = json.loads(data[name])
            keys = SOURCE if name == 'api_catalog' else SOURCE[:4]
            if summary.get('errors') != [] or any(summary.get(k) != source[k] for k in keys):
                raise ValueError(f'{name} summary mismatch')
            if name == 'api_catalog':
                for scope in ('api', 'player_state'):
                    total, missing = db.execute(
                        f"SELECT count(*), count(*) FILTER (WHERE resolution_source='unresolved') "
                        f"FROM {scope}_fields").fetchone()
                    if (total, missing) != (summary[scope + '_fields_total'],
                                            summary[scope + '_fields_unresolved']):
                        raise ValueError('API field count mismatch')
            else:
                total, typed = db.execute(
                    "SELECT count(*), count(*) FILTER (WHERE type_source!='unresolved') "
                    "FROM sync_define_fields").fetchone()
                if (total, typed) != (summary['sync_define_fields'], summary['sync_define_typed']):
                    raise ValueError('Sync field count mismatch')
        yield source, fingerprints, data, dbs


def privacy_filter():
    users = {os.getenv('USERNAME'), os.getenv('USER'), getpass.getuser(), Path.home().name}
    names = [re.escape(name) if len(name) >= 3 else rf'(?<![^\W_]){re.escape(name)}(?![^\W_])'
             for name in users if name]
    username = re.compile('|'.join(names), re.I) if names else None

    def unsafe(value):
        # No published identifier or digest needs a path separator.
        return isinstance(value, str) and bool(
            '/' in value or '\\' in value or is_excluded(value) or username and username.search(value))
    return unsafe


def summary_values(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from summary_values(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from summary_values(item)
    else:
        yield value


def fields(meta, owner):
    t = meta.types[owner]
    for field in meta.span(meta.fields, t[8], t[18]):
        yield meta.string(field[0]), field[1]


def array_elements(nodes, position):
    """Stay inside the immediate Array subtree, including for arrays of structs."""
    level = nodes[position]['m_Level']
    if position + 1 >= len(nodes):
        return
    child = nodes[position + 1]
    if child['m_Level'] != level + 1 or child['m_Type'] != 'Array':
        return
    for j in range(position + 2, len(nodes)):
        node = nodes[j]
        if node['m_Level'] <= level + 1:
            break
        if node['m_Level'] == level + 2 and node['m_Name'] == 'data':
            yield node


def witnesses(meta, db, short_names, accepted):
    """Mirror layout_fields' parent stack, including data nodes in unbound layouts."""
    owners = defaultdict(list)
    for i, name in enumerate(meta.names):
        if not metadata_extract.EXCLUDED.search(name):
            owners[meta.image[i].removesuffix('.dll'), name].append(i)
    cache = {}
    limit = min(meta.byval)
    for assembly, cls, data in db.execute("""
            SELECT s.assembly, s.class, l.nodes FROM layouts l
            LEFT JOIN (SELECT DISTINCT assembly, class, hash FROM scripts) s
            ON l.hash=s.hash"""):
        matches = owners.get((assembly, cls), ())
        root = matches[0] if len(matches) == 1 else None
        stack = []
        nodes = json.loads(data)
        for j, node in enumerate(nodes):
            level, kind, name = node['m_Level'], node['m_Type'], node['m_Name']
            while stack and stack[-1][0] >= level:
                stack.pop()
            parent = root if level == 1 else None
            if level > 1 and stack and stack[-1][0] == level - 1:
                parent = stack[-1][1]
            matches = short_names.get(kind, ())
            owner = matches[0] if len(matches) == 1 and kind not in ('Array', 'vector') else None
            stack.append((level, owner))
            if parent is None or metadata_extract.EXCLUDED.search(meta.names[parent]):
                continue
            if level > 1 and name in ('Array', 'size', 'data'):
                continue
            if metadata_extract.EXCLUDED.search(name):
                continue
            if parent not in cache:
                members = cache[parent] = defaultdict(list)
                for i in meta.chain(parent):
                    for field, index in fields(meta, i):
                        members[field].append(index)
            indices = cache[parent].get(name, ())
            if len(indices) == 1 and 0 <= indices[0] < limit and indices[0] not in accepted:
                for element in array_elements(nodes, j):
                    yield indices[0], element


def resolve_element(node, meta, short_names):
    wire = node['m_Type']
    if wire in ('UInt8', 'Array', 'vector'):
        return None
    if wire == 'ColorRGBA' and node.get('m_ByteSize') == 4:
        return 'UnityEngine.Color32'
    if wire in SERIALIZED_TYPES:
        return SERIALIZED_TYPES[wire]
    pointer = re.fullmatch(r'PPtr<\$?(\w+)>', wire)
    names = [meta.names[i] for i in short_names.get(pointer[1] if pointer else wire, ())
             if not metadata_extract.EXCLUDED.search(meta.names[i])]
    return names[0] if len(names) == 1 else None


def collection_types(meta, db, accepted, unsafe):
    short_names = defaultdict(list)
    for i, t in enumerate(meta.types):
        short_names[meta.string(t[0])].append(i)
    votes = defaultdict(Counter)
    for index, node in witnesses(meta, db, short_names, accepted):
        votes[index][node['m_Type'], resolve_element(node, meta, short_names)] += 1

    # Count distinct indices per reason before suppressing any unsafe strings.
    stats = dict(accepted_collection_indices=0, ambiguous_collection_indices=0,
                 unmapped_wire_indices=0, skipped_uint8_indices=0, filtered_collection_indices=0)
    rows = []
    for index, candidates in sorted(votes.items()):
        filtered = any(unsafe(w) or unsafe(t) for w, t in candidates)
        stats['filtered_collection_indices'] += filtered
        stats['skipped_uint8_indices'] += any(w == 'UInt8' for w, t in candidates)
        stats['unmapped_wire_indices'] += any(w != 'UInt8' and t is None for w, t in candidates)
        stats['ambiguous_collection_indices'] += len(candidates) > 1
        wire, resolved = next(iter(candidates)) if len(candidates) == 1 and not filtered else (None, None)
        ok = int(resolved is not None)
        stats['accepted_collection_indices'] += ok
        rows.append((index, wire, resolved, 'array_or_list', sum(candidates.values()), ok))
    return rows, stats


def field_refs(meta, api, semantics):
    for i in meta.game:
        for name, index in fields(meta, i):
            yield 'assembly_csharp', meta.names[i], name, index
    for scope in ('api', 'player_state'):
        for owner, name, raw in api.execute(f"""
                SELECT t.full_name, f.name, f.raw_type FROM {scope}_fields f
                JOIN {scope}_types t USING(type_id)
                WHERE f.resolution_source='unresolved' AND f.raw_type GLOB 'Type#*'"""):
            yield scope, owner, name, int(raw[5:])
    for name, index in semantics.execute("""
            SELECT field_name, metadata_type_index FROM sync_define_fields
            WHERE name_redacted=0 AND type_redacted=0 AND type_source='unresolved'
            AND resolved_type IS NULL"""):
        yield 'sync_define', SYNC_OWNER, name, index


def field_uses(refs, accepted, unsafe):
    rows, filtered = [], Counter()
    for scope, owner, name, index in refs:
        if index not in accepted:
            continue
        element = accepted[index]
        if any(not s or unsafe(s) for s in (owner, name, element)):
            filtered[scope] += 1
        else:
            rows.append((scope, owner, name, index, element))
    return rows, filtered


def build(source, data, dbs):
    meta = metadata_extract.Metadata(data['metadata'])
    unsafe = privacy_filter()
    inferred = accepted_inferences(csv_rows(data['evidence']))
    types, metrics = collection_types(meta, dbs['assets'], inferred, unsafe)
    accepted = {row[0]: row[2] for row in types if row[-1]}
    refs = field_refs(meta, dbs['api_catalog'], dbs['semantics'])
    uses, filtered = field_uses(refs, accepted, unsafe)
    counts = Counter((index, scope) for scope, owner, name, index, element in uses)
    elements = [(*row[:5], *(counts[row[0], scope] for scope in SCOPES)) for row in types if row[-1]]
    covered = Counter(row[0] for row in uses)
    typed = json.loads(data['semantics'])['sync_define_typed']
    summary = dict(**source, **metrics,
                   layouts_scanned=dbs['assets'].execute('SELECT count(*) FROM layouts').fetchone()[0],
                   game_fields_covered=covered['assembly_csharp'], api_fields_covered=covered['api'],
                   player_state_fields_covered=covered['player_state'],
                   sync_define_fields_covered=covered['sync_define'],
                   sync_define_total_typed_with_collections=typed + covered['sync_define'],
                   field_uses_matched=len(uses) + sum(filtered.values()), field_uses_stored=len(uses),
                   field_uses_filtered=sum(filtered.values()), field_uses_filtered_by_scope=dict(filtered),
                   errors=[])
    return summary, types, uses, elements


def stage_outputs(stage, summary, types, uses, elements):
    unsafe = privacy_filter()
    if any(unsafe(cell) for rows in (types, uses, elements, [COLUMNS]) for row in rows for cell in row):
        raise ValueError('Unsafe collection row')
    if any(unsafe(value) for value in summary_values(summary)):
        raise ValueError('Unsafe collection summary')
    if summary['errors']:
        raise ValueError('Collection audit failed')
    with closing(sqlite3.connect(stage / DB)) as db, db:
        db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE source(catalog TEXT, metadata TEXT, version TEXT,
                                declarations_sha256 TEXT, evidence_sha256 TEXT);
            CREATE TABLE collection_types(type_index INTEGER PRIMARY KEY, wire_element_type TEXT,
                element_type TEXT, container_kind TEXT, witness_count INTEGER, is_accepted INTEGER);
            CREATE TABLE collection_field_uses(scope TEXT, owner_type TEXT, field_name TEXT,
                type_index INTEGER REFERENCES collection_types, element_type TEXT,
                PRIMARY KEY(scope, owner_type, field_name));
        """)
        db.execute('INSERT INTO source VALUES(?,?,?,?,?)', tuple(summary[k] for k in SOURCE))
        db.executemany('INSERT INTO collection_types VALUES(?,?,?,?,?,?)', types)
        db.executemany('INSERT INTO collection_field_uses VALUES(?,?,?,?,?)', uses)
    with (stage / CSV).open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(COLUMNS)
        writer.writerows(elements)
    (stage / SUMMARY).write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')


def run(inputs=Inputs()):
    with snapshot(inputs) as (source, fingerprints, data, dbs):
        result = build(source, data, dbs)
    with tempfile.TemporaryDirectory(prefix='.collections-', dir=inputs.dest) as tmp:
        stage = Path(tmp)
        stage_outputs(stage, *result)
        with snapshot(inputs) as (_, current, _, _):
            if fingerprints != current:
                raise ValueError('Collection inputs changed before publication')
            publish_atomic_set([(stage / name, inputs.dest / name) for name in (DB, CSV, SUMMARY)])
    return result[0]


if __name__ == '__main__':
    print(json.dumps(run(), indent=2))
