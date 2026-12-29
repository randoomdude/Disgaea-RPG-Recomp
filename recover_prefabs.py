"""Decode all Assembly-CSharp and UI-Event prefab bundles, fields, and persistent events."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, wait, FIRST_COMPLETED
from contextlib import closing
from functools import lru_cache
import gc
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import zlib

from asset_index import DEFAULT_CACHE, DEST, OUT, ROOT
from compare_dmm import write_csv
from metadata_extract import DEFAULT_DATA, Metadata
import recover_media_and_ui as media
from recover_scenes import connections
from snapshot import CATALOG, sha

UI_EVENT_CLASSES = frozenset({
    'UnityEngine.UI.Button',
    'UnityEngine.UI.Toggle',
    'UnityEngine.UI.Slider',
    'UnityEngine.UI.Dropdown',
    'UnityEngine.UI.InputField',
    'UnityEngine.UI.ScrollRect',
    'UnityEngine.EventSystems.EventTrigger',
})
HEADER_KEYS = frozenset({'m_Script', 'm_GameObject', 'm_Enabled', 'm_Name'})
CALLBACK_COLUMNS = (
    'bundle',
    'source_class',
    'event',
    'target_class',
    'method',
    'calls',
    'direct_declarations',
    'inherited_declarations',
)
DB_NAME = 'prefabs.sqlite3'
CSV_NAME = 'prefab_callbacks.csv'
SUMMARY_NAME = 'prefab_summary.json'

SCHEMA = """
CREATE TABLE source(catalog TEXT, metadata TEXT);
CREATE TABLE bundles(
    bundle TEXT PRIMARY KEY,
    digest TEXT,
    game_components INTEGER,
    ui_event_components INTEGER,
    event_calls INTEGER
);
CREATE TABLE components(
    bundle TEXT,
    id INTEGER,
    game_object INTEGER,
    game_object_name TEXT,
    enabled INTEGER,
    assembly TEXT,
    class TEXT,
    hash TEXT,
    size INTEGER,
    status TEXT,
    fields_zlib BLOB,
    PRIMARY KEY(bundle, id)
);
CREATE TABLE events(
    bundle TEXT,
    source INTEGER,
    source_class TEXT,
    field TEXT,
    file_id INTEGER,
    target INTEGER,
    target_class TEXT,
    method TEXT
);
"""
INDEXES = """
CREATE INDEX events_by_source ON events(bundle, source);
CREATE INDEX components_by_class ON components(class);
"""


def verify_inputs(assets_db, code, catalog_path=None, metadata_path=None):
    """Verify catalog and global-metadata.dat digests match code.json and assets.sqlite3."""
    cat_path = catalog_path or (DEFAULT_CACHE / CATALOG)
    meta_path = metadata_path or (DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat')
    cat_raw = cat_path.read_bytes()
    cat_digest = media.verify_catalog(cat_raw, code, assets_db)
    meta_raw = meta_path.read_bytes()
    meta_digest = sha(meta_raw)
    if meta_digest != code['dmm_metadata_sha256']:
        raise ValueError('Metadata SHA-256 mismatch')
    return cat_digest, meta_digest, cat_raw, meta_raw


def load_prefab_bundle(name, digest):
    """Reject empty/root/traversal paths, then delegate strict load to recover_media_and_ui."""
    if not name or name in ('.', '..') or '\0' in name or '\\' in name or ':' in name:
        raise ValueError(f'Unsafe bundle path: {name}')
    root_resolved = media.ROOT.resolve()
    resolved = (media.ROOT / name).resolve()
    if resolved == root_resolved or not resolved.is_relative_to(root_resolved):
        raise ValueError(f'Unsafe bundle path: {name}')
    return media.load_bundle(name, digest)


def select_jobs(assets_db):
    """Select all prefab bundles binding >=1 Assembly-CSharp or UI-Event MonoBehaviour."""
    ui_sorted = tuple(sorted(UI_EVENT_CLASSES))
    placeholders = ','.join('?' for _ in ui_sorted)
    rows = assets_db.execute(f"""
        SELECT DISTINCT b.bundle, b.digest
        FROM bundles b
        JOIN bindings bd ON bd.bundle = b.bundle
        WHERE b.bundle LIKE 'prefabs/%'
          AND (bd.assembly = 'Assembly-CSharp' OR bd.class IN ({placeholders}))
        ORDER BY b.bundle
    """, ui_sorted).fetchall()
    selected = {name for name, _ in rows}
    scripts_by_bundle = defaultdict(dict)
    for bundle, sid, assembly, cls_name, shash in assets_db.execute(
            "SELECT bundle, id, assembly, class, hash FROM scripts WHERE bundle LIKE 'prefabs/%'"):
        if bundle in selected:
            scripts_by_bundle[bundle][sid] = (assembly, cls_name, shash)
    return [(name, digest, scripts_by_bundle[name]) for name, digest in rows]


def is_header_only(obj, header):
    """True when a MonoBehaviour has only the 32-byte empty header."""
    return obj.byte_size == 32 and not header.m_Name and obj.get_raw_data()[28:] == bytes(4)


def decode_bundle_objects(bundle, digest, scripts, env):
    """Extract target components and persistent UnityEvent calls from a loaded UnityPy env."""
    go_names = {}
    native_types = {}
    mb_classes = {}
    targets = []
    for obj in env.objects:
        kind = obj.type.name
        if kind == 'GameObject':
            name = obj.peek_name()
            if name is None:
                name = obj.read_typetree()['m_Name']
            go_names[obj.path_id] = name
        elif kind != 'MonoBehaviour':
            native_types[obj.path_id] = 'UnityEngine.' + kind
        else:
            header = obj.parse_monobehaviour_head()
            ref = header.m_Script
            info = scripts.get(ref.m_PathID) if ref.m_FileID == 0 else None
            if info is not None:
                mb_classes[obj.path_id] = info
                assembly, cls_name, shash = info
                if assembly == 'Assembly-CSharp' or cls_name in UI_EVENT_CLASSES:
                    targets.append((obj, header, assembly, cls_name, shash))

    components = []
    events = []
    game_components = 0
    ui_event_components = 0
    for obj, header, assembly, cls_name, shash in targets:
        is_game = assembly == 'Assembly-CSharp'
        if is_game:
            game_components += 1
        else:
            ui_event_components += 1
        st = obj.serialized_type
        type_hash = st.old_type_hash.hex() if st is not None and st.old_type_hash else ''
        blob = None
        status = 'missing layout'
        if shash != type_hash or shash == '0' * 32:
            status = 'unverified hash'
        elif st is not None and getattr(st, 'node', None) is not None:
            data = obj.read_typetree(check_read=True)
            if (data['m_Script']['m_PathID'] != header.m_Script.m_PathID
                    or data['m_GameObject']['m_PathID'] != header.m_GameObject.m_PathID):
                raise ValueError(f'Header mismatch in {bundle} object {obj.path_id}')
            fields = {k: v for k, v in data.items() if k not in HEADER_KEYS}
            if is_game:
                blob = zlib.compress(json.dumps(fields, separators=(',', ':')).encode('utf-8'), 1)
            for path, file_id, target, method in connections(fields):
                if not method:
                    continue
                target_class = None
                if file_id == 0 and target:
                    t_info = mb_classes.get(target)
                    target_class = t_info[1] if t_info is not None else native_types.get(target)
                events.append((bundle, obj.path_id, cls_name, path, file_id, target, target_class, method))
            status = 'decoded'
        elif is_header_only(obj, header):
            status = 'header only'
            if is_game:
                blob = zlib.compress(b'{}', 1)
        go_id = header.m_GameObject.m_PathID
        components.append((
            bundle,
            obj.path_id,
            go_id,
            go_names.get(go_id, ''),
            int(header.m_Enabled),
            assembly,
            cls_name,
            shash,
            obj.byte_size,
            status,
            blob,
        ))
    bundle_row = (bundle, digest, game_components, ui_event_components, len(events))
    return bundle_row, components, events


def extract_bundle(job):
    name, digest, scripts = job
    env = load_prefab_bundle(name, digest)
    return decode_bundle_objects(name, digest, scripts, env)


def process_batch(jobs):
    out = [extract_bundle(job) for job in jobs]
    gc.collect()
    return out


def resolve_callbacks_from_db(db, meta, csv_path):
    """Resolve grouped prefab events against attached meta.* tables and write CSV."""
    ids = defaultdict(list)
    seen = set()
    for idx, image, name in db.execute('SELECT id, image, full_name FROM meta.types'):
        if (idx in seen
                or idx not in meta.image
                or meta.image[idx] != image
                or not 0 <= idx < len(meta.names)
                or meta.names[idx] != name):
            raise ValueError(f'Callback type mismatch at index {idx}')
        seen.add(idx)
        ids[name].append(idx)
    if len(seen) != len(meta.image):
        raise ValueError('Incomplete metadata type index')
    method_counts = Counter((i, name) for i, name in db.execute('SELECT type_id, name FROM meta.methods'))
    if method_counts != Counter((m[1], meta.string(m[0])) for m in meta.methods):
        raise ValueError('Callback method index mismatch')

    @lru_cache(maxsize=None)
    def declarations(target, method):
        matches = ids.get(target, ())
        direct = sum(method_counts[(idx, method)] for idx in matches)
        inherited = 0
        if len(matches) == 1:
            owner, = matches
            inherited = sum(method_counts[(idx, method)] > 0 for idx in meta.chain(owner) if idx != owner)
        return direct, inherited

    rows = []
    for bundle, source_class, event, target_class, method, calls in db.execute("""
        SELECT e.bundle,
               e.source_class,
               CASE WHEN instr(e.field, '.m_PersistentCalls') > 0
                    THEN substr(e.field, 1, instr(e.field, '.m_PersistentCalls') - 1)
                    ELSE e.field END AS event,
               e.target_class,
               e.method,
               COUNT(*) AS calls
        FROM events e
        GROUP BY 1, 2, 3, 4, 5
        ORDER BY 1, 2, 3, 4, 5
    """):
        direct, inherited = declarations(target_class, method)
        rows.append(dict(
            bundle=bundle,
            source_class=source_class,
            event=event,
            target_class=target_class,
            method=method,
            calls=calls,
            direct_declarations=direct,
            inherited_declarations=inherited,
        ))
    write_csv(csv_path, rows, columns=CALLBACK_COLUMNS)
    direct_calls = sum(r['calls'] for r in rows if r['direct_declarations'])
    inherited_calls = sum(
        r['calls'] for r in rows
        if not r['direct_declarations'] and r['inherited_declarations']
    )
    null_target_calls = sum(r['calls'] for r in rows if r['target_class'] is None)
    unmatched_non_null_calls = sum(
        r['calls'] for r in rows
        if r['target_class'] is not None
        and not r['direct_declarations']
        and not r['inherited_declarations']
    )
    return dict(
        direct_calls=direct_calls,
        inherited_calls=inherited_calls,
        resolved_calls=direct_calls + inherited_calls,
        null_target_calls=null_target_calls,
        unmatched_non_null_calls=unmatched_non_null_calls,
    )


def callback_map(db, metadata_raw, metadata_hash, csv_path, metadata_db_path=None):
    """Verify metadata SHA-256, attach metadata.sqlite3 read-only, and resolve callbacks."""
    if sha(metadata_raw) != metadata_hash:
        raise ValueError('Callback metadata mismatch')
    meta = Metadata(metadata_raw)
    meta_db = metadata_db_path or (OUT / 'extracted/metadata.sqlite3')
    db.execute('ATTACH DATABASE ? AS meta', (meta_db.resolve().as_uri() + '?mode=ro',))
    try:
        return resolve_callbacks_from_db(db, meta, csv_path)
    finally:
        db.execute('DETACH DATABASE meta')


def build_summary(db, cat_digest, meta_digest, callback_stats, top_limit=25):
    def scalar(sql):
        return db.execute('SELECT ' + sql).fetchone()[0]

    status_counts = dict(db.execute('SELECT status, COUNT(*) FROM components GROUP BY status'))
    event_calls = scalar('COUNT(*) FROM events')
    top_rows = db.execute("""
        SELECT c.assembly,
               c.class,
               COUNT(*) AS components,
               SUM(CASE WHEN c.status = 'decoded' THEN 1 ELSE 0 END) AS decoded,
               COALESCE(ev.calls, 0) AS event_calls
        FROM components c
        LEFT JOIN (
            SELECT comp.assembly AS assembly, comp.class AS class, COUNT(*) AS calls
            FROM events e
            JOIN components comp ON comp.bundle = e.bundle AND comp.id = e.source
            GROUP BY comp.assembly, comp.class
        ) ev ON ev.assembly = c.assembly AND ev.class = c.class
        GROUP BY c.assembly, c.class
        ORDER BY components DESC, c.class ASC
        LIMIT ?
    """, (top_limit,)).fetchall()
    return dict(
        catalog=cat_digest,
        metadata=meta_digest,
        bundles=scalar('COUNT(*) FROM bundles'),
        target_components=scalar('COUNT(*) FROM components'),
        decoded=status_counts.get('decoded', 0),
        header_only=status_counts.get('header only', 0),
        missing_layout=status_counts.get('missing layout', 0),
        unverified_hash=status_counts.get('unverified hash', 0),
        game_components=scalar("COUNT(*) FROM components WHERE assembly = 'Assembly-CSharp'"),
        game_decoded=scalar("COUNT(*) FROM components WHERE assembly = 'Assembly-CSharp' AND status = 'decoded'"),
        ui_event_components=scalar("COUNT(*) FROM components WHERE assembly != 'Assembly-CSharp'"),
        event_calls=event_calls,
        **callback_stats,
        top_classes=[
            dict(assembly=asm, **{'class': cls_name}, components=cnt, decoded=dec, event_calls=calls)
            for asm, cls_name, cnt, dec, calls in top_rows
        ],
        errors=[],
    )


def scan_prefabs(workers, jobs, db, batch_size=24):
    """Process bundles in bounded in-flight batches and stream inserts into SQLite."""
    batches = iter(jobs[i:i + batch_size] for i in range(0, len(jobs), batch_size))
    max_in_flight = max(workers * 3, 2)
    processed = 0
    next_log = 500
    with ProcessPoolExecutor(max_workers=workers) as pool:
        pending = set()
        for _ in range(max_in_flight):
            chunk = next(batches, None)
            if chunk is None:
                break
            pending.add(pool.submit(process_batch, chunk))
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                results = fut.result()
                bundle_rows = []
                comp_rows = []
                event_rows = []
                for b_row, comps, evs in results:
                    bundle_rows.append(b_row)
                    comp_rows.extend(comps)
                    event_rows.extend(evs)
                db.executemany('INSERT INTO bundles VALUES(?,?,?,?,?)', bundle_rows)
                if comp_rows:
                    db.executemany('INSERT INTO components VALUES(?,?,?,?,?,?,?,?,?,?,?)', comp_rows)
                if event_rows:
                    db.executemany('INSERT INTO events VALUES(?,?,?,?,?,?,?,?)', event_rows)
                processed += len(results)
                chunk = next(batches, None)
                if chunk is not None:
                    pending.add(pool.submit(process_batch, chunk))
            if processed >= next_log or processed == len(jobs):
                print(f'{processed} / {len(jobs)}', flush=True)
                gc.collect()
                next_log += 500
    if processed != len(jobs):
        raise ValueError(f'Incomplete prefab scan: {processed} != {len(jobs)}')


def build(workers, batch_size=24):
    start = time.monotonic()
    code_path = OUT / 'code.json'
    code = json.loads(code_path.read_text(encoding='utf-8'))
    with closing(media.readonly(DEST / 'assets.sqlite3')) as assets:
        cat_digest, meta_digest, cat_raw, meta_raw = verify_inputs(assets, code)
        jobs = select_jobs(assets)
    print(f'Verified catalog & metadata. Decoding {len(jobs)} prefab bundles with {workers} workers.', flush=True)
    DEST.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=DEST) as tmp:
        tmp = Path(tmp)
        db_path = tmp / DB_NAME
        csv_path = tmp / CSV_NAME
        summary_path = tmp / SUMMARY_NAME
        with closing(sqlite3.connect(db_path.resolve().as_uri(), uri=True)) as db:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO source VALUES(?,?)', (cat_digest, meta_digest))
            scan_prefabs(workers, jobs, db, batch_size=batch_size)
            db.executescript(INDEXES)
            db.commit()
            callback_stats = callback_map(db, meta_raw, meta_digest, csv_path)
            summary = build_summary(db, cat_digest, meta_digest, callback_stats)
            db.commit()
        # Re-verify pinned inputs immediately before atomic publish.
        with closing(media.readonly(DEST / 'assets.sqlite3')) as assets:
            code_after = json.loads(code_path.read_text(encoding='utf-8'))
            cat_digest_after, meta_digest_after, cat_raw_after, meta_raw_after = verify_inputs(assets, code_after)
        if (code_after != code or cat_digest_after != cat_digest or meta_digest_after != meta_digest
                or cat_raw_after != cat_raw or meta_raw_after != meta_raw):
            raise ValueError('Catalog, metadata, or code.json changed during prefab recovery')
        report = json.dumps(summary, indent=2) + '\n'
        summary_path.write_text(report, encoding='utf-8')
        media.publish_atomic_set([
            (db_path, DEST / DB_NAME),
            (csv_path, DEST / CSV_NAME),
            (summary_path, DEST / SUMMARY_NAME),
        ])
    elapsed = time.monotonic() - start
    print(report)
    print(f'Finished in {elapsed:.1f} seconds')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers', type=int, default=5)
    parser.add_argument('--batch-size', type=int, default=24)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error('--workers must be positive')
    if args.batch_size < 1:
        parser.error('--batch-size must be positive')
    build(args.workers, batch_size=args.batch_size)
