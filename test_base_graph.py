"""Synthetic and live checks for the pinned base player graph."""
from collections import Counter
from contextlib import closing
import csv
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import recover_base_graph as graph
from snapshot import sha


class PrivacyTests(unittest.TestCase):
    def test_env_only_and_embedded_usernames(self):
        with patch.object(graph.getpass, 'getuser', side_effect=OSError), \
                patch.object(Path, 'home', return_value=Path('OtherHome')), \
                patch.dict(os.environ, {'USERNAME': 'Al', 'USER': 'ExampleUser'}, clear=True):
            self.assertEqual(graph.local_usernames(), ('Al', 'ExampleUser', 'OtherHome'))
            users = graph.local_usernames()
        for value in ('xEXAMPLEUSERy', 'otherHOMEbuild', 'user_al_log', 'x/AL/y', 'al'):
            with self.subTest(value=value):
                self.assertEqual(graph.redact_text(value, users), (None, 1))
        for value in ('alphabet', 'equal', 'Alpha'):
            self.assertEqual(graph.redact_text(value, users), (value, 0))
        with patch.object(graph.getpass, 'getuser', return_value='Q'), \
                patch.object(Path, 'home', side_effect=RuntimeError), \
                patch.dict(os.environ, {}, clear=True):
            self.assertEqual(graph.local_usernames(), ('Q',))
        self.assertEqual(graph.redact_text('a_q_b', ('Q',)), (None, 1))
        self.assertEqual(graph.redact_text('aQa', ('Q',)), ('aQa', 0))
        self.assertEqual(graph.redact_text('éAlé', ('Al',)), ('éAlé', 0))

    def test_private_paths_and_sensitive_names(self):
        for path in ('/etc/project', '/usr/bin/game', 'loc=/Library/something', '/Volumes/drive',
                     '/srv/app', '/sbin/app', '/Applications/myApp', 'file:///private/tmp/game',
                     r'C:\folder\game', r'\\host\folder\game', '//host/folder/game',
                     '/USR/share', 'GameGuardNode', 'RootHash'):
            with self.subTest(path=path):
                self.assertEqual(graph.redact_text(path, ()), (None, 1))
        self.assertEqual(graph.redact_text('BattleCanvas', ()), ('BattleCanvas', 0))

    def test_external_allowlist_and_redaction(self):
        for path in ('Library/unity default resources', 'Resources/unity_builtin_extra',
                     'sharedassets69.assets', 'resources.assets', 'globalgamemanagers.assets'):
            with self.subTest(path=path):
                self.assertEqual(graph.redact_external(path, ()), (path, 0))
        for path in ('', '../resources.assets', '/usr/resources.assets', 'Resources/arbitrary',
                     'resources.assets\n', 'sharedassets１２.assets', 'sharedassets70.assets',
                     'file:///resources.assets'):
            with self.subTest(path=path):
                self.assertEqual(graph.redact_external(path, ()), (None, 1))
        self.assertEqual(graph.redact_external('resources.assets', ('sources',)), (None, 1))

    def test_scan_dll_rejects_short_username_path_segments(self):
        with tempfile.TemporaryDirectory() as tmp:
            dll = Path(tmp) / 'sample.dll'
            dll.write_bytes(b'\x00get_X\x00<X>k__BackingField\x00'
                            + '\\A(?:Library/unity default resources)'.encode('utf-16le'))
            graph.scan_dll(dll, ('a', 'x'))
            for payload, users in (
                (b'\x00Users/a/proj\x00', ('a',)),
                ('Users/a/proj'.encode('utf-16le'), ('a',)),
                (b'\x00home\\ab\\repo\x00', ('ab',)),
                (b'\x00dir/x\x00', ('x',)),
            ):
                dll.write_bytes(payload)
                with self.subTest(payload=payload, users=users), \
                        self.assertRaisesRegex(ValueError, 'Privacy violation'):
                    graph.scan_dll(dll, users)

    def test_report_compares_values_and_types_for_every_field(self):
        totals = dict.fromkeys(graph.REPORT_FIELDS, 1)
        self.assertEqual(graph.verify_report(dict(totals), totals), totals)
        for field in graph.REPORT_FIELDS:
            for value in (2, True, 1.0):
                with self.subTest(field=field, value=value):
                    with self.assertRaisesRegex(ValueError, f'mismatch for {field}'):
                        graph.verify_report(dict(totals, **{field: value}), totals)
            incomplete = dict(totals)
            incomplete.pop(field)
            with self.assertRaisesRegex(ValueError, 'report fields'):
                graph.verify_report(incomplete, totals)
        with self.assertRaisesRegex(ValueError, 'report fields'):
            graph.verify_report(dict(totals, extra=1), totals)


class InputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.paths = (self.root,) * 4
        metadata = self.root / 'il2cpp_data/Metadata/global-metadata.dat'
        metadata.parent.mkdir(parents=True)
        metadata.write_bytes(b'metadata')
        self.catalog = self.root / graph.CATALOG
        self.catalog.parent.mkdir(parents=True, exist_ok=True)
        self.catalog.write_bytes(b'catalog')
        self.code_path = self.root / 'code.json'
        self.code = dict(version=graph.VERSION, dmm_catalog=sha(b'catalog'),
                         dmm_metadata_sha256=sha(b'metadata'))
        self.code_path.write_text(json.dumps(self.code), encoding='utf-8')
        self.db_path = self.root / graph.base.DB_NAME
        with closing(sqlite3.connect(self.db_path)) as db:
            db.executescript(graph.base.SCHEMA)
            db.execute('INSERT INTO source VALUES (?,?,?)',
                       (self.code['dmm_catalog'], self.code['dmm_metadata_sha256'], graph.VERSION))
            for file in graph.BASE_FILES:
                raw = file.encode()
                (self.root / file).write_bytes(raw)
                db.execute('INSERT INTO files VALUES (?,?,?,0)', (file, len(raw), sha(raw)))
            db.commit()

    def test_manifest_digest_pins_all_files_in_allowlist_order(self):
        pins = graph.read_pins(*self.paths)
        self.assertEqual(len(pins.files), 75)
        triples = [(i, file, sha(file.encode())) for i, file in enumerate(graph.BASE_FILES)]
        self.assertEqual(pins.manifest_digest, sha(json.dumps(triples, separators=(',', ':')).encode()))
        self.assertEqual(list(graph.read_verified_files(pins, self.root)), list(graph.BASE_FILES))
        graph.verify_pins_unchanged(pins, *self.paths)

    def test_digest_mismatch_on_last_json_stops_before_unity_parse(self):
        file = graph.JSON_MANIFESTS[-1]
        (self.root / file).write_bytes(b'X' * len(file))
        with patch.object(graph.UnityPy, 'load') as parse, \
                self.assertRaisesRegex(ValueError, 'digest or size mismatch at index 74'):
            graph.build(*self.paths)
        parse.assert_not_called()

    def test_code_and_source_pin_mismatch(self):
        self.code_path.write_text(json.dumps(dict(self.code, version='4.6.5')), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'version'):
            graph.read_pins(*self.paths)
        self.code_path.write_text(json.dumps(self.code), encoding='utf-8')
        self.catalog.write_bytes(b'different catalog')
        with self.assertRaisesRegex(ValueError, 'Catalog or metadata'):
            graph.read_pins(*self.paths)
        self.catalog.write_bytes(b'catalog')
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE source SET metadata='different metadata'")
        with self.assertRaisesRegex(ValueError, 'source mismatch'):
            graph.read_pins(*self.paths)

    def test_after_staging_detects_updated_inventory_and_file_drift(self):
        initial = graph.read_pins(*self.paths)
        target = self.root / graph.BASE_FILES[0]
        target.write_bytes(b'replacement')
        with self.assertRaisesRegex(ValueError, 'Base file digest'):
            graph.verify_pins_unchanged(initial, *self.paths)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute('UPDATE files SET bytes=?,sha256=? WHERE file=?',
                       (len(b'replacement'), sha(b'replacement'), target.name))
        with self.assertRaisesRegex(ValueError, 'pins drifted'):
            graph.verify_pins_unchanged(initial, *self.paths)

    def test_allowlist_rejects_inventory_extra_file_before_read(self):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute('UPDATE files SET file=? WHERE file=?', ('unexpected.json', graph.BASE_FILES[0]))
        with patch.object(graph.base, 'read_base') as read, \
                self.assertRaisesRegex(ValueError, 'allowlist mismatch'):
            graph.build(*self.paths)
        read.assert_not_called()

    def test_parity_detects_raw_difference_before_redaction(self):
        script = ('GameAssembly', 'PlayerClass', '12' * 16)
        obj = Mock(path_id=3, byte_size=56)
        header = Mock()
        header.m_GameObject.m_FileID, header.m_GameObject.m_PathID = 0, 1
        header.m_Script.m_FileID, header.m_Script.m_PathID = 0, 7
        header.m_Enabled = 1
        args = ('resources.assets', obj, header, (), {'resources.assets': {7: script}}, {}, {1: 'Root'})
        correct = (1, 'Root', 1, *script, 56, 'unverified hash')
        with patch.object(graph.base, 'decode_component', return_value=(script[2], 'unverified hash', None)), \
                patch.object(graph, 'redact_text', wraps=graph.redact_text) as redact:
            with self.assertRaisesRegex(ValueError, 'parity mismatch'):
                graph.mono_record(*args, (1, 'Root', 1, *script, 55, 'unverified hash'), ('GameAssembly',))
            redact.assert_not_called()
            self.assertEqual(graph.mono_record(*args, correct, ('GameAssembly',)),
                             (1, ('unverified_layout', None, 'PlayerClass', 1, 0)))


