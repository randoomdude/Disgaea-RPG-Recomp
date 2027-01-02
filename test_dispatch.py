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
    meta.sections = [(0, 0)] * 8 + [(0, 5)]
    meta.images = [(0, 0, 1, 1)]
    meta.string = lambda _: 'Assembly-CSharp.dll'
    interface, owner = [0]*26, [0]*26
    interface[4] = owner[4] = interface[6] = owner[6] = -1
    interface[2], interface[7], interface[16] = 11, 0x20, 1
    owner[2], owner[9], owner[16], owner[17], owner[19] = 12, 1, 2, 1, 1
    owner[21], owner[23] = 2, 1
    meta.types = [interface, owner]
    meta.methods = [
        [0, 0, 0, 0, 0, -1, 0x06000001, 0x440, 0, 0, 1],
        [0, 1, 0, 0x08000000, 1, -1, 0x06000001, 0x140, 0, 0, 1],
        [0, 1, 0, 0x08000000, 2, -1, 0x06000002, 0, 0, 65535, 1],
    ]
    meta.tables = {
        3: [[0, 0, 0, 1, 1, 0x14000001]],
        4: [[0, -1, 1, 0, 0x17000001]],
        6: [],
        10: [(0, 0x08000000, 0)] * 3,
        12: [], 13: [], 14: [],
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

    def hierarchy(self):
        m = self.meta
        base, middle = [0]*26, [0]*26
        base[6] = middle[6] = -1
        base[2], base[4], base[9], base[16] = 0, -1, 3, 1
        middle[2], middle[4] = 13, 0
        middle[14], middle[21] = 2, 1
        m.tables[17].append((1,))
        m.types.extend([base, middle])
        m.types[1][4] = 13
        m.methods[1][7] = 0x40
        m.methods.append([0, 2, 0, 0, 0, -1, 0x06000003, 0x540, 0, 0, 1])
        return m

    def test_unresolved_parent_slot_evidence(self):
        self.db.executemany('INSERT INTO inheritance VALUES(?,?,?)',
                            [(0, 88, None), (1, 88, None), (2, -1, None), (3, 11, 0)])
        self.db.executemany('INSERT INTO references_by_id VALUES(?,?,?,?,?)',
                            [(1, 0, 1, 0, 0), (2, 7, 2, 0, 0)])
        self.db.executemany('INSERT INTO dispatch VALUES(?,?,?,?,?)', [
            (0, 0, 'direct', 1, None), (0, 1, 'direct', 2, None),
            (0, 2, 'spec', None, 42), (0, 3, 'empty', None, None),
            (2, 0, 'direct', 2, None), (3, 0, 'direct', 2, None)])
        self.assertEqual(self.db.execute(
            'SELECT * FROM unresolved_parents ORDER BY owner').fetchall(),
            [(0, 88, 2), (1, 88, 2)])
        self.assertEqual(self.db.execute(
            'SELECT origin,target_owner,method_spec FROM parent_slot_evidence ORDER BY slot'
        ).fetchall(), [('local', 0, None), ('external', 7, None),
                       ('spec', None, 42), ('empty', None, None)])

    def test_spec_usage_separates_aliases_and_shared_owners(self):
        self.db.executemany('INSERT INTO inheritance VALUES(?,?,NULL)', [(0,88),(1,88),(2,99)])
        self.db.executemany("INSERT INTO dispatch VALUES(?,?,'spec',NULL,42)",
                            [(0,1),(0,2),(1,1),(2,1)])
        self.db.executemany('INSERT INTO references_by_id VALUES(?,?,?,?,?)',
                            [(5,7,1,0,0),(6,8,2,0,0)])
        self.db.executemany('INSERT INTO contracts VALUES(?,?,?)', [(0,5,1),(0,6,1)])
        self.assertEqual(self.db.execute(
            'SELECT * FROM parent_spec_usage ORDER BY parent_ref').fetchall(),
            [(88,42,3,2,2,1),(99,42,1,1,1,0)])
        self.assertEqual(self.db.execute(
            'SELECT * FROM parent_spec_contracts ORDER BY declaration').fetchall(),
            [(88,42,0,1,5),(88,42,0,1,6)])

    def test_indirect_abstract_base(self):
        stats = populate(self.db, self.hierarchy())
        self.assertEqual(stats['overrides_indirect'], 1)
        self.assertEqual(self.db.execute('SELECT * FROM override_edges').fetchall(),
                         [(1, 1, 0, 2, 2, 3, 1)])

    def test_nearest_base_only(self):
        m = self.hierarchy()
        m.tables[17][2] = (0x60000009,)
        m.types[3][9], m.types[3][16] = 4, 1
        m.methods.append([0, 3, 0, 0, 0, -1, 0x06000004, 0x40, 0, 0, 1])
        populate(self.db, m)
        self.assertEqual(self.db.execute('SELECT * FROM overrides').fetchall(), [(1, 4, 1)])

    def test_parent_dispatch_mismatch(self):
        m = self.hierarchy()
        m.tables[17][2] = (0x60000003,)
        with self.assertRaisesRegex(ValueError, 'Parent dispatch'):
            populate(self.db, m)

    def test_new_slot_does_not_override(self):
        m = self.hierarchy()
        m.methods[1][7] |= 0x100
        populate(self.db, m)
        self.assertFalse(self.db.execute('SELECT * FROM overrides').fetchall())

    def test_unresolved_ancestor(self):
        m = self.hierarchy()
        m.types[3][4] = 999
        self.assertEqual(populate(self.db, m)['overrides_unresolved'], 1)
        self.assertFalse(self.db.execute('SELECT * FROM overrides').fetchall())

        self.assertEqual(self.db.execute('SELECT * FROM unresolved_overrides').fetchall(),
                         [(1, 3, 999, 1)])

    def test_generic_override_candidates_are_not_resolutions(self):
        m = self.hierarchy()
        m.types[3][4] = 999
        # Multiple generic declarations can match. Reject final, static,
        # wrong-slot and wrong-return alternatives.
        for flags, slot, result in ((0x140, 0, 0), (0x140, 0, 0), (0x160, 0, 0),
                                    (0x150, 0, 0), (0x140, 1, 0), (0x140, 0, 11)):
            owner = len(m.types)
            typ = [0] * 26
            typ[2], typ[6], typ[9], typ[16] = 100 + owner, owner, len(m.methods), 1
            m.types.append(typ)
            m.methods.append([0, owner, result, 0, 0, -1, 0x06000001, flags, 0, slot, 1])
        # Otherwise matching declarations on sealed or wider classes are impossible.
        for flags, width in ((0x100, 1), (0, 2)):
            owner = len(m.types)
            typ = m.types[4].copy()
            typ[2], typ[7], typ[9], typ[21] = 100 + owner, flags, len(m.methods), width
            m.types.append(typ)
            m.methods.append([0, owner, 0, 0, 0, -1, 0x06000001, 0x140, 0, 0, 1])
        populate(self.db, m)
        self.assertEqual(self.db.execute(
            'SELECT * FROM override_candidates ORDER BY candidate_owner').fetchall(),
            [(1, 4, 4), (1, 5, 5)])
        self.assertFalse(self.db.execute('SELECT * FROM overrides').fetchall())

    def test_cycle(self):
        m = self.hierarchy()
        m.types[2][4] = 12
        with self.assertRaisesRegex(ValueError, 'Cyclic'):
            populate(self.db, m)

    def test_final_method(self):
        m = self.hierarchy()
        m.methods[3][7] = 0x160
        with self.assertRaisesRegex(ValueError, 'override'):
            populate(self.db, m)

    def generics(self):
        m = self.meta
        m.types[1][6], m.methods[1][5] = 0, 1
        m.tables[14] = [(1, 1, 0, 0), (1, 1, 1, 1)]
        m.tables[12] = [(0, 0, 0, 0, 0, 4), (1, 0, 0, 2, 0, 0)]
        m.tables[13] = [(11,), (999,)]
        return m

    def test_generic_constraints(self):
        counts = populate(self.db, self.generics())
        self.assertEqual(counts['generic_parameters'], 2)
        self.assertEqual(self.db.execute('SELECT * FROM generic_constraints ORDER BY position').fetchall(),
                         [(1, 0, 11, 0), (1, 1, 999, None)])

    def test_invalid_generic_records(self):
        for section, record, reason in [
            (14, (1, 1, 0, 1), 'owner'),
            (12, (1, 0, 0, 2, 1, 0), 'parameter'),
            (12, (1, 0, 0, 3, 0, 0), 'range'),
            (13, (-1,), 'constraint'),
        ]:
            m = self.generics()
            m.tables[section][1] = record
            with self.subTest(section=section), self.assertRaisesRegex(ValueError, reason):
                populate(self.db, m)
            self.db.rollback()

    def test_local_accessors_and_external_contract(self):
        stats = populate(self.db, self.meta)
        self.assertEqual(stats['verified_self_slots'], 1)
        self.assertEqual(self.db.execute('SELECT * FROM implementations').fetchall(),
                         [(1, 0, 1, 'direct', 1, None)])
        self.assertEqual(dict(self.db.execute('SELECT role, method_id FROM accessors')),
                         {'add': 1, 'remove': 2, 'raise': 2, 'set': 2})
        self.assertEqual(self.db.execute('SELECT slot FROM methods ORDER BY method_id').fetchall(),
                         [(0,), (None,)])

    def test_signature_difference_keeps_link(self):
        self.meta.methods[0][2] = 11
        self.meta.tables[10][0] = (0, 0x08000001, 999)
        stats = populate(self.db, self.meta)
        self.assertEqual(stats['interface_raw_different'], 1)
        self.assertEqual(self.db.execute(
            'SELECT position,declared_ref,target_ref FROM signature_differences ORDER BY position'
        ).fetchall(), [(-1, 11, 0), (0, 999, 0)])
        self.assertEqual(self.db.execute('SELECT count(*) FROM implementations').fetchone(), (1,))

        self.assertEqual(self.db.execute(
            'SELECT declared_type_id,target_type_id FROM signature_differences ORDER BY position'
        ).fetchall(), [(0, None), (None, None)])

    def test_mixed_static_indexer(self):
        m = self.indexer()
        m.methods[2][7] ^= 0x10
        with self.assertRaisesRegex(ValueError, 'Accessor static'):
            populate(self.db, m)

    def generic_pair(self):
        m = self.meta
        m.images = [(0, 0, 0, 2)]
        m.methods[0][3], m.methods[0][6] = 0x08000000, 0x06000003
        m.methods[0][5], m.methods[1][5] = 0, 1
        m.tables[14] = [(0, 1, 1, 0), (1, 1, 1, 1)]
        m.tables[12] = [(0, 0, 0, 1, 0, 4), (1, 0, 1, 1, 0, 4)]
        m.tables[13] = [(11,), (11,)]
        m.types[1][17] = m.types[1][19] = 0
        for key, ref in enumerate((30, 31)):
            m.methods[key][2] = ref
            m.tables[10][key] = (0, 0x08000000, ref)
        return m

    def test_generic_pattern_preserves_raw_refs(self):
        stats = populate(self.db, self.generic_pair())
        self.assertEqual(stats['difference_generic_pattern'], 2)
        self.assertEqual(self.db.execute('SELECT * FROM differing_relationships').fetchall(),
                         [('interface', 1, 0, 1, 2, 'generic_pattern')])
        self.assertEqual(self.db.execute(
            'SELECT DISTINCT declared_ref,target_ref,declared_type_id,target_type_id '
            'FROM signature_differences').fetchall(), [(30, 31, None, None)])

        self.assertEqual(self.db.execute(
            'SELECT parameter_count,positions,distinct_pairs FROM generic_reference_groups'
        ).fetchall(), [(1, 2, 1)])

    def test_distinct_generic_references_for_one_parameter(self):
        m = self.generic_pair()
        for key in (0, 1):
            m.methods[key][2] = 40 + key
        populate(self.db, m)
        self.assertEqual(self.db.execute(
            'SELECT declared_ref,target_ref,parameter_count,positions,distinct_pairs '
            'FROM generic_reference_groups ORDER BY declared_ref'
        ).fetchall(), [(30, 31, 1, 1, 2), (40, 41, 1, 1, 2)])

    def test_generic_pattern_requires_matching_profiles_and_private_refs(self):
        for case in ('flags', 'constraints', 'shared', 'split', 'merged', 'direct', 'nongeneric'):
            with self.subTest(case=case):
                m = self.generic_pair()
                if case == 'flags':
                    m.tables[12][1] = (1, 0, 1, 1, 0, 0)
                elif case == 'constraints':
                    m.tables[13][1] = (12,)
                elif case == 'shared':
                    m.methods.append([0, 2, 30, 0, -1, -1, 0, 0, 0, 65535, 0])
                elif case == 'split':
                    m.methods[1][2] = 32
                elif case == 'merged':
                    m.methods[0][2] = 32
                elif case == 'direct':
                    m.methods[0][2] = 11
                    m.tables[10][0] = (0, 0x08000000, 11)
                else:
                    m.methods[1][5] = -1
                self.assertEqual(populate(self.db, m)['difference_unclassified'], 2)
                self.db.rollback()

    def test_default_storage_is_not_a_declared_type(self):
        m = self.meta
        m.types[1][19] = 0
        m.tables[10][0] = (0, 0x08000000, 12)
        m.tables[10][1] = (0, 0x08000000, 13)
        m.tables[6] = [(1, 12, 0), (2, 90, -1)]
        stats = populate(self.db, m)
        self.assertEqual(stats['difference_default_storage'], 1)
        self.assertEqual(self.db.execute(
            'SELECT * FROM parameter_defaults ORDER BY parameter_id').fetchall(),
            [(1, 12, 1, 1), (2, 90, None, 0)])
        self.assertEqual(self.db.execute(
            'SELECT target_ref,target_type_id FROM signature_differences').fetchall(), [(13, None)])

    def test_default_cannot_bridge_byval_groups_or_match_return(self):
        m = self.meta
        m.methods[0][2], m.methods[1][2] = 13, 12
        m.tables[10][0] = (0, 0x08000000, 13)
        m.tables[10][1] = (0, 0x08000000, 11)
        m.tables[6] = [(0, 11, 0)]
        m.types[1][19] = 0
        self.assertEqual(populate(self.db, m)['difference_unclassified'], 2)
        self.assertFalse(self.db.execute('SELECT * FROM parameter_defaults').fetchall())

    def test_bad_parameter_defaults(self):
        for rows in ([(3, 11, 0)], [(-1, 11, 0)], [(1, -1, 0)], [(1, 11, -2)],
                     [(1, 11, 5)], [(1, 11, 0), (1, 11, 0)]):
            with self.subTest(rows=rows):
                self.meta.tables[6] = rows
                with self.assertRaisesRegex(ValueError, 'parameter default'):
                    populate(self.db, self.meta)
                self.db.rollback()

    def indexer(self):
        m = self.meta
        m.types[1][19] = 0
        m.tables[4][0][1] = 0
        m.methods[1][2] = 12
        m.methods[2][10] = 2
        m.tables[10].append((0, 0x08000003, 12))
        return m

    def test_indexer_value_last(self):
        self.assertEqual(populate(self.db, self.indexer())['paired_indexers'], 1)
        self.assertEqual(self.db.execute(
            'SELECT position,type_ref,type_id FROM signature_types WHERE method_id=2 ORDER BY position'
        ).fetchall(), [(-1, 0, None), (0, 0, None), (1, 12, 1)])

    def test_bad_indexer(self):
        m = self.indexer()
        for pos in (2, 3):
            old = m.tables[10][pos]
            m.tables[10][pos] = (0, 0x08000001, 999)
            with self.assertRaisesRegex(ValueError, 'Property accessor'):
                populate(self.db, m)
            self.db.rollback()
            m.tables[10][pos] = old

    def test_zero_parameters(self):
        m = self.meta
        m.types[1][19] = m.types[1][17] = 0
        m.methods[2][4], m.methods[2][10] = -1, 0
        m.methods[2][2] = 11
        self.assertEqual(populate(self.db, m)['directly_resolved_signatures'], 1)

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
            (m.tables[3][0], 1, 999, 'Event handler'),
            (m.methods[1], 4, -1, 'range'),
            (m.methods[1], 3, 0, 'signature token'),
            (m.tables[10], 1, (0, 0x08000001, -1), 'type reference'),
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
