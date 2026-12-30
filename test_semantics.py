"""Synthetic and installed-snapshot checks for the semantics audit."""

from collections import Counter
from contextlib import closing
import csv
from hashlib import sha256
from inspect import signature
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import recover_semantics as semantics


def in_memory():
    return closing(sqlite3.connect(':memory:'))


def empty_outputs():
    return {table: [] for table in semantics.OUTPUT_TABLES}


class InputAndPublicationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.inputs = semantics.Inputs(
            out=root / 'dmm', cache=root / 'cache', data=root / 'data',
            master=root / 'master.sqlite3', defaults=root / 'defaults.json',
        )
        self.files = self.inputs.files()
        for path in self.files.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'{}')
        self.files['catalog'].write_bytes(b'catalog data\r\n')
        self.files['metadata'].write_bytes(b'metadata data')
        self.files['declarations'].write_bytes(b'declarations\r\n')
        self.summary = {
            'catalog': sha256(self.files['catalog'].read_bytes()).hexdigest(),
            'metadata': sha256(self.files['metadata'].read_bytes()).hexdigest(),
            'declarations_sha256': sha256(self.files['declarations'].read_bytes()).hexdigest(),
            'version': semantics.VERSION,
            'sync_define_runtime_known': 0,
            'errors': [],
        }
        self.files['code'].write_text(json.dumps({
            'version': self.summary['version'], 'dmm_catalog': self.summary['catalog'],
            'dmm_metadata_sha256': self.summary['metadata'],
        }), encoding='utf-8')
        self.files['declaration_pins'].write_text(json.dumps(self.summary), encoding='utf-8')
        self.contents = semantics.file_contents(self.inputs)
        self.output_names = [
            semantics.DB_NAME, *(name for name, _ in semantics.OUTPUT_TABLES.values() if name),
            semantics.SUMMARY_NAME,
        ]

    def test_import_does_not_load_unitypy_in_clean_interpreter(self):
        result = subprocess.run(
            [sys.executable, '-B', '-c',
             "import sys, recover_semantics; assert 'UnityPy' not in sys.modules; print('OK')"],
            cwd=Path(semantics.__file__).parent, capture_output=True, text=True, check=True, timeout=30,
        )
        self.assertEqual(result.stdout.strip(), 'OK')

    def test_open_rejects_version_and_each_tampered_pin(self):
        self.assertEqual(semantics.verify_pins(self.contents),
                         {key: self.summary[key] for key in semantics.SOURCE_COLUMNS})
        mutations = {
            'catalog': b'catalog data\n',
            'metadata': b'changed bytes',
            'declarations': b'declarations\n',
            'code': b'{"version": "4.6.5"}',
            'declaration_pins': b'{"catalog": "wrong"}',
        }
        for name, data in mutations.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                semantics.verify_pins({**self.contents, name: data})

    def test_recheck_rejects_drift_before_replace(self):
        for name in self.files:
            with self.subTest(name=name):
                replacement = (self.contents[name] + b' ' if name in {'code', 'declaration_pins'}
                               else b'different data')
                self.files[name].write_bytes(replacement)
                with patch.object(semantics, 'publish_atomic_set') as replace:
                    with self.assertRaises(ValueError):
                        semantics.publish(self.inputs, self.contents, self.summary, empty_outputs())
                    replace.assert_not_called()
                self.files[name].write_bytes(self.contents[name])
                self.assertFalse(any((self.inputs.destination / name).exists() for name in self.output_names))

    def test_path_and_username_validation_is_case_insensitive(self):
        with patch('recover_semantics.Path.home', return_value=Path('SomePrivateHome')), \
                patch.dict(semantics.os.environ, {'USERNAME': 'WinTester', 'USER': 'ux'}):
            for value in (
                r'C:\Private\file', r'c:/private/file', r'\\server\share\file',
                r'\rooted\file', '/opt/app', '/ dir/file', '/', 'ref=/custom/root',
                'FILE:///mnt/data', 'someprivatehome', 'prefix_WINTESTER_suffix', 'namespace.UX',
                'Org.BouncyCastle.Tools', 'EXAMPLE_TOKEN', 'GameGuard.Entry',
            ):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    semantics.validate_public([{'detail': value}], 'test')
            semantics.validate_public([{'detail': 'Assets/relative/texture', 'code': 17}], 'test')

    def test_invalid_export_data_can_never_be_published(self):
        for table in semantics.OUTPUT_TABLES:
            for value in ('/opt/project', 'GameGuard.Entry', 'auth_token'):
                with self.subTest(table=table, value=value), patch.object(semantics, 'publish_atomic_set') as replace:
                    outputs = empty_outputs()
                    outputs[table] = [{'data': [value]}]
                    with self.assertRaises(ValueError):
                        semantics.publish(self.inputs, self.contents, self.summary, outputs)
                    replace.assert_not_called()
        for update in ({'version': '/opt/project'}, {'errors': ['count mismatch']},
                       {'sync_define_runtime_known': 1}, {'unexpected': ['auth_token']}):
            with self.subTest(update=update), patch.object(semantics, 'publish_atomic_set') as replace:
                with self.assertRaises(ValueError):
                    semantics.publish(self.inputs, self.contents, self.summary | update, empty_outputs())
                replace.assert_not_called()

    def test_publish_rolls_back_entire_set_when_summary_replace_fails(self):
        destination = self.inputs.destination
        previous = {}
        for name in self.output_names[:-2]:
            previous[name] = ('old ' + name).encode()
            (destination / name).write_bytes(previous[name])
        previous[semantics.SUMMARY_NAME] = b'old summary'
        (destination / semantics.SUMMARY_NAME).write_bytes(b'old summary')
        original_replace = Path.replace
        attempted = []

        def fail_at_summary(src, dst):
            if src.parent.name.startswith('.semantics-'):
                attempted.append(src.name)
                if src.name == semantics.SUMMARY_NAME:
                    raise OSError('Injected failure at summary commit')
            return original_replace(src, dst)

        with patch.object(Path, 'replace', fail_at_summary), self.assertRaisesRegex(OSError, 'Injected'):
            semantics.publish(self.inputs, self.contents, self.summary, empty_outputs())
        self.assertEqual(attempted, self.output_names)
        for name, data in previous.items():
            self.assertEqual((destination / name).read_bytes(), data)
        self.assertFalse((destination / self.output_names[-2]).exists())
        self.assertFalse(list(destination.glob('*.bak')))
        self.assertFalse(list(destination.glob('.semantics-*')))

    def test_readonly_connection_refuses_write(self):
        with closing(sqlite3.connect(self.inputs.master)) as db, db:
            db.execute('CREATE TABLE original(id INTEGER)')
        with closing(semantics.open_readonly(self.inputs.master)) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute('INSERT INTO original VALUES (1)')


