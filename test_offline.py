import gzip
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from database import SCHEMA, build, insert_dataset, relationships, table_name, validate
from inventory import PACKAGE
from offline import connect, lookup, search
from snapshot import CATALOG, MANIFEST, RECEIPT, dependencies, selected, sha, verify
from verify_offline import compare_table


def fixture(*, corrupt=False, receipt=True, omit=False):
    data = io.BytesIO()
    catalog = {"bundles": [{"name": "masters/character", "size": 3, "hash": "original"}]}
    content = {
        CATALOG: gzip.compress(json.dumps(catalog).encode()), MANIFEST: b"manifest",
        "masters/character": b"abc", "sizes.json": b'{"masters/character":3}',
        "build.json": json.dumps(dict(package=PACKAGE, version="1")).encode(),
    }
    info = dict(format=1, package=PACKAGE, version="1", checksums={k: sha(v) for k, v in content.items()})
    if corrupt:
        content["masters/character"] = b"def"
    if omit:
        content.pop("masters/character")
    with zipfile.ZipFile(data, "w") as archive:
        for key, value in content.items():
            archive.writestr(key, value)
        if receipt:
            archive.writestr(RECEIPT, json.dumps(info))
    return data


class ArchiveTests(unittest.TestCase):
    def test_members_and_checksums(self):
        with zipfile.ZipFile(fixture()) as archive:
            self.assertEqual(selected(verify(archive)[0]), {"masters/character"})
        for options in (dict(corrupt=True), dict(omit=True), dict(receipt=False)):
            with self.subTest(options=options), zipfile.ZipFile(fixture(**options)) as archive:
                with self.assertRaises(ValueError):
                    verify(archive)

    def test_only_allowed_paths(self):
        self.assertIn("masters/criticalbaserate 1", selected(["masters/criticalbaserate 1"]))
        self.assertRaises(ValueError, selected, ["masters/../account"])

    def test_manifest_missing_extra_and_changed(self):
        catalog = {"masters/character": {"hash": "ok"}}
        for rows in ([], [("other", "ok", [])], [("masters/character", "wrong", [])],
                     [("masters/character", "ok", ["other"])]):
            with patch("snapshot.manifest_entries", return_value=rows), self.assertRaises(ValueError):
                list(dependencies(b"", catalog))

    def test_failed_build_keeps_database(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "existing.sqlite3"
            db.write_bytes(b"untouched")
            source = Path(folder) / "bad.zip"
            source.write_bytes(fixture(corrupt=True).getvalue())
            self.assertRaises(ValueError, build, source, db)
            self.assertEqual(db.read_bytes(), b"untouched")


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)

    def add(self, key, rows, array="DataList"):
        path = "masters/" + key
        self.db.execute("INSERT INTO resources(path) VALUES(?)", (path,))
        insert_dataset(self.db, path, array, rows)
        return table_name(path)

    def test_empty_tables_are_distinct(self):
        self.add("empty", [])
        self.add("placeholder", [], None)
        self.assertEqual(dict(self.db.execute("SELECT table_name,status FROM datasets")),
                         {"m_empty": "empty_list", "m_placeholder": "no_list"})

    def test_shape_roundtrip(self):
        self.db.row_factory = sqlite3.Row
        source = [{"id": 2**63+7, "order": [{"list": [1, 2]}], "name": "test"},
                  {"id": 10, "order": [], "name": "next"}]
        name = self.add("criticalbaserate 1", source)
        self.assertEqual(name, "m_criticalbaserate_1")
        table = self.db.execute("SELECT * FROM datasets").fetchone()
        compare_table(self.db, table, "DataList", source)
        self.db.execute(f"UPDATE {name} SET name='different' WHERE _row=2")
        self.assertRaises(ValueError, compare_table, self.db, table, "DataList", source)

    def test_unicode_search(self):
        name = self.add("character", [{"id": 5, "name": "魔王ラハール abc %"}])
        for term in ("魔", "魔王", "ラハール", "ﾗﾊｰﾙ", "ＡＢＣ", "%"):
            self.assertEqual(list(search(self.db, term, name))[0][1], 5)
        self.assertEqual(list(search(self.db, "_", name)), [])
        self.assertEqual(list(search(self.db, "abc", "scenes")), [])
        self.assertEqual(lookup(self.db, name, "5").fetchone()[1], 5)
        with self.assertRaises(ValueError):
            lookup(self.db, 'm_character";drop table datasets;--', "5")

    def test_reference_counts(self):
        self.add("storycharacter", [{"id": 2}])
        self.add("storytalk", [{"id": i, "chara1_m_story_character_id": target, "present_id": 9}
                               for i, target in enumerate([2, 0, 7, 2])])
        relationships(self.db)
        self.assertEqual(self.db.execute("SELECT target_table,linked,empty,unresolved FROM relationships").fetchall(),
                         [("m_storycharacter", 2, 1, 1)])
        self.assertEqual(self.db.execute("SELECT source_id,missing_id FROM unresolved_links").fetchall(), [(2, 7)])
        validate(self.db)

    def test_read_only_connection(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "data.sqlite3"
            sqlite3.connect(path).close()
            connection = connect(path)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    connection.execute("CREATE TABLE forbidden(x)")
            finally:
                connection.close()
