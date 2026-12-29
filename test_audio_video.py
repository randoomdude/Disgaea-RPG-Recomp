"""Synthetic unit tests and installed-snapshot integrity tests for recover_audio_video."""
from __future__ import annotations

from contextlib import closing
import csv
import gzip
import json
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import patch

from asset_index import DEFAULT_CACHE, DEST, OUT
from offline_server.cri_formats import EncryptedHcaError, parse_hca_header
import recover_audio_video as rav
from recover_media_and_ui import load_bundle, publish_atomic_set, readonly
from snapshot import CATALOG, sha


def _build_utf_table(table_name: str, columns: list[tuple[str, str, int]], rows: list[dict]) -> bytes:
    """Build a minimal valid CRIWARE @UTF table for synthetic tests.

    columns: list of (name, kind_name, storage) where kind_name in ('u8','u16','u32','str','data')
    and storage is 5 (per-row).
    """
    kind_map = {
        'u8': (0, '>B', 1),
        'u16': (2, '>H', 2),
        'u32': (4, '>I', 4),
        'str': (10, '>I', 4),
        'data': (11, '>II', 8),
    }
    strings = bytearray()
    str_cache: dict[str, int] = {}

    def intern(s: str) -> int:
        if s not in str_cache:
            str_cache[s] = len(strings)
            strings.extend(s.encode('utf-8') + b'\0')
        return str_cache[s]

    name_off = intern(table_name)
    schema = bytearray()
    row_width = 0
    for col_name, kind_name, storage in columns:
        kind_id, _fmt, size = kind_map[kind_name]
        flags = (storage << 4) | kind_id
        schema.extend(struct.pack('>BI', flags, intern(col_name)))
        if storage == 5:
            row_width += size

    blobs = bytearray()
    row_data = bytearray()
    for row in rows:
        for col_name, kind_name, storage in columns:
            if storage != 5:
                continue
            val = row[col_name]
            _kind_id, fmt, _size = kind_map[kind_name]
            if kind_name == 'str':
                row_data.extend(struct.pack('>I', intern(val)))
            elif kind_name == 'data':
                off = len(blobs)
                blobs.extend(val)
                row_data.extend(struct.pack('>II', off, len(val)))
            else:
                row_data.extend(struct.pack(fmt, val))

    rows_rel = 24 + len(schema)
    strings_rel = rows_rel + len(row_data)
    blobs_rel = strings_rel + len(strings)
    table_size = blobs_rel + len(blobs)
    header = struct.pack(
        '>4sIBBHIIIHHI',
        b'@UTF',
        table_size,
        0,
        1,
        rows_rel,
        strings_rel,
        blobs_rel,
        name_off,
        len(columns),
        row_width,
        len(rows),
    )
    return header + bytes(schema) + bytes(row_data) + bytes(strings) + bytes(blobs)


def _build_hca(channels: int = 2, sample_rate: int = 48000, frames: int = 10, ciph: int = 0) -> bytes:
    """Build a minimal valid HCA header + zero frame payload."""
    frame_size = 16
    packed = (channels << 24) | (sample_rate & 0xFFFFFF)
    fmt = b'fmt\0' + struct.pack('>IIHH', packed, frames, 128, 112)
    comp = b'comp' + struct.pack('>HBBBBBBBBxx', frame_size, 1, 15, 1, 0, 128, 128, 0, 0)
    ciph_chunk = b'ciph' + struct.pack('>H', ciph)
    header_body = fmt + comp + ciph_chunk
    data_offset = 8 + len(header_body)
    header = b'HCA\0' + struct.pack('>HH', 0x0200, data_offset) + header_body
    return header + bytes(frames * frame_size)


def _build_afs2(entries: list[tuple[int, bytes]], alignment: int = 32) -> bytes:
    """Build a valid AFS2 (AWB) archive."""
    count = len(entries)
    ids = b''.join(struct.pack('<H', ident) for ident, _ in entries)
    header_end = 16 + count * 2 + (count + 1) * 4
    cursor = header_end
    offsets = []
    payload = bytearray()
    for _ident, data in entries:
        offsets.append(cursor)
        aligned = cursor + (-cursor % alignment)
        if aligned > cursor:
            payload.extend(bytes(aligned - cursor))
        payload.extend(data)
        cursor = aligned + len(data)
    offsets.append(cursor)
    header = struct.pack('<4sBBHIHH', b'AFS2', 2, 4, 2, count, alignment, 0)
    off_bytes = b''.join(struct.pack('<I', o) for o in offsets)
    return header + ids + off_bytes + bytes(payload)


