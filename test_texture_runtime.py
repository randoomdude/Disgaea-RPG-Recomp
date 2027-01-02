"""Unit and live-parity tests for the clean-room C# UnityFS + Texture2D codec runtime."""
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import recover_texture_runtime as rt


RECOVERY = rt.OUT / 'recovery'
TARGET = RECOVERY / 'texture_runtime'
DLL = TARGET / rt.DLL


def crn_crc16(buf):
    crc = 0xFFFF
    for b in buf:
        crc = ((crc >> 8) | (crc << 8)) & 0xFFFF
        crc ^= b
        crc ^= (crc & 0xFF) >> 4
        crc ^= (crc << 12) & 0xFFFF
        crc ^= ((crc & 0xFF) << 5) & 0xFFFF
    return (~crc) & 0xFFFF


def make_crunch(width=4, height=4, payload=b'\x11\x22\x33\x44\x55\x66\x77\x88',
                sig=0x4878, crn_fmt=2, levels=1, faces=1):
    hdr_size = 62
    data_size = hdr_size + len(payload)
    data_crc = crn_crc16(payload)
    tail = struct.pack('>IHHHBBB', data_size, data_crc, width, height, levels, faces, crn_fmt)
    tail = tail.ljust(hdr_size - 6, b'\0')
    hdr_crc = crn_crc16(tail)
    return struct.pack('>HHH', sig, hdr_size, hdr_crc) + tail + payload


def run_test_codec(dll, mode, width, height, fmt, payload):
    stdin = struct.pack('<Biii', mode, width, height, fmt) + payload
    proc = subprocess.run(
        ['dotnet', str(dll), '--test-codec'],
        input=stdin, capture_output=True, env={**os.environ, **rt.ENV})
    return proc


