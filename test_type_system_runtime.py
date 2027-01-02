"""Verify the pure .NET 6 type-system runtime on synthetic fixtures and live Pass 13/14 DBs."""
from contextlib import closing
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import recover_type_system_runtime as tsr


RECOVERY = tsr.OUT / 'recovery'
TARGET = RECOVERY / 'type_system_runtime'


class PrivacyTests(unittest.TestCase):
    def test_clean_import(self):
        subprocess.run(
            [sys.executable, '-B', '-c',
             "import sys, recover_type_system_runtime; "
             "mods = {n.split('.')[0] for n in sys.modules}; "
             "assert 'UnityPy' not in mods and 'metadata_extract' not in mods"],
            check=True,
        )

    def test_paths(self):
        roots = ('etc home Users usr lib bin sbin srv var tmp opt root mnt workspace private '
                 'Volumes System Applications Library').split()
        for value in [r'Z:\a', 'c:/a', r'\\pc\folder', '//pc/share', 'FiLE:///foo', '/foo',
                      *('nested/' + root.upper() + '/a' for root in roots)]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                tsr.validate_text(value, set())
        tsr.validate_text('Game.Battle.UnitController', set())

    def test_json_exemptions_are_exact_and_only_for_names(self):
        for name in sorted(tsr.EXEMPT_JSON_KEYS):
            tsr.validate_json({name: 'abc'}, set())
            for value in (name, 'X' + name, name.upper(), 'HashSet', 'AppGuard', 'Org.BouncyCastle',
                          'dmm', 'DPoint', 'token', 'password', 'auth', 'login', 'secret', 'encrypt',
                          'key', 'license', 'crypt', 'sign', 'cert', 'session', 'Unagi.Payment'):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    tsr.validate_json({name: [{'a': value}]}, set())
                if value != name:
                    with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                        tsr.validate_json({'a': [{value: 1}]}, set())

    def test_usernames(self):
        with patch.object(Path, 'home', return_value=Path('Alice')), \
                patch.dict(os.environ, USERNAME='Bob', USER='Jo'), \
                patch.object(tsr.getpass, 'getuser', return_value='X'):
            for value in ('aAlicEb', 'xbOb!', 'hi_JO_there', 'x', 'a_X_2'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    tsr.validate_json({'a': [value]})
            tsr.validate_text('joined 2Jo abcX')
        with patch.object(tsr.getpass, 'getuser', side_effect=OSError):
            self.assertIsNone(tsr.safe_getpass_user())

    def test_dll_short_and_long_users(self):
        for encoding in ('utf-8', 'utf-16le'):
            users = {'z', 'AX', 'Alice'}
            tsr.validate_dll('z MAX ax z/ temp/az/ zzz'.encode(encoding), users)
            for value in ('SomeALiCEx', r'C:\z\file', '/Ax/', '/AX', 'bin/Z'):
                with self.subTest(value=value, encoding=encoding), self.assertRaises(ValueError):
                    tsr.validate_dll(value.encode(encoding), users)

    def test_redaction_counts_occurrences_and_preserves_safe_text(self):
        stream = BytesIO()
        writer = tsr.Archive(stream, {'Alice'})
        for name in ('Alice', 'Alice', 'secret', '/tmp/a', 'SafeType'):
            writer.text('assembly_name', name)
        self.assertEqual(writer.redactions, {'assembly_name': 4})
        self.assertEqual(stream.getvalue(), struct.pack('<5i', 0, 0, 0, 0, 8) + b'SafeType')


def synthetic_dbs():
    disp = sqlite3.connect(':memory:')
    disp.executescript("""
        CREATE TABLE inheritance(owner INTEGER PRIMARY KEY, parent_ref INTEGER, parent_id INTEGER);
        CREATE TABLE methods(method_id INTEGER PRIMARY KEY, owner INTEGER, token INTEGER,
            flags INTEGER, impl_flags INTEGER, slot INTEGER, arity INTEGER);
        CREATE TABLE references_by_id(method_id INTEGER PRIMARY KEY, owner INTEGER, token INTEGER,
            flags INTEGER, arity INTEGER);
        CREATE TABLE dispatch(owner INTEGER, slot INTEGER, kind TEXT, target_method INTEGER,
            method_spec INTEGER, PRIMARY KEY(owner, slot));
        CREATE TABLE contracts(owner INTEGER, declaration INTEGER, slot INTEGER,
            PRIMARY KEY(owner, declaration));
        CREATE TABLE overrides(method_id INTEGER PRIMARY KEY, base_method INTEGER, depth INTEGER);
        CREATE TABLE unresolved_overrides(method_id INTEGER PRIMARY KEY, boundary_owner INTEGER,
            parent_ref INTEGER, resolved_depth INTEGER);
        CREATE TABLE override_candidates(method_id INTEGER, candidate_method INTEGER,
            candidate_owner INTEGER, PRIMARY KEY(method_id, candidate_method));
        CREATE TABLE accessors(owner INTEGER, member_token INTEGER, role TEXT, method_id INTEGER,
            PRIMARY KEY(owner, member_token, role));
        CREATE TABLE generic_owners(container_id INTEGER PRIMARY KEY, owner INTEGER,
            is_method INTEGER, parameter_count INTEGER);
        CREATE TABLE generic_parameters(parameter_id INTEGER PRIMARY KEY, container_id INTEGER,
            position INTEGER, flags INTEGER);
        CREATE TABLE generic_constraints(parameter_id INTEGER, position INTEGER,
            type_ref INTEGER, type_id INTEGER, PRIMARY KEY(parameter_id, position));

        -- Types:
        -- 0: root (absent parent) -> depth 0
        -- 1: parent 0 -> depth 1
        -- 2: parent 1 -> depth 2
        -- 3: unresolved parent (parent_ref=500, parent_id=NULL) -> depth 0
        -- 4: parent 3 -> depth 1 (reaches unresolved boundary 3 at depth 1)
        -- 5: parent external 900 -> depth 1 (used for external chain override at depth 2 -> 901)
        INSERT INTO inheritance VALUES (0, -1, NULL);
        INSERT INTO inheritance VALUES (1, 10, 0);
        INSERT INTO inheritance VALUES (2, 11, 1);
        INSERT INTO inheritance VALUES (3, 500, NULL);
        INSERT INTO inheritance VALUES (4, 12, 3);
        INSERT INTO inheritance VALUES (5, 13, 900);

        -- Methods (0..5)
        INSERT INTO methods VALUES (0, 0, 1000, 0, 0, 0, 1);
        INSERT INTO methods VALUES (1, 1, 1001, 0, 0, 0, 1);
        INSERT INTO methods VALUES (2, 2, 1002, 0, 0, 0, 1);
        INSERT INTO methods VALUES (3, 4, 1003, 0, 0, 0, 0);
        INSERT INTO methods VALUES (4, 5, 1004, 0, 0, 0, 2);
        INSERT INTO methods VALUES (5, 1, 1005, 0, 0, NULL, 0);

        -- References (includes methods 0..2, external iface decl 800, external base 801 on owner 901)
        INSERT INTO references_by_id VALUES (0, 0, 1000, 0, 1);
        INSERT INTO references_by_id VALUES (1, 1, 1001, 0, 1);
        INSERT INTO references_by_id VALUES (2, 2, 1002, 0, 1);
        INSERT INTO references_by_id VALUES (800, 950, 2000, 0, 1);
        INSERT INTO references_by_id VALUES (801, 901, 2001, 0, 2);

        -- Dispatch: 1 direct, 1 spec, 1 empty
        INSERT INTO dispatch VALUES (2, 0, 'direct', 2, NULL);
        INSERT INTO dispatch VALUES (2, 1, 'spec', NULL, 777);
        INSERT INTO dispatch VALUES (2, 2, 'empty', NULL, NULL);

        -- Contracts: 1 direct (arity 1 == 1), 1 spec
        INSERT INTO contracts VALUES (2, 800, 0);
        INSERT INTO contracts VALUES (2, 1, 1);

        -- Overrides: method 2 -> base 0 (depth 2, in-graph), method 4 -> base 801 (depth 2, external chain)
        INSERT INTO overrides VALUES (2, 0, 2);
        INSERT INTO overrides VALUES (4, 801, 2);

        -- Unresolved override: method 3 on owner 4 -> boundary 3 (parent_ref 500, depth 1)
        INSERT INTO unresolved_overrides VALUES (3, 3, 500, 1);
        INSERT INTO override_candidates VALUES (3, 0, 0);

        -- Accessor: get on owner 1 -> method 5
        INSERT INTO accessors VALUES (1, 3000, 'get', 5);

        -- Generics: 1 type (owner 2, 1 param), 1 method (method 5, 1 param), 2 constraints (1 resolved, 1 unresolved)
        INSERT INTO generic_owners VALUES (10, 2, 0, 1);
        INSERT INTO generic_owners VALUES (11, 5, 1, 1);
        INSERT INTO generic_parameters VALUES (100, 10, 0, 0);
        INSERT INTO generic_parameters VALUES (101, 11, 0, 0);
        INSERT INTO generic_constraints VALUES (100, 0, 50, 1);
        INSERT INTO generic_constraints VALUES (101, 0, 51, NULL);
    """)

    attr = sqlite3.connect(':memory:')
    attr.executescript("""
        CREATE TABLE ac_attribute_instances(instance_id INTEGER PRIMARY KEY, range_idx INTEGER,
            target_kind TEXT, target_id INTEGER, owner_type_id INTEGER, attr_ctor_id INTEGER,
            attr_type_id INTEGER, arg_count INTEGER, field_count INTEGER, prop_count INTEGER,
            redacted_args INTEGER);
        CREATE TABLE state_machines(method_id INTEGER PRIMARY KEY, owner_type_id INTEGER,
            kind TEXT, state_machine_type_ref INTEGER, state_machine_type_id INTEGER,
            owner_name TEXT, method_name TEXT, state_machine_name TEXT);
        CREATE TABLE require_components(owner_type_id INTEGER, ordinal INTEGER,
            required_type_ref INTEGER, required_type_id INTEGER, required_type_name TEXT,
            PRIMARY KEY(owner_type_id, ordinal));
        CREATE TABLE serialize_fields(field_id INTEGER PRIMARY KEY, owner_type_id INTEGER,
            has_hide_in_inspector INTEGER, has_tooltip INTEGER, has_header INTEGER,
            has_range INTEGER, owner_name TEXT, field_name TEXT);
        CREATE TABLE custom_api_annotations(property_id INTEGER PRIMARY KEY, owner_type_id INTEGER,
            has_to_snake INTEGER, has_require INTEGER, owner_name TEXT, property_name TEXT);

        INSERT INTO ac_attribute_instances VALUES (1, 0, 'assembly', 0, NULL, 10, 20, 0, 0, 0, 0);
        INSERT INTO ac_attribute_instances VALUES (2, 1, 'type', 2, 2, 11, 21, 1, 0, 0, 0);
        INSERT INTO state_machines VALUES (1, 1, 'iterator', 300, 2, 'Unit', 'Run', 'RunState');
        INSERT INTO state_machines VALUES (5, 1, 'async', 301, 2, 'Unit', 'LoadAsync', 'secret_sm');
        INSERT INTO require_components VALUES (2, 0, 400, 1, 'BaseComp');
        INSERT INTO serialize_fields VALUES (50, 2, 1, 0, 0, 1, 'ChildUnit', 'hpValue');
        INSERT INTO custom_api_annotations VALUES (60, 2, 1, 1, 'ChildUnit', 'ItemId');
    """)

    nat = sqlite3.connect(':memory:')
    nat.executescript("""
        CREATE TABLE provenance(verified_native_bodies INTEGER);
        CREATE TABLE assemblies(assembly_id INTEGER PRIMARY KEY, image_id INTEGER,
            ref_start INTEGER, ref_count INTEGER, name_redacted INTEGER, name TEXT);
        CREATE TABLE assembly_refs(assembly_id INTEGER, position INTEGER, target_assembly_id INTEGER,
            PRIMARY KEY(assembly_id, position));
        CREATE TABLE indirect_call_ranges(range_id INTEGER PRIMARY KEY, start_idx INTEGER,
            param_count INTEGER, resolved_count INTEGER);
        CREATE TABLE indirect_call_params(range_id INTEGER, position INTEGER,
            type_ref INTEGER, type_id INTEGER, PRIMARY KEY(range_id, position));
        CREATE TABLE field_refs(field_ref_id INTEGER PRIMARY KEY, type_ref INTEGER,
            type_id INTEGER, field_local_index INTEGER, field_id INTEGER);
        CREATE TABLE field_marshaled_sizes(ordinal INTEGER PRIMARY KEY, field_id INTEGER,
            type_ref INTEGER, type_id INTEGER, marshaled_size INTEGER);
        CREATE TABLE method_mapping_categories(category TEXT PRIMARY KEY, method_count INTEGER);

        INSERT INTO provenance VALUES (0);
        INSERT INTO assemblies VALUES (0, 0, 0, 1, 0, 'Assembly-CSharp');
        INSERT INTO assemblies VALUES (1, 1, 1, 0, 0, 'mscorlib');
        INSERT INTO assembly_refs VALUES (0, 0, 1);
        INSERT INTO indirect_call_ranges VALUES (0, 0, 2, 1);
        INSERT INTO indirect_call_ranges VALUES (1, 2, 1, 1);
        INSERT INTO indirect_call_params VALUES (0, 0, 10, 1);
        INSERT INTO indirect_call_params VALUES (0, 1, 11, NULL);
        INSERT INTO indirect_call_params VALUES (1, 0, 12, 2);
        INSERT INTO field_refs VALUES (0, 10, 1, 0, 50);
        INSERT INTO field_marshaled_sizes VALUES (0, 50, 10, 1, 4);
        INSERT INTO method_mapping_categories VALUES ('other', 5);
        INSERT INTO method_mapping_categories VALUES ('runtime', 1);
    """)
    return {'dispatch': disp, 'attributes': attr, 'native_registration': nat}


def make_synthetic(**changes):
    dbs = synthetic_dbs()
    try:
        for name, sql in changes.items():
            dbs[name].executescript(sql)
        stream = BytesIO()
        redactions = tsr.Archive(stream, set()).write(dbs)
        return stream.getvalue(), redactions
    finally:
        for db in dbs.values():
            db.close()


@unittest.skipUnless(shutil.which('dotnet'), 'Requires .NET SDK')
class RuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.dll = tsr.compile_runtime(cls.root)
        cls.archive = cls.root / tsr.ARCHIVE
        cls.scratch = cls.root / 'scratch.bin'
        cls.raw, cls.redactions = make_synthetic()
        cls.archive.write_bytes(cls.raw)
        cls.report = tsr.run_runtime(cls.dll, cls.archive)

    def test_build_reproducible(self):
        with TemporaryDirectory() as second:
            other = tsr.compile_runtime(Path(second))
            self.assertEqual(self.dll.read_bytes(), other.read_bytes())

    def test_synthetic_counts_redactions_and_inspect(self):
        self.assertNotIn(b'secret_sm', self.raw)
        self.assertEqual(self.redactions, {'redacted_strings': 1, 'redacted_by_field': {'state_machine_name': 1}})
        expected = dict(
            types=6, methods=6, references=5,
            parents_resolved=4, parents_unresolved=1, parents_absent=1,
            inheritance_max_depth=2,
            dispatch_slots=3, dispatch_direct=1, dispatch_spec=1, dispatch_empty=1,
            contracts=2, contracts_direct=1, contracts_spec=1,
            overrides=2, overrides_in_graph=1, overrides_external_chain=1,
            unresolved_overrides=1, override_candidates=1, override_candidates_distinct_methods=1,
            accessors=1, accessors_get=1, accessors_set=0, accessors_add=0, accessors_remove=0,
            generic_owners=2, generic_types=1, generic_methods=1, generic_parameters=2,
            generic_constraints=2, generic_constraints_resolved=1, generic_constraints_unresolved=1,
            ac_attribute_instances=2, state_machines=2, state_machines_iterator=1, state_machines_async=1,
            require_components=1, serialize_fields=1, custom_api_annotations=1,
            assemblies=2, assembly_refs=1, assembly_csharp_refs=1,
            indirect_call_ranges=2, indirect_call_params=3, indirect_call_params_resolved=2,
            field_refs=1, field_refs_resolved=1,
            field_marshaled_sizes=1, field_marshaled_sizes_resolved=1,
            method_mapping_total=6, verified_native_bodies=0,
            parity_mismatches=0, roundtrip_bytes=len(self.raw), errors=[],
        )
        for k, v in expected.items():
            self.assertEqual(self.report[k], v, k)
        self.assertEqual(self.report['inheritance_depth_histogram'], {'0': 2, '1': 3, '2': 1})

        inspected = tsr.run_runtime(self.dll, self.archive, inspect_type_id=2)['inspect']
        self.assertEqual(inspected, dict(
            type_id=2, parent_id=1, parent_ref=11, parent_status='resolved',
            inheritance_depth=2, method_count=1, dispatch_slots=3,
            dispatch_direct=1, dispatch_spec=1, dispatch_empty=1,
            contracts=2, overrides=1, unresolved_overrides=0, accessors=0,
            state_machines=0, require_components=1, serialize_fields=1, custom_api_annotations=1,
        ))
        inspected3 = tsr.run_runtime(self.dll, self.archive, inspect_type_id=3)['inspect']
        self.assertEqual(inspected3['parent_status'], 'unresolved')
        self.assertEqual(inspected3['inheritance_depth'], 0)
        with self.assertRaises(ValueError):
            tsr.run_runtime(self.dll, self.archive, inspect_type_id=99999)

    def test_inheritance_cycle_rejected(self):
        for desc, sql in [
            ('self-cycle', 'UPDATE inheritance SET parent_ref=0, parent_id=0 WHERE owner=0'),
            ('3-node cycle', 'UPDATE inheritance SET parent_ref=99, parent_id=2 WHERE owner=0'),
        ]:
            with self.subTest(desc=desc), self.assertRaises(ValueError):
                raw, _ = make_synthetic(dispatch=sql)
                self.scratch.write_bytes(raw)
                tsr.run_runtime(self.dll, self.scratch)

    def test_override_depth_and_separation_rejected(self):
        cases = [
            ('wrong depth', 'UPDATE overrides SET depth=1 WHERE method_id=2'),
            ('depth 0', 'UPDATE overrides SET depth=0 WHERE method_id=2'),
            ('arity mismatch', 'UPDATE references_by_id SET arity=9 WHERE method_id=0'),
            ('crosses absent parent', 'UPDATE overrides SET depth=3 WHERE method_id=2'),
            ('overlap resolved+unresolved', 'INSERT INTO unresolved_overrides VALUES (2, 3, 500, 1)'),
            ('candidate on resolved', 'UPDATE override_candidates SET method_id=2 WHERE method_id=3'),
            ('unresolved wrong boundary', 'UPDATE unresolved_overrides SET boundary_owner=0 WHERE method_id=3'),
        ]
        for desc, sql in cases:
            with self.subTest(desc=desc), self.assertRaises(ValueError):
                raw, _ = make_synthetic(dispatch=sql)
                self.scratch.write_bytes(raw)
                tsr.run_runtime(self.dll, self.scratch)

    def test_dispatch_contract_accessor_and_attribute_integrity_rejected(self):
        cases = [
            ('spec with target_method', 'dispatch',
             "UPDATE dispatch SET target_method=2 WHERE owner=2 AND slot=1"),
            ('direct with method_spec', 'dispatch',
             "UPDATE dispatch SET method_spec=777 WHERE owner=2 AND slot=0"),
            ('contract on empty slot', 'dispatch',
             "INSERT INTO contracts VALUES (2, 801, 2)"),
            ('contract arity mismatch', 'dispatch',
             "UPDATE references_by_id SET arity=5 WHERE method_id=800"),
            ('accessor owner mismatch', 'dispatch',
             "UPDATE accessors SET owner=2 WHERE method_id=5"),
            ('dangling state_machine_type_id', 'attributes',
             "UPDATE state_machines SET state_machine_type_id=9999 WHERE method_id=1"),
            ('null state_machine_type_id', 'attributes',
             "UPDATE state_machines SET state_machine_type_id=NULL WHERE method_id=1"),
            ('verified_native_bodies nonzero', 'native_registration',
             "UPDATE provenance SET verified_native_bodies=1"),
            ('non-contiguous indirect_call_ranges', 'native_registration',
             "UPDATE indirect_call_ranges SET start_idx=5 WHERE range_id=1"),
            ('method_mapping sum mismatch', 'native_registration',
             "UPDATE method_mapping_categories SET method_count=99 WHERE category='other'"),
        ]
        for desc, db_name, sql in cases:
            with self.subTest(desc=desc), self.assertRaises(ValueError):
                raw, _ = make_synthetic(**{db_name: sql})
                self.scratch.write_bytes(raw)
                tsr.run_runtime(self.dll, self.scratch)

    def test_corrupted_archive_rejected(self):
        for desc, raw in [
            ('empty', b''),
            ('bad magic', b'XXXX' + self.raw[4:]),
            ('truncated', self.raw[:-1]),
            ('trailing byte', self.raw + b'\0'),
            ('negative count', b'TSR1\x00\x00\x00\x00\xff\xff\xff\xff'),
            ('invalid utf8', self.raw.replace(b'ChildUnit', b'\xffhildUnit', 1)),
        ]:
            with self.subTest(desc=desc), self.assertRaises(ValueError):
                self.scratch.write_bytes(raw)
                tsr.run_runtime(self.dll, self.scratch)


class PublicationTests(unittest.TestCase):
    def test_atomic_rollback_and_archive_guard(self):
        with TemporaryDirectory() as tmp:
            recovery = Path(tmp)
            stage = recovery / 'stage'
            stage.mkdir()
            target = recovery / 'type_system_runtime'
            target.mkdir()
            for name in tsr.ARTIFACTS:
                (stage / name).write_bytes(b'{}')
                if name != tsr.CONFIG:
                    (target / name).write_bytes(b'old')
            (recovery / tsr.SUMMARY).write_bytes(b'original')
            summary = dict(dll_sha256=tsr.digest(stage / tsr.DLL))
            archive = stage / tsr.ARCHIVE
            archive.touch()
            with self.assertRaisesRegex(ValueError, 'archive cleanup'):
                tsr.publish(stage, recovery, summary)
            archive.unlink()
            replace = Path.replace

            def failing_replace(src, dest):
                if src == stage / tsr.SUMMARY:
                    raise OSError('injected late failure')
                return replace(src, dest)

            with patch.object(Path, 'replace', failing_replace), self.assertRaisesRegex(OSError, 'injected'):
                tsr.publish(stage, recovery, summary)
            self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()},
                             {name: b'old' for name in tsr.ARTIFACTS if name != tsr.CONFIG})
            self.assertEqual((recovery / tsr.SUMMARY).read_bytes(), b'original')
            self.assertFalse(list(recovery.rglob('*.bak')))


