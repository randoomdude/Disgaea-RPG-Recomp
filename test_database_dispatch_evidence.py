"""Pinned database dispatch evidence. Parameter names suggest cardinality only.

Neither a plural name nor consecutive type references prove List<T>, an array,
or any other concrete container. Preserve the unresolved references.
"""
import hashlib
import json
import sqlite3
import unittest

from recover_dispatch import DATA, ROOT, Metadata31, SCHEMA, populate


@unittest.skipUnless(DATA.is_file() and (ROOT / 'code.json').is_file(), 'local DMM metadata required')
class DatabaseDispatchEvidence(unittest.TestCase):
    def test_database_contracts(self):
        raw = DATA.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         json.loads((ROOT / 'code.json').read_bytes())['dmm_metadata_sha256'])
        meta = Metadata31(raw)
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        populate(db, meta)
        params = meta.records(10, '<iii')
        types = {t[2]: meta.string(t[0]) for t in meta.types}
        self.assertEqual((types[27254], types[32947]), ('Boolean', 'ICondition'))
        self.assertEqual([meta.string(meta.types[i][0]) for i in (8538, 8544, 8558)],
                         ['Sqlite3', 'Condition', 'Avro'])
        self.assertEqual(meta.types[8558][4], meta.types[8538][2])
        expected = set()
        # Declaration, method, interface parameter, base implementation, optional override.
        for key, name, arg, base, override in (
            (60271, 'Eq', 'val', 60790, None),
            (60273, 'In', 'list', 60794, None),
            (60275, 'Gt', 'val', 60800, None),
            (60276, 'Lt', 'val', 60801, None),
            (60277, 'Gte', 'val', 60802, None),
            (60278, 'Lte', 'val', 60803, None),
            (60293, 'Insert', 'record', 60517, 60840),
            (60294, 'Insert', 'records', 60518, None),
            (60295, 'MultipleInsert', 'records', 60519, None),
            (60299, 'Select', 'condition', 60525, 60841),
            (60300, 'SelectAll', None, 60526, None),
            (60301, 'Update', 'updatingRecord', 60527, 60844),
            (60302, 'Update', 'updatingRecords', 60528, None),
        ):
            condition = key < 60293
            owner = 8544 if condition else 8538
            pos = -1 if name.startswith('Select') else 0
            declaration = meta.methods[key]
            self.assertEqual(meta.string(meta.types[declaration[1]][0]),
                             'ICondition' if condition else 'IRDB')
            self.assertEqual(meta.methods[base][1], owner)
            expected.add(('interface', owner, key, base, pos))
            if not condition:
                expected.add(('interface', 8558, key, override or base, pos))
            if override:
                self.assertEqual(meta.methods[override][1], 8558)
                expected.add(('override', 8558, base, override, pos))
            for method_id in (key, base, override):
                if method_id is None:
                    continue
                method = meta.methods[method_id]
                self.assertEqual(meta.string(method[0]), name)
                args = meta.span(params, method[4], method[10])
                self.assertEqual(len(args), int(arg is not None))
                if method_id == key and args:
                    self.assertEqual(meta.string(args[0][0]), arg)
                if pos == -1:
                    self.assertNotIn(method[2], types)
                    if args:
                        self.assertEqual(args[0][2], 32949)
                else:
                    self.assertEqual(method[2], 32947 if condition else 27254)
                    self.assertNotIn(args[0][2], types)
        actual = db.execute("""
            SELECT kind,owner,declaration,target,position FROM signature_differences
            WHERE declaration BETWEEN 60271 AND 60527 AND evidence='generic_pattern'
              AND declared_type_id IS NULL AND target_type_id IS NULL
        """).fetchall()
        self.assertCountEqual(actual, expected)
