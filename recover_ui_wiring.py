"""Unified read-only UI wiring, AnimatorController callback, and GameTextSetter audit.

Joins scenes, prefabs, base player assets, metadata, animation callback CSVs, and
master GameText GUIDs without importing UnityPy or exposing GameTextSetter values.
"""
import argparse
import ast
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import csv
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import tempfile
from types import SimpleNamespace
import uuid
import zlib

from metadata31 import GAME, Metadata31, qualified


def _definitions(module, *names, **dependencies):
    """Reuse selected pure definitions from trusted siblings with eager UnityPy imports.

    Skip all imports and unrelated module initialization. Keep each namespace
    private, without replacing modules or import hooks in the calling process.
    """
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


metadata_extract = _definitions('metadata_extract', 'DEFAULT_DATA', 'EXCLUDED', 'SENSITIVE',
                                'Metadata', Path=Path, re=re, GAME=GAME, qualified=qualified, Metadata31=Metadata31)
recover_media_and_ui = _definitions('recover_media_and_ui', 'publish_atomic_set', 'readonly',
                                    Path=Path, uuid=uuid, sqlite3=sqlite3)
snap = _definitions('snapshot', 'CATALOG')
compare = _definitions('compare_dmm', 'DEFAULT_CACHE', 'OUT', 'write_csv', Path=Path, csv=csv)

OUT = compare.OUT
CATALOG_PATH = compare.DEFAULT_CACHE / snap.CATALOG
METADATA = metadata_extract.DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat'
VERSION = '4.6.4'
CATALOG_464 = '24fe3ae0b11ae1f435e12fe3f94c05647c298e87833117d58d08a2ec90d38a99'
DB_NAME = 'ui_wiring.sqlite3'
CSV_NAME = 'controller_graph.csv'
SUMMARY_NAME = 'ui_wiring_summary.json'
GAMETEXT_CLASS = 'Modules.GameText.Components.GameTextSetter'

GRAPH_COLUMNS = (
    'source_domain', 'source_class', 'event_field', 'target_class', 'method',
    'calls', 'distinct_containers', 'direct_declarations',
    'inherited_declarations', 'resolution_status',
)

FORBIDDEN_PATH = re.compile(
    r'[A-Za-z]:[/\\]|\\\\[A-Za-z0-9_.-]+|'
    r'(?:^|[\s"\'(\[,=])/(?:Users|home|etc|var|usr|tmp|opt|root|mnt|workspace|private|Volumes)/',
    re.I,
)

SCHEMA = """
CREATE TABLE source(catalog TEXT, metadata TEXT, version TEXT);
CREATE TABLE wiring_sources(
    source_domain TEXT PRIMARY KEY,
    db_name TEXT,
    containers INTEGER,
    total_components INTEGER,
    decoded_components INTEGER,
    persistent_event_calls INTEGER,
    direct_calls INTEGER,
    inherited_only_calls INTEGER,
    null_target_calls INTEGER,
    unmatched_non_null_calls INTEGER,
    excluded_event_rows INTEGER,
    gametext_setter_total INTEGER,
    gametext_setter_with_guid INTEGER,
    gametext_setter_with_content INTEGER,
    gametext_setter_gt_matches INTEGER
);
CREATE TABLE persistent_edges(
    source_domain TEXT,
    container TEXT,
    source_id INTEGER,
    source_class TEXT,
    event_field TEXT,
    file_id INTEGER,
    target_id INTEGER,
    target_class TEXT,
    method TEXT,
    resolution_status TEXT
);
CREATE INDEX persistent_edges_by_classes
    ON persistent_edges(source_domain, source_class, target_class, method);
CREATE INDEX persistent_edges_by_status
    ON persistent_edges(resolution_status);
CREATE TABLE controller_graph(
    source_domain TEXT,
    source_class TEXT,
    event_field TEXT,
    target_class TEXT,
    method TEXT,
    calls INTEGER,
    distinct_containers INTEGER,
    direct_declarations INTEGER,
    inherited_declarations INTEGER,
    resolution_status TEXT,
    PRIMARY KEY(source_domain, source_class, event_field, target_class, method)
);
CREATE TABLE anim_summary(
    source_domain TEXT PRIMARY KEY,
    csv_name TEXT,
    summary_name TEXT,
    controllers INTEGER,
    total_events INTEGER,
    non_empty_events INTEGER,
    distinct_methods INTEGER,
    csv_rows INTEGER,
    csv_total_calls INTEGER,
    csv_non_empty_calls INTEGER,
    excluded_method_rows INTEGER
);
CREATE TABLE anim_methods(
    source_domain TEXT,
    method TEXT,
    calls INTEGER,
    distinct_entries INTEGER,
    global_csharp_declarations INTEGER,
    PRIMARY KEY(source_domain, method)
);
CREATE TABLE gametext_setters(
    source_domain TEXT,
    container TEXT,
    component_id INTEGER,
    source_type INTEGER,
    has_guid INTEGER,
    has_content INTEGER,
    guid_matches_master_gt INTEGER,
    PRIMARY KEY(source_domain, container, component_id)
);
CREATE TABLE scene_links_summary(
    metric TEXT,
    category TEXT,
    count INTEGER,
    PRIMARY KEY(metric, category)
);
CREATE TABLE shared_classes(
    class_name TEXT PRIMARY KEY,
    in_scenes INTEGER,
    in_prefabs INTEGER,
    in_base INTEGER,
    domain_count INTEGER,
    scene_decoded INTEGER,
    prefab_decoded INTEGER,
    base_decoded INTEGER,
    total_decoded INTEGER
);
"""


