"""Tests for AnimationClip curve extraction, SQLite schema, and pure .NET 6 evaluator."""
from collections import Counter
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import recover_animation_curves as ac


RECOVERY = ac.OUT / 'recovery'
TARGET = RECOVERY / ac.RUNTIME_DIR
DB_PATH = RECOVERY / ac.DB_NAME
SUMMARY_PATH = RECOVERY / ac.SUMMARY


def _pack_streamed_words(frames):
    buf = bytearray()
    for t, keys in frames:
        buf.extend(struct.pack('<fI', t, len(keys)))
        for ci, c0, c1, c2, c3 in keys:
            buf.extend(struct.pack('<I4f', ci, c0, c1, c2, c3))
    return list(struct.unpack(f'<{len(buf) // 4}I', buf))


def _make_synthetic_tree(name='hero_anim', start=0.0, stop=1.0, frames=(),
                         streamed_curve_count=0, dense_begin=0.0, dense_rate=10.0,
                         dense_frames=0, dense_curves=0, dense_samples=(),
                         const_values=(), bindings=(), pptr_mappings=()):
    return {
        'm_Name': name,
        'm_Legacy': False,
        'm_SampleRate': 60.0,
        'm_MuscleClip': {
            'm_StartTime': start,
            'm_StopTime': stop,
            'm_Clip': {
                'data': {
                    'm_StreamedClip': {
                        'data': _pack_streamed_words(frames),
                        'curveCount': streamed_curve_count,
                    },
                    'm_DenseClip': {
                        'm_BeginTime': dense_begin,
                        'm_SampleRate': dense_rate,
                        'm_FrameCount': dense_frames,
                        'm_CurveCount': dense_curves,
                        'm_SampleArray': list(dense_samples),
                    },
                    'm_ConstantClip': {
                        'data': list(const_values),
                    },
                }
            },
        },
        'm_ClipBindingConstant': {
            'genericBindings': [
                {
                    'path': b.get('path', 100 + i),
                    'attribute': b.get('attribute', 1),
                    'typeID': b.get('typeID', 114),
                    'customType': b.get('customType', 0),
                    'isPPtrCurve': b.get('isPPtrCurve', 0),
                    'isIntCurve': b.get('isIntCurve', 0),
                    'isSerializeReferenceCurve': b.get('isSerializeReferenceCurve', 0),
                }
                for i, b in enumerate(bindings)
            ],
            'pptrCurveMapping': [
                {'m_FileID': fid, 'm_PathID': pid}
                for fid, pid in pptr_mappings
            ],
        },
    }


