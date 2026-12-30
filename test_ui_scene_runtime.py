"""Check the UI model independently of Unity and of the live data when unavailable."""
from contextlib import closing
from io import BytesIO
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

import recover_ui_scene_runtime as ui


RECOVERY = ui.OUT / 'recovery'
TARGET = RECOVERY / 'ui_scene_runtime'


class PrivacyTests(unittest.TestCase):
    def test_clean_import(self):
        subprocess.run([sys.executable, '-B', '-c',
                        "import sys, recover_ui_scene_runtime; "
                        "assert not any(n.split('.')[0]=='UnityPy' for n in sys.modules)"], check=True)

    def test_paths(self):
        roots = ('etc home Users usr lib bin sbin srv var tmp opt root mnt workspace private '
                 'Volumes System Applications Library').split()
        for value in [r'Z:\a', 'c:/a', r'\\pc\folder', '//pc/share', 'FiLE:///foo', '/foo',
                      *('nested/' + root.upper() + '/a' for root in roots)]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                ui.validate_text(value, set())
        ui.validate_text('prefabs/menu/hero', set())

    def test_json_exemptions_are_exact_and_only_for_names(self):
        for name in ('dll_sha256', 'base_manifest_sha256', 'scenes_sha256'):
            ui.validate_json({name: 'abc'}, set())
            for value in (name, 'X' + name, name.upper(), 'HashSet', 'AppGuard', 'Org.BouncyCastle',
                          'dmm', 'DPoint', 'token', 'password', 'auth', 'login', 'secret', 'encrypt',
                          'key', 'license', 'crypt', 'sign', 'cert', 'session', 'Unagi.Payment'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    ui.validate_json({name: [{'a': value}]}, set())
                if value != name:
                    with self.subTest(value=value), self.assertRaises(ValueError):
                        ui.validate_json({'a': [{value: 1}]}, set())

    def test_usernames(self):
        with patch.object(Path, 'home', return_value=Path('Alice')), \
                patch.dict(os.environ, USERNAME='Bob', USER='Jo'), \
                patch.object(ui.getpass, 'getuser', return_value='X'):
            for value in ('aAlicEb', 'xbOb!', 'hi_JO_there', 'x', 'a_X_2'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    ui.validate_json({'a': [value]})
            ui.validate_text('joined 2Jo abcX')
        with patch.object(ui.getpass, 'getuser', side_effect=OSError):
            self.assertIsNone(ui.safe_getpass_user())

    def test_dll_short_and_long_users(self):
        for encoding in ('utf-8', 'utf-16le'):
            users = {'z', 'AX', 'Alice'}
            ui.validate_dll('z MAX ax z/ temp/az/ zzz'.encode(encoding), users)
            for value in ('SomeALiCEx', r'C:\z\file', '/Ax/', '/AX', 'bin/Z'):
                with self.subTest(value=value, encoding=encoding), self.assertRaises(ValueError):
                    ui.validate_dll(value.encode(encoding), users)

    def test_redaction_counts_occurrences_and_preserves_safe_text(self):
        stream = BytesIO()
        writer = ui.Archive(stream, {'Alice'})
        for name in ('Alice', 'Alice', 'secret', '/tmp/a', 'abc'):
            writer.text('object_name', name)
        self.assertEqual(writer.redactions, {'object_name': 4})
        self.assertEqual(stream.getvalue(), struct.pack('<5i', 0, 0, 0, 0, 3) + b'abc')


def graph(scene):
    db = sqlite3.connect(':memory:')
    idx = 'scene' if scene else 'file_idx'
    db.executescript(f"""
        CREATE TABLE game_objects({idx},path_id,transform_id,is_active,component_count,name);
        CREATE TABLE transforms({idx},path_id,game_object_id,parent_id,is_rect,pos_x,pos_y,scale_x,scale_y,
            anchor_min_x,anchor_min_y,anchor_max_x,anchor_max_y,anchored_x,anchored_y,size_x,size_y,pivot_x,pivot_y);
        CREATE TABLE components({idx},path_id,game_object_id,type_name,mb_class);
        CREATE TABLE ui_nodes({idx},path_id,game_object_id,type_name,render_mode,sorting_order,override_sorting,
            alpha,interactable,blocks_raycasts,camera_depth,clear_flags,controller_file_id,controller_path_id);
    """)
    if scene:
        db.executescript("CREATE TABLE scenes(scene,path); INSERT INTO scenes VALUES (0,'Test');")
    else:
        db.executescript("CREATE TABLE base_files(file_idx,file,is_binary); "
                         "INSERT INTO base_files VALUES (0,'private_key',1),(1,'manifest',0);")

    def part(pid, owner, kind, **fields):
        db.execute("INSERT INTO components VALUES (0,?,?,?,'')", (pid, owner, kind))
        if fields:
            db.execute(f"INSERT INTO ui_nodes({idx},path_id,game_object_id,type_name,{','.join(fields)}) "
                       f"VALUES (0,?,?,?,{','.join('?' * len(fields))})", (pid, owner, kind, *fields.values()))

    stretch = (0, 0, 1, 1, 0, 0, 0, 0, .5, .5)

    def node(pid, parent=0, active=True, scale=(1, 1), layout=stretch, pos=(0, 0)):
        db.execute("INSERT INTO game_objects VALUES (0,?,?,?,0,'Object')", (pid, 100 + pid, active))
        db.execute("INSERT INTO transforms VALUES (0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (100 + pid, pid, parent + 100 if parent else 0, layout is not None, *pos, *scale,
                    *(layout or (None,) * 10)))
        part(100 + pid, pid, 'RectTransform' if layout else 'Transform')
        part(200 + pid, pid, 'MonoBehaviour')

    node(1, active=scene)
    if scene:
        node(2, 1, scale=(.5, 2), layout=(.25, .25, .75, .75, 10, -5, -100, 50, .25, .75))
        node(3, 2, scale=(-1, 1), layout=(1, 0, 1, 0, -20, 10, 80, 30, .5, .5))
        node(4, 1, active=False)
        node(5, 4)
        node(6, 1)
        node(7, 1)
        node(8, layout=None, pos=(2, 3))
        node(9, 8, scale=(0, 0), layout=(0,) * 10)
        node(10, 9, scale=(0, 1))
        node(11, 8)
        node(12, 6)
        node(13, 7)
        part(301, 1, 'CanvasGroup', alpha=.5, interactable=1, blocks_raycasts=1)
        part(302, 2, 'CanvasGroup', alpha=.25, interactable=1, blocks_raycasts=1)
        part(306, 6, 'CanvasGroup', alpha=.8, interactable=0, blocks_raycasts=1)
        part(307, 7, 'CanvasGroup', alpha=1, interactable=1, blocks_raycasts=0)
        part(401, 1, 'Canvas', render_mode=2, sorting_order=5, override_sorting=0)
        part(402, 2, 'Canvas', render_mode=2, sorting_order=7, override_sorting=0)
        part(403, 3, 'Canvas', render_mode=2, sorting_order=-1, override_sorting=1)
        part(409, 9, 'Canvas', render_mode=1, sorting_order=8, override_sorting=0)
        part(501, 1, 'Camera', camera_depth=3, clear_flags=1)
        part(502, 2, 'Camera', camera_depth=-2, clear_flags=1)
        part(601, 1, 'Animator', controller_file_id=2, controller_path_id=42)
    db.execute('UPDATE game_objects SET component_count=(SELECT count(*) FROM components '
               'WHERE game_object_id=game_objects.path_id)')
    return db


def synthetic(**changes):
    stream = BytesIO()
    with closing(graph(True)) as scene, closing(graph(False)) as base, \
            closing(sqlite3.connect(':memory:')) as wiring, \
            closing(sqlite3.connect(':memory:')) as prefab_graph, \
            closing(sqlite3.connect(':memory:')) as prefabs:
        wiring.execute('CREATE TABLE persistent_edges(source_domain,container,source_id,source_class,'
                       'event_field,file_id,target_id,target_class,method,resolution_status)')
        calls = [('scene', '0', 201, 0, target) for target in (203, 3, 205, 212, 213, 0, 999)]
        calls.extend([('scene', '0', 201, 1, 203), ('scene', '0', 205, 0, 201),
                      ('base', 'private_key', 201, 0, 201), ('prefab', 'menu', 201, 0, 203)])
        wiring.executemany("INSERT INTO persistent_edges VALUES (?,?,?,'Button','Press',?,?,'Ui','Login','ok')",
                           calls)
        prefab_graph.execute('CREATE TABLE prefab_bundles(bundle_idx INTEGER PRIMARY KEY, bundle TEXT UNIQUE)')
        prefab_graph.execute('INSERT INTO prefab_bundles VALUES (0, ?)', ('menu',))
        prefabs.execute('CREATE TABLE components(bundle TEXT, id INTEGER)')
        prefabs.execute('INSERT INTO components VALUES (?, ?)', ('menu', 201))
        dbs = dict(scene_graph=scene, base_graph=base, ui_wiring=wiring,
                   prefab_graph=prefab_graph, prefabs=prefabs)
        for name, sql in changes.items():
            dbs[name].execute(sql)
        redactions = ui.Archive(stream, set()).write(dbs)
    return stream.getvalue(), redactions


@unittest.skipUnless(shutil.which('dotnet'), 'Requires .NET SDK')
class RuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.dll = ui.compile_runtime(cls.root)
        cls.archive = cls.root / ui.ARCHIVE
        cls.raw, cls.redactions = synthetic()
        cls.archive.write_bytes(cls.raw)
        cls.data = ui.run_runtime(cls.dll, cls.archive, inspect=True)
        cls.report = cls.data['report']
        cls.nodes = {n['Id']: n for n in cls.data['nodes'] if n['Domain'] == 0}

    def test_build_reproducible(self):
        with TemporaryDirectory() as second:
            other = ui.compile_runtime(Path(second))
            self.assertEqual(self.dll.read_bytes(), other.read_bytes())

    def test_layout_stretch_anchor_scale_and_mirror(self):
        self.assertEqual(self.nodes[1]['bounds'], [0, 0, 1600, 900])
        self.assertEqual(self.nodes[2]['bounds'], [522.5, -192.5, 872.5, 807.5])
        self.assertEqual(self.nodes[3]['bounds'], [842.5, -202.5, 882.5, -142.5])
        self.assertEqual(self.report['layout_rects_solved'], 13)
        self.assertEqual(self.report['layout_positive_area_rects'], 12)
        self.assertEqual(self.report['layout_non_finite'], 0)

    def test_non_rect_parent_and_screen_canvas(self):
        self.assertEqual(self.nodes[11]['bounds'], [2, 3, 1602, 903])
        self.assertEqual(self.nodes[9]['bounds'], [0, 0, 1600, 900])
        self.assertEqual(self.nodes[10]['bounds'], [800, 0, 800, 900])
        self.assertEqual(self.report['layout_zero_or_neg_area_rects'], 1)

    def test_negative_size_and_transparent_interactable_group(self):
        raw, _ = synthetic(scene_graph='UPDATE transforms SET size_x=-10 WHERE path_id=103')
        self.archive.write_bytes(raw)
        self.assertEqual(ui.run_runtime(self.dll, self.archive)['layout_zero_or_neg_area_rects'], 2)
        raw, _ = synthetic(scene_graph='UPDATE ui_nodes SET alpha=0 WHERE path_id=301')
        self.archive.write_bytes(raw)
        result = ui.run_runtime(self.dll, self.archive, inspect=True)
        self.assertEqual(result['nodes'][2]['EffectiveAlpha'], 0)
        self.assertEqual(result['report']['reachable_bound_events'], 2)

    def test_inheritance_and_activation(self):
        self.assertEqual(self.report['active_self_count'], 12)
        self.assertEqual(self.report['active_in_hierarchy_count'], 11)
        self.assertEqual(self.report['inactive_by_ancestor_count'], 1)
        self.assertFalse(self.nodes[5]['ActiveInHierarchy'])
        self.assertTrue(self.nodes[3]['ActiveInHierarchy'])
        self.assertEqual(self.nodes[3]['EffectiveAlpha'], .125)
        self.assertFalse(self.nodes[12]['EffectiveInteractable'])
        self.assertTrue(self.nodes[12]['EffectiveBlocksRaycasts'])
        self.assertFalse(self.nodes[13]['EffectiveBlocksRaycasts'])
        self.assertTrue(self.nodes[13]['EffectiveInteractable'])
        self.assertEqual(self.report['canvas_groups_blocking'], 3)
        self.assertEqual(self.report['canvas_groups_non_interactable'], 1)

    def test_canvas_and_camera_order(self):
        self.assertEqual(self.data['cameras'], [502, 501])
        self.assertEqual(self.data['canvases'], [403, 401, 402, 409])
        self.assertEqual(self.nodes[2]['SortingOrder'], 5)
        self.assertEqual(self.nodes[3]['SortingOrder'], -1)
        self.assertEqual(self.report['root_canvases'], 2)
        self.assertEqual(self.report['nested_override_sorting_canvases'], 1)
        self.assertEqual(self.report['animators'], 1)

    def test_event_binding_with_overlapping_ids_and_redactions(self):
        self.assertNotIn(b'Login', self.raw)
        self.assertNotIn(b'private_key', self.raw)
        self.assertEqual(self.redactions['redacted_strings'], 13)
        self.assertEqual(self.data['reachable'], [True, True] + [False] * 9)
        expected = dict(scene_event_edges=9, base_event_edges=1, prefab_event_edges=1,
                        evaluated_event_edges=10, stored_event_edges_total=11,
                        bound_local_targets=7, null_event_targets=1,
                        missing_local_targets=1, external_event_targets=1, reachable_bound_events=2,
                        inactive_or_blocked_events=5, roundtrip_bytes=len(self.raw), parity_mismatches=0)
        self.assertEqual({k: self.report[k] for k in expected}, expected)

    def test_invalid_archive_rejected(self):
        for description, raw in [('empty', b''), ('magic', b'0000' + self.raw[4:]),
                                 ('truncated', self.raw[:-1]), ('extra', self.raw + b'\0'),
                                 ('count', b'UIS1\xff\xff\xff\xff'),
                                 ('invalid utf8', self.raw.replace(b'Test', b'\xffest', 1)),
                                 ('length', self.raw[:13] + struct.pack('<i', 2**30) + self.raw[17:])]:
            with self.subTest(description=description), self.assertRaises(ValueError):
                self.archive.write_bytes(raw)
                ui.run_runtime(self.dll, self.archive)

    def test_prefab_edge_validation(self):
        for sql, regex in [
            ("UPDATE persistent_edges SET container='missing_prefab' WHERE source_domain='prefab'", 'prefab container'),
            ("UPDATE persistent_edges SET source_id=999999 WHERE source_domain='prefab'", 'prefab source'),
            ("UPDATE persistent_edges SET file_id=1, target_id=0 WHERE source_domain='prefab'", 'prefab target'),
        ]:
            with self.subTest(sql=sql), self.assertRaisesRegex(ValueError, regex):
                synthetic(ui_wiring=sql)
        old = struct.pack('<Biqiq', 2, 0, 201, 0, 203)
        new = struct.pack('<Biqiq', 2, 0, 201, 1, 0)
        self.assertEqual(self.raw.count(old), 1)
        self.archive.write_bytes(self.raw.replace(old, new, 1))
        with self.assertRaises(ValueError):
            ui.run_runtime(self.dll, self.archive)

    def test_invalid_graph_rejected(self):
        for name, sql in [('scene_graph', 'UPDATE transforms SET parent_id=103 WHERE path_id=101'),
                          ('scene_graph', 'UPDATE transforms SET parent_id=9999 WHERE path_id=101'),
                          ('scene_graph', 'UPDATE transforms SET scale_x=1e999 WHERE path_id=101'),
                          ('scene_graph', 'UPDATE game_objects SET is_active=2 WHERE path_id=1'),
                          ('scene_graph', 'UPDATE components SET game_object_id=2 WHERE path_id=101'),
                          ('ui_wiring', 'UPDATE persistent_edges SET source_id=999 WHERE rowid=1')]:
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                self.archive.write_bytes(synthetic(**{name: sql})[0])
                ui.run_runtime(self.dll, self.archive)


class PublicationTests(unittest.TestCase):
    def test_atomic_rollback_and_archive_guard(self):
        with TemporaryDirectory() as tmp:
            recovery = Path(tmp)
            stage = recovery / 'stage'
            stage.mkdir()
            target = recovery / 'ui_scene_runtime'
            target.mkdir()
            for name in ui.ARTIFACTS:
                (stage / name).write_bytes(b'{}')
                if name != ui.CONFIG:
                    (target / name).write_bytes(b'old')
            (recovery / ui.SUMMARY).write_bytes(b'original')
            summary = dict(dll_sha256=ui.digest(stage / ui.DLL))
            archive = stage / ui.ARCHIVE
            archive.touch()
            with self.assertRaisesRegex(ValueError, 'archive cleanup'):
                ui.publish(stage, recovery, summary)
            archive.unlink()
            replace = Path.replace

            def failing_replace(src, dest):
                if src == stage / ui.SUMMARY:
                    raise OSError('injected late failure')
                return replace(src, dest)

            with patch.object(Path, 'replace', failing_replace), self.assertRaisesRegex(OSError, 'injected'):
                ui.publish(stage, recovery, summary)
            self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()},
                             {name: b'old' for name in ui.ARTIFACTS if name != ui.CONFIG})
            self.assertEqual((recovery / ui.SUMMARY).read_bytes(), b'original')
            self.assertFalse(list(recovery.rglob('*.bak')))


