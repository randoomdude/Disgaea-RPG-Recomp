"""Pass 13 cross-check against YamlDotNet v6.0.0 public signatures.

Reference sources relative to https://github.com/aaubry/YamlDotNet/tree/v6.0.0/YamlDotNet/Serialization/
  IDeserializer.cs, Deserializer.cs and IPropertyDescriptor.cs (return T)
  IObjectGraphTraversalStrategy.cs
  ObjectGraphTraversalStrategies/FullObjectGraphTraversalStrategy.cs
  ObjectGraphTraversalStrategies/RoundtripObjectGraphTraversalStrategy.cs

Upstream position 1 is IObjectGraphVisitor<TContext>, position 2 is TContext.
This is source corroboration only. The embedded version and native type flags
are unknown. Never promote these references to direct type IDs.
"""
import hashlib
import json
import unittest
import sqlite3

from recover_dispatch import DATA, ROOT, Metadata31, SCHEMA, populate


@unittest.skipUnless(DATA.is_file() and (ROOT / 'code.json').is_file(), 'local DMM metadata required')
class TraversalEvidence(unittest.TestCase):
    def setUp(self):
        raw = DATA.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         json.loads((ROOT / 'code.json').read_bytes())['dmm_metadata_sha256'])
        self.meta = Metadata31(raw)

    def test_traversal_signatures(self):
        meta = self.meta
        params = meta.records(10, '<iii')
        containers = meta.records(14, '<4i')
        generics = meta.records(12, '<iihhHH')
        ns = 'YamlDotNet.Serialization'
        strategies = ns + '.ObjectGraphTraversalStrategies'
        names = {t[2]: (meta.string(t[1]), meta.string(t[0])) for t in meta.types}
        self.assertEqual(names[33332], (ns, 'IObjectDescriptor'))
        self.assertEqual(names[33341], (ns, 'IObjectGraphVisitor' + chr(96) + '1'))
        for key, namespace, owner, method, visitor, context in (
            (62166, ns, 'IObjectGraphTraversalStrategy', 'Traverse', 13288, 594),
            (62885, strategies, 'FullObjectGraphTraversalStrategy',
             ns + '.IObjectGraphTraversalStrategy.Traverse', 13287, 520),
            (62890, strategies, 'FullObjectGraphTraversalStrategy', 'TraverseProperties', 13286, 519),
            (62894, strategies, 'RoundtripObjectGraphTraversalStrategy', 'TraverseProperties', 13289, 1281),
        ):
            with self.subTest(method_id=key):
                row = meta.methods[key]
                self.assertEqual(names[meta.types[row[1]][2]], (namespace, owner))
                self.assertEqual(meta.string(row[0]), method)
                self.assertGreaterEqual(row[5], 0)
                container = containers[row[5]]
                self.assertEqual(container[:3], (key, 1, 1))
                self.assertEqual(meta.string(generics[container[3]][1]), 'TContext')
                args = [(meta.string(n), ref) for n, _, ref in meta.span(params, row[4], row[10])]
                props = method == 'TraverseProperties'
                self.assertEqual(args, [('value' if props else 'graph', 33332),
                                        ('visitor', visitor), ('context', context)]
                                 + ([('path', 19510)] if props else []))
                self.assertNotIn(visitor, names)
                self.assertNotIn(context, names)

    def test_generic_return_contracts(self):
        meta = self.meta
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        populate(db, meta)
        params = meta.records(10, '<iii')
        containers = meta.records(14, '<4i')
        generics = meta.records(12, '<iihhHH')
        names = {t[2]: meta.string(t[0]) for t in meta.types}
        inputs = {62132: 'String', 62133: 'TextReader', 62134: 'IParser'}
        rows = db.execute("""
            SELECT declaration,target,declared_ref,target_ref FROM signature_differences
            WHERE declaration IN (62132,62133,62134,62184)
              AND kind='interface' AND evidence='generic_pattern' AND position=-1
              AND declared_type_id IS NULL AND target_type_id IS NULL
            ORDER BY declaration,target
        """).fetchall()
        self.assertEqual(rows, [
            (62132, 62019, 574, 299), (62133, 62020, 575, 300), (62134, 62021, 573, 298),
            (62184, 62298, 597, 1214), (62184, 62617, 597, 1798), (62184, 62764, 597, 1784),
            (62184, 62782, 597, 1785), (62184, 62808, 597, 1797)])
        for declaration, target, left, right in rows:
            owner = meta.types[meta.methods[declaration][1]]
            self.assertEqual(meta.string(owner[1]), 'YamlDotNet.Serialization')
            self.assertEqual(meta.string(owner[0]), 'IDeserializer' if declaration in inputs
                             else 'IPropertyDescriptor')
            for key, ref in ((declaration, left), (target, right)):
                method = meta.methods[key]
                self.assertEqual(method[2], ref)
                self.assertGreaterEqual(method[5], 0)
                container = containers[method[5]]
                self.assertEqual(container[:3], (key, 1, 1))
                self.assertEqual(meta.string(generics[container[3]][1]), 'T')
                args = meta.span(params, method[4], method[10])
                if declaration in inputs:
                    self.assertEqual(meta.string(method[0]), 'Deserialize')
                    self.assertEqual([names[arg[2]] for arg in args], [inputs[declaration]])
                else:
                    self.assertEqual(meta.string(method[0]), 'GetCustomAttribute')
                    self.assertFalse(args)

@unittest.skipUnless(DATA.is_file() and (ROOT / 'code.json').is_file(), 'local DMM metadata required')
class GenericIndexEvidence(unittest.TestCase):
    def test_all_generic_positions(self):
        from recover_dispatch import annotate_generics
        raw = DATA.read_bytes()
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        populate(db, Metadata31(raw))
        annotate_generics(db, 'unknown')
        self.assertEqual(db.execute('SELECT count(*),count(family) FROM generic_evidence').fetchone(),
                         (75, 0))
        annotate_generics(db, hashlib.sha256(raw).hexdigest())
        self.assertEqual(db.execute("""
            SELECT family,count(*),count(source_shape),count(declared_type_id),count(target_type_id)
            FROM generic_evidence GROUP BY family ORDER BY family
        """).fetchall(), [('database_dispatch', 23, 0, 0, 0), ('manager_binding', 29, 0, 0, 0),
                          ('serializer', 9, 0, 0, 0), ('traversal', 14, 14, 0, 0)])
        for module, in db.execute('SELECT DISTINCT test_module FROM generic_evidence'):
            self.assertTrue((ROOT.parent.parent / (module + '.py')).is_file())
