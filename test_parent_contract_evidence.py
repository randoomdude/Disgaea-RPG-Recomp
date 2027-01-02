"""Cross-check unresolved parent contracts without inferring immediate base types."""
import hashlib
import sqlite3
import unittest

from recover_dispatch import DATA, ROOT, EVIDENCE_DIGEST, Metadata31, SCHEMA, populate


@unittest.skipUnless(DATA.is_file(), 'local DMM metadata required')
class ParentContractEvidence(unittest.TestCase):
    def test_competing_scene_base_signatures(self):
        raw = DATA.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), EVIDENCE_DIGEST)
        meta = Metadata31(raw)
        byval = {t[2]: i for i, t in enumerate(meta.types)}
        entries = meta.records(17, '<I')
        params = meta.records(10, '<iii')
        common = [('UnityEngine', 'Object'), ('System', 'Object')]
        cases = [
            (1566, ['ScriptableObject'],
             [('get_Contents', (16102,)), ('Set', (44175, 12086))]),
            (9331, ['MonoBehaviour', 'Behaviour', 'Component'],
             [('Awake', (44175,)), ('OnDestroy', (44175,))]),
        ]
        self.assertEqual(meta.string(meta.types[byval[44175]][0]), 'Void')
        for owner, chain, expected in cases:
            typ = meta.types[owner]
            parent = typ[4]
            for namespace, name in [('UnityEngine', n) for n in chain] + common:
                base = meta.types[byval[parent]]
                self.assertEqual((meta.string(base[1]), meta.string(base[0])), (namespace, name))
                parent = base[4]
            self.assertEqual(parent, -1)
            for slot, (name, refs) in enumerate(expected, 4):
                encoded = entries[typ[14] + slot][0]
                self.assertEqual(encoded & 0xe0000001, 0x60000001)
                method = meta.methods[(encoded & 0x1fffffff) >> 1]
                self.assertEqual((method[1], method[9], meta.string(method[0])), (owner, slot, name))
                args = meta.span(params, method[4], method[10])
                self.assertEqual((method[2], *(p[2] for p in args)), refs)
        # The container requires IMasterData. No specific generic argument is known.
        container = meta.records(14, '<4i')[meta.types[1566][6]]
        param = meta.records(12, '<iihhHH')[container[3]]
        self.assertEqual(param[3], 1)
        bound, = meta.records(13, '<i')[param[2]]
        self.assertEqual(meta.string(meta.types[byval[bound]][0]), 'IMasterData')
        self.assertNotIn(meta.types[768][4], byval)

    def test_interface_spec_slots(self):
        raw = DATA.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), EVIDENCE_DIGEST)
        meta = Metadata31(raw)
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        populate(db, meta)
        offsets = meta.records(18, '<ii')
        entries = meta.records(17, '<I')
        byval = {t[2]: i for i, t in enumerate(meta.types)}
        expected = []
        for owner, ref in db.execute('SELECT owner,parent_ref FROM unresolved_parents'):
            typ = meta.types[owner]
            self.assertEqual(typ[4], ref)
            self.assertNotIn(ref, byval)
            for interface, start in meta.span(offsets, typ[15], typ[23]):
                if interface not in byval:
                    continue
                base = meta.types[byval[interface]]
                for pos in range(base[16]):
                    slot = start + pos
                    self.assertTrue(0 <= slot < typ[21])
                    value = entries[typ[14] + slot][0]
                    if value >> 29 == 6:
                        self.assertEqual(value & 1, 1)
                        expected.append((ref, (value & 0x1fffffff) >> 1, owner, slot, base[9] + pos))
        self.assertCountEqual(db.execute('SELECT * FROM parent_spec_contracts').fetchall(), expected)
        self.assertEqual(len(expected), 293)
        self.assertEqual(len({row[1] for row in expected}), 293)
        declarations = {row[4] for row in expected}
        self.assertEqual(len(declarations), 33)
        interfaces = {meta.methods[key][1] for key in declarations}
        self.assertEqual(len(interfaces), 9)
        for key in interfaces:
            base = meta.types[key]
            self.assertTrue(base[7] & 0x20)
            self.assertTrue(set(range(base[9], base[9] + base[16])) <= declarations)
        self.assertEqual(db.execute("""
            SELECT m.owner,u.parent_ref,c.candidate_owner,c.candidate_method
            FROM unresolved_overrides u JOIN methods m USING(method_id)
            JOIN override_candidates c USING(method_id)
            WHERE m.owner IN (11808,11606,10115) AND m.slot=5 ORDER BY m.owner
        """).fetchall(), [(10115, 19194, 9331, 64176), (11606, 19185, 9331, 64176),
                          (11808, 19184, 9331, 64176)])
        self.assertEqual(db.execute("""
            SELECT count(*),count(DISTINCT method_id) FROM override_candidates
        """).fetchone(), (69, 38))
        self.assertFalse(db.execute("""
            SELECT 1 FROM unresolved_overrides JOIN overrides USING(method_id)
        """).fetchone())
        # Verify the constraint via the original container, parameter and bound tables.
        cid = meta.types[9675][6]
        self.assertEqual(meta.records(14, '<4i')[cid], (9675, 1, 0, 1007))
        param = meta.records(12, '<iihhHH')[1007]
        self.assertEqual((param[0], param[3], param[4]), (cid, 1, 0))
        self.assertEqual(meta.records(13, '<i')[param[2]], (19283,))
        self.assertNotIn(19283, byval)
        self.assertEqual(db.execute(
            'SELECT * FROM unresolved_constraint_usage WHERE type_ref=19283'
        ).fetchall(), [(19283, 1, 1, 0, 0, 0)])
        self.assertEqual(db.execute(
            'SELECT count(*),sum(constraint_count),sum(signature_count>0) '
            'FROM unresolved_constraint_usage'
        ).fetchone(), (41, 84, 5))
        self.assertEqual(db.execute('SELECT * FROM parent_constraint_matches').fetchall(),
                         [(768, 19367, 74, 100, 0, 0)])
        scene = meta.types[768]
        self.assertEqual((scene[4], scene[6], scene[21], scene[23]), (19367, 74, 6, 0))
        self.assertEqual(meta.records(14, '<4i')[74], (768, 4, 0, 100))
        parameters = meta.records(12, '<iihhHH')[100:104]
        self.assertEqual([meta.string(p[1]) for p in parameters],
                         ['SceneEngine', 'SceneState', 'SceneStateArgument', 'SceneMainWindow'])
        bounds = meta.records(13, '<i')
        for pos, parameter in enumerate(parameters):
            self.assertEqual((parameter[0], parameter[3], parameter[4]), (74, 1, pos))
        self.assertEqual([bounds[p[2]][0] for p in parameters], [19367, 30737, 40974, 39888])
        # Conditional layout match only. The native parent is still unresolved.
        layouts = [i for i, t in enumerate(meta.types)
                   if t[6] >= 0 and t[4] == 36458 and t[21] == 6 and t[23] == 0]
        self.assertEqual(layouts, [9331])
        candidate = meta.types[9331]
        self.assertEqual(meta.string(candidate[1]), 'Extensions')
        self.assertEqual(meta.span(entries, scene[14], 4), meta.span(entries, candidate[14], 4))
        self.assertEqual([entries[scene[14]+i][0] >> 29 for i in (4, 5)], [6, 6])
        # Drop the direct MonoBehaviour assumption to expose competing layouts.
        alternatives = [i for i, t in enumerate(meta.types)
                        if i != 768 and t[6] >= 0 and t[21] == 6 and t[23] == 0
                        and meta.span(entries, t[14], 4) == meta.span(entries, scene[14], 4)]
        self.assertEqual(alternatives, [1566, 9331])
        for owner, names in ((1566, ['get_Contents', 'Set']), (9331, ['Awake', 'OnDestroy'])):
            methods = db.execute(
                'SELECT target_method FROM targets WHERE owner=? AND slot>=4 ORDER BY slot',
                (owner,)).fetchall()
            self.assertEqual([meta.string(meta.methods[k][0]) for k, in methods], names)
        self.assertEqual(meta.records(14, '<4i')[candidate[6]], (9331, 1, 0, 825))
        self.assertEqual(meta.records(12, '<iihhHH')[825][2:4], (336, 1))
        self.assertEqual([i for i, row in enumerate(bounds) if row == (19368,)], [336])
        self.assertEqual(db.execute(
            'SELECT * FROM unresolved_constraint_usage WHERE type_ref=19368'
        ).fetchall(), [(19368, 1, 1, 0, 0, 0)])
        self.assertFalse(any(f[1] == 19368 for f in meta.fields))
        self.assertFalse(any(19368 in t[2:6] for t in meta.types))
        self.assertNotIn(19367, byval)
        singleton = {ref for ref, _, _, _, key in expected if meta.methods[key][1] == 9674}
        self.assertEqual(meta.string(meta.types[9674][0]), 'ISingletonMonoBehaviour')
        self.assertEqual(len(singleton), 83)

        # Compare against all generic definitions, including other images.
        candidates = [i for i, t in enumerate(meta.types)
                      if t[6] >= 0
                      and meta.types[9674][2] in dict(meta.span(offsets, t[15], t[23]))]
        self.assertEqual(candidates, [9675])
        matches = db.execute("""
            SELECT owner,parent_ref,candidate,matched_contracts
            FROM generic_base_candidates WHERE interface_id=9674
        """).fetchall()
        self.assertEqual(len(matches), 83)
        self.assertEqual({row[1] for row in matches}, singleton)
        base = meta.types[9675]
        self.assertEqual(meta.string(meta.types[byval[base[4]]][0]), 'MonoBehaviour')
        prefix = meta.span(entries, base[14], 4)
        local = 0
        for owner, ref, candidate, count in matches:
            self.assertEqual((candidate, count), (9675, 2))
            child = meta.types[owner]
            self.assertNotIn(ref, byval)
            self.assertGreaterEqual(child[21], 7)
            self.assertEqual(meta.span(entries, child[14], 4), prefix)
            encoded = entries[child[14] + 6][0]
            if encoded >> 29 == 6:
                continue
            self.assertEqual(encoded >> 29, 3)
            method = meta.methods[(encoded & 0x1fffffff) >> 1]
            self.assertEqual((method[1], meta.string(method[0]), method[9], method[10]),
                             (owner, 'OnDestroy', 6, 0))
            self.assertFalse(method[7] & 0x100)
            local += 1
        self.assertEqual(local, 5)

    @unittest.skipUnless((ROOT / 'recovery/scene_graph.sqlite3').is_file(), 'local scene graph required')
    def test_attached_engine_overrides(self):
        from metadata31 import qualified
        raw = DATA.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), EVIDENCE_DIGEST)
        meta = Metadata31(raw)
        image, = (x for x in meta.images if meta.string(x[0]) == 'Assembly-CSharp.dll')
        names = {}
        for idx in range(image[2], image[2] + image[3]):
            typ = meta.types[idx]
            if typ[3] == -1:
                key = qualified(meta.string(typ[1]), meta.string(typ[0]))
                self.assertNotIn(key, names)
                names[key] = idx
        path = ROOT / 'recovery/scene_graph.sqlite3'
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
        self.addCleanup(db.close)
        attached = db.execute("""
            SELECT DISTINCT c.mb_class FROM components c JOIN game_objects g
              ON c.scene=g.scene AND c.game_object_id=g.path_id
            WHERE c.mb_assembly='Assembly-CSharp' AND c.type_name='MonoBehaviour'
              AND c.comp_order IS NOT NULL AND c.mb_class IS NOT NULL
        """).fetchall()
        owners = {names[key] for key, in attached}
        self.assertEqual(len(owners), 389)
        self.assertTrue(owners.isdisjoint({768, 1566, 9331}))
        entries = meta.records(17, '<I')
        matches = set()
        for owner in owners:
            typ = meta.types[owner]
            self.assertNotEqual(typ[4], meta.types[768][2])
            if not meta.string(typ[0]).endswith('Engine') or typ[21] < 6:
                continue
            value = entries[typ[14] + 5][0]
            if value >> 29 != 3:
                continue
            method = meta.methods[(value & 0x1fffffff) >> 1]
            if method[1] != owner or meta.string(method[0]) != 'OnDestroy':
                continue
            self.assertEqual((method[2], method[9], method[10]), (44175, 5, 0))
            self.assertEqual(method[7] & 0x140, 0x40)
            matches.add((owner, typ[4]))
        # Compatible with the singleton layout, without proving the intervening base.
        self.assertEqual(matches, {(11808, 19184), (11606, 19185), (10115, 19194)})

