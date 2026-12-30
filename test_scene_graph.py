"""Synthetic and live-snapshot tests for recover_scene_graph."""
from contextlib import closing
import csv
import getpass
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from asset_index import DEFAULT_CACHE, DEST, OUT
from metadata_extract import DEFAULT_DATA
import recover_media_and_ui as media
import recover_scene_graph as sg
from snapshot import CATALOG, sha


def make_minimal_scene():
    """Return valid synthetic (game_objects, transforms, components) dicts."""
    game_objects = {
        1: {'path_id': 1, 'component_ids': [10, 100], 'transform_id': 10},
        2: {'path_id': 2, 'component_ids': [20], 'transform_id': 20},
    }
    transforms = {
        10: {'path_id': 10, 'game_object_id': 1, 'is_rect': 0, 'parent_id': 0, 'sibling_index': -1, 'child_ids': [20]},
        20: {'path_id': 20, 'game_object_id': 2, 'is_rect': 1, 'parent_id': 10, 'sibling_index': 0, 'child_ids': []},
    }
    components = {
        10: {'path_id': 10, 'type_name': 'Transform', 'game_object_id': 1},
        20: {'path_id': 20, 'type_name': 'RectTransform', 'game_object_id': 2},
        100: {'path_id': 100, 'type_name': 'MonoBehaviour', 'game_object_id': 1},
        200: {'path_id': 200, 'type_name': 'RenderSettings', 'game_object_id': None},
    }
    return game_objects, transforms, components


def write_fake_pins(base, version='4.6.4', scene_count=sg.EXPECTED_SCENES):
    out_dir = base / 'out'
    dest_dir = base / 'dest'
    data_dir = base / 'data'
    cache_dir = base / 'cache'
    (data_dir / 'il2cpp_data/Metadata').mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    dest_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    catalog_bytes = b'fake-catalog'
    metadata_bytes = b'fake-metadata'
    (cache_dir / CATALOG).write_bytes(catalog_bytes)
    (data_dir / 'il2cpp_data/Metadata/global-metadata.dat').write_bytes(metadata_bytes)
    (out_dir / 'code.json').write_text(
        json.dumps({
            'version': version,
            'dmm_catalog': sha(catalog_bytes),
            'dmm_metadata_sha256': sha(metadata_bytes),
        }),
        encoding='utf-8',
    )
    with (out_dir / 'scenes.csv').open('w', encoding='utf-8', newline='') as f:
        w = csv.writer(f)
        w.writerow(['index', 'scene', 'android_behaviours', 'dmm_behaviours'])
        for i in range(scene_count):
            w.writerow([i, f'Assets/Scenes/scene_{i}.unity', 0, 0])
    with closing(sqlite3.connect(dest_dir / 'scenes.sqlite3')) as db:
        db.execute('CREATE TABLE scenes(scene INTEGER PRIMARY KEY, path TEXT, digest TEXT)')
        for i in range(scene_count):
            db.execute('INSERT INTO scenes VALUES(?,?,?)', (i, f'Assets/Scenes/scene_{i}.unity', sha(f's{i}'.encode())))
        db.commit()
    return out_dir, dest_dir, data_dir, cache_dir


