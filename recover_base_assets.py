"""Read-only inventory of DMM 4.6.4 player files, serialized fields and callbacks."""
from collections import Counter, defaultdict
from contextlib import closing
import gc
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import zlib

import UnityPy
from UnityPy.helpers.TypeTreeNode import TypeTreeNode

from asset_index import DEFAULT_CACHE, DEST, OUT
from compare_dmm import write_csv
from metadata_extract import DEFAULT_DATA, EXCLUDED, SENSITIVE, Metadata
import recover_media_and_ui as media
from recover_prefabs import HEADER_KEYS, is_header_only, verify_inputs
from recover_scenes import connections
from snapshot import CATALOG, sha
from unity_code import GAME, qualified


GLOBAL = 'globalgamemanagers.assets'
RUNTIME = 'RuntimeInitializeOnLoads.json'
ASSEMBLIES = 'ScriptingAssemblies.json'
BASE_FILES = (GLOBAL, 'globalgamemanagers', 'resources.assets',
              *(f'sharedassets{i}.assets' for i in range(70)), RUNTIME, ASSEMBLIES)
DB_NAME = 'base_assets.sqlite3'
CSV_NAME = 'base_callbacks.csv'
SUMMARY_NAME = 'base_assets_summary.json'
CALLBACK_COLUMNS = ('file', 'source_class', 'event', 'target_class', 'target_is_null',
                    'method', 'calls', 'direct_declarations', 'inherited_declarations')
MEDIA_TABLES = {'Sprite': 'sprites', 'Texture2D': 'textures', 'Shader': 'shaders',
                'AnimationClip': 'clips', 'AnimatorController': 'machines'}

SCHEMA = """
CREATE TABLE source(catalog TEXT, metadata TEXT, version TEXT);
CREATE TABLE files(file TEXT PRIMARY KEY, bytes INTEGER, sha256 TEXT, objects INTEGER);
CREATE TABLE counts(file TEXT, kind TEXT, n INTEGER, PRIMARY KEY(file, kind));
CREATE TABLE monoscripts(path_id INTEGER PRIMARY KEY, assembly TEXT, class TEXT, namespace TEXT);
CREATE TABLE runtime_init(assembly TEXT, class TEXT, method TEXT, load_type TEXT);
CREATE TABLE scripting_assemblies(assembly TEXT PRIMARY KEY, flags INTEGER);
CREATE TABLE components(file TEXT, id INTEGER, game_object INTEGER, game_object_name TEXT,
    enabled INTEGER, assembly TEXT, class TEXT, hash TEXT, size INTEGER, status TEXT,
    fields_zlib BLOB, PRIMARY KEY(file, id));
CREATE TABLE events(file TEXT, source INTEGER, source_class TEXT, field TEXT,
    file_id INTEGER, target INTEGER, target_class TEXT, method TEXT);
CREATE INDEX events_by_source ON events(file, source);
CREATE INDEX components_by_class ON components(class);
"""
# Keep the bundle descriptor schemas and generated clip duration in sync with the row helpers.
for statement in (media.MEDIA + media.DESCRIPTORS + media.PROGRAMS).split(';'):
    if statement.strip() and statement.split()[2].split('(')[0] in {
            *MEDIA_TABLES.values(), 'shader_properties', 'events', 'parameters', 'states', 'transitions'}:
        SCHEMA += statement.replace('bundle', 'file').replace('TABLE events(', 'TABLE animation_events(') + ';'


def read_base(root, name):
    if name not in BASE_FILES:
        raise ValueError('File outside base allowlist')
    path = root / name
    if path.resolve() != root.resolve() / name:
        raise ValueError(f'Unexpected base file link: {name}')
    return path.read_bytes()


