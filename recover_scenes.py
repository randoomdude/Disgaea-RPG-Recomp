"""Decode local scene MonoBehaviours only when the DMM serialization hashes agree."""
import csv
import gc
import json
from pathlib import Path
import sqlite3
import tempfile
import zlib

import UnityPy
from UnityPy.helpers.TypeTreeNode import TypeTreeNode

from asset_index import DEST
from compare_dmm import DEFAULT_CACHE, OUT
from metadata_extract import DEFAULT_DATA
from snapshot import CATALOG, sha
from unity_code import scripts


def connections(obj, path=''):
    """Emit non-null Unity references and persistent event method names."""
    if isinstance(obj, dict):
        if 'm_PathID' in obj and 'm_FileID' in obj:
            if obj['m_PathID']:
                yield path, obj['m_FileID'], obj['m_PathID'], ''
        elif obj.get('m_MethodName') and isinstance(obj.get('m_Target'), dict):
            ref = obj['m_Target']
            yield path, ref['m_FileID'], ref['m_PathID'], obj['m_MethodName']
            for key, val in obj.items():
                if key != 'm_Target':
                    yield from connections(val, path + '.' + key)
        else:
            for key, val in obj.items():
                yield from connections(val, (path + '.' if path else '') + key)
    elif isinstance(obj, list):
        for i, val in enumerate(obj):
            yield from connections(val, f'{path}[{i}]')


def read_scene(db, row, registry, layouts):
    idx = int(row['index'])
    raw = (DEFAULT_DATA / f'level{idx}').read_bytes()
    env = UnityPy.load(raw)
    native = {o.path_id: 'UnityEngine.' + o.type.name for o in env.objects
              if o.type.name != 'MonoBehaviour'}
    targets = set()
    db.execute('INSERT INTO scenes VALUES(?,?,?)', (idx, row['scene'], sha(raw)))
    count = 0
    for obj in env.objects:
        if obj.type.name != 'MonoBehaviour':
            continue
        count += 1
        h = obj.parse_monobehaviour_head()
        ref = h.m_Script
        ext = obj.assets_file.externals
        if not (0 < ref.m_FileID <= len(ext) and ext[ref.m_FileID-1].path == 'globalgamemanagers.assets'):
            raise ValueError(f'Unexpected script source in level{idx}')
        (assembly, name), key, _ = registry[ref.m_PathID]
        blob = None
        status = 'missing layout'
        if key != obj.serialized_type.old_type_hash.hex() or key == '0'*32:
            status = 'unverified hash'
        elif key in layouts:
            data = obj.read_typetree(layouts[key], check_read=True)
            if data['m_Script']['m_PathID'] != ref.m_PathID or data['m_GameObject']['m_PathID'] != h.m_GameObject.m_PathID:
                raise ValueError(f'Header mismatch in level{idx}')
            fields = {k: v for k, v in data.items() if k not in ('m_Script', 'm_GameObject', 'm_Enabled', 'm_Name')}
            blob = zlib.compress(json.dumps(fields, separators=(',', ':')).encode(), 1)
            edges = list(connections(fields))
            targets.update(target for _, file_id, target, method in edges if method and not file_id)
            db.executemany('INSERT INTO links VALUES(?,?,?,?,?,?)',
                           ((idx, obj.path_id, *link) for link in edges))
            status = 'decoded'
        elif obj.byte_size == 32 and not h.m_Name and obj.get_raw_data()[28:] == bytes(4):
            # Exactly two 12-byte pointers, padded enabled flag and empty string length.
            status = 'header only'
            blob = zlib.compress(b'{}')
        db.execute('INSERT INTO components VALUES(?,?,?,?,?,?,?,?,?,?)',
                   (idx, obj.path_id, h.m_GameObject.m_PathID, h.m_Enabled, assembly, name, key,
                    obj.byte_size, status, blob))
    if count != int(row['dmm_behaviours']):
        raise ValueError(f'Scene count changed for {idx}')
    db.executemany('INSERT INTO native_targets VALUES(?,?,?)',
                   ((idx, target, native[target]) for target in targets if target in native))


def build():
    registry = scripts(lambda n: (DEFAULT_DATA / n).read_bytes())
    assets = sqlite3.connect((DEST / 'assets.sqlite3').resolve().as_uri() + '?mode=ro', uri=True)
    try:
        digest, = assets.execute('SELECT catalog FROM source').fetchone()
        if digest != sha((DEFAULT_CACHE / CATALOG).read_bytes()):
            raise ValueError('Refresh the asset index')
        layouts = {k: TypeTreeNode.from_list(json.loads(j)) for k, j in assets.execute('SELECT * FROM layouts')}
    finally:
        assets.close()
    with (OUT / 'scenes.csv').open(encoding='utf-8-sig') as f:
        rows = list(csv.DictReader(f))
    with tempfile.TemporaryDirectory(dir=DEST) as tmp:
        path = Path(tmp) / 'scenes.sqlite3'
        db = sqlite3.connect(path)
        try:
            db.executescript("""
                CREATE TABLE scenes(scene INTEGER PRIMARY KEY, path TEXT, digest TEXT);
                CREATE TABLE components(scene INTEGER, id INTEGER, game_object INTEGER, enabled INTEGER,
                    assembly TEXT, class TEXT, hash TEXT, size INTEGER, status TEXT, fields_zlib BLOB,
                    PRIMARY KEY(scene,id));
                CREATE TABLE links(scene INTEGER, source INTEGER, field TEXT, file_id INTEGER,
                    target INTEGER, method TEXT);
                CREATE TABLE native_targets(scene INTEGER, id INTEGER, class TEXT, PRIMARY KEY(scene,id));
                CREATE VIEW events AS SELECT l.*, coalesce(c.class,n.class) AS target_class FROM links l
                    LEFT JOIN components c ON l.file_id = 0 AND l.scene=c.scene AND l.target=c.id
                    LEFT JOIN native_targets n ON l.file_id = 0 AND l.scene=n.scene AND l.target=n.id
                    WHERE l.method != '';
            """)
            for i, row in enumerate(rows):
                read_scene(db, row, registry, layouts)
                gc.collect()
                if i % 10 == 9:
                    print(i+1, '/', len(rows), flush=True)
            db.execute("CREATE INDEX by_source ON links(scene,source)")
            db.commit()
            print(db.execute('SELECT status,count(*) FROM components GROUP BY status').fetchall())
        finally:
            db.close()
        path.replace(DEST / path.name)


if __name__ == '__main__':
    build()
