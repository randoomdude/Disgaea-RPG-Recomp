"""Recover DMM text, static descriptors, sprite geometry and non-battle animator programs."""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
import gc
import json
from multiprocessing import Pool
from pathlib import Path
import sqlite3
import struct
import tempfile
import time
import uuid
import zlib

import UnityPy

from asset_index import DEFAULT_CACHE, DEST, OUT, ROOT
from snapshot import CATALOG, catalog_from, sha


STATIC = ('text/', 'gametext/', 'fonts/', 'shaders/', 'animations/')
DATABASES = ('static_assets', 'atlases', 'ui_programs')
SUMMARY = 'media_ui_summary.json'

COMMON = """
CREATE TABLE source(catalog TEXT, version TEXT);
CREATE TABLE bundles(bundle TEXT PRIMARY KEY, digest TEXT NOT NULL, category TEXT NOT NULL);
"""
MEDIA = """
CREATE TABLE sprites(bundle TEXT, path_id INTEGER, name TEXT,
    rect_x REAL, rect_y REAL, rect_w REAL, rect_h REAL, pivot_x REAL, pivot_y REAL,
    border_l REAL, border_b REAL, border_r REAL, border_t REAL, pixels_to_units REAL,
    texture_file_id INTEGER, texture_path_id INTEGER, PRIMARY KEY(bundle,path_id));
CREATE TABLE textures(bundle TEXT, path_id INTEGER, name TEXT, width INTEGER, height INTEGER,
    format INTEGER, PRIMARY KEY(bundle,path_id));
CREATE TABLE sprite_atlases(bundle TEXT, path_id INTEGER, name TEXT, tag TEXT,
    packed_sprites TEXT, packed_names TEXT, PRIMARY KEY(bundle,path_id));
"""
DESCRIPTORS = """
CREATE TABLE text_entries(bundle TEXT, path_id INTEGER, name TEXT, kind TEXT, field TEXT,
    pos INTEGER, guid TEXT, text TEXT, PRIMARY KEY(bundle,path_id,field,pos));
CREATE TABLE shaders(bundle TEXT, path_id INTEGER, name TEXT, subshader_count INTEGER,
    pass_counts TEXT, PRIMARY KEY(bundle,path_id));
CREATE TABLE shader_properties(bundle TEXT, shader INTEGER, pos INTEGER, name TEXT,
    type INTEGER, description TEXT, default_values TEXT, default_texture TEXT,
    PRIMARY KEY(bundle,shader,pos));
CREATE TABLE fonts(bundle TEXT, path_id INTEGER, name TEXT, kind TEXT, face TEXT,
    glyph_count INTEGER, character_count INTEGER, atlas TEXT, PRIMARY KEY(bundle,path_id));
CREATE TABLE glyphs(bundle TEXT, font INTEGER, pos INTEGER, glyph_index INTEGER,
    descriptor TEXT, PRIMARY KEY(bundle,font,pos));
CREATE TABLE characters(bundle TEXT, font INTEGER, pos INTEGER, unicode INTEGER,
    glyph_index INTEGER, scale REAL, PRIMARY KEY(bundle,font,pos));
"""
PROGRAMS = """
CREATE TABLE clips(bundle TEXT, id INTEGER, name TEXT, fps REAL, start REAL, stop REAL,
    looping INTEGER, duration REAL GENERATED ALWAYS AS (stop-start), PRIMARY KEY(bundle,id));
CREATE TABLE events(bundle TEXT, clip INTEGER, pos INTEGER, seconds REAL, method TEXT,
    int_arg INTEGER, float_arg REAL, text_arg TEXT, ref_file INTEGER, ref_path INTEGER,
    options INTEGER, PRIMARY KEY(bundle,clip,pos));
CREATE TABLE machines(bundle TEXT, id INTEGER, name TEXT, program BLOB, PRIMARY KEY(bundle,id));
CREATE TABLE parameters(bundle TEXT, machine INTEGER, pos INTEGER, name TEXT, name_id INTEGER,
    type INTEGER, value_index INTEGER, default_value, PRIMARY KEY(bundle,machine,pos));
CREATE TABLE states(bundle TEXT, machine INTEGER, layer_machine INTEGER, pos INTEGER,
    name TEXT, name_id INTEGER, full_path TEXT, is_default INTEGER, speed REAL, looping INTEGER,
    PRIMARY KEY(bundle,machine,layer_machine,pos));
CREATE TABLE transitions(bundle TEXT, machine INTEGER, layer_machine INTEGER, source_kind TEXT,
    source_index INTEGER, pos INTEGER, destination INTEGER, descriptor TEXT,
    PRIMARY KEY(bundle,machine,layer_machine,source_kind,source_index,pos));
"""


