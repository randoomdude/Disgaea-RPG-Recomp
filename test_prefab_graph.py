"""Check prefab graph extraction, publication, and the compiled archive verifier."""

from contextlib import closing
import csv
import gzip
import json
from pathlib import Path
import sqlite3
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import recover_prefab_graph as graph


class HierarchyTests(unittest.TestCase):
    def test_hierarchy_and_component_bijection(self):
        transforms = {10: graph.Transform(1, 0, 0, (12, 11)),
                      11: graph.Transform(2, 1, 10, ()), 12: graph.Transform(3, 1, 10, ())}
        self.assertEqual(graph.hierarchy(transforms), (1, 1, {12: 0, 11: 1}, {10: 0, 11: 1, 12: 1}))
        gos = {1: graph.GameObject('', 0, 0, 0, 1, (10, 20)),
               2: graph.GameObject('Child', 0, 0, 0, 1, (11,)),
               3: graph.GameObject(None, 1, 0, 0, 0, (12,))}
        owners = {10: 1, 11: 2, 12: 3, 20: 1, 21: 0}
        self.assertEqual(graph.component_links(gos, transforms, owners, {20: 0, 21: 1}),
                         ({10: 0, 20: 1, 11: 0, 12: 0}, {1: (10, 1), 2: (11, 0), 3: (12, 0)}))
        with self.assertRaisesRegex(ValueError, 'backref'):
            graph.component_links(gos, transforms, owners | {20: 2}, {20: 0})
        with self.assertRaisesRegex(ValueError, 'backref'):
            graph.component_links(gos | {1: gos[1]._replace(component_ids=(10, 20, 20))},
                                  transforms, owners, {20: 0})
        with self.assertRaisesRegex(ValueError, 'absent'):
            graph.component_links(gos, transforms, owners | {22: 3}, {})
        with self.assertRaisesRegex(ValueError, 'Parent-child'):
            graph.hierarchy(transforms | {10: transforms[10]._replace(children=(11, 11))})
        with self.assertRaisesRegex(ValueError, 'absent'):
            graph.hierarchy(transforms | {10: transforms[10]._replace(children=(11,))})

    def test_cycle_and_deep_tree(self):
        cycle = {10: graph.Transform(1, 0, 11, (11,)), 11: graph.Transform(2, 1, 10, (10,))}
        with self.assertRaisesRegex(ValueError, 'cycle'):
            graph.hierarchy(cycle)
        deep = {
            i: graph.Transform(-i, 0, i - 1, (i + 1,) if i < 1500 else ())
            for i in range(1, 1501)
        }
        self.assertEqual(graph.hierarchy(deep)[:2], (1, 1499))
        self.assertEqual(graph.hierarchy({}), (0, 0, {}, {}))

    def test_flags(self):
        self.assertEqual([graph.binary_flag(x) for x in (False, True, 0, 1)], [0, 1, 0, 1])
        for bad in (-1, 2, '1', None):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'binary flag'):
                graph.binary_flag(bad)