class PublicationTests(unittest.TestCase):
    def test_one_atomic_set_rolls_back_all_outputs_when_summary_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stage, dest = root / 'stage', root / 'dest'
            stage.mkdir()
            (dest / graph.CS_DIR).mkdir(parents=True)
            items = [(n, dest / graph.CS_DIR / n) for n in graph.CS_FILES]
            items.extend((n, dest / n) for n in (graph.DB_NAME, graph.CSV_NAME, graph.SUMMARY_NAME))
            for name, target in items:
                (stage / name).write_bytes(b'new')
                if name != graph.CSV_NAME:
                    target.write_bytes(b'old')
            archive = stage / graph.ARCHIVE_NAME
            archive.write_bytes(b'temporary')
            with self.assertRaisesRegex(ValueError, 'must be deleted'):
                graph.publish_graph(stage, dest)
            archive.unlink()

            original = Path.replace
            observed = []

            def fail_summary(src, dst):
                if src.parent == stage:
                    observed.append(Path(dst))
                    if src.name == graph.SUMMARY_NAME:
                        raise OSError('simulated publication failure')
                return original(src, dst)

            with patch.object(Path, 'replace', fail_summary), \
                    self.assertRaisesRegex(OSError, 'simulated publication failure'):
                graph.publish_graph(stage, dest)
            self.assertEqual(observed, [path for _, path in items])
            for name, target in items:
                if name == graph.CSV_NAME:
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(target.read_bytes(), b'old')
            self.assertEqual(list(dest.rglob('*.bak')), [])


def fixture():
    rows = {
        'game_objects': [(0, 1, 'Root', 0, 0, 0, 1, 10, 2, 1),
                         (0, 2, 'Child', 0, 0, 0, 1, 20, 1, 0)],
        'transforms': [(0, 10, 1, 0, 0, -1, 1, 0, *(0.0,) * 16),
                       (0, 20, 2, 1, 10, 0, 0, 1, *(0.0,) * 16)],
        'components': [(0, 10, 'Transform', 1, 0, None, None, None, 0, 0),
                       (0, 20, 'RectTransform', 2, 0, None, None, None, 0, 0),
                       (0, 30, 'MonoBehaviour', 1, 1, 'decoded', 'GameAssembly', 'Behaviour', 0, 0)],
        'externals': [(0, 1, 'resources.assets', 0)],
    }
    return rows, ({1: [10, 30], 2: [20]}, {10: [20], 20: []})


def archive_bytes(rows=None, links=None, index=0, path='globalgamemanagers.assets',
                  roots=1, depth=1, include_empty=False):
    if rows is None:
        rows, links = fixture()
    raw = bytearray(struct.pack('<4sIi', graph.ARCHIVE_MAGIC, graph.ARCHIVE_VERSION, 1 + include_empty))
    graph.append_file_binary(raw, (index, path, 0, '', 0, 1, 0, 2, roots, depth), rows, links)
    if include_empty:
        empty = {table: [] for table in rows}
        graph.append_file_binary(raw, (1, 'globalgamemanagers', 0, '', 0, 1, 0, 0, 0, 0),
                                 empty, ({}, {}))
    return bytes(raw)


DLL = graph.DEST / graph.CS_DIR / 'BaseGraph.dll'


