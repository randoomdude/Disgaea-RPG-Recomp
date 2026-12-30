"""Synthetic TypeTrees, isolated publication faults, and read-only snapshot checks."""
from collections import Counter
from contextlib import closing
import csv
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import recover_collections as rc


def node(level, wire, name, size=-1):
    return dict(m_Level=level, m_Type=wire, m_Name=name, m_ByteSize=size)


def array(name, wire, level=1, size=-1, container='vector'):
    return [node(level, container, name), node(level + 1, 'Array', 'Array'),
            node(level + 2, 'int', 'size'), node(level + 2, wire, 'data', size)]


def metadata():
    names = ['Game.Root', 'Game.Part', 'Example.Sprite', 'A.Item', 'B.Item',
             'Secret.Detail', 'Game.Base', 'AppGuard.Sprite']
    members = [[('list', 7), ('parts', 8), ('other', 9), ('known', 100), ('shadow', 10)],
               [('numbers', 11)], [], [], [], [], [('shadow', 10), ('inherited', 12)], []]
    fields, types = [], []
    for name, group in zip(names, members):
        t = [0] * 19
        t[0], t[8], t[18] = name.split('.')[-1], len(fields), len(group)
        types.append(t)
        fields.extend(group)
    return SimpleNamespace(names=names, types=types, fields=fields, byval={100: 0},
                           image=['Game.dll'] * len(names), game=range(len(names)),
                           chain=lambda i: [0, 6] if i == 0 else [i], string=lambda s: s,
                           span=lambda rows, start, count: rows[start:start + count])


def recover(nodes, accepted=(), bound=True):
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript('CREATE TABLE layouts(hash,nodes); CREATE TABLE scripts(assembly,class,hash);')
        db.execute('INSERT INTO layouts VALUES(1,?)', (json.dumps(nodes),))
        if bound:
            db.executemany('INSERT INTO scripts VALUES(?,?,?)', [('Game', 'Game.Root', 1)] * 2)
        rows, stats = rc.collection_types(metadata(), db, accepted, rc.privacy_filter())
        return {row[0]: row[1:] for row in rows}, stats


