"""Synthetic and installed-snapshot tests for recover_ui_wiring.py."""
from contextlib import closing, redirect_stderr, redirect_stdout
import csv
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

import recover_ui_wiring as wiring


def build_synthetic_metadata():
    """Minimal IL2CPP v31 metadata with inheritance, duplicates, and excluded/sensitive types."""
    sections = [bytearray() for _ in range(31)]

    def add_str(text):
        offset = len(sections[2])
        sections[2].extend(text.encode('utf-8') + b'\0')
        return offset

    types = [
        # id 0: Base in Assembly-CSharp
        ('Base', 'UI', -1, ['InheritedMethod', 'SharedMethod']),
        # id 1: Panel inherits Base (parent token 0x02000001 -> type 0? In Metadata31 parent is byval index = 100)
        ('Panel', 'UI', 100, ['DirectMethod', 'DirectMethod']),
        # id 2 & 3: Duplicate full_name (inheritance must not be inferred)
        ('DupClass', 'UI', 100, ['OwnOnly']),
        ('DupClass', 'UI', 100, ['OwnOnly']),
        # id 4: Excluded type
        ('Secret', 'App.Fuji.Dmm', -1, ['DirectMethod', 'ExcludedMethod']),
        # id 5: Sensitive type
        ('CookieDialog', 'UI', -1, ['Show', 'SensitiveMethod']),
        # id 6: Extra peer for battle/ui callbacks
        ('Hero', 'Battle', -1, ['Strike', 'LoginEfSelect']),
    ]
    for i, (name, ns, parent, methods) in enumerate(types):
        sections[19].extend(struct.pack(
            '<16i8H2I', add_str(name), add_str(ns), 100 + i, -1, parent, -1, -1, 0,
            0, len(sections[5]) // 36, -1, 0, -1, -1, -1, -1,
            len(methods), 0, 0, 0, 0, 0, 0, 0, 0, 0x02000001 + i,
        ))
        for method in methods:
            sections[5].extend(struct.pack(
                '<7i4H', add_str(method), i, -1, 0, -1, -1,
                0x06000001 + len(sections[5]) // 36, 0, 0, 0, 0,
            ))
    sections[20].extend(struct.pack(
        '<10i', add_str('Assembly-CSharp.dll'), 0, 0, len(types), 0, 0, 0, 0, 0, 0,
    ))
    raw = bytearray(256)
    struct.pack_into('<II', raw, 0, 0xFAB11BAF, 31)
    for i, section in enumerate(sections):
        struct.pack_into('<II', raw, 8 + 8 * i, len(raw), len(section))
        raw.extend(section)
    return bytes(raw)


def _gt_blob(source_type=0, text_guid='', content=''):
    return zlib.compress(json.dumps(
        dict(sourceType=source_type, textGuid=text_guid, content=content)
    ).encode('utf-8'))