def is_excluded(value):
    return bool(value and (metadata_extract.EXCLUDED.search(value)
                           or metadata_extract.SENSITIVE.search(value)))


def _path_guard_context():
    home = Path.home()
    roots = {str(home).lower(), home.as_posix().lower()}
    try:
        resolved = OUT.resolve()
        roots.add(str(resolved).lower())
        roots.add(resolved.as_posix().lower())
    except OSError:
        pass
    roots.discard('')
    user_patterns = [
        re.compile(rf'\b{re.escape(user)}\b', re.I)
        for user in {home.name, os.environ.get('USERNAME', ''), os.environ.get('USER', '')}
        if len(user) >= 3
    ]
    return tuple(roots), tuple(user_patterns)


def validate_no_local_paths(text, label, _ctx=None):
    if not text:
        return
    if FORBIDDEN_PATH.search(text):
        raise ValueError(f'Absolute path leaked into {label}')
    roots, user_patterns = _path_guard_context() if _ctx is None else _ctx
    lowered = text.lower()
    for needle in roots:
        if needle in lowered:
            raise ValueError(f'Local path leaked into {label}')
    for pat in user_patterns:
        if pat.search(text):
            raise ValueError(f'Local username leaked into {label}')


def normalize_event_field(field):
    if not field:
        return ''
    idx = field.find('.m_PersistentCalls')
    return field[:idx] if idx > 0 else field


def _disgaea_db_path():
    return OUT.parent / 'database/disgaea.sqlite3'


def _verify_pins(code=None, raw_meta=None):
    loaded = json.loads((OUT / 'code.json').read_text(encoding='utf-8'))
    if loaded.get('version') != VERSION:
        raise ValueError(f"Expected DMM version {VERSION}, got {loaded.get('version')!r}")
    if code is not None and loaded != code:
        raise ValueError('code.json changed during audit')
    cat_digest = sha256(CATALOG_PATH.read_bytes()).hexdigest()
    if cat_digest != loaded['dmm_catalog']:
        raise ValueError('Catalog file digest mismatch')
    raw = METADATA.read_bytes()
    meta_digest = sha256(raw).hexdigest()
    if meta_digest != loaded['dmm_metadata_sha256']:
        raise ValueError('Metadata digest mismatch')
    if raw_meta is not None and raw != raw_meta:
        raise ValueError('Metadata changed during audit')
    return loaded, raw


def _verify_source_table(db, schema, expected_cols, expected_vals):
    cols = ','.join(expected_cols)
    rows = db.execute(f'SELECT {cols} FROM {schema}.source').fetchall()
    if rows != [tuple(expected_vals)]:
        raise ValueError(f'Source pin mismatch in {schema}: {rows!r}')


def _verify_metadata_index(db, meta):
    ids = defaultdict(list)
    seen = set()
    for idx, image, name in db.execute('SELECT id,image,full_name FROM types'):
        if (idx in seen or idx not in meta.image or meta.image[idx] != image
                or not 0 <= idx < len(meta.names) or meta.names[idx] != name):
            raise ValueError(f'Metadata type mismatch at index {idx}')
        seen.add(idx)
        ids[name].append(idx)
    if len(seen) != len(meta.image):
        raise ValueError('Incomplete metadata type index')
    methods = Counter(db.execute('SELECT type_id,name FROM methods'))
    if methods != Counter((m[1], meta.string(m[0])) for m in meta.methods):
        raise ValueError('Metadata method index mismatch')
    return ids, methods


