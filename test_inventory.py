import base64
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from inventory import Player, report, capture, validate_snapshot
from compare_fields import compare


class InventoryTests(unittest.TestCase):
    def test_empty_cache_and_corrupt_listing_are_distinct(self):
        p = Player("unused", 0)
        p.read = Mock(return_value=base64.b64encode(gzip.compress(b"")) + b"\nEND\n")
        self.assertEqual(p.cached(), {})
        p.read = Mock(return_value=b"incomplete")
        with self.assertRaisesRegex(RuntimeError, "Truncated cache"):
            p.cached()
        self.assertEqual(p.read.call_count, 5)

    def test_size_change_before_chunking(self):
        p = Player("unused", 0)
        p.read = Mock(return_value=b"500001")
        with self.assertRaisesRegex(RuntimeError, "size changed"):
            p.read_file("assetbundle/masters/storytalk", expected_size=500000)
        self.assertEqual(p.read.call_count, 1)

    def test_offline_rejects_mixed_files(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            p = Mock()
            p.read_file.return_value = b"example"
            p.read.return_value = hashlib.sha256(b"example").hexdigest().encode()
            p.cached.return_value = {"masters/story": 5}
            capture(p, out)
            validate_snapshot(out)
            p.cached.return_value = {}
            with self.assertRaisesRegex(RuntimeError, "empty"):
                capture(p, out)
            validate_snapshot(out)
            (out / "cached.json").write_text("{}")
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                validate_snapshot(out)

    def test_truncated_read_retries(self):
        p = Player("unused", 0)
        p.read = Mock(side_effect=[b"3", hashlib.sha256(b"abc").hexdigest().encode(),
                                   b"YW", b"YWJj\nEND\n", hashlib.sha256(b"abc").hexdigest().encode()])
        self.assertEqual(p.read_file("assetBundleList.txt"), b"abc")

    def test_wrong_digest_rejected(self):
        p = Player("unused", 0)
        p.read = Mock(side_effect=[b"3", b"wrong", b"YWJj\nEND\n"])
        with self.assertRaises(RuntimeError):
            p.read_file("assetbundleManifest")

    def test_paths_are_limited(self):
        with self.assertRaises(ValueError):
            Player("unused", 0).read_file("assetbundle/masters/../../preferences")

    def test_listing(self):
        p = Player("unused", 0)
        encoded = base64.b64encode(gzip.compress(b"141 ./masters/story\n"))
        p.read = Mock(return_value=encoded + b"\nEND\n")
        self.assertEqual(p.cached(), {"masters/story": 141})

    def test_names_and_sizes(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            bundles = [dict(name="masters/" + name, size=2, hash="a", crc=0, downloadTiming="test")
                       for name in ("story", "character", "gacha")]
            (out / "catalog.gz").write_bytes(gzip.compress(json.dumps({"bundles": bundles}).encode()))
            (out / "cached.json").write_text('{"masters/story":2,"masters/gacha":1,"extra":1}')
            (out / "timestamp.txt").write_text("fixture")
            (out / "mine.json").write_text('["MStory_1.json","MStory_2.json"]')
            report(out)
            summary = json.loads((out / "summary.json").read_text())
            self.assertEqual(summary["reference_matches"], {"mine": 1, "translator": None})
            self.assertEqual(summary["unlisted_files"], 1)
            for status in ("same_size", "other_size", "missing"):
                self.assertEqual(summary["categories"]["all"][status], 1)

    def test_field_difference(self):
        self.assertEqual(compare(["id", "old"], ["id", "new"]),
                         {"common": 1, "removed": ["old"], "added": ["new"]})


if __name__ == "__main__":
    unittest.main()