def _create_fixture(root):
    out = root / 'dmm'
    rec = out / 'recovery'
    ext = out / 'extracted'
    db_dir = root / 'database'
    for p in (rec, ext, db_dir):
        p.mkdir(parents=True, exist_ok=True)

    raw_meta = build_synthetic_metadata()
    meta_path = root / 'global-metadata.dat'
    meta_path.write_bytes(raw_meta)
    meta_sha = sha256(raw_meta).hexdigest()

    cat_path = root / 'assetBundleList.txt'
    cat_bytes = b'synthetic-catalog-bytes'
    cat_path.write_bytes(cat_bytes)
    cat_sha = sha256(cat_bytes).hexdigest()

    code = dict(
        version='4.6.4',
        dmm_catalog=cat_sha,
        dmm_metadata_sha256=meta_sha,
        scenes=2,
        dmm_behaviours=4,
    )
    (out / 'code.json').write_text(json.dumps(code, indent=2), encoding='utf-8')

    meta = wiring.metadata_extract.Metadata(raw_meta)
    with closing(sqlite3.connect(ext / 'metadata.sqlite3')) as mdb:
        mdb.executescript("""
            CREATE TABLE types(id INTEGER PRIMARY KEY, image TEXT, full_name TEXT);
            CREATE TABLE methods(type_id INTEGER, name TEXT);
        """)
        for idx, image in meta.image.items():
            mdb.execute('INSERT INTO types VALUES (?,?,?)', (idx, image, meta.names[idx]))
        for m in meta.methods:
            mdb.execute('INSERT INTO methods VALUES (?,?)', (m[1], meta.string(m[0])))
        mdb.commit()

    # Master GameText DB with distinctive sentinel GUIDs
    sent_ext_guid = 'SENTINEL-EXT-GUID-99887766'
    sent_upd_guid = 'SENTINEL-UPD-GUID-55443322'
    sent_miss_guid = 'SENTINEL-MISS-GUID-11223344'
    sent_content = 'SENTINEL-SECRET-CONTENT-ZZYYXX'
    with closing(sqlite3.connect(db_dir / 'disgaea.sqlite3')) as gdb:
        gdb.executescript("""
            CREATE TABLE gt_gametext_extend_jp(_row INTEGER PRIMARY KEY, guid TEXT NOT NULL UNIQUE, text TEXT);
            CREATE TABLE gt_gametext_update_jp(_row INTEGER PRIMARY KEY, guid TEXT NOT NULL UNIQUE, text TEXT);
        """)
        gdb.execute('INSERT INTO gt_gametext_extend_jp VALUES (1, ?, ?)', (sent_ext_guid, 'ext'))
        gdb.execute('INSERT INTO gt_gametext_update_jp VALUES (1, ?, ?)', (sent_upd_guid, 'upd'))
        gdb.commit()

    # assets.sqlite3
    with closing(sqlite3.connect(rec / 'assets.sqlite3')) as db:
        db.execute('CREATE TABLE source(catalog TEXT)')
        db.execute('INSERT INTO source VALUES (?)', (cat_sha,))
        db.commit()

    # ui_programs.sqlite3
    with closing(sqlite3.connect(rec / 'ui_programs.sqlite3')) as db:
        db.execute('CREATE TABLE source(catalog TEXT, version TEXT)')
        db.execute('INSERT INTO source VALUES (?,?)', (cat_sha, '4.6.4'))
        db.commit()

    # battle_programs.sqlite3
    with closing(sqlite3.connect(rec / 'battle_programs.sqlite3')) as db:
        db.execute('CREATE TABLE source(catalog TEXT)')
        db.execute('INSERT INTO source VALUES (?)', (cat_sha,))
        db.commit()

    # scenes.sqlite3 (NO source table)
    with closing(sqlite3.connect(rec / 'scenes.sqlite3')) as db:
        db.executescript("""
            CREATE TABLE scenes(scene INTEGER PRIMARY KEY, path TEXT, digest TEXT);
            CREATE TABLE components(scene INTEGER, id INTEGER, game_object INTEGER, enabled INTEGER,
                assembly TEXT, class TEXT, hash TEXT, size INTEGER, status TEXT, fields_zlib BLOB,
                PRIMARY KEY(scene,id));
            CREATE TABLE links(scene INTEGER, source INTEGER, field TEXT, file_id INTEGER,
                target INTEGER, method TEXT);
            CREATE TABLE native_targets(scene INTEGER, id INTEGER, class TEXT, PRIMARY KEY(scene,id));
            CREATE VIEW events AS SELECT l.*, coalesce(c.class,n.class) AS target_class FROM links l
                LEFT JOIN components c ON l.file_id = 0 AND l.scene=c.scene AND l.target=c.id
                LEFT JOIN native_targets n ON l.file_id = 0 AND l.scene=n.scene AND l.target=n.id
                WHERE l.method != '';
        """)
        db.executemany('INSERT INTO scenes VALUES (?,?,?)', [
            (0, 'Assets/Scenes/home.unity', 'a' * 64),
            (1, 'Assets/Scenes/login_bonus_preview_scene.unity', 'b' * 64),
        ])
        db.executemany('INSERT INTO components VALUES (?,?,?,?,?,?,?,?,?,?)', [
            (0, 1, 10, 1, 'Assembly-CSharp', 'UI.Panel', 'h', 10, 'decoded', None),
            (0, 2, 10, 1, 'Assembly-CSharp', 'Modules.GameText.Components.GameTextSetter', 'h', 10, 'decoded',
             _gt_blob(0, sent_ext_guid, sent_content)),
            (0, 3, 10, 1, 'Assembly-CSharp', 'UI.Base', 'h', 10, 'missing layout', None),
            (1, 4, 20, 1, 'Assembly-CSharp', 'App.Fuji.Dmm.Secret', 'h', 10, 'decoded', None),
        ])
        db.executemany('INSERT INTO native_targets VALUES (?,?,?)', [
            (0, 99, 'UnityEngine.GameObject'),
        ])
        db.executemany('INSERT INTO links VALUES (?,?,?,?,?,?)', [
            # direct call on UI.Panel
            (0, 1, 'OnPress.m_PersistentCalls.m_Calls[0]', 0, 1, 'DirectMethod'),
            # inherited call on UI.Panel -> UI.Base.InheritedMethod
            (0, 1, 'OnPress.m_PersistentCalls.m_Calls[1]', 0, 1, 'InheritedMethod'),
            # null target call
            (0, 1, 'onValueChanged.m_PersistentCalls.m_Calls[0]', 0, 0, 'Missing'),
            # unmatched non-null (duplicate type name cannot inherit)
            (0, 1, 'OnPress.m_PersistentCalls.m_Calls[2]', 0, 99, 'NoSuch'),
            # excluded target class
            (1, 4, 'OnPress.m_PersistentCalls.m_Calls[0]', 0, 4, 'DirectMethod'),
            # local non-event object ref
            (0, 1, 'targetGraphic', 0, 99, ''),
            # external non-event object ref
            (0, 1, 'sharedRef', 2, 55, ''),
        ])
        db.commit()

    # prefabs.sqlite3
    with closing(sqlite3.connect(rec / 'prefabs.sqlite3')) as db:
        db.executescript("""
            CREATE TABLE source(catalog TEXT, metadata TEXT);
            CREATE TABLE bundles(bundle TEXT PRIMARY KEY, digest TEXT, game_components INTEGER,
                ui_event_components INTEGER, event_calls INTEGER);
            CREATE TABLE components(bundle TEXT, id INTEGER, game_object INTEGER, game_object_name TEXT,
                enabled INTEGER, assembly TEXT, class TEXT, hash TEXT, size INTEGER, status TEXT,
                fields_zlib BLOB, PRIMARY KEY(bundle, id));
            CREATE TABLE events(bundle TEXT, source INTEGER, source_class TEXT, field TEXT,
                file_id INTEGER, target INTEGER, target_class TEXT, method TEXT);
        """)
        db.execute('INSERT INTO source VALUES (?,?)', (cat_sha, meta_sha))
        db.executemany('INSERT INTO bundles VALUES (?,?,?,?,?)', [
            ('prefabs/ui/panel', 'd' * 64, 2, 1, 2),
            ('prefabs/bingo/login_bingo', 'e' * 64, 2, 0, 0),
        ])
        db.executemany('INSERT INTO components VALUES (?,?,?,?,?,?,?,?,?,?,?)', [
            ('prefabs/ui/panel', 1, 10, 'Panel', 1, 'Assembly-CSharp', 'UI.Panel', 'h', 10, 'decoded', None),
            ('prefabs/ui/panel', 2, 10, 'Label', 1, 'Assembly-CSharp', 'Modules.GameText.Components.GameTextSetter',
             'h', 10, 'decoded', _gt_blob(0, sent_miss_guid, '')),
            ('prefabs/bingo/login_bingo', 3, 10, 'Lbl', 1, 'Assembly-CSharp',
             'Modules.GameText.Components.GameTextSetter', 'h', 10, 'decoded',
             _gt_blob(0, sent_upd_guid, sent_content)),
            ('prefabs/bingo/login_bingo', 4, 10, 'Lbl2', 1, 'Assembly-CSharp',
             'Modules.GameText.Components.GameTextSetter', 'h', 10, 'decoded',
             _gt_blob(0, '', '')),
        ])
        db.executemany('INSERT INTO events VALUES (?,?,?,?,?,?,?,?)', [
            ('prefabs/ui/panel', 1, 'UI.Panel', 'OnPress.m_PersistentCalls.m_Calls[0]', 0, 1, 'UI.DupClass', 'InheritedMethod'),
            ('prefabs/ui/panel', 1, 'UI.Panel', 'OnPress.m_PersistentCalls.m_Calls[1]', 0, 1, 'UI.CookieDialog', 'Show'),
            ('prefabs/bingo/login_bingo', 3, 'UI.Panel', 'OnPress.m_PersistentCalls.m_Calls[0]', 0, 1, 'UI.Panel', 'DirectMethod'),
        ])
        db.commit()

    # base_assets.sqlite3
    with closing(sqlite3.connect(rec / 'base_assets.sqlite3')) as db:
        db.executescript("""
            CREATE TABLE source(catalog TEXT, metadata TEXT, version TEXT);
            CREATE TABLE files(file TEXT PRIMARY KEY, bytes INTEGER, sha256 TEXT, objects INTEGER);
            CREATE TABLE components(file TEXT, id INTEGER, game_object INTEGER, game_object_name TEXT,
                enabled INTEGER, assembly TEXT, class TEXT, hash TEXT, size INTEGER, status TEXT,
                fields_zlib BLOB, PRIMARY KEY(file, id));
            CREATE TABLE events(file TEXT, source INTEGER, source_class TEXT, field TEXT,
                file_id INTEGER, target INTEGER, target_class TEXT, method TEXT);
        """)
        db.execute('INSERT INTO source VALUES (?,?,?)', (cat_sha, meta_sha, '4.6.4'))
        db.execute('INSERT INTO files VALUES (?,?,?,?)', ('resources.assets', 100, 'f' * 64, 5))
        db.executemany('INSERT INTO components VALUES (?,?,?,?,?,?,?,?,?,?,?)', [
            ('resources.assets', 1, 10, 'Panel', 1, 'Assembly-CSharp', 'UI.Panel', 'h', 10, 'decoded', None),
            ('resources.assets', 2, 10, 'Text', 1, 'Assembly-CSharp', 'Modules.GameText.Components.GameTextSetter',
             'h', 10, 'decoded', _gt_blob(0, '', '')),
        ])
        db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,?,?)', (
            'resources.assets', 1, 'UI.Panel', 'm_Delegates[0].callback.m_PersistentCalls.m_Calls[0]',
            0, 1, 'UI.Panel', 'DirectMethod',
        ))
        db.commit()

    # Animation callback CSVs & summary JSONs
    (rec / 'battle_trace_summary.json').write_text(json.dumps(dict(
        catalog=cat_sha, counts=dict(machines=2, events=5),
    )), encoding='utf-8')
    with (rec / 'battle_callbacks.csv').open('w', encoding='utf-8-sig', newline='') as fh:
        w = csv.DictWriter(fh, fieldnames=['expected_class', 'method', 'calls', 'declarations', 'parameter_candidates'])
        w.writeheader()
        w.writerow(dict(expected_class='Hero', method='', calls=1, declarations=0, parameter_candidates='[]'))
        w.writerow(dict(expected_class='Hero', method='Strike', calls=4, declarations=1, parameter_candidates='[]'))

    (rec / 'ui_trace_summary.json').write_text(json.dumps(dict(
        catalog=cat_sha, metadata=meta_sha, ui_controllers=3,
        total_events=6, non_empty_events=5, distinct_methods=2, errors=[],
    )), encoding='utf-8')
    with (rec / 'ui_callbacks.csv').open('w', encoding='utf-8-sig', newline='') as fh:
        w = csv.DictWriter(fh, fieldnames=[
            'bundle', 'method', 'clips', 'calls', 'bundle_direct_classes',
            'bundle_inherited_classes', 'global_csharp_declarations',
            'sample_int_args', 'sample_text_args',
        ])
        w.writeheader()
        w.writerow(dict(bundle='ui/a', method='Strike', clips=1, calls=3,
                        bundle_direct_classes='[]', bundle_inherited_classes='[]',
                        global_csharp_declarations=1, sample_int_args='[]', sample_text_args='[]'))
        w.writerow(dict(bundle='ui/b', method='LoginEfSelect', clips=1, calls=2,
                        bundle_direct_classes='[]', bundle_inherited_classes='[]',
                        global_csharp_declarations=1, sample_int_args='[]', sample_text_args='[]'))

    (rec / 'base_trace_summary.json').write_text(json.dumps(dict(
        catalog=cat_sha, metadata=meta_sha, base_controllers=1,
        total_events=2, non_empty_events=2, distinct_methods=1, errors=[],
    )), encoding='utf-8')
    with (rec / 'base_anim_callbacks.csv').open('w', encoding='utf-8-sig', newline='') as fh:
        w = csv.DictWriter(fh, fieldnames=[
            'file', 'method', 'clips', 'calls', 'file_direct_classes',
            'file_inherited_classes', 'global_csharp_declarations',
            'sample_int_args', 'sample_text_args',
        ])
        w.writeheader()
        w.writerow(dict(file='resources.assets', method='Strike', clips=1, calls=2,
                        file_direct_classes='[]', file_inherited_classes='[]',
                        global_csharp_declarations=1, sample_int_args='[]', sample_text_args='[]'))

    return dict(
        out=out, rec=rec, ext=ext, meta_path=meta_path, cat_path=cat_path,
        code=code, raw_meta=raw_meta, cat_sha=cat_sha, meta_sha=meta_sha,
        sentinels=(sent_ext_guid, sent_upd_guid, sent_miss_guid, sent_content),
    )