def _verify_output_sqlite(db_path):
    """Ensure no EXCLUDED/SENSITIVE value, path, username, or GameTextSetter payload leaks."""
    with closing(recover_media_and_ui.readonly(db_path)) as db:
        tables = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )]
        gt_cols = [r[1] for r in db.execute('PRAGMA table_info(gametext_setters)')]
        for forbidden in ('content', 'text_guid', 'textguid', 'raw_guid', 'guid'):
            if forbidden in [c.lower() for c in gt_cols]:
                raise ValueError(f'Forbidden column {forbidden} in gametext_setters')
        ctx = _path_guard_context()
        for table in tables:
            seen_strs = set()
            for row in db.execute(f'SELECT * FROM {table}'):
                for val in row:
                    if isinstance(val, str) and val not in seen_strs:
                        seen_strs.add(val)
                        if is_excluded(val):
                            raise ValueError(f'Excluded/sensitive string leaked into {table}: {val!r}')
                        validate_no_local_paths(val, table, _ctx=ctx)


@contextmanager
def open_inputs():
    code, raw = _verify_pins()
    dest = OUT / 'recovery'
    catalog = code['dmm_catalog']
    metadata_sha = code['dmm_metadata_sha256']
    version = code['version']
    meta_db_path = OUT / 'extracted/metadata.sqlite3'
    disgaea_path = _disgaea_db_path()

    conns = {}
    try:
        for name, path in (
            ('assets', dest / 'assets.sqlite3'),
            ('scenes', dest / 'scenes.sqlite3'),
            ('prefabs', dest / 'prefabs.sqlite3'),
            ('base', dest / 'base_assets.sqlite3'),
            ('ui_programs', dest / 'ui_programs.sqlite3'),
            ('battle_programs', dest / 'battle_programs.sqlite3'),
            ('meta', meta_db_path),
            ('disgaea', disgaea_path),
        ):
            conn = recover_media_and_ui.readonly(path)
            conn.execute('PRAGMA query_only=ON')
            conn.execute('BEGIN')
            conns[name] = conn

        _verify_source_table(conns['assets'], 'main', ('catalog',), (catalog,))
        _verify_source_table(conns['prefabs'], 'main', ('catalog', 'metadata'), (catalog, metadata_sha))
        _verify_source_table(conns['base'], 'main', ('catalog', 'metadata', 'version'),
                             (catalog, metadata_sha, version))
        _verify_source_table(conns['ui_programs'], 'main', ('catalog', 'version'), (catalog, version))
        _verify_source_table(conns['battle_programs'], 'main', ('catalog',), (catalog,))

        scene_count = conns['scenes'].execute('SELECT count(*) FROM scenes').fetchone()[0]
        if scene_count != code['scenes']:
            raise ValueError(f"scenes count mismatch: {scene_count} != {code['scenes']}")
        behaviour_count = conns['scenes'].execute('SELECT count(*) FROM components').fetchone()[0]
        if behaviour_count != code['dmm_behaviours']:
            raise ValueError(
                f"scenes components count mismatch: {behaviour_count} != {code['dmm_behaviours']}"
            )

        meta = metadata_extract.Metadata(raw)
        ids, methods = _verify_metadata_index(conns['meta'], meta)
        yield conns, code, raw, meta, ids, methods
    finally:
        for conn in conns.values():
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _resolve_method(target_class, method, ids, methods, meta, cache):
    if not target_class:
        return 0, 0, 'null_target'
    key = (target_class, method)
    cached = cache.get(key)
    if cached is not None:
        return cached
    matches = ids.get(target_class, ())
    direct = sum(methods[idx, method] for idx in matches)
    inherited = 0
    if len(matches) == 1:
        owner, = matches
        inherited = sum(methods[idx, method] > 0 for idx in meta.chain(owner) if idx != owner)
    if direct:
        status = 'direct'
    elif inherited:
        status = 'inherited_only'
    else:
        status = 'unmatched_non_null'
    result = (direct, inherited, status)
    cache[key] = result
    return result


