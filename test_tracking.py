import base64
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from coverage_refs import describe_reference, overlap
from check_links import joined
from translation_audit import classify
from inventory import Player
from track import check
from unity_report import describe_rows


class TrackingTests(unittest.TestCase):
    def test_text_audit_distinguishes_blank_and_unchanged(self):
        self.assertEqual(classify("  ", ""), "source_blank")
        self.assertEqual(classify("Text", ""), "target_blank")
        self.assertEqual(classify("\u65e5", " \u65e5"), "identical_cjk")
        self.assertEqual(classify("...", "..."), "identical_other")
        self.assertEqual(classify("\u65e5", "Day"), "changed_no_cjk")
        self.assertEqual(classify("\u65e5", "Day \u65e5"), "changed_contains_cjk")

    def test_optional_and_unresolved_references(self):
        self.assertEqual(joined([0, None, 2, 2, 3, 4], {2, 3, 5}),
                         {"linked_rows": 3, "unresolved_rows": 1, "empty_rows": 2,
                          "distinct_targets_used": 2, "unused_target_ids": 1})

    def test_spaced_name_and_small_read(self):
        p = Player("unused", 0)
        sha = hashlib.sha256(b"abc").hexdigest().encode()
        p.read = Mock(return_value=sha + b"  test\nYWJj\nEND\n")
        self.assertEqual(p.read_file("assetbundle/masters/criticalbaserate 1", 3), b"abc")
        self.assertIn("'assetbundle/masters/criticalbaserate 1'", p.read.call_args.args[0])
        with self.assertRaises(ValueError):
            p.read_file("assetbundle/masters/criticalbaserate 1;echo", 3)

    def test_invalid_listing_retries(self):
        p = Player("unused", 0)
        valid = base64.b64encode(gzip.compress(b"12 ./masters/gacha\n")) + b"\nEND\n"
        p.read = Mock(side_effect=[b"YWJj\nEND\n", valid])
        self.assertEqual(p.cached(), {"masters/gacha": 12})

    def test_all_row_keys(self):
        table = describe_rows("DataList", [{"a": 1}, {"a": 2, "b": 4}, None])
        self.assertEqual(table["all_keys"], ["a", "b"])
        self.assertEqual(table["key_sets"], 2)
        self.assertEqual(table["non_object_rows"], 1)

    def test_reference_presence_does_not_imply_translation(self):
        ref = describe_reference([{"id": 1, "title": "\u65e5"}, {"id": 2, "title": " "},
                                  {"id": 4, "title": "name"}], "title")
        stats = overlap([{"id": 1}, {"id": 1}, {"id": 2}, {"id": 3}, {"id": "3"}], ref)
        self.assertEqual(stats, dict(local_ids=3, matched_ids=2, local_only=1, reference_only=1,
                                     duplicate_rows=1, missing_or_invalid_ids=1, field="title",
                                     blank_reference=1, jp_script_reference=1))

    def test_duplicate_reference_ids_rejected(self):
        with self.assertRaises(ValueError):
            describe_reference([{"id": 1}, {"id": 1}], None)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.player = Mock()
        self.name = "masters/character"
        self.player.cached.return_value = {self.name: 3}
        self.player.read.return_value = b"catalog  assetBundleList.txt"
        self.player.read_file.return_value = b"abc"
        self.sha = hashlib.sha256(b"abc").hexdigest()
        self.hashes = {self.name: self.sha}
        self.catalog = {self.name: {"size": 3, "hash": "original"}}
        for target, value in [("OUT", self.root), ("load_catalog", Mock(return_value=("catalog", self.catalog))),
                              ("device_hashes", Mock(return_value=self.hashes)),
                              ("table_layout", Mock(return_value=[describe_rows("DataList", [{"id": 1}])]))]:
            patcher = patch("track." + target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_partial_then_arrival_then_same_size_replacement(self):
        self.player.cached.return_value[self.name] = 2
        self.assertEqual(check(self.player, self.root)["masters_parsed"], 0)
        self.player.cached.return_value[self.name] = 3
        self.assertEqual(check(self.player, self.root)["masters_parsed"], 1)
        check(self.player, self.root)
        self.assertEqual(self.player.read_file.call_count, 1)
        self.hashes[self.name] = hashlib.sha256(b"def").hexdigest()
        self.player.read_file.return_value = b"def"
        check(self.player, self.root)
        self.assertEqual(self.player.read_file.call_count, 2)

    def test_catalog_change_preserves_last_good_report(self):
        check(self.player, self.root)
        original = (self.root / "state.json").read_bytes()
        self.player.read.return_value = b"changed"
        with self.assertRaises(RuntimeError):
            check(self.player, self.root)
        self.assertEqual((self.root / "state.json").read_bytes(), original)

    def test_retry_failed_read(self):
        self.player.read_file.side_effect = [RuntimeError("incomplete"), b"abc"]
        self.assertEqual(check(self.player, self.root)["failures"], 1)
        self.assertEqual(check(self.player, self.root)["masters_parsed"], 1)
        self.assertEqual(json.loads((self.root / "state.json").read_text())["errors"], {})
