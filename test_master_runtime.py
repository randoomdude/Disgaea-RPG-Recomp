"""Test the projected data contract, C# verification, and local publication."""

from collections import Counter
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import recover_master_runtime as runtime


def fixture(path, *, missing_table=False, bad_audit=False, bad_enum=False, bad_default=False):
    with path.open('wb') as stream:
        stream.write(runtime.MAGIC)
        archive = runtime.Archive(stream, usernames=set())
        tables = ((1, 'm_example', 8), (2, 'm_standard', 2), (3, 'm_towerenemy', 3))
        archive.count(len(tables))
        for table_id, name, rows in tables:
            archive.count(table_id)
            archive.text(name)
            archive.count(rows)
            archive.byte(2)
            archive.byte(True)

        archive.count(3)
        archive.count(2)
        for target_id, ids in ((2, [7, 8]), (3, [7, 9, -2])):
            archive.count(target_id)
            archive.int_set(ids)
        archive.count(2)
        for column, alternate in (('m_standard_id', True), ('original_id', False)):
            archive.count(1)
            archive.text(column)
            archive.count(2)
            archive.byte(alternate)
            archive.byte(0 if alternate else 1)
            for value in (2, 2, 4, 2, 8):
                archive.count(value)
            for source, ref in ((1, 7), (2, 8), (3, None), (4, 0), (None, 9),
                                (6, 23), (6, 23), (8, -2)):
                archive.optional_id(source)
                archive.optional_id(ref)
            archive.link_rows([(None, 9), (6, 23), (6, 23), (8, -2)])
            archive.link_rows([
                (6, 23, 0), (8, -2, 2), (None, 9, int(alternate and not bad_audit)),
                (6, 23, 0),
            ])

        enum_checks = [
            ('Mode', [0, 1, 2], [0, 2], 0, [0, 2], [], [1]),
            ('Kind', [1, 2, 3], [1, 4], 1, [1], [4], [2, 3]),
            ('Type', [-2, 0], [1, 2], 2, [], [1, 2], [-2, 0]),
        ]
        archive.count(len(enum_checks))
        for name, members, observed, kind, inside, outside, unused in enum_checks:
            archive.count(1)
            archive.text('mode')
            archive.text(name)
            archive.byte(0)
            archive.int_set(members)
            archive.int_set(observed)
            archive.byte(kind)
            archive.count(len(observed))
            archive.count(len(inside))
            archive.int_set(inside)
            archive.int_set([19] if bad_enum and kind == 1 else outside)
            archive.int_set(unused)

        with closing(sqlite3.connect(':memory:')) as api:
            api.execute('CREATE TABLE delta_channels(type_id, ordinal, field_name, table_name, status, match_kind)')
            api.executemany('INSERT INTO delta_channels VALUES (?, ?, ?, ?, ?, ?)', [
                (10, 0, 't_avatar', 't_avatar', 'mapped', 'exact_table'),
                (10, 1, 't_avatars', 't_missing' if missing_table else 't_avatar',
                 'normalized_mapped', 'plural'),
                (10, 2, 't_avatar_id', 't_avatar', 'normalized_mapped', 'id_ref_table'),
                (10, 3, 'unused', None, 'unmapped', 'unmapped'),
            ])
            runtime.write_save(archive, '''
                CREATE TABLE t_avatar (
                    id INTEGER PRIMARY KEY, value INTEGER NOT NULL DEFAULT 4, UNIQUE (value)
                );
                CREATE INDEX ix_avatar ON t_avatar(value DESC, id);
            ''', api)

        runtime.write_constants(archive, (
            'field_token,owner,field,type,value\n'
            '1,Avatar,exponent,System.Single,1.2e-3\n'
            '2,Avatar,limit,System.UInt64,18446744073709551615\n'
            f'3,Avatar,marker,System.Char,{65536 if bad_default else 65535}\n'
            '4,Avatar,enabled,System.Boolean,True\n'
            '5,Avatar,title,System.String,Example\n'
            '6,Avatar,text,System.String,token_hidden\n'
        ).encode('ascii'), {'numeric_defaults': 4, 'string_defaults': 2})
    return archive.redactions


class RuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = cls.enterClassContext(TemporaryDirectory())
        cls.dll = runtime.compile_runtime(Path(cls.work))

    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.archive = self.work / runtime.ARCHIVE

    def raw(self):
        proc = subprocess.run(['dotnet', str(self.dll), str(self.archive)], capture_output=True,
                              check=False, env={**os.environ, **runtime.ENV})
        return proc.returncode, json.loads(proc.stdout)

    def test_relationship_counts_and_tower_resolution(self):
        fixture(self.archive)
        result = runtime.run_runtime(self.dll, self.archive)
        runtime.match_report(result, dict(
            relationships=2, rel_checks=2, rel_mismatches=0, rel_rows=16,
            resolved_links=4, empty_links=4, unresolved_links=8, towerenemy_relationships=1,
            towerenemy_resolved=1, orphan_links=5, sentinel_links=2,
            distinct_resolved_ids=4, resolved_with_alternates=5,
            roundtrip_bytes=self.archive.stat().st_size,
        ), 'Fixture links')

    def test_row_level_audit_mismatch(self):
        fixture(self.archive, bad_audit=True)
        status, result = self.raw()
        self.assertEqual(status, 1)
        self.assertEqual(result['rel_mismatches'], 1)
        self.assertEqual(result['parity_mismatches'], 1)
        self.assertEqual(result['errors'], ['relationship parity'])

    def test_enum_classification(self):
        fixture(self.archive)
        result = runtime.run_runtime(self.dll, self.archive)
        runtime.match_report(result, dict(enum_checks=3, enum_exact_subsets=1, enum_extra_db_codes=1,
                                          enum_disjoint=1, enum_mismatches=0), 'Fixture enums')

    def test_enum_codes_mismatch_with_same_classification(self):
        fixture(self.archive, bad_enum=True)
        status, result = self.raw()
        self.assertEqual(status, 1)
        self.assertEqual(result['enum_extra_db_codes'], 1)
        self.assertEqual(result['enum_mismatches'], 1)
        self.assertEqual(result['errors'], ['enum parity'])

    def test_missing_save_table_rejected(self):
        fixture(self.archive, missing_table=True)
        status, result = self.raw()
        self.assertEqual(status, 1)
        self.assertEqual(result['missing_save_tables'], 1)
        self.assertEqual(result['parity_mismatches'], 1)
        self.assertEqual(result['errors'], ['delta save coverage'])

    def test_save_schema_and_typed_defaults(self):
        self.assertEqual(fixture(self.archive), Counter(constant_values=1))
        self.assertNotIn(b'token_hidden', self.archive.read_bytes())
        result = runtime.run_runtime(self.dll, self.archive)
        runtime.match_report(result, dict(
            save_tables=1, save_columns=2, save_indexes=2, delta_channels=3, delta_save_tables=1,
            delta_exact=1, delta_id_ref=1, delta_plural=1, missing_save_tables=0,
            all_defaults=6, numeric_defaults=4, string_defaults=2, redacted_string_defaults=1,
        ), 'Fixture save and defaults')
        fixture(self.archive, bad_default=True)
        status, result = self.raw()
        self.assertEqual(status, 1)
        self.assertEqual(result['errors'], ['invalid numeric default'])

    def test_malformed_archives_rejected(self):
        fixture(self.archive)
        valid = self.archive.read_bytes()
        for name, malformed in {
            'empty': b'',
            'marker': b'XXXX' + valid[4:],
            'truncated': valid[:-1],
            'trailing': valid + b'\0',
            'negative count': valid[:4] + b'\xff' * 4 + valid[8:],
            'high count': valid[:4] + b'\xff\xff\xff\x7f' + valid[8:],
            'noncanonical flag': valid.replace(b'm_example\x08\0\0\0\x02\x01',
                                               b'm_example\x08\0\0\0\x02\x02', 1),
            'invalid text': valid.replace(b'm_example', b'm_\xffxample', 1),
        }.items():
            with self.subTest(name=name):
                self.assertNotEqual(malformed, valid)
                self.archive.write_bytes(malformed)
                self.assertEqual(self.raw(), (2, {'errors': ['invalid archive']}))

    def test_reproducible_build(self):
        other = runtime.compile_runtime(self.work)
        self.assertEqual(runtime.digest(self.dll), runtime.digest(other))
        self.assertEqual(self.dll.read_bytes(), other.read_bytes())
        self.assertEqual(self.dll.with_name(runtime.CONFIG).read_bytes(),
                         other.with_name(runtime.CONFIG).read_bytes())

    def test_publication_rollback(self):
        stage = self.work / 'stage'
        stage.mkdir()
        recovery = self.work / 'recovery'
        target = recovery / 'master_runtime'
        target.mkdir(parents=True)
        for name in runtime.ARTIFACTS[:-1]:
            shutil.copyfile(self.dll.with_name(name), stage / name)
        established = {target / runtime.DLL: b'previous assembly',
                       target / 'verified.json': b'previous verification',
                       recovery / runtime.SUMMARY: b'previous summary'}
        for path, value in established.items():
            path.write_bytes(value)
        before = Path.replace

        def fail_one_move(path, destination):
            if path == stage / runtime.CONFIG:
                raise OSError('simulated publication failure')
            return before(path, destination)

        summary = {'dll_sha256': runtime.digest(stage / runtime.DLL)}
        with patch.object(Path, 'replace', fail_one_move), self.assertRaisesRegex(OSError, 'simulated'):
            runtime.publish(stage, recovery, summary)
        self.assertEqual({p: p.read_bytes() for p in recovery.rglob('*') if p.is_file()}, established)

    def test_publication_requires_archive_removal(self):
        self.archive.touch()
        with self.assertRaisesRegex(ValueError, 'archive still present'):
            runtime.publish(self.work, self.work, {})

    def test_live_parity_and_published_output(self):
        inputs = runtime.Inputs()
        paths = inputs.paths()
        pins, reports, source = runtime.read_pins(paths)
        redactions = runtime.write_archive(self.archive, paths, pins, reports, source)
        expected = runtime.run_runtime(self.dll, self.archive)
        runtime.match_report(expected, dict(**runtime.EXPECTED, resolved_links=1105148,
                                            empty_links=481656, missing_save_tables=0), 'Live parity')
        target = inputs.recovery / 'master_runtime'
        root_summary = inputs.recovery / runtime.SUMMARY
        self.assertEqual(root_summary.read_bytes(), (target / 'verified.json').read_bytes())
        self.assertEqual({file.name for file in target.iterdir()}, set(runtime.ARTIFACTS))
        self.assertFalse((inputs.recovery / runtime.ARCHIVE).exists())
        self.assertEqual((target / runtime.DLL).read_bytes(), self.dll.read_bytes())
        self.assertEqual(json.loads(root_summary.read_bytes()), dict(
            **source, **expected, **redactions, dll_sha256=runtime.digest(self.dll),
            schema_sha256=pins['schema'],
        ))