def _collect_persistent_wiring(conns, meta, ids, methods):
    cache = {}
    domain_specs = (
        (
            'scene', 'scenes.sqlite3',
            'SELECT count(*) FROM scenes',
            'SELECT count(*), count(*) FILTER (WHERE status="decoded") FROM components',
            """SELECT CAST(e.scene AS TEXT), e.source, coalesce(c.class, ''),
                      e.field, e.file_id, e.target, coalesce(e.target_class, ''), e.method
               FROM events e
               LEFT JOIN components c ON e.scene=c.scene AND e.source=c.id
               ORDER BY e.scene, e.source, e.field, e.file_id, e.target, e.method""",
        ),
        (
            'prefab', 'prefabs.sqlite3',
            'SELECT count(*) FROM bundles',
            'SELECT count(*), count(*) FILTER (WHERE status="decoded") FROM components',
            """SELECT bundle, source, coalesce(source_class, ''),
                      field, file_id, target, coalesce(target_class, ''), method
               FROM events
               ORDER BY bundle, source, field, file_id, target, method""",
        ),
        (
            'base', 'base_assets.sqlite3',
            'SELECT count(*) FROM files',
            'SELECT count(*), count(*) FILTER (WHERE status="decoded") FROM components',
            """SELECT file, source, coalesce(source_class, ''),
                      field, file_id, target, coalesce(target_class, ''), method
               FROM events
               ORDER BY file, source, field, file_id, target, method""",
        ),
    )

    wiring_sources = {}
    edge_rows = []
    excluded_edges = 0
    graph_acc = {}
    totals = Counter()

    for domain, db_name, containers_sql, comp_sql, events_sql in domain_specs:
        conn = conns[{'scene': 'scenes', 'prefab': 'prefabs', 'base': 'base'}[domain]]
        containers = conn.execute(containers_sql).fetchone()[0]
        total_comp, decoded_comp = conn.execute(comp_sql).fetchone()
        ev_total = 0
        status_counts = Counter()
        dom_excluded = 0

        for container, source_id, source_class, field, file_id, target_id, target_class, method in conn.execute(events_sql):
            ev_total += 1
            norm_field = normalize_event_field(field)
            direct, inherited, status = _resolve_method(target_class, method, ids, methods, meta, cache)
            status_counts[status] += 1

            class_or_method_excl = (
                is_excluded(source_class) or is_excluded(target_class) or is_excluded(method)
            )
            container_excl = is_excluded(container)

            if class_or_method_excl or container_excl:
                dom_excluded += 1
            else:
                edge_rows.append((
                    domain, container, int(source_id), source_class, norm_field,
                    int(file_id), int(target_id), target_class, method, status,
                ))

            key = (domain, source_class, norm_field, target_class, method)
            entry = graph_acc.get(key)
            if entry is None:
                graph_acc[key] = [0, set(), direct, inherited, status, class_or_method_excl]
                entry = graph_acc[key]
            entry[0] += 1
            entry[1].add(container)

        excluded_edges += dom_excluded
        totals[f'{domain}_decoded_components'] = decoded_comp
        totals['total_decoded_components'] += decoded_comp
        totals['persistent_event_calls'] += ev_total
        totals['direct_calls'] += status_counts['direct']
        totals['inherited_only_calls'] += status_counts['inherited_only']
        totals['null_target_calls'] += status_counts['null_target']
        totals['unmatched_non_null_calls'] += status_counts['unmatched_non_null']

        wiring_sources[domain] = dict(
            source_domain=domain,
            db_name=db_name,
            containers=containers,
            total_components=total_comp,
            decoded_components=decoded_comp,
            persistent_event_calls=ev_total,
            direct_calls=status_counts['direct'],
            inherited_only_calls=status_counts['inherited_only'],
            null_target_calls=status_counts['null_target'],
            unmatched_non_null_calls=status_counts['unmatched_non_null'],
            excluded_event_rows=dom_excluded,
        )

    graph_rows = []
    filtered_graph_rows = 0
    filtered_graph_calls = 0
    for key in sorted(graph_acc):
        domain, source_class, norm_field, target_class, method = key
        calls, containers_set, direct, inherited, status, is_excl_row = graph_acc[key]
        if is_excl_row:
            filtered_graph_rows += 1
            filtered_graph_calls += calls
            continue
        graph_rows.append(dict(
            source_domain=domain,
            source_class=source_class,
            event_field=norm_field,
            target_class=target_class,
            method=method,
            calls=calls,
            distinct_containers=len(containers_set),
            direct_declarations=direct,
            inherited_declarations=inherited,
            resolution_status=status,
        ))

    return wiring_sources, edge_rows, excluded_edges, graph_rows, filtered_graph_rows, filtered_graph_calls, totals


