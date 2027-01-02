"""Verify serializer and factory dispatch without inferring native type shapes."""
import hashlib
import json
import sqlite3
import unittest

from recover_dispatch import DATA, ROOT, Metadata31, SCHEMA, populate


@unittest.skipUnless(DATA.is_file() and (ROOT / 'code.json').is_file(), 'local DMM metadata required')
class SerializerEvidence(unittest.TestCase):
    def test_serializer_and_factory_slots(self):
        raw = DATA.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         json.loads((ROOT / 'code.json').read_bytes())['dmm_metadata_sha256'])
        meta = Metadata31(raw)
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        populate(db, meta)
        params = meta.records(10, '<iii')
        containers = meta.records(14, '<4i')
        generics = meta.records(12, '<iihhHH')
        slots = meta.records(17, '<I')
        offsets = meta.records(18, '<ii')
        names = {t[2]: meta.string(t[0]) for t in meta.types}
        self.assertEqual(names[41236], 'String')
        # Shared wire representation. Its element type is unknown.
        self.assertNotIn(23891, names)
        expected = []
        contracts = {
            57162: ('ISerializer', 'Serialize', 'SrcType', 0),
            57163: ('ISerializer', 'Deserialize', 'DestType', -1),
            65338: ('IJsonSerializer', 'Deserialize', 'T', -1),
            65174: ('PackerBase', 'CreatePacker_Internal', 'T', -1),
            65175: ('PackerBase', 'CreateUnpacker_Internal', 'T', -1),
        }
        for owner, label, pairs in (
            (7987, 'BoxingPacker', ((57162, 57158), (57163, 57159))),
            (7989, 'ObjectPacker', ((57162, 57170), (57163, 57171))),
            (9521, 'DefaultJsonSerializer', ((65338, 65333),)),
            (9505, 'DynamicMethodPacker', ((65174, 65178), (65175, 65179))),
            (9506, 'MethodBuilderPacker', ((65174, 65192), (65175, 65193))),
        ):
            typ = meta.types[owner]
            self.assertEqual(meta.string(typ[0]), label)
            for declaration, target in pairs:
                base, name, generic, position = contracts[declaration]
                method = meta.methods[declaration]
                parent = meta.types[method[1]]
                self.assertEqual(meta.string(parent[0]), base)
                self.assertEqual(meta.methods[target][1], owner)
                slot = method[9]
                if base == 'PackerBase':
                    kind = 'override'
                    self.assertEqual(typ[4], parent[2])
                else:
                    kind = 'interface'
                    slot += dict(meta.span(offsets, typ[15], typ[23]))[parent[2]]
                self.assertEqual(slot, meta.methods[target][9])
                self.assertLess(slot, typ[21])
                self.assertEqual(slots[typ[14] + slot][0], 0x60000001 | (target << 1))
                refs = []
                for key in (declaration, target):
                    row = meta.methods[key]
                    self.assertEqual(meta.string(row[0]), name)
                    self.assertGreaterEqual(row[5], 0)
                    container = containers[row[5]]
                    self.assertEqual(container[:3], (key, 1, 1))
                    param = generics[container[3]]
                    self.assertEqual((param[0], meta.string(param[1]), param[3:]),
                                     (row[5], generic, (0, 0, 0)))
                    args = meta.span(params, row[4], row[10])
                    if base == 'PackerBase':
                        self.assertFalse(args)
                    else:
                        self.assertEqual(len(args), 1)
                        if position == 0:
                            self.assertEqual(row[2], 23891)
                        else:
                            self.assertEqual(args[0][2], 41236 if base == 'IJsonSerializer' else 23891)
                    refs.append(row[2] if position == -1 else args[0][2])
                    self.assertNotIn(refs[-1], names)
                self.assertNotEqual(*refs)
                expected.append((kind, owner, declaration, target, position, *refs))
        self.assertCountEqual(db.execute("""
            SELECT kind,owner,declaration,target,position,declared_ref,target_ref
            FROM signature_differences WHERE declaration IN (57162,57163,65338,65174,65175)
              AND evidence='generic_pattern' AND declared_type_id IS NULL AND target_type_id IS NULL
        """).fetchall(), expected)
