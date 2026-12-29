"""Synthetic and installed-snapshot tests for recover_images_and_manifest.py."""
from __future__ import annotations

from contextlib import closing
import csv
import gzip
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import recover_images_and_manifest as rim
from recover_media_and_ui import publish_atomic_set, readonly
from snapshot import CATALOG, sha


def _make_catalog_bytes(bundles: list[dict]) -> bytes:
    payload = json.dumps({'bundles': bundles}).encode('utf-8')
    return gzip.compress(payload)


class _ForbiddenImageTexture:
    """Fake Texture2D whose .image property MUST NEVER be accessed."""

    def __init__(self, name: str, width: int, height: int, fmt: int):
        self.m_Name = name
        self.m_Width = width
        self.m_Height = height
        self.m_TextureFormat = fmt

    @property
    def image(self):
        raise AssertionError('Texture2D.image MUST NOT be accessed!')


class _FakeUnityObj:
    def __init__(self, kind: str, path_id: int, typetree=None, read_obj=None, script_ref=None):
        self.type = SimpleNamespace(name=kind)
        self.path_id = path_id
        self._typetree = typetree
        self._read_obj = read_obj
        self._script_ref = script_ref

    def read_typetree(self, check_read=False):
        return self._typetree

    def read(self):
        return self._read_obj

    def parse_monobehaviour_head(self):
        return SimpleNamespace(m_Script=self._script_ref)