def _collect_anim_callbacks(code):
    dest = OUT / 'recovery'
    catalog = code['dmm_catalog']
    metadata_sha = code['dmm_metadata_sha256']
    specs = (
        ('battle', 'battle_callbacks.csv', 'battle_trace_summary.json', 'declarations'),
        ('ui', 'ui_callbacks.csv', 'ui_trace_summary.json', 'global_csharp_declarations'),
        ('base', 'base_anim_callbacks.csv', 'base_trace_summary.json', 'global_csharp_declarations'),
    )
    anim_summary = []
    anim_methods = []
    total_controllers = 0
    total_events = 0
    filtered_methods = 0

    for domain, csv_name, sum_name, decl_col in specs:
        summary = json.loads((dest / sum_name).read_text(encoding='utf-8'))
        if summary.get('catalog') != catalog:
            raise ValueError(f'Catalog mismatch in {sum_name}')
        if 'metadata' in summary and summary['metadata'] != metadata_sha:
            raise ValueError(f'Metadata mismatch in {sum_name}')
        if 'errors' in summary and summary['errors']:
            raise ValueError(f'Errors present in {sum_name}: {summary["errors"]!r}')

        if domain == 'battle':
            controllers = int(summary['counts']['machines'])
            ev_total = int(summary['counts']['events'])
            non_empty_expected = None
            distinct_expected = None
        elif domain == 'ui':
            controllers = int(summary['ui_controllers'])
            ev_total = int(summary['total_events'])
            non_empty_expected = int(summary['non_empty_events'])
            distinct_expected = int(summary['distinct_methods'])
        else:
            controllers = int(summary['base_controllers'])
            ev_total = int(summary['total_events'])
            non_empty_expected = int(summary['non_empty_events'])
            distinct_expected = int(summary['distinct_methods'])

        with (dest / csv_name).open(encoding='utf-8-sig', newline='') as fh:
            reader = csv.DictReader(fh)
            rows = list(reader)

        csv_total_calls = 0
        csv_non_empty_calls = 0
        excluded_method_rows = 0
        by_method = {}
        distinct_nonempty = set()

        for row in rows:
            method = (row.get('method') or '').strip()
            calls = int(row['calls'])
            decl = int(row.get(decl_col) or 0)
            csv_total_calls += calls
            if not method:
                continue
            csv_non_empty_calls += calls
            distinct_nonempty.add(method)
            if is_excluded(method):
                excluded_method_rows += 1
                continue
            entry = by_method.get(method)
            if entry is None:
                by_method[method] = [0, 0, decl]
                entry = by_method[method]
            entry[0] += calls
            entry[1] += 1
            if decl > entry[2]:
                entry[2] = decl

        if domain == 'battle':
            if csv_total_calls != ev_total:
                raise ValueError(
                    f'{csv_name} call sum {csv_total_calls} != {sum_name} events {ev_total}'
                )
        else:
            if csv_non_empty_calls != non_empty_expected:
                raise ValueError(
                    f'{csv_name} non-empty calls {csv_non_empty_calls} != {non_empty_expected}'
                )
            if csv_total_calls != non_empty_expected:
                raise ValueError(
                    f'{csv_name} call sum {csv_total_calls} != {non_empty_expected}'
                )
            if non_empty_expected > ev_total:
                raise ValueError(
                    f'{sum_name} non_empty_events {non_empty_expected} > total_events {ev_total}'
                )
        if distinct_expected is not None and len(distinct_nonempty) != distinct_expected:
            raise ValueError(
                f'{csv_name} distinct methods {len(distinct_nonempty)} != {distinct_expected}'
            )

        filtered_methods += excluded_method_rows
        total_controllers += controllers
        total_events += ev_total

        anim_summary.append((
            domain, csv_name, sum_name, controllers, ev_total,
            csv_non_empty_calls, len(distinct_nonempty), len(rows),
            csv_total_calls, csv_non_empty_calls, excluded_method_rows,
        ))
        for method in sorted(by_method):
            calls, entries, decl = by_method[method]
            anim_methods.append((domain, method, calls, entries, decl))

    return anim_summary, anim_methods, total_controllers, total_events, filtered_methods