class PrivacyTests(unittest.TestCase):
    def test_redacts_names_and_bundle_paths(self):
        for value in ('App.Fuji.Dmm', 'Org.BouncyCastle', 'ShowLOGINModal', 'API_Token'):
            with self.subTest(value=value):
                self.assertEqual(graph.redact_name(value, ()), (None, 1))
                self.assertEqual(graph.redact_bundle(23, f'prefabs/{value}', ()), ('<redacted:prefab_23>', 1))
        self.assertEqual(graph.redact_name('', ()), ('', 0))
        self.assertEqual(graph.redact_bundle(23, 'prefabs/ordinary', ()), ('prefabs/ordinary', 0))

    def test_usernames_from_all_sources_and_short_boundaries(self):
        with patch.dict(graph.os.environ, {'USERNAME': 'EnvOnly', 'USER': 'Q'}, clear=True), \
             patch.object(graph.Path, 'home', return_value=Path('HomeOnly')), \
             patch.object(graph.getpass, 'getuser', return_value='XY'):
            usernames = graph.local_usernames()
        self.assertEqual(set(usernames), {'EnvOnly', 'Q', 'HomeOnly', 'XY'})
        for value in ('preENVONLYpost', 'prehomeonlyMORE', 'folder_q_name', '[xY]', 'prefabs/xy'):
            with self.subTest(value=value):
                self.assertEqual(graph.privacy_violation(value, usernames), 'local username')
        self.assertIsNone(graph.privacy_violation('prefabs/equinoxy', usernames))

    def test_absolute_paths(self):
        roots = ('etc home Users usr lib bin sbin srv var tmp opt root mnt workspace private '
                 'Volumes System Applications Library').split()
        for root in roots:
            with self.subTest(root=root):
                self.assertEqual(graph.privacy_violation(f'embedded="/{root}/local.dat"', ()), 'absolute path')
                self.assertEqual(graph.privacy_violation(f'/{root}', ()), 'absolute path')
                self.assertIsNone(graph.privacy_violation(f'prefabs/{root}/panel', ()))
        for value in (r'C:\Test\file', 'Q:/Test/file', r'\\machine-name\shared\file',
                      '//machine-name/shared/file', 'file:///content/test'):
            with self.subTest(value=value):
                self.assertEqual(graph.privacy_violation(value, ()), 'absolute path')


