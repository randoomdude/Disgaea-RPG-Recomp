"""Tests for recover_bundle_attribution.py (synthetic, privacy, live, and determinism)."""

from contextlib import closing
import csv
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import recover_bundle_attribution as mod


class TestClassifySynthetic(unittest.TestCase):
    def test_all_eleven_tiers_and_precedence(self):
        manifest = [
            ('images/direct_a', 'images', 'char', 10, 'm_character'),
            ('images/direct_b', 'images', 'item', 20, 'm_item'),
            ('images/direct_c', 'images', 'char', 30, 'm_character'),
            ('images/both_t1_t2', 'images', 'char', 40, 'm_character'),
            ('images/tmpl_only', 'images', 'ui', 50, None),
            ('atlas/unique_dep', 'atlas', 'shared', 60, None),
            ('atlas/same_domain_dep', 'atlas', 'shared', 70, None),
            ('atlas/shared_dep', 'atlas', 'shared', 80, None),
            ('atlas/hop2_dep', 'atlas', 'shared', 90, None),
            ('atlas/hop3_dep', 'atlas', 'shared', 100, None),
            ('prefabs/depends_on_t1', 'prefabs', 'ui', 110, None),
            ('prefabs/depends_on_t2', 'prefabs', 'ui', 120, None),
            ('sounds/bgm/bgm_01_acb', 'sounds', 'bgm', 130, None),
            ('prefabs/script_only', 'prefabs', 'ui', 140, None),
            ('fonts/main_font', 'fonts', 'tmp', 150, None),
            ('shaders/ui_shader', 'shaders', 'ui', 160, None),
            ('animations/intro', 'animations', 'ui', 170, None),
            ('gametext/ja', 'gametext', 'text', 180, None),
            ('masters/extra', 'masters', 'data', 190, None),
            ('text/readme', 'text', 'text', 200, None),
            ('images/orphan_img', 'images', 'misc', 210, None),
        ]
        rp_bundles = {'images/both_t1_t2', 'images/tmpl_only'}
        deps = [
            ('images/direct_a', 'atlas/unique_dep'),
            ('images/direct_a', 'atlas/same_domain_dep'),
            ('images/direct_c', 'atlas/same_domain_dep'),
            ('images/direct_a', 'atlas/shared_dep'),
            ('images/direct_b', 'atlas/shared_dep'),
            # Transitive chain with a cycle between hop2_dep and hop3_dep
            ('atlas/unique_dep', 'atlas/hop2_dep'),
            ('atlas/hop2_dep', 'atlas/hop3_dep'),
            ('atlas/hop3_dep', 'atlas/hop2_dep'),
            ('atlas/hop3_dep', 'images/direct_a'),  # cycle back to Tier 1
            # Tier 7: depends directly on Tier 1 / Tier 2 (and not depended on by Tier 1-2)
            ('prefabs/depends_on_t1', 'images/direct_b'),
            ('prefabs/depends_on_t2', 'images/tmpl_only'),
            # Self-cycle on orphan should stay orphan
            ('images/orphan_img', 'images/orphan_img'),
        ]
        audio_sheets = {'sounds/bgm/bgm_01_acb'}
        prefabs = {'prefabs/script_only', 'prefabs/depends_on_t1'}

        records, edges, tier_rows, stats = mod.classify_bundles(
            manifest, rp_bundles, deps, audio_sheets, prefabs, usernames=('alice',)
        )
        by_name = {r[1]: r for r in records}

        self.assertEqual(by_name['images/both_t1_t2'][6], 'direct_master_join')
        self.assertEqual(by_name['images/tmpl_only'][6], 'resource_path_template')
        self.assertEqual(by_name['images/tmpl_only'][7], 'resource_path')
        self.assertEqual(by_name['atlas/unique_dep'][6], 'dep_of_attributed_unique')
        self.assertEqual(by_name['atlas/unique_dep'][7], 'm_character')
        self.assertEqual(by_name['atlas/unique_dep'][8], 1)
        self.assertEqual(by_name['atlas/same_domain_dep'][6], 'dep_of_attributed_same_domain')
        self.assertEqual(by_name['atlas/same_domain_dep'][7], 'm_character')
        self.assertEqual(by_name['atlas/shared_dep'][6], 'dep_of_attributed_shared')
        self.assertEqual(by_name['atlas/shared_dep'][7], 'shared')
        self.assertEqual(by_name['atlas/hop2_dep'][6], 'transitive_dep_of_attributed')
        self.assertEqual(by_name['atlas/hop2_dep'][8], 2)
        self.assertEqual(by_name['atlas/hop3_dep'][6], 'transitive_dep_of_attributed')
        self.assertEqual(by_name['atlas/hop3_dep'][8], 3)
        self.assertEqual(by_name['prefabs/depends_on_t1'][6], 'depends_on_attributed')
        self.assertEqual(by_name['prefabs/depends_on_t1'][7], 'm_item')
        self.assertEqual(by_name['prefabs/depends_on_t2'][6], 'depends_on_attributed')
        self.assertEqual(by_name['prefabs/depends_on_t2'][7], 'resource_path')
        self.assertEqual(by_name['sounds/bgm/bgm_01_acb'][6], 'audio_sheet_indexed')
        self.assertEqual(by_name['sounds/bgm/bgm_01_acb'][8], None)
        self.assertEqual(by_name['prefabs/script_only'][6], 'prefab_script_indexed')
        for static_name in (
            'fonts/main_font', 'shaders/ui_shader', 'animations/intro',
            'gametext/ja', 'masters/extra', 'text/readme',
        ):
            self.assertEqual(by_name[static_name][6], 'static_category_asset')
        self.assertEqual(by_name['images/orphan_img'][6], 'unattributed_orphan')

        # Partition invariant across all 11 tiers
        self.assertEqual(sum(row[2] for row in tier_rows), len(manifest))
        self.assertEqual(stats['max_hop_distance'], 3)
        self.assertEqual(stats['direct_attributed'], 4)
        self.assertEqual(stats['template_new_attributed'], 1)
        self.assertEqual(stats['unattributed_orphans'], 1)
        # Direct edges: unique(1) + same_domain(2) + shared(2) + depends_on(2) = 7
        self.assertEqual(len(edges), 7)
        self.assertEqual(stats['required_by_edges'], 5)
        self.assertEqual(stats['requires_edges'], 2)

    def test_privacy_redaction_and_safe_relative_home_paths(self):
        manifest = [
            ('atlas/home/home', 'atlas', 'home', 10, 'm_character'),
            ('images/gacha/keyvisual/01', 'images', 'keyvisual', 20, 'm_loginbonus'),
            ('images/login_bonus/banner', 'images', 'login_bonus', 30, None),
            ('C:/Users/alice/secret', 'images', 'misc', 40, None),
            ('images/alice_portrait', 'images', 'misc', 50, None),
            ('images/GameGuard/check', 'images', 'misc', 60, None),
        ]
        records, edges, _, stats = mod.classify_bundles(
            manifest,
            {'images/login_bonus/banner'},
            [('images/alice_portrait', 'images/gacha/keyvisual/01')],
            set(),
            set(),
            usernames=('alice',),
        )
        labels = {r[1] for r in records}
        # Relative /home/ path is safe and MUST NOT be redacted
        self.assertIn('atlas/home/home', labels)
        # All 5 sensitive/extra/excluded/path/user bundles MUST be redacted
        self.assertEqual(stats['redactions']['bundles'], 5)
        self.assertEqual(sum(r[2] for r in records), 5)
        self.assertGreaterEqual(stats['redactions']['subcategories'], 2)
        self.assertGreaterEqual(stats['redactions']['domains'], 1)
        # All emitted strings pass strict privacy check
        for row in records:
            for cell in row:
                if isinstance(cell, str):
                    self.assertIsNone(mod.privacy_reason(cell, ('alice',)), cell)
        for row in edges:
            for cell in row:
                if isinstance(cell, str):
                    self.assertIsNone(mod.privacy_reason(cell, ('alice',)), cell)
        mod.scan_json_value(stats, ('alice',), 'stats')

        # Confirm raw sensitive paths are rejected by privacy scanner
        for bad in ('/home/alice/x', 'C:\\Users\\alice\\x', '//server/share/x', 'file:///a', 'images/key'):
            self.assertIsNotNone(mod.privacy_reason(bad, ('alice',)), bad)