def _collect_gametext_setters(conns, wiring_sources):
    """Audit GameTextSetter presence flags ONLY. Never store or print content or textGuid."""
    disgaea = conns['disgaea']
    gt_guids = set()
    for table in ('gt_gametext_extend_jp', 'gt_gametext_update_jp'):
        for (guid,) in disgaea.execute(f'SELECT guid FROM {table}'):
            if isinstance(guid, str) and guid:
                gt_guids.add(guid)

    stored_rows = []
    filtered_components = 0
    filtered_containers = set()
    total = with_guid = with_content = gt_matches = 0

    domain_queries = (
        ('scene', 'SELECT CAST(scene AS TEXT), id, fields_zlib FROM components WHERE class=? ORDER BY scene, id'),
        ('prefab', 'SELECT bundle, id, fields_zlib FROM components WHERE class=? ORDER BY bundle, id'),
        ('base', 'SELECT file, id, fields_zlib FROM components WHERE class=? ORDER BY file, id'),
    )
    for domain, query in domain_queries:
        d_total = d_guid = d_content = d_match = 0
        conn = conns[{'scene': 'scenes', 'prefab': 'prefabs', 'base': 'base'}[domain]]
        for container, component_id, blob in conn.execute(query, (GAMETEXT_CLASS,)):
            d_total += 1
            source_type = -1
            has_guid = 0
            has_content = 0
            matches_gt = 0
            if blob is not None:
                payload = json.loads(zlib.decompress(blob))
                raw_st = payload.get('sourceType')
                if isinstance(raw_st, bool):
                    source_type = int(raw_st)
                elif isinstance(raw_st, int):
                    source_type = raw_st
                raw_guid = payload.get('textGuid')
                if isinstance(raw_guid, str) and raw_guid:
                    has_guid = 1
                    if raw_guid in gt_guids:
                        matches_gt = 1
                raw_content = payload.get('content')
                if isinstance(raw_content, str) and raw_content:
                    has_content = 1
                # Drop references immediately; never serialize or log raw values.
                del raw_guid, raw_content, payload
            d_guid += has_guid
            d_content += has_content
            d_match += matches_gt
            if is_excluded(container):
                filtered_components += 1
                filtered_containers.add((domain, container))
            else:
                stored_rows.append((
                    domain, container, int(component_id),
                    int(source_type), int(has_guid), int(has_content), int(matches_gt),
                ))

        total += d_total
        with_guid += d_guid
        with_content += d_content
        gt_matches += d_match
        wiring_sources[domain]['gametext_setter_total'] = d_total
        wiring_sources[domain]['gametext_setter_with_guid'] = d_guid
        wiring_sources[domain]['gametext_setter_with_content'] = d_content
        wiring_sources[domain]['gametext_setter_gt_matches'] = d_match

    return (
        stored_rows, filtered_components, len(filtered_containers),
        total, with_guid, with_content, gt_matches,
    )


def _collect_scene_links_and_shared_classes(conns):
    scenes_db = conns['scenes']
    total, local_n, ext_n, event_n, ref_n, local_ev, ext_ev, local_ref, ext_ref = scenes_db.execute("""
        SELECT
            count(*),
            coalesce(sum(file_id = 0), 0),
            coalesce(sum(file_id != 0), 0),
            coalesce(sum(method != ''), 0),
            coalesce(sum(method = ''), 0),
            coalesce(sum(file_id = 0 AND method != ''), 0),
            coalesce(sum(file_id != 0 AND method != ''), 0),
            coalesce(sum(file_id = 0 AND method = ''), 0),
            coalesce(sum(file_id != 0 AND method = ''), 0)
        FROM links
    """).fetchone()

    resolved_n, unresolved_n = scenes_db.execute("""
        SELECT
            coalesce(sum(coalesce(c.class, n.class) IS NOT NULL), 0),
            coalesce(sum(coalesce(c.class, n.class) IS NULL), 0)
        FROM links l
        LEFT JOIN components c ON l.file_id=0 AND l.scene=c.scene AND l.target=c.id
        LEFT JOIN native_targets n ON l.file_id=0 AND l.scene=n.scene AND l.target=n.id
    """).fetchone()

    link_rows = [
        ('totals', 'all_links', int(total)),
        ('scope', 'local_file_id_0', int(local_n)),
        ('scope', 'external_file_id_nonzero', int(ext_n)),
        ('kind', 'persistent_event', int(event_n)),
        ('kind', 'object_reference', int(ref_n)),
        ('scope_kind', 'local_event', int(local_ev)),
        ('scope_kind', 'external_event', int(ext_ev)),
        ('scope_kind', 'local_object_ref', int(local_ref)),
        ('scope_kind', 'external_object_ref', int(ext_ref)),
        ('resolution', 'resolved_target', int(resolved_n)),
        ('resolution', 'unresolved_target', int(unresolved_n)),
    ]

    top_added = 0
    for cls, cnt in scenes_db.execute("""
        SELECT coalesce(c.class, n.class) AS target_class, count(*) AS cnt
        FROM links l
        LEFT JOIN components c ON l.file_id=0 AND l.scene=c.scene AND l.target=c.id
        LEFT JOIN native_targets n ON l.file_id=0 AND l.scene=n.scene AND l.target=n.id
        WHERE coalesce(c.class, n.class) IS NOT NULL
        GROUP BY 1
        ORDER BY cnt DESC, target_class ASC
    """):
        if is_excluded(cls):
            continue
        link_rows.append(('top_target_class', cls, int(cnt)))
        top_added += 1
        if top_added >= 50:
            break

    domain_counts = {}
    for domain in ('scene', 'prefab', 'base'):
        c = Counter()
        conn = conns[{'scene': 'scenes', 'prefab': 'prefabs', 'base': 'base'}[domain]]
        for cls, n in conn.execute("""
            SELECT class, count(*) FROM components
            WHERE assembly='Assembly-CSharp' AND class IS NOT NULL AND status='decoded'
            GROUP BY class
        """):
            if not is_excluded(cls):
                c[cls] = int(n)
        domain_counts[domain] = c

    all_classes = sorted(
        set(domain_counts['scene']) | set(domain_counts['prefab']) | set(domain_counts['base'])
    )
    shared_rows = []
    single_domain = 0
    all_three = 0
    two_or_more = 0
    for cls in all_classes:
        s_n = domain_counts['scene'].get(cls, 0)
        p_n = domain_counts['prefab'].get(cls, 0)
        b_n = domain_counts['base'].get(cls, 0)
        in_s, in_p, in_b = int(s_n > 0), int(p_n > 0), int(b_n > 0)
        d_count = in_s + in_p + in_b
        if d_count == 1:
            single_domain += 1
        if d_count == 3:
            all_three += 1
        if d_count >= 2:
            two_or_more += 1
        shared_rows.append((cls, in_s, in_p, in_b, d_count, s_n, p_n, b_n, s_n + p_n + b_n))

    stats = dict(
        scene_links_total=int(total),
        scene_links_local=int(local_n),
        scene_links_external=int(ext_n),
        scene_links_event=int(event_n),
        scene_links_object_ref=int(ref_n),
        shared_classes_total=len(shared_rows),
        single_domain_classes=single_domain,
        shared_classes_all_three=all_three,
        shared_classes_two_or_more=two_or_more,
    )
    return link_rows, shared_rows, stats