class AuditTests(unittest.TestCase):
    def test_sync_types_defaults_getters_and_redaction(self):
        fields = [dict(name=name, type_name=kind) for name, kind in (
            ('battle_type_mode', 'System.Int32'), ('battle_flag', 'Type#21'),
            ('battle_costs', 'Type#22'), ('battle_unknown', 'Type#23'),
            ('login_bonus', 'Type#21'), ('misc_other', 'Org.BouncyCastle.Hidden'),
        )]
        properties = [dict(name='BATTLE_COSTS', getter_type='System.Int64[]'),
                      dict(name='BATTLE_UNKNOWN', getter_type='System.String')]
        methods = [dict(name='get_BATTLE_COSTS', return_type='System.Int64[]', params=[]),
                   dict(name='get_BATTLE_UNKNOWN', return_type='System.Void', params=[])]
        enums = semantics.name_index(['Game.BattleTypes', 'Game.BattleTypesOther'],
                                     semantics.enum_names)
        rows, families, metrics = semantics.sync_audit(
            fields, properties, methods, {21: 'System.Boolean'},
            {'battle_type_mode': 0, 'battle_flag': False, 'battle_costs': [9], 'login_bonus': 1},
            enums, {'battle': {'m_battle'}},
        )
        self.assertEqual([row['type_source'] for row in rows],
                         ['direct', 'inferred', 'property_getter', 'unresolved', 'inferred', 'direct'])
        self.assertEqual([row['placeholder_type'] for row in rows],
                         ['integer', 'boolean', 'array', None, 'integer', None])
        self.assertEqual(rows[2]['resolved_type'], 'System.Int64[]')
        self.assertEqual(rows[0]['enum_candidates'], ['Game.BattleTypes'])
        self.assertEqual(rows[0]['master_candidates'], ['m_battle'])
        self.assertIsNone(rows[4]['field_name'])
        self.assertEqual(rows[4]['name_redacted'], 1)
        self.assertIsNone(rows[5]['resolved_type'])
        self.assertEqual(rows[5]['type_redacted'], 1)
        self.assertEqual(families, {'battle', 'login', 'misc'})
        self.assertEqual(metrics['sync_define_typed'], 5)
        self.assertEqual(metrics['sync_define_defaults_matched'], 4)
        self.assertEqual(metrics['sync_define_runtime_known'], 0)
        self.assertEqual({r['runtime_value_status'] for r in rows}, {semantics.RUNTIME_STATUS})
        semantics.validate_public([list(row.values()) for row in rows], 'sync')

    def test_accepted_type_evidence_checked_against_pinned_declarations(self):
        rows = [
            dict(index='11', candidate='System.Int32', accepted='True'),
            dict(index='22', candidate='System.String', accepted='False'),
        ]
        inferred = semantics.accepted_inferences(rows)
        self.assertEqual(inferred, {11: 'System.Int32'})
        declarations = (f'\n[10] {semantics.SYNC_OWNER}\n'
                        '    ~System.Int32 example;\n'
                        '    Type#22 unknown;\n').encode()
        fields = [dict(name='example', type_name='Type#11'), dict(name='unknown', type_name='Type#22')]
        semantics.verify_sync_inferences(declarations, 10, fields, inferred)
        for invalid in ({}, {11: 'System.String'}, {11: 'System.Int32', 22: 'System.String'}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'evidence differs'):
                semantics.verify_sync_inferences(declarations, 10, fields, invalid)
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            semantics.accepted_inferences(rows + [dict(index='11', candidate='Other', accepted='True')])

    def test_enum_inventory_filters_types_and_rejects_tampered_values(self):
        rows = [
            dict(type_id=i, full_name=name, underlying_type='System.Int32',
                 member_name='One', value=1)
            for i, name in enumerate(('Game.AgendaTypes', 'Org.BouncyCastle.Excluded', 'Game.AuthCode'))
        ]
        meta = SimpleNamespace(enum_rows=lambda: iter(rows))
        self.assertEqual(semantics.enum_inventory(rows, meta), (3, {'Game.AgendaTypes': {1}}))
        substituted = [{**rows[0], 'value': 2}, *rows[1:]]
        with self.assertRaisesRegex(ValueError, 'export differs'):
            semantics.enum_inventory(substituted, meta)

    def test_third_party_enum_namespaces_are_excluded_from_game_index(self):
        names = (
            'YamlDotNet.Core.Events.EventType', 'Newtonsoft.Json.EventType', 'DG.Tweening.EventType',
            'TMPro.EventType', 'System.EventType', 'UnityEngine.EventType', 'Mono.EventType',
            'CriWare.EventType', 'Google.EventType', 'Firebase.EventType', 'AppsFlyer.EventType',
            'Adjust.EventType', 'Game.System.AgendaTypes',
        )
        rows = [dict(type_id=i, full_name=name, underlying_type='System.Int32',
                     member_name='One', value=1) for i, name in enumerate(names)]
        meta = SimpleNamespace(enum_rows=lambda: iter(rows))
        populated, values = semantics.enum_inventory(rows, meta)
        self.assertEqual(populated, len(names))
        self.assertEqual(values, {'Game.System.AgendaTypes': {1}})
        index = semantics.name_index(values, semantics.enum_names)
        self.assertEqual(dict(index), {'agendatype': {'Game.System.AgendaTypes'}})

    def test_enum_match_requires_exact_name_or_whole_token_suffix(self):
        values = {'MasterAgendaData+AgendaTypes': {1, 2}, 'Game.Mode': {1, 2},
                  'Game.Hp': {1, 2}, 'Game.XAgendaType': {1},
                  'Game.OverrideType': {2, 3}, 'Game.Order': {99}, 'Game.Agenda': {1, 2}}
        index = semantics.name_index(values, semantics.enum_names)
        with in_memory() as db:
            db.executescript('''
                CREATE TABLE m_agenda(_row INTEGER PRIMARY KEY, id INTEGER, agenda_type INTEGER,
                    fallback_agenda_type INTEGER, notagenda_type INTEGER, base_mode INTEGER,
                    mode INTEGER, hp INTEGER, atk INTEGER, override_type INTEGER, sort_order INTEGER,
                    uncertain BLOB, auth_code INTEGER) STRICT;
                INSERT INTO m_agenda VALUES (1,1,1,1,1,1,1,1,1,20,1,x'00',10);
                INSERT INTO m_agenda VALUES (2,2,14,2,2,2,2,2,2,21,2,x'01',11);
                CREATE TABLE m_product(id INTEGER, agenda INTEGER) STRICT;
                INSERT INTO m_product VALUES (1,1);
                CREATE TABLE m_empty(id INTEGER);
            ''')
            tables = semantics.table_inventory(db)
            rows, scanned = semantics.enum_crosswalk(db, tables, values, index)
        self.assertEqual(set(tables), {'m_agenda', 'm_product'})
        self.assertEqual(scanned, 9)
        by_column = {row['column_name']: row for row in rows}
        self.assertEqual(set(by_column), {'agenda_type', 'fallback_agenda_type', 'mode', 'hp', 'override_type'})
        agenda = by_column['agenda_type']
        self.assertEqual(agenda['extra_db_values'], [14])
        self.assertEqual(agenda['covered_db_values'], [1])
        self.assertEqual(agenda['unused_enum_values'], [2])
        self.assertEqual(agenda['classification'], 'superset_with_extra_db_codes')
        self.assertEqual(by_column['fallback_agenda_type']['match_basis'], 'exact_column_suffix')
        self.assertEqual(by_column['mode']['classification'], 'exact_subset')
        self.assertEqual(by_column['override_type']['classification'], 'disjoint_or_shifted')

    def test_nested_master_enum_matches_only_its_owner_table(self):
        nested = 'Game.MasterBoardSpecialEffectData+EffectTypes'
        values = {nested: {1}, 'Game.EffectType': {1}}
        index = semantics.name_index(values, semantics.enum_names)
        with in_memory() as db:
            db.executescript('''
                CREATE TABLE m_bOaRdSpEcIaLeFfEcT(effect_type INTEGER, fallback_effect_type INTEGER);
                INSERT INTO m_bOaRdSpEcIaLeFfEcT VALUES (1,1);
                CREATE TABLE m_boardspecialeffectextra(effect_type INTEGER, fallback_effect_type INTEGER);
                INSERT INTO m_boardspecialeffectextra VALUES (1,1);
                CREATE TABLE m_stageeffect(effect_type INTEGER, fallback_effect_type INTEGER);
                INSERT INTO m_stageeffect VALUES (1,1);
            ''')
            rows, _ = semantics.enum_crosswalk(db, semantics.table_inventory(db), values, index)
        self.assertEqual(
            {(row['master_table'], row['column_name'], row['match_basis'])
             for row in rows if row['enum_name'] == nested},
            {('m_bOaRdSpEcIaLeFfEcT', 'effect_type', 'exact_column_name'),
             ('m_bOaRdSpEcIaLeFfEcT', 'fallback_effect_type', 'exact_column_suffix')},
        )
        self.assertEqual(sum(row['enum_name'] == 'Game.EffectType' for row in rows), 6)

    def test_unresolved_alternate_unrelated_orphan_and_sentinel(self):
        self.assertEqual(tuple(signature(semantics.unresolved_audit).parameters), ('db', 'tables'))
        self.assertEqual(tuple(signature(semantics.run).parameters), ('inputs',))
        with in_memory() as db:
            db.executescript('''
                CREATE TABLE relationships(source_table, source_field, target_table, unresolved);
                CREATE TABLE unresolved_links(source_table, source_field, source_id, missing_id);
                INSERT INTO relationships VALUES ('m_enemyleaderskill','m_enemy_id','m_enemy',6);
                INSERT INTO relationships VALUES ('m_stageeffect','m_stage_id','m_stage',1);
                INSERT INTO unresolved_links VALUES
                    ('m_enemyleaderskill','m_enemy_id',100,50),
                    ('m_enemyleaderskill','m_enemy_id',101,60),
                    ('m_enemyleaderskill','m_enemy_id',102,70),
                    ('m_enemyleaderskill','m_enemy_id',103,0),
                    ('m_enemyleaderskill','m_enemy_id',104,1),
                    ('m_enemyleaderskill','m_enemy_id',105,-1),
                    ('m_stageeffect','m_stage_id',900,50);
                CREATE TABLE m_enemy(id INTEGER);
                CREATE TABLE m_towerenemy(id INTEGER);
                CREATE TABLE m_item(id INTEGER);
                CREATE TABLE m_product(id INTEGER);
                INSERT INTO m_enemy VALUES (7),(0);
                INSERT INTO m_towerenemy VALUES (50);
                INSERT INTO m_item VALUES (50),(60);
                INSERT INTO m_product VALUES (60);
            ''')
            tables = semantics.table_inventory(db)
            rows, relationships = semantics.unresolved_audit(db, tables)
            db.execute('UPDATE relationships SET unresolved=10 WHERE source_table = ?', ('m_stageeffect',))
            with self.assertRaisesRegex(ValueError, 'disagree'):
                semantics.unresolved_audit(db, tables)
        by_id = {row['source_id']: row for row in rows}
        self.assertEqual(relationships, 2)
        self.assertEqual(by_id[100]['alternate_tables'], ['m_towerenemy'])
        self.assertEqual(by_id[100]['other_table_hits'], ['m_item'])
        self.assertEqual(by_id[100]['classification'], 'resolved_alternate_table')
        self.assertEqual(by_id[101]['other_table_hits'], ['m_item'])
        self.assertEqual(by_id[101]['other_table_hit_count'], 2)
        self.assertEqual(by_id[101]['other_table_hits_redacted'], 1)
        self.assertEqual(by_id[101]['classification'], 'unmatched_orphan_in_master')
        self.assertEqual(by_id[102]['other_table_hits'], [])
        self.assertEqual(by_id[103]['classification'], 'sentinel_or_test_id')
        self.assertEqual(by_id[104]['classification'], 'unmatched_orphan_in_master')
        self.assertEqual(by_id[105]['classification'], 'sentinel_or_test_id')
        self.assertEqual(by_id[900]['classification'], 'unmatched_orphan_in_master')
        self.assertEqual(by_id[900]['other_table_hits'], ['m_towerenemy', 'm_item'])

    def test_constants_csv_crosswalk_uses_exact_token_prefixes(self):
        contents = ('owner,field,type,value\r\n'
                    'ConstDefines,kAgendaTypeBonus,System.Int32,3\r\n'
                    'Game.Travel,kLimit,System.Int32,6\r\n'
                    'ConstDefines,kAgendaXType,System.String,/some/private/path\r\n'
                    'Game.Payment,kAgendaType,System.Int32,4\r\n').encode()
        index = semantics.name_index(['MasterAgendaData+AgendaTypes'], semantics.enum_names)
        rows = semantics.constants_audit(semantics.csv_rows(contents), {'agenda', 'travel'}, index)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]['sync_families'], ['agenda'])
        self.assertEqual(rows[0]['enum_candidates'], ['MasterAgendaData+AgendaTypes'])
        self.assertEqual(rows[1]['sync_families'], ['travel'])
        self.assertEqual(rows[2]['sync_families'], ['agenda'])
        self.assertEqual(rows[2]['enum_candidates'], [])
        self.assertIsNone(rows[3]['owner'])
        self.assertFalse(rows[3]['enum_candidates'])
        semantics.validate_public([list(row.values()) for row in rows], 'constants')


class InstalledSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = semantics.Inputs()
        required = [*cls.inputs.files().values(), cls.inputs.master]
        if not all(path.is_file() for path in required):
            raise unittest.SkipTest('Installed 4.6.4 snapshot or local audit inputs unavailable')
        cls.dest = cls.inputs.destination
        cls.summary = json.loads((cls.dest / semantics.SUMMARY_NAME).read_text(encoding='utf-8'))

    def test_summary_pins_totals_and_classification_counts(self):
        pinned = semantics.verify_pins(semantics.file_contents(self.inputs))
        for key, value in {**pinned, **semantics.EXPECTED}.items():
            self.assertEqual(self.summary[key], value, key)
        expected = {
            'sync_define_typed': 1070, 'sync_define_defaults_matched': 1084,
            'sync_define_families': 106, 'sync_define_runtime_known': 0,
            'sync_define_names_redacted': 15, 'enums_audited': 504,
            'unresolved_resolved_alternate_table': 527, 'unresolved_towerenemy_links': 527,
            'unresolved_orphan_links': 54, 'unresolved_sentinel_links': 0, 'errors': [],
        }
        for key, value in expected.items():
            self.assertEqual(self.summary[key], value, key)

    def test_csv_sqlite_parity_and_export_privacy(self):
        with closing(semantics.open_readonly(self.dest / semantics.DB_NAME)) as db:
            source, = db.execute('SELECT * FROM source').fetchall()
            self.assertEqual(source, tuple(self.summary[key] for key in semantics.SOURCE_COLUMNS))
            semantics.validate_public(source, 'source')
            for table, (name, schema) in semantics.OUTPUT_TABLES.items():
                with self.subTest(table=table):
                    data = db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
                    semantics.validate_public(data, table)
                    if name:
                        with (self.dest / name).open(encoding='utf-8-sig', newline='') as stream:
                            header, *csv_data = csv.reader(stream)
                        self.assertEqual(header, list(schema))
                        self.assertEqual(csv_data, [
                            ['' if value is None else str(value) for value in row] for row in data
                        ])
                    else:
                        self.assertEqual(len(data), 2525)
        semantics.validate_public({key: value for key, value in self.summary.items()
                                   if key != 'declarations_sha256'}, 'summary')

    def test_sync_types_and_installed_crosswalk_examples(self):
        with closing(semantics.open_readonly(self.dest / semantics.DB_NAME)) as db:
            fields = dict(db.execute('SELECT type_source, count(*) FROM sync_define_fields GROUP BY 1'))
            self.assertEqual(fields, {'inferred': 1070, 'unresolved': 14})
            self.assertEqual(db.execute('SELECT DISTINCT runtime_value_status FROM sync_define_fields').fetchall(),
                             [(semantics.RUNTIME_STATUS,)])
            extra, = db.execute('SELECT extra_db_values FROM enum_db_crosswalk '
                                'WHERE master_table=? AND column_name=? AND enum_name=?',
                                ('m_agenda', 'agenda_type', 'MasterAgendaData+AgendaTypes')).fetchone()
            self.assertIn(14, json.loads(extra))
            self.assertIsNone(db.execute('SELECT 1 FROM enum_db_crosswalk WHERE enum_name=?',
                                         ('YamlDotNet.Core.Events.EventType',)).fetchone())
            self.assertEqual(db.execute('SELECT master_table, column_name FROM enum_db_crosswalk WHERE enum_name=?',
                                        ('MasterBoardSpecialEffectData+EffectTypes',)).fetchall(),
                             [('m_boardspecialeffect', 'effect_type')])
            self.assertGreater(db.execute("SELECT count(*) FROM constants_families "
                                          "WHERE sync_families <> '[]'").fetchone()[0], 0)

    def test_summary_enum_matches_and_unique_columns_match_crosswalk(self):
        with closing(semantics.open_readonly(self.dest / semantics.DB_NAME)) as db:
            counts = Counter(row[0] for row in db.execute('SELECT classification FROM enum_db_crosswalk'))
            unique_columns, = db.execute('SELECT count(*) FROM '
                                         '(SELECT DISTINCT master_table, column_name FROM enum_db_crosswalk)').fetchone()
        self.assertEqual(sum(counts.values()), self.summary['enum_column_matches'])
        self.assertEqual(counts['exact_subset'], self.summary['enum_exact_subsets'])
        self.assertEqual(counts['superset_with_extra_db_codes'], self.summary['enum_extra_db_code_matches'])
        self.assertEqual(counts['disjoint_or_shifted'], self.summary['enum_disjoint_matches'])
        self.assertEqual(unique_columns, self.summary['enum_unique_columns'])
        self.assertLess(unique_columns, self.summary['enum_column_matches'])

    def test_unresolved_link_classification_and_raw_id_parity(self):
        with closing(semantics.open_readonly(self.inputs.master)) as source, \
                closing(semantics.open_readonly(self.dest / semantics.DB_NAME)) as audit:
            actual = Counter(audit.execute(
                'SELECT source_table, source_field, source_id, missing_id FROM unresolved_links_audit'
            ))
            expected = Counter((semantics.public_name(table), semantics.public_name(field), source_id, missing_id)
                               for table, field, source_id, missing_id in source.execute(
                                   'SELECT source_table, source_field, source_id, missing_id FROM unresolved_links'
                               ))
            self.assertEqual(actual, expected)
            self.assertEqual(dict(audit.execute(
                "SELECT source_table, count(*) FROM unresolved_links_audit "
                "WHERE classification='resolved_alternate_table' AND alternate_tables='[\"m_towerenemy\"]' "
                'GROUP BY source_table'
            )), {'m_enemyaicommand': 64, 'm_enemyleaderskill': 463})
            self.assertEqual(audit.execute('SELECT classification, alternate_tables '
                                           'FROM unresolved_links_audit WHERE missing_id=1').fetchall(),
                             [('unmatched_orphan_in_master', '[]')] * 3)
            sentinel_ids = audit.execute('SELECT ordinal FROM unresolved_links_audit WHERE missing_id <= 0').fetchall()
            sentinel_rows = audit.execute('SELECT ordinal FROM unresolved_links_audit '
                                          "WHERE classification='sentinel_or_test_id'").fetchall()
            self.assertEqual(set(sentinel_rows), set(sentinel_ids))
            self.assertEqual(len(sentinel_rows), self.summary['unresolved_sentinel_links'])


if __name__ == '__main__':
    unittest.main()