@unittest.skipUnless(DLL.is_file(), 'Run recover_base_graph.py to build the local verifier')
class CSharpTests(unittest.TestCase):
    def run_checker(self, raw):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'fixture.bin'
            path.write_bytes(raw)
            return subprocess.run(['dotnet', str(DLL), str(path)], env=graph.dotnet_env(),
                                  capture_output=True, text=True, timeout=20)

    def assert_rejected(self, raw, message):
        proc = self.run_checker(raw)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn(message, proc.stderr)
        self.assertEqual(proc.stdout, '')

    def test_roundtrip_empty_file_and_valid_redaction(self):
        rows, links = fixture()
        rows['game_objects'][0] = (0, 1, None, 1, 0, 0, 1, 10, 2, 1)
        rows['externals'][0] = (0, 1, None, 1)
        rows['components'][-1] = (0, 30, 'MonoBehaviour', 1, 1, 'decoded', None, 'Behaviour', 1, 0)
        rows['components'].extend([
            (0, 40, 'MonoBehaviour', None, None, 'excluded', None, None, 0, 0),
            (0, 41, 'MonoBehaviour', None, None, 'unverified_layout', None, None, 0, 0),
            (0, 42, 'MonoBehaviour', None, None, 'unverified_layout', 'GameAssembly', 'Behaviour', 0, 0),
        ])
        raw = archive_bytes(rows, links, path=None, include_empty=True)
        proc = self.run_checker(raw)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        expected = dict(files=2, game_objects=2, transforms=1, rect_transforms=1, roots=1,
                        max_depth=1, components=6, monobehaviours=4, externals=1, roundtrip_bytes=len(raw))
        self.assertEqual(json.loads(proc.stdout), expected)

    def test_rejects_malformed_headers_and_paths(self):
        valid = archive_bytes()
        cases = [
            (b'BAD!' + valid[4:], 'archive header'),
            (valid[:8] + struct.pack('<i', -1) + valid[12:], 'archive item count'),
            (valid + b'x', 'Trailing archive bytes'),
            (valid.replace(b'Root', b'\xffoot', 1), 'Unable to translate bytes'),
            (archive_bytes(index=1), 'Non-contiguous base file index'),
            (archive_bytes(path=''), 'Empty base file path'),
            (archive_bytes(path='<redacted:file_9>'), 'Invalid base file path'),
            (archive_bytes(path='/usr/resources.assets'), 'Invalid base file path'),
        ]
        for raw, message in cases:
            with self.subTest(message=message):
                self.assert_rejected(raw, message)
        self.assertEqual(self.run_checker(valid[:-1]).returncode, 1)

    def test_rejects_bad_flags_status_and_script_coherence(self):
        cases = [
            ('game_objects', 0, {3: 2}, 'Invalid NameRedacted'),
            ('game_objects', 0, {2: None}, 'Inconsistent GameObject name'),
            ('game_objects', 0, {3: 1}, 'Inconsistent GameObject name'),
            ('game_objects', 0, {6: 2}, 'Invalid IsActive'),
            ('transforms', 1, {3: 2}, 'Invalid IsRect'),
            ('components', 0, {5: 'decoded'}, 'stray MonoBehaviour metadata'),
            ('components', 0, {6: 'GameAssembly'}, 'stray MonoBehaviour metadata'),
            ('components', 0, {7: 'Behaviour'}, 'stray MonoBehaviour metadata'),
            ('components', 2, {5: 'unknown'}, 'Invalid MonoBehaviour status'),
            ('components', 2, {5: 'unverified hash'}, 'Invalid MonoBehaviour status'),
            ('components', 2, {6: None}, 'Invalid MonoBehaviour assembly or class'),
            ('components', 2, {7: None}, 'Invalid MonoBehaviour assembly or class'),
            ('components', 2, {5: 'excluded'}, 'Invalid MonoBehaviour assembly or class'),
            ('components', 2, {5: 'unverified_layout', 6: None}, 'Invalid MonoBehaviour assembly or class'),
            ('components', 2, {8: 2}, 'Invalid MonoBehaviour redaction flag'),
            ('components', 2, {8: 1}, 'Redacted MonoBehaviour retains text'),
            ('externals', 0, {1: 2}, 'Non-contiguous external file ID'),
            ('externals', 0, {2: '../resources.assets'}, 'Invalid external path'),
        ]
        for table, index, changes, message in cases:
            with self.subTest(table=table, changes=changes):
                rows, links = fixture()
                row = list(rows[table][index])
                for column, value in changes.items():
                    row[column] = value
                rows[table][index] = tuple(row)
                self.assert_rejected(archive_bytes(rows, links), message)

    def test_rejects_component_and_hierarchy_inconsistencies(self):
        cases = [
            ('transforms', 1, {2: 1}, 'Transform owner backreference mismatch'),
            ('transforms', 1, {5: 1}, 'Parent-child backreference mismatch'),
            ('transforms', 1, {7: 0}, 'Transform depth mismatch'),
            ('components', 1, {2: 'Transform'}, 'Transform component owner or type mismatch'),
            ('components', 2, {3: 2}, 'Component owner or order backreference mismatch'),
            ('components', 2, {4: 0}, 'Component owner or order backreference mismatch'),
            ('game_objects', 0, {9: 0}, 'GameObject MonoBehaviour count mismatch'),
        ]
        for table, index, changes, message in cases:
            with self.subTest(table=table, changes=changes):
                rows, links = fixture()
                row = list(rows[table][index])
                for column, value in changes.items():
                    row[column] = value
                rows[table][index] = tuple(row)
                self.assert_rejected(archive_bytes(rows, links), message)
        self.assert_rejected(archive_bytes(roots=2), 'Root count mismatch')
        self.assert_rejected(archive_bytes(depth=3), 'Maximum depth mismatch')
        rows, links = fixture()
        first, second = map(list, rows['transforms'])
        first[4:6] = (20, 0)
        second[6] = 1
        rows['transforms'] = [tuple(first), tuple(second)]
        links[1][20].append(10)
        self.assert_rejected(archive_bytes(rows, links, roots=0), 'Unreachable or cyclic Transform')


