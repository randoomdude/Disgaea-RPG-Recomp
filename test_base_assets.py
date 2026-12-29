"""Synthetic checks and read-only reconciliation of the installed base snapshot."""
from collections import Counter, defaultdict
from contextlib import closing
import csv
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
import zlib

import recover_base_assets as base
from snapshot import sha


class InputTests(unittest.TestCase):
    def test_pin_and_stability_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.multiple(base, OUT=root, DEST=root, DEFAULT_DATA=root, DEFAULT_CACHE=root,
                                BASE_FILES=('resources.assets',)):
                cat = root / base.CATALOG
                cat.write_bytes(b'catalog')
                meta = root / 'il2cpp_data/Metadata/global-metadata.dat'
                meta.parent.mkdir(parents=True)
                meta.write_bytes(b'metadata')
                data = root / 'resources.assets'
                data.write_bytes(b'original')
                digests = {data.name: sha(b'original')}
                code = dict(version='4.6.4', dmm_catalog=sha(b'catalog'), dmm_metadata_sha256=sha(b'metadata'))
                path = root / 'code.json'
                path.write_text(json.dumps(code))
                with closing(sqlite3.connect(root / 'assets.sqlite3')) as db:
                    db.execute('CREATE TABLE source(catalog TEXT)')
                    db.execute("INSERT INTO source VALUES('wrong')")
                    with self.assertRaisesRegex(ValueError, 'Catalog'):
                        base.pins(db)
                    db.execute('UPDATE source SET catalog=?', (code['dmm_catalog'],))
                    db.commit()
                    self.assertEqual(base.pins(db), (code, (sha(b'catalog'), sha(b'metadata'), '4.6.4'), b'metadata'))
                base.verify_stability(code, digests)
                for target, changed, error in (
                        (cat, b'drift', 'Catalog'), (meta, b'drift', 'Metadata'),
                        (data, b'drift', 'Base file'), (path, b'{"version":"4.6.5"}', 'version'),
                        (path, json.dumps(dict(code, extra=True)).encode(), 'code.json')):
                    with self.subTest(error=error):
                        saved = target.read_bytes()
                        target.write_bytes(changed)
                        with self.assertRaisesRegex(ValueError, error):
                            base.verify_stability(code, digests)
                        target.write_bytes(saved)

    def test_only_allowed_files_are_opened(self):
        expected = {base.GLOBAL, 'globalgamemanagers', 'resources.assets', base.RUNTIME, base.ASSEMBLIES}
        expected.update(f'sharedassets{i}.assets' for i in range(70))
        self.assertEqual(set(base.BASE_FILES), expected)
        with patch.object(Path, 'open', side_effect=AssertionError('unexpected file open')) as opened:
            for name in ('google-services-desktop.json', 'UnityServicesProjectConfiguration.json',
                         '../resources.assets', 'sharedassets70.assets', 'resources.assets.resS'):
                with self.assertRaisesRegex(ValueError, 'allowlist'):
                    base.read_base(base.DEFAULT_DATA, name)
            opened.assert_not_called()

    def test_read_base_rejects_reroot_and_symlink(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as other:
            root, outside = Path(temp), Path(other)
            target = outside / 'secret'
            target.write_bytes(b'secret')
            real_resolve = Path.resolve

            def reroot(path_self, *args, **kwargs):
                if path_self == root / 'resources.assets':
                    return target.resolve()
                return real_resolve(path_self, *args, **kwargs)

            with patch.object(Path, 'resolve', reroot):
                with self.assertRaisesRegex(ValueError, 'Unexpected base file link'):
                    base.read_base(root, 'resources.assets')
            link = root / 'resources.assets'
            try:
                link.symlink_to(target)
            except OSError:
                return
            with self.assertRaisesRegex(ValueError, 'Unexpected base file link'):
                base.read_base(root, 'resources.assets')

    def test_json_exclusions_and_flag_alignment(self):
        good = dict(assemblyName='Game', nameSpace='UI', className='View', methodName='Start', loadTypes=2)
        records = [good, dict(good, assemblyName='App.Fuji.Dmm'), dict(good, nameSpace='Org.BouncyCastle'),
                   dict(good, className='PaymentScreen'), dict(good, methodName='GetToken')]
        self.assertEqual(list(base.json_rows(base.RUNTIME, {'root': records})), [('Game', 'UI.View', 'Start', '2')])
        data = dict(names=['Game.dll', 'GameGuard.dll', 'Billing.dll', 'UI.dll'], types=[1, 2, 3, 4])
        self.assertEqual(list(base.json_rows(base.ASSEMBLIES, data)), [('Game.dll', 1), ('UI.dll', 4)])
        data['types'].pop()
        with self.assertRaises(ValueError):
            list(base.json_rows(base.ASSEMBLIES, data))

    def test_publication_failure_restores_previous_set(self):
        original = Path.replace
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            staged = root / 'staged'
            staged.mkdir()
            pairs = [(staged / name, root / name) for name in (base.DB_NAME, base.CSV_NAME, base.SUMMARY_NAME)]
            for src, dst in pairs:
                src.write_bytes(b'new')
                dst.write_bytes(b'old')

            def fail_last(src, dst):
                if src == pairs[-1][0]:
                    raise OSError('publication failed')
                return original(src, dst)

            with patch.object(Path, 'replace', fail_last), self.assertRaisesRegex(OSError, 'publication failed'):
                base.media.publish_atomic_set(pairs)
            self.assertEqual([dst.read_bytes() for _, dst in pairs], [b'old'] * 3)
            self.assertFalse(list(root.glob('*.bak')))


class ComponentTests(unittest.TestCase):
    def setUp(self):
        self.key = '12' * 16
        self.script = ('Assembly-CSharp', 'Modules.GameText.Components.GameTextSetter', self.key)
        self.node = object()
        self.header = NS(m_Script=NS(m_FileID=2, m_PathID=8), m_GameObject=NS(m_FileID=0, m_PathID=7),
                         m_Name='', m_Enabled=1)
        self.opaque = 'Abc+/==\n\u65e5\u672c\u8a9e  '
        self.tree = dict(m_Script=vars(self.header.m_Script).copy(), m_GameObject=vars(self.header.m_GameObject).copy(),
                         m_Name='', m_Enabled=1, text=self.opaque)
        self.obj = NS(path_id=42, type=NS(name='MonoBehaviour'), byte_size=64,
                      serialized_type=NS(old_type_hash=bytes.fromhex(self.key), node=None),
                      get_raw_data=lambda: bytes(32), parse_monobehaviour_head=lambda: self.header,
                      read_typetree=Mock(return_value=self.tree))

    def test_external_script_exact_read_and_verbatim_fields(self):
        rows = defaultdict(list)
        env = NS(objects=[self.obj], file=NS(externals=[NS(path='other'), NS(path=base.GLOBAL)]))
        with patch.object(base.UnityPy, 'load', return_value=env):
            base.scan_unity('resources.assets', b'bytes', rows, {self.script: self.node},
                            {base.GLOBAL: {8: self.script}}, {}, [])
        self.obj.read_typetree.assert_called_once_with(nodes=self.node, check_read=True)
        component, = rows['components']
        self.assertEqual(component[5:10], (*self.script, 64, 'decoded'))
        self.assertEqual(json.loads(zlib.decompress(component[-1])), {'text': self.opaque})

    def test_local_script_ui_event_without_blob(self):
        self.header.m_Script.m_FileID = self.tree['m_Script']['m_FileID'] = 0
        self.tree['onTap'] = {'m_PersistentCalls': {'m_Calls': [
            dict(m_Target={'m_FileID': 0, 'm_PathID': 42}, m_MethodName='Tap')]}}
        script = NS(path_id=8, type=NS(name='MonoScript'), read_typetree=Mock(return_value=dict(
            m_AssemblyName='UnityEngine.UI.dll', m_ClassName='Button', m_Namespace='UnityEngine.UI',
            m_PropertiesHash={f'bytes[{i}]': 0x12 for i in range(16)})))
        env = NS(objects=[self.obj, script], file=NS(externals=[]))
        rows, calls = defaultdict(list), []
        with patch.object(base.UnityPy, 'load', return_value=env):
            base.scan_unity('resources.assets', b'bytes', rows,
                            {('UnityEngine.UI', 'UnityEngine.UI.Button', self.key): self.node}, {}, {}, calls)
        self.assertEqual(rows['components'][0][-2:], ('decoded', None))
        self.assertEqual(calls, [('resources.assets', 42, 'UnityEngine.UI.Button',
                                  'onTap.m_PersistentCalls.m_Calls[0]', 0, 42, 'resources.assets', 'Tap')])

    def test_excluded_component_and_monoscript_are_not_decoded_or_stored(self):
        self.header.m_Script.m_FileID = self.tree['m_Script']['m_FileID'] = 0
        self.tree['secret'] = 'do-not-store'
        self.tree['onTap'] = {'m_PersistentCalls': {'m_Calls': [
            dict(m_Target={'m_FileID': 0, 'm_PathID': 42}, m_MethodName='SecretTap')]}}
        ms = NS(path_id=8, type=NS(name='MonoScript'), read_typetree=Mock(return_value=dict(
            m_AssemblyName='Assembly-CSharp.dll', m_ClassName='SecretDialog', m_Namespace='App.Fuji.Dmm',
            m_PropertiesHash={f'bytes[{i}]': 0x12 for i in range(16)})))
        excl_key = ('Assembly-CSharp', 'App.Fuji.Dmm.SecretDialog', self.key)
        env = NS(objects=[self.obj, ms], file=NS(externals=[]))
        rows, calls, classes = defaultdict(list), [], {}
        with patch.object(base.UnityPy, 'load', return_value=env):
            base.scan_unity(base.GLOBAL, b'bytes', rows, {excl_key: self.node}, {}, classes, calls)
        self.assertEqual(rows['monoscripts'], [])
        self.assertEqual(calls, [])
        self.assertIsNone(classes[base.GLOBAL, 42])
        self.obj.read_typetree.assert_not_called()
        comp, = rows['components']
        self.assertEqual(comp[5:11], (None, None, self.key, 64, 'excluded', None))

    def test_unverified_hash_missing_layout_and_empty_header(self):
        def status(script, layouts):
            return base.decode_component(self.obj, self.header, script, layouts)[1:]

        wrong = ('Other', self.script[1], self.key)
        self.assertEqual(status(self.script, {wrong: self.node}), ('missing layout', None))
        self.obj.byte_size = 32
        self.assertEqual(status(self.script, {}), ('header only', {}))
        self.obj.get_raw_data = lambda: bytes(31) + b'x'
        self.assertEqual(status(self.script, {}), ('missing layout', None))
        self.assertEqual(status((*self.script[:2], '34' * 16), {self.script: self.node}), ('unverified hash', None))
        self.obj.serialized_type.old_type_hash = bytes(16)
        zero = (*self.script[:2], '00' * 16)
        self.assertEqual(status(zero, {zero: self.node}), ('unverified hash', None))
        self.obj.read_typetree.assert_not_called()

    def test_header_mismatch_and_partial_read_are_fatal(self):
        for key, value in [('m_Name', 'wrong'), ('m_Enabled', 0),
                           ('m_Script', dict(m_FileID=1, m_PathID=8)),
                           ('m_GameObject', dict(m_FileID=0, m_PathID=9))]:
            with patch.dict(self.tree, {key: value}), self.assertRaisesRegex(ValueError, 'Header mismatch'):
                base.decode_component(self.obj, self.header, self.script, {self.script: self.node})
        self.obj.read_typetree.side_effect = ValueError('partial read')
        with self.assertRaisesRegex(ValueError, 'partial read'):
            base.decode_component(self.obj, self.header, self.script, {self.script: self.node})


class CallbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / base.CSV_NAME
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript(base.SCHEMA + """
            ATTACH DATABASE ':memory:' AS meta;
            CREATE TABLE meta.types(id INTEGER, image TEXT, full_name TEXT);
            CREATE TABLE meta.methods(type_id INTEGER, name TEXT);
        """)
        names = ['Base', 'View', 'Duplicate', 'Duplicate']
        methods = [(0, 'Parent'), (0, 'Both'), (1, 'Both'), (1, 'Tap'), (1, 'Tap')]
        image = dict.fromkeys(range(4), 'Game.dll')
        self.meta = NS(names=names, image=image, methods=[(n, i) for i, n in methods],
                       string=lambda n: n, chain=lambda i: [i, 0] if i else [0])
        self.db.executemany('INSERT INTO meta.types VALUES(?,?,?)',
                            ((i, image[i], name) for i, name in enumerate(names)))
        self.db.executemany('INSERT INTO meta.methods VALUES(?,?)', methods)

    def test_grouping_inheritance_overlap_null_and_ambiguous_type(self):
        calls = [('View', 1, 'Tap'), ('View', 1, 'Tap'), ('View', 1, 'Both'), ('View', 1, 'Parent'),
                 (None, 0, 'Tap'), ('Duplicate', 2, 'Parent'), ('View', 1, 'Missing'), (None, 99, 'Other')]
        self.db.executemany('INSERT INTO events VALUES(?,?,?,?,?,?,?,?)', (
            ('resources.assets', 1, 'Button', f'Click.m_PersistentCalls.m_Calls[{i}]', 0, target, cls, method)
            for i, (cls, target, method) in enumerate(calls)))
        stats = base.resolve_callbacks_from_db(self.db, self.meta, self.path)
        self.assertEqual(stats, dict(direct_calls=3, inherited_calls=1, resolved_calls=4,
                                     null_target_calls=1, unmatched_non_null_calls=3))
        with self.path.open(encoding='utf-8-sig', newline='') as stream:
            rows = {(r['target_class'], r['target_is_null'], r['method']): r for r in csv.DictReader(stream)}
        self.assertEqual(rows['View', '0', 'Tap']['calls'], '2')
        self.assertEqual(rows['View', '0', 'Tap']['direct_declarations'], '2')
        self.assertEqual(rows['View', '0', 'Both']['inherited_declarations'], '1')
        self.assertEqual(rows['Duplicate', '0', 'Parent']['inherited_declarations'], '0')
        self.assertEqual({r['event'] for r in rows.values()}, {'Click'})

    def test_null_and_unresolved_nonzero_sharing_method_stay_distinct_in_csv(self):
        self.db.executemany('INSERT INTO events VALUES(?,?,?,?,?,?,?,?)', [
            ('resources.assets', 1, 'Button', 'Click.m_PersistentCalls.m_Calls[0]', 0, 0, None, 'Tap'),
            ('resources.assets', 1, 'Button', 'Click.m_PersistentCalls.m_Calls[1]', 0, 99, None, 'Tap'),
            ('resources.assets', 1, 'Button', 'Click.m_PersistentCalls.m_Calls[2]', 0, 99, None, 'Tap'),
        ])
        stats = base.resolve_callbacks_from_db(self.db, self.meta, self.path)
        self.assertEqual(stats['null_target_calls'], 1)
        self.assertEqual(stats['unmatched_non_null_calls'], 2)
        with self.path.open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 2)
        by_null = {r['target_is_null']: int(r['calls']) for r in rows}
        self.assertEqual(by_null, {'0': 2, '1': 1})

    def test_type_completeness_uniqueness_identity_and_method_multiplicity(self):
        self.db.commit()
        for sql, error in [
                ('DELETE FROM meta.types WHERE id=3', 'Incomplete'),
                ('UPDATE meta.types SET id=2 WHERE id=3', 'type mismatch'),
                ("UPDATE meta.types SET image='other' WHERE id=1", 'type mismatch'),
                ("UPDATE meta.types SET full_name='other' WHERE id=1", 'type mismatch'),
                ('DELETE FROM meta.methods WHERE rowid=5', 'method index'),
                ("UPDATE meta.methods SET name='Tap' WHERE type_id=0", 'method index')]:
            with self.subTest(sql=sql):
                self.db.execute(sql)
                with self.assertRaisesRegex(ValueError, error):
                    base.resolve_callbacks_from_db(self.db, self.meta, self.path)
                self.db.rollback()
                self.assertFalse(self.path.exists())