class InputTests(unittest.TestCase):
    def test_bundle_bytes_checks_magic_digest_and_location(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'prefabs').mkdir()
            path = root / 'prefabs' / 'example'
            raw = b'UnityFS\0fixture'
            path.write_bytes(raw)
            job = graph.BundleJob(0, 'prefabs/example', graph.sha(raw), len(raw), 1, {})
            self.assertEqual(graph.bundle_bytes(root, job), raw)
            with patch.object(graph.UnityPy, 'load') as load:
                with self.assertRaisesRegex(ValueError, 'digest'):
                    graph.extract_bundle(job._replace(digest='0' * 64), root, ())
                path.write_bytes(b'X' + raw[1:])
                with self.assertRaisesRegex(ValueError, 'header'):
                    graph.extract_bundle(job, root, ())
                with self.assertRaisesRegex(ValueError, 'Unsafe'):
                    graph.extract_bundle(job._replace(path='prefabs/../example'), root, ())
                load.assert_not_called()

    def test_pin_drift(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            metadata_path = root / 'il2cpp_data/Metadata/global-metadata.dat'
            metadata_path.parent.mkdir(parents=True)
            metadata_path.write_bytes(b'metadata')
            metadata = graph.file_digest(metadata_path)
            catalog_data = gzip.compress(json.dumps({'bundles': [
                {'name': 'masters/character', 'size': 1}, {'name': 'prefabs/example', 'size': 20},
            ]}).encode())
            catalog = graph.sha(catalog_data)
            (root / graph.CATALOG).write_bytes(catalog_data)
            code = dict(version=graph.VERSION, dmm_catalog=catalog, dmm_metadata_sha256=metadata)
            (root / 'code.json').write_text(json.dumps(code))
            summary = dict(catalog=catalog, metadata=metadata, bundles=1, target_components=1, errors=[])
            (root / 'prefab_summary.json').write_text(json.dumps(summary))
            digest = 'c' * 64
            with closing(sqlite3.connect(root / 'assets.sqlite3')) as db, db:
                db.execute('CREATE TABLE source(catalog TEXT)')
                db.execute('INSERT INTO source VALUES (?)', (catalog,))
                db.execute('CREATE TABLE bundles(bundle, digest, size, objects)')
                db.execute('INSERT INTO bundles VALUES (?,?,?,?)', ('prefabs/example', digest, 20, 3))
            with closing(sqlite3.connect(root / 'prefabs.sqlite3')) as db, db:
                db.execute('CREATE TABLE source(catalog TEXT, metadata TEXT)')
                db.execute('INSERT INTO source VALUES (?,?)', (catalog, metadata))
                db.execute('CREATE TABLE bundles(bundle, digest, game_components, ui_event_components)')
                db.execute('INSERT INTO bundles VALUES (?,?,?,?)', ('prefabs/example', digest, 1, 0))
                db.execute('CREATE TABLE components(bundle, id, game_object)')
                db.execute('INSERT INTO components VALUES (?,?,?)', ('prefabs/example', 12, 4))
            paths = dict(out_dir=root, dest_dir=root, data_dir=root, cache_dir=root)
            with patch.multiple(graph, EXPECTED_BUNDLES=1, EXPECTED_SCRIPT_BUNDLES=1, EXPECTED_TARGETS=1):
                pins = graph.read_pins(**paths)
                graph.verify_pins_unchanged(pins, **paths)
                with closing(sqlite3.connect(root / 'prefabs.sqlite3')) as db, db:
                    db.execute('UPDATE components SET game_object=5')
                with self.assertRaisesRegex(ValueError, 'drifted'):
                    graph.verify_pins_unchanged(pins, **paths)
                pins = graph.read_pins(**paths)
                (root / 'prefab_summary.json').write_text(json.dumps(summary | {'detail': 'changed'}))
                with self.assertRaisesRegex(ValueError, 'drifted'):
                    graph.verify_pins_unchanged(pins, **paths)
                (root / graph.CATALOG).write_bytes(b'changed')
                with self.assertRaisesRegex(ValueError, 'differs'):
                    graph.verify_pins_unchanged(pins, **paths)


class PublicationTests(unittest.TestCase):
    def test_rolls_back_if_last_replace_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stage, dest = root / 'stage', root / 'dest'
            (stage / graph.CS_DIR).mkdir(parents=True)
            (dest / graph.CS_DIR).mkdir(parents=True)
            db = Path(graph.DB_NAME)
            marker = Path(graph.CS_DIR) / 'verified.json'
            files = [db, Path(graph.CSV_NAME), Path(graph.SUMMARY_NAME), marker,
                     *(Path(graph.CS_DIR) / name for name in graph.CS_FILES)]
            for path in files:
                (stage / path).write_bytes(b'new')
            for path in (db, marker):
                (dest / path).write_bytes(b'old')
            replace = Path.replace

            def fail_last(source, target):
                if source == stage / marker:
                    raise OSError('simulated publication failure')
                return replace(source, target)

            (stage / 'prefab_graph.bin').touch()
            with self.assertRaisesRegex(ValueError, 'temporary'):
                graph.publish_graph(stage, dest)
            (stage / 'prefab_graph.bin').unlink()
            with patch.object(Path, 'replace', fail_last), self.assertRaisesRegex(OSError, 'simulated'):
                graph.publish_graph(stage, dest)
            self.assertEqual({path.relative_to(dest): path.read_bytes()
                              for path in dest.rglob('*') if path.is_file()}, {db: b'old', marker: b'old'})


class CompiledVerifierTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.stage = Path(temp.name)
        cls.dll = graph.build_csharp(cls.stage)
        cls.archive = cls.stage / 'fixture.bin'
        cls.root = (0, 1, '', 0, 0, 0, 1, 10, 2, 1)
        cls.child = (0, 2, None, 1, 0, 0, 1, 11, 1, 0)
        cls.root_transform = (0, 10, 1, 0, 0, -1, 1, 0)
        cls.child_transform = (0, 11, 2, 1, 10, 0, 0, 1)
        cls.transforms = {10: graph.Transform(1, 0, 0, (11,)), 11: graph.Transform(2, 1, 10, ())}
        cls.links = [(20, 1, 1, 0), (21, 0, -1, 1)]

    def slice(self, *, index=0, path='<redacted:prefab_0>', bundle_flag=1, gos=None, trs=None, links=None):
        return graph.encode_bundle(
            index, path, bundle_flag, [self.root, self.child] if gos is None else gos,
            [self.root_transform, self.child_transform] if trs is None else trs,
            self.transforms, self.links if links is None else links,
        )

    def run_verifier(self, blobs, args=('2', '2', '1', '2'), suffix=b'', marker=graph.ARCHIVE_MAGIC):
        raw = graph.ARCHIVE_HEADER.pack(marker, graph.ARCHIVE_VERSION, len(blobs))
        raw += b''.join(struct.pack('<i', len(blob)) + blob for blob in blobs) + suffix
        self.archive.write_bytes(raw)
        return subprocess.run(['dotnet', str(self.dll), str(self.archive), *args],
                              capture_output=True, text=True)

    def test_round_trip(self):
        empty = graph.encode_bundle(1, 'prefabs/material', 0, [], [], {}, [])
        result = self.run_verifier([self.slice(), empty])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), dict(
            bundles=2, game_objects=2, transforms=1, rect_transforms=1, roots=1, max_depth=1,
            monobehaviours=2, target_monobehaviours=1, roundtrip_bytes=self.archive.stat().st_size,
        ))

    def test_rejects_malformed_records(self):
        def field(row, index, value):
            return row[:index] + (value,) + row[index + 1:]

        samples = {
            'index': self.slice(index=2),
            'empty path': self.slice(path='', bundle_flag=0),
            'redacted path': self.slice(path='<redacted:prefab_9>'),
            'bundle flag': self.slice(bundle_flag=2),
            'name flag': self.slice(gos=[field(self.root, 3, 2), self.child]),
            'redacted name': self.slice(gos=[self.root, field(self.child, 2, 'visible')]),
            'rect flag': self.slice(trs=[self.root_transform, field(self.child_transform, 3, 2)]),
            'target flag': self.slice(links=[(20, 1, 1, 3), self.links[1]]),
            'owner': self.slice(trs=[field(self.root_transform, 2, 2), self.child_transform]),
            'sibling': self.slice(trs=[self.root_transform, field(self.child_transform, 5, 1)]),
            'depth': self.slice(trs=[self.root_transform, field(self.child_transform, 7, 2)]),
            'component order': self.slice(links=[(20, 1, -1, 0), self.links[1]]),
            'mono count': self.slice(gos=[field(self.root, 9, 0), self.child]),
            'short slice': self.slice()[:-1],
            'long slice': self.slice() + b'\0',
        }
        for label, blob in samples.items():
            with self.subTest(label=label):
                result = self.run_verifier([blob], ('1', '2', '1', '2'))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertTrue(result.stderr)

    def test_rejects_cycle_and_wrong_cli_totals(self):
        cycle = graph.encode_bundle(0, 'prefabs/cycle', 0, [self.root, self.child], [
            (0, 10, 1, 0, 11, 0, 1, 0), (0, 11, 2, 1, 10, 0, 1, 0),
        ], self.transforms | {11: graph.Transform(2, 1, 10, (10,))}, self.links)
        result = self.run_verifier([cycle], ('1', '2', '0', '2'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('cycle', result.stderr)
        for index in range(4):
            args = ['1', '2', '1', '2']
            args[index] = '999'
            with self.subTest(index=index):
                self.assertEqual(self.run_verifier([self.slice()], args).returncode, 1)
        self.assertEqual(self.run_verifier([self.slice()], ('1', '2', '1', '-2')).returncode, 2)
        self.assertEqual(self.run_verifier([self.slice()], ('1', '2', '1')).returncode, 2)
        self.assertEqual(self.run_verifier([self.slice()], ('1', '2', '1', '2'), suffix=b'X').returncode, 1)
        self.assertEqual(self.run_verifier([self.slice()], ('1', '2', '1', '2'), marker=b'TEST').returncode, 1)


class PublishedSnapshotTests(unittest.TestCase):
    def test_snapshot_integrity_totals_and_privacy(self):
        dest = graph.DEST
        if not (dest / graph.SUMMARY_NAME).exists():
            self.skipTest('Run recover_prefab_graph.py against the pinned snapshot to publish live artifacts')
        summary = json.loads((dest / graph.SUMMARY_NAME).read_text(encoding='utf-8'))
        cs = dest / graph.CS_DIR
        verified = json.loads((cs / 'verified.json').read_text(encoding='utf-8'))
        with closing(graph.readonly(dest / graph.DB_NAME)) as db, \
             (dest / graph.CSV_NAME).open(encoding='utf-8', newline='') as csv_file:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(db.execute('SELECT * FROM source').fetchall(), [
                tuple(summary[key] for key in ('catalog', 'metadata', 'version', 'prefabs_manifest_sha256')),
            ])
            fields = ','.join(graph.CSV_COLUMNS)
            reader = csv.reader(csv_file)
            self.assertEqual(tuple(next(reader)), graph.CSV_COLUMNS)
            rows = db.execute(f'SELECT {fields} FROM prefab_bundles ORDER BY bundle_idx')
            for index, (row, csv_row) in enumerate(zip(rows, reader, strict=True)):
                self.assertEqual(row[0], index)
                self.assertEqual(list(map(str, row)), csv_row)
            self.assertEqual(index + 1, graph.EXPECTED_BUNDLES)
            aggregates = [
                ('count(*)', 'bundles'), ('sum(game_objects = 0)', 'zero_go_bundles'),
                ('sum(target_monobehaviours > 0)', 'script_bearing_bundles'),
                ('max(max_depth)', 'max_depth'), ('sum(bundle_redacted)', 'redacted_bundle_paths'),
                *((f'sum({key})', key) for key in ('total_objects', 'game_objects', 'roots', 'transforms',
                   'rect_transforms', 'components', 'monobehaviours', 'target_monobehaviours', 'redacted_game_objects')),
            ]
            totals = db.execute('SELECT ' + ','.join(sql for sql, _ in aggregates) + ' FROM prefab_bundles').fetchone()
            self.assertEqual(totals, tuple(summary[key] for _, key in aggregates))
            self.assertEqual(db.execute('SELECT count(*), sum(count) FROM object_counts').fetchone(),
                             (summary['unique_object_types'], summary['total_objects']))
            self.assertEqual(db.execute("SELECT count(*), sum(name=''), sum(name_redacted) FROM game_objects").fetchone(),
                             (summary['game_objects'], summary['empty_named_game_objects'], summary['redacted_game_objects']))
            actual_ui = dict(db.execute('SELECT type_name, count(*) FROM ui_nodes GROUP BY type_name'))
            self.assertEqual(summary['ui_nodes'], {
                **{kind: actual_ui.get(kind, 0) for kind in graph.UI_TYPES}, 'total': sum(actual_ui.values()),
            })
            self.assertEqual(db.execute('SELECT sum(is_rect=0), sum(is_rect=1), sum(parent_id=0), max(depth) FROM transforms').fetchone(),
                             tuple(summary[key] for key in ('transforms', 'rect_transforms', 'roots', 'max_depth')))
        self.assertEqual(summary['errors'], [])
        for key in ('read_errors', 'parent_child_mismatches', 'cycles', 'component_backref_mismatches',
                    'target_parity_mismatches'):
            self.assertEqual(summary[key], 0)
        self.assertEqual(summary['bundles'], graph.EXPECTED_BUNDLES)
        self.assertEqual(summary['script_bearing_bundles'], graph.EXPECTED_SCRIPT_BUNDLES)
        self.assertEqual(summary['target_monobehaviours'], graph.EXPECTED_TARGETS)
        for field in ('catalog', 'metadata', 'version', *graph.REPORT_FIELDS[:-1]):
            self.assertEqual(verified[field], summary[field])
        self.assertEqual(verified['roundtrip_bytes'], summary['csharp_roundtrip_bytes'])
        self.assertGreater(verified['roundtrip_bytes'], 0)
        for key in ('bundles', 'game_objects', 'monobehaviours'):
            self.assertEqual(summary[f'csharp_verified_{key}'], verified[key])
        self.assertEqual(graph.file_digest(cs / 'PrefabGraph.dll'), verified['dll_sha256'])
        self.assertEqual(summary['csharp_dll_sha256'], verified['dll_sha256'])
        graph.scan_privacy(dest, graph.local_usernames())
        self.assertEqual(list(cs.rglob('*.bin')), [])
        self.assertEqual(list(dest.glob('prefab_graph.bin')), [])
        self.assertEqual(list(dest.glob('.prefab-graph-*/prefab_graph.bin')), [])


if __name__ == '__main__':
    unittest.main()
