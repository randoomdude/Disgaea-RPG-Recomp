"""Exhaustive read-only container and metadata audit for DMM audio and video assets."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from contextlib import closing
import csv
import gc
import hashlib
import json
from pathlib import Path, PureWindowsPath
import os
import re
import sqlite3
import struct
import tempfile
import time

from asset_index import DEFAULT_CACHE, DEST, OUT, ROOT
from offline_server.audio_probe import (
    DEFAULT_DB,
    DEFAULT_STREAMING_SOUND,
    MASTER_AUDIO_COLUMNS,
    PLACEHOLDER_NAMES,
    _logical_name,
    detect_codec,
)
from offline_server.cri_formats import (
    EncryptedHcaError,
    list_cues,
    parse_afs2,
    parse_hca_header,
    parse_utf,
)
from recover_media_and_ui import (
    load_bundle,
    publish_atomic_set,
    readonly,
    verify_catalog,
)
from snapshot import CATALOG, catalog_from, sha


DEFAULT_USM = DEFAULT_STREAMING_SOUND.parent / 'op_h.usm'
OUT_DB = DEST / 'audio_video.sqlite3'
OUT_CSV = DEST / 'audio_crosswalk.csv'
OUT_SUMMARY = DEST / 'audio_video_summary.json'

CROSSWALK_HEADER = (
    'source_table',
    'source_column',
    'label',
    'audio_name',
    'category',
    'in_bundle',
    'in_streaming',
    'matched_sheet',
    'matched_cue',
    'status',
)

_HCA_SIZES = {
    b'comp': 16,
    b'dec\0': 12,
    b'vbr\0': 8,
    b'ath\0': 6,
    b'loop': 16,
    b'ciph': 6,
    b'rva\0': 8,
}
_DRIVE_PATH_RE = re.compile(r'(?:^|[^a-z0-9_])[a-z]:[\\/]', re.I)
_UNC_PATH_RE = re.compile(r'(?:^|[^a-z0-9_])\\\\[^\\/\s]+[\\/]')
_POSIX_PATH_RE = re.compile(r'(?:^|[^a-z0-9_])/(?:home|users|root|var|tmp|etc|opt|mnt)/', re.I)
_STATIC_FORBIDDEN_TOKENS = ('takeuchi', 'google-services-desktop', 'unityservicesprojectconfiguration')
_STREAM_CHUNK_BYTES = 1 << 20
_MAX_USM_HEADER_PAYLOAD = 16 << 20
_BATCH_SIZE = 32

SCHEMA = """
CREATE TABLE source(catalog TEXT NOT NULL, version TEXT NOT NULL);
CREATE TABLE bundles(
    bundle TEXT PRIMARY KEY,
    digest TEXT NOT NULL,
    size INTEGER NOT NULL,
    category TEXT NOT NULL,
    text_asset_count INTEGER NOT NULL,
    asset_name TEXT,
    asset_bytes INTEGER,
    magic TEXT,
    status TEXT NOT NULL
);
CREATE TABLE streaming_files(
    rel_path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    category TEXT NOT NULL,
    magic TEXT,
    status TEXT NOT NULL
);
CREATE TABLE acf_metadata(
    rel_path TEXT NOT NULL,
    table_name TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    column_count INTEGER NOT NULL,
    columns_json TEXT NOT NULL,
    version TEXT,
    acf_name TEXT,
    PRIMARY KEY(rel_path, table_name)
);
CREATE TABLE sheets(
    sheet_id INTEGER PRIMARY KEY,
    source_kind TEXT NOT NULL,
    category TEXT NOT NULL,
    logical_name TEXT NOT NULL,
    acb_path TEXT,
    awb_path TEXT,
    acb_name TEXT,
    acb_version INTEGER,
    has_embedded_awb INTEGER NOT NULL,
    embedded_awb_bytes INTEGER NOT NULL,
    cue_count INTEGER NOT NULL,
    acb_waveform_count INTEGER NOT NULL,
    awb_subsong_count INTEGER NOT NULL,
    awb_bytes INTEGER NOT NULL,
    awb_version INTEGER,
    awb_alignment INTEGER,
    status TEXT NOT NULL
);
CREATE TABLE cues(
    sheet_id INTEGER NOT NULL,
    pos INTEGER NOT NULL,
    cue_name TEXT NOT NULL,
    PRIMARY KEY(sheet_id, pos)
);
CREATE TABLE waveforms(
    sheet_id INTEGER NOT NULL,
    awb_source TEXT NOT NULL,
    awb_id INTEGER NOT NULL,
    awb_offset INTEGER NOT NULL,
    size INTEGER NOT NULL,
    codec TEXT NOT NULL,
    hca_version INTEGER,
    channels INTEGER,
    sample_rate INTEGER,
    frame_count INTEGER,
    duration_sec REAL,
    loop_start_sample INTEGER,
    loop_end_sample INTEGER,
    ciph INTEGER,
    encrypted INTEGER NOT NULL,
    status TEXT NOT NULL,
    PRIMARY KEY(sheet_id, awb_source, awb_id)
);
CREATE TABLE usm_files(
    rel_path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    total_chunk_bytes INTEGER NOT NULL,
    aligned INTEGER NOT NULL,
    chunk_count INTEGER NOT NULL,
    video_width INTEGER,
    video_height INTEGER,
    video_codec INTEGER,
    video_total_frames INTEGER,
    framerate_n INTEGER,
    framerate_d INTEGER,
    video_fps REAL,
    audio_codec INTEGER,
    audio_sample_rate INTEGER,
    audio_channels INTEGER,
    audio_total_samples INTEGER,
    audio_duration_sec REAL,
    hca_header_ciph INTEGER,
    hca_header_encrypted INTEGER,
    status TEXT NOT NULL
);
CREATE TABLE usm_streams(
    rel_path TEXT NOT NULL,
    pos INTEGER NOT NULL,
    filename TEXT NOT NULL,
    filesize INTEGER,
    stmid INTEGER,
    chno INTEGER,
    minchk INTEGER,
    minbuf INTEGER,
    avbps INTEGER,
    fmtver INTEGER,
    PRIMARY KEY(rel_path, pos)
);
CREATE TABLE usm_chunks(
    rel_path TEXT NOT NULL,
    magic TEXT NOT NULL,
    data_type INTEGER NOT NULL,
    chunk_count INTEGER NOT NULL,
    total_bytes INTEGER NOT NULL,
    PRIMARY KEY(rel_path, magic, data_type)
);
CREATE TABLE crosswalk(
    source_table TEXT NOT NULL,
    source_column TEXT NOT NULL,
    label TEXT NOT NULL,
    audio_name TEXT NOT NULL,
    category TEXT NOT NULL,
    in_bundle INTEGER NOT NULL,
    in_streaming INTEGER NOT NULL,
    matched_sheet TEXT,
    matched_cue TEXT,
    status TEXT NOT NULL,
    PRIMARY KEY(source_table, source_column, audio_name)
);
CREATE TABLE anomalies(
    scope TEXT NOT NULL,
    item TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


def _forbidden_token_regexes() -> list[re.Pattern]:
    tokens = set(_STATIC_FORBIDDEN_TOKENS)
    for candidate in (Path.home().name, os.environ.get('USERNAME', ''), os.environ.get('USER', '')):
        tok = candidate.strip().lower()
        if len(tok) >= 3:
            tokens.add(tok)
    return [re.compile(rf'(?:^|[^a-z0-9]){re.escape(tok)}(?:$|[^a-z0-9])', re.I) for tok in sorted(tokens)]


def strip_windows_filename(name: str) -> str:
    """Strip any Windows directory prefix strictly to its basename."""
    if not isinstance(name, str):
        raise ValueError('Filename must be a string')
    if not name:
        return ''
    if name.endswith(('\\', '/')):
        raise ValueError('Directory-only filename not allowed')
    base = PureWindowsPath(name).name
    if not base or base in ('.', '..') or '/' in base or '\\' in base:
        raise ValueError('Invalid stripped filename')
    assert_no_private_paths(base, 'filename')
    return base


def assert_no_private_paths(text: str, label: str) -> None:
    """Fail if any absolute path or forbidden username/config token leaks."""
    if (
        _DRIVE_PATH_RE.search(text)
        or _UNC_PATH_RE.search(text)
        or _POSIX_PATH_RE.search(text)
    ):
        raise ValueError(f'Forbidden path pattern detected in {label}')
    for pat in _forbidden_token_regexes():
        if pat.search(text):
            raise ValueError(f'Forbidden path token detected in {label}')


def assert_no_private_paths_obj(obj, label: str) -> None:
    """Recursively validate all string values inside a structure without double-escaping."""
    if isinstance(obj, str):
        assert_no_private_paths(obj, label)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            assert_no_private_paths_obj(k, label)
            assert_no_private_paths_obj(v, label)
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            assert_no_private_paths_obj(item, label)


def _detect_codec(head: bytes) -> str:
    if len(head) >= 4 and bytes(b & 0x7F for b in head[:4]) == b'HCA\0':
        return 'HCA'
    return detect_codec(head)


def _format_magic(head: bytes) -> str:
    if not head:
        return ''
    if all(32 <= b < 127 for b in head[:4]):
        return head[:4].decode('ascii')
    return head[:4].hex()


def _hca_timing(channels, sample_rate, frame_count, encoder_delay, encoder_padding, loop):
    duration_sec = None
    loop_start = None
    loop_end = None
    if sample_rate and sample_rate > 0 and frame_count is not None:
        total_samples = max(0, frame_count * 1024 - (encoder_delay or 0) - (encoder_padding or 0))
        duration_sec = round(total_samples / sample_rate, 6)
        if loop is not None:
            l_start_f, l_end_f, l_delay, l_pad = loop
            loop_start = max(0, 1024 * l_start_f + l_delay - (encoder_delay or 0))
            loop_end = max(0, 1024 * (l_end_f + 1) - l_pad - (encoder_delay or 0))
    return duration_sec, loop_start, loop_end


def _read_hca_header_only(data: bytes, *, encrypted: int, status: str) -> dict:
    """Read header metadata and declared ciph value without touching or guessing keys."""
    def tag(pos: int) -> bytes:
        return bytes(b & 127 for b in data[pos:pos + 4])

    if len(data) < 24 or tag(0) != b'HCA\0':
        raise ValueError('invalid HCA header')
    version, end = struct.unpack_from('>HH', data, 4)
    if not 24 <= end <= len(data) or tag(8) != b'fmt\0':
        raise ValueError('invalid HCA fmt header')
    packed, frames, delay, padding = struct.unpack_from('>IIHH', data, 12)
    channels, rate = packed >> 24, packed & 0xFFFFFF
    pos = 24
    ciph = 0
    loop = None
    while pos + 4 <= end:
        key = tag(pos)
        if key in (b'pad\0', bytes(4), b'comm'):
            break
        size = _HCA_SIZES.get(key)
        if size is None or pos + size > end:
            break
        if key == b'ciph':
            ciph = struct.unpack_from('>H', data, pos + 4)[0]
        elif key == b'loop':
            loop = struct.unpack_from('>IIHH', data, pos + 4)
        pos += size
    duration_sec, loop_start, loop_end = _hca_timing(channels, rate, frames, delay, padding, loop)
    return {
        'codec': 'HCA',
        'hca_version': version,
        'channels': channels,
        'sample_rate': rate,
        'frame_count': frames,
        'duration_sec': duration_sec,
        'loop_start_sample': loop_start,
        'loop_end_sample': loop_end,
        'ciph': ciph,
        'encrypted': encrypted,
        'size': len(data),
        'status': status,
    }


def _read_encrypted_hca_metadata(data: bytes) -> dict:
    """Backward-compatible wrapper for encrypted HCA header inspection."""
    return _read_hca_header_only(data, encrypted=1, status='encrypted_hca')


def inspect_waveform_bytes(awb_id: int, awb_offset: int, data: bytes) -> dict:
    """Inspect a single waveform payload header cleanly without exporting payload bytes."""
    base = {
        'awb_id': awb_id,
        'awb_offset': awb_offset,
        'size': len(data),
        'codec': 'empty' if not data else _detect_codec(data[:16]),
        'hca_version': None,
        'channels': None,
        'sample_rate': None,
        'frame_count': None,
        'duration_sec': None,
        'loop_start_sample': None,
        'loop_end_sample': None,
        'ciph': None,
        'encrypted': 0,
        'status': 'empty' if not data else 'other',
    }
    if not data:
        return base
    if base['codec'].startswith('HCA'):
        try:
            info = parse_hca_header(data)
        except EncryptedHcaError:
            try:
                enc = _read_encrypted_hca_metadata(data)
                base.update(enc)
            except ValueError as exc:
                base['codec'] = 'HCA'
                base['encrypted'] = 1
                base['status'] = f'encrypted_hca_header_error:{exc}'
            return base
        except ValueError as exc:
            base['status'] = f'invalid_hca:{exc}'
            return base
        loop = (
            (info.loop_start_frame, info.loop_end_frame, info.loop_start_delay, info.loop_end_padding)
            if info.has_loop
            else None
        )
        duration_sec, loop_start, loop_end = _hca_timing(
            info.channels,
            info.sample_rate,
            info.frame_count,
            info.encoder_delay,
            info.encoder_padding,
            loop,
        )
        base.update(
            codec='HCA',
            hca_version=info.version,
            channels=info.channels,
            sample_rate=info.sample_rate,
            frame_count=info.frame_count,
            duration_sec=duration_sec,
            loop_start_sample=loop_start,
            loop_end_sample=loop_end,
            ciph=info.ciph,
            encrypted=0,
            status='ok',
        )
        return base
    if base['codec'] == 'ADX' and len(data) >= 16:
        base['channels'] = data[7]
        base['sample_rate'] = struct.unpack_from('>I', data, 8)[0]
        base['status'] = 'non_hca:ADX'
        return base
    base['status'] = f"non_hca:{base['codec']}"
    return base


def _inspect_afs2_blob(data: bytes) -> dict:
    """Parse an AFS2 archive and inspect all waveform headers (no payload retained)."""
    version, alignment = None, None
    if len(data) >= 14 and data[:4] == b'AFS2':
        version = data[4]
        alignment = struct.unpack_from('<H', data, 12)[0]
    entries = parse_afs2(data)
    waveforms = [
        inspect_waveform_bytes(ident, start, data[start:start + length])
        for ident, start, length in entries
    ]
    return {
        'awb_bytes': len(data),
        'awb_version': version,
        'awb_alignment': alignment,
        'awb_subsong_count': len(entries),
        'waveforms': waveforms,
    }


def _inspect_acb_blob(data: bytes) -> dict:
    """Parse an ACB @UTF table, list cues, and inspect any embedded AWB."""
    rows = parse_utf(data)
    if len(rows) != 1:
        raise ValueError(f'expected 1 ACB root row, got {len(rows)}')
    root = rows[0]
    cues = list_cues(data)
    wf_table = root.get('WaveformTable')
    wf_count = len(wf_table) if isinstance(wf_table, list) else 0
    embedded = root.get('AwbFile')
    has_embedded = isinstance(embedded, bytes) and len(embedded) > 0
    embedded_info = None
    embedded_error = None
    if has_embedded:
        try:
            embedded_info = _inspect_afs2_blob(embedded)
        except ValueError as exc:
            embedded_error = str(exc)
    return {
        'acb_name': root.get('Name') if isinstance(root.get('Name'), str) else None,
        'acb_version': root.get('Version') if isinstance(root.get('Version'), int) else None,
        'cues': cues,
        'acb_waveform_count': wf_count,
        'has_embedded_awb': int(has_embedded),
        'embedded_awb_bytes': len(embedded) if has_embedded else 0,
        'embedded_awb': embedded_info,
        'embedded_error': embedded_error,
    }


def _sound_category(rel_path: str) -> str:
    low = rel_path.lower()
    if low.startswith('sounds/bgm/') or low.startswith('bgm/') or low.startswith('tutorial/sounds/bgm/'):
        return 'bgm'
    if low.startswith('sounds/voice/') or low.startswith('voice/') or low.startswith('tutorial/sounds/voice/'):
        return 'voice'
    if low.startswith('sounds/se/') or low.startswith('se/'):
        return 'se'
    if low.endswith('.acf'):
        return 'acf'
    return 'other'


def _sheet_key(path_str: str) -> tuple[str, str]:
    """Return (pairing_key, logical_name) for an ACB/AWB path."""
    p = PureWindowsPath(path_str.replace('/', '\\'))
    stem = _logical_name(p.name)
    parent = p.parent.as_posix()
    pair_key = f'{parent}/{stem}' if parent and parent != '.' else stem
    return pair_key, stem


def _inspect_blob_container(path_str: str, data: bytes) -> dict:
    """Classify and inspect a raw ACB or AWB container blob."""
    magic = _format_magic(data[:4])
    pair_key, logical_name = _sheet_key(path_str)
    low = path_str.lower()
    is_acb_hint = low.endswith('.acb') or low.endswith('_acb') or low.endswith('_acb.bytes')
    is_awb_hint = low.endswith('.awb') or low.endswith('_awb') or low.endswith('_awb.bytes')
    result = {
        'path': path_str,
        'pair_key': pair_key,
        'logical_name': logical_name,
        'category': _sound_category(path_str),
        'magic': magic,
        'container_kind': 'other',
        'status': 'ok',
        'error': None,
        'acb': None,
        'awb': None,
    }
    try:
        if data.startswith(b'@UTF') and is_acb_hint:
            result['container_kind'] = 'acb'
            result['acb'] = _inspect_acb_blob(data)
            if result['acb']['embedded_error']:
                result['status'] = 'embedded_awb_error'
                result['error'] = result['acb']['embedded_error']
        elif data.startswith(b'AFS2'):
            result['container_kind'] = 'awb'
            result['awb'] = _inspect_afs2_blob(data)
        elif data.startswith(b'@UTF'):
            result['container_kind'] = 'acb'
            result['acb'] = _inspect_acb_blob(data)
            if result['acb']['embedded_error']:
                result['status'] = 'embedded_awb_error'
                result['error'] = result['acb']['embedded_error']
        elif is_awb_hint or is_acb_hint:
            result['status'] = f'unexpected_magic:{magic}'
            result['error'] = f'unexpected magic {magic!r} for {path_str}'
        else:
            result['status'] = f'unclassified:{magic}'
    except ValueError as exc:
        result['status'] = 'parse_error'
        result['error'] = str(exc)
    return result


def _process_bundle(job: tuple[str, str, int]) -> dict:
    """Worker: verify and parse one sounds/ UnityFS bundle, returning metadata only."""
    name, digest, size = job
    category = _sound_category(name)
    anomalies = []
    try:
        env = load_bundle(name, digest)
    except Exception as exc:
        return {
            'bundle_row': (name, digest, size, category, 0, None, None, None, f'load_error:{type(exc).__name__}'),
            'container': None,
            'anomalies': [('bundle', name, 'load_error', str(exc))],
            'error': f'{name}: {exc}',
        }

    text_assets = []
    non_text = 0
    for obj in env.objects:
        if obj.type.name != 'TextAsset':
            if obj.type.name != 'AssetBundle':
                non_text += 1
            continue
        ta = obj.read()
        script = ta.m_Script
        if isinstance(script, str):
            raw = script.encode('utf-8', 'surrogateescape')
        else:
            raw = bytes(script)
        text_assets.append((getattr(ta, 'm_Name', '') or '', raw))

    if non_text:
        anomalies.append(('bundle', name, 'unexpected_objects', f'{non_text} non-AssetBundle/TextAsset objects'))
    if not text_assets:
        return {
            'bundle_row': (name, digest, size, category, 0, None, None, None, 'no_text_asset'),
            'container': None,
            'anomalies': anomalies + [('bundle', name, 'no_text_asset', 'bundle contains zero TextAssets')],
            'error': f'{name}: no TextAsset found',
        }
    if len(text_assets) > 1:
        anomalies.append(('bundle', name, 'multiple_text_assets', f'{len(text_assets)} TextAssets; using first'))

    asset_name, raw = text_assets[0]
    container = _inspect_blob_container(name, raw)
    if container['error']:
        anomalies.append(('bundle', name, container['status'], container['error']))
    return {
        'bundle_row': (name, digest, size, category, len(text_assets), asset_name, len(raw), container['magic'], container['status']),
        'container': container,
        'anomalies': anomalies,
        'error': f"{name}: {container['error']}" if container['status'] == 'parse_error' else None,
    }


def _process_bundle_batch(jobs: list[tuple[str, str, int]]) -> list[dict]:
    results = [_process_bundle(job) for job in jobs]
    gc.collect()
    return results


def parse_acf_metadata(data: bytes, rel_path: str = 'sound.acf') -> tuple[list[tuple], dict]:
    """Parse sound.acf @UTF structure metadata (schema and row counts, no raw payload dumps)."""
    rows = parse_utf(data)
    if len(rows) != 1:
        raise ValueError(f'expected 1 ACF root row, got {len(rows)}')
    root = rows[0]
    version = str(root.get('VersionString', '')).strip() or str(root.get('Version', ''))
    acf_name = str(root.get('Name', ''))
    records = [
        (rel_path, '__root__', 1, len(root), json.dumps(sorted(root.keys()), separators=(',', ':')), version, acf_name),
    ]
    total_nested_rows = 0
    for key in sorted(root.keys()):
        val = root[key]
        if isinstance(val, list):
            cols = sorted(val[0].keys()) if val and isinstance(val[0], dict) else []
            records.append((rel_path, key, len(val), len(cols), json.dumps(cols, separators=(',', ':')), version, acf_name))
            total_nested_rows += len(val)
    return records, {
        'acf_name': acf_name,
        'acf_version': version,
        'acf_tables': len(records) - 1,
        'acf_rows': total_nested_rows,
    }


def _sanitize_utf_value(key: str, value):
    if key == 'filename' and isinstance(value, str):
        return strip_windows_filename(value)
    if isinstance(value, str):
        assert_no_private_paths(value, f'usm.{key}')
    return value


def _hash_file_streaming(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open('rb') as fh:
        while True:
            buf = fh.read(_STREAM_CHUNK_BYTES)
            if not buf:
                break
            hasher.update(buf)
    return hasher.hexdigest()


def _streaming_sound_manifest(streaming_root: Path) -> list[tuple[str, int, str]]:
    if not streaming_root.is_dir():
        raise FileNotFoundError(f'StreamingAssets/Sound directory not found: {streaming_root}')
    resolved_root = streaming_root.resolve()
    manifest = []
    for p in sorted(p for p in streaming_root.rglob('*') if p.is_file()):
        rp = p.resolve()
        if not rp.is_relative_to(resolved_root):
            raise ValueError(f'Unsafe StreamingAssets path: {p}')
        rel = rp.relative_to(resolved_root).as_posix()
        manifest.append((rel, rp.stat().st_size, _hash_file_streaming(rp)))
    return manifest


def parse_usm_stream(
    usm_path: Path,
    rel_path: str = 'op_h.usm',
    *,
    expected_sha256: str | None = None,
) -> tuple[dict, list[dict], list[dict]]:
    """Stream-parse a CRIWARE USM file without loading the entire file into RAM."""
    if not usm_path.is_file():
        raise FileNotFoundError(f'USM file not found: {usm_path}')
    file_size = usm_path.stat().st_size
    hasher = hashlib.sha256()
    chunk_counts: Counter = Counter()
    chunk_bytes: Counter = Counter()
    total_bytes = 0
    aligned = True
    streams: list[dict] = []
    video_info: dict = {}
    audio_info: dict = {}
    hca_info: dict = {'hca_header_ciph': None, 'hca_header_encrypted': None}

    with usm_path.open('rb') as fh:
        while True:
            hdr = fh.read(32)
            if not hdr:
                break
            if len(hdr) < 32:
                raise ValueError(f'Truncated USM chunk header at offset {total_bytes}: {len(hdr)} bytes')
            hasher.update(hdr)
            magic = hdr[:4]
            magic_str = _format_magic(magic)
            data_size = struct.unpack_from('>I', hdr, 4)[0]
            _rsv, data_offset, pad_size, _chno, _rsv2, data_type, _ftime, _frate = struct.unpack_from('>BBHBBHII', hdr, 8)
            dt = data_type & 0x03
            remaining = data_size - 24
            chunk_total = 8 + data_size
            if data_size < 24 or data_offset < 24 or data_offset > data_size:
                raise ValueError(f'Invalid USM chunk offsets at {total_bytes}: size={data_size} off={data_offset}')
            if pad_size > data_size - data_offset:
                raise ValueError(f'Invalid USM pad_size at {total_bytes}: pad={pad_size} size={data_size} off={data_offset}')
            if total_bytes + chunk_total > file_size:
                raise ValueError(f'USM chunk overruns EOF at {total_bytes}: chunk={chunk_total} file={file_size}')
            if chunk_total % 32 != 0:
                aligned = False

            chunk_counts[(magic_str, dt)] += 1
            chunk_bytes[(magic_str, dt)] += chunk_total

            want_decode = magic == b'CRID' or dt == 1 or (dt == 3 and magic == b'@SFA')
            if want_decode and remaining <= _MAX_USM_HEADER_PAYLOAD:
                body = fh.read(remaining)
                if len(body) != remaining:
                    raise ValueError(f'Truncated USM chunk body at {total_bytes}')
                hasher.update(body)
                payload_start = data_offset - 24
                payload_end = remaining - pad_size
                payload = body[payload_start:payload_end]
                if payload.startswith(b'@UTF'):
                    rows = parse_utf(payload)
                    if magic == b'CRID' and dt == 1:
                        for row in rows:
                            clean = {k: _sanitize_utf_value(k, v) for k, v in row.items()}
                            streams.append({
                                'filename': clean.get('filename', ''),
                                'filesize': clean.get('filesize'),
                                'stmid': clean.get('stmid'),
                                'chno': clean.get('chno'),
                                'minchk': clean.get('minchk'),
                                'minbuf': clean.get('minbuf'),
                                'avbps': clean.get('avbps'),
                                'fmtver': clean.get('fmtver'),
                            })
                    elif magic == b'@SFV' and dt == 1 and rows:
                        r = rows[0]
                        fr_n = r.get('framerate_n')
                        fr_d = r.get('framerate_d')
                        fps = round(fr_n / fr_d, 6) if fr_n and fr_d else None
                        video_info = {
                            'video_width': r.get('width'),
                            'video_height': r.get('height'),
                            'video_codec': r.get('mpeg_codec'),
                            'video_total_frames': r.get('total_frames'),
                            'framerate_n': fr_n,
                            'framerate_d': fr_d,
                            'video_fps': fps,
                        }
                    elif magic == b'@SFA' and dt == 1 and rows:
                        r = rows[0]
                        sr = r.get('sampling_rate')
                        ts = r.get('total_samples')
                        dur = round(ts / sr, 6) if sr and ts is not None else None
                        audio_info = {
                            'audio_codec': r.get('audio_codec'),
                            'audio_sample_rate': sr,
                            'audio_channels': r.get('num_channels'),
                            'audio_total_samples': ts,
                            'audio_duration_sec': dur,
                        }
                    elif magic == b'@SFA' and dt == 3 and rows:
                        raw_hca = rows[0].get('hca_header')
                        if isinstance(raw_hca, bytes) and raw_hca:
                            parsed = _read_hca_header_only(raw_hca, encrypted=0, status='header_only')
                            if parsed['ciph']:
                                parsed['encrypted'] = 1
                                parsed['status'] = 'encrypted_hca'
                            hca_info = {
                                'hca_header_ciph': parsed['ciph'],
                                'hca_header_encrypted': parsed['encrypted'],
                            }
            else:
                left = remaining
                while left > 0:
                    buf = fh.read(min(left, _STREAM_CHUNK_BYTES))
                    if not buf:
                        raise ValueError(f'Unexpected EOF while streaming USM chunk at {total_bytes}')
                    hasher.update(buf)
                    left -= len(buf)

            total_bytes += chunk_total

    if total_bytes != file_size:
        raise ValueError(f'USM size mismatch: parsed {total_bytes} bytes, expected {file_size}')
    digest = hasher.hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError(f'USM SHA-256 mismatch: got {digest}, expected {expected_sha256}')

    usm_row = {
        'rel_path': rel_path,
        'size': file_size,
        'sha256': digest,
        'total_chunk_bytes': total_bytes,
        'aligned': int(aligned),
        'chunk_count': sum(chunk_counts.values()),
        'video_width': video_info.get('video_width'),
        'video_height': video_info.get('video_height'),
        'video_codec': video_info.get('video_codec'),
        'video_total_frames': video_info.get('video_total_frames'),
        'framerate_n': video_info.get('framerate_n'),
        'framerate_d': video_info.get('framerate_d'),
        'video_fps': video_info.get('video_fps'),
        'audio_codec': audio_info.get('audio_codec'),
        'audio_sample_rate': audio_info.get('audio_sample_rate'),
        'audio_channels': audio_info.get('audio_channels'),
        'audio_total_samples': audio_info.get('audio_total_samples'),
        'audio_duration_sec': audio_info.get('audio_duration_sec'),
        'hca_header_ciph': hca_info['hca_header_ciph'],
        'hca_header_encrypted': hca_info['hca_header_encrypted'],
        'status': 'ok',
    }
    chunk_rows = [
        {
            'magic': magic_str,
            'data_type': dt,
            'chunk_count': count,
            'total_bytes': chunk_bytes[(magic_str, dt)],
        }
        for (magic_str, dt), count in sorted(chunk_counts.items())
    ]
    return usm_row, streams, chunk_rows


def _pair_and_insert_sheets(
    db: sqlite3.Connection,
    source_kind: str,
    containers: list[dict],
    start_sheet_id: int,
) -> tuple[int, list[tuple], dict]:
    """Pair ACB/AWB containers and insert sheets, cues, and waveforms."""
    groups: dict[str, dict[str, dict]] = defaultdict(dict)
    anomalies = []
    dup_counter = 0
    for c in containers:
        kind = c['container_kind']
        if kind in ('acb', 'awb'):
            key = c['pair_key']
            if kind in groups[key]:
                dup_counter += 1
                existing = groups[key][kind]['path']
                anomalies.append((
                    source_kind,
                    c['path'],
                    f'duplicate_{kind}_pair_key',
                    f'collides with {existing} on {key}',
                ))
                key = f'{key}#dup{dup_counter}'
            groups[key][kind] = c
        else:
            anomalies.append((source_kind, c['path'], 'unpaired_other', c['status']))

    sheet_id = start_sheet_id
    stats = Counter()
    sheet_index: dict[str, list[str]] = defaultdict(list)
    cue_index: dict[str, list[tuple[str, str]]] = defaultdict(list)

    for pair_key in sorted(groups.keys()):
        pair = groups[pair_key]
        acb = pair.get('acb')
        awb = pair.get('awb')
        ref = acb or awb
        acb_info = acb['acb'] if acb and acb['acb'] else None
        awb_info = awb['awb'] if awb and awb['awb'] else None
        embedded_info = acb_info['embedded_awb'] if acb_info else None

        if acb and awb:
            status = 'paired'
        elif acb and embedded_info is not None:
            status = 'embedded_awb'
        elif acb and not awb:
            status = 'acb_only'
            anomalies.append((source_kind, acb['path'], 'acb_without_awb', 'no matching AWB or embedded AwbFile'))
        else:
            status = 'orphan_awb'
            anomalies.append((source_kind, awb['path'], 'orphan_awb', 'AWB without matching ACB'))

        cues = acb_info['cues'] if acb_info else []
        wf_count = acb_info['acb_waveform_count'] if acb_info else 0
        has_emb = acb_info['has_embedded_awb'] if acb_info else 0
        emb_bytes = acb_info['embedded_awb_bytes'] if acb_info else 0
        active_awb = awb_info or embedded_info

        db.execute(
            'INSERT INTO sheets VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (
                sheet_id,
                source_kind,
                ref['category'],
                ref['logical_name'],
                acb['path'] if acb else None,
                awb['path'] if awb else None,
                acb_info['acb_name'] if acb_info else None,
                acb_info['acb_version'] if acb_info else None,
                has_emb,
                emb_bytes,
                len(cues),
                wf_count,
                active_awb['awb_subsong_count'] if active_awb else 0,
                active_awb['awb_bytes'] if active_awb else 0,
                active_awb['awb_version'] if active_awb else None,
                active_awb['awb_alignment'] if active_awb else None,
                status,
            ),
        )
        stats['sheets'] += 1
        stats[f'sheet_status:{status}'] += 1
        sheet_index[ref['logical_name']].append(pair_key.split('#dup', 1)[0])

        if cues:
            db.executemany(
                'INSERT INTO cues VALUES(?,?,?)',
                [(sheet_id, idx, cname) for idx, cname in enumerate(cues)],
            )
            stats['cues'] += len(cues)
            for cname in cues:
                cue_index[cname].append((pair_key, cname))

        wf_rows = []
        if embedded_info is not None:
            for wf in embedded_info['waveforms']:
                wf_rows.append((
                    sheet_id,
                    'embedded',
                    wf['awb_id'],
                    wf['awb_offset'],
                    wf['size'],
                    wf['codec'],
                    wf['hca_version'],
                    wf['channels'],
                    wf['sample_rate'],
                    wf['frame_count'],
                    wf['duration_sec'],
                    wf['loop_start_sample'],
                    wf['loop_end_sample'],
                    wf['ciph'],
                    wf['encrypted'],
                    wf['status'],
                ))
        if awb_info is not None:
            for wf in awb_info['waveforms']:
                wf_rows.append((
                    sheet_id,
                    'external',
                    wf['awb_id'],
                    wf['awb_offset'],
                    wf['size'],
                    wf['codec'],
                    wf['hca_version'],
                    wf['channels'],
                    wf['sample_rate'],
                    wf['frame_count'],
                    wf['duration_sec'],
                    wf['loop_start_sample'],
                    wf['loop_end_sample'],
                    wf['ciph'],
                    wf['encrypted'],
                    wf['status'],
                ))
        if wf_rows:
            db.executemany(
                'INSERT INTO waveforms VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                wf_rows,
            )
            stats['waveforms'] += len(wf_rows)
            for wf_r in wf_rows:
                codec = wf_r[5]
                encrypted = wf_r[14]
                wf_status = wf_r[15]
                if codec == 'HCA' and encrypted:
                    stats['encrypted_hca'] += 1
                elif codec == 'HCA' and wf_status == 'ok':
                    stats['unencrypted_hca'] += 1
                else:
                    stats['other_waveforms'] += 1
                    if wf_status.startswith('invalid_hca:'):
                        anomalies.append((source_kind, ref['path'], 'invalid_hca', wf_status))

        sheet_id += 1

    return sheet_id, anomalies, {
        'stats': dict(stats),
        'sheet_index': dict(sheet_index),
        'cue_index': dict(cue_index),
    }


def _category_from_label(label: str) -> str:
    low = label.lower()
    if 'bgm' in low:
        return 'bgm'
    if 'se' in low:
        return 'se'
    if 'voice' in low:
        return 'voice'
    return 'other'


def build_crosswalk_rows(
    master_db_path: Path,
    bundle_sheet_index: dict[str, list[str]],
    bundle_cue_index: dict[str, list[tuple[str, str]]],
    streaming_sheet_index: dict[str, list[str]],
    streaming_cue_index: dict[str, list[tuple[str, str]]],
) -> tuple[list[tuple], dict]:
    """Cross-walk distinct non-placeholder master DB audio names against indexed assets."""
    rows = []
    by_source = {}
    by_category: dict[str, Counter] = defaultdict(Counter)
    with closing(readonly(master_db_path)) as conn:
        for table, column, label in MASTER_AUDIO_COLUMNS:
            raw_vals = conn.execute(
                f'SELECT DISTINCT "{column}" FROM "{table}" '
                f'WHERE "{column}" IS NOT NULL AND TRIM(CAST("{column}" AS TEXT)) != \'\''
            ).fetchall()
            cleaned = sorted({str(r[0]).strip() for r in raw_vals})
            names = [n for n in cleaned if n.lower() not in PLACEHOLDER_NAMES]
            cat = _category_from_label(label)
            src_counts = Counter()
            for name in names:
                b_sheets = bundle_sheet_index.get(name)
                b_cues = bundle_cue_index.get(name)
                s_sheets = streaming_sheet_index.get(name)
                s_cues = streaming_cue_index.get(name)
                in_bundle = int(bool(b_sheets or b_cues))
                in_streaming = int(bool(s_sheets or s_cues))
                matched_sheet = ''
                matched_cue = ''
                if b_sheets:
                    matched_sheet = b_sheets[0]
                elif b_cues:
                    matched_sheet, matched_cue = b_cues[0]
                elif s_sheets:
                    matched_sheet = s_sheets[0]
                elif s_cues:
                    matched_sheet, matched_cue = s_cues[0]
                if in_bundle and in_streaming:
                    status = 'matched_both'
                elif in_bundle:
                    status = 'matched_bundle'
                elif in_streaming:
                    status = 'matched_streaming'
                else:
                    status = 'missing'
                rows.append((table, column, label, name, cat, in_bundle, in_streaming, matched_sheet, matched_cue, status))
                src_counts[status] += 1
                by_category[cat][status] += 1
            by_source[f'{table}.{column}'] = {
                'label': label,
                'category': cat,
                'distinct': len(names),
                'matched': len(names) - src_counts['missing'],
                'missing': src_counts['missing'],
                'matched_both': src_counts['matched_both'],
                'matched_bundle': src_counts['matched_bundle'],
                'matched_streaming': src_counts['matched_streaming'],
            }
    summary = {
        'total_rows': len(rows),
        'matched': sum(1 for r in rows if r[9] != 'missing'),
        'missing': sum(1 for r in rows if r[9] == 'missing'),
        'by_source': by_source,
        'by_category': {
            cat: {
                'distinct': sum(cnt.values()),
                'matched': sum(v for k, v in cnt.items() if k != 'missing'),
                'missing': cnt['missing'],
            }
            for cat, cnt in sorted(by_category.items())
        },
        'm_museum_omitted': 'm_museum holds mini-game prefab paths (cat 1), empty strings (cat 2), and numeric illustration IDs (cat 3); no audio identifiers',
    }
    return rows, summary


def scan_streaming_sound_files(streaming_root: Path) -> tuple[list[tuple], list[dict], list[tuple], dict]:
    """Read and inspect all files under StreamingAssets/Sound/ strictly read-only."""
    if not streaming_root.is_dir():
        raise FileNotFoundError(f'StreamingAssets/Sound directory not found: {streaming_root}')
    resolved_root = streaming_root.resolve()
    file_rows = []
    containers = []
    acf_rows = []
    acf_summary = {'acf_tables': 0, 'acf_rows': 0}
    anomalies = []
    paths = sorted(p for p in streaming_root.rglob('*') if p.is_file())
    for p in paths:
        rp = p.resolve()
        if not rp.is_relative_to(resolved_root):
            raise ValueError(f'Unsafe StreamingAssets path: {p}')
        rel = rp.relative_to(resolved_root).as_posix()
        data = rp.read_bytes()
        digest = sha(data)
        magic = _format_magic(data[:4])
        cat = _sound_category(rel)
        if rel.lower().endswith('.acf'):
            rows_i, info_i = parse_acf_metadata(data, rel_path=rel)
            acf_rows.extend(rows_i)
            acf_summary['acf_tables'] += info_i['acf_tables']
            acf_summary['acf_rows'] += info_i['acf_rows']
            file_rows.append((rel, len(data), digest, cat, magic, 'ok'))
        else:
            c = _inspect_blob_container(rel, data)
            containers.append(c)
            file_rows.append((rel, len(data), digest, cat, magic, c['status']))
            if c['error']:
                anomalies.append(('streaming', rel, c['status'], c['error']))
    return file_rows, containers, acf_rows, {'acf': acf_summary, 'anomalies': anomalies}


def verify_pins(code_path: Path, catalog_path: Path, assets_db_path: Path) -> tuple[str, dict, bytes]:
    code = json.loads(code_path.read_text(encoding='utf-8'))
    raw = catalog_path.read_bytes()
    with closing(readonly(assets_db_path)) as index:
        digest = verify_catalog(raw, code, index)
    return digest, code, raw


def build(
    workers: int = 5,
    *,
    code_path: Path | None = None,
    catalog_path: Path | None = None,
    assets_db_path: Path | None = None,
    master_db_path: Path | None = None,
    streaming_sound_root: Path | None = None,
    usm_path: Path | None = None,
    out_dir: Path | None = None,
    expected_usm_sha256: str | None = None,
) -> dict:
    start = time.monotonic()
    code_path = code_path or (OUT / 'code.json')
    catalog_path = catalog_path or (DEFAULT_CACHE / CATALOG)
    assets_db_path = assets_db_path or (DEST / 'assets.sqlite3')
    master_db_path = master_db_path or DEFAULT_DB
    streaming_sound_root = streaming_sound_root or DEFAULT_STREAMING_SOUND
    usm_path = usm_path or DEFAULT_USM
    out_dir = out_dir or DEST
    out_dir.mkdir(parents=True, exist_ok=True)

    digest, code, raw_catalog = verify_pins(code_path, catalog_path, assets_db_path)
    catalog = catalog_from(raw_catalog)

    with closing(readonly(assets_db_path)) as index:
        jobs = []
        for bundle, size, bdigest in index.execute(
            "SELECT bundle, size, digest FROM bundles WHERE bundle LIKE 'sounds/%' ORDER BY bundle"
        ):
            if bundle not in catalog or catalog[bundle]['size'] != size:
                raise ValueError(f'Catalog size or name mismatch: {bundle}')
            jobs.append((bundle, bdigest, size))
        expected_sounds = {name for name in catalog if name.startswith('sounds/')}
        if {b for b, _, _ in jobs} != expected_sounds:
            raise ValueError('Catalog and assets.sqlite3 sounds/ bundle sets differ')

    print(
        f'Catalog verified. Scanning {len(jobs)} sounds/ bundles with {workers} workers, '
        f'StreamingAssets/Sound, and op_h.usm.',
        flush=True,
    )

    bundle_rows = []
    bundle_containers = []
    anomalies = []
    errors = []

    batches = [jobs[i:i + _BATCH_SIZE] for i in range(0, len(jobs), _BATCH_SIZE)]
    max_in_flight = max(1, workers * 2)
    done = 0
    if workers <= 1:
        for b in batches:
            for res in _process_bundle_batch(b):
                bundle_rows.append(res['bundle_row'])
                if res['container'] is not None:
                    bundle_containers.append(res['container'])
                anomalies.extend(res['anomalies'])
                if res['error']:
                    errors.append(res['error'])
                done += 1
            if done % 640 == 0 or done == len(jobs):
                print(f'bundles {done}/{len(jobs)}', flush=True)
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            batch_iter = iter(batches)
            in_flight = set()
            for _ in range(max_in_flight):
                try:
                    in_flight.add(pool.submit(_process_bundle_batch, next(batch_iter)))
                except StopIteration:
                    break
            while in_flight:
                finished, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                for fut in finished:
                    for res in fut.result():
                        bundle_rows.append(res['bundle_row'])
                        if res['container'] is not None:
                            bundle_containers.append(res['container'])
                        anomalies.extend(res['anomalies'])
                        if res['error']:
                            errors.append(res['error'])
                        done += 1
                    try:
                        in_flight.add(pool.submit(_process_bundle_batch, next(batch_iter)))
                    except StopIteration:
                        pass
                if done % 640 == 0 or done == len(jobs):
                    print(f'bundles {done}/{len(jobs)}', flush=True)
    gc.collect()

    stream_rows, stream_containers, acf_rows, stream_meta = scan_streaming_sound_files(streaming_sound_root)
    streaming_manifest = [(r[0], r[1], r[2]) for r in stream_rows]
    streaming_manifest_sha256 = sha(json.dumps(streaming_manifest, separators=(',', ':')).encode('utf-8'))
    anomalies.extend(stream_meta['anomalies'])
    usm_row, usm_streams, usm_chunks = parse_usm_stream(
        usm_path,
        rel_path=usm_path.name,
        expected_sha256=expected_usm_sha256,
    )

    with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
        tmp = Path(tmp)
        tmp_db = tmp / 'audio_video.sqlite3'
        tmp_csv = tmp / 'audio_crosswalk.csv'
        tmp_summary = tmp / 'audio_video_summary.json'

        with closing(sqlite3.connect(tmp_db)) as db:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO source VALUES(?,?)', (digest, code['version']))
            db.executemany('INSERT INTO bundles VALUES(?,?,?,?,?,?,?,?,?)', bundle_rows)
            db.executemany('INSERT INTO streaming_files VALUES(?,?,?,?,?,?)', stream_rows)
            if acf_rows:
                db.executemany('INSERT INTO acf_metadata VALUES(?,?,?,?,?,?,?)', acf_rows)

            next_id, b_anom, b_meta = _pair_and_insert_sheets(db, 'bundle', bundle_containers, 1)
            anomalies.extend(b_anom)
            _next_id, s_anom, s_meta = _pair_and_insert_sheets(db, 'streaming', stream_containers, next_id)
            anomalies.extend(s_anom)

            db.execute(
                'INSERT INTO usm_files VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                tuple(usm_row[k] for k in (
                    'rel_path', 'size', 'sha256', 'total_chunk_bytes', 'aligned', 'chunk_count',
                    'video_width', 'video_height', 'video_codec', 'video_total_frames',
                    'framerate_n', 'framerate_d', 'video_fps', 'audio_codec',
                    'audio_sample_rate', 'audio_channels', 'audio_total_samples',
                    'audio_duration_sec', 'hca_header_ciph', 'hca_header_encrypted', 'status',
                )),
            )
            db.executemany(
                'INSERT INTO usm_streams VALUES(?,?,?,?,?,?,?,?,?,?)',
                [
                    (
                        usm_row['rel_path'], idx, st['filename'], st['filesize'], st['stmid'],
                        st['chno'], st['minchk'], st['minbuf'], st['avbps'], st['fmtver'],
                    )
                    for idx, st in enumerate(usm_streams)
                ],
            )
            db.executemany(
                'INSERT INTO usm_chunks VALUES(?,?,?,?,?)',
                [
                    (usm_row['rel_path'], ch['magic'], ch['data_type'], ch['chunk_count'], ch['total_bytes'])
                    for ch in usm_chunks
                ],
            )

            cw_rows, cw_summary = build_crosswalk_rows(
                master_db_path,
                b_meta['sheet_index'],
                b_meta['cue_index'],
                s_meta['sheet_index'],
                s_meta['cue_index'],
            )
            if cw_rows:
                db.executemany('INSERT INTO crosswalk VALUES(?,?,?,?,?,?,?,?,?,?)', cw_rows)
            if anomalies:
                db.executemany('INSERT INTO anomalies VALUES(?,?,?,?)', anomalies)

            tables = [
                r[0]
                for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                ).fetchall()
            ]
            table_counts = {
                t: db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                for t in tables
            }

            # Verify zero private paths or forbidden tokens leaked into any table.
            for tbl in tables:
                for row in db.execute(f'SELECT * FROM "{tbl}"').fetchall():
                    assert_no_private_paths_obj(row, tbl)

            db.commit()

        assert_no_private_paths_obj(cw_rows, 'audio_crosswalk.csv')
        with tmp_csv.open('w', encoding='utf-8', newline='') as fh:
            writer = csv.writer(fh)
            writer.writerow(CROSSWALK_HEADER)
            writer.writerows(cw_rows)
        assert_no_private_paths(tmp_csv.read_text(encoding='utf-8'), 'audio_crosswalk.csv')

        bs = b_meta['stats']
        ss = s_meta['stats']
        summary = {
            'catalog': digest,
            'version': code['version'],
            'sound_bundles': len(bundle_rows),
            'streaming_sound_files': len(stream_rows),
            'streaming_manifest_sha256': streaming_manifest_sha256,
            'acf_tables': stream_meta['acf']['acf_tables'],
            'acf_rows': stream_meta['acf']['acf_rows'],
            'sheets': bs.get('sheets', 0) + ss.get('sheets', 0),
            'bundle_sheets': bs.get('sheets', 0),
            'streaming_sheets': ss.get('sheets', 0),
            'cues': bs.get('cues', 0) + ss.get('cues', 0),
            'waveforms': bs.get('waveforms', 0) + ss.get('waveforms', 0),
            'unencrypted_hca': bs.get('unencrypted_hca', 0) + ss.get('unencrypted_hca', 0),
            'encrypted_hca': bs.get('encrypted_hca', 0) + ss.get('encrypted_hca', 0),
            'other_waveforms': bs.get('other_waveforms', 0) + ss.get('other_waveforms', 0),
            'usm': {
                **usm_row,
                'streams': usm_streams,
                'chunks': usm_chunks,
            },
            'crosswalk': cw_summary,
            'table_counts': table_counts,
            'anomalies': len(anomalies),
            'errors': errors,
            'elapsed_seconds': round(time.monotonic() - start, 2),
        }
        if summary['waveforms'] != (
            summary['unencrypted_hca'] + summary['encrypted_hca'] + summary['other_waveforms']
        ):
            raise ValueError('Waveform category counts do not sum to total waveforms')
        assert_no_private_paths_obj(summary, 'audio_video_summary.json')
        report = json.dumps(summary, indent=2, sort_keys=True)
        assert_no_private_paths(report, 'audio_video_summary.json')
        tmp_summary.write_text(report + '\n', encoding='utf-8')

        # Re-verify catalog, StreamingAssets, and USM pins immediately before atomic publish.
        post_digest, post_code, post_raw = verify_pins(code_path, catalog_path, assets_db_path)
        if post_digest != digest or post_code != code or post_raw != raw_catalog:
            raise ValueError('Catalog or code metadata changed during scan')
        if _streaming_sound_manifest(streaming_sound_root) != streaming_manifest:
            raise ValueError('StreamingAssets/Sound changed during scan')
        if (usm_path.stat().st_size, _hash_file_streaming(usm_path)) != (usm_row['size'], usm_row['sha256']):
            raise ValueError('USM file changed during scan')

        publish_atomic_set([
            (tmp_db, out_dir / 'audio_video.sqlite3'),
            (tmp_csv, out_dir / 'audio_crosswalk.csv'),
            (tmp_summary, out_dir / 'audio_video_summary.json'),
        ])

    print(report)
    print(f'Finished in {summary["elapsed_seconds"]:.1f} seconds')
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers', type=int, default=5)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error('--workers must be positive')
    build(args.workers)