def build():
    with open_inputs() as (conns, code, raw, meta, ids, methods):
        (
            wiring_sources, edge_rows, excluded_edges,
            graph_rows, filtered_graph_rows, filtered_graph_calls, totals,
        ) = _collect_persistent_wiring(conns, meta, ids, methods)

        anim_summary, anim_methods, total_controllers, total_events, filtered_anim_methods = (
            _collect_anim_callbacks(code)
        )
        gt_rows, gt_filtered, gt_filtered_containers, gt_total, gt_guid, gt_content, gt_matches = (
            _collect_gametext_setters(conns, wiring_sources)
        )
        link_rows, shared_rows, link_stats = _collect_scene_links_and_shared_classes(conns)

    errors = []
    if totals['persistent_event_calls'] != (
        totals['direct_calls'] + totals['inherited_only_calls']
        + totals['null_target_calls'] + totals['unmatched_non_null_calls']
    ):
        errors.append('Persistent event call reconciliation mismatch')
    if code['dmm_catalog'] == CATALOG_464:
        expected_464 = dict(
            total_decoded_components=339408,
            scene_decoded_components=152110,
            prefab_decoded_components=161963,
            base_decoded_components=25335,
            persistent_event_calls=89066,
            total_anim_controllers=14430,
            total_anim_events=428882,
            gametext_setter_total=71926,
            scene_links_total=174782,
        )
        observed = dict(
            total_decoded_components=totals['total_decoded_components'],
            scene_decoded_components=totals['scene_decoded_components'],
            prefab_decoded_components=totals['prefab_decoded_components'],
            base_decoded_components=totals['base_decoded_components'],
            persistent_event_calls=totals['persistent_event_calls'],
            total_anim_controllers=total_controllers,
            total_anim_events=total_events,
            gametext_setter_total=gt_total,
            scene_links_total=link_stats['scene_links_total'],
        )
        for key, expected_val in expected_464.items():
            if observed[key] != expected_val:
                errors.append(f'4.6.4 parity mismatch for {key}: {observed[key]} != {expected_val}')

    resolved_calls = totals['direct_calls'] + totals['inherited_only_calls']
    summary = dict(
        version=code['version'],
        catalog=code['dmm_catalog'],
        metadata=code['dmm_metadata_sha256'],
        total_decoded_components=totals['total_decoded_components'],
        scene_decoded_components=totals['scene_decoded_components'],
        prefab_decoded_components=totals['prefab_decoded_components'],
        base_decoded_components=totals['base_decoded_components'],
        persistent_event_calls=totals['persistent_event_calls'],
        persistent_direct_calls=totals['direct_calls'],
        persistent_inherited_only_calls=totals['inherited_only_calls'],
        persistent_resolved_calls=resolved_calls,
        persistent_null_target_calls=totals['null_target_calls'],
        persistent_unmatched_non_null_calls=totals['unmatched_non_null_calls'],
        persistent_edges_stored=len(edge_rows),
        persistent_edges_filtered=excluded_edges,
        controller_graph_rows=len(graph_rows),
        controller_graph_filtered_rows=filtered_graph_rows,
        controller_graph_filtered_calls=filtered_graph_calls,
        distinct_source_classes=len({r['source_class'] for r in graph_rows if r['source_class']}),
        distinct_target_classes=len({r['target_class'] for r in graph_rows if r['target_class']}),
        total_anim_controllers=total_controllers,
        total_anim_events=total_events,
        anim_methods_filtered=filtered_anim_methods,
        gametext_setter_total=gt_total,
        gametext_setter_with_guid=gt_guid,
        gametext_setter_with_content=gt_content,
        gametext_setter_gt_matches=gt_matches,
        gametext_setters_stored=len(gt_rows),
        gametext_setters_filtered=gt_filtered,
        gametext_setters_filtered_containers=gt_filtered_containers,
        **link_stats,
        errors=errors,
    )
    if errors:
        raise ValueError('UI wiring audit errors: ' + '; '.join(errors))

    payload = dict(
        wiring_sources=[
            (
                s['source_domain'], s['db_name'], s['containers'],
                s['total_components'], s['decoded_components'],
                s['persistent_event_calls'], s['direct_calls'],
                s['inherited_only_calls'], s['null_target_calls'],
                s['unmatched_non_null_calls'], s['excluded_event_rows'],
                s['gametext_setter_total'], s['gametext_setter_with_guid'],
                s['gametext_setter_with_content'], s['gametext_setter_gt_matches'],
            )
            for s in (wiring_sources[d] for d in ('scene', 'prefab', 'base'))
        ],
        edge_rows=edge_rows,
        graph_rows=graph_rows,
        anim_summary=anim_summary,
        anim_methods=anim_methods,
        gt_rows=gt_rows,
        link_rows=link_rows,
        shared_rows=shared_rows,
    )
    return code, raw, summary, payload