def _build_usm_chunk(magic: bytes, data_type: int, payload: bytes, chno: int = 0) -> bytes:
    """Build a 32-byte-aligned CRIWARE USM chunk."""
    pad = (-(32 + len(payload))) % 32
    data_size = 24 + len(payload) + pad
    hdr = struct.pack('>4sIBBHBBHII8s', magic, data_size, 0, 24, pad, chno, 0, data_type, 0, 30, bytes(8))
    return hdr + payload + bytes(pad)


class TestSyntheticAudioVideo(unittest.TestCase):
    def test_strip_windows_filename_and_privacy_guard(self):
        self.assertEqual(rav.strip_windows_filename(r'C:\Users\secret_dev\Desktop\op.usm'), 'op.usm')
        self.assertEqual(rav.strip_windows_filename(r'D:\proj\audio\op#00.hca'), 'op#00.hca')
        self.assertEqual(rav.strip_windows_filename('op.ivf'), 'op.ivf')
        for bad_name in ('C:/Users/alice/', r'C:\Users\alice\\', 'C:\\Users\\takeuchi\\', '.'):
            with self.subTest(bad_name=bad_name), self.assertRaises(ValueError):
                rav.strip_windows_filename(bad_name)
        local_user = Path.home().name
        for bad_text in (
            r'C:\Users\dev\op.usm',
            'C:/Users/alice/op.usm',
            r'\\server\share\op.usm',
            '/home/alice/op.usm',
            'path/takeuchi/file',
            f'meta/{local_user}/clip',
        ):
            with self.subTest(bad_text=bad_text), self.assertRaises(ValueError):
                rav.assert_no_private_paths(bad_text, 'test')
        with self.assertRaises(ValueError):
            rav.assert_no_private_paths_obj({'nested': ['C:/Users/alice/x']}, 'acb_name')

    def test_hca_unencrypted_and_encrypted_and_other(self):
        plain = _build_hca(channels=2, sample_rate=48000, frames=10, ciph=0)
        info = rav.inspect_waveform_bytes(1, 32, plain)
        self.assertEqual(info['codec'], 'HCA')
        self.assertEqual(info['encrypted'], 0)
        self.assertEqual(info['ciph'], 0)
        self.assertEqual(info['status'], 'ok')
        self.assertEqual(info['channels'], 2)
        self.assertEqual(info['sample_rate'], 48000)
        self.assertAlmostEqual(info['duration_sec'], (10 * 1024 - 128 - 112) / 48000, places=5)

        enc = _build_hca(channels=1, sample_rate=32000, frames=8, ciph=56)
        with self.assertRaises(EncryptedHcaError):
            parse_hca_header(enc)
        enc_info = rav.inspect_waveform_bytes(2, 64, enc)
        self.assertEqual(enc_info['codec'], 'HCA')
        self.assertEqual(enc_info['encrypted'], 1)
        self.assertEqual(enc_info['ciph'], 56)
        self.assertEqual(enc_info['status'], 'encrypted_hca')
        self.assertEqual(enc_info['channels'], 1)
        self.assertEqual(enc_info['sample_rate'], 32000)

        ogg = rav.inspect_waveform_bytes(3, 96, b'OggS' + bytes(16))
        self.assertEqual(ogg['codec'], 'OGG')
        self.assertEqual(ogg['encrypted'], 0)
        self.assertEqual(ogg['status'], 'non_hca:OGG')

        empty = rav.inspect_waveform_bytes(4, 128, b'')
        self.assertEqual(empty['status'], 'empty')

        # Alternative high-bit-masked HCA tag (all 4 bytes masked differently from C8 C3 C1 00).
        masked = bytes([plain[0] | 0x80, plain[1], plain[2] | 0x80, plain[3] | 0x80]) + plain[4:]
        masked_info = rav.inspect_waveform_bytes(5, 160, masked)
        self.assertEqual(masked_info['codec'], 'HCA')
        self.assertEqual(masked_info['status'], 'ok')

        # Truncated/invalid HCA payload must count as other_waveforms and emit anomaly, not unencrypted_hca.
        invalid_hca = b'HCA\0' + b'\x02\x00\x00\x10'
        inv_info = rav.inspect_waveform_bytes(6, 192, invalid_hca)
        self.assertEqual(inv_info['codec'], 'HCA')
        self.assertTrue(inv_info['status'].startswith('invalid_hca:'))
        emb_awb = _build_afs2([(0, invalid_hca)])
        cue_tbl = _build_utf_table(
            'CueNameTable',
            [('CueName', 'str', 5), ('CueIndex', 'u16', 5)],
            [{'CueName': 'bad_cue', 'CueIndex': 0}],
        )
        wf_tbl = _build_utf_table('WaveformTable', [('EncodeType', 'u8', 5)], [{'EncodeType': 2}])
        acb = _build_utf_table(
            'Header',
            [('Name', 'str', 5), ('Version', 'u32', 5), ('CueNameTable', 'data', 5),
             ('WaveformTable', 'data', 5), ('AwbFile', 'data', 5)],
            [{'Name': 'bad_hca', 'Version': 1, 'CueNameTable': cue_tbl, 'WaveformTable': wf_tbl, 'AwbFile': emb_awb}],
        )
        c = rav._inspect_blob_container('SE/bad_hca.acb', acb)
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript(rav.SCHEMA)
            _, anom, meta = rav._pair_and_insert_sheets(db, 'streaming', [c], 1)
        self.assertEqual(meta['stats'].get('unencrypted_hca', 0), 0)
        self.assertEqual(meta['stats']['other_waveforms'], 1)
        self.assertTrue(any(a[2] == 'invalid_hca' for a in anom))

    def test_duplicate_pair_key_and_multiple_acf_files(self):
        acb1 = _build_utf_table('Header', [('Name', 'str', 5), ('Version', 'u32', 5)], [{'Name': 'one', 'Version': 1}])
        acb2 = _build_utf_table('Header', [('Name', 'str', 5), ('Version', 'u32', 5)], [{'Name': 'two', 'Version': 1}])
        c1 = rav._inspect_blob_container('BGM/dup.acb', acb1)
        c2 = rav._inspect_blob_container('BGM/dup_acb.bytes', acb2)
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript(rav.SCHEMA)
            next_id, anom, meta = rav._pair_and_insert_sheets(db, 'streaming', [c1, c2], 1)
            self.assertEqual(next_id, 3)
            self.assertEqual(meta['stats']['sheets'], 2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM sheets').fetchone()[0], 2)
            self.assertTrue(any(a[2] == 'duplicate_acb_pair_key' for a in anom))

        sub1 = _build_utf_table('Cat1', [('A', 'u8', 5)], [{'A': 1}])
        sub2 = _build_utf_table('Cat2', [('B', 'u8', 5)], [{'B': 2}, {'B': 3}])
        acf_a = _build_utf_table('ACF', [('Name', 'str', 5), ('Version', 'u32', 5), ('Cat', 'data', 5)],
                                 [{'Name': 'a', 'Version': 1, 'Cat': sub1}])
        acf_b = _build_utf_table('ACF', [('Name', 'str', 5), ('Version', 'u32', 5), ('Cat', 'data', 5)],
                                 [{'Name': 'b', 'Version': 1, 'Cat': sub2}])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'a.acf').write_bytes(acf_a)
            (root / 'b.acf').write_bytes(acf_b)
            _, _, acf_rows, meta = rav.scan_streaming_sound_files(root)
        self.assertEqual(meta['acf']['acf_tables'], 2)
        self.assertEqual(meta['acf']['acf_rows'], 3)
        self.assertEqual({r[0] for r in acf_rows}, {'a.acf', 'b.acf'})

    def test_utf_afs2_acb_pairing_and_embedded(self):
        cue_tbl = _build_utf_table(
            'CueNameTable',
            [('CueName', 'str', 5), ('CueIndex', 'u16', 5)],
            [{'CueName': 'se_hit', 'CueIndex': 0}],
        )
        wf_tbl = _build_utf_table(
            'WaveformTable',
            [('EncodeType', 'u8', 5)],
            [{'EncodeType': 2}],
        )
        emb_awb = _build_afs2([(0, _build_hca(channels=1, sample_rate=22050, frames=4, ciph=0))])
        acb = _build_utf_table(
            'Header',
            [
                ('Name', 'str', 5),
                ('Version', 'u32', 5),
                ('CueNameTable', 'data', 5),
                ('WaveformTable', 'data', 5),
                ('AwbFile', 'data', 5),
            ],
            [{'Name': 'se_test', 'Version': 1, 'CueNameTable': cue_tbl, 'WaveformTable': wf_tbl, 'AwbFile': emb_awb}],
        )
        c = rav._inspect_blob_container('SE/se_test.acb', acb)
        self.assertEqual(c['container_kind'], 'acb')
        self.assertEqual(c['acb']['cues'], ['se_hit'])
        self.assertEqual(c['acb']['has_embedded_awb'], 1)

        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript(rav.SCHEMA)
            next_id, anom, meta = rav._pair_and_insert_sheets(db, 'streaming', [c], 1)
            self.assertEqual(next_id, 2)
            self.assertEqual(anom, [])
            self.assertEqual(meta['stats']['sheets'], 1)
            self.assertEqual(meta['stats']['cues'], 1)
            self.assertEqual(meta['stats']['unencrypted_hca'], 1)
            status = db.execute('SELECT status FROM sheets WHERE sheet_id=1').fetchone()[0]
            self.assertEqual(status, 'embedded_awb')

    def test_usm_stream_parser_and_path_stripping(self):
        crid = _build_utf_table(
            'CRIUSF_DIR_STREAM',
            [
                ('fmtver', 'u32', 5),
                ('filename', 'str', 5),
                ('filesize', 'u32', 5),
                ('stmid', 'u32', 5),
                ('chno', 'u16', 5),
                ('minchk', 'u16', 5),
                ('minbuf', 'u32', 5),
                ('avbps', 'u32', 5),
            ],
            [
                {
                    'fmtver': 1,
                    'filename': r'C:\Users\secret_dev\Desktop\op.usm',
                    'filesize': 1024,
                    'stmid': 0,
                    'chno': 65535,
                    'minchk': 1,
                    'minbuf': 100,
                    'avbps': 1000,
                }
            ],
        )
        sfv_hdr = _build_utf_table(
            'VIDEO_HDRINFO',
            [
                ('width', 'u32', 5),
                ('height', 'u32', 5),
                ('mpeg_codec', 'u8', 5),
                ('total_frames', 'u32', 5),
                ('framerate_n', 'u32', 5),
                ('framerate_d', 'u32', 5),
            ],
            [{'width': 1600, 'height': 900, 'mpeg_codec': 9, 'total_frames': 2, 'framerate_n': 30000, 'framerate_d': 1001}],
        )
        sfa_hdr = _build_utf_table(
            'AUDIO_HDRINFO',
            [
                ('audio_codec', 'u8', 5),
                ('sampling_rate', 'u32', 5),
                ('total_samples', 'u32', 5),
                ('num_channels', 'u8', 5),
            ],
            [{'audio_codec': 4, 'sampling_rate': 48000, 'total_samples': 2048, 'num_channels': 2}],
        )
        enc_hca_hdr = _build_hca(channels=2, sample_rate=48000, frames=2, ciph=56)
        sfa_dt3 = _build_utf_table('AUDIO_EX', [('hca_header', 'data', 5)], [{'hca_header': enc_hca_hdr}])
        data = (
            _build_usm_chunk(b'CRID', 1, crid)
            + _build_usm_chunk(b'@SFV', 1, sfv_hdr)
            + _build_usm_chunk(b'@SFA', 1, sfa_hdr)
            + _build_usm_chunk(b'@SFA', 3, sfa_dt3)
            + _build_usm_chunk(b'@SFV', 0, b'V' * 40)
            + _build_usm_chunk(b'@SFA', 0, b'A' * 40)
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'synth.usm'
            p.write_bytes(data)
            usm_row, streams, chunks = rav.parse_usm_stream(p, rel_path='synth.usm')
            self.assertEqual(usm_row['total_chunk_bytes'], len(data))
            self.assertEqual(usm_row['aligned'], 1)
            self.assertEqual(usm_row['chunk_count'], 6)
            self.assertEqual(usm_row['video_width'], 1600)
            self.assertEqual(usm_row['audio_channels'], 2)
            self.assertEqual(usm_row['hca_header_ciph'], 56)
            self.assertEqual(usm_row['hca_header_encrypted'], 1)
            self.assertEqual(streams[0]['filename'], 'op.usm')
            rav.assert_no_private_paths_obj({'row': usm_row, 'streams': streams, 'chunks': chunks}, 'synth')

            with self.assertRaisesRegex(ValueError, 'USM SHA-256 mismatch'):
                rav.parse_usm_stream(p, expected_sha256='0' * 64)

            # Corrupt truncation should raise.
            bad = Path(tmp) / 'bad.usm'
            bad.write_bytes(data[:-10])
            with self.assertRaises(ValueError):
                rav.parse_usm_stream(bad)

    def test_crosswalk_and_placeholder_filtering(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'master.sqlite3'
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute('CREATE TABLE m_stage(bgm TEXT, boss_bgm TEXT)')
                conn.execute('CREATE TABLE m_storytalk(bgm TEXT, se TEXT, voice_name TEXT)')
                conn.executemany(
                    'INSERT INTO m_stage VALUES(?,?)',
                    [('bgm_both', 'bgm_bundle'), ('0', 'none'), ('bgm_missing', 'bgm_stream')],
                )
                conn.executemany(
                    'INSERT INTO m_storytalk VALUES(?,?,?)',
                    [('null', 'se_hit', 'v_one'), ('-1', '1', '')],
                )
                conn.commit()
            rows, summary = rav.build_crosswalk_rows(
                db_path,
                {'bgm_both': ['sounds/bgm/bgm_both'], 'bgm_bundle': ['sounds/bgm/bgm_bundle'], 'v_one': ['sounds/voice/v_one']},
                {'se_hit': [('sounds/se/se_a_0100', 'se_hit')]},
                {'bgm_both': ['BGM/bgm_both'], 'bgm_stream': ['BGM/bgm_stream']},
                {},
            )
            by_name = {(r[0], r[1], r[3]): r[9] for r in rows}
            self.assertEqual(by_name[('m_stage', 'bgm', 'bgm_both')], 'matched_both')
            self.assertEqual(by_name[('m_stage', 'boss_bgm', 'bgm_bundle')], 'matched_bundle')
            self.assertEqual(by_name[('m_stage', 'boss_bgm', 'bgm_stream')], 'matched_streaming')
            self.assertEqual(by_name[('m_stage', 'bgm', 'bgm_missing')], 'missing')
            self.assertEqual(by_name[('m_storytalk', 'se', 'se_hit')], 'matched_bundle')
            self.assertEqual(by_name[('m_storytalk', 'voice_name', 'v_one')], 'matched_bundle')
            self.assertEqual(summary['total_rows'], 6)
            self.assertEqual(summary['matched'], 5)
            self.assertEqual(summary['missing'], 1)

    def test_catalog_digest_path_rejection_and_atomic_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            code_p = tmp / 'code.json'
            cat_p = tmp / 'catalog.txt'
            assets_p = tmp / 'assets.sqlite3'
            raw_cat = b'catalog-bytes'
            good_digest = sha(raw_cat)
            cat_p.write_bytes(raw_cat)
            code_p.write_text(json.dumps({'dmm_catalog': good_digest, 'version': '1'}), encoding='utf-8')
            with closing(sqlite3.connect(assets_p)) as conn:
                conn.execute('CREATE TABLE source(catalog TEXT)')
                conn.execute('INSERT INTO source VALUES(?)', ('bad-digest',))
                conn.commit()
            with self.assertRaises(ValueError):
                rav.verify_pins(code_p, cat_p, assets_p)

            with self.assertRaises(ValueError):
                load_bundle('../outside_bundle', '0' * 64)

            dst_a = tmp / 'a.txt'
            dst_b = tmp / 'b.txt'
            dst_a.write_text('orig-a', encoding='utf-8')
            dst_b.write_text('orig-b', encoding='utf-8')
            src_a = tmp / 'new_a.txt'
            src_b = tmp / 'new_b.txt'
            src_a.write_text('new-a', encoding='utf-8')
            src_b.write_text('new-b', encoding='utf-8')
            real_replace = Path.replace

            def fail_on_b(self, target):
                if self == src_b:
                    raise OSError('simulated publish failure')
                return real_replace(self, target)

            with patch.object(Path, 'replace', fail_on_b):
                with self.assertRaises(OSError):
                    publish_atomic_set([(src_a, dst_a), (src_b, dst_b)])
            self.assertEqual(dst_a.read_text(encoding='utf-8'), 'orig-a')
            self.assertEqual(dst_b.read_text(encoding='utf-8'), 'orig-b')

    def test_build_rejects_missing_catalog_sound_and_mid_scan_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat_payload = gzip.compress(json.dumps({
                'bundles': [
                    {'name': 'masters/character', 'hash': 'h0', 'size': 1},
                    {'name': 'sounds/bgm/missing_in_db', 'hash': 'h1', 'size': 10},
                ]
            }).encode('utf-8'))
            cat_p = root / 'catalog.txt'
            cat_p.write_bytes(cat_payload)
            code_p = root / 'code.json'
            code_p.write_text(json.dumps({'dmm_catalog': sha(cat_payload), 'version': '4.6.4'}))
            assets_p = root / 'assets.sqlite3'
            with closing(sqlite3.connect(assets_p)) as conn:
                conn.executescript("""
                    CREATE TABLE source(catalog TEXT);
                    CREATE TABLE bundles(bundle TEXT, size INTEGER, digest TEXT);
                """)
                conn.execute('INSERT INTO source VALUES(?)', (sha(cat_payload),))
                conn.commit()
            master_p = root / 'master.sqlite3'
            with closing(sqlite3.connect(master_p)) as conn:
                conn.execute('CREATE TABLE m_stage(bgm TEXT, boss_bgm TEXT)')
                conn.execute('CREATE TABLE m_storytalk(bgm TEXT, se TEXT, voice_name TEXT)')
                conn.commit()
            stream_dir = root / 'Sound'
            stream_dir.mkdir()
            usm_p = root / 'op_h.usm'
            usm_p.write_bytes(_build_usm_chunk(b'@SFV', 0, b'V' * 16))
            with self.assertRaisesRegex(ValueError, 'sounds/ bundle sets differ'):
                rav.build(
                    workers=1, code_path=code_p, catalog_path=cat_p, assets_db_path=assets_p,
                    master_db_path=master_p, streaming_sound_root=stream_dir, usm_path=usm_p,
                    out_dir=root / 'out',
                )

            # Matching empty sounds/ set, but mutate USM during crosswalk before publish.
            cat_empty = gzip.compress(json.dumps({
                'bundles': [{'name': 'masters/character', 'hash': 'h0', 'size': 1}]
            }).encode('utf-8'))
            cat_p.write_bytes(cat_empty)
            code_p.write_text(json.dumps({'dmm_catalog': sha(cat_empty), 'version': '4.6.4'}))
            with closing(sqlite3.connect(assets_p)) as conn:
                conn.execute('UPDATE source SET catalog=?', (sha(cat_empty),))
                conn.commit()
            real_cw = rav.build_crosswalk_rows

            def mutate_usm(*args, **kwargs):
                usm_p.write_bytes(_build_usm_chunk(b'@SFV', 0, b'X' * 16))
                return real_cw(*args, **kwargs)

            with patch.object(rav, 'build_crosswalk_rows', side_effect=mutate_usm):
                with self.assertRaisesRegex(ValueError, 'USM file changed during scan'):
                    rav.build(
                        workers=1, code_path=code_p, catalog_path=cat_p, assets_db_path=assets_p,
                        master_db_path=master_p, streaming_sound_root=stream_dir, usm_path=usm_p,
                        out_dir=root / 'out',
                    )
            self.assertFalse((root / 'out/audio_video.sqlite3').exists())


@unittest.skipUnless(
    (DEST / 'audio_video.sqlite3').is_file()
    and (DEST / 'audio_crosswalk.csv').is_file()
    and (DEST / 'audio_video_summary.json').is_file(),
    'Requires installed audio/video recovery',
)
class TestInstalledAudioVideoSnapshot(unittest.TestCase):
    def setUp(self):
        self.db_path = DEST / 'audio_video.sqlite3'
        self.csv_path = DEST / 'audio_crosswalk.csv'
        self.summary_path = DEST / 'audio_video_summary.json'
        self.assertTrue(self.db_path.is_file(), 'audio_video.sqlite3 missing')
        self.assertTrue(self.csv_path.is_file(), 'audio_crosswalk.csv missing')
        self.assertTrue(self.summary_path.is_file(), 'audio_video_summary.json missing')
        self.summary = json.loads(self.summary_path.read_text(encoding='utf-8'))

    def test_quick_check_and_source_pins(self):
        code = json.loads((OUT / 'code.json').read_text(encoding='utf-8'))
        raw_digest = sha((DEFAULT_CACHE / CATALOG).read_bytes())
        with closing(readonly(DEST / 'assets.sqlite3')) as assets:
            assets_cat = assets.execute('SELECT catalog FROM source').fetchall()
        with closing(readonly(self.db_path)) as db:
            self.assertEqual(db.execute('PRAGMA quick_check').fetchall(), [('ok',)])
            self.assertEqual(db.execute('SELECT catalog, version FROM source').fetchall(), [(raw_digest, code['version'])])
        self.assertEqual(code['dmm_catalog'], raw_digest)
        self.assertEqual(assets_cat, [(raw_digest,)])
        self.assertEqual(self.summary['catalog'], raw_digest)
        self.assertEqual(self.summary['version'], code['version'])

    def test_counts_and_errors(self):
        with closing(readonly(DEST / 'assets.sqlite3')) as assets:
            expected_bundles = assets.execute("SELECT COUNT(*) FROM bundles WHERE bundle LIKE 'sounds/%'").fetchone()[0]
        self.assertEqual(self.summary['sound_bundles'], expected_bundles)
        self.assertEqual(self.summary['streaming_sound_files'], 66)
        self.assertEqual(self.summary['errors'], [])
        self.assertEqual(
            self.summary['waveforms'],
            self.summary['unencrypted_hca'] + self.summary['encrypted_hca'] + self.summary['other_waveforms'],
        )
        self.assertEqual(self.summary['usm']['aligned'], 1)
        self.assertEqual(self.summary['usm']['total_chunk_bytes'], self.summary['usm']['size'])
        self.assertEqual(self.summary['usm']['hca_header_ciph'], 0)
        self.assertEqual(self.summary['usm']['hca_header_encrypted'], 0)
        with closing(readonly(self.db_path)) as db:
            for tbl, expected in self.summary['table_counts'].items():
                actual = db.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                self.assertEqual(actual, expected, f'row count mismatch for {tbl}')

    def test_privacy_and_crosswalk_parity(self):
        summary_text = self.summary_path.read_text(encoding='utf-8')
        csv_text = self.csv_path.read_text(encoding='utf-8')
        rav.assert_no_private_paths(summary_text, 'audio_video_summary.json')
        rav.assert_no_private_paths_obj(self.summary, 'audio_video_summary.json')
        rav.assert_no_private_paths(csv_text, 'audio_crosswalk.csv')
        with closing(readonly(self.db_path)) as db:
            tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for tbl in tables:
                for row in db.execute(f'SELECT * FROM "{tbl}"').fetchall():
                    rav.assert_no_private_paths_obj(row, tbl)
            db_rows = db.execute('SELECT COUNT(*) FROM crosswalk').fetchone()[0]
        with self.csv_path.open('r', encoding='utf-8', newline='') as fh:
            reader = list(csv.reader(fh))
        self.assertEqual(tuple(reader[0]), rav.CROSSWALK_HEADER)
        self.assertEqual(len(reader) - 1, db_rows)


if __name__ == '__main__':
    unittest.main()
