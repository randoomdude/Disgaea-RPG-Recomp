"""Synthetic and installed-catalog checks for recover_media_and_ui."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zlib

import recover_media_and_ui as media


class RecoveryTests(unittest.TestCase):
    def test_catalog_and_bundle_rejection(self):
        raw = b'catalog'
        code = {'dmm_catalog': media.sha(raw)}
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript(media.COMMON)
            db.execute("INSERT INTO source VALUES('stale','1')")
            with self.assertRaisesRegex(ValueError, 'Catalog digest'):
                media.verify_catalog(raw, code, db)
            with self.assertRaisesRegex(ValueError, 'Catalog digest'):
                media.verify_catalog(raw + b'!', code)
        with tempfile.TemporaryDirectory() as tmp, patch.object(media, 'ROOT', Path(tmp)), \
                patch.object(media.UnityPy, 'load') as load:
            (Path(tmp) / 'test').write_bytes(b'fixture')
            for name, digest, error in [('test', media.sha(b'other'), 'digest mismatch'),
                                        ('test', media.sha(b'fixture'), 'Not UnityFS'),
                                        ('../outside', '', 'Unsafe')]:
                with self.assertRaisesRegex(ValueError, error):
                    media.load_bundle(name, digest)
            load.assert_not_called()

    def test_sprite_columns_and_reference(self):
        d = dict(m_Name='tile', m_Rect=dict(x=-1.5, y=2, width=3, height=4),
                 m_Pivot=dict(x=0.25, y=0.75), m_Border=dict(x=5, y=6, z=7, w=8),
                 m_PixelsToUnits=100, m_RD=dict(texture=dict(m_FileID=2, m_PathID=-2**62)))
        row = media.sprite_row('atlas/test', 9, d)
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript(media.MEDIA)
            db.execute('INSERT INTO sprites VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', row)
            self.assertEqual(db.execute('SELECT rect_x,rect_y,rect_w,rect_h,pivot_x,pivot_y,'
                                        'border_l,border_b,border_r,border_t,pixels_to_units,'
                                        'texture_file_id,texture_path_id FROM sprites').fetchone(),
                             (-1.5, 2, 3, 4, .25, .75, 5, 6, 7, 8, 100, 2, -2**62))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('INSERT INTO sprites VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', row)

    def test_classification(self):
        for kind in ('tmp_sdf', 'legacy'):
            self.assertEqual(media.category('fonts/a', {'fonts': [('fonts/a', 1, 'a', kind)]}), kind)
        self.assertEqual(media.category('fonts/b', {'sprites': [1], 'textures': [1]}), 'color_grade')
        with self.assertRaises(ValueError):
            media.category('fonts/b', {'textures': [1]})
        self.assertEqual(media.category('animations/empty', {}), 'animations')

    def test_text_preserves_empty_and_opaque_fields(self):
        key = ('text/a', 3)
        text = '  日本語\r\n'
        script = dict(m_Name='a', m_Script=text.encode())
        self.assertEqual(list(media.text_rows(key, 'TextAsset', script))[0][-1], text)
        data = dict(m_Name='a', contents=[dict(guid='a', text=''), dict(guid='b', text='a+/=')])
        self.assertEqual([r[-3:] for r in media.text_rows(key, 'MonoBehaviour', data)],
                         [(0, 'a', ''), (1, 'b', 'a+/=')])

    def test_empty_and_multiple_machines(self):
        rows = defaultdict(list)
        controller = dict(m_StateMachineArray=[], m_Values={'data': {'m_ValueArray': []}},
                          m_DefaultValues={'data': {}})
        tree = dict(m_Name='same', m_Controller=controller, m_TOS=[])
        for path_id in (1, 2):
            media.controller_rows(rows, ('animations/a', path_id), tree)
        self.assertEqual(len(rows['machines']), 2)
        self.assertEqual(json.loads(zlib.decompress(rows['machines'][0][-1])), tree)
        self.assertFalse(rows['states'] or rows['transitions'] or rows['parameters'])
        ui = {row[:2] for row in rows['machines']}
        counts = {'animations/a': 2, 'battle': 1}
        battle = {('battle', 1)}
        report = media.reconcile(counts, battle, ui, ui)
        self.assertEqual((report['total_controllers_recovered'], report['overlaps']), (3, 2))
        self.assertEqual(media.reconcile({}, set(), set(), set())['total_controllers_recovered'], 0)
        for wrong in (ui | battle, {('animations/a', 1)}, {('animations/a', 1), ('b', 2)}):
            with self.assertRaises(ValueError):
                media.reconcile(counts, battle, wrong, set())

    def test_reconcile_rejects_static_only_controller(self):
        expected = {'animations/only_static': 1, 'battle': 1}
        battle = {('battle', 1)}
        static_only = {('animations/only_static', 1)}
        with self.assertRaisesRegex(ValueError, 'Controller mismatch'):
            media.reconcile(expected, battle, set(), static_only)

    def test_two_distinct_nonempty_controllers_in_one_bundle(self):
        def make_controller(name, param_name, param_id, state_names, speed):
            tos = [(param_id, param_name)]
            state_constants = []
            for idx, sname in enumerate(state_names):
                sid = 1000 + idx
                fid = 2000 + idx
                tos.append((sid, sname))
                tos.append((fid, f'Base Layer.{sname}'))
                edges = ([{'data': {'m_DestinationState': 1 - idx, 'm_ConditionConstantArray': []}}]
                         if len(state_names) > 1 else [])
                state_constants.append({'data': {
                    'm_NameID': sid,
                    'm_FullPathID': fid,
                    'm_Speed': speed + idx,
                    'm_Loop': idx == 0,
                    'm_TransitionConstantArray': edges,
                }})
            return dict(
                m_Name=name,
                m_TOS=tos,
                m_Controller=dict(
                    m_Values={'data': {'m_ValueArray': [
                        {'m_ID': param_id, 'm_Type': 1, 'm_Index': 0},
                    ]}},
                    m_DefaultValues={'data': {
                        'm_FloatValues': [1.5],
                        'm_IntValues': [],
                        'm_BoolValues': [],
                    }},
                    m_StateMachineArray=[{'data': {
                        'm_DefaultState': 0,
                        'm_StateConstantArray': state_constants,
                        'm_AnyStateTransitionConstantArray': [
                            {'data': {'m_DestinationState': 0}},
                        ],
                        'm_SelectorStateConstantArray': [
                            {'data': {'m_IsEntry': True, 'm_TransitionConstantArray': [
                                {'data': {'m_Destination': 0}},
                            ]}},
                            {'data': {'m_IsEntry': False, 'm_TransitionConstantArray': [
                                {'data': {'m_Destination': 1}},
                            ]}},
                        ],
                    }}],
                ),
            )

        bundle = 'ui/shared_bundle'
        c1 = make_controller('CtrlA', 'SpeedA', 101, ['Idle', 'Run'], 1.0)
        c2 = make_controller('CtrlB', 'SpeedB', 202, ['Open', 'Close'], 2.0)
        rows = defaultdict(list)
        media.controller_rows(rows, (bundle, 10), c1)
        media.controller_rows(rows, (bundle, 20), c2)

        self.assertEqual([r[:3] for r in rows['machines']], [(bundle, 10, 'CtrlA'), (bundle, 20, 'CtrlB')])
        self.assertEqual(len(rows['parameters']), 2)
        self.assertEqual([(r[1], r[3], r[7]) for r in rows['parameters']],
                         [(10, 'SpeedA', 1.5), (20, 'SpeedB', 1.5)])
        self.assertEqual(len(rows['states']), 4)
        self.assertEqual([(r[1], r[4], r[7]) for r in rows['states']],
                         [(10, 'Idle', True), (10, 'Run', False),
                          (20, 'Open', True), (20, 'Close', False)])
        # Per controller: 2 state + 1 any + 1 entry + 1 exit = 5 transitions
        self.assertEqual(len(rows['transitions']), 10)
        self.assertEqual(Counter((r[1], r[3]) for r in rows['transitions']),
                         Counter({(10, 'state'): 2, (10, 'any'): 1, (10, 'entry'): 1, (10, 'exit'): 1,
                                  (20, 'state'): 2, (20, 'any'): 1, (20, 'entry'): 1, (20, 'exit'): 1}))

    def test_publish_atomic_set_happy_path_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage, dest = root / 'stage', root / 'dest'
            stage.mkdir()
            dest.mkdir()
            existing = dest / 'a.sqlite3'
            existing.write_bytes(b'old-a')
            s1, s2 = stage / 'a.sqlite3', stage / 'b.json'
            s1.write_bytes(b'new-a')
            s2.write_bytes(b'new-b')

            # Missing staged file must fail before touching any destination
            with self.assertRaises(FileNotFoundError):
                media.publish_atomic_set([(s1, existing), (stage / 'missing', dest / 'b.json')])
            self.assertEqual(existing.read_bytes(), b'old-a')
            self.assertFalse((dest / 'b.json').exists())

            # Duplicate destination must fail before touching any destination
            with self.assertRaisesRegex(ValueError, 'Duplicate destination'):
                media.publish_atomic_set([(s1, existing), (s2, existing)])
            self.assertEqual(existing.read_bytes(), b'old-a')

            # Happy path via dict
            media.publish_atomic_set({s1: existing, s2: dest / 'b.json'})
            self.assertEqual(existing.read_bytes(), b'new-a')
            self.assertEqual((dest / 'b.json').read_bytes(), b'new-b')
            self.assertEqual(sorted(p.name for p in dest.iterdir()), ['a.sqlite3', 'b.json'])

    def test_publish_atomic_set_rollback_restores_existing_and_removes_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage, dest = root / 'stage', root / 'dest'
            stage.mkdir()
            dest.mkdir()

            existing_a = dest / 'a.sqlite3'
            existing_a.write_bytes(b'orig-a')
            new_b = dest / 'b.sqlite3'
            existing_c = dest / 'c.sqlite3'
            existing_c.write_bytes(b'orig-c')

            src_a, src_b, src_c = stage / 'a.sqlite3', stage / 'b.sqlite3', stage / 'c.sqlite3'
            src_a.write_bytes(b'next-a')
            src_b.write_bytes(b'next-b')
            src_c.write_bytes(b'next-c')

            real_replace = Path.replace

            def failing_replace(self_path, target):
                if self_path == src_c:
                    raise OSError('simulated mid-publish failure')
                return real_replace(self_path, target)

            with patch.object(Path, 'replace', autospec=True, side_effect=failing_replace):
                with self.assertRaisesRegex(OSError, 'simulated mid-publish failure'):
                    media.publish_atomic_set([(src_a, existing_a), (src_b, new_b), (src_c, existing_c)])

            self.assertEqual(existing_a.read_bytes(), b'orig-a')
            self.assertFalse(new_b.exists())
            self.assertEqual(existing_c.read_bytes(), b'orig-c')
            self.assertEqual(sorted(p.name for p in dest.iterdir()), ['a.sqlite3', 'c.sqlite3'])
            self.assertTrue(src_c.is_file())

    def test_publish_atomic_set_ignores_backup_unlink_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage, dest = root / 'stage', root / 'dest'
            stage.mkdir()
            dest.mkdir()
            existing = dest / 'a.sqlite3'
            existing.write_bytes(b'old-a')
            src = stage / 'a.sqlite3'
            src.write_bytes(b'new-a')
            real_unlink = Path.unlink

            def failing_unlink(self_path, missing_ok=False):
                if self_path.suffix == '.bak':
                    raise OSError('locked backup')
                return real_unlink(self_path, missing_ok=missing_ok)

            with patch.object(Path, 'unlink', autospec=True, side_effect=failing_unlink):
                media.publish_atomic_set([(src, existing)])

            self.assertEqual(existing.read_bytes(), b'new-a')
            self.assertEqual(len(list(dest.glob('*.bak'))), 1)


class InstalledRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not all((media.DEST / f'{name}.sqlite3').is_file() for name in media.DATABASES):
            raise unittest.SkipTest('Generated media databases absent')

        def connect(name):
            db = media.readonly(media.DEST / f'{name}.sqlite3')
            cls.addClassCleanup(db.close)
            return db

        cls.static, cls.atlas, cls.ui = map(connect, media.DATABASES)
        cls.index, cls.battle = connect('assets'), connect('battle_programs')
        cls.report = json.loads((media.DEST / media.SUMMARY).read_text(encoding='utf-8'))
        cls.digests = dict(cls.index.execute('SELECT bundle,digest FROM bundles'))

    def test_catalog_and_summary(self):
        code = json.loads((media.OUT / 'code.json').read_text(encoding='utf-8'))
        raw = (media.DEFAULT_CACHE / media.CATALOG).read_bytes()
        digest = media.verify_catalog(raw, code, self.index, self.battle, self.static, self.atlas, self.ui)
        self.assertEqual(self.report['catalog'], digest)
        self.assertEqual(self.report['version'], code['version'])
        self.assertEqual(self.report['errors'], 0)
        self.assertEqual(len(self.digests), 57040)
        for name, db in zip(media.DATABASES, (self.static, self.atlas, self.ui)):
            self.assertEqual(db.execute('PRAGMA quick_check').fetchall(), [('ok',)])
            for table, in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0],
                                 self.report['counts'][name][table])

    def test_static(self):
        expected = {n: d for n, d in self.digests.items() if n.startswith(media.STATIC)}
        self.assertEqual(len(expected), 27)
        self.assertEqual(dict(self.static.execute('SELECT bundle,digest FROM bundles')), expected)
        self.assertEqual(dict(self.static.execute('SELECT category,COUNT(*) FROM bundles GROUP BY category')),
                         dict(tmp_sdf=2, legacy=2, color_grade=10, shaders=6, animations=4, text=1, gametext=2))
        for table, count in dict(shaders=6, shader_properties=36, text_entries=17, glyphs=13221,
                                 fonts=4, textures=14, sprites=10, clips=6, events=10, machines=3).items():
            self.assertEqual(self.static.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], count)
        self.assertEqual(self.static.execute("SELECT text FROM text_entries WHERE field='standAloneData'").fetchall(),
                         [('',)])
        self.assertEqual(self.static.execute('SELECT COUNT(guid) FROM text_entries').fetchone()[0], 13)
        self.assertEqual(self.static.execute('SELECT COUNT(*) FROM fonts WHERE glyph_count>0').fetchone()[0], 4)

    def test_atlas_digest_and_object_parity(self):
        expected = {n: d for n, d in self.digests.items() if n.startswith('atlas/')}
        self.assertEqual(len(expected), 6029)
        self.assertEqual(dict(self.atlas.execute('SELECT bundle,digest FROM bundles')), expected)
        for table, kind in [('sprites', 'Sprite'), ('textures', 'Texture2D'), ('sprite_atlases', 'SpriteAtlas')]:
            counts = dict(self.index.execute("SELECT bundle,n FROM counts WHERE kind=? AND bundle LIKE 'atlas/%'",
                                             (kind,)))
            self.assertEqual(dict(self.atlas.execute(f'SELECT bundle,COUNT(*) FROM {table} GROUP BY bundle')), counts)
            self.assertEqual(self.report[table], sum(counts.values()))

    def test_controller_coverage(self):
        expected = dict(self.index.execute("SELECT bundle,n FROM counts WHERE kind='AnimatorController'"))
        battle, ui, static = [set(db.execute('SELECT bundle,id FROM machines'))
                              for db in (self.battle, self.ui, self.static)]
        self.assertFalse(battle & ui)
        self.assertEqual(static & ui, static)
        self.assertEqual(len(static), 3)
        self.assertEqual(len(battle | ui), 14197)
        self.assertEqual(Counter(n for n, _ in battle | ui), expected)
        names = expected.keys() - {n for n, _ in battle}
        self.assertEqual(dict(self.ui.execute('SELECT bundle,digest FROM bundles')),
                         {n: self.digests[n] for n in names})
        clips = {n: c for n, c in self.index.execute("SELECT bundle,n FROM counts WHERE kind='AnimationClip'")
                 if n in names}
        self.assertEqual(dict(self.ui.execute('SELECT bundle,COUNT(*) FROM clips GROUP BY bundle')), clips)
        for key, count in dict(ui_bundles=3426, ui_controllers=7376, battle_controllers=6821,
                               total_controllers_recovered=14197, assets_controller_count=14197,
                               static_controller_count=3, overlaps=3, unrecovered=0).items():
            self.assertEqual(self.report[key], count)

    def test_controller_tables_match_programs(self):
        for db in (self.static, self.ui):
            expected = {'parameters': {}, 'states': {}, 'transitions': {}}
            for bundle, machine, data in db.execute('SELECT bundle,id,program FROM machines'):
                c = json.loads(zlib.decompress(data))['m_Controller']
                machines = [m['data'] for m in c['m_StateMachineArray']]
                states = [s['data'] for m in machines for s in m['m_StateConstantArray']]
                selectors = [s['data'] for m in machines for s in m['m_SelectorStateConstantArray']]
                edges = sum(len(s['m_TransitionConstantArray']) for s in states + selectors)
                edges += sum(len(m['m_AnyStateTransitionConstantArray']) for m in machines)
                counts = dict(parameters=len(c['m_Values']['data']['m_ValueArray']),
                              states=len(states), transitions=edges)
                for table, count in counts.items():
                    if count:
                        expected[table][bundle, machine] = count
            for table, per_machine in expected.items():
                actual = db.execute(f'SELECT bundle,machine,COUNT(*) FROM {table} GROUP BY bundle,machine')
                self.assertEqual({(b, m): n for b, m, n in actual}, per_machine)


if __name__ == '__main__':
    unittest.main()
