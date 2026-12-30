"""Unit and snapshot tests for Pass 7 declaration recovery evidence."""
import csv
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from asset_index import DEST
from metadata_extract import EXCLUDED, Metadata
from recover_declarations import (
    _non_generic_owner,
    _norm_ident,
    closure_delegate_evidence,
    field_evidence,
    member_evidence,
)
from test_dmm import fixture


class HelperTests(unittest.TestCase):
    def test_norm_ident(self):
        self.assertEqual(_norm_ident('m_foo'), 'foo')
        self.assertEqual(_norm_ident('_foo'), 'foo')
        self.assertEqual(_norm_ident('m_foo_bar'), 'foobar')
        self.assertEqual(_norm_ident('__foo'), 'foo')
        self.assertEqual(_norm_ident('m__foo'), 'foo')
        self.assertEqual(_norm_ident('FooBar'), 'foobar')
        self.assertEqual(_norm_ident('___'), '')
        self.assertEqual(_norm_ident('m_'), '')
        self.assertEqual(_norm_ident(''), '')
        self.assertEqual(_norm_ident(None), '')

    def test_non_generic_owner_guards(self):
        meta = Metadata(fixture())
        meta.byval[900] = 5  # Base
        known = sorted(meta.byval)
        self.assertEqual(_non_generic_owner(meta, known, 901), (5, 'Base'))
        self.assertIsNone(_non_generic_owner(meta, [], 901))

        # Generic container index >= 0
        t5 = list(meta.types[5])
        t5[6] = 0
        meta.types[5] = tuple(t5)
        self.assertIsNone(_non_generic_owner(meta, known, 901))
        t5[6] = -1
        meta.types[5] = tuple(t5)

        # Backtick in type name
        meta.names[5] = 'Base`1'
        self.assertIsNone(_non_generic_owner(meta, known, 901))

        # Excluded type name
        meta.names[5] = 'AppGuard.Hidden'
        self.assertIsNone(_non_generic_owner(meta, known, 901))


class MemberEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.meta = Metadata(fixture())
        # Type 5 is Base, field 0 is on Base. Put field 0 at unresolved index 901 under byval 900 -> Int32 (0).
        self.meta.byval[900] = 0  # System.Int32
        self.known = sorted(self.meta.byval)
        name, _, token = self.meta.fields[0]
        self.meta.fields[0] = (name, 901, token)
        self.orig_string = self.meta.string

    def run_member(self, field_names, props=(), methods=(), type_idx=5):
        """Run member_evidence on type_idx with patched field names."""
        t = list(self.meta.types[type_idx])
        # Ensure we have len(field_names) fields starting at a fresh slice
        start = len(self.meta.fields)
        overrides = {}
        for k, (fn, idx) in enumerate(field_names):
            str_id = 90000 + k
            overrides[str_id] = fn
            self.meta.fields.append((str_id, idx, 0))
        t[8] = start
        t[18] = len(field_names)
        self.meta.types[type_idx] = tuple(t)
        evidence = {}
        from collections import defaultdict
        evidence = defaultdict(lambda: defaultdict(set))
        with patch.object(self.meta, 'string', side_effect=lambda s: overrides[s] if s in overrides else self.orig_string(s)):
            member_evidence(self.meta, evidence, sorted(self.meta.byval), type_idx, self.meta.types[type_idx], props, methods)
        return evidence

    def test_property_field_positive_and_guards(self):
        # Getter-only, setter-only, matching both
        for prop in (
            dict(name='Score', getter_type='System.Int32', setter_type=None),
            dict(name='Score', getter_type=None, setter_type='System.Int32'),
            dict(name='Score', getter_type='System.Int32', setter_type='System.Int32'),
        ):
            with self.subTest(prop=prop):
                ev = self.run_member([('m_score', 901)], props=[prop])
                self.assertEqual(ev[901], {'System.Int32': {'property field'}})

        # Disagreeing getter/setter rejected
        ev = self.run_member([('m_score', 901)], props=[
            dict(name='Score', getter_type='System.Int32', setter_type='System.Byte')
        ])
        self.assertNotIn(901, ev)

        # Excluded property name or excluded accessor type vetoes valid peer accessor
        for prop in (
            dict(name='GameGuardScore', getter_type='System.Int32', setter_type=None),
            dict(name='Score', getter_type='System.Int32', setter_type='AppGuard.Hidden'),
            dict(name='Score', getter_type='AppGuard.Hidden', setter_type='System.Int32'),
        ):
            with self.subTest(excluded=prop):
                ev = self.run_member([('m_score', 901)], props=[prop])
                self.assertNotIn(901, ev)

        # Ambiguous normalized field names rejected
        ev = self.run_member([('m_score', 901), ('_score', 902)], props=[
            dict(name='Score', getter_type='System.Int32', setter_type=None)
        ])
        self.assertNotIn(901, ev)
        self.assertNotIn(902, ev)

        # Compiler-generated field containing '<' skipped
        ev = self.run_member([('<Score>k__BackingField', 901)], props=[
            dict(name='Score', getter_type='System.Int32', setter_type=None)
        ])
        self.assertNotIn(901, ev)

        # Wrong byval owner rejected
        self.meta.byval[900] = 1  # System.Byte
        ev = self.run_member([('m_score', 901)], props=[
            dict(name='Score', getter_type='System.Int32', setter_type=None)
        ])
        self.assertNotIn(901, ev)

        # Generic owner rejected
        self.meta.byval[900] = 0
        t0 = list(self.meta.types[0])
        t0[6] = 1
        self.meta.types[0] = tuple(t0)
        ev = self.run_member([('m_score', 901)], props=[
            dict(name='Score', getter_type='System.Int32', setter_type=None)
        ])
        self.assertNotIn(901, ev)

    def test_ctor_and_method_param_field(self):
        ctor = dict(name='.ctor', return_type='System.Void',
                    params=[dict(name='hp', type_name='System.Int32')])
        method = dict(name='SetHp', return_type='System.Void',
                      params=[dict(name='hp', type_name='System.Int32')])
        ev = self.run_member([('_hp', 901)], methods=[ctor, method])
        self.assertEqual(ev[901], {'System.Int32': {'ctor param field', 'method param field'}})

        # Excluded method name, excluded param name, excluded param type, unresolved param type
        bad_methods = [
            dict(name='GameGuardInit', return_type='System.Void',
                 params=[dict(name='hp', type_name='System.Int32')]),
            dict(name='SetHp', return_type='System.Void',
                 params=[dict(name='AppGuard_hp', type_name='System.Int32')]),
            dict(name='SetHp', return_type='System.Void',
                 params=[dict(name='hp', type_name='AppGuard.Hidden')]),
            dict(name='SetHp', return_type='System.Void',
                 params=[dict(name='hp', type_name='Type#901')]),
        ]
        ev = self.run_member([('_hp', 901)], methods=bad_methods)
        self.assertNotIn(901, ev)

        # Ambiguous field names rejected
        ev = self.run_member([('_hp', 901), ('m_hp', 902)], methods=[ctor])
        self.assertNotIn(901, ev)

    def test_getter_field(self):
        for mname in ('GetLevel', 'get_Level'):
            with self.subTest(mname=mname):
                m = dict(name=mname, return_type='System.Int32', params=[])
                ev = self.run_member([('m_level', 901)], methods=[m])
                self.assertEqual(ev[901], {'System.Int32': {'getter field'}})

        # Non-zero args, void return, empty stem, non-Get prefix, excluded method name
        bad = [
            dict(name='GetLevel', return_type='System.Int32', params=[dict(name='idx', type_name='System.Int32')]),
            dict(name='GetLevel', return_type='System.Void', params=[]),
            dict(name='Get', return_type='System.Int32', params=[]),
            dict(name='get_', return_type='System.Int32', params=[]),
            dict(name='FetchLevel', return_type='System.Int32', params=[]),
            dict(name='GetAppGuardLevel', return_type='System.Int32', params=[]),
        ]
        ev = self.run_member([('m_level', 901)], methods=bad)
        self.assertNotIn(901, ev)

        # Ambiguous field names rejected
        ev = self.run_member([('m_level', 901), ('_level', 902)], methods=[
            dict(name='GetLevel', return_type='System.Int32', params=[])
        ])
        self.assertNotIn(901, ev)

    def test_self_field(self):
        # Type 5 is Base. Give it byval 900 -> 5 and a self-typed property getter
        # with a distinct name so 'self field' is isolated from 'property field'.
        self.meta.byval[900] = 5
        self_prop = [dict(name='Singleton', getter_type='Base', setter_type=None)]
        for fn in ('instance', 'Instance', 'm_instance', 's_Instance', '_current', 's_Default', '_empty'):
            with self.subTest(fn=fn):
                ev = self.run_member([(fn, 901)], props=self_prop, type_idx=5)
                self.assertEqual(ev[901], {'Base': {'self field'}})

        # Non-matching field names or compiler-generated field
        for fn in ('otherInstance', 'x_instance', '<Instance>k__BackingField'):
            with self.subTest(bad_fn=fn):
                ev = self.run_member([(fn, 901)], props=self_prop, type_idx=5)
                self.assertNotIn(901, ev)

        # Without self-typed property getter -> rejected
        ev = self.run_member([('s_instance', 901)], props=[
            dict(name='Other', getter_type='System.Int32', setter_type=None)
        ], type_idx=5)
        self.assertNotIn(901, ev)

        # Generic type -> rejected
        self.meta.names[5] = 'Base`1'
        ev = self.run_member([('s_instance', 901)], props=[
            dict(name='Instance', getter_type='Base`1', setter_type=None)
        ], type_idx=5)
        self.assertNotIn(901, ev)
        self.meta.names[5] = 'Base'

        # Wrong byval owner -> rejected
        self.meta.byval[900] = 6
        ev = self.run_member([('s_instance', 901)], props=self_prop, type_idx=5)
        self.assertNotIn(901, ev)