class TestLiveOutputsAndDeterminism(unittest.TestCase):
    def test_unitypy_free_subprocess(self):
        code = (
            "import sys, recover_bundle_attribution; "
            "assert 'UnityPy' not in sys.modules; "
            "assert 'metadata_extract' not in sys.modules"
        )
        proc = subprocess.run(
            [sys.executable, '-B', '-c', code],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_live_outputs_and_invariants(self):
        recovery = mod.DEFAULT_RECOVERY
        db_path = recovery / mod.DB_NAME
        csv_path = recovery / mod.CSV_NAME
        summary_path = recovery / mod.SUMMARY_NAME
        self.assertTrue(db_path.is_file())
        self.assertTrue(csv_path.is_file())
        self.assertTrue(summary_path.is_file())
        # DB size comfortably under 50 MB
        self.assertLess(db_path.stat().st_size, 50 * 1024 * 1024)

        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        self.assertEqual(summary['version'], mod.VERSION)
        self.assertEqual(summary['catalog'], mod.CATALOG_464)
        self.assertEqual(summary['total_bundles'], 57_040)
        self.assertEqual(summary['dependency_edges'], 311_125)
        self.assertEqual(summary['direct_attributed'], 29_918)
        self.assertEqual(summary['template_attributed'], 20_880)
        self.assertEqual(summary['template_new_attributed'], 5_854)
        self.assertEqual(summary['direct_plus_template'], 35_772)
        self.assertEqual(summary['errors'], [])

        usernames = mod.local_usernames()
        mod.scan_privacy(recovery, usernames)

        with closing(mod.readonly(db_path)) as db:
            db.execute('PRAGMA foreign_keys = ON')
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            total, = db.execute('SELECT COUNT(*) FROM bundle_attribution').fetchone()
            self.assertEqual(total, 57_040)
            tier_rows = db.execute(
                'SELECT tier, rank, bundle_count FROM tier_summary ORDER BY rank'
            ).fetchall()
            self.assertEqual([r[0] for r in tier_rows], list(mod.TIERS))
            self.assertEqual(sum(r[2] for r in tier_rows), 57_040)
            grouped = dict(
                db.execute('SELECT primary_tier, COUNT(*) FROM bundle_attribution GROUP BY primary_tier')
            )
            for tier, _, count in tier_rows:
                self.assertEqual(grouped.get(tier, 0), count)
            edge_count, = db.execute('SELECT COUNT(*) FROM attribution_edges').fetchone()
            self.assertEqual(edge_count, summary['attribution_edges'])
            self.assertEqual(
                db.execute('SELECT total_bundles, dependency_edges FROM provenance').fetchall(),
                [(57_040, 311_125)],
            )

        with csv_path.open(encoding='utf-8', newline='') as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(tuple(rows[0]), mod.CSV_COLUMNS)
        self.assertEqual(len(rows) - 1, 57_040)

    def test_isolated_rebuild_byte_identical(self):
        recovery = mod.DEFAULT_RECOVERY
        live_db_sha = mod.file_sha256(recovery / mod.DB_NAME)
        live_csv_sha = mod.file_sha256(recovery / mod.CSV_NAME)
        live_sum_sha = mod.file_sha256(recovery / mod.SUMMARY_NAME)
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mod.build(out=tmp_path)
            self.assertEqual(mod.file_sha256(tmp_path / mod.DB_NAME), live_db_sha)
            self.assertEqual(mod.file_sha256(tmp_path / mod.CSV_NAME), live_csv_sha)
            self.assertEqual(mod.file_sha256(tmp_path / mod.SUMMARY_NAME), live_sum_sha)


if __name__ == '__main__':
    unittest.main()