class CollectionTests(unittest.TestCase):
    def test_clean_import(self):
        subprocess.run([sys.executable, '-B', '-c',
                        "import sys, recover_collections; assert 'UnityPy' not in sys.modules"],
                       cwd=Path(rc.__file__).parent, check=True)

    def test_stack_nested_struct_and_array_of_structs(self):
        tree = (array('parts', 'Part', container='Part') + array('numbers', 'int', 4)
                + [node(1, 'Part', 'single')] + array('numbers', 'int', 2)
                + array('list', 'string') + array('inherited', 'UInt64'))
        rows, stats = recover(tree)
        self.assertEqual(stats['accepted_collection_indices'], 4)
        self.assertEqual(rows[7], ('string', 'System.String', 'array_or_list', 1, 1))
        self.assertEqual(rows[8][1], 'Game.Part')
        self.assertEqual(rows[11], ('int', 'System.Int32', 'array_or_list', 2, 1))
        self.assertEqual(rows[12][1], 'System.UInt64')
        self.assertEqual(recover(tree, bound=False)[0], {11: rows[11]})

    def test_immediate_levels_unique_field_and_unresolved_only(self):
        tree = (array('list', 'float')[:-1] + [node(4, 'float', 'data')]
                + array('other', 'int') + array('shadow', 'int') + array('known', 'int')
                + [node(1, 'vector', 'list'), node(2, 'Part', 'other')]
                + array('missing', 'int', 2))
        self.assertEqual(recover(tree, accepted={9})[0], {})

    def test_color_width_and_pointer_uniqueness(self):
        rows, _ = recover(array('list', 'ColorRGBA', size=4) + array('other', 'ColorRGBA', size=16)
                          + array('inherited', 'PPtr<$Sprite>'))
        self.assertEqual(rows[7][1], 'UnityEngine.Color32')
        self.assertEqual(rows[9][1], 'UnityEngine.Color')
        self.assertEqual(rows[12][1], 'Example.Sprite')
        for wire in ('PPtr<Item>', 'PPtr<$Item>', 'Item', 'Array', 'vector', 'Missing'):
            with self.subTest(wire=wire):
                rows, stats = recover(array('list', wire))
                self.assertEqual(stats['unmapped_wire_indices'], 1)
                self.assertEqual(rows[7], (wire, None, 'array_or_list', 1, 0))

    def test_uint8_never_promoted(self):
        rows, stats = recover(array('list', 'UInt8') * 2)
        self.assertEqual(rows[7], ('UInt8', None, 'array_or_list', 2, 0))
        self.assertEqual(stats['skipped_uint8_indices'], 1)
        self.assertEqual(stats['unmapped_wire_indices'], 0)

    def test_conflicting_unmapped_and_filtered_votes_veto_promotion(self):
        for second in ('float', 'Missing', 'UInt8', 'GameGuard', 'SessionInfo', 'Detail'):
            with self.subTest(second=second):
                rows, stats = recover(array('list', 'int') * 2 + array('list', second))
                self.assertEqual(rows[7], (None, None, 'array_or_list', 3, 0))
                self.assertEqual(stats['ambiguous_collection_indices'], 1)
                self.assertEqual(stats['accepted_collection_indices'], 0)
                self.assertEqual(stats['filtered_collection_indices'],
                                 int(second in ('GameGuard', 'SessionInfo', 'Detail')))
        rows, _ = recover(array('list', 'ColorRGBA', size=4) + array('list', 'ColorRGBA', size=16))
        self.assertFalse(rows[7][-1])
        rows, _ = recover(array('list', 'Sprite') + array('list', 'PPtr<Sprite>'))
        self.assertFalse(rows[7][-1])

    def test_paths_names_and_field_use_redaction(self):
        with patch.dict(os.environ, USERNAME='AbC', USER='xy'), \
                patch.object(rc.getpass, 'getuser', return_value='Q'), \
                patch.object(Path, 'home', return_value=Path('Zelda')):
            unsafe = rc.privacy_filter()
        for value in ('prefixabcSuffix', 'x_ZELDA4', 'prefix_xy_v', 'q-item', 'SessionData',
                      'Org.BouncyCastle.Foo', r'C:\dir', r'\\share\file', 'x:/here',
                      '/usr', 'root=/Library/app', '/opt/x', '/System', '/private/x'):
            self.assertTrue(unsafe(value), value)
        self.assertFalse(unsafe('XylophoneQueue'))
        refs = [('api', 'Valid', 'items', 7), ('api', 'Valid', 'ignored', 8),
                ('api', 'GameGuard', 'items', 7), ('api', 'Valid', 'password', 7),
                ('player_state', 'Valid', 'items', 9), ('api', 'Valid', 'xabcx', 7)]
        rows, counts = rc.field_uses(refs, {7: 'System.Int32', 9: 'Token'}, unsafe)
        self.assertEqual(rows, [('api', 'Valid', 'items', 7, 'System.Int32')])
        self.assertEqual(counts, {'api': 3, 'player_state': 1})

    def test_no_double_counting_or_redacted_fields(self):
        with closing(sqlite3.connect(':memory:')) as db:
            for scope in ('api', 'player_state'):
                db.executescript(f"""
                    CREATE TABLE {scope}_types(type_id, full_name);
                    CREATE TABLE {scope}_fields(type_id, name, raw_type, resolution_source);
                    INSERT INTO {scope}_types VALUES(1,'Owner');
                    INSERT INTO {scope}_fields VALUES(1,'a','Type#7','unresolved'),
                      (1,'b','Type#7','inferred'),(1,'c','Other','unresolved');
                """)
            db.executescript("""
                CREATE TABLE sync_define_fields(field_name,metadata_type_index,name_redacted,
                    type_redacted,type_source,resolved_type);
                INSERT INTO sync_define_fields VALUES('a',7,0,0,'unresolved',NULL),
                    ('b',7,1,0,'unresolved',NULL),('c',7,0,1,'unresolved',NULL),
                    ('d',7,0,0,'property_getter','System.Int32');
            """)
            self.assertEqual(list(rc.field_refs(SimpleNamespace(game=[]), db, db)), [
                ('api', 'Owner', 'a', 7), ('player_state', 'Owner', 'a', 7),
                ('sync_define', rc.SYNC_OWNER, 'a', 7)])


class PublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.inputs = rc.Inputs(root, root / 'catalog', root / 'metadata')
        dest = self.inputs.dest
        dest.mkdir()
        paths = self.inputs.files()
        for key in ('catalog', 'metadata', 'declarations', 'evidence'):
            paths[key].write_bytes(key.encode())
        self.source = source = dict(catalog=sha256(b'catalog').hexdigest(),
                                    metadata=sha256(b'metadata').hexdigest(), version='4.6.4',
                                    declarations_sha256=sha256(b'declarations').hexdigest(),
                                    evidence_sha256=sha256(b'evidence').hexdigest())
        paths['code'].write_text(json.dumps(dict(version='4.6.4', dmm_catalog=source['catalog'],
                                                 dmm_metadata_sha256=source['metadata'])))
        paths['declaration_pins'].write_text(json.dumps(source))
        paths['api_catalog'].write_text(json.dumps(dict(source, errors=[], api_fields_total=0,
            api_fields_unresolved=0, player_state_fields_total=0, player_state_fields_unresolved=0)))
        paths['semantics'].write_text(json.dumps(dict(source, errors=[], sync_define_fields=0,
                                                       sync_define_typed=0)))
        for name in ('assets', 'api_catalog', 'semantics'):
            with closing(sqlite3.connect(dest / (name + '.sqlite3'))) as db, db:
                keys = rc.SOURCE[:1] if name == 'assets' else rc.SOURCE[:4]
                db.execute(f"CREATE TABLE source({','.join(keys)})")
                db.execute(f"INSERT INTO source VALUES({','.join('?' for k in keys)})",
                           tuple(source[k] for k in keys))
                if name == 'api_catalog':
                    db.execute('CREATE TABLE api_fields(resolution_source)')
                    db.execute('CREATE TABLE player_state_fields(resolution_source)')
                if name == 'semantics':
                    db.execute('CREATE TABLE sync_define_fields(type_source)')
        self.outputs = [dest / n for n in (rc.DB, rc.CSV, rc.SUMMARY)]
        for path in self.outputs:
            path.write_text('original')
        build = patch.object(rc, 'build', return_value=(dict(source, errors=[]), [], [], []))
        self.build = build.start()
        self.addCleanup(build.stop)

    def test_pin_rejection_before_staging(self):
        for key in ('catalog', 'metadata', 'evidence', 'declarations'):
            path = self.inputs.files()[key]
            orig = path.read_bytes()
            path.write_bytes(b'changed')
            with self.subTest(key=key), self.assertRaises(ValueError):
                rc.run(self.inputs)
            path.write_bytes(orig)
        with closing(sqlite3.connect(self.inputs.dest / 'assets.sqlite3')) as db, db:
            db.execute("UPDATE source SET catalog='wrong'")
        with self.assertRaisesRegex(ValueError, 'source mismatch'):
            rc.run(self.inputs)
        self.build.assert_not_called()

    def test_drift_after_staging_even_when_source_rows_still_match(self):
        stage = rc.stage_outputs

        def mutate(*args):
            stage(*args)
            with closing(sqlite3.connect(self.inputs.dest / 'api_catalog.sqlite3')) as db, db:
                db.execute('CREATE TABLE changed(x)')
        with patch.object(rc, 'stage_outputs', side_effect=mutate), self.assertRaisesRegex(
                ValueError, 'changed before publication'):
            rc.run(self.inputs)
        self.assertTrue(all(p.read_text() == 'original' for p in self.outputs))

    def test_rollback_on_last_replace(self):
        replace, installed = Path.replace, []

        def fault(src, dest):
            if src.name in (rc.DB, rc.CSV, rc.SUMMARY) and src.parent != self.inputs.dest:
                installed.append(src.name)
                if src.name == rc.SUMMARY:
                    raise OSError('injected')
            return replace(src, dest)
        with patch.object(Path, 'replace', fault), self.assertRaisesRegex(OSError, 'injected'):
            rc.run(self.inputs)
        self.assertEqual(installed, [rc.DB, rc.CSV, rc.SUMMARY])
        self.assertTrue(all(p.read_text() == 'original' for p in self.outputs))
        self.assertFalse(list(self.inputs.dest.glob('.*')))

    def test_no_unsafe_staging(self):
        with self.assertRaises(ValueError):
            rc.stage_outputs(self.inputs.dest, dict(self.source, errors=[], extra=['/Library']), [], [], [])
        with self.assertRaises(ValueError):
            rc.stage_outputs(self.inputs.dest, dict(self.source, errors=[]), [], [], [('Cookie',)])
        self.assertTrue(all(p.read_text() == 'original' for p in self.outputs))