class TestImagesManifestSynthetic(unittest.TestCase):
    def test_safe_bundle_path_rejects_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'assetbundle'
            root.mkdir()
            outside = Path(tmp) / 'secret.bin'
            outside.write_bytes(b'UnityFS\0secret')
            inside = root / 'images' / 'ok'
            inside.parent.mkdir(parents=True)
            inside.write_bytes(b'UnityFS\0ok')

            self.assertEqual(rim.safe_bundle_path('images/ok', root=root), inside.resolve())

            for bad in (
                '../secret.bin',
                'images/../../secret.bin',
                '/etc/passwd',
                'C:\\Windows\\win.ini',
                '',
            ):
                with self.assertRaises(ValueError):
                    rim.safe_bundle_path(bad, root=root)

            # Symlink test (skip only if OS denies symlink creation without privilege)
            link_path = root / 'images' / 'sym'
            try:
                os.symlink(outside, link_path)
            except OSError:
                self.skipTest('OS does not permit symlink creation in test environment')
            with self.assertRaises(ValueError):
                rim.safe_bundle_path('images/sym', root=root)

    def test_load_verified_bundle_rejects_bad_magic_and_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / 'images' / 'test_b'
            bundle.parent.mkdir(parents=True)

            bad_magic = b'NOTUNITY1234'
            bundle.write_bytes(bad_magic)
            with self.assertRaisesRegex(ValueError, 'Not UnityFS'):
                rim.load_verified_bundle('images/test_b', sha(bad_magic), root=root)

            good_magic = b'UnityFS\0fake_payload'
            bundle.write_bytes(good_magic)
            with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                rim.load_verified_bundle('images/test_b', '0' * 64, root=root)

    def test_extract_image_bundle_no_pixel_decode_and_script_filtering(self):
        sprite_tt = {
            'm_Name': 'hero_sp',
            'm_Rect': {'x': 1.0, 'y': 2.0, 'width': 64.0, 'height': 128.0},
            'm_Pivot': {'x': 0.5, 'y': 0.5},
            'm_Border': {'x': 0.0, 'y': 0.0, 'z': 0.0, 'w': 0.0},
            'm_PixelsToUnits': 100.0,
            'm_RD': {'texture': {'m_FileID': 0, 'm_PathID': 200}},
            'm_IsPolygon': True,
            'm_Extrude': 2,
            'm_AtlasTags': ['tag_a', 'tag_b'],
            'm_SpriteAtlas': {'m_FileID': 0, 'm_PathID': 999},
        }
        fake_tex = _ForbiddenImageTexture('hero_tex', 64, 128, 10)
        objs = [
            _FakeUnityObj('Sprite', 100, typetree=sprite_tt),
            _FakeUnityObj('Texture2D', 200, read_obj=fake_tex),
            _FakeUnityObj(
                'MonoScript',
                300,
                typetree={
                    'm_AssemblyName': 'UnityEngine.UI.dll',
                    'm_Namespace': 'UnityEngine.UI',
                    'm_ClassName': 'Image',
                },
            ),
            _FakeUnityObj(
                'MonoScript',
                301,
                typetree={
                    'm_AssemblyName': 'Assembly-CSharp.dll',
                    'm_Namespace': 'Org.BouncyCastle.Crypto',
                    'm_ClassName': 'SecretCipher',
                },
            ),
            _FakeUnityObj('MonoBehaviour', 400, script_ref=SimpleNamespace(m_FileID=0, m_PathID=300)),
            _FakeUnityObj('MonoBehaviour', 401, script_ref=SimpleNamespace(m_FileID=0, m_PathID=301)),
        ]
        fake_env = SimpleNamespace(objects=objs)
        expected_counts = {'Sprite': 1, 'Texture2D': 1, 'MonoScript': 2, 'MonoBehaviour': 2}

        with mock.patch.object(rim, 'load_verified_bundle', return_value=fake_env):
            res = rim.extract_image_bundle(('images/chara/ci/1', 'a' * 64, expected_counts, '.'))

        self.assertIsNone(res['count_mismatch'])
        self.assertEqual(len(res['sprites']), 1)
        sp = res['sprites'][0]
        self.assertEqual(sp[0:3], ('images/chara/ci/1', 100, 'hero_sp'))
        self.assertEqual(sp[-4:], (1, 2, 2, 1))  # is_polygon, extrude, atlas_tag_count, has_sprite_atlas
        self.assertEqual(res['textures'], [('images/chara/ci/1', 200, 'hero_tex', 64, 128, 10)])
        # EXCLUDED/SENSITIVE MonoScript (Org.BouncyCastle) filtered out, UnityEngine.UI.Image kept
        self.assertEqual(res['scripts'], [('images/chara/ci/1', 'UnityEngine.UI', 'UnityEngine.UI.Image', 1)])
        self.assertEqual(res['monobehaviours'], 2)
        self.assertEqual(res['game_scripts'], 1)

    def test_texture_parity_mismatch_detection(self):
        expected = {
            ('images/a', 1): ('tex_a', 128, 128, 10),
            ('images/b', 2): ('tex_b', 64, 64, 4),
        }
        actual = [
            ('images/a', 1, 'tex_a', 128, 256, 10),  # height mismatch
            ('images/c', 3, 'tex_c', 32, 32, 4),    # extra
        ]
        mismatches, errors = rim.check_texture_parity(actual, expected)
        self.assertEqual(mismatches, 3)  # 1 mismatch + 1 missing + 1 extra
        self.assertEqual(len(errors), 3)

    def test_deterministic_entity_linking_and_no_guessing(self):
        lookups = {
            'tables': {'m_character', 'm_item'},
            'm_character_ids': {1, 10001},
            'm_command_ids': {500},
            'm_command_resource_ids': set(),
            'm_item_ids': {101},
            'm_item_icons': {101},
            'm_equipment_icons': {47},
            'm_weapon_ids': {10001},
            'm_weapon_icons': {1},
            'm_memory_ids': {7},
            'm_award_ids': {3},
            'm_award_frames': {'frame_3': [3]},
            'm_event_ids': {12},
            'm_event_resources': {'raid_event_1': [99]},
            'm_gacha_ids': {110001},
            'm_gacha_resources': {'110001': [110001]},
            'm_stage_bg_ids': {10},
            'm_area_bg_ids': {10},
            'm_tower_bg_ids': set(),
            'm_story_ids': {101},
            'm_stage_bgm': {'bgm_battle01'},
            'm_stage_boss_bgm': {'bgm_boss01'},
            'm_tower_bgm': set(),
            'm_tower_boss_bgm': set(),
        }

        self.assertEqual(
            rim.link_bundle_entities('masters/character', lookups),
            [('m_character', 'character', 'master_table')],
        )
        self.assertEqual(rim.link_bundle_entities('masters/nonexistent', lookups), [])
        self.assertEqual(
            rim.link_bundle_entities('images/chara/ci/10001', lookups),
            [('m_character', '10001', 'images_chara_id')],
        )
        self.assertEqual(rim.link_bundle_entities('images/chara/ci/999999', lookups), [])
        self.assertEqual(
            rim.link_bundle_entities('atlas/chara/battle/front/front1', lookups),
            [('m_character', '1', 'atlas_chara_battle_id')],
        )
        self.assertEqual(
            rim.link_bundle_entities('prefabs/effect/command/back/command500', lookups),
            [('m_command', '500', 'prefabs_command_id')],
        )
        self.assertEqual(
            rim.link_bundle_entities('images/item_icon/normal/101', lookups),
            [('m_item', '101', 'item_icon_no')],
        )
        self.assertEqual(
            rim.link_bundle_entities('images/equipment_icon/47', lookups),
            [('m_equipment', '47', 'equipment_icon_no')],
        )
        self.assertEqual(
            rim.link_bundle_entities('atlas/weapon/1/10001', lookups),
            [('m_weapon', '10001', 'atlas_weapon_id')],
        )
        self.assertEqual(
            rim.link_bundle_entities('images/memory/icon/7', lookups),
            [('m_memory', '7', 'images_memory_id')],
        )
        self.assertEqual(
            rim.link_bundle_entities('images/award/frame/frame_3', lookups),
            [('m_award', '3', 'award_frame_resource')],
        )
        self.assertEqual(
            rim.link_bundle_entities('prefabs/raid_event/raid_event_1/panel', lookups),
            [('m_event', '99', 'raid_event_resource_name')],
        )
        self.assertEqual(
            rim.link_bundle_entities('prefabs/gacha/gacha_top/110001', lookups),
            [('m_gacha', '110001', 'prefabs_gacha_resource_name')],
        )
        self.assertEqual(
            rim.link_bundle_entities('images/bg/10', lookups),
            [('m_stage', '10', 'stage_bg_id'), ('m_area', '10', 'area_bg_id')],
        )
        self.assertEqual(
            rim.link_bundle_entities('prefabs/story/0101', lookups),
            [('m_story', '101', 'prefabs_story_id')],
        )
        self.assertEqual(
            rim.link_bundle_entities('sounds/bgm/bgm_battle01_acb', lookups),
            [('m_stage', 'bgm_battle01', 'stage_bgm')],
        )
        # Unmatched generic UI bundle stays empty (NULL in manifest)
        self.assertEqual(rim.link_bundle_entities('images/no_naming/ui/button_ok', lookups), [])

    def test_event_numeric_resources_only_in_division_battle(self):
        lookups = {
            'm_event_ids': {1, 10, 14, 137, 396},
            'm_event_resources': {'01': [137], '10': [396], 'raid_event_1': [17]},
        }
        for resource, eid in [('01', '137'), ('10', '396')]:
            self.assertEqual(
                rim.link_bundle_entities(f'images/event/division_battle/{resource}/event_logo', lookups),
                [('m_event', eid, 'event_resource_name')],
            )
            for prefix in ('images/event/board_event', 'prefabs/story_event', 'prefabs/raid_event'):
                for suffix in ('', '/battle_btn'):
                    path = f'{prefix}/{resource}{suffix}'
                    with self.subTest(path=path):
                        self.assertEqual(rim.link_bundle_entities(path, lookups), [])
        self.assertEqual(rim.link_bundle_entities('images/event/banner/10', lookups),
                         [('m_event', '10', 'event_id')])
        for suffix in ('10/icon', 'raid_event_1', 'nested/10', '999'):
            self.assertEqual(rim.link_bundle_entities(f'images/event/banner/{suffix}', lookups), [])

    def test_gacha_ids_only_in_verified_subpaths(self):
        lookups = {
            'm_gacha_ids': {2, 3, 100001, 999999},
            'm_gacha_resources': {'100001': [110001]},
        }
        for category in ('keyvisual', 'top_banner'):
            self.assertEqual(rim.link_bundle_entities(f'images/gacha/{category}/100001', lookups),
                             [('m_gacha', '100001', 'images_gacha_id')])
        for path in (
            'images/gacha/gacha_img/999999/count_img/03',
            'images/gacha/gacha_img/02/bg',
            'images/gacha/gacha_img/03/logo',
            'images/gacha/keyvisual/2/bg',
            'images/gacha/top_banner/sub/3',
            'prefabs/gacha/top_banner/3',
        ):
            with self.subTest(path=path):
                self.assertEqual(rim.link_bundle_entities(path, lookups), [])
        self.assertEqual(rim.link_bundle_entities('images/gacha/gacha_img/100001/bg', lookups),
                         [('m_gacha', '110001', 'images_gacha_resource_name')])

    def test_item_icon_matches_only_icon_no(self):
        lookups = {'m_item_ids': {1907, 1929, 2046, 3483}, 'm_item_icons': {1902}}
        for size in ('normal', 'small'):
            for icon in lookups['m_item_ids']:
                self.assertEqual(rim.link_bundle_entities(f'images/item_icon/{size}/{icon}', lookups), [])
            self.assertEqual(rim.link_bundle_entities(f'images/item_icon/{size}/1902', lookups),
                             [('m_item', '1902', 'item_icon_no')])

    def test_story_backgrounds_and_command_resources(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript("""
                CREATE TABLE m_storytalk(bg_id INTEGER);
                INSERT INTO m_storytalk VALUES (25), (25);
                CREATE TABLE m_characterstorytalk(bg_id INTEGER);
                INSERT INTO m_characterstorytalk VALUES (25);
                CREATE TABLE m_command(id INTEGER, resource_id INTEGER);
                INSERT INTO m_command VALUES (41, 0), (42, 75), (43, 75), (44, 44);
            """)
            lookups = rim.load_master_lookups(db)
        self.assertEqual(rim.link_bundle_entities('images/story_bg/25', lookups), [
            ('m_storytalk', '25', 'storytalk_bg_id'),
            ('m_characterstorytalk', '25', 'characterstorytalk_bg_id'),
        ])
        self.assertEqual(rim.link_bundle_entities('images/bg/25', lookups), [])
        for side in ('front', 'back'):
            prefix = f'prefabs/effect/command/{side}/command'
            self.assertEqual(rim.link_bundle_entities(prefix + '0', lookups), [])
            self.assertEqual(rim.link_bundle_entities(prefix + '75', lookups),
                             [('m_command', '75', 'prefabs_command_resource_id')])
            self.assertEqual(rim.link_bundle_entities(prefix + '44', lookups), [
                ('m_command', '44', 'prefabs_command_id'),
                ('m_command', '44', 'prefabs_command_resource_id'),
            ])

    def test_non_ascii_digits_do_not_link(self):
        lookups = {'m_character_ids': {1}, 'm_command_ids': {1}, 'm_command_resource_ids': {1}}
        for prefix in ('images/chara/ci/', 'atlas/chara/battle/front/front',
                       'prefabs/effect/command/back/command'):
            for digit in ('\uff11', '\u0661'):
                with self.subTest(path=prefix + digit):
                    self.assertEqual(rim.link_bundle_entities(prefix + digit, lookups), [])

    def test_privacy_and_exclusion_guards(self):
        for bad in (
            'C:\\Users\\Alice\\file.txt',
            '\\\\server\\share\\file',
            '/home/user/project',
            'Org.BouncyCastle.Crypto',
            'Unagi.Payment.Billing',
            'google-services-desktop',
        ):
            with self.assertRaises(ValueError):
                rim.validate_text_value(bad, 'test')

        with self.assertRaises(ValueError):
            rim.validate_text_value('MyAuthTokenManager', 'image_scripts', check_sensitive=True)

        # Benign bundle path passes
        rim.validate_text_value('images/chara/ci/10001', 'manifest')

    def test_atomic_publish_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dst1 = base / 'one.txt'
            dst2 = base / 'two.txt'
            dst1.write_text('old1', encoding='utf-8')
            dst2.write_text('old2', encoding='utf-8')

            src1 = base / 'stage1.txt'
            src2 = base / 'stage2.txt'
            src1.write_text('new1', encoding='utf-8')
            src2.write_text('new2', encoding='utf-8')

            orig_replace = Path.replace

            def failing_replace(self, target):
                if self == src2:
                    raise OSError('simulated publish failure')
                return orig_replace(self, target)

            with mock.patch.object(Path, 'replace', failing_replace):
                with self.assertRaises(OSError):
                    publish_atomic_set([(src1, dst1), (src2, dst2)])

            self.assertEqual(dst1.read_text(encoding='utf-8'), 'old1')
            self.assertEqual(dst2.read_text(encoding='utf-8'), 'old2')


class TestImagesManifestBuild(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.dest = base / 'recovery'
        self.dest.mkdir()
        self.assets = self.dest / 'assets.sqlite3'
        self.catalog = base / CATALOG
        self.code = base / 'code.json'
        bundles = ['images/x', 'masters/criticalbaserate 1', 'masters/character', 'gametext/a', 'text/b']
        raw = _make_catalog_bytes([{'name': name, 'size': 10} for name in bundles])
        self.catalog.write_bytes(raw)
        self.code.write_text(json.dumps({'version': '4.6.4', 'dmm_catalog': sha(raw)}), encoding='utf-8')
        with closing(sqlite3.connect(self.assets)) as db:
            db.executescript("""
                CREATE TABLE source(catalog TEXT);
                CREATE TABLE bundles(bundle TEXT PRIMARY KEY, size INTEGER, digest TEXT, objects INTEGER);
                CREATE TABLE counts(bundle TEXT, kind TEXT, n INTEGER);
                CREATE TABLE textures(bundle TEXT, id INTEGER, name TEXT, width INTEGER, height INTEGER, format INTEGER);
                CREATE TABLE scripts(bundle TEXT, id INTEGER, assembly TEXT, class TEXT, hash TEXT);
            """)
            db.execute('INSERT INTO source VALUES(?)', (sha(raw),))
            db.executemany('INSERT INTO bundles VALUES(?,?,?,?)', [(b, 10, 'a' * 64, 0) for b in bundles])
            db.commit()
        self.master_db = base / 'disgaea.sqlite3'
        with closing(sqlite3.connect(self.master_db)) as db:
            db.execute('CREATE TABLE dependencies(bundle TEXT, dependency TEXT)')
        self.objects = []
        loader = mock.patch.object(rim, 'load_verified_bundle', return_value=SimpleNamespace(objects=self.objects))
        self.load_bundle = loader.start()
        self.addCleanup(loader.stop)
        self.prior = {}
        for output in (rim.OUT_DB, rim.OUT_CSV, rim.OUT_SUMMARY):
            path = self.dest / output.name
            self.prior[path] = f'previous {output.name}'.encode()
            path.write_bytes(self.prior[path])

    def build(self):
        base = self.dest.parent
        return rim.build(workers=1, cache_dir=base, root_dir=base, out_dir=base, dest_dir=self.dest,
                         disgaea_db_path=self.master_db, strings_path=base / 'missing.json')

    def assert_rejected(self, reason):
        with mock.patch.object(rim, 'publish_atomic_set') as publish:
            with self.assertRaisesRegex(ValueError, reason) as exc:
                self.build()
            publish.assert_not_called()
        for path, prior in self.prior.items():
            self.assertEqual(path.read_bytes(), prior)
        return str(exc.exception)

    def test_catalog_digest_mismatch(self):
        self.code.write_text(json.dumps({'version': '4.6.4', 'dmm_catalog': '0' * 64}), encoding='utf-8')
        self.assert_rejected('Catalog digest mismatch')
        self.load_bundle.assert_not_called()

    def test_catalog_drift_during_extraction(self):
        def drift(*args, **kwargs):
            self.catalog.write_bytes(self.catalog.read_bytes() + b'drift')
            return SimpleNamespace(objects=[])
        self.load_bundle.side_effect = drift
        self.assert_rejected('Mid-scan catalog drift')

    def test_code_drift_after_staging(self):
        def drift(*args):
            data = json.loads(self.code.read_bytes())
            data['version'] = '4.6.5'
            self.code.write_text(json.dumps(data), encoding='utf-8')
        with mock.patch.object(rim, 'validate_outputs', side_effect=drift):
            self.assert_rejected(r'Mid-scan code\.json drift')

    def test_object_mismatch_stops_before_staging(self):
        self.objects.append(_FakeUnityObj('AssetBundle', 1))
        with mock.patch.object(rim.tempfile, 'TemporaryDirectory') as stage:
            self.assert_rejected('Object counts mismatch')
            stage.assert_not_called()

    def test_texture_mismatch_stops_before_staging(self):
        with closing(sqlite3.connect(self.assets)) as db:
            db.execute("INSERT INTO textures VALUES('images/x', 1, 'missing', 16, 16, 4)")
            db.commit()
        with mock.patch.object(rim.tempfile, 'TemporaryDirectory') as stage:
            self.assert_rejected('Missing texture in scan')
            with mock.patch.object(rim, 'check_texture_parity', return_value=(1, [])):
                self.assert_rejected('Texture parity mismatch')
            stage.assert_not_called()

    def test_filtered_game_scripts_still_prevent_publication(self):
        names = ['GameGuardExample', 'MyAuthTokenManager']
        for script_id, name in enumerate(names, 1):
            self.objects.append(_FakeUnityObj('MonoScript', script_id, typetree={
                'm_AssemblyName': 'Assembly-CSharp.dll', 'm_Namespace': 'Demo', 'm_ClassName': name,
            }))
        for obj_id, script_id in enumerate((1, 2, 2), 3):
            ref = SimpleNamespace(m_FileID=0, m_PathID=script_id)
            self.objects.append(_FakeUnityObj('MonoBehaviour', obj_id, script_ref=ref))
        counts = {'MonoScript': 2, 'MonoBehaviour': 3}
        with closing(sqlite3.connect(self.assets)) as db:
            db.executemany("INSERT INTO counts VALUES('images/x', ?, ?)", counts.items())
            db.commit()
        result = rim.extract_image_bundle(('images/x', 'a' * 64, counts, '.'))
        self.assertEqual(result['scripts'], [])
        self.assertEqual(result['game_scripts'], 3)
        with mock.patch.object(rim.tempfile, 'TemporaryDirectory') as stage:
            message = self.assert_rejected('Assembly-CSharp behaviours in images/: 3')
            stage.assert_not_called()
        for name in names:
            self.assertNotIn(name, str(result))
            self.assertNotIn(name, message)

    def test_auditors_require_actual_coverage(self):
        with closing(sqlite3.connect(self.dest / 'static_assets.sqlite3')) as db:
            db.executescript("""
                CREATE TABLE bundles(bundle TEXT);
                INSERT INTO bundles VALUES ('gametext/a'), ('text/b');
            """)
        verified = self.dest / 'csharp' / 'verified.json'
        self.assertEqual(rim.load_audit_coverage(self.dest)['masters'], set())
        verified.parent.mkdir()
        verified.write_text('{"tables": 1}', encoding='utf-8')
        self.assertEqual(rim.load_audit_coverage(self.dest)['masters'], set())
        verified.write_text('{"tables": [{"bundle": "masters/criticalbaserate 1"}]}', encoding='utf-8')
        self.build()
        expected = {
            'images/x': 'images', 'gametext/a': 'static_assets', 'text/b': 'static_assets',
            'masters/criticalbaserate 1': 'masters', 'masters/character': '',
        }
        with closing(readonly(self.dest / rim.OUT_DB.name)) as db:
            self.assertEqual(dict(db.execute('SELECT bundle, audited_by FROM manifest')), expected)
        with (self.dest / rim.OUT_CSV.name).open(encoding='utf-8', newline='') as fh:
            self.assertEqual({r['bundle']: r['audited_by'] for r in csv.DictReader(fh)}, expected)


class TestImagesManifestInstalledSnapshot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (rim.OUT_DB.is_file() and rim.OUT_CSV.is_file() and rim.OUT_SUMMARY.is_file()):
            raise unittest.SkipTest('Generated recovery outputs not present')
        cls.summary = json.loads(rim.OUT_SUMMARY.read_text(encoding='utf-8'))

    def test_summary_invariants(self):
        s = self.summary
        self.assertEqual(s['version'], '4.6.4')
        self.assertEqual(s['images_bundles'], 33959)
        self.assertEqual(s['images_sprite_bundles'], 33944)
        self.assertEqual(s['images_sprites'], 61385)
        self.assertEqual(s['images_texture_bundles'], 33957)
        self.assertEqual(s['images_textures'], 34339)
        self.assertEqual(s['texture_parity_mismatches'], 0)
        self.assertEqual(s['images_monobehaviour_bundles'], 11)
        self.assertEqual(s['images_monobehaviours'], 4858)
        self.assertEqual(s['images_game_scripts'], 0)
        self.assertEqual(s['manifest_bundles'], 57040)
        self.assertEqual(sum(s['manifest_categories'].values()), 57040)
        self.assertEqual(s['errors'], [])
        self.assertEqual(s['anomalies'], [])
        self.assertGreater(s['manifest_linked_bundles'], 0)
        self.assertGreater(s['manifest_entity_links'], 0)
        self.assertGreater(s['manifest_code_literal_bundles'], 0)

    def test_sqlite_and_csv_invariants(self):
        with closing(readonly(rim.OUT_DB)) as db:
            src = db.execute('SELECT catalog, version FROM source').fetchall()
            self.assertEqual(src, [(self.summary['catalog'], '4.6.4')])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM image_sprites').fetchone()[0], 61385)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM image_textures').fetchone()[0], 34339)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM manifest').fetchone()[0], 57040)
            self.assertEqual(
                db.execute('SELECT COUNT(*) FROM bundle_entities').fetchone()[0],
                self.summary['manifest_entity_links'],
            )
            # Unmatched bundles must have NULL primary_table and primary_id
            null_mismatch = db.execute(
                'SELECT COUNT(*) FROM manifest WHERE (primary_table IS NULL) != (primary_id IS NULL)'
            ).fetchone()[0]
            self.assertEqual(null_mismatch, 0)
            zero_link_nonnull = db.execute(
                'SELECT COUNT(*) FROM manifest WHERE link_count = 0 AND primary_table IS NOT NULL'
            ).fetchone()[0]
            self.assertEqual(zero_link_nonnull, 0)

        with rim.OUT_CSV.open('r', encoding='utf-8', newline='') as fh:
            reader = csv.reader(fh)
            header = next(reader)
            self.assertEqual(tuple(header), rim.MANIFEST_CSV_HEADER)
            row_count = sum(1 for _ in reader)
            self.assertEqual(row_count, 57040)

    def test_installed_numeric_collisions(self):
        with closing(readonly(rim.OUT_DB)) as db:
            for eid in ('10', '14'):
                self.assertEqual(db.execute(
                    'SELECT entity_table, entity_id, match_rule FROM bundle_entities WHERE bundle=?',
                    (f'images/event/banner/{eid}',),
                ).fetchall(), [('m_event', eid, 'event_id')])
            patterns = [
                'images/event/board_event/01/*',
                'images/gacha/gacha_img/999999/count_img/03',
                'images/gacha/gacha_img/02/*',
                'images/gacha/gacha_img/03/*',
            ]
            # This catalog has only normal-size variants for 2046 and 3483.
            patterns.extend(f'images/item_icon/normal/{icon}' for icon in (1907, 1929, 2046, 3483))
            patterns.extend(f'images/item_icon/small/{icon}' for icon in (1907, 1929))
            for pattern in patterns:
                with self.subTest(pattern=pattern):
                    count, links = db.execute(
                        'SELECT COUNT(*), SUM(link_count) FROM manifest WHERE bundle GLOB ?', (pattern,)
                    ).fetchone()
                    self.assertGreater(count, 0)
                    self.assertEqual(links, 0)
                    self.assertIsNone(db.execute(
                        'SELECT bundle FROM bundle_entities WHERE bundle GLOB ? LIMIT 1', (pattern,)
                    ).fetchone())

    def test_installed_outputs_pass_privacy_guard(self):
        rim.validate_outputs(rim.OUT_DB, rim.OUT_CSV, self.summary)


if __name__ == '__main__':
    unittest.main()
