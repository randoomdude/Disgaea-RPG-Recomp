"""Offline protocol fixtures and installed snapshot parity checks."""
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import recover_api_catalog as api
import recover_protocol as protocol
from test_ui_trace import metadata as raw_metadata


def empty_verified():
    names = (*protocol.CHECK_COUNTS, *protocol.FIELD_COUNTS, *protocol.VERIFIED_COUNTS,
             'api_classes', 'player_state_classes', 'sync_define_classes', 'companion_classes')
    return dict(dict.fromkeys(names, 0), errors=[], dll_sha256=sha256(b'').hexdigest())


class ProtocolTests(unittest.TestCase):
    def test_clean_import(self):
        subprocess.run([sys.executable, '-B', '-c',
                        "import sys, recover_protocol; assert 'UnityPy' not in sys.modules"],
                       check=True, cwd=Path(protocol.__file__).parent)

    def test_identifiers_and_shadowing(self):
        self.assertEqual(protocol.identifier('Api', '1.T+class'), 'Api_1_T_class')
        names = ['class', 'class', 'class_1', 'a-b', 'a b', '9', 'Example']
        fields = [(i, name, 'Type#3', 'System.String') for i, name in enumerate(names)]
        source = protocol.emit_class('Field_Example', fields, {}, {}, Counter())
        self.assertEqual(re.findall(r'JsonPropertyName\("([^"]+)"\)', source),
                         ['class', 'class_1', 'class_1_2', 'a-b', 'a b', '9', 'Example'])
        self.assertEqual(re.findall(r'public string (\w+) ', source),
                         ['Field_class', 'Field_class_1', 'Field_class_1_2', 'Field_a_b',
                          'Field_a_b_4', 'Field_9', 'Field_Example_6'])

    def test_field_types(self):
        siblings = {'Example.Nested': 'Api_Example_Nested_10'}
        collections = {31: 'Example.Nested'}
        for name, mapped in zip('Int32 Int64 UInt32 UInt64 Single Double Boolean Byte SByte Int16 '
                                'UInt16 Char String DateTime'.split(),
                                'int long uint ulong float double bool byte sbyte short ushort char '
                                'string DateTime'.split(), strict=True):
            elem = 'System.' + name
            self.assertEqual(protocol.field_type(elem, 'Type#31', siblings, collections),
                             (mapped, 'scalar_string_fields', None))
            self.assertEqual(protocol.field_type(None, 'Type#1', siblings, {1: elem}),
                             (mapped + '[]', 'typed_array_fields', elem))
        self.assertEqual(protocol.field_type('Example.Nested', 'Type#31', siblings, collections),
                         ('Api_Example_Nested_10', 'dto_ref_fields', None))
        self.assertEqual(protocol.field_type(None, 'Type#31', siblings, collections),
                         ('Api_Example_Nested_10[]', 'typed_array_fields', 'Example.Nested'))
        for name in ('Type#31', 'UnityEngine.GameObject', 'System.Object', 'External.Enum'):
            self.assertEqual(protocol.field_type(name, 'Type#31', siblings, collections),
                             (protocol.OPAQUE, 'opaque_json_fields', None))

    def test_external_and_unmapped_arrays_remain_opaque(self):
        collections = {1: 'External.Enum', 2: 'AppGuard.Flag', 3: 'Token', 4: 'Example.Key'}
        fields = [(i, f'item{i}', f'Type#{i}', None) for i in range(5)]
        stats = Counter()
        source = protocol.emit_class('Outer', fields, {}, collections, stats)
        self.assertEqual(stats, {'opaque_json_fields': 5})
        self.assertEqual(source.count('public System.Text.Json.JsonElement?'), 5)
        self.assertEqual(re.findall(r'// (.*)', source), [
            'raw: Type#0', 'element: External.Enum', 'raw: Type#2', 'raw: Type#3', 'raw: Type#4'])

    def test_generation_omits_redactions_and_uses_forward_references(self):
        groups = {'api': [(1, 'Outer', [(0, 'child', 'Type#5', 'Inner')]),
                          (2, 'Outer+<Closure>', []), (3, 'HiddenList`1', []), (4, 'AppGuard.Flag', [])],
                  'player_state': [(5, 'Inner', [(0, 'self', 'Type#5', 'Inner')])]}
        audit = [(1, 'privateName', 73, 'PrivateType', 1, 0),
                 (2, 'maskedValue', 74, 'RedactedType', 0, 1),
                 (3, 'user_key', 75, 'System.String', 0, 0),
                 (4, 'session', 76, None, 0, 0), (5, 'visible', 77, None, 0, 0)]
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            stats = protocol.generate(stage, {}, groups, audit, {})
            protocol.validate_sources(stage)
            sources = [(stage / name).read_text(encoding='utf-8') for name in protocol.SOURCES]
            self.assertIn('public State_Inner_5 Field_child', sources[0])
            self.assertIn('public State_Inner_5 Field_self', sources[1])
            self.assertIn('// raw: Type#77', sources[2])
            self.assertIn('JsonElement? Field_visible', sources[2])
            for text in ('privateName', 'PrivateType', 'maskedValue', 'RedactedType',
                         'user_key', 'session', 'Closure', 'HiddenList', 'AppGuard'):
                self.assertNotIn(text, ''.join(sources))
            self.assertEqual(stats['sync_define_redacted_omitted'], 2)
            self.assertEqual(stats['sync_define_filtered_omitted'], 2)
            self.assertEqual(stats['sync_define_fields_emitted'], 1)
            self.assertEqual(stats['compiler_generated_skipped'], 2)
            self.assertEqual(stats['total_classes'], 3)
            self.assertEqual(stats['typed_fields'], 2)
            self.assertEqual(stats['opaque_json_fields'], 1)

    def test_reject_unsafe_outputs(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, USERNAME='LocalExample', USER='ShellExample'), \
                patch.object(Path, 'home', return_value=Path('HomeExample')), \
                patch('getpass.getuser', return_value='LoginExample'):
            stage = Path(tmp)
            for name in (*protocol.SOURCES, protocol.DLL):
                (stage / name).write_bytes(b'')
            for bad in (r'C:\folder', 'D:/thing', r'\\host\share', '//host/share', '/tmp',
                        '/var/log/app', 'localEXAMPLE', 'loginEXAMPLE', 'Token', 'AppGuard', 'AES', 'buy_stone',
                        'RSA', 'name_key', 'ssl_value', 'pay'):
                for name in protocol.SOURCES:
                    path = stage / name
                    for label in ('resolved', 'raw', 'element'):
                        path.write_text(f'    // {label}: {bad}')
                        with self.subTest(name=name, label=label, bad=bad), self.assertRaises(ValueError):
                            protocol.validate_sources(stage)
                    path.write_bytes(b'')
                for key in ('version', 'collections_sha256', 'declarations_sha256', 'metadata_db_sha256'):
                    stats = dict(empty_verified(), **{key: bad})
                    (stage / protocol.VERIFIED).write_text(json.dumps(stats))
                    with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                        protocol.validate_verified(stage, stats)

    def test_verified_rejects_nested_numeric_type_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            (stage / protocol.DLL).write_bytes(b'')
            stats = dict(empty_verified(), counts=[{'values': [0, 1]}])
            path = stage / protocol.VERIFIED
            path.write_text(json.dumps(stats))
            protocol.validate_verified(stage, stats)
            for values in ([False, 1], [0, True], [0.0, 1], [0, 1.0]):
                path.write_text(json.dumps(dict(stats, counts=[{'values': values}])))
                with self.subTest(values=values), self.assertRaisesRegex(ValueError, 'Invalid protocol verification'):
                    protocol.validate_verified(stage, stats)
            for key in ('verified_endpoints', 'verified_delta_channels', 'roundtrip_verified_enums',
                        'enum_fields', 'companion_classes'):
                for value in (1, False, 0.0):
                    altered = dict(stats, **{key: value})
                    path.write_text(json.dumps(altered))
                    with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                        protocol.validate_verified(stage, altered)


class RoundTripFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.stage = Path(tmp.name)
        groups = {'api': [(1, 'Outer', [(0, 'child-node', 'Type#2', 'Inner'),
                                        (1, 'children', 'Type#6', None)])],
                  'player_state': [(2, 'Inner', [(0, 'self', 'Type#2', 'Inner'),
                                                 (1, 'label', 'Type#3', 'System.String'),
                                                 (2, 'when', 'Type#4', 'System.DateTime'),
                                                 (3, 'data', 'Type#5', None),
                                                 (4, 'selves', 'Type#6', None),
                                                 (5, 'dates', 'Type#7', None)])]}
        collections = {5: 'External.Enum', 6: 'Inner', 7: 'System.DateTime',
                       8: 'System.Int32', 9: 'System.UInt64', 10: 'System.String', 11: 'System.Byte'}
        audit = [(i, name, i, None, 0, 0) for i, name in enumerate(
            ('integers', 'large', 'labels', 'bytes', 'unknown'), 8)]
        # Capture the deserialized values in the temporary fixture for independent assertions.
        check = protocol.CHECK.replace(
            '    Verify(type, instance, copy, doc.RootElement, 0);',
            '    Verify(type, instance, copy, doc.RootElement, 0);\n'
            '    File.WriteAllText(type.Name + ".json", JsonSerializer.Serialize(copy, type));')
        with patch.object(protocol, 'CHECK', check):
            cls.stats = protocol.stage_outputs(cls.stage, {}, groups, audit, collections)
        cls.outer = json.loads((cls.stage / 'Api_Outer_1.json').read_bytes())
        cls.inner = json.loads((cls.stage / 'State_Inner_2.json').read_bytes())
        cls.sync = json.loads((cls.stage / 'SyncDefineData.json').read_bytes())

    def test_populated_child_roundtrip(self):
        child = self.outer['child-node']
        self.assertEqual(child['label'], 'sample')
        self.assertEqual(child['when'], '2026-01-01T00:00:00Z')
        self.assertIsNone(child['self'])
        self.assertEqual(self.stats['roundtrip_verified_dto_refs'], 2)
        self.assertEqual(self.stats['json_property_names_verified'], 13)

    def test_scalar_array_roundtrip(self):
        self.assertEqual(self.sync, {'integers': [37, 37], 'large': [37, 37],
                                    'labels': ['sample', 'sample'], 'bytes': [37, 37], 'unknown': {'v': 1}})
        self.assertEqual(self.inner['dates'], ['2026-01-01T00:00:00Z'] * 2)
        self.assertEqual(self.stats['sync_define_typed_fields'], 4)
        self.assertEqual(self.stats['roundtrip_verified_arrays'], 7)

    def test_sibling_dto_array_roundtrip(self):
        self.assertEqual(self.outer['children'], [self.outer['child-node']])
        self.assertEqual(self.outer['children'][0]['dates'], self.inner['dates'])

    def test_self_referential_array_stops_at_empty_array(self):
        self.assertEqual(self.inner['selves'], [self.inner['self']])
        self.assertEqual(self.inner['selves'][0]['selves'], [])

    def test_self_reference_stops_after_one_child(self):
        self.assertEqual(self.inner['self'], self.outer['child-node'])
        self.assertIsNone(self.inner['self']['self'])

    def test_opaque_roundtrip_at_both_depths(self):
        self.assertEqual(self.inner['data'], {'v': 1})
        self.assertEqual(self.inner['self']['data'], {'v': 1})
        self.assertEqual(self.stats['roundtrip_verified_opaque'], 2)

    def test_requires_ten_exact_counts(self):
        counts = ['3', '13', '11', '2', '7', '0', '2', '0', '0', '0']
        subprocess.run(['dotnet', protocol.DLL, *counts], cwd=self.stage, check=True, stdout=subprocess.PIPE)
        for args in ([], counts[:3], counts[:-1], counts + ['0']):
            with self.subTest(args=args):
                result = subprocess.run(['dotnet', protocol.DLL, *args], cwd=self.stage)
                self.assertEqual(result.returncode, 2)
        for i in range(len(counts)):
            args = counts.copy()
            args[i] = str(int(args[i]) + 1)
            with self.subTest(args=args):
                result = subprocess.run(['dotnet', protocol.DLL, *args], cwd=self.stage)
                self.assertEqual(result.returncode, 1)


class CompanionFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stage = Path(tmp.name)
        self.groups = {
            'api': [(1, 'Request.ExampleRead', [(0, 't_item', 'Type#10', 'Payload'),
                                               (1, 'phases', 'Type#15', 'Phase[]')]),
                    (2, 'Response.ExampleRead', [(0, 'items', 'Type#16', None)])],
            'player_state': [(3, 'StateRoot', [(0, 'phase', 'Type#13', 'Phase')])],
        }
        self.collections = {16: 'Payload', 20: 'Phase', 25: 'UnusedData'}
        self.declarations = protocol.Declarations(
            types={'Payload': (10, 'BaseData', None), 'BaseData': (11, 'System.Object', None),
                   'ChildData': (12, 'System.ValueType', None), 'Phase': (13, 'System.Enum', 'System.Byte'),
                   'RuntimeView': (14, 'RuntimeParent', None),
                   'RuntimeParent': (15, 'UnityEngine.Component', None),
                   'CustomAction': (17, 'System.MulticastDelegate', None),
                   'SyncError': (18, 'System.Exception', None),
                   'GenericData`1': (19, 'System.Object', None),
                   'System.HiddenData': (21, 'System.Object', None),
                   'UserTokenData': (22, 'System.Object', None),
                   'LocalExampleData': (23, 'System.Object', None),
                   'UnusedData': (25, 'System.Object', None)},
            fields={10: [(0, 'child', 'Type#12'), (1, 'phases', 'Type#20'), (2, 'view', 'Type#14'),
                         (3, 'action', 'Type#17'), (4, 'problem', 'Type#18'), (5, 'generic', 'Type#19'),
                         (6, 'external', 'Type#21'), (7, 'private_data', 'Type#22'),
                         (8, 'local_data', 'Type#23'), (9, 'LocalExampleField', 'System.Int32'),
                         (10, 'name_key', 'System.String')],
                    11: [(0, 'base_count', 'System.Int32')],
                    12: [(0, 'phase', 'Type#13'), (1, 'owner', 'Type#10')]},
            enums={13: [('Empty', 0), ('Ready', 2), ('Done', 7),
                        ('LocalExampleMember', 8), ('SecretMember', 9), ('ssl_hidden', 10)]},
            evidence={10: 'Payload', 12: 'ChildData', 13: 'Phase', 14: 'RuntimeView', 17: 'CustomAction',
                      18: 'SyncError', 19: 'GenericData`1', 21: 'System.HiddenData',
                      22: 'UserTokenData', 23: 'LocalExampleData'},
            routes=[('example/read', 'Request.ExampleRead', 'Response.ExampleRead', '')],
            channels=[(1, 0, 't_item', 't_item', 'exact_table')])
        self.enterContext(patch('getpass.getuser', return_value='LocalExample'))

    def build(self):
        return protocol.stage_outputs(self.stage, {}, self.groups, [], self.collections, self.declarations)

    def test_companion_enum_binding_and_cycle_roundtrips(self):
        check = protocol.CHECK.replace(
            '    Verify(type, instance, copy, doc.RootElement, 0);',
            '    Verify(type, instance, copy, doc.RootElement, 0);\n'
            '    File.WriteAllText(type.Name + ".json", JsonSerializer.Serialize(copy, type));')
        with patch.object(protocol, 'CHECK', check):
            stats = self.build()
        self.assertEqual(stats['companion_classes'], 2)
        self.assertEqual(stats['roundtrip_verified_enums'], 1)
        self.assertEqual(stats['enum_fields'], 2)
        self.assertEqual(stats['verified_endpoints'], 1)
        self.assertEqual(stats['verified_delta_channels'], 1)
        source = (self.stage / protocol.COMPANIONS).read_text(encoding='utf-8')
        self.assertIn('public enum Enum_Phase_13 : byte', source)
        for fragment in ('@Empty = 0,', '@Ready = 2,', '@Done = 7,', 'public int Field_base_count',
                         'public Enum_Phase_13[] Field_phases', 'public Enum_Phase_13 Field_phase'):
            self.assertIn(fragment, source)
        for name in ('LocalExample', 'SecretMember', 'ssl_hidden', 'name_key', 'UserTokenData',
                     'Companion_Runtime', 'Companion_CustomAction', 'Companion_SyncError',
                     'Companion_System', 'Companion_GenericData', 'Companion_UnusedData'):
            self.assertNotIn(name, source)
        request = json.loads((self.stage / 'Api_Request_ExampleRead_1.json').read_bytes())
        response = json.loads((self.stage / 'Api_Response_ExampleRead_2.json').read_bytes())
        state = json.loads((self.stage / 'State_StateRoot_3.json').read_bytes())
        child = json.loads((self.stage / 'Companion_ChildData_12.json').read_bytes())
        self.assertEqual(request['phases'], [2, 2])
        self.assertEqual(request['t_item'], response['items'][0])
        self.assertEqual(request['t_item']['base_count'], 37)
        self.assertEqual(request['t_item']['phases'], [2, 2])
        self.assertEqual(child['phase'], state['phase'])
        self.assertEqual(state['phase'], 2)
        self.assertIsNone(child['owner']['child'])

    def test_reject_names_and_routes_that_fail_privacy(self):
        for route in ('example/localexample', 'example/token', 'example/other/read'):
            self.declarations.routes[:] = [(route, 'Request.ExampleRead', '', '')]
            with self.subTest(route=route), self.assertRaises(ValueError):
                protocol.generate(self.stage, {}, self.groups, [], self.collections, self.declarations)

    def test_reject_registry_and_enum_drift(self):
        generate = protocol.generate
        mutations = [
            (protocol.REGISTRIES, 'typeof(Api_Request_ExampleRead_1)', 'typeof(string)',
             subprocess.CalledProcessError),
            (protocol.REGISTRIES, 'typeof(Api_Request_ExampleRead_1)', 'typeof(Api_Response_ExampleRead_2)',
             ValueError),
            (protocol.REGISTRIES, '"t_item", "t_item", "exact"', '"missing", "t_item", "exact"',
             subprocess.CalledProcessError),
            (protocol.REGISTRIES, '"t_item", "t_item", "exact"', '"t_item", "t_other", "exact"',
             ValueError),
            (protocol.COMPANIONS, '@Done = 7,', '@Done = 9,', ValueError),
        ]
        for filename, before, after, error in mutations:
            def alter(stage, *args, **kwargs):
                stats = generate(stage, *args, **kwargs)
                path = stage / filename
                source = path.read_text(encoding='utf-8')
                self.assertIn(before, source)
                path.write_text(source.replace(before, after, 1), encoding='utf-8')
                return stats

            with self.subTest(filename=filename, after=after), patch.object(protocol, 'generate', alter):
                with self.assertRaises(error):
                    self.build()


class SnapshotFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.recovery = recovery = root / 'recovery'
        recovery.mkdir()
        self.dest = recovery / 'protocol'
        catalog, metadata, listing = root / 'catalog', root / 'metadata', recovery / 'declarations.txt'
        for path in (catalog, metadata, listing):
            path.write_bytes(path.name.encode())
        metadata.write_bytes(raw_metadata())
        self.evidence = recovery / 'field_evidence.csv'
        self.evidence.write_bytes(b'index,candidate,accepted\n2,System.Int32,True\n')
        extracted = root / 'extracted'
        extracted.mkdir()
        self.index = extracted / 'metadata.sqlite3'
        meta = api.metadata_extract.Metadata(metadata.read_bytes())
        with closing(sqlite3.connect(self.index)) as db, db:
            db.executescript('CREATE TABLE types(id,image,full_name,parent_type,is_value_type,is_enum,'
                             'enum_underlying_type); CREATE TABLE fields(type_id,ordinal,name,type_name); '
                             'CREATE TABLE enums(type_id,full_name,underlying_type,member_name,value);')
            db.executemany('INSERT INTO types VALUES(?,?,?,?,0,0,NULL)',
                           [(i, meta.image[i], meta.names[i], meta.resolve(meta.types[i][4])) for i in meta.game])
        self.enterContext(patch.multiple(api, OUT=root, METADATA=metadata, CATALOG_PATH=catalog))
        pins = dict(catalog=sha256(catalog.read_bytes()).hexdigest(),
                    metadata=sha256(metadata.read_bytes()).hexdigest(), version=api.VERSION,
                    declarations_sha256=sha256(listing.read_bytes()).hexdigest())
        (root / 'code.json').write_text(json.dumps(dict(version=api.VERSION, dmm_catalog=pins['catalog'],
                                                        dmm_metadata_sha256=pins['metadata'])))
        (recovery / 'declarations.json').write_text(json.dumps(pins))
        summary = dict(pins, errors=[], evidence_sha256=sha256(self.evidence.read_bytes()).hexdigest(),
                       linked_dto_endpoints=0, delta_fields_normalized_mapped=0)
        with closing(sqlite3.connect(recovery / api.DATABASE)) as db, db:
            self.source(db, pins)
            for prefix in protocol.GROUPS:
                api.insert_catalog(db, prefix, [(1, 'UI.Panel', 'UI', '', 'other', '[]', '[]')], [], summary)
            db.executescript('CREATE TABLE api_endpoints(literal,request_types,response_types,connection_types,'
                             'category,link_status); '
                             'CREATE TABLE delta_channels(type_id,ordinal,field_name,table_name,match_kind);')
        (recovery / api.SUMMARY).write_text(json.dumps(summary))
        with closing(sqlite3.connect(recovery / 'semantics.sqlite3')) as db, db:
            self.source(db, pins)
            db.execute('CREATE TABLE sync_define_fields(ordinal,field_name,metadata_type_index,'
                       'resolved_type,name_redacted,type_redacted)')
            db.execute("INSERT INTO sync_define_fields VALUES(1,'size',2,'System.Int32',0,0)")
        (recovery / 'semantics_summary.json').write_text(json.dumps(dict(
            pins, errors=[], sync_define_runtime_known=0, sync_define_fields=1, sync_define_names_redacted=0)))
        with closing(sqlite3.connect(recovery / 'collections.sqlite3')) as db, db:
            self.source(db, pins)
            db.execute('CREATE TABLE collection_types(type_index,element_type,is_accepted)')
            db.executemany('INSERT INTO collection_types VALUES(?,?,?)',
                           [(2, 'System.Int32', 1), (3, 'System.String', 0)])
        self.collection_summary = recovery / 'collections_summary.json'
        self.collection_summary.write_text(json.dumps(dict(
            pins, errors=[], accepted_collection_indices=1, ambiguous_collection_indices=0)))
        self.inputs = [path for path in root.rglob('*') if path.is_file()]

    @staticmethod
    def source(db, pins):
        db.execute('CREATE TABLE source(catalog,metadata,version,declarations_sha256)')
        db.execute('INSERT INTO source VALUES(?,?,?,?)', tuple(pins.values()))

    def test_only_accepted_collections_from_clean_summary(self):
        fingerprints, pins, _, _, collections, _ = protocol.read_inputs()
        self.assertEqual(collections, {2: 'System.Int32'})
        self.assertEqual(pins['collections_sha256'], fingerprints['collections_summary'])
        self.assertEqual(pins['metadata_db_sha256'], sha256(self.index.read_bytes()).hexdigest())
        original = json.loads(self.collection_summary.read_bytes())
        for change in (dict(errors=['failed']), dict(ambiguous_collection_indices=1),
                       dict(accepted_collection_indices=2)):
            self.collection_summary.write_text(json.dumps(dict(original, **change)))
            with self.subTest(change=change), self.assertRaises(ValueError):
                protocol.read_inputs()

    def test_reject_non_integer_snapshot_counts(self):
        counts = {
            api.SUMMARY: ['linked_dto_endpoints', 'delta_fields_normalized_mapped'] + [
                prefix + suffix for prefix in protocol.GROUPS
                for suffix in ('_types', '_fields_total', '_fields_typed')],
            'semantics_summary.json': ['sync_define_runtime_known', 'sync_define_fields',
                                       'sync_define_names_redacted'],
            'collections_summary.json': ['ambiguous_collection_indices', 'accepted_collection_indices'],
        }
        for name, keys in counts.items():
            path = self.recovery / name
            original = json.loads(path.read_bytes())
            for key in keys:
                count = original[key]
                for bad in (bool(count), float(count), str(count), None, -1):
                    path.write_text(json.dumps({**original, key: bad}))
                    with self.subTest(key=key, bad=bad), self.assertRaisesRegex(ValueError, 'snapshot pin mismatch'):
                        protocol.read_inputs()
            path.write_text(json.dumps(original))

    def test_reject_invalid_collection_entries(self):
        path = self.recovery / 'collections.sqlite3'
        for column, values in [('element_type', (None, '', '   ', ' System.Int32', 'System.Int32 ', 4)),
                               ('type_index', (None, -1, '2', 2.0))]:
            for bad in values:
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(f'UPDATE collection_types SET {column}=? WHERE is_accepted=1', (bad,))
                with self.subTest(column=column, bad=bad), self.assertRaisesRegex(ValueError, 'collection entry'):
                    protocol.read_inputs()
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE collection_types SET type_index=2,element_type='System.Int32' WHERE is_accepted=1")

    def test_reject_invalid_collection_flags_even_on_unaccepted_rows(self):
        for bad in (2, None):
            with closing(sqlite3.connect(self.recovery / 'collections.sqlite3')) as db, db:
                db.execute('UPDATE collection_types SET is_accepted=? WHERE type_index=3', (bad,))
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                protocol.read_inputs()

    def test_reject_invalid_name_redaction_flags(self):
        path = self.recovery / 'semantics_summary.json'
        summary = json.loads(path.read_bytes())
        for bad in (0.0, 2, None):
            with closing(sqlite3.connect(self.recovery / 'semantics.sqlite3')) as db, db:
                db.execute('UPDATE sync_define_fields SET name_redacted=?', (bad,))
            path.write_text(json.dumps(dict(summary, sync_define_names_redacted=2 if bad == 2 else 0)))
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                protocol.read_inputs()

    def test_collection_evidence_pin_when_column_present(self):
        original = json.loads(self.collection_summary.read_bytes())
        evidence = sha256(self.evidence.read_bytes()).hexdigest()
        with closing(sqlite3.connect(self.recovery / 'collections.sqlite3')) as db, db:
            db.execute('ALTER TABLE source ADD COLUMN evidence_sha256')
            db.execute('UPDATE source SET evidence_sha256=?', (evidence,))
        self.collection_summary.write_text(json.dumps(dict(original, evidence_sha256=evidence)))
        protocol.read_inputs()
        for bad in ('wrong', '', None, 1):
            self.collection_summary.write_text(json.dumps(dict(original, evidence_sha256=bad)))
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                protocol.read_inputs()

    def test_reject_bad_initial_pins(self):
        protocol.read_inputs()
        with patch.object(protocol, 'stage_outputs') as stage:
            for path in self.inputs:
                original = path.read_bytes()
                if path.suffix == '.sqlite3':
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute("UPDATE types SET parent_type='Wrong'" if path == self.index
                                   else "UPDATE source SET metadata='wrong'")
                elif path.suffix == '.json':
                    path.write_text(json.dumps(dict(json.loads(original), catalog='wrong', dmm_catalog='wrong')))
                else:
                    path.write_bytes(b'wrong')
                with self.subTest(name=path.name), self.assertRaises(ValueError):
                    protocol.build()
                path.write_bytes(original)
            stage.assert_not_called()

    def test_reject_index_content_and_catalog_type_drift(self):
        original = self.index.read_bytes()
        for table, values in [('fields', "(1,0,'count','System.Int32')"),
                              ('enums', "(1,'UI.Panel','System.Int32','First',1)")]:
            with closing(sqlite3.connect(self.index)) as db, db:
                db.execute(f'INSERT INTO {table} VALUES {values}')
            with self.subTest(table=table), self.assertRaisesRegex(ValueError, 'metadata .* index mismatch'):
                protocol.read_inputs()
            self.index.write_bytes(original)
        with closing(sqlite3.connect(self.recovery / api.DATABASE)) as db, db:
            db.execute("UPDATE api_types SET full_name='UI.Peer'")
        with self.assertRaisesRegex(ValueError, 'catalog type mismatch'):
            protocol.read_inputs()

    def test_drift_before_publish(self):
        for path in self.inputs:
            original = path.read_bytes()

            def drift(stage, *args):
                stats = protocol.generate(stage, *args)
                if path.suffix == '.sqlite3':
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute('PRAGMA user_version=5')
                elif path == self.evidence:
                    path.write_bytes(original + b'\n')
                else:
                    path.write_bytes(original + b' ')
                return stats

            with self.subTest(name=path.name), patch.object(protocol, 'stage_outputs', drift), \
                    patch.object(api, 'publish_atomic_set') as publish:
                with self.assertRaises(ValueError):
                    protocol.build()
                publish.assert_not_called()
            path.write_bytes(original)
        self.assertFalse(self.dest.exists())

    def test_rollback_on_last_file(self):
        self.dest.mkdir()
        old = {name: name.encode() for name in (protocol.DLL, protocol.VERIFIED)}
        for name, value in old.items():
            (self.dest / name).write_bytes(value)
        attempts = []
        replace = Path.replace

        def fail_last(path, target):
            if target.parent == self.dest and path.parent != self.dest:
                attempts.append(target.name)
                if target.name == protocol.VERIFIED:
                    raise OSError('Injected failure')
            return replace(path, target)

        def stage_fake(stage, *args):
            for name in protocol.OUTPUTS:
                (stage / name).write_bytes(b'new')
            return {}

        with patch.object(protocol, 'stage_outputs', stage_fake), patch.object(Path, 'replace', fail_last):
            with self.assertRaisesRegex(OSError, 'Injected failure'):
                protocol.build()
        self.assertEqual(tuple(attempts), protocol.OUTPUTS)
        self.assertEqual(attempts[-1], protocol.VERIFIED)
        self.assertEqual({p.name: p.read_bytes() for p in self.dest.iterdir()}, old)
        self.assertFalse(list(self.recovery.glob('.protocol-*')))


