"""Verify the staged archive, standalone .NET checker and publication together."""

from collections import Counter
from contextlib import closing
from dataclasses import replace
import getpass
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import recover_asset_runtime as runtime


INPUTS = runtime.Inputs()
RECOVERY = INPUTS.destination
PUBLISHED = RECOVERY / runtime.TARGET


class PrivacyTests(unittest.TestCase):
    def test_clean_import(self):
        subprocess.run([sys.executable, '-B', '-c',
                        "import sys, recover_asset_runtime; "
                        "assert not any(m.split('.')[0] == 'UnityPy' for m in sys.modules)"], check=True)

    def test_paths_and_template_continuations(self):
        privacy = runtime.Privacy(set())
        roots = ('etc home Users usr lib bin sbin srv var tmp opt root mnt workspace private '
                 'Volumes System Applications Library').split()
        paths = [r'C:\somewhere', 'Z:/somewhere', r'\\host\share', '//host/share',
                 'FILE:/somewhere', '/arbitrary/path']
        paths.extend(f'embedded/{root}/data' for root in roots)
        paths.extend(f'embedded\\{root}\\data' for root in roots)
        for text in paths:
            with self.subTest(text=text), self.assertRaises(ValueError):
                privacy.check(text, template=True)
        privacy.check('images/icons/{0:D2}/{1}', template=True)
        privacy.check('images/icons/123')

    def test_filtered_names_and_values(self):
        privacy = runtime.Privacy(set())
        for field in ('dll_sha256', 'constants_sha256', 'manifest_summary_sha256'):
            privacy.json({field: '001aa'})
            with self.assertRaises(ValueError):
                privacy.json({field: [field]})
        for text in ('other_dll_sha256', 'HashSet', 'Org.BouncyCastle', 'GameGuard', 'App.Fuji.Dmm',
                     'Unagi.Payment', 'key', 'sign', 'cert', 'license', 'encrypt', 'token', 'auth',
                     'secret', 'password', 'crypt', 'dpoint'):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    privacy.json({'nested': [{text: 0}]})
                with self.assertRaises(ValueError):
                    privacy.json({'nested': [text]})

    def test_all_username_sources_and_boundaries(self):
        with patch.object(Path, 'home', return_value=Path('Alice')), \
                patch.dict(os.environ, USERNAME='Bob', USER='Jo'), \
                patch.object(getpass, 'getuser', return_value='X'):
            privacy = runtime.Privacy()
            for text in ('aALICEb', 'abobb', '_JO_', 'x', 'Jo-title', 'asset_x'):
                with self.subTest(text=text), self.assertRaises(ValueError):
                    privacy.json({'nested': [text]})
            privacy.check('jolted-xylophone')
        with patch.object(getpass, 'getuser', side_effect=OSError):
            self.assertIsNone(runtime.safe_getpass_user())

    def test_dll_local_names_and_paths(self):
        privacy = runtime.Privacy({'Jo', 'X', 'Alice'})
        for text in ('preALICEpost', 'assets/jO/panel', 'rooted\\x', 'from/Jo',
                     'C:\\somewhere\\asset', '//host/share', 'thing/home/data', 'file:///local'):
            for encoded in (text.encode(), text.encode('utf-16-le'), b'\x00' + text.encode('utf-16-le')):
                with self.subTest(text=text, encoded=encoded), self.assertRaises(ValueError):
                    privacy.dll(encoded)
        privacy.dll(b'CombineJoValues\0assets/join/panel\0assets/x1/panel\0')


class InputTests(unittest.TestCase):
    def test_receipt_pin_drift(self):
        files = runtime.files_for(INPUTS)
        with TemporaryDirectory() as folder:
            altered = Path(folder) / 'paths_summary.json'
            report = json.loads(files['paths_summary'].read_bytes())
            report['constants_sha256'] = '0' * 64
            altered.write_text(json.dumps(report), encoding='utf-8')
            with patch.object(runtime, 'files_for', return_value={**files, 'paths_summary': altered}):
                with self.assertRaisesRegex(ValueError, 'resource path receipt pins'):
                    runtime.read_pins(INPUTS)

    def test_code_pin_drift(self):
        with TemporaryDirectory() as folder:
            out = Path(folder)
            code = json.loads((INPUTS.out / 'code.json').read_bytes())
            code['dmm_catalog'] = '0' * 64
            (out / 'code.json').write_text(json.dumps(code), encoding='utf-8')
            files = {**runtime.files_for(INPUTS), 'code': out / 'code.json'}
            with patch.object(runtime, 'files_for', return_value=files):
                with self.assertRaisesRegex(ValueError, 'Code snapshot pins'):
                    runtime.read_pins(replace(INPUTS, out=out))

    def test_database_drift_during_staging(self):
        with TemporaryDirectory() as folder:
            db = Path(folder) / 'input.sqlite3'
            db.write_bytes(b'first version')
            files = {'manifest_db': db}
            fingerprints = {'manifest_db': runtime.stable_file(db, database=True)}
            db.write_bytes(b'second version')
            with self.assertRaisesRegex(ValueError, 'Input changed while staging'):
                runtime.verify_unchanged(files, fingerprints)
            db.with_name(db.name + '-wal').write_bytes(b'incomplete')
            with self.assertRaisesRegex(ValueError, 'nonempty journal'):
                runtime.stable_file(db, database=True)


class RuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.stage = Path(temp.name)
        cls.dll = runtime.compile_runtime(cls.stage)

    def setUp(self):
        self.archive = self.stage / runtime.ARCHIVE
        self.addCleanup(self.archive.unlink, missing_ok=True)

    def encode(self, paths=(), sizes=None, edges=(), templates=(), matches=(), sprites=(),
               textures=(), fonts=(), degree_override=None):
        sizes = [1] * len(paths) if sizes is None else sizes
        outgoing = Counter(source for source, _ in edges)
        incoming = Counter(target for _, target in edges)
        with self.archive.open('wb') as stream:
            stream.write(runtime.HEADER)
            writer = runtime.ArchiveWriter(stream, runtime.Privacy(set()))
            bundles = [(i, p, sizes[i], 'images', outgoing[i], incoming[i], 0)
                       for i, p in enumerate(paths)]
            if degree_override is not None:
                i, out_count, in_count = degree_override
                bundles[i] = (*bundles[i][:4], out_count, in_count, 0)
            writer.rows(len(bundles), bundles, writer.bundle)
            writer.rows(len(edges), edges, lambda row: writer.pack('ii', *row))
            writer.rows(len(templates), templates, writer.template)
            writer.rows(len(matches), matches, writer.match)
            writer.rows(len(sprites), sprites, lambda row: writer.pack('iiq7d', *row))
            writer.rows(len(textures), textures, lambda row: writer.pack('iiqiii', *row))

            def font(row):
                bundle, obj, atlas = row
                writer.pack('iq', bundle, obj)
                writer.text(None)
                writer.pack('iiiiiq', 0, 80, 0, 1, 0, atlas)

            writer.rows(len(fonts), fonts, font)
            for _ in range(4):
                writer.pack('i', 0)

    def inspect(self, status):
        proc = subprocess.run(['dotnet', str(self.dll), str(self.archive)], capture_output=True)
        self.assertEqual(status, proc.returncode, proc.stderr.decode(errors='replace'))
        if status == 2:
            self.assertEqual((b'', b''), (proc.stdout, proc.stderr))
            return None
        result = json.loads(proc.stdout)
        self.assertEqual(self.archive.stat().st_size, result['roundtrip_bytes'])
        runtime.Privacy().json(result)
        return result

    def test_cycle_detection(self):
        self.encode(paths=('a0', 'a1', 'a2', 'isolated'), edges=((0, 1), (1, 0), (1, 2)))
        report = self.inspect(1)
        self.assertEqual(1, report['dag_cycles'])
        self.assertEqual(3, report['dag_unordered_nodes'])
        self.assertEqual(['dependency_cycle'], report['errors'])

    def test_dependency_endpoint_and_degree_errors(self):
        self.encode(paths=('a0', 'a1'), edges=((0, 9), (0, 1), (0, 1)), degree_override=(1, 0, 4))
        report = self.inspect(1)
        expected = dict(missing_dep_targets=1, duplicate_edges=1, dag_cycles=0,
                        out_dep_mismatches=1, in_dep_mismatches=1, parity_mismatches=2)
        self.assertEqual(expected, {name: report[name] for name in expected})

    def test_transitive_budget_deduplicates_shared_and_direct_dependencies(self):
        self.encode(paths=('a0', None, 'a2', 'a3', 'a4', 'a5', 'empty'),
                    sizes=[800, 20, 30, 70, 900, 200, 700],
                    edges=((0, 1), (0, 2), (0, 3), (1, 3), (2, 3), (4, 5)))
        report = self.inspect(0)
        expected = dict(dag_cycles=0, dag_active_nodes=6, dag_unordered_nodes=0, max_transitive_deps=3,
                        max_transitive_bytes=200, redacted_bundle_paths=1, missing_dep_targets=0,
                        out_dep_mismatches=0, in_dep_mismatches=0, parity_mismatches=0)
        self.assertEqual(expected, {name: report[name] for name in expected})
        self.encode(paths=('a0', None, 'a2', 'a3'), sizes=[800, 20, 30, 70],
                    edges=((0, 1), (0, 2), (0, 3), (1, 3), (2, 3)))
        self.assertEqual(120, self.inspect(0)['max_transitive_bytes'])

    def test_prefix_index_matches_reference_shapes(self):
        paths = ('images/icon/star', 'images/star_07/12', 'images/item{bad}',
                 'set7/alpha', 'images/bcde', 'images/check/lime', 'images/check/',
                 'Images/icon/star', None)
        templates = ((0, 'images/icon/star', 0, 1), (1, 'images/icon/{0}', 1, 2),
                     (2, 'images/{0}_{1:D2}/{0}', 3, 1), (3, 'images/item{bad}', 0, 1),
                     (4, 'set{0}/{1}', 2, 1), (5, 'images/b{0}{1}', 2, 1),
                     (6, 'images/check/{0:0/0}', 1, 1), (7, None, 1, 1))
        matches = ((0, 0, None, None, 0), (0, 1, 'star', None, 0), (1, 2, 'star', '07', 0),
                   (2, 3, None, None, 0), (3, 4, '7', 'alpha', 0), (4, 5, 'cd', 'e', 0),
                   (5, 6, 'lime', None, 0), (8, 1, None, None, 0), (8, 7, None, None, 0))
        self.encode(paths=paths, templates=templates, matches=matches)
        report = self.inspect(0)
        expected = dict(templates_total=8, templates_matched=7, bundles_matched=6, template_match_rows=7,
                        redacted_templates=1, redacted_matched_bundles=1, redacted_matched_templates=2,
                        redacted_only_matched_templates=1, redacted_template_match_rows=2,
                        source_bundles_matched=7, source_templates_matched=8, source_template_match_rows=9)
        self.assertEqual(expected, {name: report[name] for name in expected})

    def test_template_parity_compares_captures_and_unexpected_matches(self):
        self.encode(paths=('images/icon/pale', 'images/icon/bright'),
                    templates=((0, 'images/icon/{0}', 1, 1),), matches=((0, 0, 'wrong', None, 0),))
        report = self.inspect(1)
        self.assertEqual(2, report['parity_mismatches'])
        self.assertEqual(['template_parity'], report['errors'])

    def test_invalid_sprite_and_texture_dimensions(self):
        self.encode(paths=('images/example',),
                    sprites=((0, 0, 10, 0, 0, 0, 2, .5, .5, 100),
                             (1, 0, 11, 0, 0, 2, 2, .5, float('nan'), 100)),
                    textures=((0, 0, 10, 4, 0, 3), (2, 0, 11, 0, 0, 4)))
        report = self.inspect(1)
        self.assertEqual((1, 1, 2), (report['invalid_dim_sprites'], report['non_finite_sprites'],
                                     report['invalid_dim_textures']))
        self.assertEqual(['sprite_geometry', 'texture_dimensions'], report['errors'])
        with self.assertRaisesRegex(ValueError, 'Asset archive verification failed'):
            runtime.run_runtime(self.dll, self.archive)

    def test_zero_texture_requires_a_legacy_atlas_reference(self):
        self.encode(paths=('fonts/example',), textures=((2, 0, 12, 0, 0, 4),), fonts=((0, 10, 12),))
        report = self.inspect(0)
        self.assertEqual((1, 0, 1), (report['empty_legacy_atlas_textures'],
                                     report['invalid_dim_textures'], report['fonts_total']))
        self.encode(paths=('fonts/example',), textures=((2, 0, 12, 0, 2, 4),), fonts=((0, 10, 12),))
        self.assertEqual(1, self.inspect(1)['invalid_dim_textures'])

    def test_malformed_archives(self):
        self.encode(paths=('images/a0',))
        good = self.archive.read_bytes()
        variant = {
            'header': b'x' + good[1:], 'truncated': good[:-1], 'extra': good + b'\0',
            'negative_count': good[:8] + struct.pack('<i', -1) + good[12:],
            'oversized_count': good[:8] + struct.pack('<i', 2**31 - 1) + good[12:],
            'negative_length': good[:16] + struct.pack('<i', -2) + good[20:],
            'invalid_utf8': good[:20] + b'\xff' + good[21:],
        }
        for label, payload in variant.items():
            with self.subTest(label=label):
                self.archive.write_bytes(payload)
                self.inspect(2)

    def test_reproducible_build(self):
        with TemporaryDirectory() as directory:
            second = runtime.compile_runtime(Path(directory))
            self.assertEqual(self.dll.read_bytes(), second.read_bytes())
            self.assertEqual(self.dll.read_bytes(), (PUBLISHED / runtime.DLL).read_bytes())

    def test_atomic_publication_rolls_back_and_rejects_archive(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            stage, recovery = root / 'stage', root / 'recovery'
            target = recovery / runtime.TARGET
            stage.mkdir()
            target.mkdir(parents=True)
            for name in (runtime.SOURCE, runtime.CHECK, runtime.PROJECT, runtime.DLL, runtime.CONFIG):
                shutil.copyfile(self.stage / name, stage / name)
            summary = {'dll_sha256': runtime.stable_file(stage / runtime.DLL)}
            (target / runtime.DLL).write_bytes(b'previous dll')
            (target / 'verified.json').write_bytes(b'previous receipt')
            (recovery / runtime.SUMMARY).write_bytes(b'previous summary')

            (stage / runtime.ARCHIVE).touch()
            with self.assertRaisesRegex(ValueError, 'Temporary asset archive is present'):
                runtime.publish(stage, recovery, summary, runtime.Privacy())
            (stage / runtime.ARCHIVE).unlink()

            original = Path.replace

            def interrupted(path, destination):
                if path == stage / runtime.SUMMARY:
                    raise OSError('injected publication failure')
                return original(path, destination)

            with patch.object(Path, 'replace', interrupted):
                with self.assertRaisesRegex(OSError, 'injected publication failure'):
                    runtime.publish(stage, recovery, summary, runtime.Privacy())
            self.assertEqual({'verified.json', runtime.DLL}, {p.name for p in target.iterdir()})
            self.assertEqual(b'previous dll', (target / runtime.DLL).read_bytes())
            self.assertEqual(b'previous receipt', (target / 'verified.json').read_bytes())
            self.assertEqual(b'previous summary', (recovery / runtime.SUMMARY).read_bytes())
            self.assertEqual({runtime.TARGET, runtime.SUMMARY}, {p.name for p in recovery.iterdir()})

    def test_live_parity_and_published_receipts(self):
        published = (RECOVERY / runtime.SUMMARY).read_bytes()
        self.assertEqual(published, (PUBLISHED / 'verified.json').read_bytes())
        self.assertEqual(set(runtime.ARTIFACTS), {p.name for p in PUBLISHED.iterdir()})
        self.assertFalse((RECOVERY / runtime.ARCHIVE).exists())
        summary = json.loads(published)
        self.assertEqual(runtime.stable_file(PUBLISHED / runtime.DLL), summary['dll_sha256'])
        privacy = runtime.Privacy()
        privacy.json(summary)
        privacy.dll((PUBLISHED / runtime.DLL).read_bytes())

        files, fingerprints, source, manifest = runtime.read_pins(INPUTS)
        additional = runtime.write_archive(self.archive, files, fingerprints, source, manifest, privacy)
        actual = runtime.run_runtime(PUBLISHED / runtime.DLL, self.archive, privacy)
        self.assertEqual(summary, dict(actual, **source, **additional, dll_sha256=summary['dll_sha256']))
        self.assertEqual(runtime.EXPECTED, {name: actual[name] for name in runtime.EXPECTED})
        self.assertEqual((186, 26900448), (actual['max_transitive_deps'], actual['max_transitive_bytes']))
        with closing(runtime.readonly(files['manifest_db'])) as db:
            concealed = {bundle for bundle, in db.execute('SELECT bundle FROM manifest')
                         if not privacy.permits(bundle)}
        with closing(runtime.readonly(files['paths_db'])) as db:
            matches = list(db.execute('SELECT bundle,owner,field FROM bundle_matches'))
        private = [row for row in matches if row[0] in concealed]
        public = [row for row in matches if row[0] not in concealed]
        self.assertEqual(len(concealed), actual['redacted_bundle_paths'])
        self.assertEqual((len(private), len({row[0] for row in private}), len({row[1:] for row in private})),
                         (actual['redacted_template_match_rows'], actual['redacted_matched_bundles'],
                          actual['redacted_matched_templates']))
        self.assertEqual((len(public), len({row[0] for row in public}), len({row[1:] for row in public})),
                         (actual['template_match_rows'], actual['bundles_matched'], actual['templates_matched']))


if __name__ == '__main__':
    unittest.main()