def live_counts(databases):
    """Independent upward walks for the activation and receiver checks, scoped by container."""
    active_count = reachable_count = bound_count = 0
    for domain, column in [('scene', 'scene'), ('base', 'file_idx')]:
        db = databases[domain + '_graph']
        base_names = {} if domain == 'scene' else dict(db.execute('SELECT file,file_idx FROM base_files'))
        owners = {(idx, pid): owner for idx, pid, owner in db.execute(
            f'SELECT {column},path_id,game_object_id FROM components')}
        blocked = set(db.execute(f'SELECT {column},game_object_id FROM ui_nodes WHERE '
                                 "type_name='CanvasGroup' AND (interactable=0 OR blocks_raycasts=0)"))
        objects = {(idx, pid): (active, owners.get((idx, parent))) for idx, pid, active, parent in db.execute(
            f'SELECT o.{column},o.path_id,o.is_active,t.parent_id FROM game_objects o JOIN transforms t '
            f'ON o.{column}=t.{column} AND o.transform_id=t.path_id')}
        reachable = set()
        for idx, pid in objects:
            current = pid
            allowed = True
            while current:
                active, parent = objects[idx, current]
                if not active:
                    break
                if (idx, current) in blocked:
                    allowed = False
                current = parent
            else:
                active_count += 1
                if allowed:
                    reachable.add((idx, pid))
        for label, src, target in databases['ui_wiring'].execute(
                'SELECT container,source_id,target_id FROM persistent_edges '
                'WHERE source_domain=? AND target_id<>0 AND file_id=0', (domain,)):
            idx = int(label) if domain == 'scene' else base_names[label]
            receiver = owners.get((idx, target), target)
            if (idx, receiver) in objects:
                bound_count += 1
                if (idx, owners[idx, src]) in reachable and (idx, receiver) in reachable:
                    reachable_count += 1
    return active_count, bound_count, reachable_count


