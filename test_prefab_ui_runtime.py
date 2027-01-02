"""Tests for the pure C# Prefab UI instantiation, CanvasGroup gating, and event reachability runtime."""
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

import recover_prefab_ui_runtime as pui

RECOVERY = pui.OUT / 'recovery'
TARGET = RECOVERY / 'prefab_ui_runtime'


class PrivacyTests(unittest.TestCase):
    def test_clean_import(self):
        subprocess.run(
            [sys.executable, '-B', '-c',
             "import sys, recover_prefab_ui_runtime; "
             "mods = {n.split('.')[0] for n in sys.modules}; "
             "assert 'UnityPy' not in mods and 'metadata_extract' not in mods"],
            check=True,
        )

    def test_paths(self):
        roots = ('etc home Users usr lib bin sbin srv var tmp opt root mnt workspace private '
                 'Volumes System Applications Library').split()
        for value in [r'Z:\a', 'c:/a', r'\\pc\folder', '//pc/share', 'FiLE:///foo', '/foo',
                      *('/' + root.upper() + '/a' for root in roots)]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                pui.validate_text(value, set())
        for safe in ('prefabs/menu/hero', 'prefabs/home/raid_btn', '<redacted:prefab_437>'):
            with self.subTest(safe=safe):
                pui.validate_text(safe, set())

    def test_json_exemptions_are_exact_and_only_for_names(self):
        for name in ('dll_sha256', 'prefabs_manifest_sha256'):
            pui.validate_json({name: 'abc'}, set())
            for value in (name, 'X' + name, name.upper(), 'HashSet', 'AppGuard', 'Org.BouncyCastle',
                          'dmm', 'DPoint', 'token', 'password', 'auth', 'login', 'secret', 'encrypt',
                          'key', 'license', 'crypt', 'sign', 'cert', 'session', 'Unagi.Payment'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    pui.validate_json({name: [{'a': value}]}, set())
                if value != name:
                    with self.subTest(value=value), self.assertRaises(ValueError):
                        pui.validate_json({'a': [{value: 1}]}, set())

    def test_usernames(self):
        with patch.object(Path, 'home', return_value=Path('Alice')), \
                patch.dict(os.environ, USERNAME='Bob', USER='Jo'), \
                patch.object(pui.getpass, 'getuser', return_value='X'):
            for value in ('aAlicEb', 'xbOb!', 'hi_JO_there', 'x', 'a_X_2'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    pui.validate_json({'a': [value]})
            pui.validate_text('joined 2Jo abcX')
        with patch.object(pui.getpass, 'getuser', side_effect=OSError):
            self.assertIsNone(pui.safe_getpass_user())

    def test_dll_short_and_long_users(self):
        for encoding in ('utf-8', 'utf-16le'):
            users = {'z', 'AX', 'Alice'}
            pui.validate_dll('z MAX ax z/ temp/az/ zzz'.encode(encoding), users)
            for value in ('SomeALiCEx', r'C:\z\file', '/Ax/', '/AX', 'bin/Z'):
                with self.subTest(value=value, encoding=encoding), self.assertRaises(ValueError):
                    pui.validate_dll(value.encode(encoding), users)

    def test_redaction_counts_occurrences_and_preserves_safe_text(self):
        buf = bytearray()
        writer = pui.ArchiveWriter(BytesIO(), {'Alice'})
        for name in ('Alice', 'Alice', 'secret', '/tmp/a', 'prefabs/home/raid_btn'):
            writer.encode_text(buf, 'bundle_name', name)
        self.assertEqual(writer.redactions, {'bundle_name': 4})
        expected = struct.pack('<5i', 0, 0, 0, 0, len(b'prefabs/home/raid_btn')) + b'prefabs/home/raid_btn'
        self.assertEqual(bytes(buf), expected)


def build_synthetic_dbs(**changes):
    pg = sqlite3.connect(':memory:')
    pf = sqlite3.connect(':memory:')
    uw = sqlite3.connect(':memory:')

    pg.executescript("""
        CREATE TABLE prefab_bundles(
            bundle_idx INTEGER PRIMARY KEY, bundle TEXT UNIQUE, digest TEXT,
            roots INTEGER, max_depth INTEGER, bundle_redacted INTEGER, target_monobehaviours INTEGER
        );
        CREATE TABLE game_objects(
            bundle_idx INTEGER, path_id INTEGER, transform_id INTEGER,
            is_active INTEGER, component_count INTEGER, mb_count INTEGER
        );
        CREATE TABLE transforms(
            bundle_idx INTEGER, path_id INTEGER, game_object_id INTEGER,
            parent_id INTEGER, is_rect INTEGER, sibling_index INTEGER, child_count INTEGER, depth INTEGER
        );
        CREATE TABLE ui_nodes(
            bundle_idx INTEGER, path_id INTEGER, type_name TEXT, game_object_id INTEGER,
            render_mode INTEGER, sorting_order INTEGER, alpha REAL,
            interactable INTEGER, blocks_raycasts INTEGER,
            controller_file_id INTEGER, controller_path_id INTEGER
        );
    """)
    pf.executescript("""
        CREATE TABLE bundles(bundle TEXT PRIMARY KEY, digest TEXT);
        CREATE TABLE components(bundle TEXT, id INTEGER, game_object INTEGER, enabled INTEGER, class TEXT);
    """)
    uw.executescript("""
        CREATE TABLE persistent_edges(
            source_domain TEXT, container TEXT, source_id INTEGER, source_class TEXT,
            event_field TEXT, file_id INTEGER, target_id INTEGER, target_class TEXT, method TEXT
        );
    """)

    # Bundle 0: 9 GameObjects with hierarchy, Canvas, CanvasGroup, Animator, MBs, and all event categories.
    # Tree:
    #   1 (root, active=1, Canvas mode=2 order=5, CG alpha=0.5 inter=1 blocks=1)
    #     ├── 2 (active=1, Canvas mode=2 order=9, CG alpha=0.25 inter=1 blocks=1)
    #     │     └── 3 (active=1, Animator 601)
    #     ├── 4 (active=0)
    #     │     └── 5 (active=1 -> inactive by ancestor)
    #     ├── 6 (active=1, CG alpha=0.8 inter=0 blocks=1)
    #     │     └── 12 (active=1 -> non-interactable by ancestor)
    #     └── 7 (active=1, CG alpha=1.0 inter=1 blocks=0)
    #           └── 13 (active=1 -> non-blocking by ancestor)
    pg.execute(
        "INSERT INTO prefab_bundles VALUES (0, 'prefabs/home/test_panel', 'dig0', 1, 2, 0, 7)"
    )
    # Bundle 1: 0-GO redacted bundle with 1 standalone ScriptableObject target MB (matched by digest).
    pg.execute(
        "INSERT INTO prefab_bundles VALUES (1, '<redacted:prefab_1>', 'dig1', 0, 0, 1, 1)"
    )

    nodes = [
        # (go_id, parent_go_id, is_active, is_rect, sib, child_cnt, depth, comp_cnt, mb_cnt)
        (1, 0, 1, 1, -1, 4, 0, 5, 2),
        (2, 1, 1, 1, 0, 1, 1, 3, 0),
        (3, 2, 1, 1, 0, 0, 2, 4, 2),
        (4, 1, 0, 0, 1, 1, 1, 1, 0),
        (5, 4, 1, 1, 0, 0, 2, 2, 1),
        (6, 1, 1, 1, 2, 1, 1, 2, 0),
        (12, 6, 1, 1, 0, 0, 2, 2, 1),
        (7, 1, 1, 1, 3, 1, 1, 2, 0),
        (13, 7, 1, 1, 0, 0, 2, 2, 1),
    ]
    for go_id, parent_go, active, is_rect, sib, child_cnt, depth, comp_cnt, mb_cnt in nodes:
        tid = 100 + go_id
        ptid = 100 + parent_go if parent_go else 0
        pg.execute('INSERT INTO game_objects VALUES (0,?,?,?,?,?)', (go_id, tid, active, comp_cnt, mb_cnt))
        pg.execute('INSERT INTO transforms VALUES (0,?,?,?,?,?,?,?)',
                   (tid, go_id, ptid, is_rect, sib, child_cnt, depth))

    pg.executemany(
        'INSERT INTO ui_nodes VALUES (0,?,?,?,?,?,?,?,?,?,?)',
        [
            (401, 'Canvas', 1, 2, 5, None, None, None, None, None),
            (402, 'Canvas', 2, 2, 9, None, None, None, None, None),
            (301, 'CanvasGroup', 1, None, None, 0.5, 1, 1, None, None),
            (302, 'CanvasGroup', 2, None, None, 0.25, 1, 1, None, None),
            (306, 'CanvasGroup', 6, None, None, 0.8, 0, 1, None, None),
            (307, 'CanvasGroup', 7, None, None, 1.0, 1, 0, None, None),
            (601, 'Animator', 3, None, None, None, None, None, 0, 777),
        ],
    )

    pf.executemany('INSERT INTO bundles VALUES (?,?)', [
        ('prefabs/home/test_panel', 'dig0'),
        ('prefabs/login_secret/config', 'dig1'),
    ])
    pf.executemany('INSERT INTO components VALUES (?,?,?,?,?)', [
        ('prefabs/home/test_panel', 201, 1, 1, 'ButtonEx'),
        ('prefabs/home/test_panel', 202, 1, 0, 'ButtonEx'),  # disabled sender
        ('prefabs/home/test_panel', 203, 3, 1, 'PanelController'),
        ('prefabs/home/test_panel', 204, 3, 0, 'PanelController'),  # disabled target
        ('prefabs/home/test_panel', 205, 5, 1, 'PanelController'),
        ('prefabs/home/test_panel', 212, 12, 1, 'PanelController'),
        ('prefabs/home/test_panel', 213, 13, 1, 'PanelController'),
        ('prefabs/login_secret/config', 901, 0, 1, 'GlobalSettings'),
    ])

    edges = [
        # (src, fid, tgt, method)
        (201, 0, 203, 'OnOpen'),    # bound MB, reachable
        (201, 0, 204, 'OnClose'),   # bound MB, target disabled -> unreachable
        (201, 0, 601, 'Play'),      # bound Animator, reachable
        (201, 0, 3, 'SetActive'),   # bound GO, reachable
        (201, 0, 205, 'OnOpen'),    # bound MB, inactive by ancestor -> unreachable
        (201, 0, 212, 'OnOpen'),    # bound MB, non-interactable ancestor -> unreachable
        (201, 0, 213, 'OnOpen'),    # bound MB, non-blocking ancestor -> unreachable
        (202, 0, 203, 'Login'),     # bound MB, sender disabled -> unreachable + method redacted!
        (201, 0, 0, 'NoOp'),        # null target
        (201, 1, 203, 'ExtCall'),   # external target
        (201, 0, 9999, 'SetText'),  # unbound local other component
    ]
    uw.executemany(
        "INSERT INTO persistent_edges VALUES ('prefab','prefabs/home/test_panel',?,'ButtonEx','m_OnClick',?,?,'Target',?)",
        edges,
    )

    dbs = dict(prefab_graph=pg, prefabs=pf, ui_wiring=uw)
    for name, sql in changes.items():
        dbs[name].execute(sql)

    stream = BytesIO()
    with closing(pg), closing(pf), closing(uw):
        redactions = pui.ArchiveWriter(stream, set()).write(dbs)
    return stream.getvalue(), redactions


@unittest.skipUnless(shutil.which('dotnet'), 'Requires .NET SDK')
class SyntheticRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.dll = pui.compile_runtime(cls.root)
        cls.archive = cls.root / pui.ARCHIVE
        cls.raw, cls.redactions = build_synthetic_dbs()
        cls.archive.write_bytes(cls.raw)
        cls.data = pui.run_runtime(cls.dll, cls.archive, inspect_bundle=0)
        cls.report = cls.data['report']
        cls.bundle = cls.data['bundle']
        cls.nodes = {n['Id']: n for n in cls.bundle['nodes']}

    def test_build_reproducible(self):
        with TemporaryDirectory() as second:
            other = pui.compile_runtime(Path(second))
            self.assertEqual(self.dll.read_bytes(), other.read_bytes())

    def test_hierarchy_and_active_propagation(self):
        self.assertEqual(self.report['bundles'], 2)
        self.assertEqual(self.report['zero_go_bundles'], 1)
        self.assertEqual(self.report['script_bearing_bundles'], 2)
        self.assertEqual(self.report['event_bearing_bundles'], 1)
        self.assertEqual(self.report['game_objects'], 9)
        self.assertEqual(self.report['transforms'], 1)
        self.assertEqual(self.report['rect_transforms'], 8)
        self.assertEqual(self.report['roots'], 1)
        self.assertEqual(self.report['max_depth'], 2)
        self.assertEqual(self.report['active_self_count'], 8)
        self.assertEqual(self.report['active_in_hierarchy_count'], 7)
        self.assertEqual(self.report['inactive_by_ancestor_count'], 1)
        self.assertTrue(self.nodes[3]['ActiveInHierarchy'])
        self.assertFalse(self.nodes[5]['ActiveInHierarchy'])

    def test_canvas_and_canvas_group_gating(self):
        self.assertEqual(self.report['canvases'], 2)
        self.assertEqual(self.report['root_canvases'], 1)
        self.assertEqual(self.report['nested_canvases'], 1)
        self.assertEqual(self.report['canvas_render_mode_world'], 2)
        self.assertEqual(self.report['canvas_groups'], 4)
        self.assertEqual(self.report['cameras'], 0)
        self.assertEqual(self.report['animators'], 1)
        self.assertEqual(self.report['canvas_groups_non_finite_alpha'], 0)
        self.assertEqual(self.report['canvas_groups_blocking'], 3)
        self.assertEqual(self.report['canvas_groups_non_interactable'], 1)

        self.assertAlmostEqual(self.nodes[3]['EffectiveAlpha'], 0.125)
        self.assertTrue(self.nodes[3]['Reachable'])
        self.assertFalse(self.nodes[12]['EffectiveInteractable'])
        self.assertTrue(self.nodes[12]['EffectiveBlocksRaycasts'])
        self.assertFalse(self.nodes[12]['Reachable'])
        self.assertTrue(self.nodes[13]['EffectiveInteractable'])
        self.assertFalse(self.nodes[13]['EffectiveBlocksRaycasts'])
        self.assertFalse(self.nodes[13]['Reachable'])

    def test_event_binding_and_redactions(self):
        self.assertNotIn(b'Login', self.raw)
        self.assertEqual(self.redactions['redacted_strings'], 1)
        self.assertEqual(self.redactions['redacted_by_field'], {'method': 1})

        expected = dict(
            prefab_event_edges=11,
            missing_senders=0,
            null_event_targets=1,
            external_event_targets=1,
            bound_local_targets=8,
            bound_local_mb_targets=6,
            bound_local_animator_targets=1,
            bound_local_game_object_targets=1,
            unbound_local_other_component_targets=1,
            reachable_bound_events=3,
            inactive_or_blocked_events=5,
            sender_disabled_events=1,
            target_disabled_events=1,
            parity_mismatches=0,
            roundtrip_bytes=len(self.raw),
        )
        self.assertEqual({k: self.report[k] for k in expected}, expected)

        kinds = [e['target_kind'] for e in self.bundle['events']]
        reachable = [e['Reachable'] for e in self.bundle['events']]
        self.assertEqual(kinds, [
            'LocalMonoBehaviour', 'LocalMonoBehaviour', 'LocalAnimator', 'LocalGameObject',
            'LocalMonoBehaviour', 'LocalMonoBehaviour', 'LocalMonoBehaviour', 'LocalMonoBehaviour',
            'Null', 'External', 'UnboundLocalOtherComponent',
        ])
        self.assertEqual(reachable, [True, False, True, True, False, False, False, False, False, False, False])

    def test_corrupted_archives_rejected(self):
        for desc, raw in [
            ('empty', b''),
            ('magic', b'XXXX' + self.raw[4:]),
            ('version', self.raw[:4] + struct.pack('<I', 99) + self.raw[8:]),
            ('truncated', self.raw[:-1]),
            ('trailing', self.raw + b'\0'),
            ('negative_count', b'PUI1' + struct.pack('<Ii', 1, -1)),
            ('bad_utf8', self.raw.replace(b'ButtonEx', b'\xffuttonEx', 1)),
            ('bad_slice_len', self.raw[:12] + struct.pack('<i', 2**30) + self.raw[16:]),
        ]:
            with self.subTest(desc=desc), self.assertRaises(ValueError):
                self.archive.write_bytes(raw)
                pui.run_runtime(self.dll, self.archive)

        self.archive.write_bytes(self.raw)
        with self.assertRaises(ValueError):
            pui.run_runtime(self.dll, self.archive, inspect_bundle=99)

    def test_invalid_graphs_rejected(self):
        for name, sql in [
            ('prefab_graph', 'UPDATE transforms SET parent_id=103, sibling_index=0 WHERE path_id=101'),
            ('prefab_graph', 'UPDATE transforms SET parent_id=9999 WHERE path_id=102'),
            ('prefab_graph', 'UPDATE ui_nodes SET alpha=1e999 WHERE path_id=301'),
            ('prefab_graph', 'UPDATE game_objects SET is_active=2 WHERE path_id=1'),
            ('ui_wiring', 'UPDATE persistent_edges SET source_id=99999 WHERE rowid=1'),
        ]:
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                self.archive.write_bytes(build_synthetic_dbs(**{name: sql})[0])
                pui.run_runtime(self.dll, self.archive)


class PublicationTests(unittest.TestCase):
    def test_atomic_rollback_and_archive_guard(self):
        with TemporaryDirectory() as tmp:
            recovery = Path(tmp)
            stage = recovery / 'stage'
            stage.mkdir()
            target = recovery / 'prefab_ui_runtime'
            target.mkdir()
            for name in pui.ARTIFACTS:
                (stage / name).write_bytes(b'{}')
                if name != pui.CONFIG:
                    (target / name).write_bytes(b'old')
            (recovery / pui.SUMMARY).write_bytes(b'original')
            summary = dict(dll_sha256=pui.digest(stage / pui.DLL))
            archive = stage / pui.ARCHIVE
            archive.touch()
            with self.assertRaisesRegex(ValueError, 'archive cleanup'):
                pui.publish(stage, recovery, summary)
            archive.unlink()

            replace = Path.replace

            def failing_replace(src, dest):
                if src == stage / pui.SUMMARY:
                    raise OSError('injected late failure')
                return replace(src, dest)

            with patch.object(Path, 'replace', failing_replace), self.assertRaisesRegex(OSError, 'injected'):
                pui.publish(stage, recovery, summary)
            self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()},
                             {name: b'old' for name in pui.ARTIFACTS if name != pui.CONFIG})
            self.assertEqual((recovery / pui.SUMMARY).read_bytes(), b'original')
            self.assertFalse(list(recovery.rglob('*.bak')))


