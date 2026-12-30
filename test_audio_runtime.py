"""Exercise the compiled readers on synthetic containers and the pinned snapshot."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import recover_audio_runtime as runtime


RECOVERY = runtime.locations.OUT / 'recovery'
TARGET = RECOVERY / 'audio_runtime'
DLL = TARGET / 'AudioVideoRuntime.dll'


def utf(columns):
    """Build one row, with optional zero and constant columns."""
    strings, blobs, schema, row = bytearray(b'T\0'), bytearray(), bytearray(), bytearray()

    def add_string(text):
        start = len(strings)
        strings.extend(text.encode() + b'\0')
        return start

    for name, flags, value in columns:
        schema.extend(struct.pack('>BI', flags, add_string(name)))
        if flags >> 4 == 1:
            continue
        kind = flags & 15
        if kind == 11:
            field = struct.pack('>II', len(blobs), len(value))
            blobs.extend(value)
        elif kind == 10:
            field = struct.pack('>I', add_string(value))
        else:
            field = struct.pack('>' + 'BbHhIiQqfd'[kind], value)
        (schema if flags >> 4 == 3 else row).extend(field)
    rows = 24 + len(schema)
    text = rows + len(row)
    data = text + len(strings)
    return (struct.pack('>4sIBBHIIIHHI', b'@UTF', data + len(blobs), 0, 1, rows, text, data, 0,
                        len(columns), len(row), 1) + schema + row + strings + blobs)


def hca(ciph=0, masked=False, dec=False):
    def tag(name):
        return bytes(b | (128 if masked else 0) for b in name)
    desc = tag(b'dec\0' if dec else b'comp') + struct.pack('>H', 4) + bytes(6 if dec else 10)
    body = (tag(b'fmt\0') + struct.pack('>IIHH', 2 << 24 | 48000, 1, 10, 14) + desc +
            tag(b'loop') + struct.pack('>IIHH', 0, 0, 20, 24) +
            tag(b'ciph') + struct.pack('>H', ciph) + bytes(2))
    return tag(b'HCA\0') + struct.pack('>HH', 512, 8 + len(body)) + body


def afs2(width=2, ciph=0, dec=False):
    data = hca(ciph, True, dec) + b'\xff\xff\0\0'
    directory = (struct.pack('<4sBBHIHHH', b'AFS2', 2, width, 2, 1, 32, 0, 7) +
                 (18 + width * 2).to_bytes(width, 'little') + (32 + len(data)).to_bytes(width, 'little'))
    return directory.ljust(32, b'\0') + data


def chunk(magic, kind, data):
    pad = -len(data) % 32
    return (struct.pack('>4sIBBHHH16x', magic, 24 + len(data) + pad, 0, 24, pad, 0, kind)
            + data + bytes(pad))


def usm(filename=r'C:\temp\build\clip.ivf', ciph=0):
    def numeric(**values):
        return [(k, 0x54, v) for k, v in values.items()]
    directory = utf([('filename', 0x5a, filename)] +
                    numeric(filesize=32, stmid=0, chno=0, minchk=1, minbuf=2, avbps=3, fmtver=4))
    video = utf(numeric(width=16, height=8, mpeg_codec=9, total_frames=1, framerate_n=30, framerate_d=1))
    audio = utf(numeric(audio_codec=4, sampling_rate=48000, total_samples=1000, num_channels=2))
    ivf = struct.pack('<4sHH4sHHIIII', b'DKIF', 0, 32, b'VP90', 16, 8, 30, 1, 1, 0)
    return (chunk(b'CRID', 1, directory) + chunk(b'@SFV', 1, video) +
            chunk(b'@SFA', 1, audio) + chunk(b'@SFA', 3, utf([('hca_header', 0x5b, hca())])) +
            chunk(b'@SFV', 0, ivf) + chunk(b'@SFA', 0, hca(ciph)) +
            chunk(b'@SFA', 0, b'\xff\xff\0\0'))


def fixture(root, embedded=False, ciph=0):
    sound = root / 'Sound'
    bank = sound / 'BGM'
    bank.mkdir(parents=True)
    numeric = utf([(f'n{i}', 0x50 + i, 1) for i in range(10)])
    (sound / 'sound.acf').write_bytes(utf([('Name', 0x3a, 'sound'), ('Version', 0x34, 2),
                                          ('Example', 0x5b, numeric)]))
    names = utf([('CueName', 0x5a, 'hit'), ('CueIndex', 0x12, 0)])
    waves = utf([('Streaming', 0x30, int(not embedded)), ('Id', 0x52, 7)])
    data = afs2(4 if embedded else 2, ciph, dec=embedded)
    acb = utf([('Name', 0x5a, 'tiny'), ('Version', 0x54, 1),
               ('CueNameTable', 0x5b, names), ('CueTable', 0x3b, numeric),
               ('WaveformTable', 0x5b, waves), ('AwbFile', 0x5b, data if embedded else b'')])
    (bank / 'tiny.acb').write_bytes(acb)
    if not embedded:
        (bank / 'tiny.awb').write_bytes(data)
    (root / 'op_h.usm').write_bytes(usm())


class AudioFoundationsTests(unittest.TestCase):
    def test_clean_import(self):
        subprocess.run([sys.executable, '-B', '-c',
                        "import sys, recover_audio_runtime; assert 'UnityPy' not in sys.modules"],
                       check=True)

    def test_privacy_filters(self):
        for text in ('C:\\test\\file', r'\\host\share\file', '/workspace/file',
                     '/Library/file', '/custom-dir/f', '//host/share', 'xALICEy',
                     'token', 'AppGuard', 'Unagi.Payment', 'Org.BouncyCastle'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                runtime.validate_text(text, {'Alice'})
        runtime.validate_text('cab', {'ab'})
        with self.assertRaises(ValueError):
            runtime.validate_text('x ab y', {'ab'})
        with patch.dict(os.environ, USERNAME='Fox', USER='Bob'), \
                patch.object(runtime.getpass, 'getuser', return_value='Jo'), \
                patch.object(Path, 'home', return_value=Path('Z')):
            for text in ('redFOXrun', 'BOBcat', 'by Jo.', 'Z!'):
                with self.assertRaises(ValueError):
                    runtime.validate_json({'a': [text]})
            runtime.validate_text('jokes zone')

    def test_username_boundaries(self):
        with self.assertRaises(ValueError):
            runtime.validate_text('x_ab_y', usernames={'ab'})
        runtime.validate_text('table', usernames={'ab'})
        with self.assertRaises(ValueError):
            runtime.validate_text('xReiwaY', usernames={'Reiwa'})

    def test_unavailable_getpass_username(self):
        with patch.dict(os.environ, USERNAME='Fox', USER='Bob'), \
                patch.object(runtime.getpass, 'getuser', side_effect=OSError('user unavailable')), \
                patch.object(Path, 'home', return_value=Path('Z')):
            runtime.validate_text('table')
            for text in ('redFOXrun', 'BOBcat', 'Z!'):
                with self.subTest(text=text), self.assertRaises(ValueError):
                    runtime.validate_text(text)

    def test_json_exact_key_exception_only(self):
        runtime.validate_json({'dll_sha256': '0123abcd'}, set())
        for value in ({'dll_sha256x': 'ok'}, {'dll_sha256': 'token'},
                      {'dll_sha256': 'dll_sha256'}, {'DLL_SHA256': 'ok'},
                      {'outer': [{'AppGuard': 1}]}, {'outer': ['password']}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                runtime.validate_json(value, set())

    def test_live_pins(self):
        pins = runtime.read_pins()
        self.assertEqual(set(pins), {'code', 'catalog', 'metadata', 'summary', 'database'})
        self.assertTrue(all(len(value) == 64 for value in pins.values()))

    def test_source_rejection_precedes_compiler(self):
        with TemporaryDirectory() as tmp, patch.object(runtime.subprocess, 'run') as run, \
                patch.object(runtime, 'CRI_FORMATS', 'var s = "/another-volume/foo";'):
            with self.assertRaises(ValueError):
                runtime.compile_runtime(Path(tmp))
            run.assert_not_called()

    def test_invalid_pin_before_staging(self):
        with TemporaryDirectory() as tmp, patch.object(runtime, 'compile_runtime') as compile_step:
            out = Path(tmp)
            (out / 'recovery').mkdir()
            (out / 'code.json').write_text('{"version":"0"}')
            (out / 'recovery/audio_video_summary.json').write_text('{}')
            (out / 'recovery/audio_video.sqlite3').write_bytes(b'')
            catalog = out / runtime.catalog_def.CATALOG
            catalog.parent.mkdir(exist_ok=True, parents=True)
            catalog.write_bytes(b'catalog')
            with self.assertRaisesRegex(ValueError, 'pin mismatch'):
                runtime.build(out, out, catalog)
            compile_step.assert_not_called()

    def test_atomic_rollback(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pairs = [(root / ('new' + name), root / name)
                     for name in ('dll', 'extra', 'verified.json', 'summary.json')]
            for src, dst in pairs:
                src.write_bytes(b'new')
                if dst.name != 'extra':
                    dst.write_bytes(b'old')
            replace = Path.replace

            def fail_last(src, dst):
                if src == pairs[-1][0]:
                    raise OSError('simulated publication failure')
                return replace(src, dst)

            with patch.object(Path, 'replace', fail_last), self.assertRaises(OSError):
                runtime.publish_atomic_set(pairs)
            for _, dst in pairs:
                if dst.name == 'extra':
                    self.assertFalse(dst.exists())
                else:
                    self.assertEqual(dst.read_bytes(), b'old')
            self.assertFalse(list(root.glob('*.bak')))


class CompiledReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        stage = TemporaryDirectory(dir=RECOVERY)
        cls.addClassCleanup(stage.cleanup)
        cls.dll = runtime.compile_runtime(Path(stage.name))

    def make_fixture(self, **options):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        fixture(root, **options)
        return root

    def rejected(self, root, message=None):
        proc = subprocess.run(['dotnet', str(self.dll), str(root)], capture_output=True,
                              env={**os.environ, **runtime.DOTNET_ENV})
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, b'')
        self.assertNotIn(str(root).encode(), proc.stderr)
        if message:
            self.assertIn(message, proc.stderr)

    def test_external_16bit_archive_and_windows_basename(self):
        root = self.make_fixture()
        before = set(root.rglob('*'))
        report = runtime.run_runtime(self.dll, root)
        self.assertEqual(set(root.rglob('*')), before)
        self.assertEqual(report['acf_tables'], 1)
        self.assertEqual(report['acf_rows'], 1)
        self.assertEqual(report['acf_metadata'][1]['column_count'], 10)
        self.assertEqual(report['usm_streams'][0]['filename'], 'clip.ivf')
        self.assertEqual(report['usm']['audio_total_samples'], 1000)
        self.assertEqual(report['usm']['chunk_count'], 7)
        self.assertEqual(report['sheets'][0]['cues'], ['hit'])
        self.assertEqual(report['sheets'][0]['waveforms'], [dict(
            awb_source='external', awb_id=7, awb_offset=32, size=68, codec='HCA', hca_version=512,
            channels=2, sample_rate=48000, frame_count=1, duration_sec=0.020833,
            loop_start_sample=10, loop_end_sample=990, ciph=0, encType=0, status='ok')])
        self.assertEqual((report['plain_hca'], report['protected_hca']), (1, 0))

    def test_embedded_32bit_archive_dec_and_posix_basename(self):
        root = self.make_fixture(embedded=True)
        (root / 'op_h.usm').write_bytes(usm('/custom/location/movie.ivf'))
        report = runtime.run_runtime(self.dll, root)
        self.assertEqual(report['usm_streams'][0]['filename'], 'movie.ivf')
        sheet = report['sheets'][0]
        self.assertEqual(sheet['awb_index'], -1)
        self.assertEqual(sheet['waveforms'][0]['awb_source'], 'embedded')
        self.assertEqual(sheet['waveforms'][0]['size'], 64)

    def test_schema_checked_without_exporting_column_names(self):
        root = self.make_fixture()
        schemas = {'__root__': ['Example', 'Name', 'Version'], 'Example': [f'n{i}' for i in range(10)]}
        report = runtime.run_runtime(self.dll, root, schemas)
        self.assertTrue(report['columns_match'])
        self.assertNotIn('"n4"', json.dumps(report))
        schemas['Example'][4] = 'changed'
        self.assertFalse(runtime.run_runtime(self.dll, root, schemas)['columns_match'])

    def test_nonzero_ciph_rejected_everywhere(self):
        for embedded, ciph in [(False, 1), (True, 56)]:
            with self.subTest(embedded=embedded):
                self.rejected(self.make_fixture(embedded=embedded, ciph=ciph), b'Unsupported HCA ciph')
        root = self.make_fixture()
        (root / 'op_h.usm').write_bytes(usm(ciph=256))
        self.rejected(root, b'Unsupported HCA ciph')

    def test_usm_alignment_and_frame_validation(self):
        root = self.make_fixture()
        data = bytearray(usm())
        last = len(data) - 64
        struct.pack_into('>I', data, last + 4, 57)
        struct.pack_into('>H', data, last + 10, 29)
        for bad in (data + b'\0', usm()[:-1], usm().replace(b'VP90', b'VP80'),
                    usm().replace(b'\xff\xff\0\0', b'\0\0\0\0')):
            (root / 'op_h.usm').write_bytes(bad)
            self.rejected(root)

    def test_invalid_utf_and_afs_bounds(self):
        root = self.make_fixture()
        acf = root / 'Sound/sound.acf'
        original = acf.read_bytes()
        for pos, replacement in [(4, b'\xff' * 4), (16, bytes(4)), (28, b'\xff' * 4),
                                 (32, b'\x7a'), (33, b'\xff' * 4), (22, b'\xff\xff')]:
            with self.subTest(offset=pos):
                acf.write_bytes(original[:pos] + replacement + original[pos + len(replacement):])
                self.rejected(root)
        acf.write_bytes(original)
        for bad in (afs2()[:-1], afs2()[:5] + b'\x03' + afs2()[6:],
                    afs2()[:18] + bytes(2) + afs2()[20:]):
            (root / 'Sound/BGM/tiny.awb').write_bytes(bad)
            self.rejected(root)


class LiveRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = sqlite3.connect(':memory:')
        cls.addClassCleanup(cls.db.close)
        cls.db.deserialize((RECOVERY / 'audio_video.sqlite3').read_bytes())
        cls.manifest = runtime._manifest(cls.db, runtime.STREAMING)
        cls.report = runtime.run_runtime(DLL, runtime.STREAMING, runtime._schemas(cls.db))

    def test_snapshot_parity_and_privacy(self):
        summary = json.loads((RECOVERY / 'audio_runtime_summary.json').read_bytes())
        self.assertEqual(json.loads((TARGET / 'verified.json').read_bytes()), summary)
        pins = runtime.read_pins()
        metrics = runtime.verify_report(self.db, self.report, self.manifest)
        self.assertEqual(metrics, dict(
            acf_tables=15, acf_rows=62, streaming_sheets=33, streaming_cues=705,
            streaming_waveforms=708, plain_hca=708, protected_hca=0, usm_size=87634784,
            usm_chunks=10416, usm_aligned=1, usm_streams=3, usm_chunk_groups=9,
            usm_hca_ciph=0, parity_mismatches=0, errors=[]))
        self.assertEqual(summary, dict(metrics, version='4.6.4', catalog=pins['catalog'],
                                       metadata=pins['metadata'], dll_sha256=sha256(DLL.read_bytes()).hexdigest()))
        self.assertEqual({p.name for p in TARGET.iterdir()}, set(runtime.ARTIFACTS) | {'verified.json'})
        for path in [*TARGET.glob('*.json'), RECOVERY / 'audio_runtime_summary.json']:
            runtime.validate_json(json.loads(path.read_bytes()))
        for path in TARGET.glob('*.cs'):
            text = path.read_text('utf-8')
            runtime.validate_text(text)
            self.assertNotRegex(text, r'(?i)key|payload|hashset|cipher|encrypt|decrypt|token|auth|login')
        self.assertEqual((TARGET / 'CriFormats.cs').read_text('utf-8'), runtime.CRI_FORMATS)
        self.assertEqual((TARGET / 'CheckAudioRuntime.cs').read_bytes(),
                         (runtime.TEMPLATES / 'CheckAudioRuntime.cs.in').read_bytes())
        waves = [w for s in self.report['sheets'] for w in s['waveforms']]
        self.assertEqual(sum(w['awb_source'] == 'embedded' for w in waves), 359)
        self.assertEqual(sum(w['awb_source'] == 'external' for w in waves), 349)
        movie = self.report['usm']
        self.assertEqual([movie[k] for k in ('video_width', 'video_height', 'video_total_frames',
                         'framerate_n', 'framerate_d', 'audio_sample_rate', 'audio_channels',
                         'audio_total_samples')], [1600, 900, 4059, 30000, 1001, 48000, 2, 6497040])

    def test_table_mismatches(self):
        with self.assertRaises(ValueError):
            runtime.verify_report(self.db, {}, self.manifest)
        for field in [('acf_metadata', 1, 'row_count'), ('columns_match',), ('files', 0),
                      ('sheets', 0, 'awb_index'), ('sheets', 0, 'cues', 0),
                      ('sheets', 0, 'waveforms', 0, 'size'), ('usm', 'video_width'),
                      ('usm_streams', 1, 'filename'), ('usm_chunks', 2, 'total_bytes')]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                report = deepcopy(self.report)
                target = report
                for part in field[:-1]:
                    target = target[part]
                target[field[-1]] = -2
                runtime.verify_report(self.db, report, self.manifest)

    def test_pin_drift_after_staging(self):
        pins = runtime.read_pins()
        with patch.object(runtime, 'read_pins', side_effect=[pins, dict(pins, metadata='changed')]), \
                patch.object(runtime, 'publish_atomic_set') as publish:
            with self.assertRaisesRegex(ValueError, 'input pins'):
                runtime.build()
            publish.assert_not_called()


if __name__ == '__main__':
    unittest.main()