class SceneGraphUnitTests(unittest.TestCase):
    def test_valid_minimal_graph(self):
        gos, trs, comps = make_minimal_scene()
        roots, max_depth, depths = sg.validate_scene_graph(0, gos, trs, comps)
        self.assertEqual((roots, max_depth, depths), (1, 1, {10: 0, 20: 1}))

    def test_parent_child_mismatch_rejected(self):
        gos, trs, comps = make_minimal_scene()
        trs[20]['parent_id'] = 0
        with self.assertRaisesRegex(ValueError, 'sibling_index|parent backref'):
            sg.validate_scene_graph(0, gos, trs, comps)

        gos, trs, comps = make_minimal_scene()
        trs[10]['child_ids'] = []
        with self.assertRaisesRegex(ValueError, 'lists child'):
            sg.validate_scene_graph(0, gos, trs, comps)

        gos, trs, comps = make_minimal_scene()
        trs[20]['sibling_index'] = 1
        with self.assertRaisesRegex(ValueError, 'sibling_index|parent backref'):
            sg.validate_scene_graph(0, gos, trs, comps)

    def test_cycle_detection(self):
        gos, trs, comps = make_minimal_scene()
        trs[10]['parent_id'] = 20
        trs[10]['sibling_index'] = 0
        trs[20]['child_ids'] = [10]
        with self.assertRaisesRegex(ValueError, 'cycle|unreachable'):
            sg.validate_scene_graph(0, gos, trs, comps)

        # Disconnected self-loop alongside a valid root.
        gos, trs, comps = make_minimal_scene()
        gos[3] = {'path_id': 3, 'component_ids': [30], 'transform_id': 30}
        trs[30] = {'path_id': 30, 'game_object_id': 3, 'is_rect': 0, 'parent_id': 30, 'sibling_index': 0, 'child_ids': [30]}
        comps[30] = {'path_id': 30, 'type_name': 'Transform', 'game_object_id': 3}
        with self.assertRaisesRegex(ValueError, 'cycle|unreachable'):
            sg.validate_scene_graph(0, gos, trs, comps)

    def test_component_backref_mismatch_rejected(self):
        gos, trs, comps = make_minimal_scene()
        comps[100]['game_object_id'] = 2
        with self.assertRaisesRegex(ValueError, 'backref mismatch'):
            sg.validate_scene_graph(0, gos, trs, comps)

        # Component claiming GO without appearing in GO.m_Component.
        gos, trs, comps = make_minimal_scene()
        comps[101] = {'path_id': 101, 'type_name': 'MonoBehaviour', 'game_object_id': 1}
        with self.assertRaisesRegex(ValueError, 'absent from m_Component'):
            sg.validate_scene_graph(0, gos, trs, comps)

        # GameObject missing Transform.
        gos, trs, comps = make_minimal_scene()
        gos[1]['component_ids'] = [100]
        with self.assertRaisesRegex(ValueError, '0 transforms'):
            sg.validate_scene_graph(0, gos, trs, comps)

    def test_sensitive_and_excluded_redaction(self):
        for raw in ('LoginBonus', 'guard_obj', 'DisableIfDMM', 'GameGuardRoot', 'Org.BouncyCastle.Obj'):
            clean, flag = sg.redact_game_object_name(raw)
            self.assertIsNone(clean)
            self.assertEqual(flag, 1)
            opt, was_red = sg.redact_optional_text(raw)
            self.assertIsNone(opt)
            self.assertTrue(was_red)

        clean, flag = sg.redact_game_object_name('BattleCanvas')
        self.assertEqual((clean, flag), ('BattleCanvas', 0))

        red_path, was_red = sg.redact_scene_path(49, 'Assets/Scenes/login_bonus_preview_scene.unity')
        self.assertTrue(was_red)
        self.assertIsNone(sg.find_privacy_violation(red_path))

    def test_private_path_and_username_rejection(self):
        user = getpass.getuser() or 'testuser'
        samples = [
            (r'C:\Users\example\file.txt', 'windows_drive_path'),
            ('D:/projects/game/level0', 'windows_drive_path'),
            (r'\\server\share\asset', 'unc_path'),
            ('/etc/passwd', 'posix_abs_path'),
            ('/home/someone/data', 'posix_abs_path'),
            ('/Users/someone/data', 'posix_abs_path'),
            ('/tmp/staging', 'posix_abs_path'),
            ('/usr/bin', 'posix_abs_path'),
            ('/Library/foo', 'posix_abs_path'),
            ('file:///foo/bar', 'file_uri'),
            (f'hello_{user}_world', 'local_username'),
            ('Org.BouncyCastle.X', 'excluded_token'),
            ('LoginBonus', 'sensitive_token'),
        ]
        for text, expected in samples:
            reason = sg.find_privacy_violation(text, usernames=(user,))
            self.assertEqual(reason, expected, f'Unexpected result for {text!r}: {reason!r}')

        self.assertIsNone(sg.find_privacy_violation('Library/unity default resources', usernames=(user,)))
        self.assertEqual(sg.validate_external_path('Library/unity default resources'), 'Library/unity default resources')
        self.assertEqual(sg.validate_external_path('sharedassets12.assets'), 'sharedassets12.assets')
        for bad in ('../sharedassets0.assets', r'C:\game\level0', '/tmp/a.assets', '/usr/bin/foo', '/Library/foo', r'\\host\share\a.assets', 'sharedassets0_login.assets'):
            with self.assertRaises(ValueError):
                sg.validate_external_path(bad, usernames=(user,))

    def test_env_only_short_and_embedded_usernames(self):
        fake_home = Path('fake_home_root')
        with patch.object(getpass, 'getuser', return_value=''), \
                patch.object(Path, 'home', return_value=fake_home), \
                patch.dict(os.environ, {'USERNAME': 'Al', 'USER': 'ExampleUser'}, clear=False):
            users = sg.local_usernames()
        self.assertIn('Al', users)
        self.assertIn('ExampleUser', users)

        # Short username matches on token boundaries, not inside ordinary words.
        self.assertEqual(sg.find_privacy_violation('al', usernames=('Al',)), 'local_username')
        self.assertEqual(sg.find_privacy_violation('user_Al_log', usernames=('Al',)), 'local_username')
        self.assertEqual(sg.find_privacy_violation('path/al/data', usernames=('Al',)), 'local_username')
        self.assertIsNone(sg.find_privacy_violation('alphabet', usernames=('Al',)))
        self.assertIsNone(sg.find_privacy_violation('normal', usernames=('Al',)))
        self.assertIsNone(sg.find_privacy_violation('equal', usernames=('Al',)))

        # Normal-length username matches embedded substrings case-insensitively.
        self.assertEqual(
            sg.find_privacy_violation('xExampleUserY', usernames=('ExampleUser',)),
            'local_username',
        )

    def test_csharp_report_checks_all_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            bin_path = stage / 'dummy.bin'
            bin_path.write_bytes(b'x')
            (stage / 'bin/Release/net6.0').mkdir(parents=True)
            (stage / 'bin/Release/net6.0/SceneGraph.dll').write_bytes(b'dll')
            (stage / 'bin/Release/net6.0/SceneGraph.runtimeconfig.json').write_text('{}', encoding='utf-8')
            pins = {'metadata': 'm', 'catalog': 'c', 'version': '4.6.4'}
            base_report = {
                'scenes': 1,
                'game_objects': 2,
                'transforms': 1,
                'rect_transforms': 1,
                'roots': 1,
                'max_depth': 1,
                'components': 4,
                'monobehaviours': 1,
                'externals': 0,
                'roundtrip_bytes': 123,
            }

            def run_with(report_obj):
                def fake_run(cmd, **kwargs):
                    if cmd[1] == 'build':
                        return subprocess.CompletedProcess(cmd, 0, '', '')
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(report_obj) + '\n', '')

                with patch.object(sg.subprocess, 'run', side_effect=fake_run):
                    return sg.build_and_verify_csharp(
                        stage, bin_path, 1, 2, 1, 1, 1, 1, 4, 1, 0, pins,
                    )

            # Matching report succeeds.
            run_with(base_report)
            # Every single mismatch fails.
            for key in ('scenes', 'game_objects', 'transforms', 'rect_transforms', 'roots', 'max_depth', 'components', 'monobehaviours', 'externals'):
                bad = dict(base_report, **{key: base_report[key] + 1})
                with self.assertRaisesRegex(ValueError, f'C# report mismatch for {key}'):
                    run_with(bad)
            with self.assertRaisesRegex(ValueError, 'invalid roundtrip_bytes'):
                run_with(dict(base_report, roundtrip_bytes=0))

    def test_pin_drift_before_and_after_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirs = write_fake_pins(Path(tmp))
            out_dir, dest_dir, data_dir, cache_dir = dirs
            before = sg.read_pins(out_dir=out_dir, dest_dir=dest_dir, data_dir=data_dir, cache_dir=cache_dir)
            # Unchanged passes.
            sg.verify_pins_unchanged(before, out_dir=out_dir, dest_dir=dest_dir, data_dir=data_dir, cache_dir=cache_dir)
            # Catalog drift fails.
            (cache_dir / CATALOG).write_bytes(b'drifted-catalog')
            with self.assertRaisesRegex(ValueError, 'Catalog SHA-256 mismatch'):
                sg.verify_pins_unchanged(before, out_dir=out_dir, dest_dir=dest_dir, data_dir=data_dir, cache_dir=cache_dir)
            # Restore catalog, drift metadata -> fails.
            (cache_dir / CATALOG).write_bytes(b'fake-catalog')
            (data_dir / 'il2cpp_data/Metadata/global-metadata.dat').write_bytes(b'drifted-meta')
            with self.assertRaisesRegex(ValueError, 'global-metadata.dat SHA-256 mismatch'):
                sg.verify_pins_unchanged(before, out_dir=out_dir, dest_dir=dest_dir, data_dir=data_dir, cache_dir=cache_dir)
            # Restore metadata, drift scenes.sqlite3 digest -> fails.
            (data_dir / 'il2cpp_data/Metadata/global-metadata.dat').write_bytes(b'fake-metadata')
            with closing(sqlite3.connect(dest_dir / 'scenes.sqlite3')) as db:
                db.execute("UPDATE scenes SET digest='deadbeef' WHERE scene=0")
                db.commit()
            with self.assertRaisesRegex(ValueError, 'Input pin drifted for scenes_sha256'):
                sg.verify_pins_unchanged(before, out_dir=out_dir, dest_dir=dest_dir, data_dir=data_dir, cache_dir=cache_dir)

    def test_atomic_publish_rollback_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / 'stage'
            dest = root / 'dest'
            stage.mkdir()
            dest.mkdir()
            s1, s2 = stage / 'a.db', stage / 'summary.json'
            d1, d2 = dest / 'a.db', dest / 'summary.json'
            d1.write_text('old-db', encoding='utf-8')
            d2.write_text('old-summary', encoding='utf-8')
            s1.write_text('new-db', encoding='utf-8')
            s2.write_text('new-summary', encoding='utf-8')

            real_replace = Path.replace
            calls = []

            def failing_replace(self_path, target):
                calls.append((self_path, target))
                if self_path == s2 and Path(target) == d2:
                    raise OSError('simulated publish failure')
                return real_replace(self_path, target)

            with patch.object(Path, 'replace', failing_replace):
                with self.assertRaisesRegex(OSError, 'simulated publish failure'):
                    media.publish_atomic_set([(s1, d1), (s2, d2)])

            self.assertEqual(d1.read_text(encoding='utf-8'), 'old-db')
            self.assertEqual(d2.read_text(encoding='utf-8'), 'old-summary')
            self.assertEqual(list(dest.glob('.*.bak')), [])


