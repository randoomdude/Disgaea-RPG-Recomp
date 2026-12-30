"""Synthetic v31 dispatch fixtures with an interface outside the selected image."""
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from metadata31 import Metadata31
from recover_dispatch import build, decode_entry, populate, SCHEMA


def fixture():
    meta = Metadata31.__new__(Metadata31)
    meta.images = [(0, 0, 1, 1)]
    meta.string = lambda _: 'Assembly-CSharp.dll'
    interface, owner = [0]*26, [0]*26
    interface[2], interface[7], interface[16] = 11, 0x20, 1
    owner[2], owner[9], owner[16], owner[17], owner[19] = 12, 1, 2, 1, 1
    owner[21], owner[23] = 2, 1
    meta.types = [interface, owner]
    meta.methods = [
        [0, 0, 0, 0, 0, -1, 0x06000001, 0x440, 0, 0, 1],
        [0, 1, 0, 0, 0, -1, 0x06000001, 0x40, 0, 0, 1],
        [0, 1, 0, 0, 0, -1, 0x06000002, 0, 0, 65535, 1],
    ]
    meta.tables = {
        3: [[0, 0, 0, 1, 1, 0x14000001]],
        4: [[0, -1, 1, 0, 0x17000001]],
        17: [(0x60000003,), (0x60000003,)],
        18: [(11, 1)],
    }
    meta.records = lambda section, fmt: meta.tables[section]
    return meta


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript(SCHEMA)
        self.meta = fixture()

    def test_local_accessors_and_external_contract(self):
        stats = populate(self.db, self.meta)
        self.assertEqual(stats['verified_self_slots'], 1)
        self.assertEqual(self.db.execute('SELECT * FROM implementations').fetchall(),
                         [(1, 0, 1, 'direct', 1, None)])
        self.assertEqual(dict(self.db.execute('SELECT role, method_id FROM accessors')),
                         {'add': 1, 'remove': 2, 'raise': 2, 'set': 2})
        self.assertEqual(self.db.execute('SELECT slot FROM methods ORDER BY method_id').fetchall(),
                         [(0,), (None,)])

    def test_spec_is_not_a_method(self):
        self.meta.tables[17][1] = (0xc0000003,)
        populate(self.db, self.meta)
        self.assertEqual(self.db.execute('SELECT target_method,method_spec FROM implementations').fetchone(),
                         (None, 1))

    def test_unresolved_interface_preserved(self):
        self.meta.tables[18] = [(999, 1)]
        self.assertEqual(populate(self.db, self.meta)['unresolved_interfaces'], 1)
        self.assertEqual(self.db.execute('SELECT * FROM interfaces').fetchone(), (1, 999, None, 1))
        self.assertFalse(self.db.execute('SELECT * FROM contracts').fetchall())

    def test_abstract_empty(self):
        self.meta.methods[1][7] |= 0x400
        self.meta.tables[17][0] = (1,)
        self.assertEqual(populate(self.db, self.meta)['abstract_slots'], 1)
        self.assertEqual(self.db.execute('SELECT is_abstract FROM targets ORDER BY slot').fetchall(),
                         [(None,), (1,)])

    def test_invalid_encodings(self):
        for word in (0, 3, 0x60000002, 0x60000007, 0x80000001):
            with self.subTest(word=word), self.assertRaises(ValueError):
                decode_entry(word, 3)

    def test_corruption(self):
        m = self.meta
        for row, index, value, reason in (
            (m.tables[4][0], 1, -2, 'Accessor'),
            (m.tables[3][0], 4, 2, 'Accessor'),
            (m.methods[2], 10, 0, 'accessor'),
            (m.methods[1], 9, 65535, 'flag'),
            (m.tables[17], 0, (1,), 'Declared slot'),
            (m.tables[18], 0, (11, 2), 'interface slot'),
            (m.methods[0], 10, 2, 'parameter count'),
            (m.methods[1], 1, 0, 'owner'),
        ):
            with self.subTest(reason=reason):
                old, row[index] = row[index], value
                with self.assertRaisesRegex(ValueError, reason):
                    populate(self.db, m)
                self.db.rollback()
                row[index] = old

    def test_failed_rebuild_preserves_previous_index(self):
        with TemporaryDirectory() as tmp, patch('recover_dispatch.Metadata31', return_value=self.meta):
            root = Path(tmp)
            source = root / 'source'
            source.write_bytes(b'fixture')
            manifest = dict(assembly='Assembly-CSharp', types=1, methods=2,
                            dmm_metadata_sha256=hashlib.sha256(b'fixture').hexdigest())
            (root / 'code.json').write_text(json.dumps(manifest))
            build(source, root)
            path = root / 'recovery/dispatch.sqlite3'
            before = path.read_bytes()
            self.meta.methods[1][9] = 65535
            with self.assertRaisesRegex(ValueError, 'flag'):
                build(source, root)
            source.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'manifest'):
                build(source, root)
            self.assertEqual(before, path.read_bytes())