class PrivacyAndImportTests(unittest.TestCase):
    def test_clean_import_unitypy_and_metadata_extract_free(self):
        subprocess.run(
            [sys.executable, '-B', '-c',
             "import sys, recover_texture_runtime; "
             "mods = {n.split('.')[0] for n in sys.modules}; "
             "assert 'UnityPy' not in mods and 'metadata_extract' not in mods"],
            check=True)

    def test_privacy_filters(self):
        for text in (r'C:\test\file', r'\\host\share\file', '/workspace/file',
                     '/Library/file', '//host/share', 'file:///foo', 'xALICEy',
                     'token', 'AppGuard', 'Unagi.Payment', 'Org.BouncyCastle',
                     'key', 'crypt', 'sign', 'cert', 'license'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                rt.validate_text(text, {'Alice'})
        rt.validate_text('images/4_dimension/04bg', {'Alice'})
        rt.validate_json({'dll_sha256': '0123abcd', 'rgba_digest': 'deadbeef'}, set())
        with self.assertRaises(ValueError):
            rt.validate_json({'dll_sha256': 'secret'}, set())

    def test_dll_username_scan(self):
        for encoding in ('utf-8', 'utf-16le'):
            for value in ('xALICEy', '/AB/foo', r'\x\Ab\file'):
                with self.subTest(value=value, encoding=encoding), self.assertRaises(ValueError):
                    rt.validate_dll(value.encode(encoding), {'Alice', 'ab'})
            rt.validate_dll('TextureCodec_ab'.encode(encoding), {'ab'})

    def test_publish_rejects_stray_manifest_and_rolls_back(self):
        with TemporaryDirectory() as tmp:
            recovery = Path(tmp)
            stage = recovery / 'stage'
            stage.mkdir()
            target = recovery / 'texture_runtime'
            target.mkdir()
            for name in rt.ARTIFACTS:
                (stage / name).write_bytes(b'{}')
                if name != rt.CONFIG:
                    (target / name).write_bytes(b'old')
            (recovery / rt.SUMMARY).write_bytes(b'original')
            summary = dict(dll_sha256=rt.digest(stage / rt.DLL))
            manifest = stage / rt.MANIFEST
            manifest.touch()
            with self.assertRaisesRegex(ValueError, 'manifest cleanup'):
                rt.publish(stage, recovery, summary)
            manifest.unlink()

            orig_replace = Path.replace

            def failing_replace(src, dest):
                if src == stage / rt.SUMMARY:
                    raise OSError('injected failure')
                return orig_replace(src, dest)

            with patch.object(Path, 'replace', failing_replace), self.assertRaisesRegex(OSError, 'injected'):
                rt.publish(stage, recovery, summary)
            self.assertEqual((recovery / rt.SUMMARY).read_bytes(), b'original')
            self.assertEqual((target / rt.DLL).read_bytes(), b'old')


@unittest.skipUnless(shutil.which('dotnet'), 'Requires .NET SDK')
class SyntheticCodecTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.dll = rt.compile_runtime(cls.root)

    def test_build_reproducible(self):
        with TemporaryDirectory() as other:
            second = rt.compile_runtime(Path(other))
            self.assertEqual(self.dll.read_bytes(), second.read_bytes())

    def test_alpha8_rgb24_rgba32_non_mult_of_4(self):
        w, h = 5, 3
        a8 = bytes(range(w * h))
        proc = run_test_codec(self.dll, 0, w, h, 1, a8)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        expected = b''.join(bytes((255, 255, 255, a)) for a in a8)
        self.assertEqual(base64.b64decode(res['rgba_b64']), expected)
        self.assertEqual(res['rgba_digest'], sha256(expected).hexdigest())

        rgb = bytes((i * 7) & 255 for i in range(w * h * 3))
        proc = run_test_codec(self.dll, 0, w, h, 3, rgb)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        expected = b''.join(rgb[i:i + 3] + b'\xff' for i in range(0, len(rgb), 3))
        self.assertEqual(base64.b64decode(res['rgba_b64']), expected)

        rgba = bytes((i * 11) & 255 for i in range(w * h * 4))
        proc = run_test_codec(self.dll, 0, w, h, 4, rgba)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual(base64.b64decode(res['rgba_b64']), rgba)

    def test_dxt1_both_modes_and_non_mult_of_4_clip(self):
        # 5x3 -> 2x1 blocks (16 bytes).
        # Block 0: c0=0xF800 (red 255,0,0) > c1=0x001F (blue 0,0,255), codes 0,1,2,3 on row 0
        # Block 1: c0=0x001F <= c1=0xF800, code 2 = midpoint, code 3 = transparent black (0,0,0,0)
        b0 = struct.pack('<HHI', 0xF800, 0x001F, 0x000000E4)  # row0: 0,1,2,3
        b1 = struct.pack('<HHI', 0x001F, 0xF800, 0x000000E4)  # row0 px0: code 0 (blue), row1 px0: code 0
        b1_trans = struct.pack('<HHI', 0x001F, 0xF800, 0x00000003)  # px0 = code 3 (transparent)
        proc = run_test_codec(self.dll, 0, 5, 3, 10, b0 + b1_trans)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rgba = base64.b64decode(json.loads(proc.stdout)['rgba_b64'])
        self.assertEqual(len(rgba), 5 * 3 * 4)
        px = lambda x, y: tuple(rgba[(y * 5 + x) * 4:(y * 5 + x) * 4 + 4])
        self.assertEqual(px(0, 0), (255, 0, 0, 255))
        self.assertEqual(px(1, 0), (0, 0, 255, 255))
        self.assertEqual(px(2, 0), (170, 0, 85, 255))
        self.assertEqual(px(3, 0), (85, 0, 170, 255))
        self.assertEqual(px(4, 0), (0, 0, 0, 0))  # clipped x=4, code 3 transparent
        # Also test midpoint in c0 <= c1 mode
        b1_mid = struct.pack('<HHI', 0x001F, 0xF800, 0x00000002)
        proc2 = run_test_codec(self.dll, 0, 5, 3, 10, b0 + b1_mid)
        rgba2 = base64.b64decode(json.loads(proc2.stdout)['rgba_b64'])
        self.assertEqual(tuple(rgba2[16:20]), (127, 0, 127, 255))

    def test_dxt5_both_alpha_modes_and_non_mult_of_4_clip(self):
        # 5x3 -> 2x1 blocks (32 bytes).
        # Block 0: a0=210 > a1=70 (8-level alpha: 210, 70, 190, 170, 150, 130, 110, 90)
        # abits: px0=0, px1=1, px2=2, px3=3
        abits0 = (0) | (1 << 3) | (2 << 6) | (3 << 9)
        b0 = bytes([210, 70]) + abits0.to_bytes(6, 'little') + struct.pack('<HHI', 0xF800, 0x001F, 0x000000E4)
        # Block 1: a0=50 <= a1=100 (6-level + 0 + 255), px0=6 (alpha 0), row1 px0 (pi=4)=7 (alpha 255)
        abits1 = (6) | (7 << 12)
        b1 = bytes([50, 100]) + abits1.to_bytes(6, 'little') + struct.pack('<HHI', 0x001F, 0xF800, 0x00000000)
        proc = run_test_codec(self.dll, 0, 5, 3, 12, b0 + b1)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rgba = base64.b64decode(json.loads(proc.stdout)['rgba_b64'])
        self.assertEqual(len(rgba), 5 * 3 * 4)
        px = lambda x, y: tuple(rgba[(y * 5 + x) * 4:(y * 5 + x) * 4 + 4])
        self.assertEqual(px(0, 0), (255, 0, 0, 210))
        self.assertEqual(px(1, 0), (0, 0, 255, 70))
        self.assertEqual(px(2, 0), (170, 0, 85, 190))
        self.assertEqual(px(3, 0), (85, 0, 170, 170))
        self.assertEqual(px(4, 0), (0, 0, 255, 0))
        self.assertEqual(px(4, 1), (0, 0, 255, 255))

    def test_crunch_valid_and_tampered(self):
        good = make_crunch(16, 8)
        proc = run_test_codec(self.dll, 1, 16, 8, 29, good)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertTrue(res['header_crc_ok'])
        self.assertTrue(res['data_crc_ok'])

        # Tamper header byte (inside [6..hdr_size], not changing size/dims/fmt)
        bad_hdr = bytearray(good)
        bad_hdr[30] ^= 0xFF
        proc = run_test_codec(self.dll, 1, 16, 8, 29, bytes(bad_hdr))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertFalse(res['header_crc_ok'])
        self.assertTrue(res['data_crc_ok'])

        # Tamper payload byte
        bad_data = bytearray(good)
        bad_data[-1] ^= 0xFF
        proc = run_test_codec(self.dll, 1, 16, 8, 29, bytes(bad_data))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertTrue(res['header_crc_ok'])
        self.assertFalse(res['data_crc_ok'])

        # Structural rejection (bad sig / wrong dims / wrong crn_fmt)
        for bad in (make_crunch(16, 8, sig=0x1234), make_crunch(32, 8), make_crunch(16, 8, crn_fmt=1)):
            proc = run_test_codec(self.dll, 1, 16, 8, 29, bad)
            self.assertNotEqual(proc.returncode, 0)


@unittest.skipUnless(
    DLL.is_file() and (RECOVERY / rt.SUMMARY).is_file() and rt.DATA_DIR.is_dir(),
    'Requires published texture runtime and local game data')
class LiveParityTests(unittest.TestCase):
    def test_pixel_for_pixel_parity_vs_unitypy_all_uncrunched_formats(self):
        # Local import ONLY inside this verification test!
        import UnityPy
        from PIL import Image

        bundle_root = rt.locations.DEFAULT_CACHE / 'assetbundle'
        cases = [
            (rt.DATA_DIR / 'resources.assets', 560, 1),          # Alpha8
            (rt.DATA_DIR / 'resources.assets', 208, 3),          # RGB24 (1289x2048 non-mult-of-4)
            (rt.DATA_DIR / 'globalgamemanagers.assets', 4, 4),   # RGBA32
            (rt.DATA_DIR / 'resources.assets', 119, 10),         # DXT1 (base)
            (bundle_root / 'images/4_dimension/04bg', None, 10), # DXT1 (UnityFS bundle + .resS)
            (rt.DATA_DIR / 'globalgamemanagers.assets', 3, 12),  # DXT5
        ]
        for file_path, path_id, expected_fmt in cases:
            env = UnityPy.load(str(file_path))
            target = None
            for obj in env.objects:
                if obj.type.name == 'Texture2D' and (path_id is None or obj.path_id == path_id):
                    target = obj
                    break
            self.assertIsNotNone(target, f'Texture not found in {file_path}')
            t = target.read()
            self.assertEqual(int(t.m_TextureFormat), expected_fmt)
            w, h = t.m_Width, t.m_Height
            pil_rgba = t.image.convert('RGBA').transpose(Image.FLIP_TOP_BOTTOM).tobytes()
            if expected_fmt == 1:
                # UnityPy decodes Alpha8 as (0,0,0,a); our clean-room codec outputs (255,255,255,a).
                raw_alpha = pil_rgba[3::4]
                expected_rgba = bytearray(len(pil_rgba))
                expected_rgba[0::4] = b'\xff' * (w * h)
                expected_rgba[1::4] = b'\xff' * (w * h)
                expected_rgba[2::4] = b'\xff' * (w * h)
                expected_rgba[3::4] = raw_alpha
                expected_rgba = bytes(expected_rgba)
            else:
                expected_rgba = pil_rgba

            got = rt.decode_one(DLL, file_path, target.path_id)
            self.assertEqual(got['width'], w)
            self.assertEqual(got['height'], h)
            self.assertEqual(got['format'], expected_fmt)
            self.assertFalse(got['empty'])
            self.assertEqual(got['rgba_digest'], sha256(expected_rgba).hexdigest(),
                             f'SHA-256 mismatch for fmt {expected_fmt} ({file_path.name} pid={target.path_id})')

        # Also test --decode-one on a real Crunch texture and a real empty font placeholder
        crn = rt.decode_one(DLL, rt.DATA_DIR / 'resources.assets', 115)
        self.assertEqual(crn['format'], 29)
        self.assertTrue(crn['crn_header_crc_ok'] and crn['crn_data_crc_ok'])

        empty = rt.decode_one(DLL, bundle_root / 'fonts/fot-reggaestd-b', 5931448437110067032)
        self.assertTrue(empty['empty'])
        self.assertEqual((empty['width'], empty['height']), (0, 0))

    def test_published_summary_artifacts_and_privacy(self):
        summary = json.loads((RECOVERY / rt.SUMMARY).read_bytes())
        verified = json.loads((TARGET / 'verified.json').read_bytes())
        self.assertEqual(summary, verified)
        self.assertEqual({p.name for p in TARGET.iterdir()}, set(rt.ARTIFACTS))
        self.assertFalse(list(TARGET.rglob('*.bin')))
        for ext in ('*.png', '*.bmp', '*.tga', '*.rgba', '*.raw'):
            self.assertFalse(list(TARGET.rglob(ext)))
        self.assertEqual(rt.digest(DLL), summary['dll_sha256'])

        # Privacy scan on all published files
        rt.validate_dll(DLL.read_bytes())
        for path in TARGET.glob('*.json'):
            rt.validate_json(json.loads(path.read_bytes()))
        for path in TARGET.glob('*.cs'):
            rt.validate_text(path.read_text('utf-8'))
        rt.validate_json(summary)

        # Deterministic DLL rebuild matches published DLL
        with TemporaryDirectory() as tmp:
            rebuilt = rt.compile_runtime(Path(tmp))
            self.assertEqual(rt.digest(rebuilt), summary['dll_sha256'])

        # Full 4-domain count parity (41,107 total textures)
        self.assertEqual(summary['version'], rt.VERSION)
        self.assertEqual(summary['catalog'], rt.CATALOG_464)
        self.assertEqual(summary['metadata'], rt.METADATA_464)
        self.assertEqual(summary['errors'], [])
        self.assertEqual(summary['parity_mismatches'], 0)
        self.assertEqual(summary['total_textures'], 41107)
        self.assertEqual(summary['domains']['images']['textures'], 34339)
        self.assertEqual(summary['domains']['atlas']['textures'], 6029)
        self.assertEqual(summary['domains']['static_assets']['textures'], 14)
        self.assertEqual(summary['domains']['base_assets']['textures'], 725)
        self.assertEqual(summary['formats'], {
            '1': 5, '3': 1578, '4': 2907, '10': 8268, '12': 7, '29': 28342
        })
        self.assertEqual(summary['crunched_validated'], 28342)
        self.assertEqual(summary['crn_header_crc_ok'], 28342)
        self.assertEqual(summary['crn_header_crc_bad'], 0)
        self.assertEqual(summary['crn_data_crc_ok'], 28342)
        self.assertEqual(summary['crn_data_crc_bad'], 0)
        self.assertEqual(summary['uncrunched_decoded'] + summary['crunched_validated'] + summary['empty_textures'],
                         41107)
        self.assertEqual(len(summary['rgba_digest']), 64)


if __name__ == '__main__':
    unittest.main()