@unittest.skipUnless(TARGET.is_dir() and (RECOVERY / pui.SUMMARY).is_file(), 'Requires published live artifacts')
class LiveArtifactTests(unittest.TestCase):
    def test_published_artifacts_and_counts(self):
        self.assertFalse(list(RECOVERY.rglob(pui.ARCHIVE)))
        self.assertEqual({p.name for p in TARGET.iterdir()}, set(pui.ARTIFACTS))
        summary_bytes = (RECOVERY / pui.SUMMARY).read_bytes()
        self.assertEqual((TARGET / 'verified.json').read_bytes(), summary_bytes)

        summary = json.loads(summary_bytes)
        pui.validate_json(summary)
        self.assertEqual(pui.digest(TARGET / pui.DLL), summary['dll_sha256'])
        pui.validate_dll((TARGET / pui.DLL).read_bytes())
        for path in TARGET.glob('*.json'):
            pui.validate_json(json.loads(path.read_bytes()))
        for path in TARGET.glob('*.cs'):
            pui.validate_text(path.read_text('utf-8'))

        self.assertEqual(summary['version'], pui.VERSION)
        self.assertEqual(summary['catalog'], pui.CATALOG_464)
        self.assertEqual(summary['metadata'], pui.METADATA_464)
        self.assertEqual(summary['prefabs_manifest_sha256'], pui.PREFABS_MANIFEST_464)
        self.assertEqual(summary['bundles'], 13_893)
        self.assertEqual(summary['script_bearing_bundles'], 11_105)
        self.assertEqual(summary['event_bearing_bundles'], 2_433)
        self.assertEqual(summary['game_objects'], 2_866_855)
        self.assertEqual(summary['transforms'], 886_167)
        self.assertEqual(summary['rect_transforms'], 1_980_688)
        self.assertEqual(summary['roots'], 13_918)
        self.assertEqual(summary['max_depth'], 343)
        self.assertEqual(summary['target_monobehaviours'], 161_963)
        self.assertEqual(summary['ui_nodes_total'], 1_195_029)
        self.assertEqual(summary['canvases'], 670_202)
        self.assertEqual(summary['canvas_groups'], 501_524)
        self.assertEqual(summary['cameras'], 0)
        self.assertEqual(summary['animators'], 23_303)
        self.assertEqual(summary['canvas_groups_non_finite_alpha'], 0)
        self.assertEqual(summary['prefab_event_edges'], 59_444)
        self.assertEqual(summary['missing_senders'], 0)
        self.assertEqual(summary['null_event_targets'], 4_214)
        self.assertEqual(summary['external_event_targets'], 20)
        self.assertEqual(summary['bound_local_mb_targets'], 48_082)
        self.assertEqual(summary['bound_local_animator_targets'], 6_436)
        self.assertEqual(summary['bound_local_game_object_targets'], 640)
        self.assertEqual(summary['bound_local_targets'], 55_158)
        self.assertEqual(summary['unbound_local_other_component_targets'], 52)
        self.assertEqual(summary['reachable_bound_events'] + summary['inactive_or_blocked_events'], 55_158)
        self.assertEqual(summary['active_self_count'],
                         summary['active_in_hierarchy_count'] + summary['inactive_by_ancestor_count'])
        self.assertEqual(summary['parity_mismatches'], 0)
        self.assertEqual(summary['errors'], [])
        self.assertGreater(summary['roundtrip_bytes'], 0)
        self.assertEqual(summary['redacted_strings'], sum(summary['redacted_by_field'].values()))


if __name__ == '__main__':
    unittest.main()