def pins(assets):
    code = json.loads((OUT / 'code.json').read_bytes())
    if code.get('version') != '4.6.4':
        raise ValueError('Expected DMM version 4.6.4')
    catalog, metadata, _, raw = verify_inputs(
        assets, code, DEFAULT_CACHE / CATALOG, DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat')
    return code, (catalog, metadata, code['version']), raw


def excluded(value):
    return EXCLUDED.search(value) or SENSITIVE.search(value)


def json_rows(name, data):
    if name == RUNTIME:
        for item in data['root']:
            if any(excluded(v) for v in item.values() if isinstance(v, str)):
                continue
            cls = qualified(item['nameSpace'], item['className'])
            if not excluded(cls):
                yield item['assemblyName'], cls, item['methodName'], str(item['loadTypes'])
    elif name == ASSEMBLIES:
        for assembly, flags in zip(data['names'], data['types'], strict=True):
            if not excluded(assembly):
                yield assembly, flags
    else:
        raise ValueError('Unexpected base JSON')


def load_layouts(assets):
    nodes = {key: TypeTreeNode.from_list(json.loads(tree))
             for key, tree in assets.execute('SELECT hash,nodes FROM layouts')}
    return {(a, c, key): nodes[key] for a, c, key in assets.execute(
        'SELECT DISTINCT assembly,class,hash FROM scripts') if key in nodes}


def script_registry(file, objects, rows):
    scripts = {}
    for obj in objects:
        if obj.type.name != 'MonoScript':
            continue
        d = obj.read_typetree(check_read=True)
        assembly = d['m_AssemblyName'].removesuffix('.dll')
        cls, ns = d['m_ClassName'], d['m_Namespace']
        digest = bytes(d['m_PropertiesHash'][f'bytes[{i}]'] for i in range(16)).hex()
        scripts[obj.path_id] = assembly, qualified(ns, cls), digest
        if file == GLOBAL and not excluded(assembly) and not excluded(qualified(ns, cls)):
            rows['monoscripts'].append((obj.path_id, assembly, cls, ns))
    return scripts


def reference_file(file, externals, file_id):
    if file_id == 0:
        return file
    if not 0 < file_id <= len(externals):
        raise ValueError(f'Invalid external reference in {file}')
    # This identity is only a lookup key. Never load files named by serialized references.
    return externals[file_id - 1].path


def decode_component(obj, header, script, layouts):
    assembly, cls, prop_hash = script
    key = obj.serialized_type.old_type_hash.hex()
    if not key or key == '0' * 32 or key != prop_hash:
        return key, 'unverified hash', None
    node = layouts.get((assembly, cls, key))
    if node is None:
        if is_header_only(obj, header):
            return key, 'header only', {}
        return key, 'missing layout', None
    data = obj.read_typetree(nodes=node, check_read=True)
    for field in ('m_Script', 'm_GameObject'):
        ref = getattr(header, field)
        if (data[field]['m_FileID'], data[field]['m_PathID']) != (ref.m_FileID, ref.m_PathID):
            raise ValueError(f'Header mismatch for {cls} object {obj.path_id}')
    if data['m_Name'] != header.m_Name or data['m_Enabled'] != header.m_Enabled:
        raise ValueError(f'Header mismatch for {cls} object {obj.path_id}')
    return key, 'decoded', {k: v for k, v in data.items() if k not in HEADER_KEYS}


def media_rows(rows, file, obj):
    kind = obj.type.name
    key = file, obj.path_id
    d = obj.read_typetree(check_read=True)
    if kind == 'Sprite':
        rows['sprites'].append(media.sprite_row(*key, d))
    elif kind == 'Texture2D':
        rows['textures'].append((*key, d['m_Name'], d['m_Width'], d['m_Height'], d['m_TextureFormat']))
    elif kind == 'Shader':
        media.shader_rows(rows, key, d['m_ParsedForm'])
    elif kind == 'AnimationClip':
        media.clip_rows(rows, key, d)
    elif kind == 'AnimatorController':
        media.controller_rows(rows, key, d)


def scan_unity(file, raw, rows, layouts, registries, classes, pending):
    # Loading bytes avoids path-based dependency and resource sidecar discovery.
    env = UnityPy.load(raw)
    objects = env.objects
    externals = env.file.externals
    registries[file] = script_registry(file, objects, rows)
    counts = Counter(obj.type.name for obj in objects)
    names = {}
    for obj in objects:
        kind = obj.type.name
        if kind != 'MonoBehaviour':
            classes[file, obj.path_id] = 'UnityEngine.' + kind
        if kind == 'GameObject':
            names[obj.path_id] = obj.read_typetree(check_read=True)['m_Name']
        elif kind in MEDIA_TABLES:
            media_rows(rows, file, obj)
    # clip_rows calls its animation event table "events". Reserve that name for UnityEvents.
    rows['animation_events'] = rows.pop('events', [])
    for obj in objects:
        if obj.type.name != 'MonoBehaviour':
            continue
        h = obj.parse_monobehaviour_head()
        ref = h.m_Script
        source = reference_file(file, externals, ref.m_FileID)
        script = registries.get(source, {}).get(ref.m_PathID)
        if script is None:
            if ref.m_PathID:
                raise ValueError(f'Unknown script reference in {file} object {obj.path_id}')
            script = (None, None, None)
        assembly, cls, _ = script
        if (assembly and excluded(assembly)) or (cls and excluded(cls)):
            classes[file, obj.path_id] = None
            key = obj.serialized_type.old_type_hash.hex()
            go = h.m_GameObject
            name = names.get(go.m_PathID, '') if go.m_FileID == 0 else ''
            rows['components'].append((file, obj.path_id, go.m_PathID, name, int(h.m_Enabled),
                                       None, None, key, obj.byte_size, 'excluded', None))
            continue
        classes[file, obj.path_id] = cls
        key, status, fields = decode_component(obj, h, script, layouts)
        blob = None
        if fields is not None:
            if assembly == GAME:
                blob = zlib.compress(media.compact(fields).encode(), 1)
            for path, fid, target, method in connections(fields):
                if method:
                    dest = reference_file(file, externals, fid)
                    pending.append((file, obj.path_id, cls, path, fid, target, dest, method))
        go = h.m_GameObject
        name = names.get(go.m_PathID, '') if go.m_FileID == 0 else ''
        rows['components'].append((file, obj.path_id, go.m_PathID, name, int(h.m_Enabled),
                                   assembly, cls, key, obj.byte_size, status, blob))
    for kind, table in {**MEDIA_TABLES, 'MonoBehaviour': 'components'}.items():
        if len(rows[table]) != counts[kind]:
            raise ValueError(f'Incomplete {kind} in {file}')
    return counts


def scan(db, layouts):
    digests, registries, classes, pending = {}, {}, {}, []
    for file in BASE_FILES:
        raw = read_base(DEFAULT_DATA, file)
        digests[file] = sha(raw)
        rows = defaultdict(list)
        if file in (RUNTIME, ASSEMBLIES):
            table = 'runtime_init' if file == RUNTIME else 'scripting_assemblies'
            rows[table].extend(json_rows(file, json.loads(raw)))
            counts = Counter()  # JSON entries are not Unity serialized objects.
        else:
            counts = scan_unity(file, raw, rows, layouts, registries, classes, pending)
        db.execute('INSERT INTO files VALUES(?,?,?,?)', (file, len(raw), digests[file], sum(counts.values())))
        db.executemany('INSERT INTO counts VALUES(?,?,?)', ((file, k, n) for k, n in counts.items()))
        for table, records in rows.items():
            if records:
                params = ','.join('?' for _ in records[0])
                db.executemany(f'INSERT INTO {table} VALUES({params})', records)
        if file == 'resources.assets':
            gc.collect()
    db.executemany('INSERT INTO events VALUES(?,?,?,?,?,?,?,?)', (
        (file, oid, cls, path, fid, target, classes.get((dest, target)) if target else None, method)
        for file, oid, cls, path, fid, target, dest, method in pending))
    return digests


def resolve_callbacks_from_db(db, meta, csv_path):
    """Verify the complete declaration index before grouping serialized calls by file."""
    ids = defaultdict(list)
    seen = set()
    for idx, image, name in db.execute('SELECT id,image,full_name FROM meta.types'):
        if (idx in seen or idx not in meta.image or meta.image[idx] != image
                or not 0 <= idx < len(meta.names) or meta.names[idx] != name):
            raise ValueError(f'Callback type mismatch at index {idx}')
        seen.add(idx)
        ids[name].append(idx)
    if len(seen) != len(meta.image):
        raise ValueError('Incomplete metadata type index')
    methods = Counter(db.execute('SELECT type_id,name FROM meta.methods'))
    if methods != Counter((m[1], meta.string(m[0])) for m in meta.methods):
        raise ValueError('Callback method index mismatch')

    rows = []
    stats = dict(direct_calls=0, inherited_calls=0, null_target_calls=0, unmatched_non_null_calls=0)
    for file, source, event, target, method, calls, null_ref in db.execute("""
        SELECT file,source_class,
            CASE WHEN instr(field,'.m_PersistentCalls') > 0
                 THEN substr(field,1,instr(field,'.m_PersistentCalls')-1) ELSE field END,
            target_class,method,count(*),target=0
        FROM events GROUP BY 1,2,3,4,5,7 ORDER BY 1,2,3,4,5,7
    """):
        matches = ids.get(target, ())
        direct = sum(methods[idx, method] for idx in matches)
        inherited = 0
        if len(matches) == 1:
            owner, = matches
            inherited = sum(methods[idx, method] > 0 for idx in meta.chain(owner) if idx != owner)
        if null_ref:
            stats['null_target_calls'] += calls
        elif direct:
            stats['direct_calls'] += calls
        elif inherited:
            stats['inherited_calls'] += calls
        else:
            stats['unmatched_non_null_calls'] += calls
        rows.append(dict(file=file, source_class=source, event=event, target_class=target,
                         target_is_null=int(bool(null_ref)), method=method, calls=calls,
                         direct_declarations=direct, inherited_declarations=inherited))
    write_csv(csv_path, rows, columns=CALLBACK_COLUMNS)
    stats['resolved_calls'] = stats['direct_calls'] + stats['inherited_calls']
    return stats


def summarize(db, stats):
    catalog, metadata, version = db.execute('SELECT * FROM source').fetchone()
    tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    counts = {t: db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t, in tables}
    statuses = dict(db.execute('SELECT status,count(*) FROM components GROUP BY status'))
    game, decoded = db.execute("""
        SELECT count(*),count(*) FILTER (WHERE status='decoded') FROM components
        WHERE assembly='Assembly-CSharp'
    """).fetchone()
    if counts['events'] != stats['resolved_calls'] + stats['null_target_calls'] + stats['unmatched_non_null_calls']:
        raise ValueError('Incomplete callback reconciliation')
    return dict(catalog=catalog, metadata=metadata, version=version, counts=counts,
                total_objects=db.execute('SELECT sum(objects) FROM files').fetchone()[0],
                **{k: counts[k] for k in ('files', 'monoscripts', 'runtime_init', 'scripting_assemblies',
                                          'components', 'sprites', 'textures', 'shaders', 'clips',
                                          'animation_events', 'parameters', 'states', 'transitions')},
                decoded=statuses.get('decoded', 0), header_only=statuses.get('header only', 0),
                missing_layout=statuses.get('missing layout', 0),
                unverified_hash=statuses.get('unverified hash', 0),
                excluded=statuses.get('excluded', 0),
                game_components=game, game_decoded=decoded, event_calls=counts['events'],
                controllers=counts['machines'], **stats, errors=[])


def verify_stability(code, digests):
    for file in BASE_FILES:
        if sha(read_base(DEFAULT_DATA, file)) != digests[file]:
            raise ValueError(f'Base file changed during recovery: {file}')
    with closing(media.readonly(DEST / 'assets.sqlite3')) as assets:
        if pins(assets)[0] != code:
            raise ValueError('code.json changed during recovery')


def build():
    start = time.monotonic()
    with closing(media.readonly(DEST / 'assets.sqlite3')) as assets:
        code, source, raw = pins(assets)
        layouts = load_layouts(assets)
    with tempfile.TemporaryDirectory(dir=DEST) as tmp:
        tmp = Path(tmp)
        with closing(sqlite3.connect((tmp / DB_NAME).resolve().as_uri(), uri=True)) as db:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO source VALUES(?,?,?)', source)
            digests = scan(db, layouts)
            db.commit()
            path = OUT / 'extracted/metadata.sqlite3'
            db.execute('ATTACH DATABASE ? AS meta', (path.resolve().as_uri() + '?mode=ro',))
            stats = resolve_callbacks_from_db(db, Metadata(raw), tmp / CSV_NAME)
            summary = summarize(db, stats)
        report = json.dumps(summary, indent=2) + '\n'
        (tmp / SUMMARY_NAME).write_text(report, encoding='utf-8')
        verify_stability(code, digests)
        media.publish_atomic_set([(tmp / name, DEST / name) for name in (DB_NAME, CSV_NAME, SUMMARY_NAME)])
    print(report)
    print(f'Finished in {time.monotonic() - start:.1f} seconds')


if __name__ == '__main__':
    build()