def compact(value):
    return json.dumps(value, separators=(',', ':'))


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)


def verify_catalog(raw, code, *sources):
    digest = sha(raw)
    if code['dmm_catalog'] != digest or any(
            db.execute('SELECT catalog FROM source').fetchall() != [(digest,)] for db in sources):
        raise ValueError('Catalog digest mismatch')
    return digest


def load_bundle(name, digest):
    path = (ROOT / name).resolve()
    if not path.is_relative_to(ROOT.resolve()):
        raise ValueError(f'Unsafe bundle path: {name}')
    raw = path.read_bytes()
    if sha(raw) != digest:
        raise ValueError(f'Bundle digest mismatch: {name}')
    if not raw.startswith(b'UnityFS\0'):
        raise ValueError(f'Not UnityFS: {name}')
    return UnityPy.load(raw)


def sprite_row(bundle, path_id, d):
    r, p, b, t = d['m_Rect'], d['m_Pivot'], d['m_Border'], d['m_RD']['texture']
    return (bundle, path_id, d['m_Name'], r['x'], r['y'], r['width'], r['height'],
            p['x'], p['y'], b['x'], b['y'], b['z'], b['w'], d['m_PixelsToUnits'],
            t['m_FileID'], t['m_PathID'])


def text_rows(key, kind, d):
    head = (*key, d['m_Name'], kind)
    if kind == 'TextAsset':
        script = d['m_Script']
        if isinstance(script, bytes):
            script = script.decode('utf-8')
        yield (*head, 'm_Script', 0, None, script)
    elif 'contents' in d:
        for i, row in enumerate(d['contents']):
            yield (*head, 'contents', i, row['guid'], row['text'])
    else:
        for field in ('defaultData', 'iosData', 'androidData', 'standAloneData'):
            yield (*head, field, 0, None, d[field])


def shader_rows(rows, key, form):
    passes = [len(s['m_Passes']) for s in form['m_SubShaders']]
    rows['shaders'].append((*key, form['m_Name'], len(passes), compact(passes)))
    for i, p in enumerate(form['m_PropInfo']['m_Props']):
        values = [p.get(f'm_DefValue[{j}]') for j in range(4)]
        rows['shader_properties'].append((*key, i, p['m_Name'], p['m_Type'], p['m_Description'],
                                          compact(values), compact(p.get('m_DefTexture'))))


def glyph_count(data):
    # Legacy dynamic fonts have no serialized character rects. Read only maxp.numGlyphs.
    if bytes(data[:4]) in (b'OTTO', b'\x00\x01\x00\x00'):
        for i in range(int.from_bytes(data[4:6], 'big')):
            start = 12 + 16 * i
            tag, offset = struct.unpack('>4s4xI', bytes(data[start:start + 12]))
            if tag == b'maxp':
                return struct.unpack('>H', bytes(data[offset + 4:offset + 6]))[0]
    return None


def font_rows(rows, key, kind, d):
    if kind == 'Font':
        face = {k: d[k] for k in ('m_FontNames', 'm_FontSize', 'm_LineSpacing', 'm_Ascent',
                                  'm_Descent', 'm_FontRenderingMode', 'm_PixelScale')}
        rows['fonts'].append((*key, d['m_Name'], 'legacy', compact(face),
                              glyph_count(d['m_FontData']), len(d['m_CharacterRects']),
                              compact(d['m_Texture'])))
    else:
        glyphs, chars = d['m_GlyphTable'], d['m_CharacterTable']
        atlas = {k: d[k] for k in ('m_AtlasTextures', 'm_AtlasWidth', 'm_AtlasHeight',
                                   'm_AtlasPadding', 'm_AtlasRenderMode')}
        rows['fonts'].append((*key, d['m_Name'], 'tmp_sdf', compact(d['m_FaceInfo']),
                              len(glyphs), len(chars), compact(atlas)))
        rows['glyphs'].extend((*key, i, g['m_Index'], compact(g)) for i, g in enumerate(glyphs))
        rows['characters'].extend((*key, i, c['m_Unicode'], c['m_GlyphIndex'], c['m_Scale'])
                                  for i, c in enumerate(chars))


