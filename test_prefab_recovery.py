"""Synthetic and installed-snapshot tests for recover_prefabs."""
from contextlib import closing
import csv
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

import recover_media_and_ui as media
import recover_prefabs as prefabs
from snapshot import sha


class FakeMeta:
    def __init__(self, names, parents, methods=(), image=None):
        self.names = names
        self.parents = parents
        self.image = (
            {i: 'Assembly-CSharp.dll' for i in range(len(names))}
            if image is None else dict(image)
        )
        self._strings = []
        self.methods = []
        for type_id, name in methods:
            self._strings.append(name)
            self.methods.append((len(self._strings) - 1, type_id))

    def string(self, idx):
        return self._strings[idx]

    def chain(self, idx):
        seen = set()
        cur = idx
        while cur is not None:
            if cur in seen:
                raise ValueError('Cyclic inheritance')
            seen.add(cur)
            yield cur
            cur = self.parents.get(cur)


class FakeObj:
    def __init__(
        self,
        path_id,
        kind,
        *,
        name='',
        script_file_id=0,
        script_path_id=0,
        go_path_id=0,
        enabled=1,
        type_hash=None,
        node=None,
        byte_size=64,
        raw_data=b'',
        tree=None,
    ):
        self.path_id = path_id
        self.type = SimpleNamespace(name=kind)
        self._name = name
        self._header = SimpleNamespace(
            m_Script=SimpleNamespace(m_FileID=script_file_id, m_PathID=script_path_id),
            m_GameObject=SimpleNamespace(m_PathID=go_path_id),
            m_Enabled=enabled,
            m_Name=name,
        )
        hash_bytes = bytes.fromhex(type_hash) if type_hash is not None else b'\x11' * 16
        self.serialized_type = SimpleNamespace(old_type_hash=hash_bytes, node=node)
        self.byte_size = byte_size
        self._raw_data = raw_data
        self._tree = tree

    def peek_name(self):
        return self._name

    def parse_monobehaviour_head(self):
        return self._header

    def read_typetree(self, check_read=True):
        if self._tree is None:
            raise ValueError('No typetree')
        return self._tree

    def get_raw_data(self):
        return self._raw_data


