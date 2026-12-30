import codecs
from collections import Counter
from contextlib import closing
import csv
import gzip
from hashlib import sha256
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import recover_resource_paths as resource


def constants_csv(rows):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(('owner', 'field', 'type', 'value'))
    writer.writerows(rows)
    return codecs.BOM_UTF8 + stream.getvalue().encode('utf-8')


class TemplateTests(unittest.TestCase):
    def test_clean_import(self):
        result = subprocess.run(
            [sys.executable, '-B', '-c',
             "import sys, recover_resource_paths; assert 'UnityPy' not in sys.modules"],
            cwd=Path(__file__).resolve().parent, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_placeholders_are_positional_anchored_and_slash_free(self):
        template = resource.compile_template('ResourcePath', 'Example',
                                             'images/test/{1:D2}.{0:00}-{1}/{0}')
        self.assertEqual(template.category, 'images')
        self.assertEqual(template.placeholder_count, 4)
        index = resource.TemplateIndex([template])
        name = 'images/test/04.09-22/third'
        self.assertEqual(list(index.matches(name)), [(template, ('04', '09', '22', 'third'))])
        for invalid in ('x' + name, name + '/extra', 'images/test/.09-22/third',
                        'images/test/04x09-22/third', 'images/test/other/04.09-22/third',
                        'IMAGES/test/04.09-22/third'):
            with self.subTest(name=invalid):
                self.assertEqual(list(index.matches(invalid)), [])
        matches, links = resource.match_bundles(
            [name], [template], set(), {}, resource.Privacy(set()))
        self.assertEqual(matches, [(name, 'ResourcePath', 'Example', '04', '09', 0)])
        self.assertEqual(links, [])

    def test_prefix_index_partitions_static_segments_and_depth(self):
        templates = [resource.compile_template('ResourcePath', str(i), value)
                     for i, value in enumerate((
                         'images/test/static_{0}', 'images/test{0}/static',
                         'prefix{0}/test', '{0}_icon', 'images/test/exact',
                         'images/test/{0}/{1}', 'other/test/{0}',
                     ))]
        two, one, fallback, single_segment, literal, deeper, other = templates
        index = resource.TemplateIndex(templates)
        self.assertEqual(index.prefixes[('images', 'test'), 2], [two])
        self.assertEqual(index.prefixes[('images',), 2], [one])
        self.assertEqual(index.prefixes[(), 1], [fallback])
        self.assertEqual(index.prefixes[(), 0], [single_segment])
        self.assertEqual(index.prefixes[('images', 'test'), 3], [deeper])
        self.assertEqual(index.prefixes[('other', 'test'), 2], [other])
        self.assertEqual(list(index.matches('images/test/exact')), [(literal, ())])
        self.assertEqual(list(index.matches('images/test/static_one')), [(two, ('one',))])
        self.assertEqual(list(index.matches('images/test_b/static')), [(one, ('_b',))])
        self.assertEqual(list(index.matches('prefix_1/test')), [(fallback, ('_1',))])
        self.assertEqual(list(index.matches('some_icon')), [(single_segment, ('some',))])
        self.assertEqual(list(index.matches('images/test/a/b')), [(deeper, ('a', 'b'))])

    def test_literals_and_malformed_braces_match_only_exactly(self):
        for value in ('Atlas/common/literal', 'images/{0', 'images/0}', 'images/{name}',
                      'images/{0:}', 'images/{{0}}', 'images/{0:{1}', 'images/{0}/x}'):
            with self.subTest(value=value):
                template = resource.compile_template('ResourcePath', 'Literal', value)
                index = resource.TemplateIndex([template])
                self.assertIsNone(template.pattern)
                self.assertEqual(template.placeholder_count, 0)
                self.assertEqual(list(index.matches(value)), [(template, ())])
                self.assertEqual(list(index.matches(value.lower() + '/suffix')), [])
        literal = resource.compile_template('ResourcePath', 'Exact', 'Atlas/common/literal')
        self.assertEqual(list(resource.TemplateIndex([literal]).matches('atlas/common/literal')), [])

    def test_extraction_filters_only_candidate_strings_and_counts_them(self):
        raw = constants_csv((
            ('ResourcePath', 'Literal', 'System.String', 'unlinked'),
            ('ResourcePath', 'Empty', 'System.String', ''),
            ('ResourcePath', 'Number', 'System.Int32', '4'),
            ('Other', 'Path', 'System.String', 'sounds/demo/{0}'),
            ('Other', 'Uppercase', 'System.String', 'Sounds/demo'),
            ('Other', 'OtherRoot', 'System.String', 'unrelated/path'),
            ('GameGuard', 'Owner', 'System.String', 'images/demo'),
            ('ResourcePath', 'OAuthField', 'System.String', 'images/demo'),
            ('ResourcePath', 'Private', 'System.String', 'images/token'),
            ('ResourcePath', 'Username', 'System.String', 'images/LocalTester/icon'),
            ('ResourcePath', 'Rooted', 'System.String', '/tmp/path'),
        ))
        receipt = {'all_defaults': 11, 'string_defaults': 10}
        templates, filtered = resource.extract_templates(raw, receipt,
                                                         resource.Privacy({'localtester'}))
        self.assertEqual([template.key for template in templates],
                         [('Other', 'Path'), ('ResourcePath', 'Literal')])
        self.assertEqual(filtered, 5)
        with self.assertRaisesRegex(ValueError, 'counts disagree'):
            resource.extract_templates(raw, {**receipt, 'string_defaults': 9}, resource.Privacy())

    def test_entity_links_require_an_allowlisted_field_exact_format_and_master_id(self):
        character = resource.compile_template('ResourcePath', 'CharaIllustImage',
                                               'images/chara/illust/{0}')
        memory = resource.compile_template('ResourcePath', 'MemoryImage', 'images/memory/large/{0}')
        unlisted = resource.compile_template('ResourcePath', 'OtherIcon', 'images/chara/illust/{0}')
        changed = resource.compile_template('ResourcePath', 'CharaBattleIcon', 'images/gear/{0}')
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript('CREATE TABLE m_character(id INTEGER);'
                             'INSERT INTO m_character VALUES(7), (9);'
                             'CREATE TABLE m_memory(id INTEGER);'
                             'INSERT INTO m_memory VALUES(7), (8);')
            ids = resource.master_ids(db)
        names = [
            'images/chara/illust/007', 'images/chara/illust/8', 'images/chara/illust/7_1',
            'images/chara/illust/٧', 'images/chara/illust/+7', 'images/chara/illust/7\n',
            'images/chara/illust/9999999999999999999999', 'images/memory/large/8',
            'images/memory/large/9', 'images/gear/7',
        ]
        matches, links = resource.match_bundles(
            names, [character, memory, unlisted, changed], set(names[:1]), ids, resource.Privacy(set()))
        self.assertEqual(links, [
            (names[0], *character.key, 'm_character', 7),
            (names[7], *memory.key, 'm_memory', 8),
        ])
        self.assertIn((names[0], *character.key, '007', None, 1), matches)
        self.assertIn((names[7], *memory.key, '8', None, 0), matches)

    def test_privacy_rejects_paths_usernames_tokens_and_unstored_captures(self):
        policy = resource.Privacy({'LocalTester'})
        rejected = [
            r'C:\Users\Example\file', 'Z:/example', r'\\server\folder', r'\windows\folder',
            '//server/folder', 'file:///etc/config', 'localtester', 'images/LocalTester/icon',
            'Quick_LocalTester_Mode', 'Org.BouncyCastle', 'images/ApiOAuthStuff', 'App.Fuji.Dmm',
            'atlas/LocalTesterish/a',
        ]
        for root in ('tmp', 'opt', 'root', 'mnt', 'workspace', 'private', 'Volumes',
                     'Users', 'home', 'etc', 'var', 'usr', 'example'):
            rejected.extend((f'/{root}/asset', f'asset = "/{root}/asset"'))
        for value in rejected:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'Private string'):
                policy.validate(value, 'test')
        for value in ('images/tmp/asset', 'prefabs/{0:D2}/area/{1}'):
            policy.validate(value, 'test')
        policy.validate({'constants_sha256': 'abc'}, 'test', source_keys=True)
        with self.assertRaisesRegex(ValueError, 'Private string'):
            policy.validate({'counts': {'constants_sha256': 1}}, 'test', source_keys=True)
        with self.assertRaisesRegex(ValueError, 'Private string'):
            policy.validate({'value': 'constants_sha256'}, 'test', source_keys=True)

        template = resource.compile_template('ResourcePath', 'Item', 'images/test/{0}/{1}/{2}')
        names = ['images/test/a/b/c', 'images/test/a/b/MONO_cache',
                 'images/test/a/b/LocalTester', 'images/test/a/b/oauth']
        self.assertTrue(policy.permits(names[1]))
        matches, _ = resource.match_bundles(names, [template], set(), {}, policy)
        self.assertEqual(matches, [(names[0], *template.key, 'a', 'b', 0)])

    def test_privacy_rejects_embedded_usernames(self):
        policy = resource.Privacy({'ExampleAccount', 'Abc', 'Straße'})
        for value in ('xExampleAccountY', 'xEXAMPLEACCOUNTy', 'xAbcY', 'xSTRASSEY'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'Private string'):
                policy.validate(value, 'test')

    def test_privacy_rejects_env_only_usernames(self):
        for variable in ('USERNAME', 'USER'):
            with self.subTest(variable=variable):
                with (patch.object(Path, 'home', return_value=Path('FixtureHome')),
                      patch.dict(resource.os.environ, {variable: 'ExampleAccount'}, clear=True)):
                    policy = resource.Privacy()
                self.assertFalse(policy.permits('xExampleAccountY'))
                self.assertFalse(policy.permits('xFixtureHomeY'))

    def test_privacy_requires_boundaries_for_short_env_usernames(self):
        with (patch.object(Path, 'home', return_value=Path('FixtureHome')),
              patch.dict(resource.os.environ, {'USERNAME': 'A', 'USER': 'Jo'}, clear=True)):
            policy = resource.Privacy()
        for value in ('images/a/tile', 'images/JO/tile', 'atlas/tile_A', 'atlas/tile_jo'):
            with self.subTest(value=value):
                self.assertFalse(policy.permits(value))
        for value in ('animations/atlas/major', 'images/a1/jo2'):
            with self.subTest(value=value):
                self.assertTrue(policy.permits(value))