def publish(code, raw, summary, payload):
    dest = OUT / 'recovery'
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest) as directory:
        tmp = Path(directory)
        db_path = tmp / DB_NAME
        with closing(sqlite3.connect(db_path)) as out_db:
            out_db.executescript(SCHEMA)
            out_db.execute(
                'INSERT INTO source(catalog, metadata, version) VALUES (?, ?, ?)',
                (code['dmm_catalog'], code['dmm_metadata_sha256'], code['version']),
            )
            out_db.executemany(
                'INSERT INTO wiring_sources VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                payload['wiring_sources'],
            )
            out_db.executemany(
                'INSERT INTO persistent_edges VALUES (?,?,?,?,?,?,?,?,?,?)',
                payload['edge_rows'],
            )
            out_db.executemany(
                'INSERT INTO controller_graph VALUES (?,?,?,?,?,?,?,?,?,?)',
                [tuple(r[c] for c in GRAPH_COLUMNS) for r in payload['graph_rows']],
            )
            out_db.executemany(
                'INSERT INTO anim_summary VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                payload['anim_summary'],
            )
            out_db.executemany(
                'INSERT INTO anim_methods VALUES (?,?,?,?,?)',
                payload['anim_methods'],
            )
            out_db.executemany(
                'INSERT INTO gametext_setters VALUES (?,?,?,?,?,?,?)',
                payload['gt_rows'],
            )
            out_db.executemany(
                'INSERT INTO scene_links_summary VALUES (?,?,?)',
                payload['link_rows'],
            )
            out_db.executemany(
                'INSERT INTO shared_classes VALUES (?,?,?,?,?,?,?,?,?)',
                payload['shared_rows'],
            )
            out_db.commit()

        _verify_output_sqlite(db_path)

        csv_path = tmp / CSV_NAME
        compare.write_csv(csv_path, payload['graph_rows'], GRAPH_COLUMNS)
        csv_text = csv_path.read_text(encoding='utf-8-sig')
        validate_no_local_paths(csv_text, CSV_NAME)
        with csv_path.open(encoding='utf-8-sig', newline='') as fh:
            for row in csv.DictReader(fh):
                for key in ('source_class', 'target_class', 'method'):
                    if is_excluded(row[key]):
                        raise ValueError(f'Excluded/sensitive value leaked into {CSV_NAME}: {row[key]!r}')

        summary_text = json.dumps(summary, indent=2, sort_keys=True) + '\n'
        validate_no_local_paths(summary_text, SUMMARY_NAME)
        if is_excluded(summary_text):
            raise ValueError(f'Excluded/sensitive value leaked into {SUMMARY_NAME}')
        (tmp / SUMMARY_NAME).write_text(summary_text, encoding='utf-8')

        # Re-verify pins unchanged immediately before atomic publish, summary written last.
        _verify_pins(code=code, raw_meta=raw)
        recover_media_and_ui.publish_atomic_set([
            (db_path, dest / DB_NAME),
            (csv_path, dest / CSV_NAME),
            (tmp / SUMMARY_NAME, dest / SUMMARY_NAME),
        ])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    code, raw, summary, payload = build()
    publish(code, raw, summary, payload)
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