class ClosureDelegateTests(unittest.TestCase):
    def setUp(self):
        self.meta = Metadata(fixture())
        # Type 4 -> System.MulticastDelegate (we repurpose type 1 as System.MulticastDelegate,
        # type 5 as MyDelegate inheriting from type 1, type 6 as Outer+<>c).
        self.meta.names[1] = 'System.MulticastDelegate'
        self.meta.names[5] = 'MyDelegate'
        t5 = list(self.meta.types[5])
        t5[4] = self.meta.types[1][2]  # parent = System.MulticastDelegate byval index
        t5[6] = -1
        self.meta.types[5] = tuple(t5)

        self.meta.names[6] = 'Outer+<>c'
        t6 = list(self.meta.types[6])
        t6[6] = -1
        self.meta.types[6] = tuple(t6)

        self.meta.byval[900] = 5  # byval owner of 901 is MyDelegate
        self.orig_string = self.meta.string
        self.orig_members = self.meta.members

    def run_closure(self, delegate_methods, closure_methods, closure_fields):
        t6 = list(self.meta.types[6])
        start = len(self.meta.fields)
        overrides = {}
        for k, (fn, idx) in enumerate(closure_fields):
            str_id = 95000 + k
            overrides[str_id] = fn
            self.meta.fields.append((str_id, idx, 0))
        t6[8] = start
        t6[18] = len(closure_fields)
        self.meta.types[6] = tuple(t6)

        def fake_members(idx):
            if idx == 5:
                return [], [], delegate_methods
            if idx == 6:
                return [], [], closure_methods
            return self.orig_members(idx)

        from collections import defaultdict
        evidence = defaultdict(lambda: defaultdict(set))
        with patch.object(self.meta, 'members', side_effect=fake_members), \
                patch.object(self.meta, 'string', side_effect=lambda s: overrides[s] if s in overrides else self.orig_string(s)):
            closure_delegate_evidence(self.meta, evidence, sorted(self.meta.byval))
        return evidence

    def test_closure_delegate_match_and_mismatch(self):
        inv = [dict(name='Invoke', return_type='System.Int32',
                    params=[dict(name='x', type_name='System.String')])]
        lam = [dict(name='<Foo>b__1_0', return_type='System.Int32',
                    params=[dict(name='a', type_name='System.String')])]
        ev = self.run_closure(inv, lam, [('<>9__1_0', 901)])
        self.assertEqual(ev[901], {'MyDelegate': {'closure delegate'}})

        # Signature mismatch (return type, param type, arity)
        for bad_lam in (
            [dict(name='<Foo>b__1_0', return_type='System.Void',
                  params=[dict(name='a', type_name='System.String')])],
            [dict(name='<Foo>b__1_0', return_type='System.Int32',
                  params=[dict(name='a', type_name='System.Int32')])],
            [dict(name='<Foo>b__1_0', return_type='System.Int32', params=[])],
        ):
            with self.subTest(bad_lam=bad_lam):
                ev = self.run_closure(inv, bad_lam, [('<>9__1_0', 901)])
                self.assertNotIn(901, ev)

    def test_closure_delegate_duplicate_suffix_rejected(self):
        inv = [dict(name='Invoke', return_type='System.Int32', params=[])]
        # Two valid lambdas with same suffix 1_0 -> collision, rejected
        dup_valid = [
            dict(name='<Foo>b__1_0', return_type='System.Int32', params=[]),
            dict(name='<Bar>b__1_0', return_type='System.Int32', params=[]),
        ]
        self.assertNotIn(901, self.run_closure(inv, dup_valid, [('<>9__1_0', 901)]))

        # One excluded + one valid with same suffix 1_0 -> collision, rejected
        dup_mixed = [
            dict(name='<Foo>b__1_0', return_type='AppGuard.Hidden', params=[]),
            dict(name='<Bar>b__1_0', return_type='System.Int32', params=[]),
        ]
        self.assertNotIn(901, self.run_closure(inv, dup_mixed, [('<>9__1_0', 901)]))

    def test_closure_delegate_generic_and_excluded_guards(self):
        inv = [dict(name='Invoke', return_type='System.Int32', params=[])]
        lam = [dict(name='<Foo>b__1_0', return_type='System.Int32', params=[])]

        # Generic delegate rejected
        self.meta.names[5] = 'MyDelegate`1'
        self.assertNotIn(901, self.run_closure(inv, lam, [('<>9__1_0', 901)]))
        self.meta.names[5] = 'MyDelegate'

        # Generic <>c rejected
        self.meta.names[6] = 'Outer`1+<>c'
        self.assertNotIn(901, self.run_closure(inv, lam, [('<>9__1_0', 901)]))
        self.meta.names[6] = 'Outer+<>c'

        # Excluded delegate rejected
        self.meta.names[5] = 'AppGuard.MyDelegate'
        self.assertNotIn(901, self.run_closure(inv, lam, [('<>9__1_0', 901)]))
        self.meta.names[5] = 'MyDelegate'

        # Excluded return type in Invoke/lambda rejected
        bad_inv = [dict(name='Invoke', return_type='AppGuard.Hidden', params=[])]
        bad_lam = [dict(name='<Foo>b__1_0', return_type='AppGuard.Hidden', params=[])]
        self.assertNotIn(901, self.run_closure(bad_inv, bad_lam, [('<>9__1_0', 901)]))

    def test_closure_delegate_ascii_digits_only(self):
        inv = [dict(name='Invoke', return_type='System.Int32', params=[])]
        # Non-ASCII digits in lambda suffix and field suffix must not match
        lam_non_ascii = [dict(name='<Foo>b__1_\u0660', return_type='System.Int32', params=[])]
        self.assertNotIn(901, self.run_closure(inv, lam_non_ascii, [('<>9__1_\u0660', 901)]))

        lam_ascii = [dict(name='<Foo>b__1_0', return_type='System.Int32', params=[])]
        self.assertNotIn(901, self.run_closure(inv, lam_ascii, [('<>9__1_0\u0661', 901)]))