class LiveSnapshot(unittest.TestCase):
    def test_pins_privacy_and_parity(self):
        inputs = rc.Inputs()
        if not (inputs.dest / rc.SUMMARY).is_file():
            self.skipTest('Local collection snapshot unavailable')
        summary = json.loads((inputs.dest / rc.SUMMARY).read_bytes())
        with rc.snapshot(inputs) as (source, _, data, dbs):
            self.assertEqual(source, {k: summary[k] for k in rc.SOURCE})
            self.assertEqual(summary['layouts_scanned'], 1535)
            self.assertEqual(dbs['assets'].execute('SELECT count(*) FROM layouts').fetchone(), (1535,))
            meta = rc.metadata_extract.Metadata(data['metadata'])
            self.assertEqual(min(meta.byval), 25061)
            inferred = rc.accepted_inferences(rc.csv_rows(data['evidence']))
            refs = list(rc.field_refs(meta, dbs['api_catalog'], dbs['semantics']))
        unsafe = rc.privacy_filter()
        self.assertFalse(any(map(unsafe, rc.summary_values(summary))))
        self.assertEqual(summary['errors'], [])
        with closing(rc.open_readonly(inputs.dest / rc.DB)) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            pins = db.execute('SELECT * FROM source').fetchall()
            self.assertEqual(pins, [tuple(source[k] for k in rc.SOURCE)])
            rows = db.execute('SELECT * FROM collection_types ORDER BY type_index').fetchall()
            uses = db.execute('SELECT * FROM collection_field_uses').fetchall()
        with (inputs.dest / rc.CSV).open(encoding='utf-8-sig', newline='') as stream:
            header, *csv_data = csv.reader(stream)
        self.assertEqual(header, list(rc.COLUMNS))
        for group in (pins, rows, uses, [header], csv_data):
            self.assertFalse(any(unsafe(v) for row in group for v in row))
        accepted = {i: t for i, w, t, k, n, ok in rows if ok}
        self.assertTrue(all(0 <= i < 25061 and i not in inferred and n > 0 and k == 'array_or_list'
                            and bool(ok) == bool(w and t) for i, w, t, k, n, ok in rows))
        self.assertEqual(len(accepted), summary['accepted_collection_indices'])
        self.assertEqual(len(accepted), 484)
        self.assertEqual(summary['ambiguous_collection_indices'], 0)
        self.assertEqual(summary['skipped_uint8_indices'], 0)
        self.assertEqual(summary['filtered_collection_indices'], sum(r[1] is None for r in rows))
        self.assertEqual(summary['unmapped_wire_indices'], sum(bool(r[1]) and not r[2] for r in rows))
        expected, filtered = rc.field_uses(refs, accepted, unsafe)
        self.assertCountEqual(uses, expected)
        self.assertEqual(summary['field_uses_filtered_by_scope'], dict(filtered))
        self.assertEqual(summary['field_uses_filtered'], sum(filtered.values()))
        self.assertEqual(summary['field_uses_stored'], len(uses))
        self.assertEqual(summary['field_uses_matched'], sum(idx in accepted for *_, idx in refs))
        counts = Counter((idx, s) for s, _, _, idx, t in uses)
        self.assertEqual(csv_data, [
            list(map(str, (*r[:5], *(counts[r[0], s] for s in rc.SCOPES)))) for r in rows if r[-1]])
        totals = Counter(r[0] for r in uses)
        self.assertEqual(totals, dict(assembly_csharp=1349, api=386, player_state=41, sync_define=13))
        for col, scope in zip(rc.COLUMNS[5:], rc.SCOPES, strict=True):
            self.assertEqual(summary[col + '_covered'], totals[scope])
        self.assertEqual(summary['sync_define_total_typed_with_collections'], 1083)
        self.assertEqual(Counter(t for s, _, _, _, t in uses if s == 'sync_define'),
                         {'System.Int32': 10, 'System.UInt64': 3})


if __name__ == '__main__':
    unittest.main()