class TestUiWiringSynthetic(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.fx = _create_fixture(self.root)
        for p in (
            patch.object(wiring, 'OUT', self.fx['out']),
            patch.object(wiring, 'CATALOG_PATH', self.fx['cat_path']),
            patch.object(wiring, 'METADATA', self.fx['meta_path']),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_no_unitypy_imported(self):
        proc = subprocess.run(
            [sys.executable, '-B', '-c',
             "import sys, recover_ui_wiring; assert 'UnityPy' not in sys.modules; print('OK')"],
            cwd=Path(__file__).resolve().parent,
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(proc.stdout.strip(), 'OK')

    def test_synthetic_build_publish_and_privacy(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            wiring.main([])

        # Ensure sentinels never appear anywhere in outputs or logs
        dest = self.fx['rec']
        for name in (wiring.DB_NAME, wiring.CSV_NAME, wiring.SUMMARY_NAME):
            raw_bytes = (dest / name).read_bytes()
            for sentinel in self.fx['sentinels']:
                self.assertNotIn(sentinel.encode('utf-8'), raw_bytes, f'Leaked into {name}')
        for sentinel in self.fx['sentinels']:
            self.assertNotIn(sentinel, stdout.getvalue())
            self.assertNotIn(sentinel, stderr.getvalue())

        summary = json.loads((dest / wiring.SUMMARY_NAME).read_text(encoding='utf-8'))
        self.assertEqual(summary['errors'], [])
        self.assertEqual(summary['total_decoded_components'], 9)
        self.assertEqual(summary['scene_decoded_components'], 3)
        self.assertEqual(summary['prefab_decoded_components'], 4)
        self.assertEqual(summary['base_decoded_components'], 2)
        self.assertEqual(summary['persistent_event_calls'], 9)
        self.assertEqual(summary['persistent_direct_calls'], 5)
        self.assertEqual(summary['persistent_inherited_only_calls'], 1)
        self.assertEqual(summary['persistent_resolved_calls'], 6)
        self.assertEqual(summary['persistent_null_target_calls'], 1)
        self.assertEqual(summary['persistent_unmatched_non_null_calls'], 2)
        self.assertEqual(summary['total_anim_controllers'], 6)
        self.assertEqual(summary['total_anim_events'], 13)
        self.assertEqual(summary['anim_methods_filtered'], 1)
        self.assertEqual(summary['gametext_setter_total'], 5)
        self.assertEqual(summary['gametext_setter_with_guid'], 3)
        self.assertEqual(summary['gametext_setter_with_content'], 2)
        self.assertEqual(summary['gametext_setter_gt_matches'], 2)
        self.assertEqual(summary['gametext_setters_stored'], 3)
        self.assertEqual(summary['gametext_setters_filtered'], 2)
        self.assertEqual(summary['gametext_setters_filtered_containers'], 1)
        self.assertEqual(
            summary['gametext_setters_stored'] + summary['gametext_setters_filtered'],
            summary['gametext_setter_total'],
        )
        self.assertLessEqual(
            summary['gametext_setters_filtered_containers'],
            summary['gametext_setters_filtered'],
        )
        self.assertEqual(
            summary['single_domain_classes'] + summary['shared_classes_two_or_more'],
            summary['shared_classes_total'],
        )
        self.assertEqual(summary['scene_links_total'], 7)

        # Verify SQLite tables, filtering, and GameTextSetter schema
        with closing(sqlite3.connect(dest / wiring.DB_NAME)) as db:
            gt_cols = [r[1] for r in db.execute('PRAGMA table_info(gametext_setters)')]
            self.assertEqual(gt_cols, [
                'source_domain', 'container', 'component_id',
                'source_type', 'has_guid', 'has_content', 'guid_matches_master_gt',
            ])
            gt_rows = db.execute('SELECT * FROM gametext_setters ORDER BY source_domain').fetchall()
            self.assertEqual(gt_rows, [
                ('base', 'resources.assets', 2, 0, 0, 0, 0),
                ('prefab', 'prefabs/ui/panel', 2, 0, 1, 0, 0),
                ('scene', '0', 2, 0, 1, 1, 1),
            ])
            # Excluded/sensitive classes & methods must not appear
            graph_db = db.execute('SELECT * FROM controller_graph ORDER BY 1,2,3,4,5').fetchall()
            for row in graph_db:
                for val in (row[1], row[3], row[4]):
                    self.assertFalse(wiring.is_excluded(val), f'Excluded leaked: {val}')
            # Duplicate class must NOT resolve inherited method
            dup_row = db.execute(
                "SELECT resolution_status, direct_declarations, inherited_declarations "
                "FROM controller_graph WHERE source_domain='prefab' AND target_class='UI.DupClass'"
            ).fetchone()
            self.assertEqual(dup_row, ('unmatched_non_null', 0, 0))
            # event_field normalized
            base_ef = db.execute(
                "SELECT event_field FROM controller_graph WHERE source_domain='base'"
            ).fetchone()[0]
            self.assertEqual(base_ef, 'm_Delegates[0].callback')
            # anim_methods excludes LoginEfSelect
            anim_methods = [r[1] for r in db.execute('SELECT * FROM anim_methods')]
            self.assertNotIn('LoginEfSelect', anim_methods)

        # CSV matches SQLite controller_graph
        with (dest / wiring.CSV_NAME).open(encoding='utf-8-sig', newline='') as fh:
            reader = csv.DictReader(fh)
            self.assertEqual(tuple(reader.fieldnames), wiring.GRAPH_COLUMNS)
            csv_rows = list(reader)
        self.assertEqual(len(csv_rows), summary['controller_graph_rows'])
        self.assertEqual(len(csv_rows), len(graph_db))

    def test_pin_and_drift_rejection(self):
        # Wrong version
        bad = dict(self.fx['code'], version='4.6.3')
        (self.fx['out'] / 'code.json').write_text(json.dumps(bad), encoding='utf-8')
        with self.assertRaises(ValueError):
            wiring.build()
        (self.fx['out'] / 'code.json').write_text(json.dumps(self.fx['code']), encoding='utf-8')

        # Tampered catalog
        self.fx['cat_path'].write_bytes(b'tampered')
        with self.assertRaises(ValueError):
            wiring.build()
        self.fx['cat_path'].write_bytes(b'synthetic-catalog-bytes')

        # Tampered metadata
        self.fx['meta_path'].write_bytes(self.fx['raw_meta'] + b'\0')
        with self.assertRaises(ValueError):
            wiring.build()
        self.fx['meta_path'].write_bytes(self.fx['raw_meta'])

        # Drift between build() and publish()
        code, raw, summary, payload = wiring.build()
        self.fx['cat_path'].write_bytes(b'drifted')
        with self.assertRaises(ValueError):
            wiring.publish(code, raw, summary, payload)

    def test_source_and_scene_count_and_metadata_tamper_rejection(self):
        # assets source mismatch
        with closing(sqlite3.connect(self.fx['rec'] / 'assets.sqlite3')) as db:
            db.execute("UPDATE source SET catalog='deadbeef'")
            db.commit()
        with self.assertRaises(ValueError):
            wiring.build()
        with closing(sqlite3.connect(self.fx['rec'] / 'assets.sqlite3')) as db:
            db.execute('UPDATE source SET catalog=?', (self.fx['cat_sha'],))
            db.commit()

        # scenes count mismatch
        with closing(sqlite3.connect(self.fx['rec'] / 'scenes.sqlite3')) as db:
            db.execute('DELETE FROM scenes WHERE scene=1')
            db.commit()
        with self.assertRaises(ValueError):
            wiring.build()
        with closing(sqlite3.connect(self.fx['rec'] / 'scenes.sqlite3')) as db:
            db.execute("INSERT INTO scenes VALUES (1, 'Assets/Scenes/login_bonus_preview_scene.unity', ?)", ('b' * 64,))
            db.commit()

        # metadata type id not in meta.image
        with closing(sqlite3.connect(self.fx['ext'] / 'metadata.sqlite3')) as db:
            db.execute("INSERT INTO types VALUES (9999, 'Assembly-CSharp.dll', 'Ghost')")
            db.commit()
        with self.assertRaises(ValueError):
            wiring.build()
        with closing(sqlite3.connect(self.fx['ext'] / 'metadata.sqlite3')) as db:
            db.execute('DELETE FROM types WHERE id=9999')
            db.commit()

        # metadata method mismatch
        with closing(sqlite3.connect(self.fx['ext'] / 'metadata.sqlite3')) as db:
            db.execute("INSERT INTO methods VALUES (0, 'Bogus')")
            db.commit()
        with self.assertRaises(ValueError):
            wiring.build()

    def test_anim_summary_mismatch_rejected(self):
        p = self.fx['rec'] / 'ui_trace_summary.json'
        orig = p.read_text(encoding='utf-8')
        d = json.loads(orig)
        d['non_empty_events'] = 999
        p.write_text(json.dumps(d), encoding='utf-8')
        with self.assertRaises(ValueError):
            wiring.build()
        p.write_text(orig, encoding='utf-8')

    def test_private_path_and_exclusion_guards(self):
        for bad in (
            r'C:\Users\Alice\secret.txt',
            'd:/project/file',
            r'\\server\share\file',
            '/Users/bob/data',
            '/home/charlie/x',
            '/etc/passwd',
            '/var/log/a',
            '/usr/bin/b',
            '/tmp/scratch',
            '/opt/app/bin',
            '/root/.config',
            '/mnt/drive/a',
            '/workspace/proj',
            '/private/var/folders',
            '/Volumes/Data/file',
        ):
            with self.assertRaises(ValueError, msg=bad):
                wiring.validate_no_local_paths(bad, 'test')
        # Unity relative asset paths must not be flagged
        for ok in (
            'prefabs/home/panel',
            'prefabs/home/main_view',
            'assets/tmp/placeholder',
        ):
            wiring.validate_no_local_paths(ok, 'test')
        user = Path.home().name
        if len(user) >= 3:
            with self.assertRaises(ValueError):
                wiring.validate_no_local_paths(f'hello {user.upper()} world', 'test')
        with patch.dict(os.environ, {'USERNAME': 'TempAuditUser'}):
            with self.assertRaises(ValueError):
                wiring.validate_no_local_paths('note from tempaudituser here', 'test')

        # SQLite verifier catches forbidden column & leaked sensitive string
        bad_db = self.root / 'bad.sqlite3'
        with closing(sqlite3.connect(bad_db)) as db:
            db.execute('CREATE TABLE gametext_setters(source_domain TEXT, content TEXT)')
            db.commit()
        with self.assertRaises(ValueError):
            wiring._verify_output_sqlite(bad_db)

        bad_db2 = self.root / 'bad2.sqlite3'
        with closing(sqlite3.connect(bad_db2)) as db:
            db.execute('CREATE TABLE gametext_setters(source_domain TEXT)')
            db.execute('CREATE TABLE controller_graph(source_class TEXT)')
            db.execute("INSERT INTO controller_graph VALUES ('App.Fuji.Dmm.Leaky')")
            db.commit()
        with self.assertRaises(ValueError):
            wiring._verify_output_sqlite(bad_db2)

    def test_atomic_rollback_on_failure(self):
        dest = self.fx['rec']
        for name, content in (
            (wiring.DB_NAME, b'OLD-DB'),
            (wiring.CSV_NAME, b'OLD-CSV'),
            (wiring.SUMMARY_NAME, b'OLD-SUMMARY'),
        ):
            (dest / name).write_bytes(content)

        code, raw, summary, payload = wiring.build()
        real_replace = Path.replace
        calls = 0

        def fail_mid_publish(self, target):
            nonlocal calls
            if Path(target).parent == dest and Path(target).name in (wiring.DB_NAME, wiring.CSV_NAME, wiring.SUMMARY_NAME):
                calls += 1
                if calls == 2:
                    raise OSError('simulated publish failure')
            return real_replace(self, target)

        with patch.object(Path, 'replace', fail_mid_publish):
            with self.assertRaises(OSError):
                wiring.publish(code, raw, summary, payload)

        self.assertEqual((dest / wiring.DB_NAME).read_bytes(), b'OLD-DB')
        self.assertEqual((dest / wiring.CSV_NAME).read_bytes(), b'OLD-CSV')
        self.assertEqual((dest / wiring.SUMMARY_NAME).read_bytes(), b'OLD-SUMMARY')
        self.assertEqual([p.name for p in dest.glob('.*.bak')], [])


class TestUiWiringInstalledSnapshot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rec = Path(__file__).resolve().parent / '.local/dmm/recovery'
        cls.summary_path = cls.rec / wiring.SUMMARY_NAME
        cls.csv_path = cls.rec / wiring.CSV_NAME
        cls.db_path = cls.rec / wiring.DB_NAME
        if not (cls.summary_path.is_file() and cls.csv_path.is_file() and cls.db_path.is_file()):
            raise unittest.SkipTest('Installed ui_wiring snapshot not present')
        cls.summary = json.loads(cls.summary_path.read_text(encoding='utf-8'))

    def test_installed_summary_parity(self):
        s = self.summary
        self.assertEqual(s['errors'], [])
        self.assertEqual(s['version'], '4.6.4')
        self.assertEqual(s['total_decoded_components'], 339408)
        self.assertEqual(s['scene_decoded_components'], 152110)
        self.assertEqual(s['prefab_decoded_components'], 161963)
        self.assertEqual(s['base_decoded_components'], 25335)
        self.assertEqual(s['persistent_event_calls'], 89066)
        self.assertEqual(
            s['persistent_event_calls'],
            s['persistent_resolved_calls'] + s['persistent_null_target_calls']
            + s['persistent_unmatched_non_null_calls'],
        )
        self.assertEqual(s['total_anim_controllers'], 14430)
        self.assertEqual(s['total_anim_events'], 428882)
        self.assertEqual(s['gametext_setter_total'], 71926)
        self.assertEqual(s['gametext_setter_with_guid'], 30)
        self.assertEqual(s['gametext_setter_with_content'], 15)
        self.assertEqual(s['gametext_setter_gt_matches'], 0)
        self.assertEqual(s['gametext_setters_filtered'], 7113)
        self.assertEqual(s['gametext_setters_filtered_containers'], 332)
        self.assertEqual(
            s['gametext_setters_stored'] + s['gametext_setters_filtered'],
            s['gametext_setter_total'],
        )
        self.assertLessEqual(
            s['gametext_setters_filtered_containers'],
            s['gametext_setters_filtered'],
        )
        self.assertEqual(s['shared_classes_total'], 1222)
        self.assertEqual(s['single_domain_classes'], 992)
        self.assertEqual(s['shared_classes_two_or_more'], 230)
        self.assertEqual(s['shared_classes_all_three'], 75)
        self.assertEqual(
            s['single_domain_classes'] + s['shared_classes_two_or_more'],
            s['shared_classes_total'],
        )
        self.assertEqual(s['scene_links_total'], 174782)

        prefab_sum = json.loads((self.rec / 'prefab_summary.json').read_text(encoding='utf-8'))
        base_sum = json.loads((self.rec / 'base_assets_summary.json').read_text(encoding='utf-8'))
        with closing(wiring.recover_media_and_ui.readonly(self.db_path)) as db:
            ws = {r[0]: r for r in db.execute(
                'SELECT source_domain, direct_calls, inherited_only_calls, null_target_calls, unmatched_non_null_calls FROM wiring_sources'
            )}
            self.assertEqual(ws['prefab'][1:], (
                prefab_sum['direct_calls'], prefab_sum['inherited_calls'],
                prefab_sum['null_target_calls'], prefab_sum['unmatched_non_null_calls'],
            ))
            self.assertEqual(ws['base'][1:], (
                base_sum['direct_calls'], base_sum['inherited_calls'],
                base_sum['null_target_calls'], base_sum['unmatched_non_null_calls'],
            ))

    def test_installed_outputs_clean_and_csv_matches_db(self):
        wiring._verify_output_sqlite(self.db_path)
        csv_text = self.csv_path.read_text(encoding='utf-8-sig')
        wiring.validate_no_local_paths(csv_text, wiring.CSV_NAME)
        wiring.validate_no_local_paths(self.summary_path.read_text(encoding='utf-8'), wiring.SUMMARY_NAME)

        with self.csv_path.open(encoding='utf-8-sig', newline='') as fh:
            reader = csv.DictReader(fh)
            self.assertEqual(tuple(reader.fieldnames), wiring.GRAPH_COLUMNS)
            csv_rows = list(reader)
        with closing(wiring.recover_media_and_ui.readonly(self.db_path)) as db:
            db_count = db.execute('SELECT count(*) FROM controller_graph').fetchone()[0]
            gt_cols = [r[1] for r in db.execute('PRAGMA table_info(gametext_setters)')]
            anim_totals = db.execute('SELECT sum(controllers), sum(total_events) FROM anim_summary').fetchone()
            bad_flags = db.execute(
                'SELECT count(*) FROM gametext_setters WHERE has_guid NOT IN (0,1) '
                'OR has_content NOT IN (0,1) OR guid_matches_master_gt NOT IN (0,1)'
            ).fetchone()[0]
        self.assertEqual(len(csv_rows), db_count)
        self.assertEqual(len(csv_rows), self.summary['controller_graph_rows'])
        self.assertEqual(anim_totals, (14430, 428882))
        self.assertEqual(bad_flags, 0)
        self.assertEqual(gt_cols, [
            'source_domain', 'container', 'component_id',
            'source_type', 'has_guid', 'has_content', 'guid_matches_master_gt',
        ])


if __name__ == '__main__':
    unittest.main()
