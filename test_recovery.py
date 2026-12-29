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
from metadata_extract import Metadata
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
        self.db.execute('DELETE FROM layouts')
        self.db.execute('INSERT INTO layouts VALUES(1,?)', (json.dumps(nodes),))
        return field_evidence(self.meta, self.db)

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
