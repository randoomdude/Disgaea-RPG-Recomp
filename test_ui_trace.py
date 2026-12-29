"""Synthetic v31 and SQLite fixtures plus read-only consistency checks for the UI audit."""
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

import ui_trace as ui


def metadata():
    """A base, two script candidates and an unrelated type in the game assembly."""
    sections = [bytearray() for _ in range(31)]

    def string(text):
        index = len(sections[2])
        sections[2].extend(text.encode() + b'\0')
        return index

    types = [('Base', -1, ['Inherited', 'Both']), ('Panel', 100, ['Show', 'Show']),
             ('Peer', -1, ['Show', 'Both']), ('Other', -1, ['Global'])]
    for i, (name, parent, methods) in enumerate(types):
        sections[19].extend(struct.pack(
            '<16i8H2I', string(name), string('UI'), 100 + i, -1, parent, -1, -1, 0,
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
    with (dest / ui.CSV).open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames) != ui.COLUMNS:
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
        self.cat_bytes = b'fixture-catalog'
        self.cat = self.root / 'assetBundleList.txt'
        self.cat.write_bytes(self.cat_bytes)
        self.catalog = sha256(self.cat_bytes).hexdigest()
        self.enterContext(patch.multiple(ui, OUT=self.root, METADATA=self.dat, CATALOG_PATH=self.cat))
        code = dict(dmm_catalog=self.catalog, dmm_metadata_sha256=sha256(self.raw).hexdigest())
        (self.root / 'code.json').write_text(json.dumps(code))
        with closing(sqlite3.connect(self.root / 'extracted/metadata.sqlite3')) as db:
            db.executescript('CREATE TABLE types(id PRIMARY KEY,image,full_name);'
                             'CREATE TABLE methods(type_id,name);')
            meta = ui.metadata_extract.Metadata(self.raw)
            db.executemany('INSERT INTO types VALUES(?,?,?)',
                           [(i, meta.image[i], name) for i, name in enumerate(meta.names)])
            db.executemany('INSERT INTO methods VALUES(?,?)',
                           [(m[1], meta.string(m[0])) for m in meta.methods])
            db.commit()
        for name in ('ui_programs', 'static_assets', 'assets'):
            with closing(sqlite3.connect(self.dest / (name + '.sqlite3'))) as db:
                db.executescript(f"CREATE TABLE source(catalog); INSERT INTO source VALUES('{self.catalog}');")
                if name == 'assets':
                    db.executescript("""
                        CREATE TABLE scripts(bundle,assembly,class);
                        INSERT INTO scripts VALUES ('b','Assembly-CSharp','UI.Panel'),
                          ('b','Assembly-CSharp','UI.Peer'),('b','Assembly-CSharp','UI.Peer'),
                          ('b','Assembly-CSharp','Other'),('other','Assembly-CSharp','UI.Other'),
                          ('b','Wrong','UI.Other');
                    """)
                    continue
                db.execute('CREATE TABLE machines(bundle,id,name,program)')
                db.execute("INSERT INTO machines VALUES('b',-5,'A',?)", (zlib.compress(json.dumps(program()).encode()),))
                db.commit()
                if name == 'static_assets':
                    continue
                db.executescript("""
                    INSERT INTO machines SELECT bundle,6,'B',program FROM machines;
                    CREATE TABLE clips(bundle,id,name,fps,start,stop,looping);
                    INSERT INTO clips VALUES('b',10,'IdleClip',30,0,1,1),('b',11,'OpenClip',60,0,2,0);
                    CREATE TABLE events(bundle,clip,pos,seconds,method,int_arg,float_arg,text_arg,ref_file,ref_path);
                    INSERT INTO events VALUES
                      ('b',10,1,0.5,'Inherited',2,0,'ToKen_1',0,0),
                      ('b',10,0,0.5,'Show',1,0,'se_123',0,0),
                      ('b',10,2,1,'',0,0,'',0,0),
                      ('b',11,0,0,'Show',2,0,'cReDeNtiAl',0,0),
                      ('b',11,1,0.25,'Both',0,0,'payment',0,0),
                      ('b',11,2,1,'Global',0,0,'Password',0,0),
                      ('b',11,3,2,'Missing',0,0,'secret_data',0,0);
                """)

    def change(self, sql, name='ui_programs'):
        with closing(sqlite3.connect(self.dest / (name + '.sqlite3'))) as db:
            db.execute(sql)
            db.commit()

    def cli(self, *args):
        with redirect_stdout(io.StringIO()) as output:
            ui.main(args)
        return json.loads(output.getvalue())

    def test_audit_crosswalk(self):
        report = self.cli('--audit')
        self.assertEqual(report, json.loads((self.dest / ui.SUMMARY).read_text()))
        self.assertEqual(report['errors'], [])
        self.assertEqual(report['unsupported_reasons'], {})
        for key, count in dict(ui_bundles=1, ui_controllers=2, static_overlap_controllers=1,
                               total_events=7, non_empty_events=6, distinct_methods=5,
                               bundle_direct_matched_calls=3, bundle_inherited_only_calls=1,
                               bundle_matched_calls=4, global_csharp_matched_calls=5, unmatched_calls=1,
                               traced_default_entries=2, traced_trigger_paths=2, dispatched_calls=12,
                               automatic_exits=2, conditional_exits=2).items():
            self.assertEqual(report[key], count, key)
        rows = {r['method']: r for r in read_rows(self.dest)}
        show = rows['Show']
        self.assertEqual((show['clips'], show['calls'], show['global_csharp_declarations']), ('2', '2', '3'))
        self.assertEqual(json.loads(show['bundle_direct_classes']), ['UI.Panel', 'UI.Peer'])
        self.assertEqual(json.loads(show['sample_int_args']), [1, 2])
        self.assertEqual(json.loads(show['sample_text_args']), ['se_123'])
        self.assertEqual(json.loads(rows['Both']['bundle_direct_classes']), ['UI.Peer'])
        self.assertEqual(json.loads(rows['Both']['bundle_inherited_classes']), ['UI.Panel'])
        self.assertEqual(json.loads(rows['Inherited']['bundle_inherited_classes']), ['UI.Panel'])
        self.assertEqual(rows['Global']['bundle_direct_classes'], '[]')
        self.assertTrue(all(r['sample_text_args'] == '[]' for k, r in rows.items() if k != 'Show'))
        self.assertFalse(ui.safe_text('A' * 24))
        before = (self.dest / ui.CSV).read_bytes()
        self.assertEqual(self.cli('--audit'), report)
        self.assertEqual((self.dest / ui.CSV).read_bytes(), before)

    def test_trace_cli_and_ambiguity(self):
        default = self.cli('b', '--machine', '-5')
        self.assertEqual((default['machine_name'], default['next_state'], default['duration']), ('A', 'Open', .5))
        self.assertEqual([(e['frame'], e['seconds'], e['method']) for e in default['events']],
                         [(15, .25, 'Show'), (15, .25, 'Inherited')])
        self.assertIsNone(default['events'][1]['text'])
        opened = self.cli('b', 'Go', '--machine', 'B', '--at-exit', '--follow', 'Close')
        self.assertEqual((opened['machine_id'], opened['state'], opened['next_state']), (6, 'Open', 'Idle'))
        self.assertEqual(opened['events'][-1]['seconds'], 1)
        for args in [('b',), ('b', 'Go', '--machine', 'A'), ('b', '--machine', 'no'),
                     ('b', '--machine', 'A', '--follow', 'Close'), ('b', '--audit')]:
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                ui.main(args)
        self.change("UPDATE machines SET name='A'")
        with ui.snapshot() as (db, _, _), self.assertRaisesRegex(ui.Unsupported, 'ambiguous'):
            ui.trace(db, 'b', machine='A')

    def test_reject_drift_before_publication(self):
        self.cat.write_bytes(b'tampered-catalog')
        with self.assertRaisesRegex(ValueError, 'Catalog file digest'):
            ui.main(['--audit'])
        self.cat.write_bytes(self.cat_bytes)
        for name in ('ui_programs', 'assets', 'static_assets'):
            self.change("UPDATE source SET catalog='bad'", name)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'Catalog digest'):
                ui.main(['--audit'])
            self.change(f"UPDATE source SET catalog='{self.catalog}'", name)
        self.dat.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'Metadata digest'):
            ui.main(['--audit'])
        self.dat.write_bytes(self.raw)
        self.change("UPDATE machines SET bundle='wrong'", 'static_assets')
        with self.assertRaisesRegex(ValueError, 'Static controller'):
            ui.main(['--audit'])
        self.change("UPDATE machines SET bundle='b',id=9", 'static_assets')
        with self.assertRaisesRegex(ValueError, 'Static controller'):
            ui.main(['--audit'])
        self.assertFalse((self.dest / ui.CSV).exists())
        self.assertFalse((self.dest / ui.SUMMARY).exists())

    def test_metadata_index_and_read_only(self):
        with ui.snapshot() as (db, _, _):
            for schema in ('main', 'assets', 'static', 'meta'):
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute(f'CREATE TABLE {schema}.invalid(x)')
        for table, field in [('methods', 'name'), ('types', 'full_name')]:
            with closing(sqlite3.connect(self.root / 'extracted/metadata.sqlite3')) as db:
                db.execute(f"UPDATE {table} SET {field}='stale'")
                db.commit()
            with self.assertRaisesRegex(ValueError, 'Callback ' + table[:-1]):
                ui.main(['--audit'])

    def test_incomplete_or_failed_audit_preserves_published_pair(self):
        self.cli('--audit')
        paths = [self.dest / name for name in (ui.CSV, ui.SUMMARY)]
        before = [path.read_bytes() for path in paths]
        with patch.object(ui, 'CATALOG_464', self.catalog), self.assertRaisesRegex(ValueError, 'Incomplete'):
            ui.main(['--audit'])
        real_audit = ui.audit

        def mutating_audit(*args, **kwargs):
            result = real_audit(*args, **kwargs)
            self.cat.write_bytes(b'mutated-mid-audit')
            return result

        with patch.object(ui, 'audit', side_effect=mutating_audit), \
                self.assertRaisesRegex(ValueError, 'Snapshot changed during audit'):
            ui.main(['--audit'])
        self.cat.write_bytes(self.cat_bytes)
        self.assertEqual([path.read_bytes() for path in paths], before)
        original = Path.replace

        def interrupt(path, target):
            if path.name == ui.SUMMARY and target == paths[1]:
                raise OSError('interrupted publication')
            return original(path, target)

        self.change("UPDATE events SET method='Changed'")
        with patch.object(Path, 'replace', interrupt), self.assertRaisesRegex(OSError, 'interrupted'):
            ui.main(['--audit'])
        self.assertEqual([path.read_bytes() for path in paths], before)
        self.assertFalse(list(self.dest.glob('*.bak')))

    def test_unsupported_entries(self):
        with ui.snapshot() as (db, _, _):
            for reason in ('multiple layers', 'blend tree', 'dynamic clock', 'multiple exits',
                           'external state', 'missing clip', 'non-trigger condition', 'nonlocal clip'):
                p = program()
                ctrl = p['m_Controller']
                sm = ui.machine_data(p)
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
                    p['m_AnimationClips'][0]['m_PathID'] = 999
                elif reason == 'nonlocal clip':
                    p['m_AnimationClips'][0]['m_FileID'] = 1
                else:
                    ctrl['m_Values']['data']['m_ValueArray'][0]['m_Type'] = 4
                with self.subTest(reason=reason), self.assertRaisesRegex(ui.Unsupported, reason):
                    ui.run(db, 'b', p, 'Go' if reason == 'non-trigger condition' else None, True)
        self.change('UPDATE clips SET stop=0 WHERE id=10')
        self.change('UPDATE events SET seconds=10 WHERE clip=11 AND pos=3')
        report = self.cli('--audit')
        self.assertEqual(report['unsupported_reasons'],
                         {'zero-length clip': 2, 'event outside clip or unsorted': 2})
        self.assertEqual(report['dispatched_calls'], 0)