@unittest.skipUnless(
    (tsr.OUT / 'code.json').is_file()
    and (RECOVERY / 'dispatch.sqlite3').is_file()
    and (RECOVERY / 'attributes.sqlite3').is_file()
    and (RECOVERY / 'native_registration.sqlite3').is_file(),
    'Requires local Pass 13/14 snapshot',
)
class LiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.recovery = cls.root / 'recovery'
        cls.recovery.mkdir()
        shutil.copyfile(tsr.OUT / 'code.json', cls.root / 'code.json')
        for file_name in (
            'dispatch.sqlite3',
            'attributes.sqlite3', 'attributes_summary.json',
            'native_registration.sqlite3', 'native_registration_summary.json',
        ):
            shutil.copyfile(RECOVERY / file_name, cls.recovery / file_name)

    def test_code_and_summary_pins(self):
        code = self.root / 'code.json'
        original = code.read_bytes()
        for field in ('version', 'dmm_metadata_sha256', 'types', 'methods'):
            try:
                code.write_text(json.dumps({**json.loads(original), field: 'bad'}), encoding='utf-8')
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'code pins'), \
                        patch.object(tsr, 'TemporaryDirectory', side_effect=AssertionError):
                    tsr.build(self.root)
            finally:
                code.write_bytes(original)

        attr_sum = self.recovery / 'attributes_summary.json'
        orig_attr = attr_sum.read_bytes()
        try:
            attr_sum.write_text(json.dumps({**json.loads(orig_attr), 'retained_instances': 0}), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'attributes summary'), tsr.snapshot(self.root):
                self.fail('summary drift')
        finally:
            attr_sum.write_bytes(orig_attr)

        nat_sum = self.recovery / 'native_registration_summary.json'
        orig_nat = nat_sum.read_bytes()
        try:
            nat_sum.write_text(json.dumps({**json.loads(orig_nat), 'verified_native_bodies': 1}), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'native_registration summary'), tsr.snapshot(self.root):
                self.fail('summary drift')
        finally:
            nat_sum.write_bytes(orig_nat)

    def test_snapshot_readonly_and_late_drift(self):
        path = self.recovery / 'attributes_summary.json'
        original = path.read_bytes()
        try:
            with self.assertRaisesRegex(ValueError, 'input drift'), tsr.snapshot(self.root) as (_, dbs):
                for db in dbs.values():
                    with self.assertRaises(sqlite3.OperationalError):
                        db.execute("DELETE FROM provenance")
                path.write_bytes(original + b' ')
        finally:
            path.write_bytes(original)

    def test_live_full_corpus_and_published_artifacts(self):
        def guarded_publish(pairs):
            self.assertFalse(list(self.recovery.rglob(tsr.ARCHIVE)))
            return tsr.recover_media_and_ui.publish_atomic_set(pairs)

        with patch.object(tsr, 'publish_atomic_set', side_effect=guarded_publish) as atomic:
            report = tsr.build(self.root)
            atomic.assert_called_once()

        self.assertEqual(report['errors'], [])
        self.assertEqual(report['parity_mismatches'], 0)
        self.assertGreater(report['roundtrip_bytes'], 0)
        self.assertEqual(report['verified_native_bodies'], 0)
        self.assertEqual(report['types'], 12128)
        self.assertEqual(report['methods'], 82515)
        self.assertEqual(report['parents_unresolved'], 513)
        self.assertEqual(report['dispatch_slots'], 90108)
        self.assertEqual(report['dispatch_direct'], 88757)
        self.assertEqual(report['dispatch_spec'], 1060)
        self.assertEqual(report['dispatch_empty'], 291)
        self.assertEqual(report['contracts'], 22710)
        self.assertEqual(report['overrides'], 3837)
        self.assertEqual(report['unresolved_overrides'], 389)
        self.assertEqual(report['override_candidates'], 69)
        self.assertEqual(report['override_candidates_distinct_methods'], 38)
        self.assertEqual(report['accessors'], 23747)
        self.assertEqual(report['generic_parameters'], 1033)
        self.assertEqual(report['generic_constraints'], 400)
        self.assertEqual(report['ac_attribute_instances'], 49329)
        self.assertEqual(report['state_machines'], 1501)
        self.assertEqual(report['state_machines_iterator'], 1494)
        self.assertEqual(report['state_machines_async'], 7)
        self.assertEqual(report['require_components'], 29)
        self.assertEqual(report['serialize_fields'], 12622)
        self.assertEqual(report['custom_api_annotations'], 17)
        self.assertEqual(report['assemblies'], 66)
        self.assertEqual(report['assembly_refs'], 364)
        self.assertEqual(report['assembly_csharp_refs'], 32)
        self.assertEqual(report['indirect_call_ranges'], 2994)
        self.assertEqual(report['indirect_call_params'], 9177)
        self.assertEqual(report['indirect_call_params_resolved'], 7810)
        self.assertEqual(report['field_refs'], 838)
        self.assertEqual(report['field_marshaled_sizes'], 6636)
        self.assertEqual(report['method_mapping_total'], 82515)
        self.assertEqual(report['inheritance_max_depth'], 5)
        self.assertEqual(report['inheritance_depth_histogram'],
                         {'0': 723, '1': 9143, '2': 1255, '3': 922, '4': 73, '5': 12})

        built = self.recovery / 'type_system_runtime'
        for directory in [built, TARGET] if TARGET.exists() else [built]:
            self.assertEqual({p.name for p in directory.iterdir()}, set(tsr.ARTIFACTS))
            self.assertFalse(list(directory.rglob(tsr.ARCHIVE)))
            self.assertEqual((directory / 'verified.json').read_bytes(),
                             (directory.parent / tsr.SUMMARY).read_bytes())
            self.assertEqual(json.loads((directory / 'verified.json').read_bytes()), report)
            self.assertEqual(tsr.digest(directory / tsr.DLL), report['dll_sha256'])
            tsr.validate_dll((directory / tsr.DLL).read_bytes())
            for path in directory.glob('*.json'):
                tsr.validate_json(json.loads(path.read_bytes()))
            for path in directory.glob('*.cs'):
                tsr.validate_text(path.read_text('utf-8'))
            self.assertEqual((directory / tsr.SOURCES[0]).read_text('utf-8'), tsr.RUNTIME)
            self.assertEqual((directory / tsr.SOURCES[1]).read_bytes(),
                             (tsr.TEMPLATES / (tsr.SOURCES[1] + '.in')).read_bytes())

        # Spot-check --inspect on live archive
        with tsr.snapshot(self.root) as (_, dbs):
            with TemporaryDirectory() as tmp:
                arch = Path(tmp) / tsr.ARCHIVE
                with arch.open('wb') as stream:
                    tsr.Archive(stream).write(dbs)
                ins = tsr.run_runtime(built / tsr.DLL, arch, inspect_type_id=1914)['inspect']
                self.assertEqual(ins['type_id'], 1914)
                self.assertGreater(ins['custom_api_annotations'], 0)


if __name__ == '__main__':
    unittest.main()
