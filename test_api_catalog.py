"""Isolated fixtures and read-only parity checks for the API recovery pass."""
from collections import Counter
from contextlib import closing
import csv
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import recover_api_catalog as api
from test_ui_trace import metadata


EXPANDED = {
    'agenda/get_agenda_campaign': ('', 'Response.GetAgendaCampaignResponse', 'ConnectionData.GetAgendaCampaign'),
    'agenda/get_boost_agenda': ('', 'Response.GetBoostAgendaResponse', 'ConnectionData.GetBoostAgenda'),
    'battle/help_list': ('', 'Response.HelpListResponse', ''),
    'event/exchange_surplus_point': ('', '', 'Request.ExchangeSurplusPointConnection'),
    'event/index': ('Request.EventIndex', '', ''),
    'hospital/receive_hospital': ('', '', 'Cloverlab.ConnectionDatas.ReceiveHospital'),
    'inherit/exec_inherit': ('', '', 'Cloverlab.ConnectionDatas.ExecInherit'),
    'player/change_chara_command': ('', '', 'Cloverlab.ConnectionDatas.ChangeCharaCommand'),
    'player/change_chara_equipment': ('', 'ChangeCharaEquipmentResponseData',
                                      'Cloverlab.ConnectionDatas.ChangeCharaEquipment'),
    'player/change_free_points': ('', '', 'Cloverlab.ConnectionDatas.ChangeFreePoints'),
    'player/tutorial_gacha_single': ('', '', 'Cloverlab.ConnectionDatas.TutorialGachaSingle'),
    'player/update_command_new_off': ('', 'Response.UpdateCommandNewOffResponse',
                                      'Cloverlab.ConnectionDatas.UpdateCommandNewOff'),
    'player/update_comment': ('', '', 'Cloverlab.ConnectionDatas.UpdateComment'),
    'player/update_home_customize': ('', '', 'Cloverlab.ConnectionDatas.UpdateHomeCustomize'),
    'player/update_setting': ('', '', 'Cloverlab.ConnectionDatas.UpdateSetting'),
    'player/update_verify_age': ('', '', 'Cloverlab.ConnectionDatas.UpdateVerifyAge'),
    'system/version_update': ('', '', 'Cloverlab.ConnectionDatas.VersionUpdate'),
    'travel/travel_start': ('Request.TravelStartRequest', 'Response.TravelStartResponse', ''),
    'weapon_equipment/update_equipment_deck': ('Request.UpdateEquipmentDeckRequest',
                                               'Response.UpdateEquipmentDeckResponse', ''),
}


def dto(idx, name, fields=(), bases=()):
    return dict(type_id=idx, full_name=name, inheritance=[name, *bases],
                fields=[dict(name=n, type_name=t, declared_by=name) for n, t in fields])


def catalogs():
    return ([dto(1, 'Example.BattleStartConnectionData'),
             dto(2, 'Example.BattleStartConnectionData+RequestData'),
             dto(3, 'Example.BattleStartConnectionData+ResponseData',
                 [('t_character', 'Type#7'), ('after_t_character', 'System.Int32'),
                  ('update_t_data', 'Type#8'), ('t_characters', 'Type#9')])],
            [dto(8, 'PlayerData', [('score', 'Type#7')])],
            ['battle/start', 'battle/starts', 'debug/check', 'ad/reward', 'text/html'])