class SnapshotTests(unittest.TestCase):
    def test_no_unitypy(self):
        subprocess.run([sys.executable, '-B', '-S', '-c',
                        "import sys, ui_trace; assert 'UnityPy' not in sys.modules"],
                       cwd=Path(ui.__file__).parent, check=True)

    def test_published_snapshot(self):
        dest = ui.OUT / 'recovery'
        if not (dest / 'ui_programs.sqlite3').exists() or not ui.METADATA.exists():
            self.skipTest('Local DMM recovery snapshot unavailable')
        report = json.loads((dest / ui.SUMMARY).read_text())
        rows = read_rows(dest)
        with ui.snapshot() as (db, code, raw):
            expected, candidates = ui.audit(db, code, raw)
            self.assertEqual(report, expected)
            self.assertEqual(report['catalog'], code['dmm_catalog'])
            self.assertEqual(report['metadata'], sha256(raw).hexdigest())
            counts = {(b, m): (clips, calls) for b, m, clips, calls in db.execute("""
                SELECT bundle,method,count(DISTINCT clip),count(*) FROM main.events
                WHERE method<>'' GROUP BY bundle,method""")}
        self.assertEqual((report['ui_bundles'], report['ui_controllers'], report['static_overlap_controllers']),
                         (3426, 7376, 3))
        self.assertEqual((report['total_events'], report['non_empty_events'], report['distinct_methods']),
                         (32119, 32100, 167))
        self.assertEqual(report['errors'], [])
        self.assertEqual(len(rows), len(counts))
        self.assertEqual(len(rows), len(candidates))
        for row, candidate in zip(rows, candidates):
            self.assertEqual(counts[row['bundle'], row['method']], (int(row['clips']), int(row['calls'])))
            for key, value in candidate.items():
                self.assertEqual(row[key], json.dumps(value) if isinstance(value, list) else str(value))
            self.assertTrue(all(ui.safe_text(s) for s in json.loads(row['sample_text_args'])))


if __name__ == '__main__':
    unittest.main()
