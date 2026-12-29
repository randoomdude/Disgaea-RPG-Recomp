"""Boundary and attribution checks for the native evidence index."""
import json
import sqlite3
import struct
import unittest

from metadata_extract import Metadata
from native_ranges import DEST, PE_HASH, ELF_HASH, checked, exception_sites, return_count, targets, uleb
from test_dmm import fixture


class NativeTests(unittest.TestCase):
    def test_aligned_arm_returns_only(self):
        words = [0xd65f03c0, 0xd65f0000, 0xd65f0bff, 0xd65f0fff, 0xd61f03c0, 0xd503201f]
        self.assertEqual(return_count(struct.pack('<6I', *words)), 4)
        self.assertEqual(return_count(bytes.fromhex('00c0035f d6000000')), 0)

    def test_unknown_build(self):
        with self.assertRaisesRegex(ValueError, 'Build mismatch'):
            checked(b'wrong native build', ELF_HASH)

    def test_uleb(self):
        self.assertEqual(uleb(b'\x80\x01', 0, 2), (128, 2))
        for bad in (b'\x80', b'\xff'*5, b'\xff'*4+b'\x10'):
            with self.assertRaises(ValueError):
                uleb(bad, 0, len(bad))

    def test_exception_intervals(self):
        # No landing pad, then a cleanup handler with no type action.
        table = bytes.fromhex('ffff0108 00080000 08041400')
        self.assertEqual(list(exception_sites(table, 0, 100, 24)),
                         [(100, 100, 108, None, 0), (100, 108, 112, 120, 0)])

    def test_invalid_intervals(self):
        for table in ['ffff0104 00081800', 'ffff0104 001c0000', 'ffff0104 02040000',
                      'ffff0108 00080000 04041400', 'ffff0104 001400', 'ffff0103 000400']:
            with self.subTest(table=table), self.assertRaises(ValueError):
                list(exception_sites(bytes.fromhex(table), 0, 100, 24))

    def test_method_ownership(self):
        m = Metadata(fixture())
        self.assertEqual(targets(m), ([], {'other': 2}))
        m.methods[1] = m.methods[0]
        with self.assertRaisesRegex(ValueError, 'Bad method'):
            targets(m)


@unittest.skipUnless((DEST / 'native.sqlite3').is_file(), 'requires local 4.6.4 native index')
class NativeIndexTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect((DEST / 'native.sqlite3').resolve().as_uri()+'?mode=ro', uri=True)
        self.addCleanup(self.db.close)

    def test_build_ids(self):
        self.assertEqual(dict(self.db.execute('select platform,digest from builds')),
                         {'windows': PE_HASH, 'android': ELF_HASH})

    def test_no_invented_method_links(self):
        cols = [r[1] for r in self.db.execute('pragma table_info(targets)')]
        self.assertEqual(cols, ['token', 'owner', 'method', 'signature', 'category'])
        self.assertEqual(self.db.execute("select count(*) from targets where owner='CommandUtility' "
                                         "and method='CalcDamage'").fetchone(), (1,))

    def test_all_intervals_contained(self):
        self.assertEqual(self.db.execute("""select count(*) from exceptions e
            left join android a on e.function_va=a.start_va
            where a.start_va is null or e.start_va<a.start_va or e.end_va>a.end_va
               or e.landing_va<a.start_va or e.landing_va>=a.end_va""").fetchone(), (0,))

    def test_android_unwind_directory(self):
        self.assertEqual(self.db.execute('select count(*) from android').fetchone(), (250049,))
        self.assertEqual(self.db.execute("""select count(*) from android a left join frames f
            on a.profile=f.id where f.id is null or a.end_va<=a.start_va""").fetchone(), (0,))

    def test_windows_unwind_directory(self):
        self.assertEqual(self.db.execute('select count(*) from windows').fetchone(), (181893,))
        self.assertEqual(self.db.execute("""select count(*) from windows
            where range_file_backed and unwind_file_backed""").fetchone(), (0,))

    def test_summary_consistent(self):
        report = json.loads((DEST / 'audit.json').read_text())
        self.assertEqual(sum(report['method_categories'].values()), 82515)
        self.assertEqual(report['android']['intervals'],
                         self.db.execute('select count(*) from exceptions').fetchone()[0])
        self.assertEqual(report['target_declarations'],
                         self.db.execute('select count(*) from targets').fetchone()[0])


if __name__ == '__main__':
    unittest.main()
