"""Synthetic checks for the offline recovery tools."""
import csv
import json
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from UnityPy.helpers.TypeTreeNode import TypeTreeNode

from asset_index import layout
from metadata_extract import EXCLUDED, Metadata
from recover_declarations import export, field_evidence, unique_types
from recover_models import describe, identifier, payload
from recover_scenes import connections
from recovery_progress import callback_map, collect, default_counts
from snapshot import sha
from test_dmm import fixture


def node(kind, name, *children, flags=0):
    return SimpleNamespace(m_Type=kind, m_Name=name, m_Children=children, m_MetaFlag=flags)


class DeclarationTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE scripts(class,assembly,hash);
            CREATE TABLE layouts(hash,nodes);
            INSERT INTO scripts VALUES('Child','Assembly-CSharp',1);
        """)
        self.meta = Metadata(fixture())
        # Leave room for field and parameter variants after a byval definition.
        self.meta.byval[900] = 0  # System.Int32
        name, _, token = self.meta.fields[0]
        self.meta.fields[0] = name, 901, token

    def layout_evidence(self, kind, *children, name='inherited', **attributes):
        nodes = [dict(m_Level=1, m_Type=kind, m_Name=name, **attributes)]
        nodes.extend(dict(m_Level=2, m_Type=c, m_Name='inherited') for c in children)
        return self.tree_evidence(nodes)

    def tree_evidence(self, nodes):
        self.db.execute('DELETE FROM layouts')
        self.db.execute('INSERT INTO layouts VALUES(1,?)', (json.dumps(nodes),))
        return field_evidence(self.meta, self.db)

    def test_non_game_enum_and_property(self):
        self.meta.game = [5]
        for i in (6, 7):
            self.meta.image[i] = 'Core.dll'
        evidence = field_evidence(self.meta, self.db)
        self.assertEqual(evidence[100], {'System.Int32': {'enum'}})
        self.assertEqual(evidence[107], {'EInt32': {'enum'}})
        self.assertEqual(evidence[999], {'System.Int32': {'auto-property'}})
        self.meta.params[1] = (*self.meta.params[1][:2], 101)
        self.assertNotIn(999, unique_types(field_evidence(self.meta, self.db)))

    def compiler_field(self, name, enclosing):
        t = list(self.meta.types[5])
        t[3] = enclosing
        self.meta.types[5] = tuple(t)
        original = self.meta.string
        field = self.meta.fields[0][0]
        with patch.object(self.meta, 'string', side_effect=lambda i: name if i == field else original(i)):
            return field_evidence(self.meta, self.db)

    def test_closure_requires_exact_enclosing_byval(self):
        self.meta.byval[900] = 6
        self.assertEqual(self.compiler_field('<>4__this', 900)[901], {'Child': {'closure this'}})
        # Same name and owner, but a different byval index.
        self.assertNotIn(901, self.compiler_field('<>4__this', 106))
        self.assertNotIn(901, self.compiler_field('<>4__this', -1))
        self.meta.names[6] = 'GameGuard.Hidden'
        self.assertNotIn(901, self.compiler_field('<>4__this', 900))

    def test_closure_cache_requires_non_generic_self(self):
        self.meta.byval[900] = 5
        for kind in ('<>c', 'Outer+<>c'):
            self.meta.names[5] = kind
            self.assertEqual(self.compiler_field('<>9', 106)[901], {kind: {'closure cache'}})
        for kind in ('Outer+<>c`1', 'Outer`1+<>c', 'Outer+Other<>c', 'Type#5+<>c'):
            self.meta.names[5] = kind
            self.assertNotIn(901, self.compiler_field('<>9', 106))
        self.meta.names[5] = 'Outer+<>c'
        self.assertNotIn(901, self.compiler_field('<>9__1_0', 106))
        self.meta.names[6] = self.meta.names[5]
        self.meta.byval[900] = 6
        self.assertNotIn(901, self.compiler_field('<>9', 106))

    def display_owner(self, enclosing=102):
        self.meta.byval[900] = 6
        self.meta.names[6] = 'Outer+<>c__DisplayClass12_3'
        t = self.meta.types[6]
        self.meta.types[6] = (*t[:3], enclosing, *t[4:])

    def test_closure_display_requires_exact_enclosing_type(self):
        self.display_owner()
        for name in ('<>8__1', 'CS$<>8__locals23'):
            self.assertEqual(self.compiler_field(name, 102)[901],
                             {self.meta.names[6]: {'closure display'}})
            self.assertNotIn(901, self.compiler_field(name, 103))
            self.assertNotIn(901, self.compiler_field(name, -1))
        self.display_owner(-1)
        self.assertNotIn(901, self.compiler_field('<>8__1', -1))

    def test_closure_display_rejects_wrong_owner_generics_and_near_matches(self):
        self.display_owner()
        for name in ('<>8__', 'CS$<>8__locals1x', 'other<>8__1'):
            self.assertNotIn(901, self.compiler_field(name, 102))
        self.meta.byval[900] = 5
        self.assertNotIn(901, self.compiler_field('<>8__1', 102))
        self.meta.byval[900] = 6
        for kind in ('Outer+<>c__DisplayClass`1', 'Outer+<>c__DisplayClass12_3`1',
                     'Outer`1+<>c__DisplayClass12_3', 'Outer+<>c__DisplayClass12'):
            self.meta.names[6] = kind
            self.assertNotIn(901, self.compiler_field('<>8__1', 102))

    def test_excluded_closures_do_not_vote_or_leak(self):
        self.display_owner()
        self.meta.names[6] = 'AppGuard.Hidden+<>c__DisplayClass12_3'
        evidence = self.compiler_field('CS$<>8__locals1', 102)
        self.assertNotIn(901, evidence)
        with tempfile.TemporaryDirectory() as directory, patch('recover_declarations.DEST', Path(directory)):
            export(self.meta, evidence)
            for filename in ('field_evidence.csv', 'declarations.txt'):
                self.assertNotRegex((Path(directory) / filename).read_text(encoding='utf-8-sig'), EXCLUDED)
            self.assertIn('Type#901 inherited;', (Path(directory) / 'declarations.txt').read_text())
        self.meta.names[5] = 'GameGuard.Hidden+<>c'
        self.meta.byval[900] = 5
        self.assertNotIn(901, self.compiler_field('<>9', 102))

    def builder_votes(self, methods=('MoveNext', 'SetStateMachine')):
        members = self.meta.members
        machine = ([], [], [dict(name=name) for name in methods])
        with patch.object(self.meta, 'members', side_effect=lambda i: machine if i == 5 else members(i)):
            return self.compiler_field('<>t__builder', 106)

    def test_async_builder_requires_concrete_owner_and_matching_return(self):
        self.meta.names[5] = 'Child+<get_Value>d__3'
        self.meta.byval[900] = 1
        for kind, result in (
            ('System.Runtime.CompilerServices.AsyncVoidMethodBuilder', 'System.Void'),
            ('System.Runtime.CompilerServices.AsyncTaskMethodBuilder', 'System.Threading.Tasks.Task'),
            ('Cysharp.Threading.Tasks.CompilerServices.AsyncUniTaskVoidMethodBuilder',
             'Cysharp.Threading.Tasks.UniTaskVoid'),
        ):
            with self.subTest(kind=kind):
                self.meta.names[1], self.meta.names[0] = kind, result
                self.assertEqual(self.builder_votes()[901], {kind: {'async builder'}})
                self.assertNotIn(901, self.builder_votes(('MoveNext',)))
                self.meta.names[1] = kind + '`1'
                self.assertNotIn(901, self.builder_votes())
                self.meta.names[1] = kind
                self.meta.names[0] = result + '`1'
                self.assertNotIn(901, self.builder_votes())

    def test_async_builder_rejects_ambiguous_overloads_and_non_machines(self):
        self.meta.byval[900] = 1
        self.meta.names[1] = 'System.Runtime.CompilerServices.AsyncTaskMethodBuilder'
        self.meta.names[0] = 'System.Threading.Tasks.Task'
        for kind in ('Child', 'Child+<get_Value>d__3`1', 'Child+<Other>d__1'):
            self.meta.names[5] = kind
            self.assertNotIn(901, self.builder_votes())
        self.meta.names[5] = 'Child+<get_Value>d__3'
        getter, setter = self.meta.methods
        self.meta.methods[1] = (getter[0], *setter[1:])
        self.assertNotIn(901, self.builder_votes())

    def test_compiler_regexes_reject_non_ascii_digits(self):
        self.display_owner()
        for name in ('<>8__\u0661', 'CS$<>8__locals\u0661'):
            self.assertNotIn(901, self.compiler_field(name, 102))
        self.meta.names[6] = 'Outer+<>c__DisplayClass\u0661_\u0661'
        self.assertNotIn(901, self.compiler_field('<>8__1', 102))
        self.meta.byval[900] = 1
        self.meta.names[1] = 'System.Runtime.CompilerServices.AsyncTaskMethodBuilder'
        self.meta.names[0] = 'System.Threading.Tasks.Task'
        self.meta.names[5] = 'Child+<get_Value>d__\u0661'
        self.assertNotIn(901, self.builder_votes())

    def test_state_machine_requires_int32_group(self):
        self.assertEqual(self.compiler_field('<>1__state', -1)[901],
                         {'System.Int32': {'state machine state'}})
        self.meta.byval[900] = 1
        self.assertNotIn(901, self.compiler_field('<>1__state', -1))

    def event_votes(self, event_type=902, remove_type=100):
        t = list(self.meta.types[6])
        t[10], t[17], t[19] = 1, 0, 1
        self.meta.types[6] = tuple(t)
        field, _, token = self.meta.fields[1]
        self.meta.fields[1] = field, 901, token
        # Two local accessors. The add method has a decoy first parameter.
        add = list(self.meta.methods[0])
        add[4], add[10] = 0, 2
        self.meta.methods[0] = tuple(add)
        self.meta.params.append((*self.meta.params[1][:2], remove_type))
        remove = list(self.meta.methods[1])
        remove[4] = len(self.meta.params) - 1
        self.meta.methods[1] = tuple(remove)
        events = [(field, 101, -1, -1, -1, 0), (field, event_type, 0, 1, -1, 0)]
        records = self.meta.records

        def read(section, fmt):
            if section == 3:
                self.assertEqual(fmt, '<iiiiii')
                return events
            return records(section, fmt)

        with patch.object(self.meta, 'records', side_effect=read):
            return field_evidence(self.meta, self.db)

    def test_event_backing_and_unresolved_accessor(self):
        evidence = self.event_votes()
        self.assertEqual(evidence[901], {'System.Int32': {'event backing'}})
        self.assertEqual(evidence[902], {'System.Int32': {'event accessor'}})
        evidence = self.event_votes(event_type=100, remove_type=950)
        self.assertEqual(evidence[901], {'System.Int32': {'event backing'}})
        self.assertNotIn('event accessor', evidence[100]['System.Int32'])

    def test_events_reject_disagreement_and_wrong_byval(self):
        for evidence in (self.event_votes(remove_type=101), self.event_votes(event_type=101)):
            self.assertNotIn(901, evidence)
            self.assertNotIn(902, evidence)
        self.meta.byval[900] = 1
        evidence = self.event_votes()
        self.assertNotIn(901, evidence)
        self.assertNotIn(902, evidence)

    def test_event_excluded_type_vetoes_valid_accessor_parameter(self):
        self.meta.names[1] = 'AppGuard.Hidden'
        for kwargs in (dict(event_type=101, remove_type=100), dict(event_type=902, remove_type=101)):
            with self.subTest(**kwargs):
                evidence = self.event_votes(**kwargs)
                self.assertNotIn(901, evidence)
                self.assertNotIn(902, evidence)

    def test_nested_layout_rejects_shadowed_fields_and_array_metadata(self):
        original = self.meta.string
        base, child = (f[0] for f in self.meta.fields[:2])
        with patch.object(self.meta, 'string', side_effect=lambda i: 'inherited' if i == child else original(i)):
            self.assertNotIn(901, self.layout_evidence('Child', 'int', name='outer'))
        for name in ('Array', 'size', 'data'):
            nodes = [dict(m_Level=1, m_Type='Child', m_Name='outer'),
                     dict(m_Level=2, m_Type='int', m_Name=name)]
            with patch.object(self.meta, 'string', side_effect=lambda i: name if i == base else original(i)):
                self.assertNotIn(901, self.tree_evidence(nodes))

    def test_nested_layout_in_array_with_unmatched_root_and_siblings(self):
        self.db.execute('DELETE FROM scripts')
        nodes = [dict(m_Level=level, m_Type=kind, m_Name=name) for level, kind, name in [
            (0, 'Root', 'Base'), (1, 'vector', 'list'), (2, 'Array', 'Array'),
            (3, 'int', 'size'), (3, 'Child', 'data'), (4, 'int', 'inherited'),
            (3, 'Unknown', 'other'), (4, 'float', 'inherited')]]
        self.assertEqual(self.tree_evidence(nodes)[901], {'System.Int32': {'nested layout'}})
        self.meta.types.append(self.meta.types[6][:16] + (0, 0, 0) + self.meta.types[6][19:])
        self.meta.names.append('Other.Child')
        self.meta.image[len(self.meta.types)-1] = 'Core.dll'
        self.assertNotIn(901, self.tree_evidence(nodes))

    def test_nested_layout_shares_serialization_guards(self):
        for kind in ('UInt8', 'Array', 'vector', 'Base', 'PPtr<$Base>'):
            with self.subTest(kind=kind):
                self.assertNotIn(901, self.layout_evidence('Child', kind, name='outer'))
        self.meta.byval[900] = 5
        for kind in ('Base', 'PPtr<$Base>'):
            self.assertEqual(self.layout_evidence('Child', kind, name='outer')[901],
                             {'Base': {'nested layout'}})
        nodes = [dict(m_Level=1, m_Type='Child', m_Name='outer'),
                 dict(m_Level=2, m_Type='Base', m_Name='inherited'),
                 dict(m_Level=3, m_Type='Array', m_Name='Array')]
        self.assertNotIn(901, self.tree_evidence(nodes))
        self.meta.byval[900] = 7
        self.assertNotIn(901, self.layout_evidence('Child', 'int', name='outer'))

    def test_byval_conflict_and_excluded_byval_veto(self):
        self.meta.byval[901] = 1
        evidence = self.layout_evidence('int')
        self.assertEqual(evidence[901]['System.Byte'], {'byval'})
        self.assertNotIn(901, unique_types(evidence))
        self.meta.names[1] = 'AppGuard.Hidden'
        self.assertNotIn(901, self.layout_evidence('int'))

    def test_excluded_types_never_reach_evidence_or_declarations(self):
        self.meta.names[0] = 'App.Fuji.Dmm.Hidden'
        with patch.object(self.meta, 'records', side_effect=lambda s, _: [(0, 900, 0)] if s == 7 else []):
            evidence = self.layout_evidence('PPtr<$Int32>')
        for index in (100, 901, 999):
            self.assertNotIn(index, evidence)
        evidence[999] = {'System.Byte': {'test'}, self.meta.names[0]: {'test'}}
        with tempfile.TemporaryDirectory() as directory, patch('recover_declarations.DEST', Path(directory)):
            export(self.meta, evidence)
            for filename in ('field_evidence.csv', 'declarations.txt'):
                self.assertNotRegex((Path(directory) / filename).read_text(encoding='utf-8-sig'), EXCLUDED)
            declarations = (Path(directory) / 'declarations.txt').read_text()
            self.assertIn('Type#100 get_Value();', declarations)
            self.assertIn('Type#999 <Value>k__BackingField;', declarations)
        evidence = self.event_votes()
        self.assertNotIn(901, evidence)
        self.assertNotIn(902, evidence)

    def test_serialized_primitives_and_structs(self):
        for kind, expected in [('int', 'System.Int32'), ('unsigned int', 'System.UInt32'),
                               ('UInt64', 'System.UInt64'), ('float', 'System.Single'),
                               ('Vector3f', 'UnityEngine.Vector3'), ('ColorRGBA', 'UnityEngine.Color'),
                               ('UnityEvent', 'UnityEngine.Events.UnityEvent')]:
            with self.subTest(kind=kind):
                self.assertEqual(unique_types(self.layout_evidence(kind, 'double'))[901], expected)
        self.assertEqual(unique_types(self.layout_evidence('string', 'Array'))[901], 'System.String')
        self.assertEqual(unique_types(self.layout_evidence('ColorRGBA', m_ByteSize=4))[901],
                         'UnityEngine.Color32')

    def test_uint8_needs_independent_evidence(self):
        self.meta.byval[900] = 1  # System.Byte
        self.assertNotIn(901, self.layout_evidence('UInt8'))
        with patch.object(self.meta, 'records', side_effect=lambda s, _: [(0, 900, 0)] if s == 7 else []):
            self.assertEqual(self.layout_evidence('UInt8')[901], {'System.Byte': {'default type'}})

    def test_vector_and_named_array_are_not_element_types(self):
        self.meta.byval[900] = 5  # Base
        for kind in ('vector', 'Base', 'int', 'PPtr<$Base>'):
            with self.subTest(kind=kind):
                self.assertNotIn(901, self.layout_evidence(kind, 'Array'))
        self.assertNotIn(901, self.layout_evidence('vector'))

    def test_named_type_requires_unique_consistent_definition(self):
        self.assertNotIn(901, self.layout_evidence('Base'))
        self.meta.byval[900] = 5
        self.assertEqual(unique_types(self.layout_evidence('Base'))[901], 'Base')
        self.assertEqual(unique_types(self.layout_evidence('PPtr<$Base>'))[901], 'Base')
        self.meta.types.append(self.meta.types[5])
        self.meta.names.append('Other.Base')
        self.meta.image[len(self.meta.types)-1] = 'Core.dll'
        self.assertNotIn(901, self.layout_evidence('Base'))

    def test_default_records_must_agree_and_match_byval(self):
        defaults = [(0, 900, 0), (0, 900, 2)]
        with patch.object(self.meta, 'records', side_effect=lambda s, _: defaults if s == 7 else []):
            self.assertEqual(unique_types(field_evidence(self.meta, self.db))[901], 'System.Int32')
            defaults.append((0, 101, 4))
            conflicts = field_evidence(self.meta, self.db)
            self.assertEqual(set(conflicts[901]), {'System.Int32', 'System.Byte'})
            self.assertNotIn(901, unique_types(conflicts))
            defaults[:] = [(0, 101, 4)]
            self.assertNotIn(901, field_evidence(self.meta, self.db))

    def test_enum_storage_is_not_the_declared_type(self):
        self.meta.byval[900] = 7  # EInt32
        with patch.object(self.meta, 'records', side_effect=lambda s, _: [(0, 100, 0)] if s == 7 else []):
            evidence = self.layout_evidence('int')
        self.assertNotIn(901, evidence)
        self.assertEqual(unique_types(evidence)[107], 'EInt32')

    def test_unknown_default_conflicts_with_known_and_serialized_type(self):
        defaults = [(0, 900, 0), (0, 950, 4)]
        with patch.object(self.meta, 'records', side_effect=lambda s, _: defaults if s == 7 else []):
            evidence = self.layout_evidence('int')
        self.assertEqual(evidence[901], {'System.Int32': {'default type', 'serialized type'},
                                         'Type#950': {'default type'}})
        self.assertNotIn(901, unique_types(evidence))

    def test_conflicting_sources_are_exported_as_rejected(self):
        evidence = self.layout_evidence('float', name='<Value>k__BackingField')
        self.assertNotIn(999, unique_types(evidence))
        with tempfile.TemporaryDirectory() as directory, patch('recover_declarations.DEST', Path(directory)):
            export(self.meta, evidence)
            with (Path(directory) / 'field_evidence.csv').open(encoding='utf-8-sig') as stream:
                rows = [r for r in csv.DictReader(stream) if r['index'] == '999']
            self.assertEqual({r['candidate'] for r in rows}, {'System.Int32', 'System.Single'})
            self.assertTrue(all(r['accepted'] == 'False' for r in rows))
            self.assertIn('Type#999 <Value>', (Path(directory) / 'declarations.txt').read_text())
            stats = json.loads((Path(directory) / 'declarations.json').read_text())
            self.assertIsNone(stats['metadata'])
            self.assertIsNone(stats['catalog'])

    def test_parameter_defaults_and_inferred_signatures(self):
        getter, setter = self.meta.methods
        self.meta.methods[0] = (*getter[:2], 902, *getter[3:])
        self.meta.methods[1] = (*setter[:2], 100, *setter[3:])
        self.meta.params[1] = (*self.meta.params[1][:2], 902)
        with patch.object(self.meta, 'records', side_effect=lambda s, _: [(1, 900, 0)] if s == 6 else []):
            evidence = field_evidence(self.meta, self.db)
        self.assertEqual(evidence[902]['System.Int32'], {'parameter default'})
        with tempfile.TemporaryDirectory() as directory, patch('recover_declarations.DEST', Path(directory)):
            export(self.meta, evidence, metadata='sample', catalog='catalog')
            declarations = (Path(directory) / 'declarations.txt').read_text()
            stats = json.loads((Path(directory) / 'declarations.json').read_text())
            self.assertEqual(stats['metadata'], 'sample')
            self.assertEqual(stats['catalog'], 'catalog')
            self.assertEqual(stats['declarations_sha256'], sha((Path(directory) / 'declarations.txt').read_bytes()))
        self.assertIn('~System.Int32 get_Value();', declarations)
        self.assertIn('System.Int32 set_Value(~System.Int32 value);', declarations)
        self.assertEqual(stats['direct_named_signatures'], 0)
        self.assertEqual(stats['fully_named_signatures'], 2)

    def test_signature_counts_only_named_types(self):
        methods = [dict(name='Type#InName', return_type='System.Int32', params=[]),
                   dict(name='Missing', return_type=None, params=[]),
                   dict(name='Empty', return_type='System.Void', params=[dict(name='x', type_name='')])]
        self.meta.game = [6]
        with tempfile.TemporaryDirectory() as directory, patch('recover_declarations.DEST', Path(directory)), \
                patch.object(self.meta, 'members', return_value=([], [], methods)):
            export(self.meta, {})
            stats = json.loads((Path(directory) / 'declarations.json').read_text())
        self.assertEqual(stats['direct_named_signatures'], 1)
        self.assertEqual(stats['fully_named_signatures'], 1)


class ProgressTests(unittest.TestCase):
    def test_stale_declaration_digests(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'csharp').mkdir()
            (base / 'csharp/Recovery.dll').write_bytes(b'model')
            (base / 'csharp/verified.json').write_text(json.dumps(
                dict(metadata='metadata', dll_sha256=sha(b'model'))))
            (base / 'code.json').write_text(json.dumps(
                dict(dmm_metadata_sha256='metadata', dmm_catalog='catalog', methods=2, fields=1)))
            (base / 'declarations.txt').write_bytes(b'declarations')
            decl = dict(metadata='metadata', catalog='catalog', methods=2, fields=1,
                        declarations_sha256=sha(b'declarations'))
            with patch('recovery_progress.DEST', base), patch('recovery_progress.OUT', base):
                for key in ('metadata', 'catalog', 'declarations_sha256'):
                    (base / 'declarations.json').write_text(json.dumps({**decl, key: 'stale'}))
                    with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'metadata mismatch'):
                        collect()

    def test_stale_ui_trace_and_prefab_summaries(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / 'csharp').mkdir()
            (base / 'csharp/Recovery.dll').write_bytes(b'model')
            (base / 'csharp/verified.json').write_text(json.dumps(
                dict(metadata='metadata', dll_sha256=sha(b'model'),
                     checked=264, classes=1, enums=1, rows=1444743, bytes=1)))
            (base / 'code.json').write_text(json.dumps(
                dict(version='4.6.4', dmm_metadata_sha256='metadata', dmm_catalog='catalog',
                     methods=2, fields=1, dmm_behaviours=0, scenes=0)))
            (base / 'declarations.txt').write_bytes(b'declarations')
            (base / 'declarations.json').write_text(json.dumps(
                dict(metadata='metadata', catalog='catalog', methods=2, fields=1,
                     declarations_sha256=sha(b'declarations'))))
            assets_db = sqlite3.connect(base / 'assets.sqlite3')
            try:
                assets_db.executescript("""
                    CREATE TABLE source(catalog); INSERT INTO source VALUES('catalog');
                    CREATE TABLE bundles(bundle, objects);
                    CREATE TABLE textures(id);
                    CREATE TABLE layouts(id);
                    CREATE TABLE behaviours(bundle, file_id, script_id, hash, n);
                    CREATE TABLE scripts(bundle, id, assembly, class, hash);
                    CREATE VIEW bindings AS SELECT b.*, s.assembly, s.class, 1 AS same_layout
                        FROM behaviours b LEFT JOIN scripts s ON 0;
                """)
                assets_db.executemany('INSERT INTO bundles VALUES(?, 0)',
                                      [('sounds/bgm/b0',), ('images/chara/1',),
                                       *((f'b{i}',) for i in range(2, 57040))])
                assets_db.commit()
            finally:
                assets_db.close()
            scenes_db = sqlite3.connect(base / 'scenes.sqlite3')
            try:
                scenes_db.executescript("""
                    CREATE TABLE scenes(scene, path, digest);
                    CREATE TABLE components(scene, id, assembly, class, status);
                    CREATE TABLE links(id);
                    CREATE TABLE events(scene, source, field, file_id, target_class, method);
                """)
                scenes_db.commit()
            finally:
                scenes_db.close()
            ui_ok = dict(catalog='catalog', metadata='metadata', errors=[], ui_bundles=1, ui_controllers=1,
                         static_overlap_controllers=0, total_events=0, non_empty_events=0,
                         distinct_methods=0, bundle_direct_matched_calls=0, bundle_inherited_only_calls=0,
                         bundle_matched_calls=0, global_csharp_matched_calls=0, unmatched_calls=0,
                         traced_default_entries=0, traced_trigger_paths=0, dispatched_calls=0,
                         unsupported_reasons={'zero-length clip': 2})
            prefab_ok = dict(catalog='catalog', metadata='metadata', errors=[], bundles=1,
                             target_components=1, decoded=1, header_only=0, missing_layout=0,
                             unverified_hash=0, game_components=1, game_decoded=1, ui_event_components=0,
                             event_calls=0, direct_calls=0, inherited_calls=0, resolved_calls=0,
                             null_target_calls=0, unmatched_non_null_calls=0)
            base_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4', errors=[], files=1,
                           total_objects=2, monoscripts=1, runtime_init=0, scripting_assemblies=1,
                           components=1, decoded=1, header_only=0, missing_layout=0, unverified_hash=0,
                           excluded=0, game_components=1, game_decoded=1, event_calls=0, direct_calls=0,
                           inherited_calls=0, resolved_calls=0, null_target_calls=0,
                           unmatched_non_null_calls=0, sprites=0, textures=0, shaders=0, clips=0,
                           animation_events=0, controllers=0, parameters=0, states=0, transitions=0)
            av_ok = dict(catalog='catalog', version='4.6.4', errors=[], sound_bundles=1,
                         streaming_sound_files=1, acf_tables=0, acf_rows=0, sheets=1,
                         bundle_sheets=1, streaming_sheets=0, cues=1, waveforms=1,
                         unencrypted_hca=1, encrypted_hca=0, other_waveforms=0, anomalies=0,
                         table_counts=dict(waveforms=1, crosswalk=1),
                         crosswalk=dict(total_rows=1, matched=1, missing=0),
                         usm=dict(chunk_count=1, size=32, aligned=1, status='ok'))
            im_ok = dict(catalog='catalog', version='4.6.4', errors=[], anomalies=[],
                         images_bundles=1, images_sprite_bundles=1, images_sprites=2,
                         images_texture_bundles=1, images_textures=1, texture_parity_mismatches=0,
                         images_monobehaviour_bundles=0, images_monobehaviours=0, images_game_scripts=0,
                         manifest_bundles=57040, manifest_linked_bundles=1, manifest_entity_links=1,
                         manifest_code_literal_bundles=0, manifest_categories={'images': 1, 'other': 57039})
            bt_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4', errors=[],
                         base_files_with_controllers=0, base_controllers=0, total_clips=0,
                         total_events=0, non_empty_events=0, distinct_methods=0,
                         file_direct_matched_calls=0, file_inherited_only_calls=0,
                         file_matched_calls=0, global_csharp_matched_calls=0, unmatched_calls=0,
                         traced_default_entries=0, traced_trigger_paths=0, dispatched_calls=0,
                         unsupported_reasons={'zero-length clip': 1})
            decl_sha = sha(b'declarations')
            evidence_bytes = b'index,candidate,accepted\n'
            (base / 'field_evidence.csv').write_bytes(evidence_bytes)
            evidence_sha = sha(evidence_bytes)
            schema_sha = sha((Path(__file__).with_name('offline_server') / 'schema.sql').read_bytes())
            (base / 'gameplay').mkdir(exist_ok=True)
            constants_bytes = b'owner,field,type,value\n'
            (base / 'gameplay/constants.csv').write_bytes(constants_bytes)
            constants_sha = sha(constants_bytes)
            manifest_summary_sha = sha(json.dumps(im_ok).encode('utf-8'))
            scenes_sha = sha(b'[]')
            ac_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                         declarations_sha256=decl_sha, evidence_sha256=evidence_sha,
                         schema_sha256=schema_sha, errors=[], api_types=2,
                         api_fields_total=4, api_fields_direct=1, api_fields_inferred=2,
                         api_fields_unresolved=1, api_fields_typed=3, player_state_types=1,
                         player_state_fields_total=2, player_state_fields_direct=0,
                         player_state_fields_inferred=1, player_state_fields_unresolved=1,
                         player_state_fields_typed=1, request_types=1, response_types=1,
                         connection_types=1, paired_stems=1, request_response_stems=1,
                         total_endpoint_literals=4, gameplay_endpoints=3,
                         linked_gameplay_endpoints=2, linked_dto_endpoints=1,
                         linked_connection_endpoints=1, linked_controller_only_endpoints=0,
                         literal_only_gameplay_endpoints=1, non_gameplay_literals=1,
                         save_t_tables=1, delta_fields_total=2, delta_fields_mapped=1,
                         delta_fields_normalized_mapped=1, delta_fields_wrapper=1,
                         delta_distinct_fields_total=2, delta_distinct_fields_mapped=1,
                         delta_distinct_fields_normalized_mapped=1)
            sm_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                         declarations_sha256=decl_sha, errors=[], sync_define_fields=2,
                         sync_define_properties=2, sync_define_methods=2, sync_define_typed=2,
                         sync_define_defaults_matched=2, sync_define_families=1,
                         sync_define_runtime_known=0, sync_define_names_redacted=0,
                         sync_define_families_with_redactions=0, populated_enums=2, enums_audited=1,
                         master_tables_scanned=1, master_integer_columns_scanned=3,
                         enum_column_matches=3, enum_unique_columns=2, enum_exact_subsets=1,
                         enum_extra_db_code_matches=1, enum_disjoint_matches=1,
                         relationships_total=1, unresolved_links_total=3,
                         unresolved_resolved_alternate_table=2, unresolved_towerenemy_links=2,
                         unresolved_orphan_links=1, unresolved_sentinel_links=0,
                         gameplay_constants_audited=0)
            uw_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4', errors=[],
                         total_decoded_components=2, scene_decoded_components=0,
                         prefab_decoded_components=1, base_decoded_components=1,
                         persistent_event_calls=3, persistent_direct_calls=1,
                         persistent_inherited_only_calls=1, persistent_resolved_calls=2,
                         persistent_null_target_calls=1, persistent_unmatched_non_null_calls=0,
                         persistent_edges_stored=2, persistent_edges_filtered=1,
                         controller_graph_rows=1, controller_graph_filtered_rows=0,
                         controller_graph_filtered_calls=0, distinct_source_classes=1,
                         distinct_target_classes=1, total_anim_controllers=1, total_anim_events=0,
                         anim_methods_filtered=0, gametext_setter_total=3,
                         gametext_setters_stored=1, gametext_setters_filtered=2,
                         gametext_setters_filtered_containers=1, gametext_setter_with_guid=1,
                         gametext_setter_with_content=1, gametext_setter_gt_matches=0,
                         scene_links_total=0, shared_classes_total=2, single_domain_classes=1,
                         shared_classes_all_three=1, shared_classes_two_or_more=1)
            sg_dir = base / 'scene_graph'
            sg_dir.mkdir()
            sg_dll = b'synthetic-scene-graph-dll'
            (sg_dir / 'SceneGraph.dll').write_bytes(sg_dll)
            sg_dll_sha = sha(sg_dll)
            sg_ver_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                             dll_sha256=sg_dll_sha, roundtrip_bytes=128, scenes=0,
                             game_objects=0, transforms=0, rect_transforms=0, roots=0,
                             max_depth=0, components=0, monobehaviours=0, externals=0)
            (sg_dir / 'verified.json').write_text(json.dumps(sg_ver_ok))
            sg_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                         scenes_sha256=scenes_sha, errors=0,
                         scenes=0, total_objects=0, unique_object_types=0, game_objects=0,
                         transforms=0, rect_transforms=0, components=0, roots=0, max_depth=0,
                         monobehaviours=0, decoded_monobehaviours=0, external_entries=0,
                         redacted_game_objects=0, redacted_mb_classes=0, redacted_mb_assemblies=0,
                         redacted_scene_paths=0, redacted_external_paths=0, read_errors=0,
                         parent_child_mismatches=0, cycles=0, component_backref_mismatches=0,
                         monobehaviour_parity_mismatches=0, csharp_roundtrip_bytes=128,
                         csharp_verified_scenes=0, csharp_verified_nodes=0,
                         csharp_verified_components=0, csharp_dll_sha256=sg_dll_sha,
                         ui_nodes=dict(Canvas=0, CanvasGroup=0, Camera=0, Animator=0, total=0))
            rp_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                         constants_sha256=constants_sha,
                         manifest_summary_sha256=manifest_summary_sha, errors=[],
                         templates_total=2, resource_path_templates=2, other_path_templates=0,
                         templates_filtered=0, templates_matched=1, templates_unmatched=1,
                         templates_parameterized=1, templates_literal=1, bundles_total=57040,
                         bundles_matched=2, bundles_already_manifest_linked=1,
                         bundles_newly_attributed=1, combined_attributed_bundles=2,
                         template_match_rows=2, template_entity_links=1, template_entity_bundles=1)
            api_db = sqlite3.connect(base / 'api_catalog.sqlite3')
            try:
                api_db.execute('CREATE TABLE source(catalog, metadata, version, declarations_sha256)')
                api_db.execute('INSERT INTO source VALUES(?,?,?,?)',
                               ('catalog', 'metadata', '4.6.4', decl_sha))
                api_db.commit()
            finally:
                api_db.close()
            (base / 'extracted').mkdir(exist_ok=True)
            meta_db_bytes = b'synthetic-metadata-db'
            (base / 'extracted/metadata.sqlite3').write_bytes(meta_db_bytes)
            meta_db_sha = sha(meta_db_bytes)
            col_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                          declarations_sha256=decl_sha, evidence_sha256=evidence_sha, errors=[],
                          accepted_collection_indices=0, ambiguous_collection_indices=0,
                          unmapped_wire_indices=0, skipped_uint8_indices=0,
                          filtered_collection_indices=0, layouts_scanned=0,
                          game_fields_covered=0, api_fields_covered=0,
                          player_state_fields_covered=0, sync_define_fields_covered=0,
                          sync_define_total_typed_with_collections=2, field_uses_matched=0,
                          field_uses_stored=0, field_uses_filtered=0)
            col_bytes = json.dumps(col_ok).encode('utf-8')
            (base / 'collections_summary.json').write_bytes(col_bytes)
            col_db = sqlite3.connect(base / 'collections.sqlite3')
            try:
                col_db.executescript("""
                    CREATE TABLE source(catalog, metadata, version, declarations_sha256, evidence_sha256);
                    CREATE TABLE collection_types(type_index INTEGER PRIMARY KEY, wire_element_type,
                        element_type, container_kind, witness_count, is_accepted);
                    CREATE TABLE collection_field_uses(scope, owner_type, field_name, type_index, element_type);
                """)
                col_db.execute('INSERT INTO source VALUES(?,?,?,?,?)',
                               ('catalog', 'metadata', '4.6.4', decl_sha, evidence_sha))
                col_db.commit()
            finally:
                col_db.close()
            with (base / 'collection_elements.csv').open('w', encoding='utf-8-sig', newline='') as f:
                csv.writer(f).writerow(['type_index', 'wire_element_type', 'element_type',
                                        'container_kind', 'witness_count', 'game_fields',
                                        'api_fields', 'player_state_fields', 'sync_define_fields'])
            pb_dir = base / 'protocol'
            pb_dir.mkdir()
            pb_dll = b'synthetic-protocol-dll'
            (pb_dir / 'Protocol.dll').write_bytes(pb_dll)
            pb_dll_sha = sha(pb_dll)
            pb_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                         declarations_sha256=decl_sha, collections_sha256=sha(col_bytes),
                         metadata_db_sha256=meta_db_sha,
                         errors=[], dll_sha256=pb_dll_sha,
                         api_classes=2, player_state_classes=1, sync_define_classes=1,
                         companion_classes=1, companion_enums=1,
                         total_classes=5, compiler_generated_skipped=0, total_fields=6,
                         typed_fields=5, scalar_string_fields=2, dto_ref_fields=1,
                         typed_array_fields=1, enum_fields=1, opaque_json_fields=1,
                         sync_define_fields_emitted=2, sync_define_typed_fields=2,
                         sync_define_redacted_omitted=0, sync_define_filtered_omitted=0,
                         registered_endpoints=2, verified_endpoints=2,
                         registered_delta_channels=1, verified_delta_channels=1,
                         roundtrip_verified_classes=5, roundtrip_verified_fields=6,
                         roundtrip_verified_dto_refs=1, roundtrip_verified_arrays=1,
                         roundtrip_verified_opaque=1, roundtrip_verified_enums=1,
                         json_property_names_verified=6)
            defaults = (
                ('ui_trace_summary.json', ui_ok, 'UI trace catalog/metadata mismatch or errors'),
                ('prefab_summary.json', prefab_ok, 'Prefab recovery catalog/metadata mismatch or errors'),
                ('base_assets_summary.json', base_ok, 'Base assets catalog/metadata mismatch or errors'),
                ('audio_video_summary.json', av_ok, 'Audio/video catalog mismatch or errors'),
                ('images_manifest_summary.json', im_ok, 'Images/manifest catalog mismatch or errors'),
                ('base_trace_summary.json', bt_ok, 'Base trace catalog/metadata mismatch or errors'),
                ('api_catalog_summary.json', ac_ok, 'API catalog metadata/digest mismatch or errors'),
                ('semantics_summary.json', sm_ok, 'Semantics metadata/digest mismatch or errors'),
                ('ui_wiring_summary.json', uw_ok, 'UI wiring catalog/metadata mismatch or errors'),
                ('scene_graph_summary.json', sg_ok, 'Scene graph catalog/metadata mismatch or errors'),
                ('resource_paths_summary.json', rp_ok, 'Resource paths catalog/metadata mismatch or errors'),
                ('protocol/verified.json', pb_ok, 'Protocol build metadata/digest mismatch or errors'),
            )
            with patch('recovery_progress.DEST', base), patch('recovery_progress.OUT', base), \
                    patch('recovery_progress.callback_map',
                          return_value=dict(direct_calls=0, inherited_calls=0, resolved_calls=0,
                                            null_target_calls=0)):
                (base / 'battle_trace_summary.json').write_text(json.dumps(
                    dict(catalog='catalog', counts=dict(events=0))))
                for fn, good, _ in defaults:
                    (base / fn).write_text(json.dumps(good))
                result = collect()
                self.assertIs(type(result['prefabs']), int)
                self.assertEqual(result['prefabs'], 0)
                self.assertIsInstance(result['prefab_recovery'], dict)
                self.assertEqual(result['prefab_recovery']['bundles'], 1)
                self.assertEqual(result['ui_traces']['unsupported_attempts'], 2)
                self.assertEqual(result['base_assets']['files'], 1)
                self.assertEqual(result['audio_video']['waveforms'], 1)
                self.assertEqual(result['audio_video']['crosswalk_matched'], 1)
                self.assertEqual(result['audio_video']['usm_status'], 'ok')
                self.assertEqual(result['images_manifest']['images_sprites'], 2)
                self.assertEqual(result['images_manifest']['manifest_bundles'], 57040)
                self.assertEqual(result['images_manifest']['anomalies'], 0)
                self.assertEqual(result['base_traces']['unsupported_attempts'], 1)
                self.assertEqual(result['api_catalog']['api_fields_typed'], 3)
                self.assertEqual(result['api_catalog']['linked_connection_endpoints'], 1)
                self.assertEqual(result['api_catalog']['delta_distinct_fields_mapped'], 1)
                self.assertEqual(result['semantics']['sync_define_runtime_known'], 0)
                self.assertEqual(result['semantics']['enum_unique_columns'], 2)
                self.assertEqual(result['ui_wiring']['total_decoded_components'], 2)
                self.assertEqual(result['ui_wiring']['gametext_setters_filtered'], 2)
                self.assertEqual(result['ui_wiring']['gametext_setters_filtered_containers'], 1)
                self.assertEqual(result['ui_wiring']['single_domain_classes'], 1)
                self.assertEqual(result['api_catalog']['delta_fields_normalized_mapped'], 1)
                self.assertEqual(result['scene_graph']['csharp_roundtrip_bytes'], 128)
                self.assertEqual(result['resource_paths']['combined_attributed_bundles'], 2)
                self.assertEqual(result['protocol_build']['total_classes'], 5)

                for name, good, regex in defaults:
                    bad_cases = [
                        {**good, 'catalog': 'stale'},
                        {**good, 'errors': ['boom']},
                        {**good, 'errors': 0 if name != 'scene_graph_summary.json' else 1},
                        {**good, 'errors': None},
                        {k: v for k, v in good.items() if k != 'errors'},
                    ]
                    if 'metadata' in good:
                        bad_cases.append({**good, 'metadata': 'stale'})
                    if name == 'ui_trace_summary.json':
                        bad_cases.extend([
                            {k: v for k, v in good.items() if k != 'unsupported_reasons'},
                            {**good, 'unsupported_reasons': []},
                            {**good, 'unsupported_reasons': {'x': True}},
                            {**good, 'unsupported_reasons': {'x': -1}},
                            {**good, 'unsupported_reasons': {'x': '1'}},
                        ])
                    if name == 'base_assets_summary.json':
                        bad_cases.extend([
                            {**good, 'version': '4.6.5'},
                            {k: v for k, v in good.items() if k != 'excluded'},
                            {**good, 'files': True},
                            {**good, 'decoded': -1},
                            {**good, 'decoded': '1'},
                            {**good, 'decoded': 0},
                            {**good, 'game_decoded': 2},
                            {**good, 'event_calls': 1},
                            {**good, 'resolved_calls': 1},
                        ])
                    if name == 'audio_video_summary.json':
                        bad_cases.extend([
                            {**good, 'version': '4.6.5'},
                            {**good, 'sound_bundles': 2},
                            {**good, 'sheets': 2},
                            {**good, 'waveforms': 2},
                            {**good, 'unencrypted_hca': 0},
                            {**good, 'sheets': True},
                            {k: v for k, v in good.items() if k != 'cues'},
                            {k: v for k, v in good.items() if k != 'crosswalk'},
                            {**good, 'crosswalk': []},
                            {**good, 'crosswalk': {'total_rows': 2, 'matched': 1, 'missing': 0}},
                            {k: v for k, v in good.items() if k != 'usm'},
                            {**good, 'usm': []},
                            {**good, 'usm': {**good['usm'], 'status': 'error'}},
                            {**good, 'usm': {**good['usm'], 'aligned': True}},
                            {**good, 'usm': {**good['usm'], 'aligned': 2}},
                            {k: v for k, v in good.items() if k != 'table_counts'},
                            {**good, 'table_counts': {}},
                            {**good, 'table_counts': {'waveforms': '1', 'crosswalk': 1}},
                            {**good, 'table_counts': {'waveforms': 1, 'crosswalk': 2}},
                        ])
                    if name == 'images_manifest_summary.json':
                        bad_cases.extend([
                            {**good, 'version': '4.6.5'},
                            {**good, 'images_bundles': 2},
                            {**good, 'manifest_bundles': 10},
                            {**good, 'texture_parity_mismatches': 1},
                            {**good, 'images_game_scripts': 1},
                            {**good, 'manifest_linked_bundles': 57041},
                            {**good, 'manifest_linked_bundles': 2, 'manifest_entity_links': 1},
                            {**good, 'manifest_code_literal_bundles': 57041},
                            {**good, 'images_sprite_bundles': 2},
                            {**good, 'images_sprites': True},
                            {**good, 'images_sprites': -1},
                            {k: v for k, v in good.items() if k != 'manifest_categories'},
                            {**good, 'manifest_categories': []},
                            {**good, 'manifest_categories': {'images': 1}},
                            {**good, 'manifest_categories': {'images': 0, 'other': 57040}},
                            {**good, 'manifest_categories': {'images': True, 'other': 57039}},
                            {**good, 'anomalies': 0},
                        ])
                    if name == 'base_trace_summary.json':
                        bad_cases.extend([
                            {**good, 'version': '4.6.5'},
                            {**good, 'base_controllers': 1},
                            {**good, 'base_controllers': True},
                            {**good, 'base_files_with_controllers': 1},
                            {**good, 'total_clips': 1},
                            {**good, 'total_events': 1, 'non_empty_events': 1},
                            {**good, 'total_events': 1, 'non_empty_events': 2},
                            {**good, 'file_direct_matched_calls': 1, 'file_matched_calls': 0},
                            {**good, 'non_empty_events': 0, 'global_csharp_matched_calls': 1},
                            {**good, 'non_empty_events': 0, 'unmatched_calls': 1},
                            {k: v for k, v in good.items() if k != 'unsupported_reasons'},
                            {**good, 'unsupported_reasons': []},
                            {**good, 'unsupported_reasons': {'x': True}},
                            {**good, 'unsupported_reasons': {'x': -1}},
                        ])
                    if name == 'api_catalog_summary.json':
                        bad_cases.extend([
                            {**good, 'version': '4.6.5'},
                            {**good, 'declarations_sha256': 'stale'},
                            {**good, 'evidence_sha256': 'stale'},
                            {**good, 'schema_sha256': 'stale'},
                            {**good, 'api_fields_typed': True},
                            {**good, 'api_fields_direct': 2},
                            {**good, 'api_fields_unresolved': 2},
                            {**good, 'player_state_fields_direct': 1},
                            {**good, 'player_state_fields_unresolved': 2},
                            {**good, 'player_state_fields_typed': 3},
                            {**good, 'request_response_stems': 2},
                            {**good, 'request_types': 0},
                            {**good, 'paired_stems': 4},
                            {**good, 'gameplay_endpoints': 4},
                            {**good, 'linked_gameplay_endpoints': 3},
                            {**good, 'linked_connection_endpoints': 2},
                            {**good, 'delta_fields_mapped': 3},
                            {**good, 'delta_distinct_fields_total': 3},
                            {**good, 'delta_distinct_fields_mapped': 2},
                            {**good, 'delta_fields_normalized_mapped': 0},
                            {**good, 'delta_fields_normalized_mapped': 3},
                            {**good, 'delta_fields_wrapper': 2},
                            {**good, 'delta_distinct_fields_normalized_mapped': 0},
                            {**good, 'delta_distinct_fields_normalized_mapped': 3},
                            {**good, 'delta_distinct_fields_normalized_mapped': 2},
                            {k: v for k, v in good.items() if k != 'save_t_tables'},
                            {k: v for k, v in good.items() if k != 'player_state_fields_unresolved'},
                        ])
                    if name == 'semantics_summary.json':
                        bad_cases.extend([
                            {**good, 'version': '4.6.5'},
                            {**good, 'declarations_sha256': 'stale'},
                            {**good, 'sync_define_runtime_known': 1},
                            {**good, 'sync_define_runtime_known': False},
                            {**good, 'sync_define_typed': 3},
                            {**good, 'sync_define_defaults_matched': 3},
                            {**good, 'sync_define_names_redacted': 3},
                            {**good, 'sync_define_families_with_redactions': 2},
                            {**good, 'enums_audited': 3},
                            {**good, 'enum_column_matches': 4},
                            {**good, 'enum_unique_columns': 4},
                            {**good, 'master_integer_columns_scanned': 1},
                            {**good, 'unresolved_towerenemy_links': 3},
                            {**good, 'unresolved_orphan_links': 2},
                            {k: v for k, v in good.items() if k != 'gameplay_constants_audited'},
                            {k: v for k, v in good.items() if k != 'sync_define_properties'},
                        ])
                    if name == 'ui_wiring_summary.json':
                        bad_cases.extend([
                            {**good, 'version': '4.6.5'},
                            {**good, 'total_decoded_components': 3},
                            {**good, 'scene_decoded_components': 1},
                            {**good, 'prefab_decoded_components': 2},
                            {**good, 'base_decoded_components': 2},
                            {**good, 'scene_links_total': 1},
                            {**good, 'persistent_direct_calls': 2},
                            {**good, 'persistent_event_calls': 4},
                            {**good, 'persistent_edges_filtered': 2},
                            {**good, 'gametext_setters_filtered': 3},
                            {**good, 'gametext_setters_filtered_containers': 3},
                            {**good, 'gametext_setter_with_guid': 4},
                            {**good, 'gametext_setter_with_content': 4},
                            {**good, 'gametext_setter_gt_matches': 2},
                            {**good, 'single_domain_classes': 2},
                            {**good, 'shared_classes_all_three': 2},
                            {**good, 'total_anim_controllers': True},
                            {**good, 'total_anim_events': 1},
                            {k: v for k, v in good.items() if k != 'anim_methods_filtered'},
                        ])
                    if name == 'scene_graph_summary.json':
                        bad_cases.extend([
                            {**good, 'version': '4.6.5'},
                            {**good, 'scenes_sha256': 'stale'},
                            {**good, 'errors': 1},
                            {**good, 'errors': False},
                            {**good, 'errors': []},
                            {**good, 'scenes': 1},
                            {**good, 'game_objects': 1},
                            {**good, 'total_objects': 1},
                            {**good, 'monobehaviours': 1},
                            {**good, 'decoded_monobehaviours': 1},
                            {**good, 'read_errors': 1},
                            {**good, 'parent_child_mismatches': 1},
                            {**good, 'cycles': 1},
                            {**good, 'component_backref_mismatches': 1},
                            {**good, 'monobehaviour_parity_mismatches': 1},
                            {**good, 'csharp_roundtrip_bytes': 0},
                            {**good, 'csharp_verified_scenes': 1},
                            {**good, 'csharp_verified_nodes': 1},
                            {**good, 'csharp_verified_components': 1},
                            {**good, 'csharp_dll_sha256': 'wrong'},
                            {**good, 'ui_nodes': {**good['ui_nodes'], 'total': 1}},
                            {k: v for k, v in good.items() if k != 'ui_nodes'},
                        ])
                    if name == 'resource_paths_summary.json':
                        bad_cases.extend([
                            {**good, 'version': '4.6.5'},
                            {**good, 'constants_sha256': 'stale'},
                            {**good, 'manifest_summary_sha256': 'stale'},
                            {**good, 'bundles_total': 10},
                            {**good, 'templates_matched': 2},
                            {**good, 'templates_parameterized': 2},
                            {**good, 'resource_path_templates': 3},
                            {**good, 'bundles_newly_attributed': 2},
                            {**good, 'bundles_matched': 3, 'template_match_rows': 2},
                            {**good, 'template_entity_bundles': 2},
                            {**good, 'combined_attributed_bundles': 57041},
                            {**good, 'combined_attributed_bundles': 3},
                            {k: v for k, v in good.items() if k != 'bundles_newly_attributed'},
                        ])
                    if name == 'protocol/verified.json':
                        bad_cases.extend([
                            {**good, 'version': '4.6.5'},
                            {**good, 'declarations_sha256': 'stale'},
                            {**good, 'dll_sha256': 'wrong'},
                            {**good, 'total_classes': 6},
                            {**good, 'typed_fields': 4},
                            {**good, 'total_fields': 7},
                            {**good, 'roundtrip_verified_classes': 4},
                            {**good, 'roundtrip_verified_fields': 5},
                            {**good, 'roundtrip_verified_dto_refs': 0},
                            {**good, 'roundtrip_verified_arrays': 0},
                            {**good, 'roundtrip_verified_opaque': 0},
                            {**good, 'roundtrip_verified_enums': 0},
                            {**good, 'verified_endpoints': 0},
                            {**good, 'verified_delta_channels': 0},
                            {**good, 'registered_endpoints': 1, 'verified_endpoints': 1},
                            {**good, 'registered_delta_channels': 0, 'verified_delta_channels': 0},
                            {**good, 'collections_sha256': 'stale'},
                            {**good, 'metadata_db_sha256': 'stale'},
                            {**good, 'sync_define_typed_fields': 3},
                            {**good, 'json_property_names_verified': 5},
                            {**good, 'sync_define_redacted_omitted': 1},
                            {**good, 'sync_define_filtered_omitted': 1},
                            {k: v for k, v in good.items() if k != 'dll_sha256'},
                        ])
                    for idx, payload_bad in enumerate(bad_cases):
                        for fn, ok_obj, _ in defaults:
                            (base / fn).write_text(json.dumps(ok_obj))
                        (base / name).write_text(json.dumps(payload_bad))
                        with self.subTest(file=name, case=idx), self.assertRaisesRegex(ValueError, regex):
                            collect()

                for fn, ok_obj, _ in defaults:
                    (base / fn).write_text(json.dumps(ok_obj))
                (sg_dir / 'verified.json').write_text(json.dumps({**sg_ver_ok, 'max_depth': 1}))
                with self.subTest(file='scene_graph/verified.json', case='max_depth'), \
                        self.assertRaisesRegex(ValueError, 'Scene graph catalog/metadata mismatch or errors'):
                    collect()
                (sg_dir / 'verified.json').write_text(json.dumps(sg_ver_ok))
                for missing, regex in (
                    ('field_evidence.csv', 'API catalog metadata/digest mismatch or errors'),
                    ('api_catalog.sqlite3', 'API catalog metadata/digest mismatch or errors'),
                    ('collections_summary.json', 'Protocol build metadata/digest mismatch or errors'),
                    ('extracted/metadata.sqlite3', 'Protocol build metadata/digest mismatch or errors'),
                ):
                    path = base / missing
                    backup = path.read_bytes()
                    path.unlink()
                    try:
                        with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, regex):
                            collect()
                    finally:
                        path.write_bytes(backup)
                with self.subTest(case='require_all_missing'), \
                        self.assertRaisesRegex(ValueError, 'Missing required recovery summary'):
                    collect(require_all=True)

    def test_pass10_summaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            decl_sha = sha(b'declarations')
            ev_bytes = b'index,candidate,accepted\n'
            (base / 'field_evidence.csv').write_bytes(ev_bytes)
            ev_sha = sha(ev_bytes)
            (base / 'code.json').write_text(json.dumps(
                dict(version='4.6.4', dmm_metadata_sha256='metadata', dmm_catalog='catalog',
                     methods=2, fields=1, dmm_behaviours=0, scenes=0)))
            (base / 'csharp').mkdir()
            (base / 'csharp/Recovery.dll').write_bytes(b'dll')
            (base / 'csharp/verified.json').write_text(json.dumps(
                dict(metadata='metadata', dll_sha256=sha(b'dll'), checked=264, classes=1,
                     enums=1, rows=1444743, bytes=1)))
            (base / 'declarations.txt').write_bytes(b'declarations')
            (base / 'declarations.json').write_text(json.dumps(
                dict(metadata='metadata', catalog='catalog', methods=2, fields=1,
                     declarations_sha256=decl_sha)))
            assets_db = sqlite3.connect(base / 'assets.sqlite3')
            try:
                assets_db.executescript("""
                    CREATE TABLE source(catalog); INSERT INTO source VALUES('catalog');
                    CREATE TABLE bundles(bundle, objects, digest);
                    CREATE TABLE textures(id);
                    CREATE TABLE layouts(id); INSERT INTO layouts VALUES(1);
                    CREATE TABLE behaviours(bundle, file_id, script_id, hash, n);
                    CREATE TABLE scripts(bundle, id, assembly, class, hash);
                    CREATE VIEW bindings AS SELECT b.*, s.assembly, s.class, 1 AS same_layout
                        FROM behaviours b LEFT JOIN scripts s ON 0;
                """)
                assets_db.executemany('INSERT INTO bundles VALUES(?, 0, ?)',
                                      [('sounds/bgm/b0', 'd0'), ('prefabs/p0', 'p0'),
                                       *((f'b{i}', f'd{i}') for i in range(2, 57040))])
                assets_db.commit()
            finally:
                assets_db.close()
            scenes_db = sqlite3.connect(base / 'scenes.sqlite3')
            try:
                scenes_db.executescript("""
                    CREATE TABLE scenes(scene, path, digest);
                    CREATE TABLE components(scene, id, assembly, class, status);
                    CREATE TABLE links(id);
                    CREATE TABLE events(scene, source, field, file_id, target_class, method);
                """)
                scenes_db.commit()
            finally:
                scenes_db.close()
            (base / 'prefab_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', errors=[], bundles=1,
                target_components=1, decoded=1, header_only=0, missing_layout=0,
                unverified_hash=0, game_components=1, game_decoded=1, ui_event_components=0,
                event_calls=0, direct_calls=0, inherited_calls=0, resolved_calls=0,
                null_target_calls=0, unmatched_non_null_calls=0)))
            (base / 'audio_video_summary.json').write_text(json.dumps(dict(
                catalog='catalog', version='4.6.4', errors=[], sound_bundles=1,
                streaming_sound_files=1, acf_tables=1, acf_rows=2, sheets=1,
                bundle_sheets=0, streaming_sheets=1, cues=1, waveforms=1,
                unencrypted_hca=1, encrypted_hca=0, other_waveforms=0, anomalies=0,
                table_counts=dict(waveforms=1, crosswalk=1),
                crosswalk=dict(total_rows=1, matched=1, missing=0),
                usm=dict(chunk_count=3, size=96, aligned=1, status='ok'))))
            (base / 'semantics_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4',
                declarations_sha256=decl_sha, errors=[], sync_define_fields=3,
                sync_define_properties=3, sync_define_methods=3, sync_define_typed=2,
                sync_define_defaults_matched=3, sync_define_families=1,
                sync_define_runtime_known=0, sync_define_names_redacted=0,
                sync_define_families_with_redactions=0, populated_enums=1, enums_audited=1,
                master_tables_scanned=1, master_integer_columns_scanned=1,
                enum_column_matches=1, enum_unique_columns=1, enum_exact_subsets=1,
                enum_extra_db_code_matches=0, enum_disjoint_matches=0,
                relationships_total=1, unresolved_links_total=0,
                unresolved_resolved_alternate_table=0, unresolved_towerenemy_links=0,
                unresolved_orphan_links=0, unresolved_sentinel_links=0,
                gameplay_constants_audited=0)))
            col_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                          declarations_sha256=decl_sha, evidence_sha256=ev_sha, errors=[],
                          accepted_collection_indices=2, ambiguous_collection_indices=0,
                          unmapped_wire_indices=0, skipped_uint8_indices=0,
                          filtered_collection_indices=0, layouts_scanned=1,
                          game_fields_covered=2, api_fields_covered=1,
                          player_state_fields_covered=0, sync_define_fields_covered=1,
                          sync_define_total_typed_with_collections=3, field_uses_matched=4,
                          field_uses_stored=4, field_uses_filtered=0)
            pm_sha = sha(json.dumps([[0, 'prefabs/p0', 'p0']], separators=(',', ':')).encode('utf-8'))
            pg_dir = base / 'prefab_graph'
            pg_dir.mkdir()
            pg_dll = b'synthetic-prefab-graph-dll'
            (pg_dir / 'PrefabGraph.dll').write_bytes(pg_dll)
            pg_sha = sha(pg_dll)
            pg_ver_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                             dll_sha256=pg_sha, roundtrip_bytes=64, bundles=1,
                             game_objects=2, transforms=1, rect_transforms=1, roots=1,
                             max_depth=1, monobehaviours=1, target_monobehaviours=1)
            (pg_dir / 'verified.json').write_text(json.dumps(pg_ver_ok))
            pg_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                         prefabs_manifest_sha256=pm_sha, errors=[], bundles=1,
                         script_bearing_bundles=1, zero_go_bundles=0, total_objects=4,
                         unique_object_types=3, game_objects=2, transforms=1,
                         rect_transforms=1, components=2, roots=1, max_depth=1,
                         monobehaviours=1, target_monobehaviours=1, redacted_game_objects=0,
                         empty_named_game_objects=0, redacted_bundle_paths=0,
                         read_errors=0, parent_child_mismatches=0, cycles=0,
                         component_backref_mismatches=0, target_parity_mismatches=0,
                         csharp_dll_sha256=pg_sha, csharp_roundtrip_bytes=64,
                         csharp_verified_bundles=1, csharp_verified_game_objects=2,
                         csharp_verified_monobehaviours=1,
                         ui_nodes=dict(Canvas=1, CanvasGroup=0, Camera=0, Animator=0, total=1))
            ar_dir = base / 'audio_runtime'
            ar_dir.mkdir()
            ar_dll = b'synthetic-audio-runtime-dll'
            (ar_dir / 'AudioVideoRuntime.dll').write_bytes(ar_dll)
            ar_sha = sha(ar_dll)
            ar_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4', errors=[],
                         dll_sha256=ar_sha, acf_tables=1, acf_rows=2, streaming_sheets=1,
                         streaming_cues=1, streaming_waveforms=1, plain_hca=1, protected_hca=0,
                         bundle_files=1, bundle_sheets=0, bundle_cues=0, bundle_waveforms=0,
                         bundle_plain_hca=0, bundle_protected_hca=0, bundle_anomalies=0,
                         total_sheets=1, total_cues=1, total_waveforms=1,
                         hca_header_crc_ok=1, hca_header_crc_bad=0,
                         usm_size=96, usm_chunks=3, usm_aligned=1, usm_streams=1,
                         usm_chunk_groups=1, usm_hca_ciph=0, usm_hca_frames=2,
                         usm_hca_frame_crc_ok=2, usm_hca_frame_crc_bad=0,
                         usm_vp9_frames=2, usm_vp9_intra_frames=1, usm_vp9_inter_frames=1,
                         usm_vp9_width=1600, usm_vp9_height=900, usm_vp9_errors=0,
                         pcm_waveforms_decoded=1, pcm_usm_frames_decoded=2,
                         pcm_total_frames_decoded=3, pcm_total_samples_decoded=2048,
                         pcm_non_silent_waveforms=1, pcm_usm_non_silent=1,
                         pcm_decode_errors=0, pcm_non_finite_samples=0,
                         pcm_digest='0' * 64,
                         parity_mismatches=0)
            (ar_dir / 'verified.json').write_text(json.dumps(ar_ok))
            (base / 'extracted').mkdir(exist_ok=True)
            meta_db_bytes = b'synthetic-metadata-db'
            (base / 'extracted/metadata.sqlite3').write_bytes(meta_db_bytes)
            meta_db_sha = sha(meta_db_bytes)
            ba_db = sqlite3.connect(base / 'base_assets.sqlite3')
            try:
                ba_db.execute('CREATE TABLE files(file, sha256)')
                ba_db.execute('INSERT INTO files VALUES(?, ?)', ('globalgamemanagers.assets', 'h0'))
                ba_db.commit()
            finally:
                ba_db.close()
            pb_dir = base / 'protocol'
            pb_dir.mkdir()
            pb_dll = b'synthetic-protocol-dll'
            (pb_dir / 'Protocol.dll').write_bytes(pb_dll)
            pb_sha = sha(pb_dll)
            col_bytes = json.dumps(col_ok).encode('utf-8')
            pb_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                         declarations_sha256=decl_sha, collections_sha256=sha(col_bytes),
                         metadata_db_sha256=meta_db_sha,
                         errors=[], dll_sha256=pb_sha, api_classes=2, player_state_classes=1,
                         sync_define_classes=1, companion_classes=1, companion_enums=1,
                         total_classes=5, compiler_generated_skipped=0,
                         total_fields=7, typed_fields=6, scalar_string_fields=2,
                         dto_ref_fields=1, typed_array_fields=2, enum_fields=1,
                         opaque_json_fields=1, sync_define_fields_emitted=3,
                         sync_define_typed_fields=3, sync_define_redacted_omitted=0,
                         sync_define_filtered_omitted=0, registered_endpoints=1,
                         verified_endpoints=1, registered_delta_channels=1,
                         verified_delta_channels=1, roundtrip_verified_classes=5,
                         roundtrip_verified_fields=7, roundtrip_verified_dto_refs=1,
                         roundtrip_verified_arrays=2, roundtrip_verified_opaque=1,
                         roundtrip_verified_enums=1, json_property_names_verified=7)
            an_dir = base / 'animator_runtime'
            an_dir.mkdir()
            an_dll = b'synthetic-animator-runtime-dll'
            (an_dir / 'AnimatorRuntime.dll').write_bytes(an_dll)
            an_sha = sha(an_dll)
            an_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4', errors=[],
                         dll_sha256=an_sha, roundtrip_bytes=128, total_controllers=3,
                         total_clips=3, total_events=3, total_dispatched=3,
                         redacted_strings=0, distinct_redactions=0, parity_mismatches=0,
                         battle=dict(bundles=1, bundles_with_controllers=1, machines=1, clips=1,
                                     events=1, character_attempts=1, character_executed=1,
                                     command_attempts=0, command_executed=0, automatic_exits=0,
                                     conditional_exits=0, callbacks_dispatched=1),
                         ui=dict(bundles=1, controllers=1, clips=1, events=1, non_empty_events=1,
                                 any_state_edges=0, traced_default_entries=1, traced_trigger_paths=0,
                                 automatic_exits=0, conditional_exits=0, dispatched_calls=1,
                                 distinct_methods=1, unsupported=0),
                         base=dict(bundles=1, controllers=1, clips=1, events=1, non_empty_events=1,
                                   any_state_edges=0, traced_default_entries=1, traced_trigger_paths=0,
                                   automatic_exits=0, conditional_exits=0, dispatched_calls=1,
                                   distinct_methods=1, unsupported=0))
            (an_dir / 'verified.json').write_text(json.dumps(an_ok))
            (base / 'animator_runtime_summary.json').write_text(json.dumps(an_ok))
            bm_sha = sha(json.dumps([[0, 'globalgamemanagers.assets', 'h0']],
                                    separators=(',', ':')).encode('utf-8'))
            bg_dir = base / 'base_graph'
            bg_dir.mkdir()
            bg_dll = b'synthetic-base-graph-dll'
            (bg_dir / 'BaseGraph.dll').write_bytes(bg_dll)
            bg_sha = sha(bg_dll)
            bg_ver_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                             base_manifest_sha256=bm_sha, dll_sha256=bg_sha,
                             roundtrip_bytes=64, files=1, game_objects=2, transforms=1,
                             rect_transforms=1, roots=1, max_depth=1, components=2,
                             monobehaviours=1, externals=1)
            (bg_dir / 'verified.json').write_text(json.dumps(bg_ver_ok))
            bg_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                         base_manifest_sha256=bm_sha, errors=[], allowlisted_files=1,
                         binary_files=1, json_manifests=0, total_objects=4,
                         unique_object_types=2, game_objects=2, transforms=1,
                         rect_transforms=1, components=2, roots=1, max_depth=1,
                         monobehaviours=1, decoded_monobehaviours=1,
                         ui_nodes=dict(Canvas=1, CanvasGroup=0, Camera=0, Animator=0, total=1),
                         external_entries=1, redacted_files=0, redacted_game_objects=0,
                         redacted_mb_assemblies=0, redacted_mb_classes=0, redacted_externals=0,
                         csharp_dll_sha256=bg_sha, csharp_roundtrip_bytes=64,
                         csharp_verified_files=1, csharp_verified_game_objects=2,
                         csharp_verified_monobehaviours=1, read_errors=0,
                         parent_child_mismatches=0, cycles=0, component_backref_mismatches=0,
                         monobehaviour_parity_mismatches=0)
            (base / 'base_graph_summary.json').write_text(json.dumps(bg_ok))
            (base / 'collections_summary.json').write_bytes(col_bytes)
            (base / 'prefab_graph_summary.json').write_text(json.dumps(pg_ok))
            (base / 'audio_runtime_summary.json').write_text(json.dumps(ar_ok))
            (base / 'protocol/verified.json').write_text(json.dumps(pb_ok))

            def write_col_sidecars(src=None, elem_rows=None, uses=None, csv_rows=None):
                col_db_path = base / 'collections.sqlite3'
                if col_db_path.exists():
                    col_db_path.unlink()
                cdb = sqlite3.connect(col_db_path)
                try:
                    cdb.executescript("""
                        CREATE TABLE source(catalog, metadata, version, declarations_sha256, evidence_sha256);
                        CREATE TABLE collection_types(type_index INTEGER PRIMARY KEY, wire_element_type,
                            element_type, container_kind, witness_count, is_accepted);
                        CREATE TABLE collection_field_uses(scope, owner_type, field_name, type_index, element_type);
                    """)
                    cdb.execute('INSERT INTO source VALUES(?,?,?,?,?)',
                                src or ('catalog', 'metadata', '4.6.4', decl_sha, ev_sha))
                    cdb.executemany('INSERT INTO collection_types VALUES(?,?,?,?,?,?)',
                                    elem_rows if elem_rows is not None else [
                                        (10, 'int', 'System.Int32', 'array_or_list', 2, 1),
                                        (11, 'long', 'System.Int64', 'array_or_list', 1, 1),
                                    ])
                    cdb.executemany('INSERT INTO collection_field_uses VALUES(?,?,?,?,?)',
                                    uses if uses is not None else [
                                        ('assembly_csharp', 'T1', 'f1', 10, 'System.Int32'),
                                        ('assembly_csharp', 'T1', 'f2', 11, 'System.Int64'),
                                        ('api', 'A1', 'f3', 10, 'System.Int32'),
                                        ('sync_define', 'S1', 'f4', 10, 'System.Int32'),
                                    ])
                    cdb.commit()
                finally:
                    cdb.close()
                with (base / 'collection_elements.csv').open('w', encoding='utf-8-sig', newline='') as f:
                    w = csv.writer(f)
                    w.writerow(['type_index', 'wire_element_type', 'element_type', 'container_kind',
                                'witness_count', 'game_fields', 'api_fields', 'player_state_fields',
                                'sync_define_fields'])
                    w.writerows(csv_rows if csv_rows is not None else [
                        [10, 'int', 'System.Int32', 'array_or_list', 2, 1, 1, 0, 1],
                        [11, 'long', 'System.Int64', 'array_or_list', 1, 1, 0, 0, 0],
                    ])

            def write_pg_sidecars(src=None, bundles_rows=None, obj_types=3, csv_rows=None):
                pg_db_path = base / 'prefab_graph.sqlite3'
                if pg_db_path.exists():
                    pg_db_path.unlink()
                pdb = sqlite3.connect(pg_db_path)
                try:
                    pdb.executescript("""
                        CREATE TABLE source(catalog, metadata, version, prefabs_manifest_sha256);
                        CREATE TABLE prefab_bundles(bundle_idx, bundle, digest, total_objects, game_objects,
                            roots, max_depth, transforms, rect_transforms, components, monobehaviours,
                            target_monobehaviours, canvases, canvas_groups, cameras, animators,
                            redacted_game_objects, bundle_redacted);
                        CREATE TABLE object_counts(type_name, count);
                    """)
                    pdb.execute('INSERT INTO source VALUES(?,?,?,?)',
                                src or ('catalog', 'metadata', '4.6.4', pm_sha))
                    pdb.executemany('INSERT INTO prefab_bundles VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                    bundles_rows if bundles_rows is not None else [
                                        (0, 'prefabs/p0', 'p0', 4, 2, 1, 1, 1, 1, 2, 1, 1, 1, 0, 0, 0, 0, 0),
                                    ])
                    pdb.executemany('INSERT INTO object_counts VALUES(?,?)',
                                    [(f'Type{i}', 1) for i in range(obj_types)])
                    pdb.commit()
                finally:
                    pdb.close()
                with (base / 'prefab_hierarchy_summary.csv').open('w', encoding='utf-8', newline='') as f:
                    w = csv.writer(f)
                    w.writerow(['bundle_idx', 'bundle', 'total_objects', 'game_objects', 'roots',
                                'max_depth', 'transforms', 'rect_transforms', 'monobehaviours',
                                'target_monobehaviours', 'redacted_game_objects'])
                    w.writerows(csv_rows if csv_rows is not None else [
                        [0, 'prefabs/p0', 4, 2, 1, 1, 1, 1, 1, 1, 0],
                    ])

            def write_bg_sidecars(src=None, bf_rows=None, obj_types=2, csv_rows=None):
                bg_db_path = base / 'base_graph.sqlite3'
                if bg_db_path.exists():
                    bg_db_path.unlink()
                bdb = sqlite3.connect(bg_db_path)
                try:
                    bdb.executescript("""
                        CREATE TABLE source(catalog, metadata, version, base_manifest_sha256);
                        CREATE TABLE base_files(file_idx INTEGER PRIMARY KEY, file, file_redacted,
                            sha256, bytes, is_binary, total_objects, game_objects, roots,
                            max_depth, transforms, rect_transforms, components, monobehaviours,
                            decoded_monobehaviours, canvases, canvas_groups, cameras, animators,
                            external_count);
                        CREATE TABLE object_counts(file_idx, type_name, count);
                    """)
                    bdb.execute('INSERT INTO source VALUES(?,?,?,?)',
                                src or ('catalog', 'metadata', '4.6.4', bm_sha))
                    bdb.executemany(
                        'INSERT INTO base_files VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        bf_rows if bf_rows is not None else [
                            (0, 'globalgamemanagers.assets', 0, 'h0', 100, 1, 4, 2, 1, 1, 1, 1, 2,
                             1, 1, 1, 0, 0, 0, 1),
                        ])
                    bdb.executemany('INSERT INTO object_counts VALUES(?,?,?)',
                                    [(0, f'Type{i}', 1) for i in range(obj_types)])
                    bdb.commit()
                finally:
                    bdb.close()
                with (base / 'base_hierarchy_summary.csv').open('w', encoding='utf-8', newline='') as f:
                    w = csv.writer(f)
                    w.writerow(['file_idx', 'file', 'file_redacted', 'sha256', 'bytes',
                                'is_binary', 'total_objects', 'game_objects', 'roots', 'max_depth',
                                'transforms', 'rect_transforms', 'components', 'monobehaviours',
                                'decoded_monobehaviours', 'canvases', 'canvas_groups', 'cameras',
                                'animators', 'external_count'])
                    w.writerows(csv_rows if csv_rows is not None else [
                        [0, 'globalgamemanagers.assets', 0, 'h0', 100, 1, 4, 2, 1, 1, 1, 1, 2,
                         1, 1, 1, 0, 0, 0, 1],
                    ])

            write_col_sidecars()
            write_pg_sidecars()
            write_bg_sidecars()
            with patch('recovery_progress.DEST', base), patch('recovery_progress.OUT', base), \
                    patch('recovery_progress.callback_map',
                          return_value=dict(direct_calls=0, inherited_calls=0, resolved_calls=0,
                                            null_target_calls=0)):
                result = collect()
                self.assertEqual(result['collections']['accepted_collection_indices'], 2)
                self.assertEqual(result['prefab_graph']['csharp_roundtrip_bytes'], 64)
                self.assertEqual(result['audio_runtime']['plain_hca'], 1)
                self.assertEqual(result['protocol_build']['typed_array_fields'], 2)
                self.assertEqual(result['animator_runtime']['total_controllers'], 3)
                self.assertEqual(result['base_graph']['game_objects'], 2)
                checks = (
                    ('collections_summary.json', col_ok, 'Collections catalog/metadata mismatch or errors', [
                        {**col_ok, 'evidence_sha256': 'stale'},
                        {**col_ok, 'ambiguous_collection_indices': 1},
                        {**col_ok, 'layouts_scanned': 2},
                        {**col_ok, 'field_uses_filtered': 1},
                        {**col_ok, 'sync_define_total_typed_with_collections': 2},
                    ]),
                    ('prefab_graph_summary.json', pg_ok, 'Prefab graph catalog/metadata mismatch or errors', [
                        {**pg_ok, 'prefabs_manifest_sha256': 'stale'},
                        {**pg_ok, 'bundles': 2},
                        {**pg_ok, 'game_objects': 3},
                        {**pg_ok, 'cycles': 1},
                        {**pg_ok, 'target_monobehaviours': 0},
                        {**pg_ok, 'csharp_dll_sha256': 'wrong'},
                        {**pg_ok, 'csharp_roundtrip_bytes': 0},
                        {**pg_ok, 'ui_nodes': {**pg_ok['ui_nodes'], 'total': 2}},
                    ]),
                    ('audio_runtime_summary.json', ar_ok, 'Audio runtime catalog/metadata mismatch or errors', [
                        {**ar_ok, 'dll_sha256': 'wrong'},
                        {**ar_ok, 'protected_hca': 1},
                        {**ar_ok, 'plain_hca': 0},
                        {**ar_ok, 'bundle_protected_hca': 1},
                        {**ar_ok, 'hca_header_crc_bad': 1},
                        {**ar_ok, 'usm_hca_frame_crc_bad': 1},
                        {**ar_ok, 'usm_vp9_errors': 1},
                        {**ar_ok, 'usm_hca_ciph': 1},
                        {**ar_ok, 'parity_mismatches': 1},
                        {**ar_ok, 'streaming_sheets': 2},
                        {**ar_ok, 'pcm_decode_errors': 1},
                        {**ar_ok, 'pcm_non_finite_samples': 1},
                        {**ar_ok, 'pcm_waveforms_decoded': 0},
                        {**ar_ok, 'pcm_usm_non_silent': 0},
                        {**ar_ok, 'pcm_digest': 'bad'},
                        {**ar_ok, 'pcm_total_samples_decoded': 0},
                        {**ar_ok, 'pcm_total_frames_decoded': 2},
                    ]),
                    ('protocol/verified.json', pb_ok, 'Protocol build metadata/digest mismatch or errors', [
                        {**pb_ok, 'collections_sha256': 'stale'},
                        {**pb_ok, 'typed_array_fields': 1},
                        {**pb_ok, 'roundtrip_verified_arrays': 1},
                        {**pb_ok, 'roundtrip_verified_enums': 0},
                        {**pb_ok, 'verified_endpoints': 0},
                        {**pb_ok, 'verified_delta_channels': 0},
                        {**pb_ok, 'sync_define_typed_fields': 4},
                    ]),
                    ('animator_runtime_summary.json', an_ok, 'Animator runtime catalog/metadata mismatch or errors', [
                        {**an_ok, 'dll_sha256': 'wrong'},
                        {**an_ok, 'parity_mismatches': 1},
                        {**an_ok, 'roundtrip_bytes': 0},
                        {**an_ok, 'total_controllers': 4},
                        {**an_ok, 'total_dispatched': 4},
                    ]),
                    ('base_graph_summary.json', bg_ok, 'Base graph catalog/metadata mismatch or errors', [
                        {**bg_ok, 'base_manifest_sha256': 'stale'},
                        {**bg_ok, 'allowlisted_files': 2},
                        {**bg_ok, 'game_objects': 3},
                        {**bg_ok, 'cycles': 1},
                        {**bg_ok, 'csharp_dll_sha256': 'wrong'},
                        {**bg_ok, 'csharp_roundtrip_bytes': 0},
                        {**bg_ok, 'ui_nodes': {**bg_ok['ui_nodes'], 'total': 2}},
                    ]),
                )
                for fn, good, regex, bad_list in checks:
                    for idx, bad in enumerate(bad_list):
                        (base / 'collections_summary.json').write_bytes(col_bytes)
                        (base / 'prefab_graph_summary.json').write_text(json.dumps(pg_ok))
                        (base / 'audio_runtime_summary.json').write_text(json.dumps(ar_ok))
                        (base / 'audio_runtime/verified.json').write_text(json.dumps(ar_ok))
                        (base / 'animator_runtime_summary.json').write_text(json.dumps(an_ok))
                        (base / 'animator_runtime/verified.json').write_text(json.dumps(an_ok))
                        (base / 'base_graph_summary.json').write_text(json.dumps(bg_ok))
                        (base / 'protocol/verified.json').write_text(json.dumps(pb_ok))
                        bad_bytes = json.dumps(bad).encode('utf-8')
                        (base / fn).write_bytes(bad_bytes)
                        if fn == 'collections_summary.json':
                            (base / 'protocol/verified.json').write_text(
                                json.dumps({**pb_ok, 'collections_sha256': sha(bad_bytes)}))
                        if fn == 'audio_runtime_summary.json':
                            (base / 'audio_runtime/verified.json').write_bytes(bad_bytes)
                        if fn == 'animator_runtime_summary.json':
                            (base / 'animator_runtime/verified.json').write_bytes(bad_bytes)
                        with self.subTest(file=fn, case=idx), self.assertRaisesRegex(ValueError, regex):
                            collect()
                # Reset summaries before mandatory sidecar and type-drift negative checks.
                (base / 'collections_summary.json').write_bytes(col_bytes)
                (base / 'prefab_graph_summary.json').write_text(json.dumps(pg_ok))
                (base / 'audio_runtime_summary.json').write_text(json.dumps(ar_ok))
                (base / 'audio_runtime/verified.json').write_text(json.dumps(ar_ok))
                (base / 'animator_runtime_summary.json').write_text(json.dumps(an_ok))
                (base / 'animator_runtime/verified.json').write_text(json.dumps(an_ok))
                (base / 'base_graph_summary.json').write_text(json.dumps(bg_ok))
                (base / 'protocol/verified.json').write_text(json.dumps(pb_ok))

                for missing in ('field_evidence.csv', 'collections.sqlite3', 'collection_elements.csv'):
                    path = base / missing
                    backup = path.read_bytes()
                    path.unlink()
                    try:
                        with self.subTest(missing=missing), \
                                self.assertRaisesRegex(ValueError, 'Collections catalog/metadata mismatch or errors'):
                            collect()
                    finally:
                        path.write_bytes(backup)
                write_col_sidecars(src=('catalog', 'metadata', '4.6.4', decl_sha, 'stale-ev'))
                with self.subTest(case='col_source_pin'), \
                        self.assertRaisesRegex(ValueError, 'Collections catalog/metadata mismatch or errors'):
                    collect()
                write_col_sidecars(csv_rows=[[10, 'int', 'System.Int32', 'array_or_list', 2, 1, 1, 0, 1]])
                with self.subTest(case='col_csv_count'), \
                        self.assertRaisesRegex(ValueError, 'Collections catalog/metadata mismatch or errors'):
                    collect()
                write_col_sidecars()

                for missing in ('prefab_graph.sqlite3', 'prefab_hierarchy_summary.csv'):
                    path = base / missing
                    backup = path.read_bytes()
                    path.unlink()
                    try:
                        with self.subTest(missing=missing), \
                                self.assertRaisesRegex(ValueError, 'Prefab graph catalog/metadata mismatch or errors'):
                            collect()
                    finally:
                        path.write_bytes(backup)
                write_pg_sidecars(bundles_rows=[
                    (0, 'prefabs/p0', 'p0', 5, 2, 1, 1, 1, 1, 2, 1, 1, 1, 0, 0, 0, 0, 0),
                ])
                with self.subTest(case='pg_db_agg'), \
                        self.assertRaisesRegex(ValueError, 'Prefab graph catalog/metadata mismatch or errors'):
                    collect()
                write_pg_sidecars(csv_rows=[])
                with self.subTest(case='pg_csv_count'), \
                        self.assertRaisesRegex(ValueError, 'Prefab graph catalog/metadata mismatch or errors'):
                    collect()
                write_pg_sidecars()

                for key, drift in (('usm_aligned', True), ('protected_hca', False), ('streaming_sheets', 1.0)):
                    (base / 'audio_runtime/verified.json').write_text(json.dumps({**ar_ok, key: drift}))
                    with self.subTest(audio_drift=key), \
                            self.assertRaisesRegex(ValueError, 'Audio runtime catalog/metadata mismatch or errors'):
                        collect()
                (base / 'audio_runtime/verified.json').write_text(json.dumps(ar_ok))

                (base / 'animator_runtime/verified.json').write_text(json.dumps({**an_ok, 'parity_mismatches': False}))
                with self.subTest(case='animator_drift'), \
                        self.assertRaisesRegex(ValueError, 'Animator runtime catalog/metadata mismatch or errors'):
                    collect()
                (base / 'animator_runtime/verified.json').write_text(json.dumps(an_ok))

                for missing in ('base_graph.sqlite3', 'base_hierarchy_summary.csv',
                                'base_graph/verified.json', 'base_assets.sqlite3'):
                    path = base / missing
                    backup = path.read_bytes()
                    path.unlink()
                    try:
                        with self.subTest(missing=missing), \
                                self.assertRaisesRegex(ValueError, 'Base graph catalog/metadata mismatch or errors'):
                            collect()
                    finally:
                        path.write_bytes(backup)
                write_bg_sidecars(bf_rows=[
                    (0, 'globalgamemanagers.assets', 0, 'h0', 100, 1, 5, 2, 1, 1, 1, 1, 2,
                     1, 1, 1, 0, 0, 0, 1),
                ])
                with self.subTest(case='bg_db_agg'), \
                        self.assertRaisesRegex(ValueError, 'Base graph catalog/metadata mismatch or errors'):
                    collect()
                write_bg_sidecars(obj_types=1)
                with self.subTest(case='bg_obj_types'), \
                        self.assertRaisesRegex(ValueError, 'Base graph catalog/metadata mismatch or errors'):
                    collect()
                write_bg_sidecars(csv_rows=[])
                with self.subTest(case='bg_csv_count'), \
                        self.assertRaisesRegex(ValueError, 'Base graph catalog/metadata mismatch or errors'):
                    collect()
                write_bg_sidecars()

                adb = sqlite3.connect(base / 'assets.sqlite3')
                try:
                    adb.execute('ALTER TABLE bundles DROP COLUMN digest')
                    adb.commit()
                finally:
                    adb.close()
                with self.subTest(case='missing_assets_digest_col'), \
                        self.assertRaisesRegex(ValueError, 'Prefab graph catalog/metadata mismatch or errors'):
                    collect()

    def test_pass12_summaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            decl_sha = sha(b'declarations')
            ev_bytes = b'index,candidate,accepted\n'
            (base / 'field_evidence.csv').write_bytes(ev_bytes)
            ev_sha = sha(ev_bytes)
            schema_sha = sha((Path(__file__).with_name('offline_server') / 'schema.sql').read_bytes())
            (base / 'code.json').write_text(json.dumps(
                dict(version='4.6.4', dmm_metadata_sha256='metadata', dmm_catalog='catalog',
                     methods=2, fields=1, dmm_behaviours=1, scenes=1)))
            (base / 'csharp').mkdir()
            (base / 'csharp/Recovery.dll').write_bytes(b'dll')
            (base / 'csharp/verified.json').write_text(json.dumps(
                dict(metadata='metadata', dll_sha256=sha(b'dll'), checked=264, classes=1,
                     enums=1, rows=1444743, bytes=1)))
            (base / 'declarations.txt').write_bytes(b'declarations')
            (base / 'declarations.json').write_text(json.dumps(
                dict(metadata='metadata', catalog='catalog', methods=2, fields=1,
                     declarations_sha256=decl_sha)))
            assets_db = sqlite3.connect(base / 'assets.sqlite3')
            try:
                assets_db.executescript("""
                    CREATE TABLE source(catalog); INSERT INTO source VALUES('catalog');
                    CREATE TABLE bundles(bundle, objects, digest);
                    CREATE TABLE textures(id);
                    CREATE TABLE layouts(id); INSERT INTO layouts VALUES(1);
                    CREATE TABLE behaviours(bundle, file_id, script_id, hash, n);
                    CREATE TABLE scripts(bundle, id, assembly, class, hash);
                    CREATE VIEW bindings AS SELECT b.*, s.assembly, s.class, 1 AS same_layout
                        FROM behaviours b LEFT JOIN scripts s ON 0;
                """)
                assets_db.executemany('INSERT INTO bundles VALUES(?, 0, ?)',
                                      [('sounds/bgm/b0', 'd0'), ('prefabs/p0', 'p0'),
                                       ('images/i0', 'i0'),
                                       *((f'b{i}', f'd{i}') for i in range(3, 57040))])
                assets_db.commit()
            finally:
                assets_db.close()
            scenes_db = sqlite3.connect(base / 'scenes.sqlite3')
            try:
                scenes_db.executescript("""
                    CREATE TABLE scenes(scene, path, digest);
                    INSERT INTO scenes VALUES(0, 'Assets/Scenes/s0.unity', 'sd0');
                    CREATE TABLE components(scene, id, assembly, class, status);
                    INSERT INTO components VALUES(0, 1, 'Assembly-CSharp', 'C', 'decoded');
                    CREATE TABLE links(id);
                    INSERT INTO links VALUES(1);
                    CREATE TABLE events(scene, source, field, file_id, target_class, method);
                """)
                scenes_db.commit()
            finally:
                scenes_db.close()
            scenes_sha = sha(json.dumps([[0, 'Assets/Scenes/s0.unity', 'sd0']],
                                        separators=(',', ':')).encode('utf-8'))
            (base / 'gameplay').mkdir()
            gp_dll = b'synthetic-gameplay-dll'
            (base / 'gameplay/Gameplay.dll').write_bytes(gp_dll)
            (base / 'gameplay/verified.json').write_text(json.dumps(dict(
                metadata='metadata', assembly=sha(gp_dll), methods=2, scalar_methods=1,
                types_covered=1, numeric_defaults=1, string_defaults=2, all_defaults=3)))
            const_bytes = b'owner,field,type,value\n'
            (base / 'gameplay/constants.csv').write_bytes(const_bytes)
            const_sha = sha(const_bytes)
            (base / 'media_ui_summary.json').write_text(json.dumps(dict(
                catalog='catalog', errors=[], static_bundles=1, atlas_bundles=1, sprites=2,
                ui_bundles=1, ui_controllers=1, battle_controllers=1,
                total_controllers_recovered=2, assets_controller_count=2,
                counts=dict(atlases=dict(textures=1),
                            ui_programs=dict(clips=1, events=1, states=1, transitions=1)))))
            (base / 'battle_trace_summary.json').write_text(json.dumps(dict(
                catalog='catalog', counts=dict(machines=1, clips=1, events=1,
                                               callbacks_dispatched=1))))
            (base / 'ui_trace_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', errors=[], ui_bundles=1,
                ui_controllers=1, static_overlap_controllers=0, total_events=1,
                non_empty_events=1, distinct_methods=1, bundle_direct_matched_calls=1,
                bundle_inherited_only_calls=0, bundle_matched_calls=1,
                global_csharp_matched_calls=0, unmatched_calls=0, traced_default_entries=1,
                traced_trigger_paths=0, dispatched_calls=1,
                unsupported_reasons={'zero-length clip': 0})))
            (base / 'prefab_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', errors=[], bundles=1,
                target_components=1, decoded=1, header_only=0, missing_layout=0,
                unverified_hash=0, game_components=1, game_decoded=1, ui_event_components=0,
                event_calls=0, direct_calls=0, inherited_calls=0, resolved_calls=0,
                null_target_calls=0, unmatched_non_null_calls=0)))
            (base / 'base_assets_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4', errors=[],
                files=1, total_objects=4, monoscripts=1, runtime_init=0,
                scripting_assemblies=1, components=1, decoded=1, header_only=0,
                missing_layout=0, unverified_hash=0, excluded=0, game_components=1,
                game_decoded=1, event_calls=0, direct_calls=0, inherited_calls=0,
                resolved_calls=0, null_target_calls=0, unmatched_non_null_calls=0,
                sprites=0, textures=0, shaders=2, clips=1, animation_events=1,
                controllers=1, parameters=0, states=1, transitions=0)))
            (base / 'audio_video_summary.json').write_text(json.dumps(dict(
                catalog='catalog', version='4.6.4', errors=[], sound_bundles=1,
                streaming_sound_files=1, acf_tables=1, acf_rows=2, sheets=1,
                bundle_sheets=0, streaming_sheets=1, cues=1, waveforms=1,
                unencrypted_hca=1, encrypted_hca=0, other_waveforms=0, anomalies=0,
                table_counts=dict(waveforms=1, crosswalk=1),
                crosswalk=dict(total_rows=1, matched=1, missing=0),
                usm=dict(chunk_count=3, size=96, aligned=1, status='ok'))))
            im_ok = dict(catalog='catalog', version='4.6.4', errors=[], anomalies=[],
                         images_bundles=1, images_sprite_bundles=1, images_sprites=3,
                         images_texture_bundles=1, images_textures=2, texture_parity_mismatches=0,
                         images_monobehaviour_bundles=0, images_monobehaviours=0, images_game_scripts=0,
                         manifest_bundles=57040, manifest_linked_bundles=1, manifest_entity_links=1,
                         manifest_code_literal_bundles=0, manifest_categories={'images': 1, 'other': 57039})
            im_bytes = json.dumps(im_ok).encode('utf-8')
            (base / 'images_manifest_summary.json').write_bytes(im_bytes)
            im_sha = sha(im_bytes)
            (base / 'base_trace_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4', errors=[],
                base_files_with_controllers=1, base_controllers=1, total_clips=1,
                total_events=1, non_empty_events=1, distinct_methods=1,
                file_direct_matched_calls=1, file_inherited_only_calls=0,
                file_matched_calls=1, global_csharp_matched_calls=0, unmatched_calls=0,
                traced_default_entries=1, traced_trigger_paths=0, dispatched_calls=1,
                unsupported_reasons={'zero-length clip': 0})))
            (base / 'api_catalog_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4',
                declarations_sha256=decl_sha, evidence_sha256=ev_sha,
                schema_sha256=schema_sha, errors=[], api_types=2,
                api_fields_total=4, api_fields_direct=1, api_fields_inferred=2,
                api_fields_unresolved=1, api_fields_typed=3, player_state_types=1,
                player_state_fields_total=2, player_state_fields_direct=0,
                player_state_fields_inferred=1, player_state_fields_unresolved=1,
                player_state_fields_typed=1, request_types=1, response_types=1,
                connection_types=1, paired_stems=1, request_response_stems=1,
                total_endpoint_literals=4, gameplay_endpoints=3,
                linked_gameplay_endpoints=2, linked_dto_endpoints=1,
                linked_connection_endpoints=1, linked_controller_only_endpoints=0,
                literal_only_gameplay_endpoints=1, non_gameplay_literals=1,
                save_t_tables=2, delta_fields_total=5, delta_fields_mapped=1,
                delta_fields_normalized_mapped=3, delta_fields_wrapper=1,
                delta_distinct_fields_total=3, delta_distinct_fields_mapped=1,
                delta_distinct_fields_normalized_mapped=2)))
            api_db = sqlite3.connect(base / 'api_catalog.sqlite3')
            try:
                api_db.execute('CREATE TABLE source(catalog, metadata, version, declarations_sha256)')
                api_db.execute('INSERT INTO source VALUES(?,?,?,?)',
                               ('catalog', 'metadata', '4.6.4', decl_sha))
                api_db.commit()
            finally:
                api_db.close()
            (base / 'semantics_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4',
                declarations_sha256=decl_sha, errors=[], sync_define_fields=3,
                sync_define_properties=3, sync_define_methods=3, sync_define_typed=2,
                sync_define_defaults_matched=3, sync_define_families=1,
                sync_define_runtime_known=0, sync_define_names_redacted=0,
                sync_define_families_with_redactions=0, populated_enums=3, enums_audited=3,
                master_tables_scanned=1, master_integer_columns_scanned=3,
                enum_column_matches=3, enum_unique_columns=2, enum_exact_subsets=1,
                enum_extra_db_code_matches=1, enum_disjoint_matches=1,
                relationships_total=2, unresolved_links_total=3,
                unresolved_resolved_alternate_table=2, unresolved_towerenemy_links=2,
                unresolved_orphan_links=1, unresolved_sentinel_links=0,
                gameplay_constants_audited=3)))
            (base / 'ui_wiring_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4', errors=[],
                total_decoded_components=3, scene_decoded_components=1,
                prefab_decoded_components=1, base_decoded_components=1,
                persistent_event_calls=4, persistent_direct_calls=2,
                persistent_inherited_only_calls=1, persistent_resolved_calls=3,
                persistent_null_target_calls=1, persistent_unmatched_non_null_calls=0,
                persistent_edges_stored=4, persistent_edges_filtered=0,
                controller_graph_rows=1, controller_graph_filtered_rows=0,
                controller_graph_filtered_calls=0, distinct_source_classes=1,
                distinct_target_classes=1, total_anim_controllers=3, total_anim_events=3,
                anim_methods_filtered=0, gametext_setter_total=1,
                gametext_setters_stored=1, gametext_setters_filtered=0,
                gametext_setters_filtered_containers=0, gametext_setter_with_guid=0,
                gametext_setter_with_content=0, gametext_setter_gt_matches=0,
                scene_links_total=1, shared_classes_total=1, single_domain_classes=1,
                shared_classes_all_three=0, shared_classes_two_or_more=0)))
            sg_dir = base / 'scene_graph'
            sg_dir.mkdir()
            sg_dll = b'synthetic-scene-graph-dll'
            (sg_dir / 'SceneGraph.dll').write_bytes(sg_dll)
            sg_sha = sha(sg_dll)
            (sg_dir / 'verified.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4',
                dll_sha256=sg_sha, roundtrip_bytes=128, scenes=1, game_objects=2,
                transforms=1, rect_transforms=1, roots=1, max_depth=1, components=3,
                monobehaviours=1, externals=0)))
            (base / 'scene_graph_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4',
                scenes_sha256=scenes_sha, errors=0, scenes=1, total_objects=5,
                unique_object_types=2, game_objects=2, transforms=1, rect_transforms=1,
                components=3, roots=1, max_depth=1, monobehaviours=1,
                decoded_monobehaviours=1, external_entries=0, redacted_game_objects=0,
                redacted_mb_classes=0, redacted_mb_assemblies=0, redacted_scene_paths=0,
                redacted_external_paths=0, read_errors=0, parent_child_mismatches=0,
                cycles=0, component_backref_mismatches=0, monobehaviour_parity_mismatches=0,
                csharp_roundtrip_bytes=128, csharp_verified_scenes=1,
                csharp_verified_nodes=2, csharp_verified_components=3,
                csharp_dll_sha256=sg_sha,
                ui_nodes=dict(Canvas=1, CanvasGroup=1, Camera=0, Animator=1, total=3))))
            (base / 'resource_paths_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4',
                constants_sha256=const_sha, manifest_summary_sha256=im_sha, errors=[],
                templates_total=3, resource_path_templates=3, other_path_templates=0,
                templates_filtered=0, templates_matched=2, templates_unmatched=1,
                templates_parameterized=1, templates_literal=2, bundles_total=57040,
                bundles_matched=2, bundles_already_manifest_linked=1,
                bundles_newly_attributed=1, combined_attributed_bundles=2,
                template_match_rows=3, template_entity_links=1, template_entity_bundles=1)))
            col_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                          declarations_sha256=decl_sha, evidence_sha256=ev_sha, errors=[],
                          accepted_collection_indices=1, ambiguous_collection_indices=0,
                          unmapped_wire_indices=0, skipped_uint8_indices=0,
                          filtered_collection_indices=0, layouts_scanned=1,
                          game_fields_covered=1, api_fields_covered=0,
                          player_state_fields_covered=0, sync_define_fields_covered=1,
                          sync_define_total_typed_with_collections=3, field_uses_matched=2,
                          field_uses_stored=2, field_uses_filtered=0)
            col_bytes = json.dumps(col_ok).encode('utf-8')
            (base / 'collections_summary.json').write_bytes(col_bytes)
            col_db = sqlite3.connect(base / 'collections.sqlite3')
            try:
                col_db.executescript("""
                    CREATE TABLE source(catalog, metadata, version, declarations_sha256, evidence_sha256);
                    CREATE TABLE collection_types(type_index INTEGER PRIMARY KEY, wire_element_type,
                        element_type, container_kind, witness_count, is_accepted);
                    CREATE TABLE collection_field_uses(scope, owner_type, field_name, type_index, element_type);
                """)
                col_db.execute('INSERT INTO source VALUES(?,?,?,?,?)',
                               ('catalog', 'metadata', '4.6.4', decl_sha, ev_sha))
                col_db.execute('INSERT INTO collection_types VALUES(10,"int","System.Int32","array_or_list",1,1)')
                col_db.executemany('INSERT INTO collection_field_uses VALUES(?,?,?,?,?)', [
                    ('assembly_csharp', 'T1', 'f1', 10, 'System.Int32'),
                    ('sync_define', 'S1', 'f2', 10, 'System.Int32'),
                ])
                col_db.commit()
            finally:
                col_db.close()
            with (base / 'collection_elements.csv').open('w', encoding='utf-8-sig', newline='') as f:
                w = csv.writer(f)
                w.writerow(['type_index', 'wire_element_type', 'element_type', 'container_kind',
                            'witness_count', 'game_fields', 'api_fields', 'player_state_fields',
                            'sync_define_fields'])
                w.writerow([10, 'int', 'System.Int32', 'array_or_list', 1, 1, 0, 0, 1])
            pm_sha = sha(json.dumps([[0, 'prefabs/p0', 'p0']], separators=(',', ':')).encode('utf-8'))
            pg_dir = base / 'prefab_graph'
            pg_dir.mkdir()
            pg_dll = b'synthetic-prefab-graph-dll'
            (pg_dir / 'PrefabGraph.dll').write_bytes(pg_dll)
            pg_sha = sha(pg_dll)
            (pg_dir / 'verified.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4',
                dll_sha256=pg_sha, roundtrip_bytes=64, bundles=1, game_objects=2,
                transforms=1, rect_transforms=1, roots=1, max_depth=1, monobehaviours=1,
                target_monobehaviours=1)))
            (base / 'prefab_graph_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4',
                prefabs_manifest_sha256=pm_sha, errors=[], bundles=1,
                script_bearing_bundles=1, zero_go_bundles=0, total_objects=4,
                unique_object_types=1, game_objects=2, transforms=1, rect_transforms=1,
                components=2, roots=1, max_depth=1, monobehaviours=1,
                target_monobehaviours=1, redacted_game_objects=0,
                empty_named_game_objects=0, redacted_bundle_paths=0, read_errors=0,
                parent_child_mismatches=0, cycles=0, component_backref_mismatches=0,
                target_parity_mismatches=0, csharp_dll_sha256=pg_sha,
                csharp_roundtrip_bytes=64, csharp_verified_bundles=1,
                csharp_verified_game_objects=2, csharp_verified_monobehaviours=1,
                ui_nodes=dict(Canvas=1, CanvasGroup=0, Camera=0, Animator=0, total=1))))
            pg_db = sqlite3.connect(base / 'prefab_graph.sqlite3')
            try:
                pg_db.executescript("""
                    CREATE TABLE source(catalog, metadata, version, prefabs_manifest_sha256);
                    CREATE TABLE prefab_bundles(bundle_idx, bundle, digest, total_objects, game_objects,
                        roots, max_depth, transforms, rect_transforms, components, monobehaviours,
                        target_monobehaviours, canvases, canvas_groups, cameras, animators,
                        redacted_game_objects, bundle_redacted);
                    CREATE TABLE object_counts(type_name, count);
                """)
                pg_db.execute('INSERT INTO source VALUES(?,?,?,?)',
                              ('catalog', 'metadata', '4.6.4', pm_sha))
                pg_db.execute('INSERT INTO prefab_bundles VALUES(0,"prefabs/p0","p0",4,2,1,1,1,1,2,1,1,1,0,0,0,0,0)')
                pg_db.execute('INSERT INTO object_counts VALUES("GameObject", 2)')
                pg_db.commit()
            finally:
                pg_db.close()
            with (base / 'prefab_hierarchy_summary.csv').open('w', encoding='utf-8', newline='') as f:
                w = csv.writer(f)
                w.writerow(['bundle_idx', 'bundle', 'total_objects', 'game_objects', 'roots',
                            'max_depth', 'transforms', 'rect_transforms', 'monobehaviours',
                            'target_monobehaviours', 'redacted_game_objects'])
                w.writerow([0, 'prefabs/p0', 4, 2, 1, 1, 1, 1, 1, 1, 0])
            ar_dir = base / 'audio_runtime'
            ar_dir.mkdir()
            ar_dll = b'synthetic-audio-runtime-dll'
            (ar_dir / 'AudioVideoRuntime.dll').write_bytes(ar_dll)
            ar_sha = sha(ar_dll)
            ar_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4', errors=[],
                         dll_sha256=ar_sha, acf_tables=1, acf_rows=2, streaming_sheets=1,
                         streaming_cues=1, streaming_waveforms=1, plain_hca=1, protected_hca=0,
                         bundle_files=1, bundle_sheets=0, bundle_cues=0, bundle_waveforms=0,
                         bundle_plain_hca=0, bundle_protected_hca=0, bundle_anomalies=0,
                         total_sheets=1, total_cues=1, total_waveforms=1,
                         hca_header_crc_ok=1, hca_header_crc_bad=0,
                         usm_size=96, usm_chunks=3, usm_aligned=1, usm_streams=1,
                         usm_chunk_groups=1, usm_hca_ciph=0, usm_hca_frames=2,
                         usm_hca_frame_crc_ok=2, usm_hca_frame_crc_bad=0,
                         usm_vp9_frames=2, usm_vp9_intra_frames=1, usm_vp9_inter_frames=1,
                         usm_vp9_width=1600, usm_vp9_height=900, usm_vp9_errors=0,
                         pcm_waveforms_decoded=1, pcm_usm_frames_decoded=2,
                         pcm_total_frames_decoded=3, pcm_total_samples_decoded=4096,
                         pcm_non_silent_waveforms=1, pcm_usm_non_silent=1,
                         pcm_decode_errors=0, pcm_non_finite_samples=0,
                         pcm_digest='a' * 64, parity_mismatches=0)
            (ar_dir / 'verified.json').write_text(json.dumps(ar_ok))
            (base / 'audio_runtime_summary.json').write_text(json.dumps(ar_ok))
            (base / 'extracted').mkdir()
            meta_db_bytes = b'synthetic-metadata-db'
            (base / 'extracted/metadata.sqlite3').write_bytes(meta_db_bytes)
            pb_dir = base / 'protocol'
            pb_dir.mkdir()
            pb_dll = b'synthetic-protocol-dll'
            (pb_dir / 'Protocol.dll').write_bytes(pb_dll)
            (pb_dir / 'verified.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4',
                declarations_sha256=decl_sha, collections_sha256=sha(col_bytes),
                metadata_db_sha256=sha(meta_db_bytes), errors=[], dll_sha256=sha(pb_dll),
                api_classes=2, player_state_classes=1, sync_define_classes=1,
                companion_classes=1, companion_enums=1, total_classes=5,
                compiler_generated_skipped=0, total_fields=7, typed_fields=6,
                scalar_string_fields=2, dto_ref_fields=1, typed_array_fields=2,
                enum_fields=1, opaque_json_fields=1, sync_define_fields_emitted=3,
                sync_define_typed_fields=3, sync_define_redacted_omitted=0,
                sync_define_filtered_omitted=0, registered_endpoints=2,
                verified_endpoints=2, registered_delta_channels=3,
                verified_delta_channels=3, roundtrip_verified_classes=5,
                roundtrip_verified_fields=7, roundtrip_verified_dto_refs=1,
                roundtrip_verified_arrays=2, roundtrip_verified_opaque=1,
                roundtrip_verified_enums=1, json_property_names_verified=7)))
            an_dir = base / 'animator_runtime'
            an_dir.mkdir()
            an_dll = b'synthetic-animator-runtime-dll'
            (an_dir / 'AnimatorRuntime.dll').write_bytes(an_dll)
            an_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4', errors=[],
                         dll_sha256=sha(an_dll), roundtrip_bytes=128, total_controllers=3,
                         total_clips=3, total_events=3, total_dispatched=3,
                         redacted_strings=0, distinct_redactions=0, parity_mismatches=0,
                         battle=dict(bundles=1, bundles_with_controllers=1, machines=1, clips=1,
                                     events=1, character_attempts=1, character_executed=1,
                                     command_attempts=0, command_executed=0, automatic_exits=0,
                                     conditional_exits=0, callbacks_dispatched=1),
                         ui=dict(bundles=1, controllers=1, clips=1, events=1, non_empty_events=1,
                                 any_state_edges=0, traced_default_entries=1, traced_trigger_paths=0,
                                 automatic_exits=0, conditional_exits=0, dispatched_calls=1,
                                 distinct_methods=1, unsupported=0),
                         base=dict(bundles=1, controllers=1, clips=1, events=1, non_empty_events=1,
                                   any_state_edges=0, traced_default_entries=1, traced_trigger_paths=0,
                                   automatic_exits=0, conditional_exits=0, dispatched_calls=1,
                                   distinct_methods=1, unsupported=0))
            (an_dir / 'verified.json').write_text(json.dumps(an_ok))
            (base / 'animator_runtime_summary.json').write_text(json.dumps(an_ok))
            ba_db = sqlite3.connect(base / 'base_assets.sqlite3')
            try:
                ba_db.execute('CREATE TABLE files(file, sha256)')
                ba_db.execute('INSERT INTO files VALUES("globalgamemanagers.assets", "h0")')
                ba_db.commit()
            finally:
                ba_db.close()
            bm_sha = sha(json.dumps([[0, 'globalgamemanagers.assets', 'h0']],
                                    separators=(',', ':')).encode('utf-8'))
            bg_dir = base / 'base_graph'
            bg_dir.mkdir()
            bg_dll = b'synthetic-base-graph-dll'
            (bg_dir / 'BaseGraph.dll').write_bytes(bg_dll)
            bg_sha = sha(bg_dll)
            (bg_dir / 'verified.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4',
                base_manifest_sha256=bm_sha, dll_sha256=bg_sha, roundtrip_bytes=64,
                files=1, game_objects=2, transforms=1, rect_transforms=1, roots=1,
                max_depth=1, components=2, monobehaviours=1, externals=1)))
            (base / 'base_graph_summary.json').write_text(json.dumps(dict(
                catalog='catalog', metadata='metadata', version='4.6.4',
                base_manifest_sha256=bm_sha, errors=[], allowlisted_files=1,
                binary_files=1, json_manifests=0, total_objects=4,
                unique_object_types=1, game_objects=2, transforms=1,
                rect_transforms=1, components=2, roots=1, max_depth=1,
                monobehaviours=1, decoded_monobehaviours=1,
                ui_nodes=dict(Canvas=1, CanvasGroup=0, Camera=1, Animator=0, total=2),
                external_entries=1, redacted_files=0, redacted_game_objects=0,
                redacted_mb_assemblies=0, redacted_mb_classes=0, redacted_externals=0,
                csharp_dll_sha256=bg_sha, csharp_roundtrip_bytes=64,
                csharp_verified_files=1, csharp_verified_game_objects=2,
                csharp_verified_monobehaviours=1, read_errors=0,
                parent_child_mismatches=0, cycles=0, component_backref_mismatches=0,
                monobehaviour_parity_mismatches=0)))
            bg_db = sqlite3.connect(base / 'base_graph.sqlite3')
            try:
                bg_db.executescript("""
                    CREATE TABLE source(catalog, metadata, version, base_manifest_sha256);
                    CREATE TABLE base_files(file_idx INTEGER PRIMARY KEY, file, file_redacted,
                        sha256, bytes, is_binary, total_objects, game_objects, roots,
                        max_depth, transforms, rect_transforms, components, monobehaviours,
                        decoded_monobehaviours, canvases, canvas_groups, cameras, animators,
                        external_count);
                    CREATE TABLE object_counts(file_idx, type_name, count);
                """)
                bg_db.execute('INSERT INTO source VALUES(?,?,?,?)',
                              ('catalog', 'metadata', '4.6.4', bm_sha))
                bg_db.execute('INSERT INTO base_files VALUES(0,"globalgamemanagers.assets",0,"h0",100,1,4,2,1,1,1,1,2,1,1,1,0,1,0,1)')
                bg_db.execute('INSERT INTO object_counts VALUES(0, "GameObject", 2)')
                bg_db.commit()
            finally:
                bg_db.close()
            with (base / 'base_hierarchy_summary.csv').open('w', encoding='utf-8', newline='') as f:
                w = csv.writer(f)
                w.writerow(['file_idx', 'file', 'file_redacted', 'sha256', 'bytes',
                            'is_binary', 'total_objects', 'game_objects', 'roots', 'max_depth',
                            'transforms', 'rect_transforms', 'components', 'monobehaviours',
                            'decoded_monobehaviours', 'canvases', 'canvas_groups', 'cameras',
                            'animators', 'external_count'])
                w.writerow([0, 'globalgamemanagers.assets', 0, 'h0', 100, 1, 4, 2, 1, 1, 1, 1, 2,
                            1, 1, 1, 0, 1, 0, 1])

            dep_cat, dep_snap = 'b' * 64, 'c' * 64
            master_db_path = base / 'disgaea.sqlite3'
            mdb = sqlite3.connect(master_db_path)
            try:
                mdb.execute('CREATE TABLE metadata(key PRIMARY KEY, value)')
                mdb.executemany('INSERT INTO metadata VALUES(?,?)', [
                    ('catalog_sha256', dep_cat), ('snapshot_sha256', dep_snap), ('version', '4.6.4'),
                ])
                mdb.commit()
            finally:
                mdb.close()

            us_dir = base / 'ui_scene_runtime'
            us_dir.mkdir()
            us_dll = b'synthetic-ui-scene-runtime-dll'
            (us_dir / 'UiSceneRuntime.dll').write_bytes(us_dll)
            us_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                         scenes_sha256=scenes_sha, base_manifest_sha256=bm_sha,
                         prefabs_manifest_sha256=pm_sha,
                         dll_sha256=sha(us_dll), errors=[], roundtrip_bytes=256,
                         containers=2, scenes=1, base_binary_files=1, game_objects=4,
                         transforms=2, rect_transforms=2, components=5, ui_nodes_total=5,
                         canvases=2, canvas_groups=1, cameras=1, animators=1,
                         root_canvases=1, nested_canvases=1, override_sorting_canvases=1,
                         nested_override_sorting_canvases=1, active_self_count=3,
                         active_in_hierarchy_count=2, inactive_by_ancestor_count=1,
                         layout_rects_solved=2, layout_positive_area_rects=2,
                         layout_zero_or_neg_area_rects=0, layout_non_finite=0,
                         canvas_groups_non_finite_alpha=0, canvas_groups_blocking=1,
                         canvas_groups_non_interactable=0, stored_event_edges_total=4,
                         evaluated_event_edges=2,
                         scene_event_edges=1, prefab_event_edges=2, base_event_edges=1,
                         bound_local_targets=1, null_event_targets=1,
                         external_event_targets=0, missing_local_targets=0,
                         reachable_bound_events=1, inactive_or_blocked_events=0,
                         redacted_strings=1, redacted_by_field={'object_name': 1},
                         parity_mismatches=0)
            (us_dir / 'verified.json').write_text(json.dumps(us_ok))
            (base / 'ui_scene_runtime_summary.json').write_text(json.dumps(us_ok))

            asr_dir = base / 'asset_runtime'
            asr_dir.mkdir()
            asr_dll = b'synthetic-asset-runtime-dll'
            (asr_dir / 'AssetCatalogRuntime.dll').write_bytes(asr_dll)
            asr_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                          constants_sha256=const_sha, manifest_summary_sha256=im_sha,
                          dependency_catalog=dep_cat, dependency_snapshot=dep_snap,
                          dll_sha256=sha(asr_dll), errors=[], roundtrip_bytes=512,
                          bundles_total=57040, dependency_edges=4, dag_active_nodes=3,
                          dag_cycles=0, dag_unordered_nodes=0, duplicate_edges=0,
                          missing_dep_sources=0, missing_dep_targets=0,
                          out_dep_mismatches=0, in_dep_mismatches=0,
                          max_transitive_deps=2, max_transitive_bytes=1024,
                          templates_total=3, templates_matched=1, bundles_matched=1,
                          template_match_rows=2, source_templates_matched=2,
                          source_bundles_matched=2, source_template_match_rows=3,
                          redacted_bundle_paths=1, redacted_templates=1,
                          redacted_matched_templates=1, redacted_only_matched_templates=1,
                          redacted_matched_bundles=1, redacted_template_match_rows=1,
                          redacted_asset_labels=0, asset_label_redactions={},
                          sprites_total=6, atlas_sprites=2, image_sprites=3, static_sprites=1,
                          non_finite_sprites=0, invalid_dim_sprites=0,
                          textures_total=4, atlas_textures=1, image_textures=2, static_textures=1,
                          empty_legacy_atlas_textures=0, invalid_dim_textures=0,
                          fonts_total=1, glyphs_total=10, shaders_total=3, static_shaders=1,
                          base_shaders=2, shader_properties_total=5, static_shader_properties=2,
                          base_shader_properties=3, parity_mismatches=0)
            (asr_dir / 'verified.json').write_text(json.dumps(asr_ok))
            (base / 'asset_runtime_summary.json').write_text(json.dumps(asr_ok))

            mr_dir = base / 'master_runtime'
            mr_dir.mkdir()
            mr_dll = b'synthetic-master-runtime-dll'
            (mr_dir / 'MasterRuntime.dll').write_bytes(mr_dll)
            mr_ok = dict(catalog='catalog', metadata='metadata', version='4.6.4',
                         declarations_sha256=decl_sha, schema_sha256=schema_sha,
                         dll_sha256=sha(mr_dll), errors=[], roundtrip_bytes=1024,
                         master_tables=265, populated_master_tables=261,
                         master_rows=1444743, master_bundle_lists=264,
                         populated_master_bundle_lists=261, empty_master_bundle_lists=3,
                         master_tables_without_lists=1, master_bundle_rows=1444743,
                         relationships=2, historical_relationships=1,
                         inferred_relationships=1, towerenemy_relationships=1,
                         rel_checks=2, rel_mismatches=0, rel_rows=10,
                         rel_target_tables=2, rel_target_ids=5, resolved_links=5,
                         empty_links=2, unresolved_links=3, towerenemy_resolved=2,
                         orphan_links=1, sentinel_links=0, resolved_with_alternates=7,
                         distinct_resolved_ids=5, enum_checks=3, enum_exact_subsets=1,
                         enum_extra_db_codes=1, enum_disjoint=1, enum_mismatches=0,
                         save_tables=2, save_columns=4, save_indexes=1,
                         delta_channels=3, delta_exact=1, delta_plural=1, delta_id_ref=1,
                         delta_save_tables=2, missing_save_tables=0, all_defaults=3,
                         numeric_defaults=1, string_defaults=2, redacted_string_defaults=1,
                         redacted_strings=1, distinct_redactions=1,
                         redacted_by_field={'constant_values': 1}, parity_mismatches=0)
            (mr_dir / 'verified.json').write_text(json.dumps(mr_ok))
            (base / 'master_runtime_summary.json').write_text(json.dumps(mr_ok))

            with patch('recovery_progress.DEST', base), patch('recovery_progress.OUT', base), \
                    patch('recovery_progress.MASTER_DB', master_db_path), \
                    patch('recovery_progress.callback_map',
                          return_value=dict(direct_calls=0, inherited_calls=0, resolved_calls=0,
                                            null_target_calls=0)):
                result = collect(require_all=True)
                self.assertEqual(result['audio_runtime']['pcm_total_samples_decoded'], 4096)
                self.assertEqual(result['ui_scene_runtime']['reachable_bound_events'], 1)
                self.assertEqual(result['asset_runtime']['dependency_edges'], 4)
                self.assertEqual(result['master_runtime']['resolved_with_alternates'], 7)

                for rel in ('ui_scene_runtime_summary.json', 'asset_runtime_summary.json',
                            'master_runtime_summary.json'):
                    target = base / rel
                    backup = target.read_bytes()
                    target.unlink()
                    try:
                        with self.subTest(missing_required=rel), \
                                self.assertRaisesRegex(ValueError, 'Missing required recovery summary'):
                            collect(require_all=True)
                    finally:
                        target.write_bytes(backup)

                pass12_checks = (
                    ('ui_scene_runtime_summary.json', 'ui_scene_runtime/verified.json', us_ok,
                     'UI scene runtime catalog/metadata mismatch or errors', [
                         {**us_ok, 'dll_sha256': '0' * 64},
                         {**us_ok, 'errors': ['x']},
                         {**us_ok, 'parity_mismatches': False},
                         {**us_ok, 'layout_non_finite': 1},
                         {**us_ok, 'missing_local_targets': 1},
                         {**us_ok, 'redacted_by_field': {'object_name': 2}},
                         {**us_ok, 'game_objects': 5},
                         {**us_ok, 'stored_event_edges_total': 5},
                         {**us_ok, 'evaluated_event_edges': 3},
                         {**us_ok, 'base_manifest_sha256': '0' * 64},
                         {**us_ok, 'prefabs_manifest_sha256': '0' * 64},
                     ]),
                    ('asset_runtime_summary.json', 'asset_runtime/verified.json', asr_ok,
                     'Asset catalog runtime catalog/metadata mismatch or errors', [
                         {**asr_ok, 'dll_sha256': '0' * 64},
                         {**asr_ok, 'errors': ['x']},
                         {**asr_ok, 'parity_mismatches': False},
                         {**asr_ok, 'dag_cycles': 1},
                         {**asr_ok, 'invalid_dim_sprites': 1},
                         {**asr_ok, 'asset_label_redactions': {'label': 1}},
                         {**asr_ok, 'dependency_snapshot': '0' * 64},
                         {**asr_ok, 'source_bundles_matched': 3},
                         {**asr_ok, 'atlas_sprites': 3},
                         {**asr_ok, 'image_textures': 1},
                         {**asr_ok, 'base_shaders': 1},
                     ]),
                    ('master_runtime_summary.json', 'master_runtime/verified.json', mr_ok,
                     'Master runtime catalog/metadata mismatch or errors', [
                         {**mr_ok, 'dll_sha256': '0' * 64},
                         {**mr_ok, 'errors': ['x']},
                         {**mr_ok, 'parity_mismatches': False},
                         {**mr_ok, 'rel_mismatches': 1},
                         {**mr_ok, 'enum_mismatches': 1},
                         {**mr_ok, 'missing_save_tables': 1},
                         {**mr_ok, 'redacted_by_field': {'constant_values': 2}},
                         {**mr_ok, 'towerenemy_resolved': 1},
                         {**mr_ok, 'save_tables': 3},
                         {**mr_ok, 'all_defaults': 4},
                     ]),
                )
                for sum_rel, ver_rel, ok_obj, regex, bad_list in pass12_checks:
                    for idx, bad in enumerate(bad_list):
                        (base / sum_rel).write_text(json.dumps(bad))
                        (base / ver_rel).write_text(json.dumps(bad))
                        with self.subTest(file=sum_rel, case=idx), self.assertRaisesRegex(ValueError, regex):
                            collect(require_all=True)
                    (base / sum_rel).write_text(json.dumps(ok_obj))
                    (base / ver_rel).write_text(json.dumps(ok_obj))

                for missing in ('gameplay/constants.csv', 'disgaea.sqlite3'):
                    path = base / missing
                    backup = path.read_bytes()
                    path.unlink()
                    try:
                        with self.subTest(missing_pin=missing), \
                                self.assertRaisesRegex(ValueError, 'Asset catalog runtime catalog/metadata mismatch or errors'):
                            collect(require_all=True)
                    finally:
                        path.write_bytes(backup)

    def test_check_progress_rejects_stale_recovery_rows(self):
        import check_progress
        repo = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for name in ('README.md', 'RECOVERY.md', 'progress_and_recomp_audit.md'):
                (base / name).write_text((repo / name).read_text(encoding='utf-8'), encoding='utf-8')
            self.assertIn('Pass 12 80.10%', check_progress.verify_docs(base))
            clean = (base / 'RECOVERY.md').read_text(encoding='utf-8')
            for stale in (
                '(Decomp Expansion Pass 11)',
                '[Pass 11 progress and recompilation audit]',
                '| Pure C# CRIWARE + UnityFS runtime (`AudioVideoRuntime.dll` v2) | 2,865 bundles / 1,471 sheets / 19,472 HCA CRCs / 6,345 USM CRCs / 4,059 VP9 headers | 100% |',
                'AudioVideoRuntime.dll` v2',
                '87,314 edges (`1,367` reachable)',
            ):
                (base / 'RECOVERY.md').write_text(clean + '\n' + stale + '\n', encoding='utf-8')
                with self.subTest(stale=stale), self.assertRaises(SystemExit):
                    check_progress.verify_docs(base)

    def test_default_totals(self):
        self.assertEqual(default_counts(dict(numeric_defaults=3))['all_defaults'], 3)
        checks = dict(numeric_defaults=3, string_defaults=4, all_defaults=7, legacy_numeric_defaults=2)
        self.assertEqual(default_counts(checks)['legacy_numeric_defaults'], 2)
        with self.assertRaisesRegex(ValueError, 'default count mismatch'):
            default_counts(dict(checks, all_defaults=6))

    def test_callback_map(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            ATTACH DATABASE ':memory:' AS meta;
            ATTACH DATABASE ':memory:' AS scenes;
            CREATE TABLE meta.types(id, full_name);
            INSERT INTO meta.types VALUES(5, 'Base'), (6, 'Child');
            CREATE TABLE meta.methods(type_id, name);
            INSERT INTO meta.methods VALUES(6, 'Direct'), (5, 'BaseOnly'),
                                           (5, 'Both'), (6, 'Both'), (6, 'Both');
            CREATE TABLE scenes.scenes(scene, path);
            INSERT INTO scenes.scenes VALUES(1, 'sample');
            CREATE TABLE components(scene, id, class);
            INSERT INTO components VALUES(1, 2, 'Button');
            CREATE TABLE events(scene, source, field, target_class, method);
            INSERT INTO events VALUES(1, 2, 'click.m_PersistentCalls', 'Child', 'Direct'),
                                     (1, 2, 'click.m_PersistentCalls', 'Child', 'BaseOnly'),
                                     (1, 2, 'click.m_PersistentCalls', 'Child', 'Both'),
                                     (1, 2, 'click.m_PersistentCalls', 'Child', 'Both'),
                                     (1, 2, 'click.m_PersistentCalls', NULL, 'Direct');
        """)
        with tempfile.TemporaryDirectory() as directory, patch('recovery_progress.DEST', Path(directory)), \
                patch('recovery_progress.callback_metadata', return_value=Metadata(fixture())):
            counts = callback_map(db, 'synthetic')
            with (Path(directory) / 'callbacks.csv').open(encoding='utf-8-sig', newline='') as stream:
                both, = (r for r in csv.DictReader(stream) if r['method'] == 'Both')
        self.assertEqual((both['calls'], both['direct_declarations'], both['inherited_declarations']),
                         ('2', '2', '1'))
        self.assertEqual(counts, dict(direct_calls=3, inherited_calls=1, resolved_calls=4,
                                      null_target_calls=1))


