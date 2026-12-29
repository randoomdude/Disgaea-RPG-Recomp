"""Read-only DMM UnityFS object inventory and serialized component layout recovery."""
import argparse
from collections import Counter
import gc
import json
from multiprocessing import Pool
from pathlib import Path
import sqlite3
import tempfile

import UnityPy

from compare_dmm import DEFAULT_CACHE, OUT
from snapshot import CATALOG, catalog_from, sha
from unity_code import qualified

DEST = OUT / 'recovery'
ROOT = DEFAULT_CACHE / 'assetbundle'
_seen = set()


def layout(node):
    return json.dumps([{k: v for k, v in n.to_dict().items() if k != 'm_Children'}
                       for n in node.traverse()], separators=(',', ':'))


def inspect_bundle(job):
    name, size = job
    file = (ROOT / name).resolve()
    if not file.is_relative_to(ROOT.resolve()) or file.stat().st_size != size:
        raise ValueError(f'Missing, unsafe or changed bundle: {name}')
    raw = file.read_bytes()
    if not raw.startswith(b'UnityFS\0'):
        raise ValueError(name)
    env = UnityPy.load(raw)
    counts = Counter()
    textures, layouts, scripts = [], [], []
    behaviours = Counter()
    for obj in env.objects:
        kind = obj.type.name
        counts[kind] += 1
        if kind == 'Texture2D':
            d = obj.read_typetree()
            textures.append((name, obj.path_id, d['m_Name'], d['m_Width'], d['m_Height'],
                             d['m_TextureFormat']))
        elif kind == 'MonoScript':
            d = obj.read_typetree()
            key = bytes(d['m_PropertiesHash'][f'bytes[{i}]'] for i in range(16)).hex()
            scripts.append((name, obj.path_id, d['m_AssemblyName'].removesuffix('.dll'),
                            qualified(d['m_Namespace'], d['m_ClassName']), key))
        elif kind == 'MonoBehaviour':
            st = obj.serialized_type
            key = st.old_type_hash.hex()
            if key not in _seen and st.node:
                layouts.append((key, layout(st.node)))
                _seen.add(key)
            ref = obj.parse_monobehaviour_head().m_Script
            behaviours[ref.m_FileID, ref.m_PathID, key] += 1
    if not counts:
        raise ValueError(f'Empty object table: {name}')
    return ((name, size, sha(raw), sum(counts.values())), [(name, k, v) for k, v in counts.items()],
            textures, scripts, layouts, [(name, *k, n) for k, n in behaviours.items()])


def batch(jobs):
    result = [inspect_bundle(j) for j in jobs]
    gc.collect()
    return result


def build(workers):
    raw = (DEFAULT_CACHE / CATALOG).read_bytes()
    catalog = catalog_from(raw)
    jobs = [(n, r['size']) for n, r in catalog.items()]
    DEST.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=DEST) as tmp:
        dbfile = Path(tmp) / 'assets.sqlite3'
        db = sqlite3.connect(dbfile)
        db.executescript("""
            CREATE TABLE source(catalog TEXT);
            CREATE TABLE bundles(bundle TEXT PRIMARY KEY, size INTEGER, digest TEXT, objects INTEGER);
            CREATE TABLE counts(bundle TEXT, kind TEXT, n INTEGER);
            CREATE TABLE textures(bundle TEXT, id INTEGER, name TEXT, width INTEGER, height INTEGER, format INTEGER);
            CREATE TABLE scripts(bundle TEXT, id INTEGER, assembly TEXT, class TEXT, hash TEXT);
            CREATE TABLE layouts(hash TEXT PRIMARY KEY, nodes TEXT);
            CREATE TABLE behaviours(bundle TEXT, file_id INTEGER, script_id INTEGER, hash TEXT, n INTEGER);
        """)
        db.execute('INSERT INTO source VALUES(?)', (sha(raw),))
        total = 0
        try:
            with Pool(workers) as pool:
                for group in pool.imap_unordered(batch, (jobs[i:i+48] for i in range(0, len(jobs), 48))):
                    for bundle, counts, textures, scripts, layouts, behaviours in group:
                        db.execute('INSERT INTO bundles VALUES(?,?,?,?)', bundle)
                        db.executemany('INSERT INTO counts VALUES(?,?,?)', counts)
                        db.executemany('INSERT INTO textures VALUES(?,?,?,?,?,?)', textures)
                        db.executemany('INSERT INTO scripts VALUES(?,?,?,?,?)', scripts)
                        db.executemany('INSERT OR IGNORE INTO layouts VALUES(?,?)', layouts)
                        db.executemany('INSERT INTO behaviours VALUES(?,?,?,?,?)', behaviours)
                    total += len(group)
                    if total % 2400 == 0 or total == len(jobs):
                        print(total, '/', len(jobs), flush=True)
            if total != len(jobs) or (DEFAULT_CACHE / CATALOG).read_bytes() != raw:
                raise RuntimeError('Incomplete scan or catalog changed')
            db.executescript("""
                CREATE UNIQUE INDEX scripts_by_id ON scripts(bundle,id);
                CREATE INDEX by_kind ON counts(kind);
                CREATE VIEW bindings AS
                    SELECT b.*, s.assembly, s.class, s.hash = b.hash AS same_layout
                    FROM behaviours b LEFT JOIN scripts s ON b.file_id = 0
                    AND b.bundle = s.bundle AND b.script_id = s.id;
            """)
            db.commit()
        finally:
            db.close()
        dbfile.replace(DEST / dbfile.name)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers', type=int, default=4)
    build(parser.parse_args().workers)
