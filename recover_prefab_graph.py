"""Index UnityFS prefab hierarchy metadata and verify the streamed graph offline."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
import csv
import gc
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import struct
import subprocess
import tempfile
import time
from typing import NamedTuple

import UnityPy

from asset_index import DEFAULT_CACHE, DEST, OUT, ROOT
from metadata_extract import DEFAULT_DATA, EXCLUDED, SENSITIVE
from recover_media_and_ui import publish_atomic_set, readonly
from recover_prefabs import UI_EVENT_CLASSES
from snapshot import CATALOG, catalog_from, sha

VERSION = '4.6.4'
EXPECTED_BUNDLES = 13_893
EXPECTED_SCRIPT_BUNDLES = 11_105
EXPECTED_TARGETS = 161_963
UI_TYPES = ('Canvas', 'CanvasGroup', 'Camera', 'Animator')
TRANSFORM_TYPES = ('Transform', 'RectTransform')
TEMPLATES = Path(__file__).resolve().parent / 'recovery_templates'
DB_NAME = 'prefab_graph.sqlite3'
CSV_NAME = 'prefab_hierarchy_summary.csv'
SUMMARY_NAME = 'prefab_graph_summary.json'
CS_DIR = 'prefab_graph'
CS_FILES = (
    'PrefabGraph.cs', 'CheckPrefabGraph.cs', 'PrefabGraph.csproj',
    'PrefabGraph.dll', 'PrefabGraph.runtimeconfig.json',
)
ARCHIVE_HEADER = struct.Struct('<4sIi')
ARCHIVE_MAGIC = b'PGRF'
ARCHIVE_VERSION = 1
REPORT_FIELDS = (
    'bundles', 'game_objects', 'transforms', 'rect_transforms', 'roots',
    'max_depth', 'monobehaviours', 'target_monobehaviours', 'roundtrip_bytes',
)

BUNDLE_COLUMNS = (
    'bundle_idx', 'bundle', 'digest', 'total_objects', 'game_objects', 'roots',
    'max_depth', 'transforms', 'rect_transforms', 'components', 'monobehaviours',
    'target_monobehaviours', 'canvases', 'canvas_groups', 'cameras', 'animators',
    'redacted_game_objects', 'bundle_redacted',
)
CSV_COLUMNS = (
    'bundle_idx', 'bundle', 'total_objects', 'game_objects', 'roots', 'max_depth',
    'transforms', 'rect_transforms', 'monobehaviours', 'target_monobehaviours',
    'redacted_game_objects',
)
SCHEMA = """
CREATE TABLE source(
    catalog TEXT NOT NULL, metadata TEXT NOT NULL, version TEXT NOT NULL,
    prefabs_manifest_sha256 TEXT NOT NULL
);
CREATE TABLE prefab_bundles(
    bundle_idx INTEGER PRIMARY KEY, bundle TEXT UNIQUE NOT NULL, digest TEXT NOT NULL,
    total_objects INTEGER NOT NULL, game_objects INTEGER NOT NULL, roots INTEGER NOT NULL,
    max_depth INTEGER NOT NULL, transforms INTEGER NOT NULL, rect_transforms INTEGER NOT NULL,
    components INTEGER NOT NULL, monobehaviours INTEGER NOT NULL, target_monobehaviours INTEGER NOT NULL,
    canvases INTEGER NOT NULL, canvas_groups INTEGER NOT NULL, cameras INTEGER NOT NULL,
    animators INTEGER NOT NULL, redacted_game_objects INTEGER NOT NULL, bundle_redacted INTEGER NOT NULL
);
CREATE TABLE game_objects(
    bundle_idx INTEGER NOT NULL, path_id INTEGER NOT NULL, name TEXT, name_redacted INTEGER NOT NULL,
    layer INTEGER NOT NULL, tag INTEGER NOT NULL, is_active INTEGER NOT NULL, transform_id INTEGER NOT NULL,
    component_count INTEGER NOT NULL, mb_count INTEGER NOT NULL, PRIMARY KEY(bundle_idx, path_id)
) WITHOUT ROWID;
CREATE TABLE transforms(
    bundle_idx INTEGER NOT NULL, path_id INTEGER NOT NULL, game_object_id INTEGER NOT NULL,
    is_rect INTEGER NOT NULL, parent_id INTEGER NOT NULL, sibling_index INTEGER NOT NULL,
    child_count INTEGER NOT NULL, depth INTEGER NOT NULL, PRIMARY KEY(bundle_idx, path_id)
) WITHOUT ROWID;
CREATE TABLE ui_nodes(
    bundle_idx INTEGER NOT NULL, path_id INTEGER NOT NULL, type_name TEXT NOT NULL,
    game_object_id INTEGER NOT NULL, render_mode INTEGER, sorting_order INTEGER, alpha REAL,
    interactable INTEGER, blocks_raycasts INTEGER, controller_file_id INTEGER, controller_path_id INTEGER,
    PRIMARY KEY(bundle_idx, path_id)
) WITHOUT ROWID;
CREATE TABLE object_counts(type_name TEXT PRIMARY KEY, count INTEGER NOT NULL);
"""

WINDOWS_PATH = re.compile(r'(?<![A-Za-z0-9])[A-Za-z]:[\\/]')
UNC_PATH = re.compile(r'(?:\\\\|//)[^\\/\s]+[\\/][^\\/\s]+')
POSIX_PATH = re.compile(
    r'(?<![\w./\\-])/(?:etc|home|Users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|'
    r'workspace|private|Volumes|System|Applications|Library)(?![\w.-])', re.I,
)
FILE_URI = re.compile(r'\bfile:/', re.I)


def local_usernames():
    return tuple(sorted({
        name for name in (os.getenv('USERNAME'), os.getenv('USER'), getpass.getuser(), Path.home().name)
        if name
    }))


@lru_cache(maxsize=16)
def short_username_patterns(usernames):
    return tuple(
        re.compile(rf'(?<![^\W_]){re.escape(name)}(?![^\W_])', re.I)
        for name in usernames if 0 < len(name) < 3
    )


def privacy_violation(value, usernames):
    if not isinstance(value, str) or not value:
        return None
    if WINDOWS_PATH.search(value) or UNC_PATH.search(value) or POSIX_PATH.search(value) or FILE_URI.search(value):
        return 'absolute path'
    folded = value.casefold()
    if any(len(name) >= 3 and name.casefold() in folded for name in usernames) or any(
        pattern.search(value) for pattern in short_username_patterns(usernames)
    ):
        return 'local username'
    if EXCLUDED.search(value) or SENSITIVE.search(value):
        return 'restricted token'
    return None


def redact_name(name, usernames):
    return (None, 1) if privacy_violation(name, usernames) else (name, 0)


def redact_bundle(index, path, usernames):
    return (f'<redacted:prefab_{index}>', 1) if privacy_violation(path, usernames) else (path, 0)


def require_clean(value, usernames, location):
    reason = privacy_violation(value, usernames)
    if reason:
        raise ValueError(f'Privacy scan rejected {location} ({reason})')


def scan_privacy(stage, usernames):
    with closing(readonly(stage / DB_NAME)) as db:
        for table, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'"):
            quoted = '"' + table.replace('"', '""') + '"'
            # SQLite can store text in an integer column, so check every returned cell.
            for row in db.execute(f'SELECT * FROM {quoted}'):
                for value in row:
                    require_clean(value, usernames, table)
    with (stage / CSV_NAME).open(encoding='utf-8', newline='') as source:
        for row in csv.reader(source):
            for value in row:
                require_clean(value, usernames, CSV_NAME)
    for path in (stage / SUMMARY_NAME, stage / CS_DIR / 'verified.json',
                 stage / CS_DIR / 'PrefabGraph.runtimeconfig.json'):
        pending = [json.loads(path.read_text(encoding='utf-8'))]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
            else:
                require_clean(value, usernames, path.name)
    for path in (stage / CS_DIR).glob('*.cs'):
        require_clean(path.read_text(encoding='utf-8'), usernames, path.name)


def file_digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


class BundleJob(NamedTuple):
    index: int
    path: str
    digest: str
    size: int
    object_count: int
    targets: dict


@dataclass
class InputPins:
    source: tuple
    files: dict
    jobs: list


def read_pins(out_dir=OUT, dest_dir=DEST, data_dir=DEFAULT_DATA, cache_dir=DEFAULT_CACHE):
    code_raw = (out_dir / 'code.json').read_bytes()
    code = json.loads(code_raw)
    catalog_raw = (cache_dir / CATALOG).read_bytes()
    catalog = sha(catalog_raw)
    metadata = file_digest(data_dir / 'il2cpp_data/Metadata/global-metadata.dat')
    if (code.get('version'), code.get('dmm_catalog'), code.get('dmm_metadata_sha256')) != (
        VERSION, catalog, metadata,
    ):
        raise ValueError('Version, catalog or metadata differs from the code pin')
    catalog_prefabs = {
        name: entry['size'] for name, entry in catalog_from(catalog_raw).items()
        if name.startswith('prefabs/')
    }

    summary_raw = (dest_dir / 'prefab_summary.json').read_bytes()
    summary = json.loads(summary_raw)
    if (summary.get('catalog'), summary.get('metadata'), summary.get('bundles'),
        summary.get('target_components'), summary.get('errors')) != (
        catalog, metadata, EXPECTED_SCRIPT_BUNDLES, EXPECTED_TARGETS, [],
    ):
        raise ValueError('Prefab summary does not match the version or target counts')

    assets_path, targets_path = (dest_dir / name for name in ('assets.sqlite3', 'prefabs.sqlite3'))
    files = {
        'code.json': sha(code_raw), 'catalog': catalog, 'global-metadata.dat': metadata,
        'prefab_summary.json': sha(summary_raw),
        assets_path.name: file_digest(assets_path), targets_path.name: file_digest(targets_path),
    }
    with closing(readonly(assets_path)) as db:
        db.execute('BEGIN')
        if db.execute('SELECT catalog FROM source').fetchall() != [(catalog,)]:
            raise ValueError('Asset index catalog pin mismatch')
        assets = db.execute(
            "SELECT bundle, digest, size, objects FROM bundles WHERE bundle LIKE 'prefabs/%' ORDER BY bundle"
        ).fetchall()
    if len(assets) != EXPECTED_BUNDLES or {name: size for name, _, size, _ in assets} != catalog_prefabs:
        raise ValueError('Prefab bundle list or size differs from catalog')
    if any(not re.fullmatch('[0-9a-f]{64}', digest or '') or not count or count < 0
           for _, digest, _, count in assets):
        raise ValueError('Invalid asset index digest or object count')

    targets = defaultdict(dict)
    with closing(readonly(targets_path)) as db:
        db.execute('BEGIN')
        if db.execute('SELECT catalog, metadata FROM source').fetchall() != [(catalog, metadata)]:
            raise ValueError('Target components source pin mismatch')
        target_bundles = db.execute(
            'SELECT bundle, digest, game_components + ui_event_components FROM bundles'
        ).fetchall()
        for name, pid, owner in db.execute('SELECT bundle, id, game_object FROM components'):
            if not isinstance(pid, int) or not pid or not isinstance(owner, int) or pid in targets[name]:
                raise ValueError('Invalid or duplicate target component link')
            targets[name][pid] = owner
    if (len(targets), len(target_bundles), sum(map(len, targets.values()))) != (
        EXPECTED_SCRIPT_BUNDLES, EXPECTED_SCRIPT_BUNDLES, EXPECTED_TARGETS,
    ):
        raise ValueError('Unexpected number of pinned target bundles or components')
    digests = {name: digest for name, digest, _, _ in assets}
    if any(name not in targets or digests.get(name) != digest or len(targets[name]) != count
           for name, digest, count in target_bundles) or {row[0] for row in target_bundles} != targets.keys():
        raise ValueError('Target bundle digest or component count differs from pinned inputs')

    jobs = [BundleJob(index, name, digest, size, count, targets.get(name, {}))
            for index, (name, digest, size, count) in enumerate(assets)]
    manifest = json.dumps([job[:3] for job in jobs], separators=(',', ':')).encode('utf-8')
    return InputPins((catalog, metadata, VERSION, sha(manifest)), files, jobs)


def verify_pins_unchanged(before, **paths):
    if before != read_pins(**paths):
        raise ValueError('Input pin drifted while staging the prefab graph')


def bundle_bytes(root, job):
    parts = job.path.split('/')
    if parts[0] != 'prefabs' or any(part in ('', '.', '..') for part in parts) or any(
        char in job.path for char in ('\\', ':', '\0')
    ):
        raise ValueError('Unsafe bundle path')
    path = root
    for part in parts:
        path /= part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Bundle path contains a symbolic link or reparse point')
    if root.absolute() != root.resolve() or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError('Bundle path escaped its root')
    if not stat.S_ISREG(info.st_mode) or info.st_size != job.size:
        raise ValueError('Bundle size mismatch or file is not regular')
    raw = path.read_bytes()
    if not raw.startswith(b'UnityFS\0'):
        raise ValueError('Bundle is missing the UnityFS header')
    if len(raw) != job.size or sha(raw) != job.digest:
        raise ValueError('Bundle digest mismatch')
    return raw


def binary_flag(value):
    if value not in (0, 1):
        raise ValueError('Expected a binary flag')
    return int(value)


def local_pointer(ref):
    if ref['m_FileID']:
        raise ValueError('External graph reference')
    return ref['m_PathID']


class GameObject(NamedTuple):
    name: str | None
    name_redacted: int
    layer: int
    tag: int
    active: int
    component_ids: tuple


class Transform(NamedTuple):
    owner: int
    is_rect: int
    parent: int
    children: tuple


def hierarchy(transforms):
    siblings = {}
    roots = []
    for tid, transform in transforms.items():
        if transform.parent == 0:
            roots.append(tid)
        for index, child in enumerate(transform.children):
            if child in siblings or child not in transforms or transforms[child].parent != tid:
                raise ValueError('Parent-child mismatch')
            siblings[child] = index
    if len(siblings) + len(roots) != len(transforms):
        raise ValueError('Transform absent from its parent children list')

    depths = {}
    stack = [(tid, 0) for tid in roots]
    while stack:
        tid, depth = stack.pop()
        if tid in depths:
            raise ValueError('Transform cycle')
        depths[tid] = depth
        stack.extend((child, depth + 1) for child in transforms[tid].children)
    if len(depths) != len(transforms):
        raise ValueError('Transform cycle')
    return len(roots), max(depths.values(), default=0), siblings, depths


def component_links(game_objects, transforms, owners, mono_targets):
    if len(game_objects) != len(transforms):
        raise ValueError('GameObject and Transform counts differ')
    links = {}
    go_counts = {}
    for pid, go in game_objects.items():
        found_transform = []
        mb_count = 0
        for order, cid in enumerate(go.component_ids):
            if cid in links or owners.get(cid) != pid:
                raise ValueError('GameObject component backref mismatch')
            links[cid] = order
            if cid in transforms:
                found_transform.append(cid)
            mb_count += cid in mono_targets
        if len(found_transform) != 1:
            raise ValueError('GameObject must own exactly one Transform')
        go_counts[pid] = (found_transform[0], mb_count)
    if any(owner and cid not in links for cid, owner in owners.items()):
        raise ValueError('Component absent from its GameObject component list')
    return links, go_counts


def read_native_owner(obj):
    # In this Unity version, native components start with the owner pointer.
    # Use the layout to skip the bodies of large render and particle components.
    fields = obj._get_typetree_node().m_Children
    if fields and fields[0].m_Name == 'm_GameObject' and fields[0].m_ByteSize == 12:
        if obj.byte_size < 12:
            raise ValueError('Truncated component owner')
        obj.reset()
        if obj.reader.read_int():
            raise ValueError('External component owner')
        return obj.reader.read_long()
    if any(field.m_Name == 'm_GameObject' for field in fields):
        return local_pointer(obj.read_typetree()['m_GameObject'])
    return None


def ui_row(index, pid, kind, owner, data):
    render_mode = sorting_order = alpha = interactable = blocks_raycasts = controller_file = controller_path = None
    if kind == 'Canvas':
        render_mode, sorting_order = data['m_RenderMode'], data['m_SortingOrder']
    elif kind == 'CanvasGroup':
        alpha = data['m_Alpha']
        interactable = binary_flag(data['m_Interactable'])
        blocks_raycasts = binary_flag(data['m_BlocksRaycasts'])
    elif kind == 'Animator':
        controller = data['m_Controller']
        controller_file, controller_path = controller['m_FileID'], controller['m_PathID']
    return (index, pid, kind, owner, render_mode, sorting_order, alpha, interactable,
            blocks_raycasts, controller_file, controller_path)


def target_script_ids(objects):
    targets = set()
    for obj in objects:
        if obj.type.name == 'MonoScript':
            data = obj.read_typetree()
            qualified = '.'.join(filter(None, (data['m_Namespace'], data['m_ClassName'])))
            if data['m_AssemblyName'].removesuffix('.dll') == 'Assembly-CSharp' or qualified in UI_EVENT_CLASSES:
                targets.add(obj.path_id)
    return targets


def extract_bundle(job, root, usernames):
    env = UnityPy.load(bundle_bytes(root, job))
    objects = env.objects
    if len(objects) != job.object_count:
        raise ValueError('Bundle object count differs from asset index')
    if len({id(obj.assets_file) for obj in objects}) != 1:
        raise ValueError('Bundle does not have a single serialized object table')
    types = Counter()
    game_objects, transforms, owners, mono_targets, ui_rows = {}, {}, {}, {}, []
    script_targets = target_script_ids(objects)
    ids = set()

    for obj in objects:
        kind, pid = obj.type.name, obj.path_id
        types[kind] += 1
        if pid == 0 or pid in ids:
            raise ValueError('Null or duplicate object ID')
        ids.add(pid)
        if kind == 'GameObject':
            data = obj.read_typetree()
            name, redacted = redact_name(data['m_Name'], usernames)
            game_objects[pid] = GameObject(
                name, redacted, data['m_Layer'], data['m_Tag'], binary_flag(data['m_IsActive']),
                tuple(local_pointer(entry['component']) for entry in data['m_Component']),
            )
        elif kind in TRANSFORM_TYPES:
            data = obj.read_typetree()
            owners[pid] = owner = local_pointer(data['m_GameObject'])
            transforms[pid] = Transform(
                owner, int(kind == 'RectTransform'), local_pointer(data['m_Father']),
                tuple(map(local_pointer, data['m_Children'])),
            )
        elif kind == 'MonoBehaviour':
            header = obj.parse_monobehaviour_head()
            if header.m_GameObject.m_FileID:
                raise ValueError('External MonoBehaviour owner')
            owners[pid] = header.m_GameObject.m_PathID
            ref = header.m_Script
            mono_targets[pid] = int(ref.m_FileID == 0 and ref.m_PathID in script_targets)
        elif kind in UI_TYPES:
            data = obj.read_typetree()
            owners[pid] = owner = local_pointer(data['m_GameObject'])
            ui_rows.append(ui_row(job.index, pid, kind, owner, data))
        else:
            owner = read_native_owner(obj)
            if owner is not None:
                owners[pid] = owner

    if {pid: owners[pid] for pid, target in mono_targets.items() if target} != job.targets:
        raise ValueError('Target MonoBehaviour parity mismatch')
    orders, go_counts = component_links(game_objects, transforms, owners, mono_targets)
    roots, max_depth, siblings, depths = hierarchy(transforms)
    bundle, redacted = redact_bundle(job.index, job.path, usernames)
    go_rows = [
        (job.index, pid, go.name, go.name_redacted, go.layer, go.tag, go.active,
         go_counts[pid][0], len(go.component_ids), go_counts[pid][1])
        for pid, go in sorted(game_objects.items())
    ]
    tr_rows = [
        (job.index, tid, tr.owner, tr.is_rect, tr.parent, siblings.get(tid, -1),
         len(tr.children), depths[tid])
        for tid, tr in sorted(transforms.items())
    ]
    mb_rows = [(pid, owners[pid], orders.get(pid, -1), target) for pid, target in sorted(mono_targets.items())]
    bundle_row = (
        job.index, bundle, job.digest, len(objects), len(go_rows), roots, max_depth,
        types['Transform'], types['RectTransform'], len(orders), len(mb_rows), len(job.targets),
        *(types[kind] for kind in UI_TYPES), sum(go.name_redacted for go in game_objects.values()), redacted,
    )
    binary = encode_bundle(job.index, bundle, redacted, go_rows, tr_rows, transforms, mb_rows)
    return bundle_row, go_rows, tr_rows, ui_rows, types, binary


def encode_bundle(index, path, redacted, go_rows, tr_rows, transforms, mb_rows):
    output = bytearray(struct.pack('<iB', index, redacted))

    def write_text(value):
        data = (value or '').encode('utf-8')
        output.extend(struct.pack('<i', len(data)))
        output.extend(data)

    write_text(path)
    output.extend(struct.pack('<i', len(go_rows)))
    for _, pid, name, flag, layer, tag, active, tid, count, mb_count in go_rows:
        output.extend(struct.pack('<q', pid))
        write_text(name)
        output.extend(struct.pack('<BiiBqii', flag, layer, tag, active, tid, count, mb_count))
    output.extend(struct.pack('<i', len(tr_rows)))
    for _, tid, owner, flag, parent, sibling, child_count, depth in tr_rows:
        output.extend(struct.pack('<qqBqiii', tid, owner, flag, parent, sibling, depth, child_count))
        output.extend(struct.pack(f'<{child_count}q', *transforms[tid].children))
    output.extend(struct.pack('<i', len(mb_rows)))
    for row in mb_rows:
        output.extend(struct.pack('<qqiB', *row))
    return output


def extract_batch(jobs, root, usernames):
    results = []
    for job in jobs:
        try:
            results.append(extract_bundle(job, root, usernames))
        except (ValueError, OSError, KeyError) as error:
            raise ValueError(f'Prefab bundle index {job.index}: {error}') from error
    gc.collect()
    return results


def bundle_batches(jobs, workers, root, usernames, batch_size=24):
    # Keep a bounded queue and consume in submission order for deterministic output.
    with ProcessPoolExecutor(max_workers=workers) as pool:
        pending = {}
        window = workers * 2
        for batch, start in enumerate(range(0, len(jobs), batch_size)):
            if batch >= window:
                yield pending.pop(batch - window).result()
            pending[batch] = pool.submit(extract_batch, jobs[start:start + batch_size], root, usernames)
        for future in pending.values():
            yield future.result()


def insert_rows(db, table, rows):
    if rows:
        columns = ','.join('?' for _ in rows[0])
        db.executemany(f'INSERT INTO {table} VALUES ({columns})', rows)


def stage_graph(stage, pins, workers, root, usernames):
    totals = Counter()
    object_counts = Counter()
    archive = stage / 'prefab_graph.bin'
    with closing(sqlite3.connect(stage / DB_NAME)) as db, \
         (stage / CSV_NAME).open('w', encoding='utf-8', newline='') as csv_file, archive.open('wb') as binary:
        db.executescript(SCHEMA)
        db.execute('BEGIN')
        db.execute('INSERT INTO source VALUES (?,?,?,?)', pins.source)
        writer = csv.writer(csv_file)
        writer.writerow(CSV_COLUMNS)
        binary.write(ARCHIVE_HEADER.pack(ARCHIVE_MAGIC, ARCHIVE_VERSION, len(pins.jobs)))
        for batch in bundle_batches(pins.jobs, workers, root, usernames):
            insert_rows(db, 'prefab_bundles', [result[0] for result in batch])
            for bundle, gos, trs, ui, counts, blob in batch:
                row = dict(zip(BUNDLE_COLUMNS, bundle))
                insert_rows(db, 'game_objects', gos)
                insert_rows(db, 'transforms', trs)
                insert_rows(db, 'ui_nodes', ui)
                writer.writerow([row[column] for column in CSV_COLUMNS])
                binary.write(struct.pack('<i', len(blob)))
                binary.write(blob)
                object_counts.update(counts)
                totals.update({key: row[key] for key in BUNDLE_COLUMNS[3:] if key != 'max_depth'})
                totals['bundles'] += 1
                totals['max_depth'] = max(totals['max_depth'], row['max_depth'])
                totals['script_bearing_bundles'] += row['target_monobehaviours'] > 0
                totals['zero_go_bundles'] += not gos
                totals['empty_named_game_objects'] += sum(go[2] == '' for go in gos)
            if totals['bundles'] % 1200 == 0 or totals['bundles'] == len(pins.jobs):
                print(f"Processed {totals['bundles']:,}/{len(pins.jobs):,} bundles", flush=True)
        insert_rows(db, 'object_counts', sorted(object_counts.items()))
        db.commit()
    if (totals['bundles'], totals['script_bearing_bundles'], totals['target_monobehaviours']) != (
        EXPECTED_BUNDLES, EXPECTED_SCRIPT_BUNDLES, EXPECTED_TARGETS,
    ):
        raise ValueError('Incomplete prefab extraction')
    totals['roundtrip_bytes'] = archive.stat().st_size
    totals['unique_object_types'] = len(object_counts)
    return totals


def build_csharp(stage):
    csharp = stage / CS_DIR
    csharp.mkdir()
    model, checker = (TEMPLATES / 'CheckPrefabGraph.cs.in').read_text(encoding='utf-8').split(
        '\n// CHECKER FILE\n', maxsplit=1,
    )
    (csharp / 'PrefabGraph.cs').write_text(model, encoding='utf-8')
    (csharp / 'CheckPrefabGraph.cs').write_text(checker, encoding='utf-8')
    (csharp / 'PrefabGraph.csproj').write_bytes((TEMPLATES / 'Recovery.csproj.in').read_bytes())
    env = dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1')
    result = subprocess.run(
        ['dotnet', 'build', 'PrefabGraph.csproj', '-c', 'Release', '--nologo',
         f'-p:RestoreSources={stage}', '-p:DebugType=None', '-p:DebugSymbols=false'],
        cwd=csharp, env=env, capture_output=True, text=True,
    )
    if result.returncode:
        raise RuntimeError(f'C# build failed:\n{result.stdout}\n{result.stderr}')
    compiled = csharp / 'bin/Release/net6.0'
    for filename in ('PrefabGraph.dll', 'PrefabGraph.runtimeconfig.json'):
        (compiled / filename).replace(csharp / filename)
    return csharp / 'PrefabGraph.dll'


def verify_csharp(dll, archive, totals):
    expected = {field: totals[field] for field in REPORT_FIELDS}
    args = [str(expected[key]) for key in ('bundles', 'game_objects', 'roots', 'monobehaviours')]
    result = subprocess.run(['dotnet', str(dll), str(archive), *args], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f'C# archive verification failed: {result.stderr.strip()}')
    report = json.loads(result.stdout)
    if report != expected or any(type(value) is not int for value in report.values()):
        raise ValueError(f'C# report differs from Python totals: {report}')
    return report


def write_reports(stage, pins, totals, dll, report):
    catalog, metadata, version, manifest = pins.source
    digest = file_digest(dll)
    verified = dict(report, dll_sha256=digest, catalog=catalog, metadata=metadata, version=version)
    summary = dict(
        catalog=catalog, metadata=metadata, version=version, prefabs_manifest_sha256=manifest,
        **{key: totals[key] for key in (
            'bundles', 'script_bearing_bundles', 'zero_go_bundles', 'total_objects', 'unique_object_types',
            'game_objects', 'transforms', 'rect_transforms', 'components', 'roots', 'max_depth',
            'monobehaviours', 'target_monobehaviours', 'redacted_game_objects', 'empty_named_game_objects',
        )},
        ui_nodes={
            **{kind: totals[column] for kind, column in zip(UI_TYPES, BUNDLE_COLUMNS[12:16])},
            'total': sum(totals[column] for column in BUNDLE_COLUMNS[12:16]),
        },
        redacted_bundle_paths=totals['bundle_redacted'],
        read_errors=0, parent_child_mismatches=0, cycles=0, component_backref_mismatches=0,
        target_parity_mismatches=0, errors=[],
        csharp_dll_sha256=digest, csharp_roundtrip_bytes=report['roundtrip_bytes'],
        csharp_verified_bundles=report['bundles'], csharp_verified_game_objects=report['game_objects'],
        csharp_verified_monobehaviours=report['monobehaviours'],
    )
    for path, data in (
        (stage / SUMMARY_NAME, summary), (stage / CS_DIR / 'verified.json', verified),
    ):
        path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    return summary


def publish_graph(stage, dest):
    if (stage / 'prefab_graph.bin').exists():
        raise ValueError('Remove the temporary prefab archive before publication')
    (dest / CS_DIR).mkdir(exist_ok=True)
    ordered = [
        Path(DB_NAME), Path(CSV_NAME), *(Path(CS_DIR) / name for name in CS_FILES),
        Path(SUMMARY_NAME), Path(CS_DIR) / 'verified.json',
    ]
    publish_atomic_set([(stage / path, dest / path) for path in ordered])


def build(workers, out_dir=OUT, dest_dir=DEST, data_dir=DEFAULT_DATA, cache_dir=DEFAULT_CACHE):
    start = time.monotonic()
    paths = dict(out_dir=out_dir, dest_dir=dest_dir, data_dir=data_dir, cache_dir=cache_dir)
    pins = read_pins(**paths)
    usernames = local_usernames()
    print(f'Pinned {len(pins.jobs):,} prefab bundles. Scanning with {workers} workers.', flush=True)
    with tempfile.TemporaryDirectory(prefix='.prefab-graph-', dir=dest_dir) as tmp:
        stage = Path(tmp)
        totals = stage_graph(stage, pins, workers, cache_dir / ROOT.name, usernames)
        dll = build_csharp(stage)
        archive = stage / 'prefab_graph.bin'
        report = verify_csharp(dll, archive, totals)
        archive.unlink()
        summary = write_reports(stage, pins, totals, dll, report)
        scan_privacy(stage, usernames)
        verify_pins_unchanged(pins, **paths)
        publish_graph(stage, dest_dir)
    print(f'Published and verified the prefab graph in {time.monotonic() - start:.2f}s.', flush=True)
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers', type=int, default=5)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error('--workers must be positive')
    build(args.workers)
