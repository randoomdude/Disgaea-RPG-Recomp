"""Synthetic negative cases and optional regression checks against local DMM 4.6.4."""
import csv
import json
import sqlite3
import struct
import unittest
from unittest.mock import patch

from asset_index import DEST
from battle_trace import execute, trace, Unsupported
from metadata_extract import Metadata
from recover_gameplay import accessor, decode_default, extract, field_types, source
from snapshot import sha
from test_dmm import fixture


EXCLUDED_OWNERS = ('BattleNetwork', 'DebugMenu', 'Account', 'PaymentPanel',
                   'Org.BouncyCastle.Helpers', 'App.Fuji.Dmm.Menu', 'login', 'token',
                   'DMM.Games.Client.Sdk.NetGameApiSdk', 'Unagi.Asset.UNAssetBundleReader',
                   'unagi.security.SpeckBinding', 'BestHTTP.Proxy', 'WWWKit.HttpClient',
                   'Security', 'Symmetric', 'Speck', 'Encrypt', 'Decrypt', 'Credential',
                   'AES', 'InitVector', 'com.adjust.sdk.Test', 'HttpManager')


class AccessorTests(unittest.TestCase):
    def setUp(self):
        self.meta = Metadata(fixture())
        for i, row in enumerate(self.meta.methods):
            row = list(row)
            row[7] = 0x886
            if i == 1:
                row[2] = 101
            self.meta.methods[i] = tuple(row)
        self.meta.names[1] = 'System.Void'
        name, _, token = self.meta.fields[1]
        self.meta.fields[1] = name, self.meta.methods[0][2], token
        self.fields = {'<Value>k__BackingField': self.meta.fields[1]}
        self.tokens = {self.meta.fields[1][2], *(m[6] for m in self.meta.methods)}

    def candidate(self):
        return accessor(self.meta, 6, self.meta.props[0], self.fields, self.tokens)

    def test_three_markers_required(self):
        self.assertEqual(self.candidate()['representation'], 'int')
        for t in self.tokens.copy():
            self.tokens.remove(t)
            self.assertIsNone(self.candidate())
            self.tokens.add(t)

    def test_mismatched_setter(self):
        self.meta.params[1] = self.meta.params[0]
        self.assertIsNone(self.candidate())

    def test_mismatched_backing_type(self):
        name, _, token = self.meta.fields[1]
        for kind in (102, 999):
            self.meta.fields[1] = name, kind, token
            self.fields['<Value>k__BackingField'] = self.meta.fields[1]
            self.assertIsNone(self.candidate())
            with patch('recover_gameplay.generated_tokens', return_value=self.tokens):
                self.assertEqual(extract(self.meta), ([], []))

    def test_field_variants_stop_at_gaps_and_new_types(self):
        self.meta.byval[900] = 0
        self.meta.byval[903] = 1
        self.meta.methods.append((0, 6, 905))
        self.meta.fields.extend((0, i, 0) for i in (901, 902, 903, 904, 905, 906, 908))
        groups = field_types(self.meta)
        self.assertEqual([groups[i] for i in range(901, 907)], [900, 900, 903, 903, 905, 905])
        self.assertNotIn(908, groups)

    def test_private_properties(self):
        original = self.meta.string
        for name in ('AccessToken', 'OnetimeToken', 'ConnectionToken', 'GroupsToken',
                     'Credentials', 'MyAuthData', 'CipherAlgorithm', 'token', 'LogInfo'):
            with self.subTest(name=name), patch.object(
                    self.meta, 'string', side_effect=lambda i: original(i).replace('Value', name)), \
                    patch('recover_gameplay.generated_tokens', return_value=self.tokens):
                props, _ = extract(self.meta)
                self.assertEqual([p['property'] for p in props], ['LogInfo'] if name == 'LogInfo' else [])

    def test_noninstance(self):
        for flags in (0x896, 0xc86, 6):
            row = list(self.meta.methods[0])
            row[7] = flags
            self.meta.methods[0] = tuple(row)
            self.assertIsNone(self.candidate())

    def test_extract_outside_domain_and_filtered_owners(self):
        with patch('recover_gameplay.generated_tokens', return_value=self.tokens):
            self.assertEqual(extract(self.meta), ([self.candidate()], []))
            self.meta.names[6] = 'Modules.LogHandler+LogInfo'
            self.assertEqual(extract(self.meta), ([self.candidate()], []))
            for owner in EXCLUDED_OWNERS:
                with self.subTest(owner=owner):
                    self.meta.names[6] = owner
                    self.assertEqual(extract(self.meta), ([], []))

    def test_source_names(self):
        row = dict(self.candidate(), owner='2.Nested+class`1',
                   property='class', type='Type#777', representation='opaque')
        rows = [row, dict(row, property='T0'), dict(row, type_id=7)]
        cs = '\n'.join(source(rows))
        self.assertIn('class Owner_2_Nested_class_1_6<_T0>', cs)
        self.assertIn('class Owner_2_Nested_class_1_7<T0>', cs)
        self.assertIn('public _T0 @class { get => slot_class;', cs)

    def test_slot_collision_comment_and_zero_token(self):
        row = dict(self.candidate(), property='Foo', type='A\r\nB', setter=0)
        cs = '\n'.join(source([row, dict(row, property='slot_Foo')]))
        self.assertIn('public int _slot_Foo;', cs)
        self.assertIn('@Foo { get => _slot_Foo; set => _slot_Foo = value;', cs)
        self.assertIn('@slot_Foo { get => slot_slot_Foo;', cs)
        self.assertIn('// AB | field', cs)
        self.assertNotIn('\r', cs)