def clip_rows(rows, key, d):
    muscle = d['m_MuscleClip']
    rows['clips'].append((*key, d['m_Name'], d['m_SampleRate'], muscle['m_StartTime'],
                          muscle['m_StopTime'], int(muscle['m_LoopTime'])))
    for i, e in enumerate(d['m_Events']):
        ref = e['objectReferenceParameter']
        rows['events'].append((*key, i, e['time'], e['functionName'], e['intParameter'],
                               e['floatParameter'], e['data'], ref['m_FileID'], ref['m_PathID'],
                               e['messageOptions']))


def controller_rows(rows, key, d):
    # Keep the same complete zlib JSON as battle_programs, including blend trees and clip refs.
    rows['machines'].append((*key, d['m_Name'], zlib.compress(compact(d).encode(), 1)))
    c, names = d['m_Controller'], dict(d['m_TOS'])
    defaults = c['m_DefaultValues']['data']
    types = {1: 'm_FloatValues', 3: 'm_IntValues', 4: 'm_BoolValues', 9: 'm_BoolValues'}
    for i, p in enumerate(c['m_Values']['data']['m_ValueArray']):
        pid, t, idx = p['m_ID'], p['m_Type'], p['m_Index']
        default = defaults[types[t]][idx] if t in types else None
        rows['parameters'].append((*key, i, names.get(pid), pid, t, idx, default))

    def transitions(machine, kind, source, edges):
        for i, entry in enumerate(edges):
            edge = entry['data']
            dest = edge['m_Destination'] if 'm_Destination' in edge else edge['m_DestinationState']
            rows['transitions'].append((*key, machine, kind, source, i, dest, compact(edge)))

    for j, item in enumerate(c['m_StateMachineArray']):
        sm = item['data']
        for i, state in enumerate(sm['m_StateConstantArray']):
            s = state['data']
            sid = s['m_NameID']
            rows['states'].append((*key, j, i, names.get(sid), sid, names.get(s['m_FullPathID']),
                                   i == sm['m_DefaultState'], s['m_Speed'], s['m_Loop']))
            transitions(j, 'state', i, s['m_TransitionConstantArray'])
        transitions(j, 'any', -1, sm['m_AnyStateTransitionConstantArray'])
        for i, selector in enumerate(sm['m_SelectorStateConstantArray']):
            s = selector['data']
            transitions(j, 'entry' if s['m_IsEntry'] else 'exit', i, s['m_TransitionConstantArray'])


def category(name, rows):
    if not name.startswith('fonts/'):
        return name.partition('/')[0]
    if rows.get('fonts'):
        return rows['fonts'][0][3]
    if rows.get('sprites') and rows.get('textures'):
        return 'color_grade'
    raise ValueError(f'Unrecognized font bundle: {name}')


def extract(job):
    name, digest, expected = job
    rows = defaultdict(list)
    prefix = name.partition('/')[0]
    targets = {'AnimatorController': 'machines', 'AnimationClip': 'clips'}
    if prefix in ('atlas', 'fonts'):
        targets.update(Sprite='sprites', Texture2D='textures', SpriteAtlas='sprite_atlases')
    if prefix == 'shaders':
        targets['Shader'] = 'shaders'
    if prefix == 'fonts':
        targets.update(Font='fonts', MonoBehaviour='fonts')
    if prefix in ('text', 'gametext'):
        targets.update(TextAsset='text_entries', MonoBehaviour='text_entries')
    env = load_bundle(name, digest)
    seen = Counter()
    for obj in env.objects:
        kind = obj.type.name
        seen[kind] += 1
        if kind not in targets:
            continue
        key = name, obj.path_id
        d = obj.read_typetree(check_read=True)
        if kind == 'AnimatorController':
            controller_rows(rows, key, d)
        elif kind == 'AnimationClip':
            clip_rows(rows, key, d)
        elif kind == 'Sprite':
            rows['sprites'].append(sprite_row(*key, d))
        elif kind == 'Texture2D':
            rows['textures'].append((*key, d['m_Name'], d['m_Width'], d['m_Height'], d['m_TextureFormat']))
        elif kind == 'SpriteAtlas':
            rows['sprite_atlases'].append((*key, d['m_Name'], d.get('m_Tag'),
                                           compact(d['m_PackedSprites']), compact(d.get('m_PackedSpriteNamesToIndex'))))
        elif kind == 'Shader':
            shader_rows(rows, key, d['m_ParsedForm'])
        elif prefix == 'fonts':
            font_rows(rows, key, kind, d)
        else:
            rows['text_entries'].extend(text_rows(key, kind, d))
    if seen != expected:
        raise ValueError(f'Object counts changed for {name}')
    for table in set(targets.values()) - {'text_entries'}:
        count = sum(seen[k] for k, v in targets.items() if v == table)
        if len(rows.get(table, ())) != count:
            raise ValueError(f'Incomplete {table} for {name}')
    rows['bundles'].append((name, digest, category(name, rows)))
    return name, dict(rows)