DEST = api.OUT / 'recovery/protocol'


@unittest.skipUnless((DEST / protocol.VERIFIED).is_file(), 'Installed protocol unavailable')
class InstalledSnapshot(unittest.TestCase):
    def test_installed_sources_build_without_warnings(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            for name in (*protocol.SOURCES, protocol.PROJECT):
                (stage / name).write_bytes((DEST / name).read_bytes())
            result = subprocess.run(
                ['dotnet', 'build', protocol.PROJECT, '-c', 'Release', '--nologo',
                 f'-p:RestoreSources={stage.resolve()}', '-p:DebugType=None', '-p:UseAppHost=false'],
                cwd=stage, env=dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1',
                                    DOTNET_CLI_UI_LANGUAGE='en-US'),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertRegex(result.stdout, r'(?m)^\s*0 Warning\(s\)')

    def test_live_parity_privacy_and_roundtrip(self):
        _, pins, groups, audit, collections, declarations = protocol.read_inputs()
        stats = json.loads((DEST / protocol.VERIFIED).read_bytes())
        protocol.validate_verified(DEST, stats)
        protocol.validate_sources(DEST)
        self.assertEqual({k: stats[k] for k in pins}, pins)
        self.assertEqual(stats['errors'], [])
        self.assertEqual(stats['dll_sha256'], sha256((DEST / protocol.DLL).read_bytes()).hexdigest())
        self.assertEqual(stats['collections_sha256'],
                         sha256((DEST.parent / 'collections_summary.json').read_bytes()).hexdigest())
        self.assertEqual((DEST / protocol.PROJECT).read_bytes(), protocol.TEMPLATE.read_bytes())
        self.assertIn('<TreatWarningsAsErrors>true</TreatWarningsAsErrors>', protocol.TEMPLATE.read_text())
        self.assertEqual((DEST / 'CheckProtocol.cs').read_text(encoding='utf-8'), protocol.CHECK)
        expected = dict(total_classes=1425, api_classes=1224, player_state_classes=97,
                        sync_define_classes=1, compiler_generated_skipped=286,
                        total_fields=7736, typed_fields=6350, scalar_string_fields=4597,
                        dto_ref_fields=1214, typed_array_fields=525, opaque_json_fields=1386,
                        companion_classes=103, companion_enums=8, enum_fields=14,
                        registered_endpoints=166, registered_delta_channels=202,
                        sync_define_fields_emitted=1063, sync_define_redacted_omitted=15,
                        sync_define_filtered_omitted=6, sync_define_typed_fields=1062)
        self.assertEqual({k: stats[k] for k in expected}, expected)
        self.assertEqual(stats['roundtrip_verified_classes'], stats['total_classes'])
        self.assertEqual(stats['roundtrip_verified_fields'], stats['total_fields'])
        self.assertEqual(stats['roundtrip_verified_dto_refs'], stats['dto_ref_fields'])
        self.assertGreater(stats['typed_array_fields'], 0)
        self.assertEqual(stats['roundtrip_verified_arrays'], stats['typed_array_fields'])
        self.assertEqual(stats['roundtrip_verified_opaque'], stats['opaque_json_fields'])
        self.assertEqual(stats['json_property_names_verified'], stats['total_fields'])
        self.assertEqual(stats['roundtrip_verified_enums'], stats['companion_enums'])
        self.assertEqual(stats['verified_endpoints'], stats['registered_endpoints'])
        self.assertEqual(stats['verified_delta_channels'], stats['registered_delta_channels'])
        arrays = 0
        for prefix, (tag, filename) in protocol.GROUPS.items():
            source = (DEST / filename).read_text(encoding='utf-8')
            arrays += source.count('[] Field_')
            emitted = re.findall(r'public sealed class (\w+)\n\{(.*?)\n\}', source, re.S)
            rows = [(i, full, fields) for i, full, fields in groups[prefix]
                    if not re.search(r'[<>`]', full) and not api.excluded(full)]
            self.assertEqual(len(emitted), stats[prefix + '_classes'])
            for (name, body), (idx, full, fields) in zip(emitted, rows, strict=True):
                self.assertEqual(name, f'{protocol.identifier(tag, full)}_{idx}')
                self.assertEqual(body.count(' { get; set; }'), len(fields))
                comments = []
                for _, _, raw, resolved in fields:
                    match = re.fullmatch(r'Type#(\d+)', raw)
                    elem = collections.get(int(match[1])) if match else None
                    if resolved:
                        comments.append('resolved: ' + resolved)
                    elif elem and not api.excluded(elem):
                        comments.append('element: ' + elem)
                    else:
                        comments.append('raw: ' + raw)
                self.assertEqual(re.findall(r'// (.*)', body), comments)
        sync = (DEST / 'SyncDefineDto.cs').read_text(encoding='utf-8')
        companion_source = (DEST / protocol.COMPANIONS).read_text(encoding='utf-8')
        arrays += companion_source.count('[] Field_')
        self.assertEqual(sync.count('public int[] Field_'), 10)
        self.assertEqual(sync.count('public ulong[] Field_'), 3)
        self.assertEqual(arrays + sync.count('[] Field_'), stats['typed_array_fields'])
        self.assertEqual(sync.count(' { get; set; }') - sync.count('public ' + protocol.OPAQUE + ' '),
                         stats['sync_define_typed_fields'])
        self.assertEqual(re.findall(r'JsonPropertyName\("([^"]+)"\)', sync),
                         [name for _, name, _, kind, nr, tr in audit
                          if nr == tr == 0 and not api.excluded(name) and not api.excluded(kind)])
        contract = {}
        with tempfile.TemporaryDirectory() as tmp:
            generated = protocol.generate(Path(tmp), pins, groups, audit, collections, declarations,
                                          contract=contract)
            self.assertEqual({k: stats[k] for k in generated}, generated)
            for name in protocol.SOURCES:
                self.assertEqual((Path(tmp) / name).read_bytes(), (DEST / name).read_bytes())
        self.assertIn('event/index', contract['routes'])
        self.assertEqual(set(contract['routes']), {route for route, *_ in declarations.routes})
        self.assertEqual(len(contract['channels']), len(declarations.channels))
        self.assertIn('public sealed class Companion_UserInnocentData_1982\n{', companion_source)
        self.assertIn('public Companion_UserInnocentData_1982[]', ''.join(
            (DEST / filename).read_text(encoding='utf-8') for filename in protocol.SOURCES))
        protocol.verify_roundtrip(DEST, stats, contract)


if __name__ == '__main__':
    unittest.main()