@unittest.skipUnless((graph.DEST / graph.SUMMARY_NAME).is_file(), 'Base graph outputs are unavailable')
class LiveTests(unittest.TestCase):
    def test_db_csv_json_and_compiled_report_agree(self):
        dest = graph.DEST
        summary = json.loads((dest / graph.SUMMARY_NAME).read_bytes())
        verified = json.loads((dest / graph.CS_DIR / 'verified.json').read_bytes())
        pins = graph.read_pins()
        self.assertEqual(summary['base_manifest_sha256'], pins.manifest_digest)
        for key, value in graph.EXPECTED_COUNTS.items():
            self.assertEqual(summary[key], value)
        self.assertEqual(summary['ui_nodes'], dict(graph.EXPECTED_UI, total=948))
        self.assertEqual(summary['errors'], [])
        for key in graph.ZERO_ERROR_FIELDS:
            self.assertEqual(summary[key], 0)
        for key in ('catalog', 'metadata', 'version', 'base_manifest_sha256'):
            self.assertEqual(summary[key], verified[key])
        self.assertEqual((summary['roots'], summary['max_depth'], summary['components'],
                          summary['external_entries'], summary['unique_object_types']), (79, 19, 60_837, 324, 43))
        self.assertEqual(summary['csharp_dll_sha256'], graph.file_digest(DLL))
        self.assertEqual(summary['csharp_dll_sha256'], verified['dll_sha256'])
        expected_report = {key: summary[key] for key in graph.REPORT_FIELDS if key in summary}
        expected_report.update(files=summary['binary_files'], externals=summary['external_entries'],
                               roundtrip_bytes=summary['csharp_roundtrip_bytes'])
        graph.verify_report({key: verified[key] for key in graph.REPORT_FIELDS}, expected_report)
        for key in ('files', 'game_objects', 'monobehaviours'):
            self.assertEqual(summary[f'csharp_verified_{key}'], verified[key])
        self.assertGreater(verified['roundtrip_bytes'], 0)
        with closing(graph.readonly(dest / graph.DB_NAME)) as db, \
                (dest / graph.CSV_NAME).open(encoding='utf-8', newline='') as csv_file:
            self.assertEqual(db.execute('SELECT * FROM source').fetchall(), [(*pins.source, pins.manifest_digest)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM base_files WHERE is_binary=0').fetchone(), (2,))
            reader = csv.reader(csv_file)
            self.assertEqual(next(reader), list(graph.CSV_COLUMNS))
            files = db.execute('SELECT * FROM base_files WHERE is_binary=1 ORDER BY file_idx').fetchall()
            self.assertEqual(len(files), summary['binary_files'])
            self.assertEqual(list(reader), [['' if value is None else str(value) for value in row] for row in files])
            self.assertEqual([row[7] for row in files],
                             [pins.count_rows.get(file, {}).get('GameObject', 0) for file in graph.BINARY_FILES])
            for table, count in (('game_objects', 18_278), ('transforms', 18_278),
                                 ('components', 60_837), ('ui_nodes', 948), ('externals', 324)):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone(), (count,))
            self.assertEqual(db.execute('SELECT SUM(count), COUNT(DISTINCT type_name) FROM object_counts').fetchone(),
                             (summary['total_objects'], summary['unique_object_types']))
            self.assertEqual(db.execute('SELECT COUNT(*), MAX(depth) FROM transforms WHERE depth=0').fetchone(),
                             (summary['roots'], 0))
            self.assertEqual(db.execute('SELECT MAX(depth) FROM transforms').fetchone(), (summary['max_depth'],))
            self.assertEqual(dict(db.execute('SELECT type_name, COUNT(*) FROM ui_nodes GROUP BY type_name')),
                             graph.EXPECTED_UI)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM base_files WHERE is_binary=1 AND game_objects=0")
                             .fetchone(), (70,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM transforms WHERE parent_id=0').fetchone(),
                             (summary['roots'],))
            for table, column, metric in (
                    ('base_files', 'file_redacted', 'redacted_files'),
                    ('game_objects', 'name_redacted', 'redacted_game_objects'),
                    ('components', 'mb_assembly_redacted', 'redacted_mb_assemblies'),
                    ('components', 'mb_class_redacted', 'redacted_mb_classes'),
                    ('externals', 'path_redacted', 'redacted_externals')):
                self.assertEqual(db.execute(f'SELECT SUM({column}) FROM {table}').fetchone(), (summary[metric],))

    def test_live_monobehaviour_parity_and_output_privacy(self):
        dest, users = graph.DEST, graph.local_usernames()
        pins = graph.read_pins()
        with closing(graph.readonly(dest / graph.DB_NAME)) as db:
            mb_rows = db.execute(
                "SELECT file_idx, path_id, game_object_id, mb_status, mb_assembly, mb_class, "
                "mb_assembly_redacted, mb_class_redacted FROM components WHERE type_name='MonoBehaviour'"
            ).fetchall()
            expected = {}
            for pin in pins.files:
                for pid, row in pins.mb_rows.get(pin.name, {}).items():
                    owner, _, _, assembly, cls, _, _, status = row
                    assembly, asm_flag = graph.redact_text(assembly, users)
                    cls, cls_flag = graph.redact_text(cls, users)
                    expected[pin.index, pid] = (owner or None, 'unverified_layout' if status == 'unverified hash'
                                                else status, assembly, cls, asm_flag, cls_flag)
            self.assertEqual({(index, pid): tuple(rest) for index, pid, *rest in mb_rows}, expected)
            self.assertEqual(Counter(row[3] for row in mb_rows),
                             {'decoded': 25_335, 'header only': 36, 'missing layout': 89,
                              'unverified_layout': 17, 'excluded': 3})
            self.assertEqual(sum(row[2] is None for row in mb_rows), 47)
            self.assertEqual(sum(row[3] == 'unverified_layout' and row[4] is None for row in mb_rows), 16)

        graph.scan_sqlite_for_privacy(dest / graph.DB_NAME, users)
        graph.scan_csv_for_privacy(dest / graph.CSV_NAME, users)
        graph.scan_dll(DLL, users)
        csharp = dest / graph.CS_DIR
        self.assertEqual({p.name for p in csharp.iterdir()}, set(graph.CS_FILES))
        self.assertFalse((dest / graph.ARCHIVE_NAME).exists())
        for path in (dest / graph.SUMMARY_NAME, csharp / 'verified.json', csharp / 'BaseGraph.runtimeconfig.json'):
            graph.scan_json_values_for_privacy(json.loads(path.read_bytes()), path.name, usernames=users)
        for path in (csharp / 'BaseGraph.cs', csharp / 'CheckBaseGraph.cs', csharp / 'BaseGraph.csproj',
                     graph.TEMPLATES / 'CheckBaseGraph.cs.in'):
            graph.scan_text_file_for_privacy(path, users)


if __name__ == '__main__':
    unittest.main()