def batch(jobs):
    result = [extract(job) for job in jobs]
    gc.collect()
    return result


def reconcile(expected, battle, ui, static):
    # A controller's path ID is local to its bundle. Check multiplicity in every bundle.
    recovered = battle | ui | static
    counts = Counter(n for n, _ in recovered)
    missing = Counter(expected) - counts
    extra = counts - Counter(expected)
    if battle & ui or missing or extra or not static <= (battle | ui):
        raise ValueError(f'Controller mismatch: {sum(missing.values())} missing, '
                         f'{sum(extra.values())} extra, {len(battle & ui)} battle/UI duplicates')
    return dict(ui_controllers=len(ui), battle_controllers=len(battle),
                static_controller_count=len(static), assets_controller_count=sum(expected.values()),
                total_controllers_recovered=len(recovered), overlaps=len(static & (battle | ui)),
                overlap_bundles=sorted({n for n, _ in static & (battle | ui)}),
                unrecovered=sum(missing.values()))


def plan(index, battle, catalog):
    digests = {}
    for name, size, digest in index.execute('SELECT bundle,size,digest FROM bundles'):
        if name not in catalog or catalog[name]['size'] != size:
            raise ValueError(f'Catalog size or name mismatch: {name}')
        digests[name] = digest
    if digests.keys() != catalog.keys():
        raise ValueError('Incomplete bundle index')
    expected = dict(index.execute("SELECT bundle,n FROM counts WHERE kind='AnimatorController'"))
    machines = set(battle.execute('SELECT bundle,id FROM machines'))
    covered = {n for n, _ in machines}
    covered.update(n for n, in battle.execute('SELECT DISTINCT bundle FROM clips'))
    groups = {'static_assets': {n for n in catalog if n.startswith(STATIC)},
              'atlases': {n for n in catalog if n.startswith('atlas/')},
              'ui_programs': expected.keys() - covered}
    selected = set.union(*groups.values())
    counts = defaultdict(dict)
    for n, k, count in index.execute('SELECT bundle,kind,n FROM counts'):
        if n in selected:
            counts[n][k] = count
    jobs = [(n, digests[n], counts[n]) for n in sorted(selected)]
    return jobs, groups, expected, machines


def scan(workers, jobs, groups, dbs):
    total = 0
    with Pool(workers) as pool:
        batches = (jobs[i:i + 16] for i in range(0, len(jobs), 16))
        for group in pool.imap_unordered(batch, batches):
            for name, rows in group:
                for dbname, names in groups.items():
                    if name not in names:
                        continue
                    for table, records in rows.items():
                        if records:
                            params = ','.join('?' for _ in records[0])
                            dbs[dbname].executemany(f'INSERT INTO {table} VALUES({params})', records)
            total += len(group)
            if total % 800 == 0 or total == len(jobs):
                print(total, '/', len(jobs), flush=True)
    if total != len(jobs):
        raise ValueError('Incomplete scan')


