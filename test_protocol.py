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


class ProtocolTests(unittest.TestCase):
    def test_clean_import(self):
        subprocess.run([sys.executable, '-B', '-c',
                        "import sys, recover_protocol; assert 'UnityPy' not in sys.modules"],
                       check=True, cwd=Path(protocol.__file__).parent)

    def test_identifiers_and_shadowing(self):
        self.assertEqual(protocol.identifier('Api', '1.T+class'), 'Api_1_T_class')
        names = ['class', 'class', 'class_1', 'a-b', 'a b', '9', 'Example']
        fields = [(i, name, 'Type#3', 'System.String') for i, name in enumerate(names)]
        source = protocol.emit_class('Field_Example', fields, {}, Counter())
        self.assertEqual(re.findall(r'JsonPropertyName\("([^"]+)"\)', source),
                         ['class', 'class_1', 'class_1_2', 'a-b', 'a b', '9', 'Example'])
        self.assertEqual(re.findall(r'public string (\w+) ', source),
                         ['Field_class', 'Field_class_1', 'Field_class_1_2', 'Field_a_b',
                          'Field_a_b_4', 'Field_9', 'Field_Example_6'])

    def test_field_types(self):
        siblings = {'Example.Nested': 'Api_Example_Nested_10'}
        for name, mapped in zip('Int32 Int64 UInt32 UInt64 Single Double Boolean Byte SByte Int16 '
                                'UInt16 Char String DateTime'.split(),
                                'int long uint ulong float double bool byte sbyte short ushort char '
                                'string DateTime'.split(), strict=True):
            self.assertEqual(protocol.field_type('System.' + name, siblings),
                             (mapped, 'scalar_string_fields'))
        self.assertEqual(protocol.field_type('Example.Nested', siblings),
                         ('Api_Example_Nested_10', 'dto_ref_fields'))
        for name in (None, 'Type#31', 'UnityEngine.GameObject', 'System.Object', 'External.Enum'):
            self.assertEqual(protocol.field_type(name, siblings),
                             ('System.Text.Json.JsonElement?', 'opaque_json_fields'))

    def test_generation_omits_redactions_and_uses_forward_references(self):
        groups = {'api': [(1, 'Outer', [(0, 'child', 'Type#5', 'Inner')]),
                          (2, 'Outer+<Closure>', []), (3, 'List`1', []), (4, 'AppGuard.Flag', [])],
                  'player_state': [(5, 'Inner', [(0, 'self', 'Type#5', 'Inner')])]}
        audit = [(1, 'privateName', 73, 'PrivateType', 1, 0),
                 (2, 'maskedValue', 74, 'RedactedType', 0, 1),
                 (3, 'user_key', 75, 'System.String', 0, 0),
                 (4, 'session', 76, None, 0, 0), (5, 'visible', 77, None, 0, 0)]
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            stats = protocol.generate(stage, {}, groups, audit)
            protocol.validate_sources(stage)
            sources = [(stage / name).read_text(encoding='utf-8') for name in protocol.SOURCES]
            self.assertIn('public State_Inner_5 Field_child', sources[0])
            self.assertIn('public State_Inner_5 Field_self', sources[1])
            self.assertIn('// raw: Type#77', sources[2])
            self.assertIn('JsonElement? Field_visible', sources[2])
            for text in ('privateName', 'PrivateType', 'maskedValue', 'RedactedType',
                         'user_key', 'session', 'Closure', 'List', 'AppGuard'):
                self.assertNotIn(text, ''.join(sources))
            self.assertEqual(stats['sync_define_redacted_omitted'], 2)
            self.assertEqual(stats['sync_define_filtered_omitted'], 2)
            self.assertEqual(stats['sync_define_fields_emitted'], 1)
            self.assertEqual(stats['compiler_generated_skipped'], 2)
            self.assertEqual(stats['total_classes'], 3)
            self.assertEqual(stats['typed_fields'], 2)
            self.assertEqual(stats['opaque_json_fields'], 1)

    def test_reject_unsafe_outputs(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, USERNAME='LocalExample'):
            stage = Path(tmp)
            for name in (*protocol.SOURCES, protocol.DLL):
                (stage / name).write_bytes(b'')
            for bad in (r'C:\folder', 'D:/thing', r'\\host\share', '//host/share', '/tmp',
                        '/var/log/app', 'localEXAMPLE', 'Token', 'AppGuard', 'AES', 'buy_stone',
                        'RSA', 'name_key'):
                for name in protocol.SOURCES:
                    path = stage / name
                    path.write_text('    // resolved: ' + bad)
                    with self.subTest(name=name, bad=bad), self.assertRaises(ValueError):
                        protocol.validate_sources(stage)
                    path.write_bytes(b'')
                stats = dict(errors=[], dll_sha256=sha256(b'').hexdigest(), version=bad)
                (stage / protocol.VERIFIED).write_text(json.dumps(stats))
                with self.assertRaises(ValueError):
                    protocol.validate_verified(stage, stats)


class RoundTripFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.stage = Path(tmp.name)
        groups = {'api': [(1, 'Outer', [(0, 'child-node', 'Type#2', 'Inner')])],
                  'player_state': [(2, 'Inner', [(0, 'self', 'Type#2', 'Inner'),
                                                 (1, 'label', 'Type#3', 'System.String'),
                                                 (2, 'when', 'Type#4', 'System.DateTime'),
                                                 (3, 'data', 'Type#5', None)])]}
        # Capture the deserialized values in the temporary fixture for independent assertions.
        check = protocol.CHECK.replace(
            '    Verify(type, instance, copy, doc.RootElement, 0);',
            '    Verify(type, instance, copy, doc.RootElement, 0);\n'
            '    File.WriteAllText(type.Name + ".json", JsonSerializer.Serialize(copy, type));')
        with patch.object(protocol, 'CHECK', check):
            cls.stats = protocol.stage_outputs(cls.stage, {}, groups, [])
        cls.outer = json.loads((cls.stage / 'Api_Outer_1.json').read_bytes())
        cls.inner = json.loads((cls.stage / 'State_Inner_2.json').read_bytes())

    def test_populated_child_roundtrip(self):
        child = self.outer['child-node']
        self.assertEqual(child['label'], 'sample')
        self.assertEqual(child['when'], '2026-01-01T00:00:00Z')
        self.assertIsNone(child['self'])
        self.assertEqual(self.stats['roundtrip_verified_dto_refs'], 2)
        self.assertEqual(self.stats['json_property_names_verified'], 5)

    def test_self_reference_stops_after_one_child(self):
        self.assertEqual(self.inner['self'], self.outer['child-node'])
        self.assertIsNone(self.inner['self']['self'])

    def test_opaque_roundtrip_at_both_depths(self):
        self.assertEqual(self.inner['data'], {'v': 1})
        self.assertEqual(self.inner['self']['data'], {'v': 1})
        self.assertEqual(self.stats['roundtrip_verified_opaque'], 1)

    def test_requires_five_exact_counts(self):
        counts = ['3', '5', '4', '2', '1']
        for args in ([], counts[:3], counts[:-1], counts + ['0']):
            with self.subTest(args=args):
                result = subprocess.run(['dotnet', protocol.DLL, *args], cwd=self.stage)
                self.assertEqual(result.returncode, 2)
        for i in range(len(counts)):
            args = counts.copy()
            args[i] = '0'
            with self.subTest(args=args):
                result = subprocess.run(['dotnet', protocol.DLL, *args], cwd=self.stage)
                self.assertEqual(result.returncode, 1)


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
        self.enterContext(patch.multiple(api, OUT=root, METADATA=metadata, CATALOG_PATH=catalog))
        pins = dict(catalog=sha256(catalog.read_bytes()).hexdigest(),
                    metadata=sha256(metadata.read_bytes()).hexdigest(), version=api.VERSION,
                    declarations_sha256=sha256(listing.read_bytes()).hexdigest())
        (root / 'code.json').write_text(json.dumps(dict(version=api.VERSION, dmm_catalog=pins['catalog'],
                                                        dmm_metadata_sha256=pins['metadata'])))
        (recovery / 'declarations.json').write_text(json.dumps(pins))
        summary = dict(pins, errors=[])
        with closing(sqlite3.connect(recovery / api.DATABASE)) as db, db:
            self.source(db, pins)
            for prefix in protocol.GROUPS:
                api.insert_catalog(db, prefix, [(1, 'Example', '', '', 'other', '[]', '[]')],
                                   [(1, 0, 'Example', 'count', 'Type#2', 'System.Int32', 'inferred')], summary)
        (recovery / api.SUMMARY).write_text(json.dumps(summary))
        with closing(sqlite3.connect(recovery / 'semantics.sqlite3')) as db, db:
            self.source(db, pins)
            db.execute('CREATE TABLE sync_define_fields(ordinal,field_name,metadata_type_index,'
                       'resolved_type,name_redacted,type_redacted)')
            db.execute("INSERT INTO sync_define_fields VALUES(1,'size',2,'System.Int32',0,0)")
        (recovery / 'semantics_summary.json').write_text(json.dumps(dict(
            pins, errors=[], sync_define_runtime_known=0, sync_define_fields=1, sync_define_names_redacted=0)))
        self.inputs = [path for path in root.rglob('*') if path.is_file()]

    @staticmethod
    def source(db, pins):
        db.execute('CREATE TABLE source(catalog,metadata,version,declarations_sha256)')
        db.execute('INSERT INTO source VALUES(?,?,?,?)', tuple(pins.values()))

    def test_reject_bad_initial_pins(self):
        protocol.read_inputs()
        with patch.object(protocol, 'stage_outputs') as stage:
            for path in self.inputs:
                original = path.read_bytes()
                if path.suffix == '.sqlite3':
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute("UPDATE source SET metadata='wrong'")
                elif path.suffix == '.json':
                    path.write_text(json.dumps(dict(json.loads(original), catalog='wrong', dmm_catalog='wrong')))
                else:
                    path.write_bytes(b'wrong')
                with self.subTest(name=path.name), self.assertRaises(ValueError):
                    protocol.build()
                path.write_bytes(original)
            stage.assert_not_called()

    def test_drift_before_publish(self):
        for path in self.inputs:
            original = path.read_bytes()

            def drift(stage, *args):
                stats = protocol.generate(stage, *args)
                if path.suffix == '.sqlite3':
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute('PRAGMA user_version=5')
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
    def test_live_parity_privacy_and_roundtrip(self):
        _, pins, groups, audit = protocol.read_inputs()
        stats = json.loads((DEST / protocol.VERIFIED).read_bytes())
        protocol.validate_verified(DEST, stats)
        protocol.validate_sources(DEST)
        self.assertEqual({k: stats[k] for k in pins}, pins)
        self.assertEqual(stats['errors'], [])
        self.assertEqual(stats['dll_sha256'], sha256((DEST / protocol.DLL).read_bytes()).hexdigest())
        self.assertEqual((DEST / protocol.PROJECT).read_bytes(), protocol.TEMPLATE.read_bytes())
        self.assertEqual((DEST / 'CheckProtocol.cs').read_text(encoding='utf-8'), protocol.CHECK)
        expected = dict(total_classes=1322, api_classes=1224, player_state_classes=97,
                        sync_define_classes=1, compiler_generated_skipped=286,
                        total_fields=6728, typed_fields=4829, scalar_string_fields=3871,
                        dto_ref_fields=958, opaque_json_fields=1899,
                        sync_define_fields_emitted=1063, sync_define_redacted_omitted=15,
                        sync_define_filtered_omitted=6)
        self.assertEqual({k: stats[k] for k in expected}, expected)
        self.assertEqual(stats['roundtrip_verified_classes'], stats['total_classes'])
        self.assertEqual(stats['roundtrip_verified_fields'], stats['total_fields'])
        self.assertEqual(stats['roundtrip_verified_dto_refs'], stats['dto_ref_fields'])
        self.assertEqual(stats['roundtrip_verified_opaque'], stats['opaque_json_fields'])
        self.assertEqual(stats['json_property_names_verified'], stats['total_fields'])
        for prefix, (tag, filename) in protocol.GROUPS.items():
            source = (DEST / filename).read_text(encoding='utf-8')
            emitted = re.findall(r'public sealed class (\w+)\n\{(.*?)\n\}', source, re.S)
            rows = [(i, full, fields) for i, full, fields in groups[prefix]
                    if not re.search(r'[<>`]', full) and not api.excluded(full)]
            self.assertEqual(len(emitted), stats[prefix + '_classes'])
            for (name, body), (idx, full, fields) in zip(emitted, rows, strict=True):
                self.assertEqual(name, f'{protocol.identifier(tag, full)}_{idx}')
                self.assertEqual(body.count(' { get; set; }'), len(fields))
                self.assertEqual(re.findall(r'// (.*)', body), [
                    'resolved: ' + resolved if resolved else 'raw: ' + raw for _, _, raw, resolved in fields])
        sync = (DEST / 'SyncDefineDto.cs').read_text(encoding='utf-8')
        self.assertEqual(re.findall(r'JsonPropertyName\("([^"]+)"\)', sync),
                         [name for _, name, _, kind, nr, tr in audit
                          if nr == tr == 0 and not api.excluded(name) and not api.excluded(kind)])
        counts = [str(stats[key]) for key in ('total_classes', 'total_fields', 'typed_fields',
                                              'dto_ref_fields', 'opaque_json_fields')]
        subprocess.run(['dotnet', protocol.DLL, *counts], cwd=DEST, check=True,
                       env=dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1'))


if __name__ == '__main__':
    unittest.main()