class RecoveryTests(unittest.TestCase):
    def test_sanitized_code(self):
        self.assertEqual(identifier('class'), '@class')
        for invalid in ['a b', 'a;', '0bad', 'foo\n', 'x.y', 'foo()']:
            with self.assertRaises(ValueError):
                identifier(invalid)

    def test_record_array(self):
        row = node('Row', 'data', node('int', 'id'), node('UInt8', 'flag', flags=0x4000))
        models = {}
        cs, read, write = describe(node('Row', 'list', node('Array', 'Array', row)), models)
        self.assertEqual(cs, '@Row[]')
        self.assertIn('r.Many', read)
        self.assertIn('item.Write(w)', write)
        self.assertEqual(models['@Row'][1][2], 'r.ReadAlignedByte()')
        with self.assertRaises(ValueError):
            describe(node('Row', 'data', node('string', 'id')), models)

    def test_padded_name(self):
        for size in range(9):
            data = bytes(28) + struct.pack('<I', size) + b'a' * size + bytes(-size % 4)
            self.assertEqual(payload(data + bytes(4)), bytes(4))
            with self.assertRaises(ValueError):
                payload(data)

    def test_event_and_object_edges(self):
        local = {'m_FileID': 0, 'm_PathID': 21}
        data = {'actions': [{'m_Target': local, 'm_MethodName': 'OnPress'}],
                'icon': {'m_FileID': 2, 'm_PathID': -1}, 'missing': dict(local, m_PathID=0)}
        self.assertEqual(list(connections(data)),
                         [('actions[0]', 0, 21, 'OnPress'), ('icon', 2, -1, '')])

    def test_conflicting_evidence(self):
        self.assertEqual(unique_types({1: {'A': {}, 'B': {}}, 2: {'C': {}}}), {2: 'C'})

    def test_auto_property(self):
        with sqlite3.connect(':memory:') as db:
            db.executescript('CREATE TABLE scripts(class,assembly,hash); CREATE TABLE layouts(hash,nodes);')
            evidence = field_evidence(Metadata(fixture()), db)
            self.assertEqual(evidence[999]['System.Int32'], {'auto-property'})

    def test_layout_round_trip(self):
        data = [dict(m_Level=i, m_Type=t, m_Name=n, m_ByteSize=4, m_Version=1,
                     m_TypeFlags=0, m_Index=i, m_MetaFlag=0x4000, m_RefTypeHash=0)
                for i, (t, n) in enumerate([('Row', 'Base'), ('int', 'value')])]
        tree = TypeTreeNode.from_list(data)
        copy = TypeTreeNode.from_list(json.loads(layout(tree)))
        self.assertEqual(copy.m_Children[0].m_Name, 'value')
        self.assertEqual(copy.m_Children[0].m_MetaFlag, 0x4000)


if __name__ == '__main__':
    unittest.main()
