"""Synthetic negative cases and optional regression checks against local DMM 4.6.4."""
import json
import sqlite3
import unittest

from asset_index import DEST
from battle_trace import execute, trace, Unsupported
from metadata_extract import Metadata
from recover_gameplay import accessor
from test_dmm import fixture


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

    def test_noninstance(self):
        for flags in (0x896, 0xc86, 6):
            row = list(self.meta.methods[0])
            row[7] = flags
            self.meta.methods[0] = tuple(row)
            self.assertIsNone(self.candidate())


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


if __name__ == '__main__':
    unittest.main()