def summarize(dbs, groups, jobs, expected, battle):
    digests = {name: digest for name, digest, _ in jobs}
    counts = {}
    for name, db in dbs.items():
        if dict(db.execute('SELECT bundle,digest FROM bundles')) != {n: digests[n] for n in groups[name]}:
            raise ValueError(f'Incomplete or changed bundle set: {name}')
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        counts[name] = {t: db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t, in tables}
    ui, static = (set(dbs[n].execute('SELECT bundle,id FROM machines')) for n in ('ui_programs', 'static_assets'))
    atlas = counts['atlases']
    return dict(static_bundles=counts['static_assets']['bundles'], atlas_bundles=atlas['bundles'],
                sprites=atlas['sprites'], textures=atlas['textures'], sprite_atlases=atlas['sprite_atlases'],
                ui_bundles=counts['ui_programs']['bundles'], errors=0, counts=counts,
                **reconcile(expected, battle, ui, static))


def publish_atomic_set(staged_to_dest):
    """Atomically publish staged files into destination paths with rollback on failure."""
    items = staged_to_dest.items() if isinstance(staged_to_dest, dict) else staged_to_dest
    pairs = [(Path(src), Path(dst)) for src, dst in items]
    if not pairs:
        return
    seen_dests = set()
    for src, dst in pairs:
        if not src.is_file():
            raise FileNotFoundError(f'Staged file missing: {src}')
        resolved_dst = dst.resolve()
        if resolved_dst in seen_dests:
            raise ValueError(f'Duplicate destination path: {dst}')
        seen_dests.add(resolved_dst)

    token = uuid.uuid4().hex
    backups = []
    created = []
    try:
        for _, dst in pairs:
            if dst.exists():
                backup = dst.parent / f'.{dst.name}.{token}.bak'
                dst.replace(backup)
                backups.append((dst, backup))
        backup_map = dict(backups)
        for src, dst in pairs:
            src.replace(dst)
            if dst not in backup_map:
                created.append(dst)
    except BaseException:
        for dst in reversed(created):
            try:
                dst.unlink(missing_ok=True)
            except OSError:
                pass
        for dst, backup in reversed(backups):
            try:
                if backup.exists():
                    backup.replace(dst)
            except OSError:
                pass
        raise

    for _, backup in backups:
        try:
            backup.unlink(missing_ok=True)
        except OSError:
            pass


def build(workers):
    start = time.monotonic()
    code_path = OUT / 'code.json'
    code = json.loads(code_path.read_text(encoding='utf-8'))
    raw = (DEFAULT_CACHE / CATALOG).read_bytes()
    with closing(readonly(DEST / 'assets.sqlite3')) as index, \
            closing(readonly(DEST / 'battle_programs.sqlite3')) as battle:
        digest = verify_catalog(raw, code, index, battle)
        catalog = catalog_from(raw)
        jobs, groups, expected, machines = plan(index, battle, catalog)
    print(f'Catalog verified. Scanning {len(jobs)} distinct bundles with {workers} workers.', flush=True)
    schemas = {'static_assets': MEDIA + DESCRIPTORS + PROGRAMS, 'atlases': MEDIA, 'ui_programs': PROGRAMS}
    with tempfile.TemporaryDirectory(dir=DEST) as tmp:
        tmp = Path(tmp)
        with ExitStack() as stack:
            dbs = {}
            for name in DATABASES:
                db = stack.enter_context(closing(sqlite3.connect(tmp / f'{name}.sqlite3')))
                db.executescript(COMMON + schemas[name])
                db.execute('INSERT INTO source VALUES(?,?)', (digest, code['version']))
                dbs[name] = db
            scan(workers, jobs, groups, dbs)
            summary = summarize(dbs, groups, jobs, expected, machines)
            summary.update(catalog=digest, version=code['version'], catalog_bundles=len(catalog))
            for db in dbs.values():
                db.commit()
        if (DEFAULT_CACHE / CATALOG).read_bytes() != raw or json.loads(code_path.read_text(encoding='utf-8')) != code:
            raise ValueError('Catalog or code metadata changed during scan')
        report = json.dumps(summary, indent=2, sort_keys=True)
        (tmp / SUMMARY).write_text(report + '\n', encoding='utf-8')
        staged = [(tmp / f'{name}.sqlite3', DEST / f'{name}.sqlite3') for name in DATABASES]
        staged.append((tmp / SUMMARY, DEST / SUMMARY))
        publish_atomic_set(staged)
    print(report)
    print(f'Finished in {time.monotonic() - start:.1f} seconds')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers', type=int, default=5)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error('--workers must be positive')
    build(args.workers)