class DefaultTests(unittest.TestCase):
    def test_utf8_byte_lengths(self):
        for prefix, text in [(b'\0', ''), (b'\x06', '\u96ea'), (b'\x06', 'a\0b'),
                             (b'\x80\x80', 'a' * 64), (b'\xc0\x00\x40\x00', 'b' * 8192),
                             (b'\xf0\x06\0\0\0', 'abc')]:
            buf = b'!' + prefix + text.encode() + b'?'
            self.assertEqual(decode_default(buf, 1, len(buf) - 1, 'System.String'), text)

    def test_invalid_string(self):
        for buf in (b'', b'\x01', b'\xff', b'\xfe', b'\x80', b'\xc0\0', b'\xf0\0',
                    b'\xe1', b'\x04a', b'\x02ab', b'\x02\xff', b'\x04\xc0\x80'):
            with self.subTest(buf=buf), self.assertRaises(ValueError):
                decode_default(buf, 0, len(buf), 'System.String')
        for pos, end in ((-1, 1), (2, 2), (0, 3), (0, 1)):
            with self.subTest(pos=pos, end=end), self.assertRaises(ValueError):
                decode_default(b'\x02a', pos, end, 'System.String')

    def test_scalar_record_width(self):
        self.assertEqual(decode_default(b'\x2c\0', 0, 2, 'System.Char'), 44)
        for kind, buf in [('System.Int32', b'\0\0'), ('System.Boolean', b'\x02'),
                          ('System.Int64', b'\0' * 16), ('System.Single', b'\0' * 3)]:
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                decode_default(buf, 0, len(buf), kind)

    def defaults(self, buf, kind='System.String', owner='Menu', name='Caption', pos=0):
        # Give the fixture's first game field a real section 7 record.
        data = fixture()
        for section, payload in [(7, struct.pack('<iii', 0, 100, pos)), (8, buf)]:
            struct.pack_into('<II', data, 8 + section * 8, len(data), len(payload))
            data.extend(payload)
        meta = Metadata(data)
        meta.names[0], meta.names[5] = kind, owner
        with patch('recover_gameplay.generated_tokens', return_value=set()), \
                patch.object(meta, 'string', return_value=name):
            return extract(meta)[1]

    def test_expanded_fields(self):
        row, = self.defaults(b'\x06\xe9\x9b\xaa')
        self.assertEqual(row['value'], '\u96ea')
        self.assertFalse(row['in_domain'])
        self.assertFalse(row['is_k_const'])
        row, = self.defaults(b'\x53', 'System.Int32', 'BattleView', 'LIMIT')
        self.assertEqual(row['value'], -42)
        self.assertTrue(row['in_domain'])
        self.assertFalse(row['is_k_const'])
        row, = self.defaults(b'\x54', 'System.Int32', 'BattleView', 'kLimit')
        self.assertTrue(row['is_k_const'])

    def test_negative_and_invalid_offsets(self):
        self.assertEqual(self.defaults(b'\0', pos=-1), [])
        for pos in (-2, 1, 2):
            with self.subTest(pos=pos), self.assertRaises(ValueError):
                self.defaults(b'\0', pos=pos)

    def test_exclusions(self):
        for owner in EXCLUDED_OWNERS:
            with self.subTest(owner=owner):
                self.assertEqual(self.defaults(b'\0', owner=owner), [])
                self.assertEqual(self.defaults(b'\x54', 'System.Int32', owner), [])
        for field in ('DefaultPassword', 'AESKey', 'CREDENTIAL_ID', 'GameGuard', 'AesKeySize',
                      'AesIVSize', 'token', 'CipherAlgorithm', 'InitVector'):
            self.assertEqual(self.defaults(b'\x02a', name=field), [])
            self.assertEqual(self.defaults(b'\x54', 'System.Int32', name=field), [])
        self.assertEqual(self.defaults(b'\x0csecret'), [])
        self.assertEqual(self.defaults(bytes(8), 'System.Int32', '<PrivateImplementationDetails>'), [])

    def test_duplicate_defaults(self):
        meta = Metadata(fixture())
        with patch('recover_gameplay.generated_tokens', return_value=set()), \
                patch.object(meta, 'records', return_value=[(0, 100, 0), (0, 101, 1)]), \
                self.assertRaisesRegex(ValueError, 'Duplicate field default'):
            extract(meta)


class TraceTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE clips(bundle,id,name,fps,start,stop,looping);
            CREATE TABLE events(bundle,clip,pos,seconds,method,int_arg,float_arg,text_arg,ref_file,ref_path);
            INSERT INTO clips VALUES('test',1,'clip',60,0,1,0);
            INSERT INTO events VALUES('test',1,2,0.5,'B',2,0,'',0,0);
            INSERT INTO events VALUES('test',1,0,0,'',0,0,'',0,0);
            INSERT INTO events VALUES('test',1,1,0.5,'A',1,0,'',0,0);
        """)

    def test_equal_time_order_and_speed(self):
        calls = []
        execute(self.db, 'test', dict(clip=1, speed=2), calls.append)
        self.assertEqual([(e['seconds'], e['method']) for e in calls], [(0.25, 'A'), (0.25, 'B')])

    def test_reject_partial_dispatch(self):
        self.db.execute("UPDATE events SET seconds=3 WHERE pos=2")
        calls = []
        with self.assertRaises(Unsupported):
            execute(self.db, 'test', dict(clip=1, speed=1), calls.append)
        self.assertFalse(calls)


PROGRAMS = DEST / 'battle_programs.sqlite3'


@unittest.skipUnless(PROGRAMS.is_file(), 'requires local DMM battle index')
class LocalBattleTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(PROGRAMS.resolve().as_uri() + '?mode=ro', uri=True)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row

    def test_sword_timing(self):
        a = trace(self.db, 'prefabs/characters/58', 'front_sword_atk')
        self.assertEqual(a['next_state'], 'front_wait')
        self.assertEqual([round(e['frame']) for e in a['events']], [10, 30, 35, 45, 80, 100, 105])

    def test_conditional_exit(self):
        name = 'prefabs/characters/58'
        with self.assertRaises(Unsupported):
            trace(self.db, name, 'back_lift_while')
        a = trace(self.db, name, 'back_lift_while', at_exit=True)
        self.assertIsNone(a['next_state'])
        with self.assertRaises(Unsupported):
            trace(self.db, name, 'back_lift_while', True, 'back_throw')
        b = trace(self.db, name, 'back_lift_while', True, 'back_lift_while_feed_out')
        self.assertEqual(b['next_state'], 'back_lift_while_feed_out')

    def test_simultaneous_target_callbacks(self):
        a = trace(self.db, 'prefabs/effect/command/front/command200045')
        self.assertEqual([e['method'] for e in a['events'] if round(e['frame']) == 400],
                         ['DispDamage' + letter for letter in 'BDCEA'])

    def test_ambiguous_controller(self):
        with self.assertRaisesRegex(Unsupported, 'multiple controllers'):
            trace(self.db, 'prefabs/effect/command/command1base/command_base_back')

    def test_verified_build(self):
        path = DEST / 'gameplay/verified.json'
        if not path.exists():
            self.skipTest('requires compiled accessors')
        data = json.loads(path.read_text())
        self.assertEqual(data['per_class']['BattleCharacterParameter'], 64)
        self.assertEqual(data['per_class']['BattleCommandData'], 16)
        self.assertEqual(data['per_class']['BattleCharaLockOnParam'], 5)

    def test_default_breakdown(self):
        path = DEST / 'gameplay/verified.json'
        if not path.exists():
            self.skipTest('requires compiled accessors')
        data = json.loads(path.read_text())
        with path.with_name('constants.csv').open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        numeric = [r for r in rows if r['type'] != 'System.String']
        domain = [r for r in numeric if r['in_domain'] == 'True']
        self.assertEqual(data['all_defaults'], len(rows))
        self.assertEqual(data['numeric_defaults'], len(numeric))
        self.assertEqual(data['string_defaults'], len(rows) - len(numeric))
        self.assertEqual(data['domain_numeric_defaults'], len(domain))
        self.assertEqual(data['domain_k_numeric_defaults'], sum(r['is_k_const'] == 'True' for r in domain))
        self.assertEqual(data['legacy_numeric_defaults'], 196)
        legacy = [r for r in domain if r['is_k_const'] == 'True' and r['type'] != 'System.Char']
        self.assertEqual(len(legacy), data['legacy_numeric_defaults'])
        # Pin the original 4.6.4 rows, including names, types, values and tokens.
        self.assertEqual(sha(json.dumps(legacy, sort_keys=True).encode()),
                         'cf46f22717041fbb37fe7d1eedc410d58c06dcf52a0fe78a4f5ec8fc0c1b4392')
        self.assertIn(('BattleCharaEffectIconParam+Data', 'kInfinitySubText', '\u221e'),
                      {(r['owner'], r['field'], r['value']) for r in rows})


if __name__ == '__main__':
    unittest.main()