class PrefabUnitTests(unittest.TestCase):
    def test_verify_inputs_rejects_mismatched_catalog_or_metadata(self):
        cat_raw = b'catalog-bytes'
        meta_raw = b'metadata-bytes'
        code = {'dmm_catalog': sha(cat_raw), 'dmm_metadata_sha256': sha(meta_raw)}
        with tempfile.TemporaryDirectory() as tmp, closing(sqlite3.connect(':memory:')) as db:
            root = Path(tmp)
            cat_path = root / 'catalog'
            meta_path = root / 'global-metadata.dat'
            cat_path.write_bytes(cat_raw)
            meta_path.write_bytes(meta_raw)
            db.execute('CREATE TABLE source(catalog TEXT)')
            db.execute('INSERT INTO source VALUES(?)', (sha(cat_raw),))

            cd, md, cr, mr = prefabs.verify_inputs(db, code, cat_path, meta_path)
            self.assertEqual((cd, md, cr, mr), (sha(cat_raw), sha(meta_raw), cat_raw, meta_raw))

            meta_path.write_bytes(b'tampered-meta')
            with self.assertRaisesRegex(ValueError, 'Metadata SHA-256 mismatch'):
                prefabs.verify_inputs(db, code, cat_path, meta_path)

            meta_path.write_bytes(meta_raw)
            cat_path.write_bytes(b'tampered-cat')
            with self.assertRaisesRegex(ValueError, 'Catalog digest mismatch'):
                prefabs.verify_inputs(db, code, cat_path, meta_path)

    def test_path_traversal_symlink_and_digest_rejection(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            root = Path(tmp)
            ext_file = Path(outside) / 'secret'
            ext_file.write_bytes(b'UnityFS\0data')
            good_file = root / 'prefabs' / 'ok'
            good_file.parent.mkdir(parents=True)
            good_file.write_bytes(b'not-unity')
            link = root / 'prefabs' / 'escape'
            symlink_created = False
            try:
                link.symlink_to(ext_file)
                symlink_created = True
            except OSError:
                symlink_created = False

            with patch.object(media, 'ROOT', root), patch.object(media.UnityPy, 'load') as load:
                for bad in ('', '.', '..', '../outside', 'prefabs\\ok', 'C:bad', 'a\0b'):
                    with self.assertRaisesRegex(ValueError, 'Unsafe bundle path'):
                        prefabs.load_prefab_bundle(bad, '')
                if symlink_created:
                    with self.assertRaisesRegex(ValueError, 'Unsafe bundle path'):
                        prefabs.load_prefab_bundle('prefabs/escape', sha(b'UnityFS\0data'))
                with self.assertRaisesRegex(ValueError, 'Bundle digest mismatch'):
                    prefabs.load_prefab_bundle('prefabs/ok', sha(b'other'))
                with self.assertRaisesRegex(ValueError, 'Not UnityFS'):
                    prefabs.load_prefab_bundle('prefabs/ok', sha(b'not-unity'))
                load.assert_not_called()

    def test_decode_preserves_opaque_gametext_and_statuses(self):
        h_ok = 'aa' * 16
        h_bad = 'bb' * 16
        opaque_text = 'ENC==/a+b日本語\r\n '
        scripts = {
            10: ('Assembly-CSharp', 'CustomView', h_ok),
            11: ('UnityEngine.UI', 'UnityEngine.UI.Button', h_ok),
            12: ('Assembly-CSharp', 'HeaderOnlyComp', h_ok),
            13: ('Assembly-CSharp', 'MissingLayoutComp', h_ok),
            14: ('Assembly-CSharp', 'HashMismatchComp', h_ok),
        }
        objects = [
            FakeObj(100, 'GameObject', name='RootPanel'),
            FakeObj(101, 'Transform'),
            FakeObj(
                200,
                'MonoBehaviour',
                script_path_id=10,
                go_path_id=100,
                type_hash=h_ok,
                node=object(),
                byte_size=128,
                tree={
                    'm_Script': {'m_FileID': 0, 'm_PathID': 10},
                    'm_GameObject': {'m_FileID': 0, 'm_PathID': 100},
                    'm_Enabled': 1,
                    'm_Name': 'IgnoredHeaderName',
                    'opaque': opaque_text,
                    'OnTap': {
                        'm_PersistentCalls': {
                            'm_Calls': [
                                {'m_Target': {'m_FileID': 0, 'm_PathID': 200}, 'm_MethodName': 'DoLocal'},
                                {'m_Target': {'m_FileID': 0, 'm_PathID': 101}, 'm_MethodName': 'NativeCall'},
                                {'m_Target': {'m_FileID': 1, 'm_PathID': 200}, 'm_MethodName': 'ExternalCall'},
                                {'m_Target': {'m_FileID': 0, 'm_PathID': 0}, 'm_MethodName': 'NullCall'},
                            ]
                        }
                    },
                },
            ),
            FakeObj(
                201,
                'MonoBehaviour',
                script_path_id=11,
                go_path_id=100,
                type_hash=h_ok,
                node=object(),
                byte_size=96,
                tree={
                    'm_Script': {'m_FileID': 0, 'm_PathID': 11},
                    'm_GameObject': {'m_FileID': 0, 'm_PathID': 100},
                    'm_Enabled': 1,
                    'm_Name': '',
                    'm_OnClick': {
                        'm_PersistentCalls': {
                            'm_Calls': [
                                {'m_Target': {'m_FileID': 0, 'm_PathID': 200}, 'm_MethodName': 'OnBtn'},
                            ]
                        }
                    },
                },
            ),
            FakeObj(
                202,
                'MonoBehaviour',
                script_path_id=12,
                go_path_id=100,
                type_hash=h_ok,
                node=None,
                byte_size=32,
                raw_data=b'\x00' * 32,
            ),
            FakeObj(
                203,
                'MonoBehaviour',
                script_path_id=13,
                go_path_id=100,
                type_hash=h_ok,
                node=None,
                byte_size=40,
                raw_data=b'\x00' * 40,
            ),
            FakeObj(
                204,
                'MonoBehaviour',
                script_path_id=14,
                go_path_id=100,
                type_hash=h_bad,
                node=object(),
                byte_size=40,
            ),
        ]
        b_row, comps, evs = prefabs.decode_bundle_objects(
            'prefabs/test', 'digest123', scripts, SimpleNamespace(objects=objects)
        )
        self.assertEqual(b_row, ('prefabs/test', 'digest123', 4, 1, 5))
        by_id = {c[1]: c for c in comps}
        self.assertEqual(by_id[200][3], 'RootPanel')
        self.assertEqual(by_id[200][9], 'decoded')
        decoded_fields = json.loads(zlib.decompress(by_id[200][10]))
        self.assertEqual(decoded_fields['opaque'], opaque_text)
        for key in prefabs.HEADER_KEYS:
            self.assertNotIn(key, decoded_fields)

        # UI-Event component keeps fields_zlib NULL while capturing events
        self.assertEqual(by_id[201][9], 'decoded')
        self.assertIsNone(by_id[201][10])

        self.assertEqual(by_id[202][9], 'header only')
        self.assertEqual(json.loads(zlib.decompress(by_id[202][10])), {})
        self.assertEqual(by_id[203][9], 'missing layout')
        self.assertIsNone(by_id[203][10])
        self.assertEqual(by_id[204][9], 'unverified hash')
        self.assertIsNone(by_id[204][10])

        ev_map = {(e[2], e[7]): e[6] for e in evs}
        self.assertEqual(ev_map[('CustomView', 'DoLocal')], 'CustomView')
        self.assertEqual(ev_map[('CustomView', 'NativeCall')], 'UnityEngine.Transform')
        self.assertIsNone(ev_map[('CustomView', 'ExternalCall')])
        self.assertIsNone(ev_map[('CustomView', 'NullCall')])
        self.assertEqual(ev_map[('UnityEngine.UI.Button', 'OnBtn')], 'CustomView')

    def test_decode_raises_on_header_mismatch(self):
        h_ok = 'cc' * 16
        scripts = {10: ('Assembly-CSharp', 'Bad', h_ok)}
        obj = FakeObj(
            1,
            'MonoBehaviour',
            script_path_id=10,
            go_path_id=99,
            type_hash=h_ok,
            node=object(),
            tree={
                'm_Script': {'m_FileID': 0, 'm_PathID': 10},
                'm_GameObject': {'m_FileID': 0, 'm_PathID': 100},
                'm_Enabled': 1,
                'm_Name': '',
            },
        )
        with self.assertRaisesRegex(ValueError, 'Header mismatch'):
            prefabs.decode_bundle_objects('prefabs/bad', 'd', scripts, SimpleNamespace(objects=[obj]))

    def test_callback_resolution_direct_inherited_overlap_and_null(self):
        names = ['Base', 'Derived', 'Dup', 'Dup']
        parents = {1: 0, 2: 0, 3: 0}
        methods = [
            (0, 'InheritedOnly'),
            (0, 'Overridden'),
            (1, 'Overridden'),
            (1, 'DirectOnly'),
            (0, 'DupBaseMethod'),
        ]
        meta = FakeMeta(names, parents, methods)
        with tempfile.TemporaryDirectory() as tmp, closing(sqlite3.connect(':memory:')) as db:
            csv_path = Path(tmp) / 'prefab_callbacks.csv'
            db.executescript(prefabs.SCHEMA)
            db.execute('ATTACH DATABASE ":memory:" AS meta')
            db.executescript("""
                CREATE TABLE meta.types(id INTEGER PRIMARY KEY, image TEXT, full_name TEXT);
                CREATE TABLE meta.methods(type_id INTEGER, name TEXT);
            """)
            db.executemany('INSERT INTO meta.types VALUES(?,?,?)',
                           [(i, 'Assembly-CSharp.dll', name) for i, name in enumerate(names)])
            db.executemany('INSERT INTO meta.methods VALUES(?,?)', methods)
            # 1x DirectOnly, 2x Overridden (overlap: counted ONCE in direct_calls),
            # 3x InheritedOnly, 4x Null target, 5x Unmatched non-null, 6x Dup (ambiguous -> no inheritance)
            rows = [
                ('p/a', 1, 'Src', 'OnClick.m_PersistentCalls.m_Calls[0]', 0, 2, 'Derived', 'DirectOnly'),
                ('p/a', 1, 'Src', 'OnClick.m_PersistentCalls.m_Calls[0]', 0, 2, 'Derived', 'Overridden'),
                ('p/a', 2, 'Src', 'OnClick.m_PersistentCalls.m_Calls[1]', 0, 2, 'Derived', 'Overridden'),
                ('p/a', 1, 'Src', 'OnClick.m_PersistentCalls.m_Calls[0]', 0, 2, 'Derived', 'InheritedOnly'),
                ('p/a', 2, 'Src', 'OnClick.m_PersistentCalls.m_Calls[1]', 0, 2, 'Derived', 'InheritedOnly'),
                ('p/a', 3, 'Src', 'OnClick.m_PersistentCalls.m_Calls[2]', 0, 2, 'Derived', 'InheritedOnly'),
            ]
            rows += [('p/a', 1, 'Src', 'OnTap.m_PersistentCalls.m_Calls[0]', 0, 0, None, 'MissingNull')] * 4
            rows += [('p/a', 1, 'Src', 'OnTap.m_PersistentCalls.m_Calls[0]', 0, 9, 'Derived', 'NoSuch')] * 5
            rows += [('p/a', 1, 'Src', 'OnDup.m_PersistentCalls.m_Calls[0]', 0, 8, 'Dup', 'DupBaseMethod')] * 6
            db.executemany('INSERT INTO events VALUES(?,?,?,?,?,?,?,?)', rows)

            stats = prefabs.resolve_callbacks_from_db(db, meta, csv_path)
            self.assertEqual(stats['direct_calls'], 3)
            self.assertEqual(stats['inherited_calls'], 3)
            self.assertEqual(stats['resolved_calls'], 6)
            self.assertEqual(stats['null_target_calls'], 4)
            self.assertEqual(stats['unmatched_non_null_calls'], 11)

            with csv_path.open(encoding='utf-8-sig', newline='') as f:
                parsed = list(csv.DictReader(f))
            self.assertEqual(tuple(parsed[0].keys()), prefabs.CALLBACK_COLUMNS)
            by_method = {r['method']: r for r in parsed}
            self.assertEqual(int(by_method['Overridden']['direct_declarations']), 1)
            self.assertEqual(int(by_method['Overridden']['inherited_declarations']), 1)
            self.assertEqual(int(by_method['Overridden']['calls']), 2)
            self.assertEqual(int(by_method['DupBaseMethod']['inherited_declarations']), 0)
            self.assertEqual(by_method['MissingNull']['event'], 'OnTap')

            # Empty events table still writes valid CSV header
            db.execute('DELETE FROM events')
            empty_csv = Path(tmp) / 'empty.csv'
            empty_stats = prefabs.resolve_callbacks_from_db(db, meta, empty_csv)
            self.assertEqual(empty_stats['resolved_calls'], 0)
            with empty_csv.open(encoding='utf-8-sig', newline='') as f:
                reader = csv.reader(f)
                self.assertEqual(tuple(next(reader)), prefabs.CALLBACK_COLUMNS)
                self.assertEqual(list(reader), [])

    def test_callback_resolution_rejects_metadata_index_drift(self):
        names = ['Base', 'Derived']
        methods = [(0, 'Foo'), (1, 'Bar')]
        meta = FakeMeta(names, {1: 0}, methods)
        cases = (
            ("DELETE FROM meta.methods WHERE type_id=0 AND name='Foo'", 'Callback method index mismatch'),
            ("INSERT INTO meta.methods VALUES(0, 'Foo')", 'Callback method index mismatch'),
            ("UPDATE meta.methods SET name='Baz' WHERE type_id=1", 'Callback method index mismatch'),
            ("DELETE FROM meta.types WHERE id=1", 'Incomplete metadata type index'),
            ("UPDATE meta.types SET image='Other.dll' WHERE id=1", 'Callback type mismatch'),
        )
        for sql, regex in cases:
            with self.subTest(sql=sql), tempfile.TemporaryDirectory() as tmp, \
                    closing(sqlite3.connect(':memory:')) as db:
                db.executescript(prefabs.SCHEMA)
                db.execute('ATTACH DATABASE ":memory:" AS meta')
                db.executescript("""
                    CREATE TABLE meta.types(id INTEGER PRIMARY KEY, image TEXT, full_name TEXT);
                    CREATE TABLE meta.methods(type_id INTEGER, name TEXT);
                """)
                db.executemany('INSERT INTO meta.types VALUES(?,?,?)',
                               [(i, 'Assembly-CSharp.dll', name) for i, name in enumerate(names)])
                db.executemany('INSERT INTO meta.methods VALUES(?,?)', methods)
                db.execute(sql)
                with self.assertRaisesRegex(ValueError, regex):
                    prefabs.resolve_callbacks_from_db(db, meta, Path(tmp) / 'out.csv')

    def test_build_summary_separates_event_calls_by_assembly(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript(prefabs.SCHEMA)
            db.execute("INSERT INTO bundles VALUES('p/a', 'd', 1, 1, 4)")
            db.executemany('INSERT INTO components VALUES(?,?,?,?,?,?,?,?,?,?,?)', [
                ('p/a', 1, 10, 'GO1', 1, 'Assembly-CSharp', 'SharedWidget', 'h', 32, 'decoded', None),
                ('p/a', 2, 10, 'GO2', 1, 'UnityEngine.UI', 'SharedWidget', 'h', 32, 'decoded', None),
            ])
            db.executemany('INSERT INTO events VALUES(?,?,?,?,?,?,?,?)', [
                ('p/a', 1, 'SharedWidget', 'OnA', 0, 0, None, 'M1'),
                ('p/a', 1, 'SharedWidget', 'OnA', 0, 0, None, 'M2'),
                ('p/a', 1, 'SharedWidget', 'OnA', 0, 0, None, 'M3'),
                ('p/a', 2, 'SharedWidget', 'OnB', 0, 0, None, 'M4'),
            ])
            stats = dict(direct_calls=0, inherited_calls=0, resolved_calls=0,
                         null_target_calls=4, unmatched_non_null_calls=0)
            summary = prefabs.build_summary(db, 'cat', 'meta', stats)
        by_key = {(row['assembly'], row['class']): row['event_calls'] for row in summary['top_classes']}
        self.assertEqual(by_key, {('Assembly-CSharp', 'SharedWidget'): 3,
                                  ('UnityEngine.UI', 'SharedWidget'): 1})

    def test_publish_atomic_set_rollback_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage, dest = root / 'stage', root / 'dest'
            stage.mkdir()
            dest.mkdir()
            old_db = dest / prefabs.DB_NAME
            old_csv = dest / prefabs.CSV_NAME
            new_sum = dest / prefabs.SUMMARY_NAME
            old_db.write_bytes(b'old-db')
            old_csv.write_bytes(b'old-csv')

            s_db, s_csv, s_sum = stage / prefabs.DB_NAME, stage / prefabs.CSV_NAME, stage / prefabs.SUMMARY_NAME
            s_db.write_bytes(b'new-db')
            s_csv.write_bytes(b'new-csv')
            s_sum.write_bytes(b'new-sum')

            real_replace = Path.replace

            def boom(self_path, target):
                if self_path == s_sum:
                    raise OSError('disk full')
                return real_replace(self_path, target)

            with patch.object(Path, 'replace', autospec=True, side_effect=boom):
                with self.assertRaisesRegex(OSError, 'disk full'):
                    media.publish_atomic_set([(s_db, old_db), (s_csv, old_csv), (s_sum, new_sum)])

            self.assertEqual(old_db.read_bytes(), b'old-db')
            self.assertEqual(old_csv.read_bytes(), b'old-csv')
            self.assertFalse(new_sum.exists())
            self.assertTrue(s_sum.is_file())


class InstalledPrefabRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_path = prefabs.DEST / prefabs.DB_NAME
        cls.csv_path = prefabs.DEST / prefabs.CSV_NAME
        cls.summary_path = prefabs.DEST / prefabs.SUMMARY_NAME
        if not (cls.db_path.is_file() and cls.csv_path.is_file() and cls.summary_path.is_file()):
            raise unittest.SkipTest('Generated prefab recovery outputs absent')
        cls.db = media.readonly(cls.db_path)
        cls.assets = media.readonly(prefabs.DEST / 'assets.sqlite3')
        cls.addClassCleanup(cls.db.close)
        cls.addClassCleanup(cls.assets.close)
        cls.summary = json.loads(cls.summary_path.read_text(encoding='utf-8'))
        cls.code = json.loads((prefabs.OUT / 'code.json').read_text(encoding='utf-8'))

    def test_source_pins_and_integrity(self):
        self.assertEqual(self.db.execute('PRAGMA quick_check').fetchall(), [('ok',)])
        cat_digest, meta_digest, _, _ = prefabs.verify_inputs(self.assets, self.code)
        self.assertEqual(self.db.execute('SELECT catalog, metadata FROM source').fetchall(),
                         [(cat_digest, meta_digest)])
        self.assertEqual(self.summary['catalog'], cat_digest)
        self.assertEqual(self.summary['metadata'], meta_digest)
        self.assertEqual(self.summary['errors'], [])

    def test_counts_match_sql_and_assets_index(self):
        s = self.summary
        self.assertEqual(s['bundles'], 11105)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM bundles').fetchone()[0], s['bundles'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM components').fetchone()[0], s['target_components'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM events').fetchone()[0], s['event_calls'])
        self.assertEqual(s['game_components'] + s['ui_event_components'], s['target_components'])
        self.assertEqual(s['decoded'] + s['header_only'] + s['missing_layout'] + s['unverified_hash'],
                         s['target_components'])
        self.assertEqual(s['direct_calls'] + s['inherited_calls'], s['resolved_calls'])
        self.assertEqual(s['resolved_calls'] + s['null_target_calls'] + s['unmatched_non_null_calls'],
                         s['event_calls'])

        # Exact parity with assets.sqlite3 bundle digests and component counts
        ui_sorted = tuple(sorted(prefabs.UI_EVENT_CLASSES))
        ph = ','.join('?' for _ in ui_sorted)
        expected_bundles = dict(self.assets.execute(f"""
            SELECT DISTINCT b.bundle, b.digest
            FROM bundles b
            JOIN bindings bd ON bd.bundle = b.bundle
            WHERE b.bundle LIKE 'prefabs/%'
              AND (bd.assembly = 'Assembly-CSharp' OR bd.class IN ({ph}))
        """, ui_sorted))
        actual_bundles = dict(self.db.execute('SELECT bundle, digest FROM bundles'))
        self.assertEqual(actual_bundles, expected_bundles)

        expected_game, expected_ui = self.assets.execute(f"""
            SELECT SUM(CASE WHEN assembly='Assembly-CSharp' THEN n ELSE 0 END),
                   SUM(CASE WHEN class IN ({ph}) THEN n ELSE 0 END)
            FROM bindings
            WHERE bundle LIKE 'prefabs/%'
              AND (assembly='Assembly-CSharp' OR class IN ({ph}))
        """, ui_sorted + ui_sorted).fetchone()
        self.assertEqual(s['game_components'], expected_game)
        self.assertEqual(s['ui_event_components'], expected_ui)
        self.assertEqual(self.db.execute('SELECT SUM(game_components), SUM(ui_event_components), SUM(event_calls) FROM bundles').fetchone(),
                         (s['game_components'], s['ui_event_components'], s['event_calls']))

        # Storage invariant: UI-Event components store NULL fields_zlib; decoded Assembly-CSharp store zlib blobs
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM components WHERE assembly != 'Assembly-CSharp' AND fields_zlib IS NOT NULL"
        ).fetchone()[0], 0)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM components WHERE assembly = 'Assembly-CSharp' AND status IN ('decoded','header only') AND fields_zlib IS NULL"
        ).fetchone()[0], 0)

        # Status breakdown matches summary
        status_map = dict(self.db.execute('SELECT status, COUNT(*) FROM components GROUP BY status'))
        self.assertEqual(status_map.get('decoded', 0), s['decoded'])
        self.assertEqual(status_map.get('header only', 0), s['header_only'])
        self.assertEqual(status_map.get('missing layout', 0), s['missing_layout'])
        self.assertEqual(status_map.get('unverified hash', 0), s['unverified_hash'])

    def test_csv_reconciles_with_summary(self):
        with self.csv_path.open(encoding='utf-8-sig', newline='') as f:
            reader = csv.DictReader(f)
            self.assertEqual(tuple(reader.fieldnames), prefabs.CALLBACK_COLUMNS)
            total_calls = direct_calls = inherited_calls = null_calls = unmatched = 0
            for row in reader:
                calls = int(row['calls'])
                direct = int(row['direct_declarations'])
                inherited = int(row['inherited_declarations'])
                target = row['target_class']
                total_calls += calls
                if direct:
                    direct_calls += calls
                elif inherited:
                    inherited_calls += calls
                elif not target:
                    null_calls += calls
                else:
                    unmatched += calls
        s = self.summary
        self.assertEqual(total_calls, s['event_calls'])
        self.assertEqual(direct_calls, s['direct_calls'])
        self.assertEqual(inherited_calls, s['inherited_calls'])
        self.assertEqual(null_calls, s['null_target_calls'])
        self.assertEqual(unmatched, s['unmatched_non_null_calls'])

    def test_decoded_sample_zlib_roundtrip_and_top_classes(self):
        samples = self.db.execute("""
            SELECT bundle, id, fields_zlib
            FROM components
            WHERE assembly = 'Assembly-CSharp' AND status = 'decoded' AND fields_zlib IS NOT NULL
            LIMIT 250
        """).fetchall()
        self.assertGreater(len(samples), 0)
        for bundle, obj_id, blob in samples:
            parsed = json.loads(zlib.decompress(blob))
            self.assertIsInstance(parsed, dict, f'{bundle}:{obj_id}')
            for key in prefabs.HEADER_KEYS:
                self.assertNotIn(key, parsed, f'{bundle}:{obj_id} leaked {key}')

        top = self.summary['top_classes']
        self.assertGreater(len(top), 0)
        counts = [row['components'] for row in top]
        self.assertEqual(counts, sorted(counts, reverse=True))
        top_cls = top[0]
        actual = self.db.execute(
            'SELECT COUNT(*) FROM components WHERE assembly=? AND class=?',
            (top_cls['assembly'], top_cls['class']),
        ).fetchone()[0]
        self.assertEqual(actual, top_cls['components'])


if __name__ == '__main__':
    unittest.main()