class CatalogTests(unittest.TestCase):
    def test_clean_import(self):
        subprocess.run([sys.executable, '-B', '-c',
                        "import sys, recover_api_catalog; assert 'UnityPy' not in sys.modules"],
                       check=True, cwd=Path(api.__file__).parent)

    def test_getpass_username_is_filtered(self):
        with patch.dict(os.environ, USERNAME='LocalExample', USER='ShellExample'), \
                patch.object(Path, 'home', return_value=Path('HomeExample')), \
                patch('getpass.getuser', return_value='LoginExample'):
            users = api.usernames()
            self.assertEqual(users, {'localexample', 'shellexample', 'homeexample', 'loginexample'})
            with self.assertRaises(ValueError):
                api.validate_text('prefix_LOGINexample_suffix', users)

    def test_unavailable_getpass_preserves_other_usernames(self):
        for error in (OSError, KeyError):
            with self.subTest(error=error), patch('getpass.getuser', side_effect=error), \
                    patch.dict(os.environ, USERNAME='LocalExample'):
                self.assertIsNone(api._getpass_user())
                self.assertIn('localexample', api.usernames())

    def test_accepted_only_and_resolution(self):
        accepted = api.inferences(b'\xef\xbb\xbfindex,candidate,accepted\n7,PlayerData,True\n'
                                  b'8,Other,False\n9,Token,True\n10,Type#99,True\n'
                                  b'11,AppGuard.Hidden,True\n12,AES,True\n13,Other,true\n')
        self.assertEqual(accepted, {7: 'PlayerData'})
        self.assertEqual(api.resolve('Type#7', accepted), ('PlayerData', 'inferred'))
        self.assertEqual(api.resolve('System.Int32', accepted), ('System.Int32', 'direct'))
        for t in ('Type#8', 'Type#9', 'Type#10', None):
            self.assertEqual(api.resolve(t, accepted), (None, 'unresolved'))
        with self.assertRaises(ValueError):
            api.inferences(b'index,candidate,accepted\n7,A,True\n7,B,True\n')

    def test_exclude_members_and_ancestry(self):
        x = dto(0, 'Example', [('a', 'Type#7'), ('user_key', 'Type#8'), ('b', 'AuthData')])
        x['properties'] = [dict(name='Good'), dict(name='Cookie')]
        x['methods'] = [dict(name='Run'), dict(name='Call', params=[dict(type_name='Session')])]
        types, fields = api.catalog_rows([x, dto(1, 'AppGuard.Hidden'),
                                         dto(2, 'Example2', bases=['Org.BouncyCastle.Base'])], {})
        self.assertEqual(len(types), 1)
        self.assertEqual(json.loads(types[0][-2]), [dict(name='Good')])
        self.assertEqual(json.loads(types[0][-1]), [dict(name='Run')])
        self.assertEqual(fields, [(0, 0, 'Example', 'a', 'Type#7', None, 'unresolved')])

    def test_pair_by_namespace_and_exact_stem(self):
        rows = catalogs()[0] + [
            dto(4, 'A.Test_oneRequestData'), dto(5, 'A.TestOneResponseData'),
            dto(6, 'B.TestOneConnectionData'), dto(7, 'B.TestOnesRequestData'),
            dto(8, 'C.BattleEnd', bases=['Cloverlab.ConnectionDatas.ConnectionBase']),
            dto(9, 'C.BattleEnd+ResponseData')]
        types, _ = api.catalog_rows(rows, {})
        self.assertEqual(list(api.pair_types(reversed(types))), [
            ('A', 'testone', 4, 5, None), ('C', 'battleend', None, 9, 8),
            ('Example', 'battlestart', 2, 3, 1)])
        rows.append(dto(10, 'A.TestOneRequestData'))
        self.assertNotIn('A', [p[0] for p in api.pair_types(api.catalog_rows(rows, {})[0])])

    def test_namespace_suffix_roles(self):
        names = ['Request.AwardUpdateRequest', 'Request.AwardUpdateConnection',
                 'Response.AwardUpdateResponse', 'Request.AwardUpdateResponse',
                 'Request.Outer+AwardUpdateRequest', 'Response.Response', 'Other.AwardUpdateRequest']
        types, _ = api.catalog_rows([dto(i, name) for i, name in enumerate(names)], {})
        self.assertEqual([t[4] for t in types], ['request', 'connection', 'response'] + ['other'] * 4)
        self.assertEqual(list(api.pair_types(types)), [('Request', 'awardupdate', 0, None, 1)])

    def test_connect_top_level_alias_only(self):
        names = ['ConnectionData.ConnectAwardUpdate+ResponseData',
                 'Cloverlab.ConnectionDatas.ConnectAwardUpdateConnectionData',
                 'ConnectionData.ConnectionAwardUpdate+RequestData',
                 'Example.Outer+ConnectAwardUpdateRequestData', 'Example.ConnectAwardUpdate']
        types, _ = api.catalog_rows([dto(i, name) for i, name in enumerate(names)], {})
        rows = list(api.endpoint_rows(['award/update', 'connect/award_update', 'ionaward/update'],
                                      types * 2, SimpleNamespace(game=[])))
        self.assertEqual(rows[0][3:7], ('linked_dto', '', names[0], names[1]))
        self.assertEqual(rows[1][4:7], (names[3], names[0], names[1]))
        self.assertEqual(rows[2][3], 'literal_only')

    def test_connect_alias_requires_wrapper_namespace(self):
        names = ['Response.ConnectFooResponse', 'ConnectionData.ConnectFooUpdate+ResponseData',
                 'Example.ConnectFooUpdateConnectionData']
        types, _ = api.catalog_rows([dto(i, name) for i, name in enumerate(names)], {})
        response, update = api.endpoint_rows(['foo/response', 'foo/update'], types, SimpleNamespace(game=[]))
        self.assertEqual(response[3:7], ('literal_only', '', '', ''))
        self.assertEqual(update[3:7], ('linked_dto', '', names[1], ''))

    def test_exact_expansion_preserves_match_priority(self):
        names = ['Request.EventIndex', 'Response.EventIndex', 'Cloverlab.ConnectionDatas.EventIndex',
                 'Request.TravelStartRequest', 'Response.TravelStartResponse', 'ConnectionData.TravelStart',
                 'TravelStartRequestData', 'TravelStartResponseData',
                 'Request.UpdateNameRequest', 'Response.UpdateResponse', 'Request.StartRequest',
                 'Response.Outer+TravelStartResponseData', 'Misc.EventIndex', 'Request.RefreshList',
                 'UpdateRecordResponseData', 'A.RecordUpdateRecordResponseData']
        literals = ['event/index', 'travel/travel_start', 'agenda/update_name', 'player/update_name',
                    'questionnaire/update', 'battle/start', 'record/update_record', 'list/refresh_list']
        types, _ = api.catalog_rows([dto(i, name) for i, name in enumerate(names)], {})
        rows = {r[1]: r[3:7] for r in api.endpoint_rows(literals, types, SimpleNamespace(game=[]))}
        self.assertEqual(rows['event/index'], ('linked_dto', *names[:3]))
        self.assertEqual(rows['travel/travel_start'],
                         ('linked_dto', 'Request.TravelStartRequest|TravelStartRequestData',
                          'Response.TravelStartResponse|TravelStartResponseData', names[5]))
        self.assertEqual(rows['record/update_record'], ('linked_dto', '', names[-1], ''))
        self.assertEqual(rows['list/refresh_list'], ('literal_only', '', '', ''))
        for literal in ('agenda/update_name', 'player/update_name', 'questionnaire/update', 'battle/start'):
            self.assertEqual(rows[literal], ('literal_only', '', '', ''))

    def test_action_uniqueness_counts_all_gameplay_routes(self):
        names = ['Response.UpdateNameResponse', 'Response.PlayerUpdateNameResponse',
                 'Response.HelpListResponse', 'Response.FindListResponse']
        types, _ = api.catalog_rows([dto(i, name) for i, name in enumerate(names)], {})
        literals = ['agenda/update_name', 'player/update_name', 'battle/help_list',
                    'debug/help_list', 'area/find_list', 'battle/find-list']
        rows = {r[1]: r[3:7] for r in api.endpoint_rows(literals, types, SimpleNamespace(game=[]))}
        self.assertEqual(rows['player/update_name'], ('linked_dto', '', names[1], ''))
        self.assertEqual(rows['agenda/update_name'], ('literal_only', '', '', ''))
        self.assertEqual(rows['battle/help_list'], ('linked_dto', '', names[2], ''))
        self.assertEqual(rows['area/find_list'], ('literal_only', '', '', ''))
        self.assertEqual(rows['battle/find-list'], ('literal_only', '', '', ''))

    def test_classification_redaction_and_link_priority(self):
        names = ['BattleStartController', 'Request.PlayerSyncConnection', 'A.GameIndexApi',
                 'Request.BattleStartConnection', 'X+ItemGetController', 'AppGuard.ItemGetConnection',
                 'Token.ItemGetController', 'Hidden.LoginController']
        meta = SimpleNamespace(game=range(len(names)), names=names)
        literals = ['battle/start', 'player/sync', 'game/index', 'item/get', 'battle/starts',
                    'debug/add', 'player/ad_views', 'ad/reward', 'payment/show', 'auth/check',
                    'player/key', 'application/aes', '/disgaea/battle', '/api/v1']
        rows = list(api.endpoint_rows(literals, api.catalog_rows(catalogs()[0], {})[0], meta))
        self.assertEqual(len(rows), len(literals))
        self.assertEqual(rows[0][3], 'linked_dto')
        self.assertEqual(rows[0][-2:], (names[3], names[0]))
        self.assertTrue(all(rows[0][4:7]))
        for i in (1, 2):
            self.assertEqual(rows[i][3], 'linked_connection')
            self.assertEqual(rows[i][-2:], (names[i], ''))
        for i in (3, 4):
            self.assertEqual(rows[i][3], 'literal_only')
        self.assertEqual(rows[5][2], 'debug')
        for row in rows[5:]:
            self.assertEqual(row[3:], ('non_gameplay', '', '', '', '', ''))
        for row in rows[6:]:
            self.assertIsNone(row[1])
        for prefix in ('application', 'text', 'image', 'multipart', 'audio', 'video',
                       'font', 'anchor_base', '/disgaea'):
            self.assertEqual(api.classify(prefix + '/thing'), 'mime_or_non_endpoint')
        self.assertEqual(api.classify('ad/reward'), 'ads_payment_excluded')
        self.assertEqual(api.classify('player/add'), 'gameplay')

    def test_link_columns_and_summary_counts(self):
        names = ['Request.PlayerSyncConnection', 'PlayerSyncController', 'GameIndexController',
                 'Token.PlayerSyncConnection', 'AppGuard.GameIndexController']
        meta = SimpleNamespace(game=range(len(names)), names=names)
        rows, state, literals = catalogs()
        literals.extend(['player/sync', 'game/index'])
        rows.append(dto(4, 'OtherResponseData', [('t_character', 'Type#8'), ('update_t_data', 'Type#9')]))
        pins = dict(catalog='a', metadata='b', version='4.6.4', declarations_sha256='c')
        tables = api.save_tables(api.SCHEMA.read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            api.stage_outputs(stage, pins, (rows, state, literals), {}, meta, tables)
            stats = json.loads((stage / api.SUMMARY).read_bytes())
            with closing(api.readonly(stage / api.DATABASE)) as db:
                stored = db.execute('SELECT literal, link_status, connections, controllers '
                                    'FROM api_endpoints ORDER BY ordinal').fetchall()
                kinds = Counter(r[0] for r in db.execute('SELECT match_kind FROM delta_channels'))
            with (stage / api.CSV).open(encoding='utf-8-sig', newline='') as stream:
                exported = [(r['literal'], r['link_status'], r['connections'], r['controllers'])
                            for r in csv.DictReader(stream)]
        expected = [('player/sync', 'linked_connection', names[0], names[1]),
                    ('game/index', 'linked_controller_only', '', names[2])]
        self.assertEqual(stored[-2:], expected)
        self.assertEqual(exported[-2:], expected)
        self.assertEqual(stats['linked_dto_endpoints'], 1)
        self.assertEqual(stats['linked_connection_endpoints'], 1)
        self.assertEqual(stats['linked_controller_only_endpoints'], 1)
        self.assertEqual(stats['linked_gameplay_endpoints'], 3)
        self.assertEqual(stats['gameplay_endpoints'], 4)
        self.assertEqual(stats['delta_fields_total'], 6)
        self.assertEqual(stats['delta_fields_mapped'], 3)
        self.assertEqual(stats['delta_distinct_fields_total'], 4)
        self.assertEqual(stats['delta_distinct_fields_mapped'], 2)
        self.assertEqual(stats['delta_fields_normalized_mapped'], 4)
        self.assertEqual(stats['delta_distinct_fields_normalized_mapped'], 3)
        self.assertEqual(stats['delta_fields_wrapper'], 2)
        self.assertEqual(kinds, dict(exact_table=3, plural_table=1, wrapper_common_response=2))

    def test_delta_is_exact(self):
        self.assertEqual(api.save_tables('-- CREATE TABLE t_skip (\nCREATE TABLE "t_one" (i);'
                                         '\n/* CREATE TABLE t_two ( */'), {'t_one'})
        tables = api.save_tables(api.SCHEMA.read_text(encoding='utf-8'))
        self.assertEqual(len(tables), 50)
        for name in ('t_character', 'after_t_character'):
            self.assertEqual(api.delta(name, tables), ('t_character', 'mapped', 'exact_table'))
        self.assertEqual(api.delta('update_t_data', tables), (None, 'wrapper', 'wrapper_common_response'))
        for name, table in [('t_characters', 't_character'), ('after_t_memories', 't_memory')]:
            self.assertEqual(api.delta(name, tables), (table, 'normalized_mapped', 'plural_table'))
        for name in ('after_t_character_id', 't_character_ids'):
            self.assertEqual(api.delta(name, tables), ('t_character', 'normalized_mapped', 'id_ref_table'))
        for name in ('after_character', 't_class', 't_unknown_ids', 'after_t_items'):
            self.assertEqual(api.delta(name, tables | {'t_clas'}), (None, 'unmapped', 'unmapped'))
        self.assertEqual(api.delta('t_characters', tables | {'t_characters'}),
                         ('t_characters', 'mapped', 'exact_table'))
        self.assertIsNone(api.delta('update_t_data2', tables))
        self.assertIsNone(api.delta('before_t_character', tables))

    def test_reject_private_text(self):
        with patch.dict(os.environ, USERNAME='ExampleAccount', USER='AnotherAccount'):
            users = api.usernames()
            for value in ('C:/temp/foo', r'd:\other', r'\\host\share', '/tmp/foo', '/opt/a',
                          'exampleACCOUNT', 'ANOTHERACCOUNT', Path.home().name.swapcase(),
                          'Crypto', 'sEsSion', 'AppGuard.X', 'AES', 'key', 'purchase'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    api.validate_text(value, users, route=True)


class SnapshotFixture(unittest.TestCase):
    """Run the actual reader, pin checks, staging and rollback on temporary files."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        self.dest, self.src = root / 'recovery', root / 'extracted'
        self.dest.mkdir()
        self.src.mkdir()
        self.catalog, self.raw = root / 'catalog', root / 'metadata'
        self.catalog.write_bytes(b'example')
        self.raw.write_bytes(metadata())
        self.listing = self.dest / 'declarations.txt'
        self.listing.write_bytes(b'listing')
        self.code, self.decl = root / 'code.json', self.dest / 'declarations.json'
        self.summary = self.src / 'extract_summary.json'
        digest = lambda p: sha256(p.read_bytes()).hexdigest()
        self.code.write_text(json.dumps(dict(version='4.6.4', dmm_catalog=digest(self.catalog),
                                            dmm_metadata_sha256=digest(self.raw))))
        self.decl.write_text(json.dumps(dict(catalog=digest(self.catalog), metadata=digest(self.raw),
                                            declarations_sha256=digest(self.listing))))
        self.summary.write_text(json.dumps(dict(metadata_sha256=digest(self.raw))))
        for name in ('api_catalog.json', 'player_state.json', 'strings_categorized.json'):
            (self.src / name).write_bytes(b'{}')
        (self.dest / 'field_evidence.csv').write_bytes(b'index,candidate,accepted\n7,PlayerData,True\n')
        self.index = self.src / 'metadata.sqlite3'
        meta = api.metadata_extract.Metadata(self.raw.read_bytes())
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute('CREATE TABLE types(id,image,full_name)')
            db.execute('CREATE TABLE methods(type_id,name)')
            db.executemany('INSERT INTO types VALUES(?,?,?)',
                           [(i, image, meta.names[i]) for i, image in meta.image.items()])
            db.executemany('INSERT INTO methods VALUES(?,?)',
                           [(m[1], meta.string(m[0])) for m in meta.methods])
        self.enterContext(patch.multiple(api, OUT=root, CATALOG_PATH=self.catalog, METADATA=self.raw))
        self.enterContext(patch.object(api, 'load_catalogs', return_value=catalogs()))

    def mutate_index(self, sql):
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute(sql)

    def test_reject_pins_on_open(self):
        for path in (self.code, self.decl, self.summary, self.catalog, self.raw, self.listing):
            with self.subTest(file=path.name):
                original = path.read_bytes()
                path.write_bytes(b'{}')
                with self.assertRaises(ValueError):
                    api.build()
                path.write_bytes(original)
        for path, key in ((self.code, 'version'), (self.decl, 'metadata'), (self.decl, 'catalog'),
                          (self.decl, 'declarations_sha256'), (self.summary, 'metadata_sha256')):
            original = path.read_bytes()
            path.write_text(json.dumps({**json.loads(original), key: 'wrong'}))
            with self.assertRaises(ValueError):
                api.build()
            path.write_bytes(original)
        self.assertFalse(any((self.dest / n).exists() for n in api.OUTPUTS))

    def test_incomplete_out_of_range_duplicate_and_method_multiplicity(self):
        original = self.index.read_bytes()
        for sql in ('DELETE FROM types WHERE id=0', 'UPDATE types SET id=999 WHERE id=1',
                    'UPDATE types SET id=-1 WHERE id=1', "UPDATE types SET image='wrong'",
                    "UPDATE types SET full_name='wrong'", 'INSERT INTO types SELECT * FROM types',
                    'DELETE FROM methods WHERE rowid=(SELECT max(rowid) FROM methods WHERE name="Show")'):
            with self.subTest(sql=sql):
                self.mutate_index(sql)
                with self.assertRaises(ValueError):
                    api.build()
                self.index.write_bytes(original)

    def test_drift_immediately_before_publish(self):
        stage = api.stage_outputs
        for path in (self.code, self.catalog, self.raw, self.listing, self.decl, self.summary,
                     self.dest / 'field_evidence.csv', self.index):
            original = path.read_bytes()

            def drift(*args):
                stats = stage(*args)
                if path == self.index:
                    self.mutate_index('DELETE FROM methods')
                else:
                    path.write_bytes(original + b' ')
                return stats

            with self.subTest(path=path.name), patch.object(api, 'stage_outputs', drift), \
                    patch.object(api, 'publish_atomic_set') as publish:
                with self.assertRaises(ValueError):
                    api.build()
                publish.assert_not_called()
            path.write_bytes(original)

    def test_invalid_audit_blocks_publication(self):
        with patch.object(api, 'save_tables', return_value=set()), \
                patch.object(api, 'publish_atomic_set') as publish:
            with self.assertRaises(ValueError):
                api.build()
            publish.assert_not_called()

    def test_integrated_catalog_and_output_validation(self):
        stats = api.build()
        self.assertEqual(stats['api_fields_direct'], 1)
        self.assertEqual(stats['api_fields_inferred'], 1)
        self.assertEqual(stats['delta_fields_total'], 4)
        self.assertEqual(stats['delta_fields_mapped'], 2)
        self.assertEqual(stats['request_response_stems'], 1)
        self.assertEqual(stats['errors'], [])
        self.assertNotIn('ad/reward', (self.dest / api.CSV).read_text(encoding='utf-8-sig'))
        with closing(sqlite3.connect(self.dest / api.DATABASE)) as db, db:
            db.execute("UPDATE player_state_fields SET resolved_type='/tmp/foo'")
        with self.assertRaises(ValueError):
            api.validate_staged(self.dest, stats)
        api.build()
        with (self.dest / api.CSV).open('a', encoding='utf-8') as stream:
            stream.write('session\n')
        with self.assertRaises(ValueError):
            api.validate_staged(self.dest, stats)
        api.build()
        for key in ('version', 'evidence_sha256', 'schema_sha256'):
            unsafe = {**stats, key: 'D:/foo'}
            (self.dest / api.SUMMARY).write_text(json.dumps(unsafe))
            with self.subTest(key=key), self.assertRaises(ValueError):
                api.validate_staged(self.dest, unsafe)

    def test_atomic_failure_restores_set_with_summary_last(self):
        old = {self.dest / name: name.encode() for name in (api.DATABASE, api.SUMMARY)}
        for path, content in old.items():
            path.write_bytes(content)
        replace = Path.replace
        attempts = []

        def fail_last(path, target):
            if path.parent != self.dest and target.parent == self.dest:
                attempts.append(target.name)
                if target.name == api.SUMMARY:
                    raise OSError('Injected publication failure')
            return replace(path, target)

        with patch.object(Path, 'replace', fail_last), self.assertRaises(OSError):
            api.build()
        self.assertEqual(tuple(attempts), api.OUTPUTS)
        self.assertEqual({p: p.read_bytes() for p in old}, old)
        self.assertFalse((self.dest / api.CSV).exists())
        self.assertFalse(list(self.dest.glob('.*')))


@unittest.skipUnless(api.METADATA.is_file() and api.CATALOG_PATH.is_file() and
                     (api.OUT / 'recovery' / api.SUMMARY).is_file(), 'Installed snapshot unavailable')
class InstalledSnapshot(unittest.TestCase):
    def test_field_resolution_and_link_targets(self):
        data, _, _ = api.read_inputs()
        accepted = {int(r['index']): r['candidate'] for r in
                    csv.DictReader(io.StringIO(data['evidence'].decode('utf-8-sig')))
                    if r['accepted'] == 'True'}
        meta = api.metadata_extract.Metadata(data['metadata'])
        game = {meta.names[i] for i in meta.game}
        with closing(api.readonly(api.OUT / 'recovery' / api.DATABASE)) as db:
            for name, prefix, baseline, typed in [('api', 'api', 4719, 4335),
                                                  ('state', 'player_state', 787, 764)]:
                raw = {r['type_id']: r for r in json.loads(data[name])}
                self.assertEqual(sum(int(f['type_name'][5:]) in accepted for r in raw.values()
                                     for f in r['fields'] if f['type_name'].startswith('Type#')), baseline)
                expected = {(i, j) for i, row in raw.items()
                            if not any(map(api.excluded, row['inheritance']))
                            and not api.excluded(api.identity(row)[1])
                            for j, f in enumerate(row['fields']) if not any(map(api.excluded, api.strings(f)))}
                fields = list(db.execute(f'SELECT * FROM {prefix}_fields'))
                self.assertEqual({row[:2] for row in fields}, expected)
                self.assertEqual(sum(r[5] is not None for r in fields), typed)
                for idx, ordinal, owner, field, kind, resolved, source in fields:
                    f = raw[idx]['fields'][ordinal]
                    self.assertEqual((owner, field, kind), (f['declared_by'], f['name'], f['type_name']))
                    candidate = accepted.get(int(kind[5:])) if kind.startswith('Type#') else kind
                    self.assertEqual(resolved, None if api.excluded(candidate) else candidate)
                    self.assertEqual(source, 'unresolved' if not resolved else
                                     'inferred' if kind.startswith('Type#') else 'direct')
            types = {i: (full, ns, stem, role) for i, full, ns, stem, role in db.execute(
                'SELECT type_id,full_name,namespace,stem,role FROM api_types')}
            by_name = {value[0]: value[2:] for value in types.values()}
            for ns, stem, *ids in db.execute('SELECT * FROM api_pairs'):
                self.assertGreaterEqual(sum(i is not None for i in ids), 2)
                for role, idx in zip(api.ROLES, ids):
                    if idx is not None:
                        self.assertEqual(types[idx][1:], (ns, stem, role))
            expanded = {}
            for _, literal, _, status, *links in db.execute('SELECT * FROM api_endpoints'):
                if literal in EXPANDED:
                    self.assertEqual(status, 'linked_dto')
                    expanded[literal] = tuple(links[:3])
                    for name in filter(None, links[:3]):
                        self.assertIn(name, by_name)
                    continue
                if not status.startswith('linked_'):
                    continue
                stem = re.sub('[^a-z0-9]', '', literal.lower())
                for role, values in zip(api.ROLES, links[:3]):
                    for name in filter(None, values.split('|')):
                        direct, actual_role = by_name[name]
                        self.assertEqual(actual_role, role)
                        if direct != stem:
                            top = name.split('.')[-1].split('+')[0]
                            self.assertRegex(top, r'^Connect(?!ion)')
                            self.assertEqual(stem, api.extract.normalize(top[7:].removesuffix('ConnectionData')))
                self.assertEqual(status, 'linked_dto' if any(links[:3]) else
                                 'linked_connection' if links[3] else 'linked_controller_only')
                for values, suffix in zip(links[3:], (r'(api|connection)$', r'controller$'), strict=True):
                    for name in filter(None, values.split('|')):
                        self.assertIn(name, game)
                        leaf = name.split('.')[-1].lower()
                        self.assertRegex(leaf, suffix)
                        self.assertEqual(stem, re.sub('[^a-z0-9]', '', re.sub(suffix, '', leaf)))
            self.assertEqual(expanded, EXPANDED)

    def test_parity_and_raw_catalog_tamper(self):
        data, digests, pins = api.read_inputs()
        meta = api.metadata_extract.Metadata(data['metadata'])
        api.verify_snapshot(meta, digests)
        rows, state, literals = api.load_catalogs(data, meta)
        self.assertEqual((len(rows), len(state), len(literals)), (1530, 101, 399))
        self.assertEqual([sum(len(r['fields']) for r in group) for group in (rows, state)], [5984, 869])
        rows[0]['fields'][0]['name'] = 'unexpected'
        with self.assertRaises(ValueError):
            api.load_catalogs(dict(data, api=json.dumps(rows).encode()), meta)
        dest = api.OUT / 'recovery'
        stats = json.loads((dest / api.SUMMARY).read_bytes())
        api.validate_staged(dest, stats)
        self.assertEqual({k: stats[k] for k in pins}, pins)
        self.assertEqual(stats['evidence_sha256'], digests['evidence'])
        self.assertEqual(stats['schema_sha256'], digests['schema'])
        self.assertEqual(stats['errors'], [])
        with closing(api.readonly(dest / api.DATABASE)) as db:
            self.assertEqual(db.execute('SELECT * FROM source').fetchall(), [tuple(pins.values())])
            for prefix in ('api', 'player_state'):
                count, = db.execute(f'SELECT count(*) FROM {prefix}_types').fetchone()
                self.assertEqual(count, stats[prefix + '_types'])
                counts = Counter(r[0] for r in db.execute(f'SELECT resolution_source FROM {prefix}_fields'))
                self.assertEqual(sum(counts.values()), stats[prefix + '_fields_total'])
                self.assertEqual(counts['direct'] + counts['inferred'], stats[prefix + '_fields_typed'])
            tables = api.save_tables(api.SCHEMA.read_text(encoding='utf-8'))
            expected = {(i, pos, name, *api.delta(name, tables)) for i, pos, name in db.execute(
                             'SELECT type_id,ordinal,name FROM api_fields')
                        if name.startswith(('after_', 't_')) or name == 'update_t_data'}
            self.assertEqual(set(db.execute('SELECT * FROM delta_channels')), expected)
            exact = [r for r in expected if r[2].removeprefix('after_') in tables]
            for row in exact:
                self.assertEqual(row[3:], (row[2].removeprefix('after_'), 'mapped', 'exact_table'))
            self.assertEqual(Counter(r[-1] for r in expected), dict(
                exact_table=46, plural_table=92, id_ref_table=64, wrapper_common_response=278, unmapped=273))
            self.assertEqual(len(expected), stats['delta_fields_total'])
            self.assertEqual(len(exact), stats['delta_fields_mapped'])
            self.assertEqual(stats['delta_fields_wrapper'], 278)
            self.assertEqual(stats['delta_fields_normalized_mapped'], 202)
            self.assertEqual(len({r[2] for r in expected}), stats['delta_distinct_fields_total'])
            self.assertEqual(len({r[2] for r in exact}), stats['delta_distinct_fields_mapped'])
            self.assertEqual(stats['delta_distinct_fields_normalized_mapped'], 60)
            self.assertEqual([stats[role + '_types'] for role in api.ROLES], [329, 492, 359])
            self.assertEqual((stats['linked_gameplay_endpoints'], stats['gameplay_endpoints']), (166, 341))
            self.assertEqual(stats['linked_dto_endpoints'], 147 + len(EXPANDED))
            endpoints = list(db.execute('SELECT * FROM api_endpoints ORDER BY ordinal'))
            self.assertEqual(len(endpoints), 399)
            self.assertEqual(Counter(e[3] for e in endpoints), stats['link_statuses'])
            linked = ('linked_dto', 'linked_connection', 'linked_controller_only')
            for status in linked:
                self.assertEqual(stats[status + '_endpoints'], stats['link_statuses'].get(status, 0))
            self.assertEqual(sum(stats[s + '_endpoints'] for s in linked), stats['linked_gameplay_endpoints'])
            self.assertEqual(stats['linked_gameplay_endpoints'] + stats['literal_only_gameplay_endpoints'],
                             stats['gameplay_endpoints'])
            for raw, row in zip(literals, endpoints, strict=True):
                if api.excluded(raw) or raw.startswith(('ad/', 'adjust/', '/')):
                    self.assertIsNone(row[1])
                if row[3] == 'non_gameplay':
                    self.assertFalse(any(row[4:]))
                else:
                    self.assertEqual(raw, row[1])
                    self.assertEqual(row[3] == 'literal_only', not any(row[4:]))


if __name__ == '__main__':
    unittest.main()
