"""Cross-check manager notification slots directly against pinned v31 metadata."""
import hashlib
import json
import sqlite3
import unittest

from recover_dispatch import DATA, ROOT, SCHEMA, Metadata31, populate


@unittest.skipUnless(DATA.is_file() and (ROOT / 'code.json').is_file(), 'local DMM metadata required')
class ManagerBindingEvidence(unittest.TestCase):
    def test_on_changed_contracts(self):
        raw = DATA.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         json.loads((ROOT / 'code.json').read_bytes())['dmm_metadata_sha256'])
        meta = Metadata31(raw)
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        populate(db, meta)
        offsets = meta.records(18, '<ii')
        entries = meta.records(17, '<I')
        params = meta.records(10, '<iii')
        containers = meta.records(14, '<4i')
        generics = meta.records(12, '<iihhHH')
        types = {t[2]: t for t in meta.types}
        name = lambda ref: meta.string(types[ref][0])
        self.assertEqual(name(44175), 'Void')
        targets = set()
        inherited = []
        for declaration, manager, tag, count in (
                (18538, 'FriendManager', 50406, 1), (19955, 'PlayerManager', 53417, 28)):
            contract = meta.methods[declaration]
            interface = meta.types[contract[1]]
            self.assertEqual(meta.string(interface[0]), 'I' + manager + 'Bind')
            self.assertEqual((name(tag), name(types[tag][3]), name(types[tag][4])),
                             ('BindValueTypes', manager, 'Enum'))
            rows = db.execute("""
                SELECT owner,slot,target_method FROM implementations
                WHERE declaration=? ORDER BY owner
            """, (declaration,)).fetchall()
            self.assertEqual(len(rows), count)
            for owner, slot, target in rows:
                typ = meta.types[owner]
                base = dict(meta.span(offsets, typ[15], typ[23]))[interface[2]]
                self.assertEqual(slot, base + contract[9])
                self.assertLess(slot, typ[21])
                self.assertEqual(entries[typ[14] + slot][0], 0x60000001 | (target << 1))
                targets.add(target)
                actual = meta.methods[target]
                if actual[1] != owner:
                    self.assertEqual(typ[4], meta.types[actual[1]][2])
                    inherited.append((owner, target))
                for key in (declaration, target):
                    method = meta.methods[key]
                    self.assertEqual((meta.string(method[0]), method[2], method[10]),
                                     ('OnChanged', 44175, 2))
                    self.assertGreaterEqual(method[5], 0)
                    container = containers[method[5]]
                    self.assertEqual(container[:3], (key, 1, 1))
                    generic = generics[container[3]]
                    self.assertEqual((generic[0], meta.string(generic[1]), generic[3:]),
                                     (method[5], 'T', (0, 0, 0)))
                    first, value = meta.span(params, method[4], 2)
                    self.assertEqual(first[2], tag)
                    self.assertNotIn(value[2], types)
                # A generic pattern alone cannot establish the native type of value.
                self.assertEqual(db.execute("""
                    SELECT position,declared_ref,target_ref,evidence FROM signature_differences
                    WHERE kind='interface' AND owner=? AND declaration=? AND target=?
                """, (owner, declaration, target)).fetchall(),
                    [(1, params[contract[4]+1][2], params[actual[4]+1][2], 'generic_pattern')])
        self.assertEqual(len(targets), 27)
        self.assertEqual(inherited, [(4429, 32606), (11525, 32606)])
