"""Exercise the binary codec, standalone interpreter, and publication boundary."""
from contextlib import closing
from copy import deepcopy
import getpass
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
import zlib

import recover_animator_runtime as runtime


RECOVERY = runtime.OUT / 'recovery'
TARGET = RECOVERY / 'animator_runtime'


class PrivacyTests(unittest.TestCase):
    def test_clean_import(self):
        subprocess.run([sys.executable, '-B', '-c',
                        "import sys, recover_animator_runtime; "
                        "assert not any(m.split('.')[0] == 'UnityPy' for m in sys.modules)"], check=True)

    def test_paths(self):
        roots = ('etc home Users usr lib bin sbin srv var tmp opt root mnt workspace private '
                 'Volumes System Applications Library').split()
        for path in [r'C:\stuff', 'Z:/stuff', r'\\server\share', '//server/share', 'file:///stuff',
                     'FILE://pc/f', '/other/f', *('embedded/' + root + '/data' for root in roots)]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                runtime.validate_text(path, set())
        runtime.validate_text('prefabs/characters/unit', set())

    def test_filtered_keys_and_values(self):
        runtime.validate_json({'dll_sha256': 'abc'}, set())
        for value in ('other_dll_sha256', 'HashSet', 'gameguard', 'Org.BouncyCastle', 'App.Fuji.Dmm',
                      'Unagi.Payment', 'key', 'auth', 'login', 'secret', 'token', 'password',
                      'encrypt', 'license', 'crypt', 'sign', 'cert', 'payment', 'session'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                runtime.validate_json({'a': [{value: 0}]}, set())
            with self.subTest(value=value), self.assertRaises(ValueError):
                runtime.validate_json({'dll_sha256': [{'a': value}]}, set())
        with self.assertRaises(ValueError):
            runtime.validate_json({'dll_sha256': 'dll_sha256'}, set())

    def test_all_username_sources(self):
        with patch.object(Path, 'home', return_value=Path('Alice')), \
                patch.dict(os.environ, USERNAME='Bob', USER='Jo'), \
                patch.object(getpass, 'getuser', return_value='X'):
            for text in ('aALICEb', 'abobb', 'a_JO_B', '_x_', 'X'):
                with self.subTest(text=text), self.assertRaises(ValueError):
                    runtime.validate_json({'a': [text]})
            runtime.validate_text('joined extra Éjo2')
        with patch.object(getpass, 'getuser', side_effect=OSError), \
                patch.dict(os.environ, USERNAME='Frog'):
            self.assertIsNone(runtime.safe_getpass_user())
            with self.assertRaises(ValueError):
                runtime.validate_text('afROGz')

    def test_recursive_strict_comparison(self):
        for other in (False, 0.0, None, '0'):
            self.assertFalse(runtime.identical({'a': [[0]]}, {'a': [[other]]}))
        self.assertFalse(runtime.identical([0], [0, 0]))
        self.assertFalse(runtime.identical({'a': 0}, {'a': 0, 'b': 1}))
        self.assertTrue(runtime.identical({'a': 0, 'b': []}, {'b': [], 'a': 0}))


def wrap(**fields):
    return {'data': fields}


def edge(event=None, dest=0, **changes):
    conditions = [] if event is None else [wrap(m_ConditionMode=1, m_EventID=event)]
    e = dict(m_DestinationState=dest, m_HasExitTime=event is None, m_HasFixedDuration=True,
             m_ExitTime=1, m_TransitionDuration=0, m_TransitionOffset=0,
             m_ConditionConstantArray=conditions)
    e.update(changes)
    return wrap(**e)


def state(*exits, **changes):
    node = wrap(m_ClipID=0, m_CycleOffset=0, m_ChildIndices=[])
    s = dict(m_NameID=1, m_Speed=2, m_CycleOffset=0, m_TimeParamID=0, m_SpeedParamID=0,
             m_CycleOffsetParamID=0, m_BlendTreeConstantArray=[wrap(m_NodeArray=[node])],
             m_TransitionConstantArray=list(exits))
    s.update(changes)
    return wrap(**s)


CLIP_ID = -(2**60 + 3)


def program(*states, any_edges=(), selectors=(), layers=1, file=0, path=CLIP_ID, default=0):
    m = wrap(m_DefaultState=default, m_SelectorStateConstantArray=list(selectors),
             m_AnyStateTransitionConstantArray=list(any_edges),
             m_StateConstantArray=list(states or (state(),)))
    ctrl = dict(m_LayerArray=[{}] * layers, m_StateMachineArray=[m],
                m_Values=wrap(m_ValueArray=[dict(m_ID=n, m_Type=9) for n in (2, 3)]))
    return dict(m_Controller=ctrl, m_TOS=[[1, 'Idle'], [2, 'Start'], [3, 'End']],
                m_AnimationClips=[dict(m_FileID=file, m_PathID=path)])


def database(domain):
    db = sqlite3.connect(':memory:')
    group, table = ('file', 'animation_events') if domain == 'base' else ('bundle', 'events')
    db.executescript(f'''
        CREATE TABLE machines({group},id,name,program);
        CREATE TABLE clips({group},id,name,fps,start,stop,looping);
        CREATE TABLE {table}({group},clip,pos,seconds,method,int_arg,float_arg,text_arg,
                             ref_file,ref_path,options);
    ''')
    return db


class CompiledTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.stage = Path(temp.name)
        cls.dll = runtime.compile_runtime(cls.stage)

    def setUp(self):
        self.archive = self.stage / runtime.ARCHIVE
        self.dbs = {d: database(d) for d in runtime.DATABASES}
        for db in self.dbs.values():
            self.addCleanup(db.close)
        self.serial = 0

    def add(self, domain, *programs, name=None, times=(0, 0, 1), methods=None,
            fps=30, start=0, stop=1, text='', clip=True, label='Idle'):
        self.serial += 1
        db = self.dbs[domain]
        name = name or f'item{self.serial}'
        for idx, p in enumerate(programs):
            db.execute('INSERT INTO machines VALUES (?,?,?,?)',
                       (name, idx, label, zlib.compress(json.dumps(p).encode())))
        if not clip:
            return
        db.execute('INSERT INTO clips VALUES (?,?,?,?,?,?,?)', (name, CLIP_ID, label, fps, start, stop, 1))
        table = 'animation_events' if domain == 'base' else 'events'
        for pos, t in enumerate(times):
            method = 'Call' if methods is None else methods[pos]
            db.execute(f'INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                       (name, CLIP_ID, pos, t, method, -10, 1.5, text, -3, 2**60 + 1, 0))

    def run_archive(self):
        with self.archive.open('wb') as f:
            self.redactions = runtime.Archive(f, set()).write(self.dbs)
        result = runtime.run_runtime(self.dll, self.archive)
        self.assertEqual(result['roundtrip_bytes'], self.archive.stat().st_size)
        self.assertEqual(result['errors'], [])
        return result

    def test_roundtrip_and_exits(self):
        p = program(state(edge(dest=1, m_TransitionDuration=.5)), state(edge(3)),
                    any_edges=[edge(2, 1, m_HasExitTime=True)])
        self.add('battle', p, name='prefabs/characters/one')
        self.add('battle', p, name='command', methods=['First', '', 'Last'])
        self.add('battle', p, p)
        self.add('ui', p, label='あ' * 100)
        self.add('base', p)
        report = self.run_archive()
        battle = report['battle']
        self.assertEqual(battle['skipped'], {'multiple controllers': 1})
        self.assertEqual(battle['character_executed'], 1)
        self.assertEqual(battle['command_executed'], 1)
        self.assertEqual(battle['callbacks'], {'First': 1, 'Last': 1, 'Call': 3})
        for d in ('battle', 'ui', 'base'):
            self.assertEqual(report[d]['automatic_exits'], 1)
            self.assertEqual(report[d]['conditional_exits'], 1)
        for d in ('ui', 'base'):
            self.assertEqual(report[d]['traced_default_entries'], 1)
            self.assertEqual(report[d]['traced_trigger_paths'], 1)
            self.assertEqual(report[d]['dispatched_calls'], 6)
        self.assertEqual(report['total_dispatched'], 17)
        self.assertIn(struct.pack('<q', CLIP_ID), self.archive.read_bytes())

    def test_redactions_retain_trigger_and_callback_identity(self):
        p = program(any_edges=[edge(2), edge(3)])
        p['m_TOS'][1:] = [[2, 'secretA'], [3, 'secretB']]
        self.add('ui', p, name='secretC', label='secretD', text='secretE',
                 methods=['secretF', '', 'secretG'])
        report = self.run_archive()
        self.assertNotIn(b'secret', self.archive.read_bytes())
        self.assertEqual(self.redactions, dict(bundle=1, names=2, controller=1, clip=1, text=3, method=2))
        self.assertEqual(report['ui']['distinct_methods'], 2)
        self.assertEqual(report['ui']['traced_trigger_paths'], 2)
        self.assertEqual(report['total_dispatched'], 6)

    def test_any_state_reasons(self):
        self.add('ui', program(any_edges=[edge(), edge(2)]))
        self.add('ui', program(any_edges=[edge(2), edge(2)]))
        self.add('ui', program(any_edges=[edge(2, m_HasExitTime=True, m_ExitTime=.5)]))
        self.add('ui', program(any_edges=[edge(2, m_TransitionOffset=.1)]))
        self.add('ui', program(any_edges=[edge(4)]))
        self.add('ui', program(any_edges=[edge(2)], layers=2))
        self.add('ui', program(layers=0))
        self.add('ui', program(selectors=[wrap(m_IsEntry=True, m_TransitionConstantArray=[])]))
        self.add('battle', program(any_edges=[edge(2), edge()]), name='prefabs/characters/two')
        report = self.run_archive()
        self.assertEqual(report['battle']['character_attempts'], 0)
        self.assertEqual(report['battle']['skipped'], {'compound trigger': 1})
        self.assertEqual(report['ui']['unsupported_reasons'], {
            'unconditional AnyState': 1, 'competing unconditional AnyState': 1,
            'missing or ambiguous trigger': 2, 'nonstandard trigger exit time': 1,
            'delayed or blended trigger': 1, 'non-trigger condition': 1,
            'multiple layers': 2, 'empty controller': 1, 'ambiguous entry selector': 1})

    def test_exit_validation_and_precedence(self):
        self.add('base', program(state(edge(), edge())))
        self.add('base', program(state(edge(m_HasFixedDuration=False))))
        self.add('base', program(state(edge(m_ExitTime=.9))))
        self.add('base', program(state(edge(2, m_HasExitTime=True))))
        self.add('base', program(state(edge(4))))
        self.add('base', program(state(edge(dest=10))))
        self.add('base', program(state(m_Speed=0)))
        self.add('base', program(state(m_BlendTreeConstantArray=[])))
        self.add('base', program(file=1, path=0))
        self.add('ui', program(file=1, path=0))
        self.add('ui', program(state(m_BlendTreeConstantArray=[]),
                                any_edges=[edge(2, m_TransitionDuration=.25)]))
        report = self.run_archive()
        self.assertEqual(report['base']['unsupported_reasons'], {
            'multiple exits': 1, 'relative or offset exit': 1, 'nonstandard exit time': 1,
            'complex conditional exit': 1, 'non-trigger condition': 1, 'external state': 1,
            'dynamic clock': 1, 'missing clip': 1, 'nonlocal clip': 1})
        self.assertEqual(report['ui']['unsupported_reasons'], {'missing clip': 3})

    def test_clip_validation_and_all_or_nothing_dispatch(self):
        for d in runtime.DATABASES:
            for times in [(0, .5, .49), (-.1,), (.5, 1.00002), (float('inf'),)]:
                self.add(d, program(), times=times)
            self.add(d, program(), clip=False)
            self.add(d, program(), stop=0)
            self.add(d, program(), fps=-1)
            self.add(d, program(), start=.1)
            self.add(d, program(), times=(0, 1.000009))
        report = self.run_archive()
        self.assertEqual(report['total_dispatched'], 6)
        self.assertEqual(report['battle']['skipped'], {
            'event outside clip or unsorted': 4, 'unsupported clip range': 4})
        for d in ('ui', 'base'):
            self.assertEqual(report[d]['unsupported_reasons'], {
                'event outside clip or unsorted': 4, 'missing clip': 1,
                'zero-length clip': 1, 'unsupported clip range': 2})

    def test_blend_nodes_and_nonfinite_clocks(self):
        child = wrap(m_ClipID=0, m_CycleOffset=0, m_ChildIndices=[1])
        tree = wrap(m_NodeArray=[child])
        for d in ('ui', 'base'):
            self.add(d, program(state(m_BlendTreeConstantArray=[tree])))
            self.add(d, program(state(m_BlendTreeConstantArray=[tree, tree])))
            self.add(d, program(state(m_Speed=float('nan'))))
            self.add(d, program(state(m_TimeParamID=2)))
            self.add(d, program(), stop=float('nan'))
            self.add(d, program(), times=(0, float('nan')))
        self.add('battle', program(state(m_BlendTreeConstantArray=[tree])))
        report = self.run_archive()
        self.assertEqual(report['battle']['command_executed'], 1)
        for d in ('ui', 'base'):
            self.assertEqual(report[d]['unsupported_reasons'], {
                'blend tree': 2, 'dynamic clock': 2, 'unsupported clip range': 1,
                'event outside clip or unsorted': 1})

    def test_malformed_archive(self):
        self.add('battle', program(), name='tiny')
        self.run_archive()
        data = self.archive.read_bytes()
        for bad in (data[:3], data[:-1], data + b'X', b'Z' + data[1:], data[:5] + b'\x02' + data[6:],
                    data[:6] + b'\xff' * 4 + data[10:], data.replace(b'tiny', b'\xffiny'),
                    data[:15] + b'\x02' + data[16:]):
            self.archive.write_bytes(bad)
            with self.assertRaisesRegex(ValueError, 'rejected'):
                runtime.run_runtime(self.dll, self.archive)

    def test_strict_parity_gate(self):
        self.add('ui', program(layers=0))
        report = self.run_archive()
        expected = {d: report[d] for d in runtime.DATABASES}
        self.assertEqual(runtime.run_runtime(self.dll, self.archive, expected), report)
        for value in (False, 1.0, 2):
            wrong = deepcopy(expected)
            wrong['ui']['unsupported_reasons']['empty controller'] = value
            with self.assertRaisesRegex(ValueError, 'parity'):
                runtime.run_runtime(self.dll, self.archive, wrong)


class PublicationTests(unittest.TestCase):
    def test_atomic_rollback_and_archive_gate(self):
        with TemporaryDirectory() as directory:
            recovery = Path(directory)
            target = recovery / 'animator_runtime'
            target.mkdir()
            stage = recovery / 'stage'
            stage.mkdir()
            for name in runtime.ARTIFACTS:
                (stage / name).write_bytes(b'{}')
                (target / name).write_bytes(b'old')
            (recovery / runtime.SUMMARY).write_bytes(b'prior')
            summary = {'dll_sha256': runtime.digest(stage / runtime.DLL)}
            archive = stage / runtime.ARCHIVE
            archive.touch()
            with self.assertRaisesRegex(ValueError, 'still present'):
                runtime.publish(stage, recovery, summary)
            archive.unlink()
            replace = Path.replace

            def interrupt(path, dest):
                if path == stage / runtime.SUMMARY:
                    raise OSError('publication interrupted')
                return replace(path, dest)

            with patch.object(Path, 'replace', interrupt), self.assertRaisesRegex(OSError, 'interrupted'):
                runtime.publish(stage, recovery, summary)
            self.assertEqual((recovery / runtime.SUMMARY).read_bytes(), b'prior')
            self.assertEqual({p.name for p in target.iterdir()}, set(runtime.ARTIFACTS))
            for path in target.iterdir():
                self.assertEqual(path.read_bytes(), b'old')
            self.assertEqual(list(recovery.rglob('*.bak')), [])

    def test_changed_pins_abort_before_publication(self):
        before = dict(pins=dict(catalog='x', metadata='y'), expected={})
        after = deepcopy(before)
        after['pins']['ui'] = 'changed'
        totals = dict(total_controllers=14430, total_clips=64959, total_events=428882,
                      total_dispatched=402341)
        with TemporaryDirectory() as temp:
            out = Path(temp)
            (out / 'recovery').mkdir()
            with patch.object(runtime, 'read_pins', side_effect=[before, after]), \
                    patch.object(runtime, 'compile_runtime', return_value=Path(__file__)), \
                    patch.object(runtime, 'write_archive', side_effect=lambda p, _: p.touch() or {}), \
                    patch.object(runtime, 'run_runtime', return_value=totals), \
                    patch.object(runtime, 'publish_atomic_set') as publish:
                with self.assertRaisesRegex(ValueError, 'inputs changed'):
                    runtime.build(out)
                publish.assert_not_called()
            self.assertEqual(list((out / 'recovery').iterdir()), [])


@unittest.skipUnless((runtime.OUT / 'code.json').exists() and runtime.CATALOG_PATH.exists()
                     and runtime.METADATA.exists(), 'Local snapshot required')
class LiveSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.recovery = cls.root / 'recovery'
        cls.recovery.mkdir()
        shutil.copyfile(runtime.OUT / 'code.json', cls.root / 'code.json')
        for domain, filename in runtime.DATABASES.items():
            for name in (filename, domain + '_trace_summary.json'):
                shutil.copyfile(RECOVERY / name, cls.recovery / name)

    def test_snapshot_and_reproducible_build(self):
        publish = runtime.publish_atomic_set

        def verify_staged(pairs):
            self.assertEqual(len(pairs), 7)
            for path, _ in pairs:
                self.assertFalse((path.parent / runtime.ARCHIVE).exists())
            publish(pairs)

        with patch.object(runtime, 'publish_atomic_set', verify_staged):
            report = runtime.build(self.root)
        rebuilt = self.recovery / 'animator_runtime'
        self.assertEqual(runtime.digest(rebuilt / runtime.DLL), report['dll_sha256'])
        with TemporaryDirectory() as second:
            dll = runtime.compile_runtime(Path(second))
            self.assertEqual(runtime.digest(dll), report['dll_sha256'])
        self.assertEqual(report['parity_mismatches'], 0)
        self.assertEqual(report['errors'], [])
        self.assertEqual(report['roundtrip_bytes'], 47147252)
        self.assertEqual(report['redacted_by_field'], {
            'bundle': 636, 'clip': 11, 'controller': 22, 'method': 7, 'names': 46, 'text': 3})
        self.assertEqual((report['redacted_strings'], report['distinct_redactions']), (725, 679))
        self.assertEqual([report['total_' + k] for k in ('controllers', 'clips', 'events', 'dispatched')],
                         [14430, 64959, 428882, 402341])
        for target in (rebuilt, TARGET):
            self.assertEqual({p.name for p in target.iterdir()}, set(runtime.ARTIFACTS))
            self.assertEqual(runtime.digest(target / runtime.DLL), report['dll_sha256'])
            self.assertEqual((target / 'verified.json').read_bytes(),
                             (target.parent / runtime.SUMMARY).read_bytes())
            self.assertTrue(runtime.identical(json.loads((target / 'verified.json').read_bytes()), report))
            for path in target.glob('*.json'):
                runtime.validate_json(json.loads(path.read_bytes()))
            for path in target.glob('*.cs'):
                runtime.validate_text(path.read_text('utf-8'))
            self.assertEqual((target / runtime.SOURCES[0]).read_text('utf-8'), runtime.RUNTIME)
            self.assertEqual((target / runtime.SOURCES[1]).read_bytes(),
                             (runtime.TEMPLATES / (runtime.SOURCES[1] + '.in')).read_bytes())
        battle = report['battle']
        trace = json.loads((RECOVERY / 'battle_trace_summary.json').read_bytes())
        self.assertEqual(battle, dict(**trace['counts'], skipped=trace['skipped'], callbacks=trace['callbacks']))
        self.assertEqual(battle['skipped'], {'multiple controllers': 8})
        for domain, counts in [('ui', (7376, 22754, 32119, 3309, 5773, 1881, 2989, 52, 7004, 3031, 16)),
                               ('base', (233, 918, 1302, 731, 169, 673, 413, 43, 1963, 122, 8))]:
            actual = report[domain]
            trace = json.loads((RECOVERY / (domain + '_trace_summary.json')).read_bytes())
            self.assertEqual(actual['unsupported_reasons'], trace['unsupported_reasons'])
            fields = ('controllers', 'clips', 'events', 'any_state_edges', 'traced_default_entries',
                      'traced_trigger_paths', 'automatic_exits', 'conditional_exits', 'dispatched_calls',
                      'unsupported')
            self.assertEqual((*[actual[k] for k in fields], len(actual['unsupported_reasons'])), counts)

    def test_catalog_metadata_and_code_drift(self):
        code = self.root / 'code.json'
        for values in (dict(catalog=code), dict(metadata=code)):
            with self.assertRaisesRegex(ValueError, 'snapshot pin'):
                runtime.read_pins(self.root, **values)
        original = code.read_bytes()
        try:
            for field in ('version', 'dmm_catalog', 'dmm_metadata_sha256'):
                data = json.loads(original)
                data[field] = 'changed'
                code.write_text(json.dumps(data), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'snapshot pin'):
                    runtime.read_pins(self.root)
        finally:
            code.write_bytes(original)

    def test_source_and_trace_drift(self):
        for domain, filename in runtime.DATABASES.items():
            trace = self.recovery / (domain + '_trace_summary.json')
            original = trace.read_bytes()
            try:
                trace.write_text(json.dumps(dict(json.loads(original), catalog='changed')), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, domain + ' trace pin'):
                    runtime.read_pins(self.root)
            finally:
                trace.write_bytes(original)
            path = self.recovery / filename
            column = dict(battle='catalog', ui='version', base='metadata')[domain]
            try:
                with closing(sqlite3.connect(path)) as db:
                    db.execute(f"UPDATE source SET {column}='changed'")
                    db.commit()
                with self.assertRaisesRegex(ValueError, domain + ' source pin'):
                    runtime.read_pins(self.root)
            finally:
                shutil.copyfile(RECOVERY / filename, path)


if __name__ == '__main__':
    unittest.main()