class PublicationTests(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.inputs = resource.Inputs(work / 'out', work / 'cache', work / 'data',
                                      work / 'master.sqlite3', expected_bundles=3)
        self.files = self.inputs.files()
        self.dest = self.inputs.destination
        for path in self.files.values():
            path.parent.mkdir(parents=True, exist_ok=True)
        self.names = ('images/chara/illust/7', 'images/chara/illust/8', 'masters/character')
        catalog = gzip.compress(json.dumps({'bundles': [{'name': n} for n in self.names]}).encode())
        metadata = b'synthetic metadata'
        self.catalog_sha = sha256(catalog).hexdigest()
        self.metadata_sha = sha256(metadata).hexdigest()
        self.files['catalog'].write_bytes(catalog)
        self.files['metadata'].write_bytes(metadata)
        self.write_json('code', version=resource.VERSION, dmm_catalog=self.catalog_sha,
                        dmm_metadata_sha256=self.metadata_sha)
        self.write_json('verified', metadata=self.metadata_sha, all_defaults=1, string_defaults=1)
        self.write_json('manifest_summary', catalog=self.catalog_sha, version=resource.VERSION,
                        manifest_bundles=3, manifest_linked_bundles=1, errors=[])
        self.files['constants'].write_bytes(constants_csv((
            ('ResourcePath', 'CharaIllustImage', 'System.String', 'images/chara/illust/{0}'),
        )))
        with closing(sqlite3.connect(self.files['manifest_db'])) as db, db:
            db.execute('CREATE TABLE source(catalog TEXT, version TEXT)')
            db.execute('INSERT INTO source VALUES (?, ?)', (self.catalog_sha, resource.VERSION))
            db.execute('CREATE TABLE manifest(bundle TEXT PRIMARY KEY, link_count INTEGER)')
            db.executemany('INSERT INTO manifest VALUES (?, ?)', zip(self.names, (1, 0, 0)))
        with closing(sqlite3.connect(self.files['master_db'])) as db, db:
            db.execute('CREATE TABLE resources(path TEXT PRIMARY KEY)')
            db.executemany('INSERT INTO resources VALUES (?)', ((name,) for name in self.names))
            db.executescript('CREATE TABLE m_character(id INTEGER PRIMARY KEY);'
                             'INSERT INTO m_character VALUES (7);'
                             'CREATE TABLE m_memory(id INTEGER PRIMARY KEY);')

    def write_json(self, key, **values):
        self.files[key].write_text(json.dumps(values), encoding='utf-8')

    def test_invalid_input_pins_rejected_before_staging(self):
        changes = {
            'code': ('version', '4.6.3'),
            'manifest_summary': ('catalog', '0' * 64),
            'verified': ('metadata', '0' * 64),
        }
        cases = {**changes, 'catalog': None, 'metadata': None,
                 'manifest_db': 'UPDATE source SET version = "4.6.3"',
                 'master_db': 'DELETE FROM resources'}
        for name, change in cases.items():
            path = self.files[name]
            original = path.read_bytes()
            with self.subTest(name=name):
                if isinstance(change, tuple):
                    receipt = json.loads(original)
                    receipt[change[0]] = change[1]
                    self.write_json(name, **receipt)
                elif change:
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute(change)
                else:
                    path.write_bytes(original + b'changed')
                try:
                    with patch.object(resource, 'stage_outputs') as stage, \
                            patch.object(resource, 'publish_atomic_set') as publish:
                        with self.assertRaisesRegex(ValueError, 'pin|version|inventory'):
                            resource.build(self.inputs)
                        stage.assert_not_called()
                        publish.assert_not_called()
                finally:
                    path.write_bytes(original)

    def test_drift_after_initial_read_is_rejected_before_staging(self):
        report = resource.report

        def change_then_report(*args):
            constants = self.files['constants']
            constants.write_bytes(constants.read_bytes() + b'\n')
            return report(*args)

        with patch.object(resource, 'report', side_effect=change_then_report), \
                patch.object(resource, 'stage_outputs') as stage, \
                patch.object(resource, 'publish_atomic_set') as publish:
            with self.assertRaisesRegex(ValueError, 'changed while staging: constants'):
                resource.build(self.inputs)
            stage.assert_not_called()
            publish.assert_not_called()

    def test_every_input_is_rechecked_after_staging(self):
        stage_outputs = resource.stage_outputs
        for name, path in self.files.items():
            original = path.read_bytes()

            def stage_then_change(*args):
                stage_outputs(*args)
                if name in resource.DATABASE_INPUTS:
                    with closing(sqlite3.connect(path)) as db, db:
                        db.execute('CREATE TABLE drift(id INTEGER)')
                else:
                    path.write_bytes(original + b'changed')

            try:
                with self.subTest(name=name), \
                        patch.object(resource, 'stage_outputs', side_effect=stage_then_change), \
                        patch.object(resource, 'publish_atomic_set') as publish:
                    with self.assertRaisesRegex(ValueError, f'changed while staging: {name}'):
                        resource.build(self.inputs)
                    publish.assert_not_called()
                    for output in resource.OUTPUTS:
                        self.assertFalse((self.dest / output).exists())
            finally:
                path.write_bytes(original)

    def test_atomic_publish_rolls_back_when_final_replace_fails(self):
        old = {resource.DB_NAME: b'old SQLite', resource.SUMMARY_NAME: b'old summary'}
        for name, data in old.items():
            (self.dest / name).write_bytes(data)
        replace = Path.replace
        attempts = []

        def fail_summary(src, target):
            if src.parent.name.startswith('.resource-paths-'):
                attempts.append(src.name)
                if src.name == resource.SUMMARY_NAME:
                    raise OSError('simulated summary replace failure')
            return replace(src, target)

        with patch.object(Path, 'replace', fail_summary):
            with self.assertRaisesRegex(OSError, 'simulated summary replace failure'):
                resource.build(self.inputs)
        self.assertEqual(attempts, list(resource.OUTPUTS))
        self.assertEqual({name: (self.dest / name).read_bytes() for name in old}, old)
        self.assertFalse((self.dest / resource.CSV_NAME).exists())
        self.assertEqual(list(self.dest.glob('.resource-paths-*')), [])
        self.assertEqual(list(self.dest.glob('.*.bak')), [])
        summary, _ = resource.build(self.inputs)
        self.assertEqual(summary['bundles_newly_attributed'], 1)
        self.assertEqual(summary['template_entity_links'], 1)

    def test_staged_output_scanners_reject_values_and_json_keys(self):
        resource.build(self.inputs)
        privacy = resource.Privacy({'localtester'})
        csv_path = self.dest / resource.CSV_NAME
        csv_contents = csv_path.read_bytes()
        with csv_path.open('a', encoding='utf-8') as stream:
            stream.write('images/localtester/icon\n')
        with self.assertRaisesRegex(ValueError, 'CSV cell'):
            resource.validate_outputs(self.dest, privacy)
        csv_path.write_bytes(csv_contents)

        summary_path = self.dest / resource.SUMMARY_NAME
        summary_contents = summary_path.read_bytes()
        for injection in ({'extra': {'/private/area': 1}}, {'extra': 'GameGuard'}):
            with self.subTest(injection=injection):
                data = json.loads(summary_contents)
                summary_path.write_text(json.dumps(data | injection), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'JSON summary'):
                    resource.validate_outputs(self.dest, privacy)
        summary_path.write_bytes(summary_contents)

        with closing(sqlite3.connect(self.dest / resource.DB_NAME)) as db, db:
            db.execute('UPDATE bundle_matches SET param0 = ?', ('/mnt/work/file',))
        with self.assertRaisesRegex(ValueError, 'SQLite row'):
            resource.validate_outputs(self.dest, privacy)
        with closing(sqlite3.connect(self.dest / resource.DB_NAME)) as db, db:
            db.execute('UPDATE bundle_matches SET field = ?', ('BrokenReference',))
        with self.assertRaisesRegex(ValueError, 'foreign key check'):
            resource.validate_outputs(self.dest, privacy)


class LiveSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = resource.Inputs()
        cls.dest = cls.inputs.destination
        cls.files = cls.inputs.files()
        if not all(path.is_file() for path in cls.files.values()):
            raise unittest.SkipTest('Pinned offline snapshot inputs are unavailable')
        cls.summary = json.loads((cls.dest / resource.SUMMARY_NAME).read_text(encoding='utf-8'))
        cls.receipt = json.loads(cls.files['manifest_summary'].read_bytes())

    def test_live_sources_output_integrity_and_privacy(self):
        summary = self.summary
        resource.validate_outputs(self.dest, resource.Privacy())
        code = json.loads(self.files['code'].read_bytes())
        self.assertEqual(summary['catalog'], code['dmm_catalog'])
        self.assertEqual(summary['catalog'], self.receipt['catalog'])
        self.assertEqual(summary['metadata'], code['dmm_metadata_sha256'])
        self.assertEqual(summary['version'], resource.VERSION)
        for key in ('constants', 'manifest_summary'):
            self.assertEqual(summary[key + '_sha256'], sha256(self.files[key].read_bytes()).hexdigest())
        with closing(resource.readonly(self.dest / resource.DB_NAME)) as db:
            self.assertEqual(db.execute('SELECT * FROM source').fetchall(),
                             [tuple(summary[key] for key in resource.SOURCE_COLUMNS)])
        self.assertEqual(self.receipt['manifest_bundles'], resource.BUNDLE_COUNT)
        self.assertEqual(summary['bundles_total'], resource.BUNDLE_COUNT)
        self.assertEqual(summary['errors'], [])

    def test_live_csv_and_database_attribution_agree_with_manifest(self):
        summary = self.summary
        with (self.dest / resource.CSV_NAME).open(encoding='utf-8', newline='') as stream:
            reader = csv.reader(stream)
            self.assertEqual(next(reader), list(resource.COVERAGE_COLUMNS))
            coverage = [tuple(row[:3]) + tuple(map(int, row[3:5])) + (row[5],)
                        + tuple(map(int, row[6:])) for row in reader]
        with closing(resource.readonly(self.dest / resource.DB_NAME)) as db, \
                closing(resource.readonly(self.files['manifest_db'])) as manifest:
            self.assertEqual(coverage, db.execute('SELECT * FROM templates ORDER BY owner, field').fetchall())
            linked = {bundle for bundle, in manifest.execute('SELECT bundle FROM manifest WHERE link_count > 0')}
            self.assertEqual(len(linked), self.receipt['manifest_linked_bundles'])
            rows = db.execute('SELECT bundle, owner, field, was_manifest_linked FROM bundle_matches').fetchall()
        counts = Counter((owner, field) for _, owner, field, _ in rows)
        newly = Counter((owner, field) for _, owner, field, flag in rows if not flag)
        self.assertTrue(all(flag == (bundle in linked) for bundle, _, _, flag in rows))
        self.assertTrue(all((counts[row[:2]], newly[row[:2]]) == row[-2:] for row in coverage))
        matched = {bundle for bundle, *_ in rows}
        expected = dict(
            templates_total=len(coverage),
            resource_path_templates=sum(row[0] == resource.OWNER for row in coverage),
            other_path_templates=sum(row[0] != resource.OWNER for row in coverage),
            templates_matched=sum(row[6] > 0 for row in coverage),
            templates_unmatched=sum(row[6] == 0 for row in coverage),
            templates_parameterized=sum(row[3] == 1 for row in coverage),
            templates_literal=sum(row[3] == 0 for row in coverage),
            category_counts=dict(Counter(row[5] for row in coverage)),
            template_match_rows=len(rows),
            bundles_matched=len(matched),
            bundles_already_manifest_linked=len(matched & linked),
            bundles_newly_attributed=len(matched - linked),
            combined_attributed_bundles=len(matched | linked),
        )
        self.assertEqual({key: summary[key] for key in expected}, expected)
        verified = json.loads(self.files['verified'].read_bytes())
        templates, filtered = resource.extract_templates(self.files['constants'].read_bytes(),
                                                         verified, resource.Privacy())
        self.assertEqual(summary['templates_filtered'], filtered)
        self.assertEqual([row[:6] for row in coverage],
                         [(*t.key, t.value, int(t.pattern is not None), t.placeholder_count, t.category)
                          for t in templates])

    def test_live_entity_rows_are_allowlisted_and_match_master_ids(self):
        with closing(resource.readonly(self.dest / resource.DB_NAME)) as db, \
                closing(resource.readonly(self.files['master_db'])) as master:
            rows = db.execute('''
                SELECT e.bundle, e.owner, e.field, e.entity_table, e.entity_id, b.param0, t.template
                FROM template_entity_links e
                JOIN bundle_matches b USING(bundle, owner, field)
                JOIN templates t USING(owner, field)
            ''').fetchall()
            ids = {table: {i for i, in master.execute(f'SELECT id FROM "{table}"')}
                   for table in ('m_character', 'm_memory')}
        self.assertEqual(len(rows), self.summary['template_entity_links'])
        self.assertGreater(len(rows), 0)
        self.assertEqual(len({row[0] for row in rows}), self.summary['template_entity_bundles'])
        for _, owner, field, table, entity_id, capture, template in rows:
            self.assertEqual(resource.ENTITY_RULES[owner, field], (template, table))
            self.assertRegex(capture, r'^[0-9]+$')
            self.assertEqual(int(capture), entity_id)
            self.assertIn(entity_id, ids[table])


if __name__ == '__main__':
    unittest.main()