class PrivacyAndPinTests(unittest.TestCase):
    def test_clean_import(self):
        code = ('import sys; import recover_master_runtime; '
                'assert not any(n == "UnityPy" or n.startswith("UnityPy.") for n in sys.modules)')
        subprocess.run([sys.executable, '-B', '-c', code], cwd=runtime.ROOT, check=True)

    def test_username_sources_and_boundaries(self):
        with (patch.object(Path, 'home', return_value=Path('LongProfile')),
              patch.dict(os.environ, {'USERNAME': 'OS', 'USER': 'Z'}),
              patch.object(runtime.getpass, 'getuser', return_value='Fallback')):
            self.assertEqual(runtime.local_usernames(), {'LongProfile', 'OS', 'Z', 'Fallback'})
            for value in ('xxlongprofileyy', 'end_FALLBACK9', 'x_os_y', 'z!', '日本_z_日本'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    runtime.validate_text(value)
            runtime.validate_text('positional zoo dozen')
        with patch.object(runtime.getpass, 'getuser', side_effect=OSError):
            self.assertIsNone(runtime.safe_getpass_user())

    def test_paths_and_sensitive_text(self):
        roots = 'etc home Users usr lib bin sbin srv var tmp opt root mnt workspace private Volumes System Applications Library'
        for root in roots.split():
            with self.subTest(root=root), self.assertRaises(ValueError):
                runtime.validate_text(f'x=prefix/{root}/file', set())
        for value in (r'C:\sandbox\file', r'\\host\share', 'file:///custom/dir',
                      '/custom/dir', 'TokenValue', 'LoginResult', 'license_info',
                      'primary_key', 'foreign_key', 'HashSet', 'encrypted', 'dmm'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                runtime.validate_text(value, set())

    def test_json_exemptions_apply_to_exact_labels_only(self):
        for label in runtime.DIGEST_LABELS:
            runtime.validate_json({label: 'aabbcc'}, set())
            for value in ('sha256', 'abSensitiveUsercd', 'prefix/Applications/file'):
                with self.subTest(label=label, value=value), self.assertRaises(ValueError):
                    runtime.validate_json({label: [{'detail': value}]}, {'SensitiveUser'})
        for label in ('DLL_SHA256', 'other_sha256', 'identity_key', 'auth'):
            with self.subTest(label=label), self.assertRaises(ValueError):
                runtime.validate_json({label: 'aabbcc'}, set())

    def test_dll_usernames_in_single_and_wide_encodings(self):
        for encoding in ('utf-8', 'utf-16-le'):
            for location in ('some/lOngUserSuffix', 'some/Jo/file', r'some\JO\file', 'some/jo'):
                with self.subTest(encoding=encoding, location=location), self.assertRaises(ValueError):
                    runtime.validate_dll(b'\xff' + location.encode(encoding) + b'\0\0', {'jo', 'LongUser'})
            runtime.validate_dll('Jo s/jojo/file jo/else'.encode(encoding), {'jo'})
            with self.assertRaises(ValueError):
                runtime.validate_dll('prefix/Volumes/file'.encode(encoding), set())

    def test_pin_drift(self):
        inputs = runtime.Inputs()
        original = inputs.paths()
        pins, _, _ = runtime.read_pins(original)
        with TemporaryDirectory() as temp:
            for label in ('catalog', 'metadata', 'constants', 'schema', 'sem_report', 'api_report',
                          'bundle_report', 'enum_db'):
                with self.subTest(label=label):
                    altered = Path(temp) / label
                    with altered.open('wb') as stream:
                        stream.write(b'changed')
                    with self.assertRaisesRegex(ValueError, 'Inputs changed'):
                        runtime.verify_unchanged({**original, label: altered}, pins)
            schema = Path(temp) / 'schema'
            schema.write_bytes(original['schema'].read_bytes() + b'\n')
            with self.assertRaisesRegex(ValueError, 'Save schema pin mismatch'):
                runtime.read_pins(replace(inputs, schema=schema).paths())
            constants = Path(temp) / 'constants'
            constants.write_bytes(original['constants'].read_bytes() + b'\n')
            with self.assertRaisesRegex(ValueError, 'Constants pin mismatch'):
                runtime.read_pins({**original, 'constants': constants})


if __name__ == '__main__':
    unittest.main()