@unittest.skipUnless(ui.CATALOG_PATH.is_file() and ui.METADATA.is_file()
                     and all((RECOVERY / (name + '.sqlite3')).is_file()
                             for name in (*ui.DATABASES, 'prefab_graph', 'prefabs')),
                     'Requires local snapshot')
class LiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.recovery = cls.root / 'recovery'
        cls.recovery.mkdir()
        shutil.copyfile(ui.OUT / 'code.json', cls.root / 'code.json')
        for name in ui.DATABASES:
            for suffix in ('.sqlite3', '_summary.json'):
                shutil.copyfile(RECOVERY / (name + suffix), cls.recovery / (name + suffix))
        for file_name in ('prefab_graph.sqlite3', 'prefab_graph_summary.json',
                          'prefabs.sqlite3', 'prefab_summary.json'):
            shutil.copyfile(RECOVERY / file_name, cls.recovery / file_name)

    def test_code_catalog_and_metadata_pins(self):
        code = self.root / 'code.json'
        original = code.read_bytes()
        for args in [dict(catalog=code), dict(metadata=code)]:
            with self.assertRaisesRegex(ValueError, 'code pins'), ui.snapshot(self.root, **args):
                self.fail('unverified inputs')
        for name in ('version', 'dmm_catalog', 'dmm_metadata_sha256'):
            try:
                code.write_text(json.dumps({**json.loads(original), name: 'bad'}), encoding='utf-8')
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'code pins'), \
                        patch.object(ui, 'TemporaryDirectory', side_effect=AssertionError):
                    ui.build(self.root)
            finally:
                code.write_bytes(original)

    def test_graph_summary_and_source_pins(self):
        for name in ui.DATABASES:
            field = ui.MANIFESTS[name][0] if name in ui.MANIFESTS else 'metadata'
            summary = self.recovery / (name + '_summary.json')
            original = summary.read_bytes()
            try:
                summary.write_text(json.dumps({**json.loads(original), field: 'bad'}), encoding='utf-8')
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, name + ' summary'), \
                        ui.snapshot(self.root):
                    self.fail('summary drift')
            finally:
                summary.write_bytes(original)
            path = self.recovery / (name + '.sqlite3')
            try:
                with closing(sqlite3.connect(path)) as db:
                    db.execute(f"UPDATE source SET {field}='bad'")
                    db.commit()
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, name + ' integrity'), \
                        ui.snapshot(self.root):
                    self.fail('source drift')
            finally:
                shutil.copyfile(RECOVERY / path.name, path)

    def test_snapshot_readonly_and_late_drift(self):
        path = self.recovery / 'ui_wiring_summary.json'
        original = path.read_bytes()
        try:
            with self.assertRaisesRegex(ValueError, 'input drift'), ui.snapshot(self.root) as (_, dbs):
                for db in dbs.values():
                    with self.assertRaises(sqlite3.OperationalError):
                        db.execute("UPDATE source SET version='bad'")
                path.write_bytes(original + b' ')
        finally:
            path.write_bytes(original)

    def test_live_parity(self):
        def publish(pairs):
            self.assertFalse(list(self.recovery.rglob(ui.ARCHIVE)))
            return ui.recover_media_and_ui.publish_atomic_set(pairs)

        with patch.object(ui, 'publish_atomic_set', side_effect=publish) as atomic:
            report = ui.build(self.root)
            atomic.assert_called_once()
        with ui.snapshot(self.root) as (pins, dbs):
            self.assertEqual({k: report[k] for k in pins}, pins)
            self.assertEqual(live_counts(dbs), (report['active_in_hierarchy_count'],
                                               report['bound_local_targets'], report['reachable_bound_events']))
        self.assertEqual(report['errors'], [])
        self.assertEqual(report['parity_mismatches'], 0)
        self.assertEqual(report['missing_local_targets'], 0)
        self.assertGreater(report['roundtrip_bytes'], 0)
        self.assertEqual(report['redacted_strings'], sum(report['redacted_by_field'].values()))
        self.assertEqual(report['active_self_count'], 108056)
        self.assertEqual(report['layout_positive_area_rects'] + report['layout_zero_or_neg_area_rects'], 119677)
        self.assertEqual(report['stored_event_edges_total'], 87314)
        self.assertEqual(report['evaluated_event_edges'], 27870)
        self.assertEqual(report['prefab_event_edges'], 59444)
        self.assertEqual(report['root_canvases'] + report['nested_canvases'], 2807)
        self.assertEqual(report['game_objects'], 121027)
        self.assertEqual(report['components'], 413376)
        self.assertEqual(report['ui_nodes_total'], 6046)
        built = self.recovery / 'ui_scene_runtime'
        for directory in [built, TARGET] if TARGET.exists() else [built]:
            self.assertEqual({p.name for p in directory.iterdir()}, set(ui.ARTIFACTS))
            self.assertEqual((directory / 'verified.json').read_bytes(),
                             (directory.parent / ui.SUMMARY).read_bytes())
            self.assertEqual(json.loads((directory / 'verified.json').read_bytes()), report)
            self.assertEqual(ui.digest(directory / ui.DLL), report['dll_sha256'])
            ui.validate_dll((directory / ui.DLL).read_bytes())
            for path in directory.glob('*.json'):
                ui.validate_json(json.loads(path.read_bytes()))
            for path in directory.glob('*.cs'):
                ui.validate_text(path.read_text('utf-8'))
            self.assertEqual((directory / ui.SOURCES[0]).read_text('utf-8'), ui.RUNTIME)
            self.assertEqual((directory / ui.SOURCES[1]).read_bytes(),
                             (ui.TEMPLATES / (ui.SOURCES[1] + '.in')).read_bytes())


if __name__ == '__main__':
    unittest.main()