@unittest.skipUnless((base.DEST / base.DB_NAME).is_file(), 'Requires installed base asset recovery')
class InstalledTests(unittest.TestCase):
    def setUp(self):
        self.db = base.media.readonly(base.DEST / base.DB_NAME)
        self.addCleanup(self.db.close)
        self.summary = json.loads((base.DEST / base.SUMMARY_NAME).read_bytes())

    def test_snapshot_integrity_pins_and_files(self):
        self.assertEqual(self.db.execute('PRAGMA quick_check').fetchall(), [('ok',)])
        with closing(base.media.readonly(base.DEST / 'assets.sqlite3')) as index:
            _, source, _ = base.pins(index)
        self.assertEqual(self.db.execute('SELECT * FROM source').fetchall(), [source])
        self.assertEqual(tuple(self.summary[k] for k in ('catalog', 'metadata', 'version')), source)
        self.assertEqual(self.summary['errors'], [])
        files = self.db.execute('SELECT file,bytes,sha256,objects FROM files').fetchall()
        self.assertEqual({r[0] for r in files}, set(base.BASE_FILES))
        self.assertEqual(sum(r[3] for r in files), self.summary['total_objects'])
        for file, size, digest, objects in files:
            raw = base.read_base(base.DEFAULT_DATA, file)
            self.assertEqual((size, digest), (len(raw), sha(raw)), file)
            self.assertEqual(objects, self.db.execute(
                'SELECT coalesce(sum(n),0) FROM counts WHERE file=?', (file,)).fetchone()[0], file)

    def test_exact_counts_and_field_storage(self):
        tables = self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        actual = {t: self.db.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t, in tables}
        self.assertEqual(self.summary['counts'], actual)
        for key in ('components', 'monoscripts', 'runtime_init', 'scripting_assemblies', 'files', 'sprites',
                    'textures', 'shaders', 'clips', 'animation_events', 'states', 'parameters', 'transitions'):
            self.assertEqual(self.summary[key], actual[key])
        self.assertEqual(self.summary['controllers'], actual['machines'])
        self.assertEqual(self.summary['event_calls'], actual['events'])
        for kind, table in {**base.MEDIA_TABLES, 'MonoBehaviour': 'components'}.items():
            expected = dict(self.db.execute('SELECT file,n FROM counts WHERE kind=?', (kind,)))
            self.assertEqual(dict(self.db.execute(f'SELECT file,count(*) FROM {table} GROUP BY file')), expected)
        statuses = Counter()
        games = Counter()
        for assembly, status, blob in self.db.execute('SELECT assembly,status,fields_zlib FROM components'):
            statuses[status.replace(' ', '_')] += 1
            if assembly == 'Assembly-CSharp':
                games[status] += 1
            if assembly == 'Assembly-CSharp' and status in ('decoded', 'header only'):
                fields = json.loads(zlib.decompress(blob))
                self.assertFalse(base.HEADER_KEYS.intersection(fields))
                if status == 'header only':
                    self.assertEqual(fields, {})
            else:
                self.assertIsNone(blob)
        self.assertEqual(statuses, {k: self.summary[k] for k in
                                    ('decoded', 'header_only', 'missing_layout', 'unverified_hash', 'excluded') if self.summary[k] or k in statuses})
        self.assertEqual(sum(games.values()), self.summary['game_components'])
        self.assertEqual(games['decoded'], self.summary['game_decoded'])
        for asm, cls, ns in self.db.execute('SELECT assembly,class,namespace FROM monoscripts'):
            self.assertFalse(base.excluded(asm) or base.excluded(base.qualified(ns, cls)))
        for asm, cls in self.db.execute('SELECT assembly,class FROM components'):
            self.assertFalse((asm and base.excluded(asm)) or (cls and base.excluded(cls)))

    def test_callback_csv_matches_sql(self):
        with (base.DEST / base.CSV_NAME).open(encoding='utf-8-sig', newline='') as stream:
            reader = csv.DictReader(stream)
            self.assertEqual(reader.fieldnames, list(base.CALLBACK_COLUMNS))
            rows = list(reader)
        expected = Counter((file, source, field.partition('.m_PersistentCalls')[0], target or '',
                            str(int(target_id == 0)), method)
                           for file, source, field, target_id, target, method in self.db.execute(
                               'SELECT file,source_class,field,target,target_class,method FROM events'))
        actual = Counter()
        totals = Counter()
        for row in rows:
            key = tuple(row[col] for col in base.CALLBACK_COLUMNS[:6])
            self.assertNotIn(key, actual)
            actual[key] = n = int(row['calls'])
            if int(row['target_is_null']):
                totals['null_target_calls'] += n
            elif int(row['direct_declarations']):
                totals['direct_calls'] += n
            elif int(row['inherited_declarations']):
                totals['inherited_calls'] += n
            else:
                totals['unmatched_non_null_calls'] += n
        self.assertEqual(actual, expected)
        self.assertEqual(sum(actual.values()), self.summary['event_calls'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM events WHERE target=0').fetchone()[0],
                         self.summary['null_target_calls'])
        totals['resolved_calls'] = totals['direct_calls'] + totals['inherited_calls']
        for key in ('direct_calls', 'inherited_calls', 'resolved_calls', 'null_target_calls', 'unmatched_non_null_calls'):
            self.assertEqual(totals[key], self.summary[key])


if __name__ == '__main__':
    unittest.main()
