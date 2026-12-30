"""Synthetic v31 and SQLite fixtures plus read-only consistency checks for the base trace."""
from contextlib import closing, redirect_stderr, redirect_stdout
import csv
from hashlib import sha256
import io
import json
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

import base_trace as base


def metadata():
    """Base, script candidates, unrelated type, and excluded/sensitive types in Assembly-CSharp."""
    sections = [bytearray() for _ in range(31)]

    def string(text):
        index = len(sections[2])
        sections[2].extend(text.encode() + b'\0')
        return index

    types = [
        ('Base', 'UI', -1, ['Inherited', 'Both']),
        ('Panel', 'UI', 100, ['Show', 'Show']),
        ('Peer', 'UI', -1, ['Show', 'Both']),
        ('Other', 'UI', -1, ['Global']),
        ('Secret', 'App.Fuji.Dmm', -1, ['Show', 'ExcludedMethod']),
        ('CookieDialog', 'UI', -1, ['Show', 'SensitiveMethod']),
    ]
    for i, (name, ns, parent, methods) in enumerate(types):
        sections[19].extend(struct.pack(
            '<16i8H2I', string(name), string(ns), 100 + i, -1, parent, -1, -1, 0,
            0, len(sections[5]) // 36, -1, 0, -1, -1, -1, -1,
            len(methods), 0, 0, 0, 0, 0, 0, 0, 0, 0x02000001 + i))
        for method in methods:
            sections[5].extend(struct.pack('<7i4H', string(method), i, -1, 0, -1, -1,
                                           0x06000001 + len(sections[5]) // 36, 0, 0, 0, 0))
    sections[20].extend(struct.pack('<10i', string('Assembly-CSharp.dll'), 0, 0, len(types),
                                    0, 0, 0, 0, 0, 0))
    raw = bytearray(256)
    struct.pack_into('<II', raw, 0, 0xFAB11BAF, 31)
    for i, section in enumerate(sections):
        struct.pack_into('<II', raw, 8 + 8 * i, len(raw), len(section))
        raw.extend(section)
    return bytes(raw)


def edge(target, key=None, timed=False):
    conditions = [] if key is None else [dict(data=dict(m_EventID=key, m_ConditionMode=1))]
    return dict(data=dict(m_DestinationState=target, m_ConditionConstantArray=conditions,
                          m_HasExitTime=timed, m_ExitTime=1, m_HasFixedDuration=True,
                          m_TransitionDuration=0, m_TransitionOffset=0))


def program():
    def state(name, clip, exit_edge):
        node = dict(data=dict(m_ClipID=clip, m_CycleOffset=0))
        return dict(data=dict(m_NameID=name, m_Speed=2, m_CycleOffset=0, m_TimeParamID=0,
                              m_SpeedParamID=0, m_CycleOffsetParamID=0,
                              m_BlendTreeConstantArray=[dict(data=dict(m_NodeArray=[node]))],
                              m_TransitionConstantArray=[exit_edge]))

    states = [state(1, 0, edge(1, timed=True)), state(2, 1, edge(0, 4))]
    machine = dict(m_DefaultState=0, m_StateConstantArray=states,
                   m_AnyStateTransitionConstantArray=[edge(1, 3, timed=True)])
    values = [dict(m_ID=i, m_Type=9) for i in (3, 4)]
    return dict(m_TOS=[[1, 'Idle'], [2, 'Open'], [3, 'Go'], [4, 'Close']],
                m_Controller=dict(m_LayerArray=[{}], m_StateMachineArray=[dict(data=machine)],
                                  m_Values=dict(data=dict(m_ValueArray=values))),
                m_AnimationClips=[dict(m_FileID=0, m_PathID=i) for i in (10, 11)])


def read_rows(dest):
    with (dest / base.CSV).open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames) != base.COLUMNS:
            raise AssertionError(reader.fieldnames)
        return list(reader)


class Synthetic(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dest = self.root / 'recovery'
        self.dest.mkdir()
        (self.root / 'extracted').mkdir()
        self.raw = metadata()
        self.dat = self.root / 'global-metadata.dat'
        self.dat.write_bytes(self.raw)
        self.meta_sha = sha256(self.raw).hexdigest()
        self.cat_bytes = b'fixture-catalog'
        self.cat = self.root / 'assetBundleList.txt'
        self.cat.write_bytes(self.cat_bytes)
        self.catalog = sha256(self.cat_bytes).hexdigest()
        self.enterContext(patch.multiple(base, OUT=self.root, METADATA=self.dat, CATALOG_PATH=self.cat))
        self.code = dict(version='4.6.4', dmm_catalog=self.catalog, dmm_metadata_sha256=self.meta_sha)
        (self.root / 'code.json').write_text(json.dumps(self.code), encoding='utf-8')
        with closing(sqlite3.connect(self.root / 'extracted/metadata.sqlite3')) as db:
            db.executescript('CREATE TABLE types(id PRIMARY KEY,image,full_name);'
                             'CREATE TABLE methods(type_id,name);')
            meta = base.metadata_extract.Metadata(self.raw)
            db.executemany('INSERT INTO types VALUES(?,?,?)',
                           [(i, meta.image[i], name) for i, name in enumerate(meta.names)])
            db.executemany('INSERT INTO methods VALUES(?,?)',
                           [(m[1], meta.string(m[0])) for m in meta.methods])
            db.commit()
        with closing(sqlite3.connect(self.dest / 'base_assets.sqlite3')) as db:
            db.execute('CREATE TABLE source(catalog TEXT, metadata TEXT, version TEXT)')
            db.execute('INSERT INTO source VALUES(?,?,?)', (self.catalog, self.meta_sha, '4.6.4'))
            db.executescript("""
                CREATE TABLE components(file TEXT, id INTEGER, game_object INTEGER, game_object_name TEXT,
                    enabled INTEGER, assembly TEXT, class TEXT, hash TEXT, size INTEGER, status TEXT,
                    fields_zlib BLOB, PRIMARY KEY(file, id));
                INSERT INTO components VALUES
                  ('b',1,10,'P',1,'Assembly-CSharp','UI.Panel','h',1,'decoded',NULL),
                  ('b',2,10,'Q',1,'Assembly-CSharp','UI.Peer','h',1,'header only',NULL),
                  ('b',3,10,'R',1,'Assembly-CSharp','UI.Peer','h',1,'decoded',NULL),
                  ('b',4,10,'S',1,'Assembly-CSharp','Other','h',1,'decoded',NULL),
                  ('b',5,10,'E',1,'Assembly-CSharp','App.Fuji.Dmm.Secret','h',1,'excluded',NULL),
                  ('b',6,10,'C',1,'Assembly-CSharp','UI.CookieDialog','h',1,'decoded',NULL),
                  ('other',7,10,'O',1,'Assembly-CSharp','UI.Other','h',1,'decoded',NULL),
                  ('b',8,10,'W',1,'Wrong','UI.Other','h',1,'decoded',NULL);
                CREATE TABLE machines(file TEXT, id INTEGER, name TEXT, program BLOB, PRIMARY KEY(file,id));
                CREATE TABLE clips(file TEXT, id INTEGER, name TEXT, fps REAL, start REAL, stop REAL,
                    looping INTEGER, PRIMARY KEY(file,id));
                CREATE TABLE animation_events(file TEXT, clip INTEGER, pos INTEGER, seconds REAL, method TEXT,
                    int_arg INTEGER, float_arg REAL, text_arg TEXT, ref_file INTEGER, ref_path INTEGER,
                    options INTEGER, PRIMARY KEY(file,clip,pos));
                CREATE TABLE parameters(file TEXT, machine INTEGER, pos INTEGER, name TEXT, name_id INTEGER,
                    type INTEGER, value_index INTEGER, default_value, PRIMARY KEY(file,machine,pos));
                CREATE TABLE states(file TEXT, machine INTEGER, layer_machine INTEGER, pos INTEGER,
                    name TEXT, name_id INTEGER, full_path TEXT, is_default INTEGER, speed REAL, looping INTEGER,
                    PRIMARY KEY(file,machine,layer_machine,pos));
                CREATE TABLE transitions(file TEXT, machine INTEGER, layer_machine INTEGER, source_kind TEXT,
                    source_index INTEGER, pos INTEGER, destination INTEGER, descriptor TEXT,
                    PRIMARY KEY(file,machine,layer_machine,source_kind,source_index,pos));
            """)
            blob = zlib.compress(json.dumps(program()).encode())
            db.execute("INSERT INTO machines VALUES('b',-5,'A',?)", (blob,))
            db.execute("INSERT INTO machines VALUES('b',6,'B',?)", (blob,))
            db.execute("INSERT INTO machines VALUES('solo',9,'SoloCtrl',?)", (blob,))
            db.executescript("""
                INSERT INTO clips VALUES
                  ('b',10,'IdleClip',30,0,1,1),
                  ('b',11,'OpenClip',60,0,2,0),
                  ('solo',10,'SoloIdle',30,0,1,1),
                  ('solo',11,'SoloOpen',60,0,2,0);
                INSERT INTO animation_events VALUES
                  ('b',10,1,0.5,'Inherited',2,0,'ToKen_1',0,0,0),
                  ('b',10,0,0.5,'Show',1,0,'se_123',0,0,0),
                  ('b',10,2,1,'',0,0,'',0,0,0),
                  ('b',11,0,0,'Show',2,0,'cReDeNtiAl',0,0,0),
                  ('b',11,1,0.25,'Both',0,0,'payment',0,0,0),
                  ('b',11,2,1,'Global',0,0,'Password',0,0,0),
                  ('b',11,3,2,'Missing',0,0,'secret_data',0,0,0),
                  ('b',11,4,2,'ExcludedMethod',0,0,'',0,0,0),
                  ('b',11,5,2,'SensitiveMethod',0,0,'',0,0,0);
            """)
            db.commit()

    def change(self, sql, *params):
        with closing(sqlite3.connect(self.dest / 'base_assets.sqlite3')) as db:
            db.execute(sql, params)
            db.commit()

    def cli(self, *args):
        with redirect_stdout(io.StringIO()) as output:
            base.main(args)
        return json.loads(output.getvalue())

    def test_audit_crosswalk_and_excluded_filtering(self):
        report = self.cli('--audit')
        self.assertEqual(report, json.loads((self.dest / base.SUMMARY).read_text(encoding='utf-8')))
        self.assertEqual(report['errors'], [])
        self.assertEqual(report['unsupported_reasons'], {})
        for key, count in dict(
            version='4.6.4',
            base_files_with_controllers=2,
            base_controllers=3,
            total_clips=4,
            total_events=9,
            non_empty_events=8,
            distinct_methods=7,
            file_direct_matched_calls=3,
            file_inherited_only_calls=1,
            file_matched_calls=4,
            file_unmatched_calls=4,
            global_csharp_matched_calls=5,
            unmatched_calls=3,
            traced_default_entries=3,
            traced_trigger_paths=3,
            dispatched_calls=16,
            automatic_exits=3,
            conditional_exits=3,
        ).items():
            self.assertEqual(report[key], count, key)
        rows = {r['method']: r for r in read_rows(self.dest)}
        show = rows['Show']
        self.assertEqual((show['clips'], show['calls'], show['global_csharp_declarations']), ('2', '2', '3'))
        self.assertEqual(json.loads(show['file_direct_classes']), ['UI.Panel', 'UI.Peer'])
        self.assertEqual(json.loads(show['sample_int_args']), [1, 2])
        self.assertEqual(json.loads(show['sample_text_args']), ['se_123'])
        self.assertEqual(json.loads(rows['Both']['file_direct_classes']), ['UI.Peer'])
        self.assertEqual(json.loads(rows['Both']['file_inherited_classes']), ['UI.Panel'])
        self.assertEqual(json.loads(rows['Inherited']['file_inherited_classes']), ['UI.Panel'])
        self.assertEqual(rows['Global']['file_direct_classes'], '[]')
        for secret_method in ('Missing', 'ExcludedMethod', 'SensitiveMethod'):
            self.assertEqual(rows[secret_method]['global_csharp_declarations'], '0')
            self.assertEqual(rows[secret_method]['file_direct_classes'], '[]')
            self.assertEqual(rows[secret_method]['file_inherited_classes'], '[]')
        self.assertTrue(all(r['sample_text_args'] == '[]' for k, r in rows.items() if k != 'Show'))
        self.assertFalse(base.safe_text('A' * 24))
        before = (self.dest / base.CSV).read_bytes()
        self.assertEqual(self.cli('--audit'), report)
        self.assertEqual((self.dest / base.CSV).read_bytes(), before)

    def test_trace_cli_positional_and_ambiguity(self):
        solo = self.cli('solo')
        self.assertEqual((solo['machine_id'], solo['machine_name'], solo['state']), (9, 'SoloCtrl', 'Idle'))
        default = self.cli('b', '-5')
        self.assertEqual((default['machine_name'], default['next_state'], default['duration']), ('A', 'Open', .5))
        self.assertEqual([(e['frame'], e['seconds'], e['method']) for e in default['events']],
                         [(15, .25, 'Show'), (15, .25, 'Inherited')])
        self.assertIsNone(default['events'][1]['text'])
        opened = self.cli('b', 'B', 'Go', '--at-exit', '--follow', 'Close')
        self.assertEqual((opened['machine_id'], opened['state'], opened['next_state']), (6, 'Open', 'Idle'))
        self.assertEqual(opened['events'][-1]['seconds'], 1)
        by_flag = self.cli('b', '--machine', '-5')
        self.assertEqual(by_flag, default)
        for args in [('b',), ('b', 'A', 'Go'), ('b', 'no'), ('b', 'A', '--follow', 'Close'),
                     ('b', 'A', '--machine', '-5'), ('b', '--audit')]:
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                base.main(args)
        self.change("UPDATE machines SET name='A'")
        with base.snapshot() as (db, _, _), self.assertRaisesRegex(base.Unsupported, 'ambiguous'):
            base.trace(db, 'b', machine='A')

    def test_reject_drift_before_publication(self):
        (self.root / 'code.json').write_text(json.dumps(dict(self.code, version='4.6.3')), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Expected DMM version'):
            base.main(['--audit'])
        (self.root / 'code.json').write_text(json.dumps(self.code), encoding='utf-8')

        self.cat.write_bytes(b'tampered-catalog')
        with self.assertRaisesRegex(ValueError, 'Catalog file digest'):
            base.main(['--audit'])
        self.cat.write_bytes(self.cat_bytes)

        self.dat.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'Metadata digest'):
            base.main(['--audit'])
        self.dat.write_bytes(self.raw)

        for sql in ("UPDATE source SET catalog='bad'",
                    "UPDATE source SET metadata='bad'",
                    "UPDATE source SET version='4.6.3'"):
            self.change(sql)
            with self.subTest(sql=sql), self.assertRaisesRegex(ValueError, 'Source pin mismatch'):
                base.main(['--audit'])
            self.change('UPDATE source SET catalog=?, metadata=?, version=?',
                        self.catalog, self.meta_sha, '4.6.4')

        self.assertFalse((self.dest / base.CSV).exists())
        self.assertFalse((self.dest / base.SUMMARY).exists())

    def test_metadata_index_and_read_only(self):
        with base.snapshot() as (db, _, _):
            for schema in ('main', 'meta'):
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute(f'CREATE TABLE {schema}.invalid(x)')
        for table, field in [('methods', 'name'), ('types', 'full_name')]:
            with closing(sqlite3.connect(self.root / 'extracted/metadata.sqlite3')) as db:
                db.execute(f"UPDATE {table} SET {field}='stale'")
                db.commit()
            with self.assertRaisesRegex(ValueError, 'Callback ' + table[:-1]):
                base.main(['--audit'])

    def test_incomplete_or_failed_audit_and_path_leak_preserves_published_pair(self):
        self.cli('--audit')
        paths = [self.dest / name for name in (base.CSV, base.SUMMARY)]
        before = [path.read_bytes() for path in paths]

        with patch.object(base, 'CATALOG_464', self.catalog), self.assertRaisesRegex(ValueError, 'Incomplete'):
            base.main(['--audit'])

        real_audit = base.audit

        def mutating_audit(*args, **kwargs):
            result = real_audit(*args, **kwargs)
            self.cat.write_bytes(b'mutated-mid-audit')
            return result

        with patch.object(base, 'audit', side_effect=mutating_audit), \
                self.assertRaisesRegex(ValueError, 'Snapshot changed during audit'):
            base.main(['--audit'])
        self.cat.write_bytes(self.cat_bytes)
        self.assertEqual([path.read_bytes() for path in paths], before)

        with self.assertRaisesRegex(ValueError, 'Absolute path'):
            base.validate_no_local_paths('C:\\Users\\alice\\secret.txt', 'test')
        with self.assertRaisesRegex(ValueError, 'Absolute path'):
            base.validate_no_local_paths('/home/alice/secret.txt', 'test')
        with patch.object(Path, 'home', return_value=Path('C:/Users/CustomTester')), \
                self.assertRaisesRegex(ValueError, 'Local username'):
            base.validate_no_local_paths('leaked CustomTester here', 'test')

        original = Path.replace

        def interrupt(path, target):
            if path.name == base.SUMMARY and target == paths[1]:
                raise OSError('interrupted publication')
            return original(path, target)

        self.change("UPDATE animation_events SET method='Changed'")
        with patch.object(Path, 'replace', interrupt), self.assertRaisesRegex(OSError, 'interrupted'):
            base.main(['--audit'])
        self.assertEqual([path.read_bytes() for path in paths], before)
        self.assertFalse(list(self.dest.glob('*.bak')))

    def test_unsupported_entries_and_external_clip(self):
        with base.snapshot() as (db, _, _):
            for reason in ('multiple layers', 'blend tree', 'dynamic clock', 'multiple exits',
                           'external state', 'missing clip', 'non-trigger condition', 'nonlocal clip'):
                p = program()
                ctrl = p['m_Controller']
                sm = base.machine_data(p)
                state = sm['m_StateConstantArray'][0]['data']
                if reason == 'multiple layers':
                    ctrl['m_LayerArray'].append({})
                elif reason == 'blend tree':
                    state['m_BlendTreeConstantArray'][0]['data']['m_NodeArray'].append({})
                elif reason == 'dynamic clock':
                    state['m_SpeedParamID'] = 2
                elif reason == 'multiple exits':
                    state['m_TransitionConstantArray'].append(edge(0))
                elif reason == 'external state':
                    sm['m_DefaultState'] = -1
                elif reason == 'missing clip':
                    p['m_AnimationClips'][0]['m_PathID'] = 0
                elif reason == 'nonlocal clip':
                    p['m_AnimationClips'][0] = dict(m_FileID=6, m_PathID=101)
                else:
                    ctrl['m_Values']['data']['m_ValueArray'][0]['m_Type'] = 4
                with self.subTest(reason=reason), self.assertRaisesRegex(base.Unsupported, reason):
                    base.run(db, 'b', p, 'Go' if reason == 'non-trigger condition' else None, True)

        ext_prog = program()
        ext_prog['m_AnimationClips'][0] = dict(m_FileID=6, m_PathID=101)
        self.change('INSERT INTO machines VALUES(?,?,?,?)',
                    'b', 99, 'ExtClipCtrl', zlib.compress(json.dumps(ext_prog).encode()))
        self.change('UPDATE clips SET stop=0 WHERE file=? AND id=?', 'b', 10)
        self.change('UPDATE animation_events SET seconds=10 WHERE file=? AND clip=? AND pos=?', 'b', 11, 3)
        report = self.cli('--audit')
        self.assertEqual(report['unsupported_reasons'], {
            'event outside clip or unsorted': 3,
            'nonlocal clip': 1,
            'zero-length clip': 2,
        })
        self.assertEqual(report['errors'], [])


class SnapshotTests(unittest.TestCase):
    def test_no_unitypy(self):
        subprocess.run([sys.executable, '-B', '-S', '-c',
                        "import sys, base_trace; assert 'UnityPy' not in sys.modules"],
                       cwd=Path(base.__file__).parent, check=True)

    def test_published_snapshot(self):
        dest = base.OUT / 'recovery'
        if not (dest / 'base_assets.sqlite3').exists() or not base.METADATA.exists():
            self.skipTest('Local DMM recovery snapshot unavailable')
        summary_text = (dest / base.SUMMARY).read_text(encoding='utf-8')
        csv_text = (dest / base.CSV).read_text(encoding='utf-8-sig')
        base.validate_no_local_paths(summary_text, base.SUMMARY)
        base.validate_no_local_paths(csv_text, base.CSV)
        report = json.loads(summary_text)
        rows = read_rows(dest)
        with base.snapshot() as (db, code, raw):
            expected, candidates = base.audit(db, code, raw)
            self.assertEqual(report, expected)
            self.assertEqual(report['version'], '4.6.4')
            self.assertEqual(report['catalog'], code['dmm_catalog'])
            self.assertEqual(report['metadata'], sha256(raw).hexdigest())
            counts = {(f, m): (clips, calls) for f, m, clips, calls in db.execute("""
                SELECT file,method,count(DISTINCT clip),count(*) FROM main.animation_events
                WHERE method<>'' GROUP BY file,method""")}
            any_edges = report['any_state_edges']
        self.assertEqual((report['base_files_with_controllers'], report['base_controllers'], report['total_clips']),
                         (25, 233, 918))
        self.assertEqual((report['total_events'], report['non_empty_events'], report['distinct_methods']),
                         (1302, 1302, 141))
        self.assertEqual((report['global_csharp_matched_calls'], report['unmatched_calls'], report['errors']),
                         (1302, 0, []))
        self.assertEqual(
            report['traced_default_entries'] + report['traced_trigger_paths'] + sum(report['unsupported_reasons'].values()),
            report['base_controllers'] + any_edges,
        )
        self.assertEqual(len(rows), len(counts))
        self.assertEqual(len(rows), len(candidates))
        for row, candidate in zip(rows, candidates):
            self.assertEqual(counts[row['file'], row['method']], (int(row['clips']), int(row['calls'])))
            for key, value in candidate.items():
                self.assertEqual(row[key], json.dumps(value) if isinstance(value, list) else str(value))
            self.assertTrue(all(base.safe_text(s) for s in json.loads(row['sample_text_args'])))

        with redirect_stdout(io.StringIO()) as out:
            base.main(['sharedassets56.assets', 'CommandPreviewWinCtrl'])
        traced = json.loads(out.getvalue())
        self.assertEqual((traced['file'], traced['machine_id'], traced['calls']), ('sharedassets56.assets', 8, 1))


if __name__ == '__main__':
    unittest.main()
