"""Index serialized battle state machines and callbacks without loading executable code."""
import argparse
import gc
import json
from multiprocessing import Pool
from pathlib import Path
import sqlite3
import tempfile
import zlib

import UnityPy

from asset_index import DEST, ROOT
from snapshot import sha


def extract(job):
    name, digest, count = job
    path = (ROOT / name).resolve()
    if not path.is_relative_to(ROOT.resolve()):
        raise ValueError(name)
    raw = path.read_bytes()
    if sha(raw) != digest:
        raise ValueError(f'Changed bundle {name}')
    env = UnityPy.load(raw)
    clips, events, machines = [], [], []
    for obj in env.objects:
        if obj.type.name == 'AnimationClip':
            d = obj.read_typetree(check_read=True)
            muscle = d['m_MuscleClip']
            clips.append((name, obj.path_id, d['m_Name'], d['m_SampleRate'],
                          muscle['m_StartTime'], muscle['m_StopTime'], int(muscle['m_LoopTime'])))
            for pos, e in enumerate(d['m_Events']):
                ref = e['objectReferenceParameter']
                events.append((name, obj.path_id, pos, e['time'], e['functionName'], e['intParameter'],
                               e['floatParameter'], e['data'], ref['m_FileID'], ref['m_PathID'],
                               e['messageOptions']))
        elif obj.type.name == 'AnimatorController':
            d = obj.read_typetree(check_read=True)
            machines.append((name, obj.path_id, d['m_Name'],
                             zlib.compress(json.dumps(d, separators=(',', ':')).encode(), 1)))
    if len(clips) != count:
        raise ValueError(f'Clip count changed for {name}')
    return clips, events, machines


def batch(jobs):
    result = [extract(job) for job in jobs]
    gc.collect()
    return result


def build(workers):
    index = sqlite3.connect((DEST / 'assets.sqlite3').resolve().as_uri() + '?mode=ro', uri=True)
    try:
        jobs = index.execute("""SELECT bundle,digest,n FROM bundles JOIN counts USING(bundle)
            WHERE kind='AnimationClip' AND (bundle LIKE 'prefabs/effect/command/%'
                OR bundle LIKE 'prefabs/characters/%') ORDER BY bundle""").fetchall()
        catalog, = index.execute('SELECT catalog FROM source').fetchone()
    finally:
        index.close()
    if not jobs:
        raise ValueError('No battle clips in index')
    with tempfile.TemporaryDirectory(dir=DEST) as tmp:
        path = Path(tmp) / 'battle_programs.sqlite3'
        db = sqlite3.connect(path)
        try:
            db.executescript("""
                CREATE TABLE source(catalog TEXT);
                CREATE TABLE clips(bundle TEXT, id INTEGER, name TEXT, fps REAL, start REAL, stop REAL,
                    looping INTEGER, PRIMARY KEY(bundle,id));
                CREATE TABLE events(bundle TEXT, clip INTEGER, pos INTEGER, seconds REAL, method TEXT,
                    int_arg INTEGER, float_arg REAL, text_arg TEXT, ref_file INTEGER, ref_path INTEGER,
                    options INTEGER, PRIMARY KEY(bundle,clip,pos));
                CREATE TABLE machines(bundle TEXT, id INTEGER, name TEXT, program BLOB, PRIMARY KEY(bundle,id));
            """)
            db.execute('INSERT INTO source VALUES(?)', (catalog,))
            total = 0
            with Pool(workers) as pool:
                for group in pool.imap_unordered(batch, (jobs[i:i+10] for i in range(0, len(jobs), 10))):
                    for clips, events, machines in group:
                        db.executemany('INSERT INTO clips VALUES(?,?,?,?,?,?,?)', clips)
                        db.executemany('INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)', events)
                        db.executemany('INSERT INTO machines VALUES(?,?,?,?)', machines)
                    total += len(group)
                    if total % 500 == 0 or total == len(jobs):
                        print(total, '/', len(jobs), flush=True)
            db.commit()
        finally:
            db.close()
        path.replace(DEST / path.name)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers', type=int, default=4)
    build(parser.parse_args().workers)