class InstalledSnapshotTests(unittest.TestCase):
    @unittest.skipUnless((DEST / 'declarations.json').exists(), 'Installed snapshot not present')
    def test_pass7_snapshot_invariants(self):
        stats = json.loads((DEST / 'declarations.json').read_text(encoding='utf-8'))
        self.assertEqual(stats['ambiguous_indices'], 0)
        self.assertGreaterEqual(stats['inferred_indices'], 6800)
        self.assertGreaterEqual(stats['named_fields'], 38000)
        self.assertGreaterEqual(stats['fully_named_signatures'], 65365)

        csv_text = (DEST / 'field_evidence.csv').read_text(encoding='utf-8-sig')
        decl_text = (DEST / 'declarations.txt').read_text(encoding='utf-8')
        self.assertIsNone(EXCLUDED.search(csv_text))
        self.assertIsNone(EXCLUDED.search(decl_text))

        sources = set()
        with (DEST / 'field_evidence.csv').open(encoding='utf-8-sig', newline='') as f:
            for row in csv.DictReader(f):
                for s in row['source'].split(', '):
                    sources.add(s)
        for expected in (
            'property field', 'ctor param field', 'method param field',
            'getter field', 'self field', 'closure delegate',
        ):
            self.assertIn(expected, sources)


if __name__ == '__main__':
    unittest.main()
