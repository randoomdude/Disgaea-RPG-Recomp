"""Extract Unity AnimationClip curves into SQLite and verify the pure .NET 6 evaluator."""
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from functools import lru_cache
import gc
import getpass
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
from tempfile import TemporaryDirectory

from ui_trace import CATALOG_464, CATALOG_PATH, METADATA, OUT, _definitions, recover_media_and_ui

DEFAULT_CACHE = CATALOG_PATH.parent
DEFAULT_DATA = Path.home() / 'DisgaeaRPG/DisgaeaRPG_Data'

filters = _definitions('metadata_extract', 'EXCLUDED', 'SENSITIVE', re=re)
publish_atomic_set = recover_media_and_ui.publish_atomic_set

VERSION = '4.6.4'
METADATA_464 = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'
TEMPLATES = Path(__file__).resolve().parent / 'recovery_templates'
ARCHIVE = 'animation_curves.bin'
EVAL_BIN = 'animation_evals.bin'
DB_NAME = 'animation_curves.sqlite3'
SUMMARY = 'animation_curves_summary.json'
RUNTIME_DIR = 'animation_curve_runtime'
SOURCES = ('AnimationCurveRuntime.cs', 'CheckAnimationCurves.cs')
PROJECT = 'AnimationCurveRuntime.csproj'
DLL = 'AnimationCurveRuntime.dll'
CONFIG = 'AnimationCurveRuntime.runtimeconfig.json'
ARTIFACTS = (*SOURCES, PROJECT, DLL, CONFIG, 'verified.json')
ENV = {'DOTNET_CLI_TELEMETRY_OPTOUT': '1', 'DOTNET_NOLOGO': '1'}
PATH_PATTERN = re.compile(
    r'file:|[a-z]:[/\\]|\\\\|//|(?<![\w.])/(?:[^\s]|$)|'
    r'/(?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    r'private|volumes|system|applications|library)(?:[/\\]|\b)', re.I)
EXTRA = re.compile(r'key|crypt|sign|cert|license', re.I)
JSON_KEY_EXEMPT = frozenset({
    'dll_sha256', 'sqlite_sha256', 'metadata_sha256', 'catalog_sha256',
    'streamed_key_count', 'streamed_keys',
})
DOMAIN_TO_BYTE = {'base': 0, 'bundle': 1, 'scene': 2}
SENTINEL_LOW = -3.0e38
SENTINEL_HIGH = 3.0e38

SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE provenance(
    metadata_sha256 TEXT NOT NULL,
    catalog_sha256 TEXT NOT NULL,
    version TEXT NOT NULL,
    clip_count INTEGER NOT NULL,
    summary_json TEXT NOT NULL
);
CREATE TABLE clips(
    clip_id INTEGER PRIMARY KEY,
    domain TEXT NOT NULL,
    container_label TEXT NOT NULL,
    container_redacted INTEGER NOT NULL,
    path_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    name_redacted INTEGER NOT NULL,
    legacy INTEGER NOT NULL,
    sample_rate REAL NOT NULL,
    start_time REAL NOT NULL,
    stop_time REAL NOT NULL,
    binding_count INTEGER NOT NULL,
    total_channels INTEGER NOT NULL,
    streamed_curve_count INTEGER NOT NULL,
    streamed_frame_count INTEGER NOT NULL,
    streamed_key_count INTEGER NOT NULL,
    dense_frame_count INTEGER NOT NULL,
    dense_curve_count INTEGER NOT NULL,
    const_value_count INTEGER NOT NULL,
    pptr_mapping_count INTEGER NOT NULL,
    channels_match_bindings INTEGER NOT NULL
);
CREATE TABLE bindings(
    clip_id INTEGER NOT NULL REFERENCES clips(clip_id),
    ordinal INTEGER NOT NULL,
    path_hash INTEGER NOT NULL,
    attribute INTEGER NOT NULL,
    type_id INTEGER NOT NULL,
    custom_type INTEGER NOT NULL,
    is_pptr_curve INTEGER NOT NULL,
    is_int_curve INTEGER NOT NULL,
    is_serialize_ref_curve INTEGER NOT NULL,
    channel_count INTEGER NOT NULL,
    PRIMARY KEY(clip_id, ordinal)
);
CREATE TABLE pptr_mappings(
    clip_id INTEGER NOT NULL REFERENCES clips(clip_id),
    ordinal INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    path_id INTEGER NOT NULL,
    PRIMARY KEY(clip_id, ordinal)
);
CREATE TABLE streamed_frames(
    clip_id INTEGER NOT NULL REFERENCES clips(clip_id),
    frame_idx INTEGER NOT NULL,
    time REAL NOT NULL,
    key_count INTEGER NOT NULL,
    PRIMARY KEY(clip_id, frame_idx)
);
CREATE TABLE streamed_keys(
    clip_id INTEGER NOT NULL REFERENCES clips(clip_id),
    frame_idx INTEGER NOT NULL,
    key_idx INTEGER NOT NULL,
    curve_index INTEGER NOT NULL,
    c0 REAL NOT NULL,
    c1 REAL NOT NULL,
    c2 REAL NOT NULL,
    c3 REAL NOT NULL,
    PRIMARY KEY(clip_id, frame_idx, key_idx),
    FOREIGN KEY(clip_id, frame_idx) REFERENCES streamed_frames(clip_id, frame_idx)
);
CREATE TABLE dense_clips(
    clip_id INTEGER PRIMARY KEY REFERENCES clips(clip_id),
    begin_time REAL NOT NULL,
    sample_rate REAL NOT NULL,
    frame_count INTEGER NOT NULL,
    curve_count INTEGER NOT NULL,
    samples_blob BLOB NOT NULL
);
CREATE TABLE const_values(
    clip_id INTEGER NOT NULL REFERENCES clips(clip_id),
    curve_offset INTEGER NOT NULL,
    value REAL NOT NULL,
    PRIMARY KEY(clip_id, curve_offset)
);
"""


def safe_getpass_user():
    try:
        return getpass.getuser()
    except Exception:
        return None


def local_usernames():
    return {Path.home().name, os.getenv('USERNAME'), os.getenv('USER'), safe_getpass_user()}


@lru_cache(maxsize=64)
def username_pattern(name):
    literal = re.escape(name)
    return re.compile(literal if len(name) >= 3 else rf'(?<![^\W_]){literal}(?![^\W_])', re.I)


def validate_text(value, usernames=None):
    if not isinstance(value, str):
        raise TypeError('Expected text')
    if usernames is None:
        usernames = local_usernames()
    if (PATH_PATTERN.search(value) or filters.EXCLUDED.search(value)
            or filters.SENSITIVE.search(value) or EXTRA.search(value)
            or any(n and username_pattern(n).search(value) for n in usernames)):
        raise ValueError('Disallowed animation text')


def validate_json(value, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, dict):
        for name, child in value.items():
            if name not in JSON_KEY_EXEMPT:
                validate_text(name, usernames)
            validate_json(child, usernames)
    elif isinstance(value, list):
        for child in value:
            validate_json(child, usernames)
    elif isinstance(value, str):
        validate_text(value, usernames)
    elif value is not None and type(value) not in (int, float, bool):
        raise TypeError('Expected JSON value')


def validate_dll(data, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    for name in filter(None, usernames):
        for encoding in ('utf-8', 'utf-16le'):
            literal = re.escape(name.encode(encoding))
            if len(name) < 3:
                sep = rb'[/\\]' if encoding == 'utf-8' else rb'[/\\]\x00'
                literal = sep + literal + rb'(?:' + sep + rb'|$)'
            if re.search(literal, data, re.I):
                raise ValueError('Local user in animation binary')


def digest(path):
    h = sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def check(ok, label):
    if not ok:
        raise ValueError('Animation curve mismatch in ' + label)


def f32(value):
    return struct.unpack('<f', struct.pack('<f', float(value)))[0]


def sanitize_text(value, field, users, redactions):
    if value is None:
        value = ''
    try:
        validate_text(value, users)
        return value, 0
    except ValueError:
        redactions[field] += 1
        return '', 1


def channel_count_for_binding(type_id, attribute):
    if type_id == 4 and attribute in (1, 3, 4):
        return 3
    if type_id == 4 and attribute == 2:
        return 4
    return 1


def parse_streamed_clip(raw_words):
    if not raw_words:
        return []
    raw_bytes = struct.pack(f'<{len(raw_words)}I', *raw_words)
    pos = 0
    total = len(raw_bytes)
    frames = []
    while pos < total:
        check(pos + 8 <= total, 'streamed frame header bounds')
        t, count = struct.unpack_from('<fI', raw_bytes, pos)
        pos += 8
        check(math.isfinite(t) or (math.isinf(t) and t > 0), 'streamed frame time')
        check(pos + count * 20 <= total, 'streamed frame keys bounds')
        keys = []
        for _ in range(count):
            curve_idx, c0, c1, c2, c3 = struct.unpack_from('<I4f', raw_bytes, pos)
            pos += 20
            check(all(math.isfinite(x) for x in (c0, c1, c2, c3)), 'streamed key coeffs')
            keys.append((curve_idx, c0, c1, c2, c3))
        frames.append((t, keys))
    check(pos == total, 'streamed clip exact length')
    return frames


def extract_clip_record(clip_id, domain, container_label, path_id, tree, users, redactions):
    safe_container, container_redacted = sanitize_text(container_label, 'container', users, redactions)
    safe_name, name_redacted = sanitize_text(tree.get('m_Name', ''), 'clip_name', users, redactions)
    legacy = 1 if tree.get('m_Legacy', False) else 0
    sample_rate = f32(tree.get('m_SampleRate', 60.0))
    mc = tree['m_MuscleClip']
    start_time = f32(mc['m_StartTime'])
    stop_time = f32(mc['m_StopTime'])
    check(math.isfinite(sample_rate) and math.isfinite(start_time) and math.isfinite(stop_time)
          and stop_time >= start_time, 'clip time bounds')

    clip_data = mc['m_Clip']['data']
    sc = clip_data['m_StreamedClip']
    dc = clip_data['m_DenseClip']
    cc = clip_data['m_ConstantClip']
    bc = tree['m_ClipBindingConstant']

    frames = parse_streamed_clip(sc['data'])
    streamed_curve_count = int(sc['curveCount'])
    streamed_key_count = sum(len(keys) for _, keys in frames)

    dense_begin_time = f32(dc['m_BeginTime'])
    dense_sample_rate = f32(dc['m_SampleRate'])
    dense_frame_count = int(dc['m_FrameCount'])
    dense_curve_count = int(dc['m_CurveCount'])
    dense_samples = [f32(x) for x in dc['m_SampleArray']]
    check(all(math.isfinite(x) for x in (dense_begin_time, dense_sample_rate)), 'dense header')
    check(all(math.isfinite(x) for x in dense_samples), 'dense samples')
    if dense_curve_count > 0:
        check(len(dense_samples) == dense_frame_count * dense_curve_count, 'dense sample length')
    else:
        check(len(dense_samples) == 0, 'empty dense sample length')

    const_values = [f32(x) for x in cc['data']]
    check(all(math.isfinite(x) for x in const_values), 'const values')

    bindings = []
    total_channels = 0
    for ordinal, b in enumerate(bc['genericBindings']):
        tid = int(b['typeID'])
        attr = int(b['attribute'])
        ch = channel_count_for_binding(tid, attr)
        bindings.append((
            ordinal,
            int(b['path']),
            attr,
            tid,
            int(b.get('customType', 0)),
            1 if b.get('isPPtrCurve', 0) else 0,
            1 if b.get('isIntCurve', 0) else 0,
            1 if b.get('isSerializeReferenceCurve', 0) else 0,
            ch,
        ))
        total_channels += ch

    pptr_mappings = [
        (ordinal, int(p['m_FileID']), int(p['m_PathID']))
        for ordinal, p in enumerate(bc['pptrCurveMapping'])
    ]

    max_streamed_ci = -1
    for _, keys in frames:
        for ci, *_ in keys:
            if ci > max_streamed_ci:
                max_streamed_ci = ci
    streamed_span = (max_streamed_ci + 1) if max_streamed_ci >= 0 else streamed_curve_count
    channels_match = 1 if total_channels == streamed_span + dense_curve_count + len(const_values) else 0

    return dict(
        clip_id=clip_id,
        domain=domain,
        container_label=safe_container,
        container_redacted=container_redacted,
        path_id=int(path_id),
        name=safe_name,
        name_redacted=name_redacted,
        legacy=legacy,
        sample_rate=sample_rate,
        start_time=start_time,
        stop_time=stop_time,
        binding_count=len(bindings),
        total_channels=total_channels,
        streamed_curve_count=streamed_curve_count,
        streamed_frame_count=len(frames),
        streamed_key_count=streamed_key_count,
        dense_begin_time=dense_begin_time,
        dense_sample_rate=dense_sample_rate,
        dense_frame_count=dense_frame_count,
        dense_curve_count=dense_curve_count,
        dense_samples=dense_samples,
        const_values=const_values,
        pptr_mappings=pptr_mappings,
        bindings=bindings,
        streamed_frames=frames,
        channels_match_bindings=channels_match,
    )


def evaluate_clip_python(clip, sample_time):
    """Independent Python evaluator for StreamedClip, DenseClip, ConstantClip, PPtrCurve, IntCurve."""
    t = f32(sample_time)
    frames = clip['streamed_frames']
    per_curve = {}
    max_ci = -1
    for ft, keys in frames:
        for ci, c0, c1, c2, c3 in keys:
            if ci > max_ci:
                max_ci = ci
            per_curve.setdefault(ci, []).append((ft, c0, c1, c2, c3))
    streamed_span = (max_ci + 1) if max_ci >= 0 else clip['streamed_curve_count']
    dc_n = clip['dense_curve_count']
    df_n = clip['dense_frame_count']
    dense_samples = clip['dense_samples']
    const_values = clip['const_values']

    values = []
    ch = 0
    for b in clip['bindings']:
        _, _, _, _, _, is_pptr, is_int, _, ch_count = b
        for _ in range(ch_count):
            if ch < streamed_span:
                entries = per_curve[ch]
                chosen = entries[0]
                for entry in entries:
                    if entry[0] <= t:
                        chosen = entry
                    else:
                        break
                ft, c0, c1, c2, c3 = chosen
                if (is_pptr or is_int or not math.isfinite(ft)
                        or ft <= SENTINEL_LOW or ft >= SENTINEL_HIGH):
                    val = c3
                else:
                    dt = f32(t - ft)
                    v = f32(f32(c0 * dt) + c1)
                    v = f32(f32(v * dt) + c2)
                    val = f32(f32(v * dt) + c3)
            elif ch < streamed_span + dc_n:
                dense_idx = ch - streamed_span
                frame_pos = f32(f32(t - clip['dense_begin_time']) * clip['dense_sample_rate'])
                if frame_pos <= 0.0:
                    frame_pos = 0.0
                elif frame_pos >= df_n - 1:
                    frame_pos = float(df_n - 1)
                f0 = int(math.floor(frame_pos))
                f1 = min(f0 + 1, df_n - 1)
                frac = f32(frame_pos - f0)
                s0 = dense_samples[f0 * dc_n + dense_idx]
                s1 = dense_samples[f1 * dc_n + dense_idx]
                val = f32(s0 + f32(f32(s1 - s0) * frac))
            else:
                const_idx = ch - streamed_span - dc_n
                val = const_values[const_idx]
            check(math.isfinite(val), f'python non-finite eval clip {clip["clip_id"]} ch {ch}')
            values.append(float(val))
            ch += 1
    return values


def verify_python_parity(clips, eval_bin_path):
    raw = eval_bin_path.read_bytes()
    expected_count = sum(c['total_channels'] * 3 for c in clips)
    check(len(raw) == expected_count * 4, 'eval_bin byte length')
    cs_vals = struct.unpack(f'<{expected_count}f', raw)
    offset = 0
    mismatches = 0
    max_abs_diff = 0.0
    for clip in clips:
        st = clip['start_time']
        sp = clip['stop_time']
        mid = f32((st + sp) * 0.5)
        for sample_t in (st, mid, sp):
            py_vals = evaluate_clip_python(clip, sample_t)
            for py_v in py_vals:
                cs_v = cs_vals[offset]
                offset += 1
                diff = abs(cs_v - py_v)
                if diff > max_abs_diff:
                    max_abs_diff = diff
                tol = 1e-5 * max(1.0, abs(py_v))
                if not math.isfinite(cs_v) or diff > tol:
                    mismatches += 1
    check(offset == expected_count, 'eval_bin cursor')
    return mismatches, max_abs_diff


@contextmanager
def snapshot(out=OUT, catalog=CATALOG_PATH, metadata=METADATA):
    recovery = out / 'recovery'
    paths = [
        out / 'code.json',
        catalog,
        metadata,
        recovery / 'base_assets.sqlite3',
        recovery / 'base_assets_summary.json',
        recovery / 'assets.sqlite3',
    ]
    before = {path: digest(path) for path in paths}
    code = json.loads((out / 'code.json').read_bytes())
    check(code.get('version') == VERSION
          and code.get('dmm_catalog') == before[catalog] == CATALOG_464
          and code.get('dmm_metadata_sha256') == before[metadata] == METADATA_464, 'code pins')
    base_summary = json.loads((recovery / 'base_assets_summary.json').read_bytes())
    check(base_summary.get('catalog') == CATALOG_464
          and base_summary.get('metadata') == METADATA_464
          and base_summary.get('version') == VERSION
          and base_summary.get('errors') == [], 'base_assets summary')
    pins = dict(
        catalog_sha256=before[catalog],
        metadata_sha256=before[metadata],
        version=VERSION,
    )
    with ExitStack() as stack:
        base_db = stack.enter_context(closing(recover_media_and_ui.readonly(recovery / 'base_assets.sqlite3')))
        base_db.execute('PRAGMA query_only=ON')
        base_db.execute('BEGIN')
        check(base_db.execute('PRAGMA quick_check').fetchall() == [('ok',)]
              and base_db.execute('SELECT catalog, metadata, version FROM source').fetchall()
              == [(CATALOG_464, METADATA_464, VERSION)], 'base_assets source')

        assets_db = stack.enter_context(closing(recover_media_and_ui.readonly(recovery / 'assets.sqlite3')))
        assets_db.execute('PRAGMA query_only=ON')
        assets_db.execute('BEGIN')
        check(assets_db.execute('PRAGMA quick_check').fetchall() == [('ok',)]
              and assets_db.execute('SELECT catalog FROM source').fetchall()
              == [(CATALOG_464,)], 'assets source')

        yield pins, base_db, assets_db
        check(all(digest(path) == value for path, value in before.items()), 'input drift')


def extract_all_clips(base_db, assets_db, data_dir=DEFAULT_DATA, cache_dir=DEFAULT_CACHE, usernames=None):
    import UnityPy

    users = local_usernames() if usernames is None else usernames
    redactions = Counter()
    clips = []
    clip_id = 0

    base_files = [r[0] for r in base_db.execute('SELECT DISTINCT file FROM clips ORDER BY file')]
    expected_base_clips = base_db.execute('SELECT count(*) FROM clips').fetchone()[0]
    base_extracted = 0
    for idx, filename in enumerate(base_files):
        env = UnityPy.load((data_dir / filename).read_bytes())
        objs = sorted((o for o in env.objects if o.type.name == 'AnimationClip'), key=lambda o: o.path_id)
        for obj in objs:
            clip_id += 1
            tree = obj.read_typetree(check_read=True)
            clips.append(extract_clip_record(clip_id, 'base', filename, obj.path_id, tree, users, redactions))
            base_extracted += 1
        if idx % 10 == 0:
            gc.collect()
    check(base_extracted == expected_base_clips, 'base clip count')

    anim_bundles = [
        r[0] for r in assets_db.execute("SELECT bundle FROM bundles WHERE bundle LIKE 'animations/%' ORDER BY bundle")
    ]
    bundle_extracted = 0
    for bundle in anim_bundles:
        env = UnityPy.load((cache_dir / 'assetbundle' / bundle).read_bytes())
        objs = sorted((o for o in env.objects if o.type.name == 'AnimationClip'), key=lambda o: o.path_id)
        for obj in objs:
            clip_id += 1
            tree = obj.read_typetree(check_read=True)
            clips.append(extract_clip_record(clip_id, 'bundle', bundle, obj.path_id, tree, users, redactions))
            bundle_extracted += 1

    level_scenes_scanned = 0
    level_scene_clips = 0
    for level_idx in range(70):
        level_path = data_dir / f'level{level_idx}'
        if not level_path.exists():
            continue
        level_scenes_scanned += 1
        env = UnityPy.load(level_path.read_bytes())
        objs = sorted((o for o in env.objects if o.type.name == 'AnimationClip'), key=lambda o: o.path_id)
        for obj in objs:
            clip_id += 1
            tree = obj.read_typetree(check_read=True)
            clips.append(extract_clip_record(clip_id, 'scene', f'level{level_idx}', obj.path_id, tree, users, redactions))
            level_scene_clips += 1

    counts = dict(
        base_files=len(base_files),
        base_clips=base_extracted,
        animation_bundles=len(anim_bundles),
        bundle_clips=bundle_extracted,
        level_scenes_scanned=level_scenes_scanned,
        level_scene_clips=level_scene_clips,
        redacted_strings=sum(redactions.values()),
        redacted_by_field=dict(sorted(redactions.items())),
    )
    return clips, counts


def write_sqlite(db_path, clips, pins, summary_dict):
    if db_path.exists():
        db_path.unlink()
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript(SCHEMA)
        db.execute(
            'INSERT INTO provenance VALUES(?,?,?,?,?)',
            (
                pins['metadata_sha256'],
                pins['catalog_sha256'],
                pins['version'],
                len(clips),
                json.dumps(summary_dict, sort_keys=True, allow_nan=False),
            ),
        )
        for c in clips:
            db.execute(
                'INSERT INTO clips VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    c['clip_id'], c['domain'], c['container_label'], c['container_redacted'],
                    c['path_id'], c['name'], c['name_redacted'], c['legacy'],
                    c['sample_rate'], c['start_time'], c['stop_time'],
                    c['binding_count'], c['total_channels'], c['streamed_curve_count'],
                    c['streamed_frame_count'], c['streamed_key_count'],
                    c['dense_frame_count'], c['dense_curve_count'],
                    len(c['const_values']), len(c['pptr_mappings']),
                    c['channels_match_bindings'],
                ),
            )
            if c['bindings']:
                db.executemany(
                    'INSERT INTO bindings VALUES(?,?,?,?,?,?,?,?,?,?)',
                    ((c['clip_id'], *b) for b in c['bindings']),
                )
            if c['pptr_mappings']:
                db.executemany(
                    'INSERT INTO pptr_mappings VALUES(?,?,?,?)',
                    ((c['clip_id'], *p) for p in c['pptr_mappings']),
                )
            if c['streamed_frames']:
                db.executemany(
                    'INSERT INTO streamed_frames VALUES(?,?,?,?)',
                    ((c['clip_id'], fi, ft, len(keys)) for fi, (ft, keys) in enumerate(c['streamed_frames'])),
                )
                key_rows = (
                    (c['clip_id'], fi, ki, ci, c0, c1, c2, c3)
                    for fi, (_, keys) in enumerate(c['streamed_frames'])
                    for ki, (ci, c0, c1, c2, c3) in enumerate(keys)
                )
                db.executemany('INSERT INTO streamed_keys VALUES(?,?,?,?,?,?,?,?)', key_rows)
            if c['dense_curve_count'] > 0 or c['dense_frame_count'] > 0:
                blob = struct.pack(f'<{len(c["dense_samples"])}f', *c['dense_samples']) if c['dense_samples'] else b''
                db.execute(
                    'INSERT INTO dense_clips VALUES(?,?,?,?,?,?)',
                    (c['clip_id'], c['dense_begin_time'], c['dense_sample_rate'],
                     c['dense_frame_count'], c['dense_curve_count'], blob),
                )
            if c['const_values']:
                db.executemany(
                    'INSERT INTO const_values VALUES(?,?,?)',
                    ((c['clip_id'], idx, val) for idx, val in enumerate(c['const_values'])),
                )
        db.commit()
        check(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'sqlite integrity')
        check(db.execute('PRAGMA foreign_key_check').fetchall() == [], 'sqlite foreign keys')


class ArchiveWriter:
    """Counted little-endian binary writer matching Archive in CheckAnimationCurves.cs."""

    def __init__(self, stream):
        self.stream = stream

    def pack(self, fmt, *values):
        self.stream.write(struct.pack('<' + fmt, *values))

    def text(self, value):
        data = value.encode('utf-8')
        self.pack('i', len(data))
        self.stream.write(data)

    def write(self, clips):
        self.stream.write(b'ACV1')
        self.pack('i', len(clips))
        for c in clips:
            self.pack('iB', c['clip_id'], DOMAIN_TO_BYTE[c['domain']])
            self.text(c['container_label'])
            self.pack('Bq', c['container_redacted'], c['path_id'])
            self.text(c['name'])
            self.pack('BB3fi', c['name_redacted'], c['legacy'],
                      c['sample_rate'], c['start_time'], c['stop_time'], c['streamed_curve_count'])
            self.pack('i', len(c['bindings']))
            for _, path_hash, attr, tid, custom_type, is_pptr, is_int, is_sref, ch in c['bindings']:
                self.pack('IIiiBBBi', path_hash, attr, tid, custom_type, is_pptr, is_int, is_sref, ch)
            self.pack('i', len(c['pptr_mappings']))
            for _, file_id, path_id in c['pptr_mappings']:
                self.pack('iq', file_id, path_id)
            self.pack('i', len(c['streamed_frames']))
            for ft, keys in c['streamed_frames']:
                self.pack('fi', ft, len(keys))
                for ci, c0, c1, c2, c3 in keys:
                    self.pack('I4f', ci, c0, c1, c2, c3)
            self.pack('ffiii', c['dense_begin_time'], c['dense_sample_rate'],
                      c['dense_frame_count'], c['dense_curve_count'], len(c['dense_samples']))
            if c['dense_samples']:
                self.stream.write(struct.pack(f'<{len(c["dense_samples"])}f', *c['dense_samples']))
            self.pack('i', len(c['const_values']))
            if c['const_values']:
                self.stream.write(struct.pack(f'<{len(c["const_values"])}f', *c['const_values']))


RUNTIME = r'''using System.Buffers.Binary;
using static System.Numerics.BitOperations;
using static Recovered.Animation.Runtime;

namespace Recovered.Animation;

public sealed class CurveBinding
{
    public uint PathTag, Attribute;
    public int TypeId, CustomType, ChannelCount;
    public bool IsPptrCurve, IsIntCurve, IsSerializeRefCurve;
}

public sealed class PptrTarget
{
    public int FileId;
    public long PathId;
}

public sealed class StreamedEntry
{
    public uint CurveIndex;
    public float C0, C1, C2, C3;
}

public sealed class StreamedFrame
{
    public float Time;
    public readonly List<StreamedEntry> Entries = new();
}

public sealed class ClipData
{
    public int ClipId, StreamedCurveCount, DenseFrameCount, DenseCurveCount;
    public byte Domain;
    public string ContainerLabel = "", Name = "";
    public bool ContainerRedacted, NameRedacted, Legacy;
    public long PathId;
    public float SampleRate, StartTime, StopTime, DenseBeginTime, DenseSampleRate;
    public readonly List<CurveBinding> Bindings = new();
    public readonly List<PptrTarget> PptrMappings = new();
    public readonly List<StreamedFrame> StreamedFrames = new();
    public readonly List<float> DenseSamples = new();
    public readonly List<float> ConstValues = new();
}

public readonly struct CurveSample
{
    public readonly float Time, C0, C1, C2, C3;
    public CurveSample(float time, float c0, float c1, float c2, float c3)
    {
        Time = time; C0 = c0; C1 = c1; C2 = c2; C3 = c3;
    }
}

public sealed class TrackEval
{
    public int channel, binding_ordinal;
    public string source = "";
    public bool is_pptr_curve, is_int_curve;
    public float value;
    public int? pptr_index, pptr_file_id, int_value;
    public long? pptr_path_id;
}

public sealed class InspectReport
{
    public int clip_id;
    public string name = "";
    public float time;
    public readonly List<TrackEval> tracks = new();
}

public sealed class Metrics
{
    public int clips, bindings, total_channels, channels_match_clips;
    public int streamed_frames, streamed_entries, dense_curves, const_values, pptr_mappings;
    public int total_evaluations, streamed_evaluations, dense_evaluations, const_evaluations;
    public int pptr_evaluations, pptr_in_bounds, int_evaluations, non_finite_evaluations;
    public int roundtrip_bytes;
    public string eval_digest = "";
    public readonly List<string> errors = new();
}

internal sealed class RollingDigest
{
    readonly uint[] state = {
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19
    };
    static readonly uint[] K = {
        0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
        0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
        0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
        0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
        0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
    };
    readonly byte[] block = new byte[64];
    ulong length;

    internal void Append(ReadOnlySpan<byte> input)
    {
        while (!input.IsEmpty)
        {
            int p = (int)(length & 63);
            int n = Math.Min(64 - p, input.Length);
            input[..n].CopyTo(block.AsSpan(p));
            input = input[n..];
            length += (ulong)n;
            if (p + n == 64) Compress();
        }
    }

    internal string Finish()
    {
        int p = (int)(length & 63);
        block[p++] = 128;
        block.AsSpan(p).Clear();
        if (p > 56)
        {
            Compress();
            block.AsSpan().Clear();
        }
        BinaryPrimitives.WriteUInt64BigEndian(block.AsSpan(56), length * 8);
        Compress();
        return string.Concat(state.Select(x => x.ToString("x8")));
    }

    void Compress()
    {
        Span<uint> words = stackalloc uint[64];
        for (int i = 0; i < 16; i++)
            words[i] = BinaryPrimitives.ReadUInt32BigEndian(block.AsSpan(4 * i));
        for (int i = 16; i < 64; i++)
        {
            uint x = words[i - 15], y = words[i - 2];
            words[i] = words[i - 16] + words[i - 7] +
                (RotateRight(x, 7) ^ RotateRight(x, 18) ^ (x >> 3)) +
                (RotateRight(y, 17) ^ RotateRight(y, 19) ^ (y >> 10));
        }
        uint a = state[0], b = state[1], c = state[2], d = state[3];
        uint e = state[4], f = state[5], g = state[6], h = state[7];
        for (int i = 0; i < 64; i++)
        {
            uint u = h + (RotateRight(e, 6) ^ RotateRight(e, 11) ^ RotateRight(e, 25)) +
                ((e & f) ^ (~e & g)) + K[i] + words[i];
            uint v = (RotateRight(a, 2) ^ RotateRight(a, 13) ^ RotateRight(a, 22)) +
                ((a & b) ^ (a & c) ^ (b & c));
            h = g; g = f; f = e; e = d + u;
            d = c; c = b; b = a; a = u + v;
        }
        state[0] += a; state[1] += b; state[2] += c; state[3] += d;
        state[4] += e; state[5] += f; state[6] += g; state[7] += h;
    }
}

public sealed class Runtime
{
    public const float SentinelLow = -3.0e38f;
    public const float SentinelHigh = 3.0e38f;
    public readonly List<ClipData> Clips = new();

    public static void Require(bool ok)
    {
        if (!ok) throw new InvalidDataException();
    }

    static List<CurveSample>[] BuildStreamedLookup(ClipData clip, out int streamedSpan)
    {
        int maxIdx = -1;
        foreach (var frame in clip.StreamedFrames)
        {
            foreach (var entry in frame.Entries)
            {
                Require(entry.CurveIndex <= 200000u);
                if ((int)entry.CurveIndex > maxIdx) maxIdx = (int)entry.CurveIndex;
            }
        }
        streamedSpan = maxIdx >= 0 ? maxIdx + 1 : clip.StreamedCurveCount;
        var table = new List<CurveSample>[streamedSpan];
        foreach (var frame in clip.StreamedFrames)
        {
            foreach (var entry in frame.Entries)
            {
                int ci = (int)entry.CurveIndex;
                table[ci] ??= new List<CurveSample>();
                table[ci].Add(new CurveSample(frame.Time, entry.C0, entry.C1, entry.C2, entry.C3));
            }
        }
        return table;
    }

    static float EvalStreamed(List<CurveSample> entries, float t, bool discrete)
    {
        Require(entries != null && entries.Count > 0);
        CurveSample chosen = entries[0];
        for (int i = 0; i < entries.Count; i++)
        {
            if (entries[i].Time <= t) chosen = entries[i];
            else break;
        }
        if (discrete || !float.IsFinite(chosen.Time) || chosen.Time <= SentinelLow || chosen.Time >= SentinelHigh)
            return chosen.C3;
        float dt = t - chosen.Time;
        return ((chosen.C0 * dt + chosen.C1) * dt + chosen.C2) * dt + chosen.C3;
    }

    static float EvalDense(ClipData clip, int denseIdx, float t)
    {
        Require(clip.DenseFrameCount > 0 && clip.DenseCurveCount > 0 && denseIdx >= 0 && denseIdx < clip.DenseCurveCount);
        float pos = (t - clip.DenseBeginTime) * clip.DenseSampleRate;
        if (pos <= 0f) pos = 0f;
        else if (pos >= clip.DenseFrameCount - 1) pos = clip.DenseFrameCount - 1;
        int f0 = (int)MathF.Floor(pos);
        int f1 = Math.Min(f0 + 1, clip.DenseFrameCount - 1);
        float frac = pos - f0;
        float s0 = clip.DenseSamples[f0 * clip.DenseCurveCount + denseIdx];
        float s1 = clip.DenseSamples[f1 * clip.DenseCurveCount + denseIdx];
        return s0 + (s1 - s0) * frac;
    }

    static float EvalConst(ClipData clip, int constIdx)
    {
        Require(constIdx >= 0 && constIdx < clip.ConstValues.Count);
        return clip.ConstValues[constIdx];
    }

    public InspectReport Inspect(int clipId, float sampleTime)
    {
        ClipData target = null;
        foreach (var c in Clips)
        {
            if (c.ClipId == clipId) { target = c; break; }
        }
        Require(target != null);
        var table = BuildStreamedLookup(target, out int streamedSpan);
        var result = new InspectReport { clip_id = target.ClipId, name = target.Name, time = sampleTime };
        int ch = 0;
        for (int bi = 0; bi < target.Bindings.Count; bi++)
        {
            var b = target.Bindings[bi];
            for (int off = 0; off < b.ChannelCount; off++, ch++)
            {
                float val;
                string src;
                if (ch < streamedSpan)
                {
                    val = EvalStreamed(table[ch], sampleTime, b.IsPptrCurve || b.IsIntCurve);
                    src = "streamed";
                }
                else if (ch < streamedSpan + target.DenseCurveCount)
                {
                    val = EvalDense(target, ch - streamedSpan, sampleTime);
                    src = "dense";
                }
                else
                {
                    val = EvalConst(target, ch - streamedSpan - target.DenseCurveCount);
                    src = "const";
                }
                Require(float.IsFinite(val));
                var tr = new TrackEval
                {
                    channel = ch,
                    binding_ordinal = bi,
                    source = src,
                    is_pptr_curve = b.IsPptrCurve,
                    is_int_curve = b.IsIntCurve,
                    value = val
                };
                if (b.IsPptrCurve)
                {
                    if (MathF.Floor(val) == val && val >= 0f && (int)val < target.PptrMappings.Count)
                    {
                        int idx = (int)val;
                        tr.pptr_index = idx;
                        tr.pptr_file_id = target.PptrMappings[idx].FileId;
                        tr.pptr_path_id = target.PptrMappings[idx].PathId;
                    }
                }
                else if (b.IsIntCurve)
                {
                    tr.int_value = BitConverter.SingleToInt32Bits(val);
                }
                result.tracks.Add(tr);
            }
        }
        return result;
    }

    public Metrics Run(string evalOutPath = null)
    {
        var m = new Metrics { clips = Clips.Count };
        var digest = new RollingDigest();
        Span<byte> buf16 = stackalloc byte[16];
        Span<byte> buf12 = stackalloc byte[12];
        Span<float> sampleTimes = stackalloc float[3];
        BinaryWriter evalWriter = evalOutPath != null
            ? new BinaryWriter(File.Create(evalOutPath))
            : null;
        try
        {
            var seenIds = new SortedSet<int>();
            foreach (var clip in Clips)
            {
                Require(clip.ClipId > 0 && seenIds.Add(clip.ClipId));
                var table = BuildStreamedLookup(clip, out int streamedSpan);
                int clipChannels = 0;
                foreach (var b in clip.Bindings) clipChannels += b.ChannelCount;

                m.bindings += clip.Bindings.Count;
                m.total_channels += clipChannels;
                m.streamed_frames += clip.StreamedFrames.Count;
                foreach (var f in clip.StreamedFrames) m.streamed_entries += f.Entries.Count;
                m.dense_curves += clip.DenseCurveCount;
                m.const_values += clip.ConstValues.Count;
                m.pptr_mappings += clip.PptrMappings.Count;

                if (clipChannels == streamedSpan + clip.DenseCurveCount + clip.ConstValues.Count)
                    m.channels_match_clips++;
                else
                    m.errors.Add($"clip {clip.ClipId} channel count mismatch");

                sampleTimes[0] = clip.StartTime;
                sampleTimes[1] = (clip.StartTime + clip.StopTime) * 0.5f;
                sampleTimes[2] = clip.StopTime;

                for (int si = 0; si < 3; si++)
                {
                    float st = sampleTimes[si];
                    int ch = 0;
                    for (int bi = 0; bi < clip.Bindings.Count; bi++)
                    {
                        var b = clip.Bindings[bi];
                        for (int off = 0; off < b.ChannelCount; off++, ch++)
                        {
                            float val;
                            if (ch < streamedSpan)
                            {
                                val = EvalStreamed(table[ch], st, b.IsPptrCurve || b.IsIntCurve);
                                m.streamed_evaluations++;
                            }
                            else if (ch < streamedSpan + clip.DenseCurveCount)
                            {
                                val = EvalDense(clip, ch - streamedSpan, st);
                                m.dense_evaluations++;
                            }
                            else
                            {
                                val = EvalConst(clip, ch - streamedSpan - clip.DenseCurveCount);
                                m.const_evaluations++;
                            }
                            m.total_evaluations++;
                            if (!float.IsFinite(val))
                            {
                                m.non_finite_evaluations++;
                                m.errors.Add($"non-finite eval clip {clip.ClipId} ch {ch}");
                            }
                            evalWriter?.Write(val);
                            float canon = val == 0f ? 0f : val;
                            BinaryPrimitives.WriteInt32LittleEndian(buf16[0..4], clip.ClipId);
                            BinaryPrimitives.WriteInt32LittleEndian(buf16[4..8], si);
                            BinaryPrimitives.WriteInt32LittleEndian(buf16[8..12], ch);
                            BinaryPrimitives.WriteInt32LittleEndian(buf16[12..16], BitConverter.SingleToInt32Bits(canon));
                            digest.Append(buf16);

                            if (b.IsPptrCurve)
                            {
                                m.pptr_evaluations++;
                                if (float.IsFinite(val) && MathF.Floor(val) == val && val >= 0f && (int)val < clip.PptrMappings.Count)
                                {
                                    m.pptr_in_bounds++;
                                    var target = clip.PptrMappings[(int)val];
                                    BinaryPrimitives.WriteInt32LittleEndian(buf12[0..4], target.FileId);
                                    BinaryPrimitives.WriteInt64LittleEndian(buf12[4..12], target.PathId);
                                    digest.Append(buf12);
                                }
                            }
                            else if (b.IsIntCurve)
                            {
                                m.int_evaluations++;
                            }
                        }
                    }
                }
            }
        }
        finally
        {
            evalWriter?.Dispose();
        }
        Require(m.non_finite_evaluations == 0 && m.errors.Count == 0);
        m.eval_digest = digest.Finish();
        return m;
    }
}
'''


def compile_runtime(stage):
    stage = stage.resolve()
    (stage / SOURCES[0]).write_text(RUNTIME, encoding='utf-8', newline='\n')
    (stage / SOURCES[1]).write_bytes((TEMPLATES / (SOURCES[1] + '.in')).read_bytes())
    (stage / PROJECT).write_bytes((TEMPLATES / 'Recovery.csproj.in').read_bytes())
    for name in SOURCES:
        validate_text((stage / name).read_text('utf-8'))
    subprocess.run(
        ['dotnet', 'build', PROJECT, '-c', 'Release', '--nologo', '-v:q',
         f'-p:RestoreSources={stage}', '-p:TreatWarningsAsErrors=true',
         '-p:UseAppHost=false', '-p:DebugType=None', '-p:Deterministic=true',
         f'-p:PathMap={stage}=.'],
        cwd=stage, check=True, env={**os.environ, **ENV},
    )
    for name in (DLL, CONFIG):
        (stage / 'bin/Release/net6.0' / name).replace(stage / name)
    validate_json(json.loads((stage / CONFIG).read_bytes()))
    validate_dll((stage / DLL).read_bytes())
    return stage / DLL


def run_runtime(dll, archive, eval_out=None):
    command = ['dotnet', str(dll), str(archive)]
    if eval_out is not None:
        command.extend(['--eval-out', str(eval_out)])
    proc = subprocess.run(command, capture_output=True, env={**os.environ, **ENV})
    if proc.returncode:
        raise ValueError('Compiled runtime rejected animation curve archive')
    result = json.loads(proc.stdout)
    validate_json(result)
    check(result['roundtrip_bytes'] == archive.stat().st_size > 0
          and result['errors'] == [] and result['non_finite_evaluations'] == 0, 'round trip')
    return result


def inspect_clip(dll, archive, clip_id, sample_time):
    command = ['dotnet', str(dll), str(archive), '--inspect', str(clip_id), repr(float(sample_time))]
    proc = subprocess.run(command, capture_output=True, env={**os.environ, **ENV})
    if proc.returncode:
        raise ValueError('Compiled runtime failed --inspect')
    result = json.loads(proc.stdout)
    validate_json(result)
    return result


def publish(stage, recovery, summary):
    check(not (stage / ARCHIVE).exists(), 'archive cleanup')
    check(not (stage / EVAL_BIN).exists(), 'eval_bin cleanup')
    validate_json(summary)
    target = recovery / RUNTIME_DIR
    payload = (json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()
    pairs = [(stage / name, target / name) for name in ARTIFACTS]
    pairs.append((stage / DB_NAME, recovery / DB_NAME))
    pairs.append((stage / SUMMARY, recovery / SUMMARY))
    for path, _ in pairs:
        if path.name in (SUMMARY, 'verified.json'):
            path.write_bytes(payload)
        if path.suffix == '.json':
            validate_json(json.loads(path.read_bytes()))
        if path.suffix == '.cs':
            validate_text(path.read_text('utf-8'))
    validate_dll((stage / DLL).read_bytes())
    check(digest(stage / DLL) == summary['dll_sha256'], 'binary digest')
    check(digest(stage / DB_NAME) == summary['sqlite_sha256'], 'sqlite digest')
    target.mkdir(exist_ok=True)
    publish_atomic_set(pairs)


def build(out=OUT, catalog=CATALOG_PATH, metadata=METADATA, data_dir=DEFAULT_DATA, cache_dir=DEFAULT_CACHE):
    recovery = out / 'recovery'
    with ExitStack() as stack:
        with snapshot(out, catalog, metadata) as (pins, base_db, assets_db):
            clips, extract_counts = extract_all_clips(base_db, assets_db, data_dir=data_dir, cache_dir=cache_dir)
            stage = Path(stack.enter_context(TemporaryDirectory(dir=recovery))).resolve()
            dll = compile_runtime(stage)
            archive = stage / ARCHIVE
            eval_bin = stage / EVAL_BIN
            with archive.open('wb') as stream:
                ArchiveWriter(stream).write(clips)
            cs_report = run_runtime(dll, archive, eval_out=eval_bin)
            parity_mismatches, max_abs_diff = verify_python_parity(clips, eval_bin)
            archive.unlink()
            eval_bin.unlink()

            check(parity_mismatches == 0, f'python parity mismatches={parity_mismatches}')
            check(cs_report['clips'] == len(clips), 'clip count parity')
            check(cs_report['channels_match_clips'] == len(clips), 'channels match bindings')
            check(cs_report['pptr_evaluations'] == cs_report['pptr_in_bounds'], 'pptr bounds')

            summary = dict(
                **pins,
                **extract_counts,
                clips=cs_report['clips'],
                bindings=cs_report['bindings'],
                total_channels=cs_report['total_channels'],
                channels_match_clips=cs_report['channels_match_clips'],
                streamed_frames=cs_report['streamed_frames'],
                streamed_keys=cs_report['streamed_entries'],
                dense_curves=cs_report['dense_curves'],
                const_values=cs_report['const_values'],
                pptr_mappings=cs_report['pptr_mappings'],
                total_evaluations=cs_report['total_evaluations'],
                streamed_evaluations=cs_report['streamed_evaluations'],
                dense_evaluations=cs_report['dense_evaluations'],
                const_evaluations=cs_report['const_evaluations'],
                pptr_evaluations=cs_report['pptr_evaluations'],
                pptr_in_bounds=cs_report['pptr_in_bounds'],
                int_evaluations=cs_report['int_evaluations'],
                non_finite_evaluations=cs_report['non_finite_evaluations'],
                parity_mismatches=parity_mismatches,
                max_abs_diff=round(max_abs_diff, 12),
                roundtrip_bytes=cs_report['roundtrip_bytes'],
                eval_digest=cs_report['eval_digest'],
                pptr_encoding='streamed_float_index_c3',
                int_encoding='streamed_int32_bits_c3',
                errors=[],
                dll_sha256=digest(dll),
            )
            db_path = stage / DB_NAME
            write_sqlite(db_path, clips, pins, summary)
            summary['sqlite_sha256'] = digest(db_path)
        publish(stage, recovery, summary)
    return summary


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