def _dmm_available():
    return (
        (DEFAULT_DATA / 'level0').exists()
        and (DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat').exists()
        and (DEFAULT_CACHE / CATALOG).exists()
        and (OUT / 'code.json').exists()
        and (DEST / 'scenes.sqlite3').exists()
        and (DEST / sg.SQLITE_NAME).exists()
    )


@unittest.skipUnless(_dmm_available(), 'DMM local snapshot outputs not available')
class LiveSceneGraphSnapshotTests(unittest.TestCase):
    def test_outputs_invariants_and_privacy(self):
        summary_path = DEST / sg.SUMMARY_NAME
        csv_path = DEST / sg.CSV_NAME
        db_path = DEST / sg.SQLITE_NAME
        cs_dir = DEST / sg.CSHARP_DIR_NAME
        verified_path = cs_dir / 'verified.json'
        dll_path = cs_dir / 'SceneGraph.dll'

        for p in (summary_path, csv_path, db_path, verified_path, dll_path):
            self.assertTrue(p.is_file(), f'Missing output: {p}')
        self.assertEqual(list(DEST.glob('scenes_graph.bin')), [])
        self.assertEqual(list(cs_dir.glob('*.bin')), [])

        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        verified = json.loads(verified_path.read_text(encoding='utf-8'))

        self.assertEqual(summary['version'], '4.6.4')
        self.assertEqual(summary['scenes'], 70)
        self.assertEqual(summary['total_objects'], 455288)
        self.assertEqual(summary['game_objects'], 102749)
        self.assertEqual(summary['transforms'], 950)
        self.assertEqual(summary['rect_transforms'], 101799)
        self.assertEqual(summary['roots'], 281)
        self.assertEqual(summary['monobehaviours'], 152676)
        self.assertEqual(summary['decoded_monobehaviours'], 152110)
        self.assertEqual(summary['ui_nodes']['Canvas'], 2344)
        self.assertEqual(summary['ui_nodes']['CanvasGroup'], 249)
        self.assertEqual(summary['ui_nodes']['Camera'], 68)
        self.assertEqual(summary['ui_nodes']['Animator'], 2437)
        self.assertEqual(summary['redacted_game_objects'], 87)
        self.assertEqual(summary['errors'], 0)
        self.assertEqual(summary['read_errors'], 0)
        self.assertEqual(summary['parent_child_mismatches'], 0)
        self.assertEqual(summary['cycles'], 0)
        self.assertEqual(summary['component_backref_mismatches'], 0)
        self.assertEqual(summary['monobehaviour_parity_mismatches'], 0)

        actual_dll_sha = sha(dll_path.read_bytes())
        self.assertEqual(actual_dll_sha, verified['dll_sha256'])
        self.assertEqual(actual_dll_sha, summary['csharp_dll_sha256'])
        self.assertEqual(verified['roundtrip_bytes'], summary['csharp_roundtrip_bytes'])
        self.assertGreater(verified['roundtrip_bytes'], 0)
        self.assertEqual(verified['scenes'], 70)
        self.assertEqual(verified['game_objects'], 102749)
        self.assertEqual(verified['roots'], 281)
        self.assertEqual(verified['monobehaviours'], 152676)

        with closing(media.readonly(db_path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM scenes').fetchone()[0], 70)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM game_objects').fetchone()[0], 102749)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM transforms').fetchone()[0], 102749)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM components').fetchone()[0], 352539)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM ui_nodes').fetchone()[0], 2344 + 249 + 68 + 2437)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM game_objects WHERE name_redacted=1 AND name IS NULL').fetchone()[0], 87)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM game_objects WHERE name_redacted=1 AND name IS NOT NULL').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM transforms WHERE parent_id=0').fetchone()[0], 281)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM transforms WHERE is_rect=0 AND anchor_min_x IS NOT NULL').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM transforms WHERE is_rect=1 AND anchor_min_x IS NULL').fetchone()[0], 0)

        with csv_path.open(encoding='utf-8', newline='') as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 70)
        self.assertEqual(sum(int(r['total_objects']) for r in rows), 455288)
        self.assertEqual(sum(int(r['game_objects']) for r in rows), 102749)
        self.assertEqual(sum(int(r['roots']) for r in rows), 281)

        # Full privacy scan across all published artifacts including generated .cs files.
        sg.scan_sqlite_for_privacy(db_path)
        sg.scan_csv_for_privacy(csv_path)
        sg.scan_json_values_for_privacy(summary, sg.SUMMARY_NAME)
        sg.scan_json_values_for_privacy(verified, 'verified.json')
        for cs_name in ('SceneGraph.cs', 'CheckSceneGraph.cs'):
            sg.scan_text_file_for_privacy(cs_dir / cs_name)

    def test_csharp_verifier_rejects_malformed_archives(self):
        dll_path = DEST / sg.CSHARP_DIR_NAME / 'SceneGraph.dll'

        def build_archive(
            scene_index=0,
            scene_path='Assets/Scenes/test.unity',
            name_redacted=0,
            go_name='Root',
            is_rect=0,
            mb_status='decoded',
            mb_assembly='Assembly-CSharp',
            mb_class='TestBehaviour',
            non_mb_status='',
        ):
            go_rows = [
                (scene_index, 1, go_name, name_redacted, 0, 0, 1, 10, 2, 1),
            ]
            tr_rows = [
                (
                    scene_index, 10, 1, is_rect, 0, -1, 0, 0,
                    0.0, 0.0, 0.0, 1.0, 1.0, 1.0,
                    0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 10.0, 10.0, 0.5, 0.5,
                ),
            ]
            child_ids_map = {10: []}
            tr_type = 'RectTransform' if is_rect != 0 else 'Transform'
            comp_rows = [
                (scene_index, 10, tr_type, 1, 0, non_mb_status, '', ''),
                (scene_index, 100, 'MonoBehaviour', 1, 1, mb_status, mb_assembly, mb_class),
            ]
            ext_rows = []
            buf = bytearray()
            buf.extend(sg.ARCHIVE_MAGIC)
            buf.extend(struct.pack('<Ii', sg.ARCHIVE_VERSION, 1))
            sg.append_scene_binary(buf, scene_index, scene_path, go_rows, tr_rows, child_ids_map, comp_rows, ext_rows)
            return bytes(buf)

        def run_checker(raw_bytes):
            with tempfile.TemporaryDirectory() as tmp:
                bin_path = Path(tmp) / 'test.bin'
                bin_path.write_bytes(raw_bytes)
                return subprocess.run(
                    ['dotnet', str(dll_path.resolve()), str(bin_path.resolve()), '1', '1', '1', '1'],
                    capture_output=True, text=True,
                    env=dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1'),
                )

        # Valid baseline passes.
        ok = run_checker(build_archive())
        self.assertEqual(ok.returncode, 0, ok.stderr)

        # Valid redacted scene path and redacted GameObject name pass.
        ok_red = run_checker(build_archive(scene_path='<redacted:scene_0>', name_redacted=1, go_name=''))
        self.assertEqual(ok_red.returncode, 0, ok_red.stderr)

        cases = [
            ('Invalid NameRedacted', build_archive(name_redacted=2)),
            ('Invalid IsRect', build_archive(is_rect=2)),
            ('Non-contiguous scene index', build_archive(scene_index=1)),
            ('Empty scene path', build_archive(scene_path='')),
            ('Malformed redacted scene path', build_archive(scene_path='<redacted:scene_99>')),
            ('empty name', build_archive(name_redacted=0, go_name='')),
            ('stray MonoBehaviour metadata', build_archive(non_mb_status='decoded')),
            ('invalid mb_status', build_archive(mb_status='')),
            ('empty mb_assembly', build_archive(mb_assembly='')),
        ]
        for expected_msg, payload in cases:
            proc = run_checker(payload)
            self.assertNotEqual(proc.returncode, 0, f'Expected failure for {expected_msg}')
            combined = proc.stderr + proc.stdout
            self.assertIn(expected_msg, combined, f'Missing {expected_msg!r} in output: {combined!r}')


if __name__ == '__main__':
    unittest.main()