class PrivacyTests(unittest.TestCase):
    def test_clean_import(self):
        subprocess.run(
            [sys.executable, '-B', '-c',
             "import sys, recover_animation_curves; "
             "assert not any(n.split('.')[0] == 'UnityPy' for n in sys.modules)"],
            check=True,
        )

    def test_paths(self):
        roots = ('etc home Users usr lib bin sbin srv var tmp opt root mnt workspace private '
                 'Volumes System Applications Library').split()
        for value in [r'Z:\a', 'c:/a', r'\\pc\folder', '//pc/share', 'FiLE:///foo', '/foo',
                      *('nested/' + root.upper() + '/a' for root in roots)]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                ac.validate_text(value, set())
        ac.validate_text('animations/battleresult/newbattleresultbase/mission_clear', set())

    def test_json_exemptions_are_exact_and_only_for_names(self):
        for name in ('dll_sha256', 'sqlite_sha256', 'metadata_sha256', 'catalog_sha256', 'streamed_keys'):
            ac.validate_json({name: 'abc'}, set())
            for value in (name, 'X' + name, name.upper(), 'HashSet', 'AppGuard', 'Org.BouncyCastle',
                          'dmm', 'DPoint', 'token', 'password', 'auth', 'login', 'secret', 'encrypt',
                          'key', 'license', 'crypt', 'sign', 'cert', 'session', 'Unagi.Payment'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    ac.validate_json({name: [{'a': value}]}, set())
                if value not in ac.JSON_KEY_EXEMPT:
                    with self.subTest(value=value), self.assertRaises(ValueError):
                        ac.validate_json({'a': [{value: 1}]}, set())

    def test_usernames(self):
        with patch.object(Path, 'home', return_value=Path('Alice')), \
                patch.dict(os.environ, USERNAME='Bob', USER='Jo'), \
                patch.object(ac.getpass, 'getuser', return_value='X'):
            for value in ('aAlicEb', 'xbOb!', 'hi_JO_there', 'x', 'a_X_2'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    ac.validate_json({'a': [value]})
            ac.validate_text('joined 2Jo abcX')
        with patch.object(ac.getpass, 'getuser', side_effect=OSError):
            self.assertIsNone(ac.safe_getpass_user())

    def test_dll_short_and_long_users(self):
        for encoding in ('utf-8', 'utf-16le'):
            users = {'z', 'AX', 'Alice'}
            ac.validate_dll('z MAX ax z/ temp/az/ zzz'.encode(encoding), users)
            for value in ('SomeALiCEx', r'C:\z\file', '/Ax/', '/AX', 'bin/Z'):
                with self.subTest(value=value, encoding=encoding), self.assertRaises(ValueError):
                    ac.validate_dll(value.encode(encoding), users)

    def test_redaction_on_clip_extraction(self):
        redactions = Counter()
        tree = _make_synthetic_tree(
            name='secret_token_clip',
            const_values=[1.0],
            bindings=[{'typeID': 114, 'attribute': 10}],
        )
        rec = ac.extract_clip_record(1, 'base', 'C:\\Users\\Alice\\file', 99, tree, {'Alice'}, redactions)
        self.assertEqual(rec['container_label'], '')
        self.assertEqual(rec['container_redacted'], 1)
        self.assertEqual(rec['name'], '')
        self.assertEqual(rec['name_redacted'], 1)
        self.assertEqual(redactions, {'container': 1, 'clip_name': 1})


class SyntheticRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = TemporaryDirectory()
        cls.stage = Path(cls._tmp.name)
        cls.dll = ac.compile_runtime(cls.stage)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _run_synthetic(self, clips):
        with TemporaryDirectory() as td:
            td = Path(td)
            archive = td / ac.ARCHIVE
            eval_bin = td / ac.EVAL_BIN
            with archive.open('wb') as stream:
                ac.ArchiveWriter(stream).write(clips)
            report = ac.run_runtime(self.dll, archive, eval_out=eval_bin)
            mismatches, max_diff = ac.verify_python_parity(clips, eval_bin)
            return report, mismatches, max_diff, archive.stat().st_size

    def test_channel_counts_for_transform_bindings(self):
        self.assertEqual(ac.channel_count_for_binding(4, 1), 3)
        self.assertEqual(ac.channel_count_for_binding(4, 2), 4)
        self.assertEqual(ac.channel_count_for_binding(4, 3), 3)
        self.assertEqual(ac.channel_count_for_binding(4, 4), 3)
        self.assertEqual(ac.channel_count_for_binding(114, 1), 1)
        self.assertEqual(ac.channel_count_for_binding(224, 538195251), 1)

    def test_streamed_cubic_hermite_and_sentinel_safety(self):
        neg_max = -3.4028234663852886e+38
        pos_inf = float('inf')
        # Curve 0: cubic polynomial 2*dt^3 - 3*dt^2 + 4*dt + 5 starting at t=0.2
        # Before t=0.2 (e.g. t=0.0), sentinel frame at -float.MaxValue must return c3=5.0 without overflow!
        frames = [
            (neg_max, [(0, 0.0, 0.0, 0.0, 5.0)]),
            (0.2, [(0, 2.0, -3.0, 4.0, 5.0)]),
            (1.2, [(0, 0.0, 0.0, 0.0, 8.0)]),
            (pos_inf, []),
        ]
        tree = _make_synthetic_tree(
            name='hermite_clip', start=0.0, stop=1.2, frames=frames,
            streamed_curve_count=1,
            bindings=[{'typeID': 114, 'attribute': 10}],
        )
        rec = ac.extract_clip_record(1, 'base', 'synthetic.assets', 1, tree, set(), Counter())
        report, mismatches, max_diff, _ = self._run_synthetic([rec])
        self.assertEqual(mismatches, 0)
        self.assertLess(max_diff, 1e-5)
        self.assertEqual(report['non_finite_evaluations'], 0)
        self.assertEqual(report['streamed_evaluations'], 3)

        # Verify --inspect at t=0.0 (sentinel!), t=0.7 (dt=0.5), and t=2.0 (after last real key)
        with TemporaryDirectory() as td:
            archive = Path(td) / ac.ARCHIVE
            with archive.open('wb') as stream:
                ac.ArchiveWriter(stream).write([rec])
            at_sentinel = ac.inspect_clip(self.dll, archive, 1, 0.0)
            self.assertAlmostEqual(at_sentinel['tracks'][0]['value'], 5.0, places=5)
            at_mid = ac.inspect_clip(self.dll, archive, 1, 0.7)
            # dt = 0.5 -> 2*(0.125) - 3*(0.25) + 4*(0.5) + 5 = 0.25 - 0.75 + 2.0 + 5.0 = 6.5
            self.assertAlmostEqual(at_mid['tracks'][0]['value'], 6.5, places=5)
            at_end = ac.inspect_clip(self.dll, archive, 1, 2.0)
            self.assertAlmostEqual(at_end['tracks'][0]['value'], 8.0, places=5)

    def test_dense_const_pptr_and_int_curves(self):
        neg_max = -3.4028234663852886e+38
        int_one_bits = struct.unpack('<f', struct.pack('<i', 1))[0]
        int_seven_bits = struct.unpack('<f', struct.pack('<i', 7))[0]
        # Channels:
        # 0: streamed float (constant 10.0)
        # 1: streamed PPtrCurve (0.0 at t<0.5, 1.0 at t>=0.5)
        # 2: streamed IntCurve (bits(1) at t<0.5, bits(7) at t>=0.5)
        # 3, 4: dense curves (2 curves x 3 frames at begin=0.0, rate=2.0 -> times 0.0, 0.5, 1.0)
        # 5: const curve (42.5)
        frames = [
            (neg_max, [(0, 0.0, 0.0, 0.0, 10.0), (1, 0.0, 0.0, 0.0, 0.0), (2, 0.0, 0.0, 0.0, int_one_bits)]),
            (0.0, [(0, 0.0, 0.0, 0.0, 10.0), (1, 0.0, 0.0, 0.0, 0.0), (2, 0.0, 0.0, 0.0, int_one_bits)]),
            (0.5, [(1, 0.0, 0.0, 0.0, 1.0), (2, 0.0, 0.0, 0.0, int_seven_bits)]),
            (float('inf'), []),
        ]
        dense_samples = [
            1.0, 100.0,   # frame 0 (t=0.0)
            3.0, 200.0,   # frame 1 (t=0.5)
            7.0, 400.0,   # frame 2 (t=1.0)
        ]
        tree = _make_synthetic_tree(
            name='all_modes_clip', start=0.0, stop=1.0, frames=frames,
            streamed_curve_count=1,
            dense_begin=0.0, dense_rate=2.0, dense_frames=3, dense_curves=2, dense_samples=dense_samples,
            const_values=[42.5],
            bindings=[
                {'typeID': 114, 'attribute': 1},
                {'typeID': 114, 'attribute': 2, 'isPPtrCurve': 1},
                {'typeID': 114, 'attribute': 3, 'isIntCurve': 1},
                {'typeID': 114, 'attribute': 4},
                {'typeID': 114, 'attribute': 5},
                {'typeID': 114, 'attribute': 6},
            ],
            pptr_mappings=[(0, 1001), (1, 2002)],
        )
        rec = ac.extract_clip_record(7, 'bundle', 'animations/test/clip', 55, tree, set(), Counter())
        self.assertEqual(rec['channels_match_bindings'], 1)
        report, mismatches, max_diff, _ = self._run_synthetic([rec])
        self.assertEqual(mismatches, 0)
        self.assertLess(max_diff, 1e-5)
        self.assertEqual(report['streamed_evaluations'], 9)
        self.assertEqual(report['dense_evaluations'], 6)
        self.assertEqual(report['const_evaluations'], 3)
        self.assertEqual(report['pptr_evaluations'], 3)
        self.assertEqual(report['pptr_in_bounds'], 3)
        self.assertEqual(report['int_evaluations'], 3)

        with TemporaryDirectory() as td:
            archive = Path(td) / ac.ARCHIVE
            with archive.open('wb') as stream:
                ac.ArchiveWriter(stream).write([rec])
            # Inspect at t=0.25 (halfway between frame 0 and 1): dense -> (2.0, 150.0), pptr -> 0 (0,1001), int -> 1
            insp1 = ac.inspect_clip(self.dll, archive, 7, 0.25)
            tracks1 = insp1['tracks']
            self.assertAlmostEqual(tracks1[0]['value'], 10.0, places=5)
            self.assertEqual(tracks1[1]['pptr_index'], 0)
            self.assertEqual(tracks1[1]['pptr_file_id'], 0)
            self.assertEqual(tracks1[1]['pptr_path_id'], 1001)
            self.assertEqual(tracks1[2]['int_value'], 1)
            self.assertAlmostEqual(tracks1[3]['value'], 2.0, places=5)
            self.assertAlmostEqual(tracks1[4]['value'], 150.0, places=5)
            self.assertAlmostEqual(tracks1[5]['value'], 42.5, places=5)

            # Inspect at t=0.75 (halfway between frame 1 and 2): dense -> (5.0, 300.0), pptr -> 1 (1,2002), int -> 7
            insp2 = ac.inspect_clip(self.dll, archive, 7, 0.75)
            tracks2 = insp2['tracks']
            self.assertEqual(tracks2[1]['pptr_index'], 1)
            self.assertEqual(tracks2[1]['pptr_file_id'], 1)
            self.assertEqual(tracks2[1]['pptr_path_id'], 2002)
            self.assertEqual(tracks2[2]['int_value'], 7)
            self.assertAlmostEqual(tracks2[3]['value'], 5.0, places=5)
            self.assertAlmostEqual(tracks2[4]['value'], 300.0, places=5)
            # Clamping below begin_time and above end_time
            insp_lo = ac.inspect_clip(self.dll, archive, 7, -5.0)
            self.assertAlmostEqual(insp_lo['tracks'][3]['value'], 1.0, places=5)
            insp_hi = ac.inspect_clip(self.dll, archive, 7, 99.0)
            self.assertAlmostEqual(insp_hi['tracks'][4]['value'], 400.0, places=5)

    def test_corrupted_archive_rejection(self):
        tree = _make_synthetic_tree(
            name='ok', const_values=[1.0], bindings=[{'typeID': 114, 'attribute': 1}],
        )
        rec = ac.extract_clip_record(1, 'base', 'a.assets', 1, tree, set(), Counter())
        with TemporaryDirectory() as td:
            td = Path(td)
            good = td / 'good.bin'
            with good.open('wb') as stream:
                ac.ArchiveWriter(stream).write([rec])
            raw = good.read_bytes()

            bad_cases = {
                'bad_magic': b'XXXX' + raw[4:],
                'truncated': raw[:-3],
                'trailing_bytes': raw + b'\x00',
                'zero_clips': b'ACV1' + struct.pack('<i', 0),
                'empty_file': b'',
            }
            for label, payload in bad_cases.items():
                p = td / f'{label}.bin'
                p.write_bytes(payload)
                proc = subprocess.run(['dotnet', str(self.dll), str(p)],
                                      capture_output=True, env={**os.environ, **ac.ENV})
                with self.subTest(case=label):
                    self.assertNotEqual(proc.returncode, 0)

    def test_reproducible_dll_sha256(self):
        with TemporaryDirectory() as td1, TemporaryDirectory() as td2:
            dll1 = ac.compile_runtime(Path(td1))
            dll2 = ac.compile_runtime(Path(td2))
            self.assertEqual(ac.digest(dll1), ac.digest(dll2))


@unittest.skipUnless(DB_PATH.exists() and SUMMARY_PATH.exists(), 'Live animation curve artifacts not present')
class LiveCorpusTests(unittest.TestCase):
    def test_no_stray_transient_bins(self):
        self.assertFalse((RECOVERY / ac.ARCHIVE).exists())
        self.assertFalse((RECOVERY / ac.EVAL_BIN).exists())
        self.assertFalse((TARGET / ac.ARCHIVE).exists())
        self.assertFalse((TARGET / ac.EVAL_BIN).exists())

    def test_summary_artifacts_and_privacy(self):
        summary = json.loads(SUMMARY_PATH.read_bytes())
        verified = json.loads((TARGET / 'verified.json').read_bytes())
        self.assertEqual(summary, verified)
        ac.validate_json(summary)
        for name in ac.SOURCES:
            ac.validate_text((TARGET / name).read_text('utf-8'))
        dll_bytes = (TARGET / ac.DLL).read_bytes()
        ac.validate_dll(dll_bytes)
        self.assertEqual(ac.digest(TARGET / ac.DLL), summary['dll_sha256'])
        self.assertEqual(ac.digest(DB_PATH), summary['sqlite_sha256'])
        self.assertEqual(summary['errors'], [])
        self.assertEqual(summary['non_finite_evaluations'], 0)
        self.assertEqual(summary['parity_mismatches'], 0)
        self.assertEqual(summary['clips'], summary['channels_match_clips'])
        self.assertEqual(summary['pptr_evaluations'], summary['pptr_in_bounds'])
        self.assertGreaterEqual(summary['clips'], 924)

    def test_sqlite_schema_and_counts(self):
        summary = json.loads(SUMMARY_PATH.read_bytes())
        with closing(sqlite3.connect(DB_PATH)) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            prov = db.execute('SELECT metadata_sha256, catalog_sha256, version, clip_count FROM provenance').fetchall()
            self.assertEqual(prov, [(summary['metadata_sha256'], summary['catalog_sha256'],
                                     summary['version'], summary['clips'])])
            self.assertEqual(db.execute('SELECT count(*) FROM clips').fetchone()[0], summary['clips'])
            self.assertEqual(db.execute('SELECT count(*) FROM clips WHERE channels_match_bindings=1').fetchone()[0],
                             summary['clips'])
            self.assertEqual(db.execute('SELECT count(*) FROM bindings').fetchone()[0], summary['bindings'])
            self.assertEqual(db.execute('SELECT sum(channel_count) FROM bindings').fetchone()[0],
                             summary['total_channels'])
            self.assertEqual(db.execute('SELECT count(*) FROM streamed_frames').fetchone()[0],
                             summary['streamed_frames'])
            self.assertEqual(db.execute('SELECT count(*) FROM streamed_keys').fetchone()[0],
                             summary['streamed_keys'])
            self.assertEqual(db.execute('SELECT count(*) FROM const_values').fetchone()[0],
                             summary['const_values'])
            self.assertEqual(db.execute('SELECT count(*) FROM pptr_mappings').fetchone()[0],
                             summary['pptr_mappings'])

    def test_rebuilt_dll_matches_published_sha256(self):
        summary = json.loads(SUMMARY_PATH.read_bytes())
        with TemporaryDirectory() as td:
            rebuilt = ac.compile_runtime(Path(td))
            self.assertEqual(ac.digest(rebuilt), summary['dll_sha256'])


if __name__ == '__main__':
    unittest.main()
