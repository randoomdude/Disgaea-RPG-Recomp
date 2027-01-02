"""Tests for Pass 14 Track 1: recover_native_registration.py."""
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import zipfile

from metadata31 import Metadata31
import recover_native_registration as nr


def make_minimal_pe64(export_names=(b'il2cpp_init', b'mono_string_new')):
    """Build a minimal valid PE64 binary with one .rdata section and an export directory."""
    sec_rva = 0x1000
    sec_raw = 0x200
    # Layout inside .rdata:
    # 0x000..0x028: IMAGE_EXPORT_DIRECTORY (40 bytes)
    # 0x028..: AddressOfFunctions (4 * N)
    # ...: AddressOfNames (4 * N)
    # ...: AddressOfNameOrdinals (2 * N)
    # ...: DLL name + export strings
    n = len(export_names)
    exp_dir_size = 40
    funcs_off = exp_dir_size
    names_off = funcs_off + 4 * n
    ords_off = names_off + 4 * n
    strs_off = ords_off + 2 * n

    dll_name = b'TestAssembly.dll\0'
    cursor = strs_off + len(dll_name)
    name_rvas = []
    blob_parts = [dll_name]
    for name in export_names:
        name_rvas.append(sec_rva + cursor)
        item = name + b'\0'
        blob_parts.append(item)
        cursor += len(item)

    exp_table_size = cursor
    sec_buf = bytearray(max(0x200, ((cursor + 0x1ff) // 0x200) * 0x200))
    struct.pack_into(
        '<IIHHIIIIIII', sec_buf, 0,
        0, 0, 0, 0,
        sec_rva + strs_off,   # Name RVA
        1,                    # Base
        n,                    # NumberOfFunctions
        n,                    # NumberOfNames
        sec_rva + funcs_off,  # AddressOfFunctions
        sec_rva + names_off,  # AddressOfNames
        sec_rva + ords_off,   # AddressOfNameOrdinals
    )
    for i in range(n):
        struct.pack_into('<I', sec_buf, funcs_off + 4 * i, sec_rva + strs_off + i)
        struct.pack_into('<I', sec_buf, names_off + 4 * i, name_rvas[i])
        struct.pack_into('<H', sec_buf, ords_off + 2 * i, i)
    sec_buf[strs_off:strs_off + sum(len(p) for p in blob_parts)] = b''.join(blob_parts)

    dos = bytearray(64)
    dos[0:2] = b'MZ'
    struct.pack_into('<I', dos, 60, 64)

    pe_sig = b'PE\0\0'
    coff = struct.pack('<HHIIIHH', 0x8664, 1, 0, 0, 0, 240, 0x2022)
    opt = bytearray(240)
    struct.pack_into('<H', opt, 0, 0x20b)        # PE32+
    struct.pack_into('<I', opt, 56, 0x2000)       # SizeOfImage
    struct.pack_into('<I', opt, 60, 0x200)        # SizeOfHeaders
    struct.pack_into('<I', opt, 108, 16)          # NumberOfRvaAndSizes
    struct.pack_into('<II', opt, 112, sec_rva, exp_table_size)  # EXPORT DataDirectory

    sec_hdr = struct.pack(
        '<8sIIIIIIHHI',
        b'.rdata\0\0',
        len(sec_buf),
        sec_rva,
        len(sec_buf),
        sec_raw,
        0, 0, 0, 0,
        0x40000040,
    )
    headers = bytes(dos) + pe_sig + coff + bytes(opt) + sec_hdr
    headers = headers.ljust(sec_raw, b'\0')
    return headers + bytes(sec_buf)


def make_minimal_elf64():
    """Build a minimal valid AArch64 ELF64 binary with PT_LOAD, PT_NOTE, and .shstrtab."""
    shstrtab = b'\0.shstrtab\0'
    ehdr_size = 64
    phdr_size = 56
    shdr_size = 64
    phnum = 2
    shnum = 2

    phoff = ehdr_size
    payload_off = phoff + phnum * phdr_size
    payload = b'libil2cpp.so\0\x01\x02\x03\x04'
    shstr_off = payload_off + len(payload)
    shoff = shstr_off + len(shstrtab)
    total_size = shoff + shnum * shdr_size

    ehdr = struct.pack(
        '<16sHHIQQQIHHHHHH',
        b'\x7fELF\x02\x01\x01' + b'\0' * 9,
        3,              # ET_DYN
        183,            # EM_AARCH64
        1,              # EV_CURRENT
        0,              # e_entry
        phoff,          # e_phoff
        shoff,          # e_shoff
        0,              # e_flags
        ehdr_size,
        phdr_size,
        phnum,
        shdr_size,
        shnum,
        1,              # e_shstrndx
    )
    ph_load = struct.pack('<IIQQQQQQ', 1, 5, 0, 0, 0, total_size, total_size, 0x1000)
    ph_note = struct.pack('<IIQQQQQQ', 4, 4, payload_off, payload_off, payload_off, 4, 4, 4)
    sh_null = struct.pack('<IIQQQQIIQQ', 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    sh_str = struct.pack('<IIQQQQIIQQ', 1, 3, 0, 0, shstr_off, len(shstrtab), 0, 0, 1, 0)
    return ehdr + ph_load + ph_note + payload + shstrtab + sh_null + sh_str


def synthetic_metadata():
    """Minimal Metadata31 instance exercising all Part C tables and privacy redaction."""
    meta = Metadata31.__new__(Metadata31)
    strings = [
        'Assembly-CSharp',          # 0
        'Assembly-CSharp.dll',      # 1
        'Mono.Security',            # 2 (triggers SENSITIVE -> redacted)
        'System',                   # 3
        'RootType',                 # 4
        'NestedType',               # 5
        'IFace',                    # 6
    ]
    meta.string = lambda idx: strings[idx]
    meta.images = [
        # [0]=nameIndex, [1]=assemblyIndex, [2]=typeStart, [3]=typeCount, [4]=exportedTypeStart, [5]=exportedTypeCount
        (1, 0, 0, 2, 0, 1, 0, 0, 0, 0),
        (3, 1, 2, 1, 1, 0, 0, 0, 0, 0),
    ]
    t0 = [0] * 26
    t0[0], t0[2], t0[8], t0[9], t0[12], t0[13], t0[16], t0[18], t0[20], t0[22] = (
        4, 100, 0, 0, 0, 0, 3, 2, 1, 1
    )
    t1 = [0] * 26
    t1[0], t1[2], t1[8], t1[9], t1[12], t1[13], t1[16], t1[18], t1[20], t1[22] = (
        5, 101, 2, 3, 1, 1, 0, 0, 0, 0
    )
    t2 = [0] * 26
    t2[0], t2[2], t2[8], t2[9], t2[12], t2[13], t2[16], t2[18], t2[20], t2[22] = (
        6, 102, 2, 3, 1, 1, 0, 0, 0, 0
    )
    meta.types = [t0, t1, t2]
    meta.fields = [(0, 100, 0x04000001), (0, 101, 0x04000002)]
    # 3 methods on Assembly-CSharp: other, abstract, generic_method
    meta.methods = [
        (0, 0, 100, 0, 0, -1, 0x06000001, 0x0000, 0, 0xffff, 0),
        (0, 0, 100, 0, 0, -1, 0x06000002, 0x0400, 0, 0, 0),
        (0, 0, 100, 0, 0, 0, 0x06000003, 0x0000, 0, 0xffff, 0),
    ]
    a0 = (0, 0x20000001, 0, 1, 0) + (0,) * 11
    a1 = (1, 0x20000002, 1, 0, 2) + (0,) * 11
    meta.tables = {
        21: [a0, a1],
        23: [(1,)],
        27: [(0, 2)],
        26: [(100,), (999,)],
        22: [(100, 1)],
        9: [(0, 100, 4), (1, 999, 8)],
        15: [(1,)],
        16: [(102,)],
        30: [(0,)],
    }
    meta.records = lambda section, fmt: meta.tables[section]
    return meta


class NativeRegistrationUnitTests(unittest.TestCase):
    def test_subprocess_unitypy_free(self):
        code = (
            'import sys, recover_native_registration; '
            "assert 'UnityPy' not in sys.modules; "
            "assert 'metadata_extract' not in sys.modules; "
            "assert 'native_ranges' not in sys.modules"
        )
        proc = subprocess.run([sys.executable, '-B', '-c', code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_privacy_helpers(self):
        nr.validate_text('il2cpp_init', set())
        nr.validate_text('.pdata I', set())
        for bad in ('Mono.Security', 'il2cpp_class_get_type_token', 'il2cpp_class_is_assignable_from',
                    'C:\\Users\\alice', 'GameGuard', 'mono_string_new'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                nr.validate_text(bad, {'alice'})
        nr.validate_json({'version': '4.6.4', 'sqlite_sha256': 'abc'}, set())
        with self.assertRaises(ValueError):
            nr.validate_json({'token_name': 'ok'}, set())

    def test_entropy_and_export_buckets(self):
        self.assertEqual(nr.shannon_entropy(b''), 0.0)
        z = nr.shannon_entropy(b'\x00' * 128)
        self.assertEqual(z, 0.0)
        self.assertFalse(str(z).startswith('-'))
        self.assertAlmostEqual(nr.shannon_entropy(bytes(range(256))), 8.0, places=9)

        expected = {
            'il2cpp_init': 'il2cpp_api',
            'BrotliDecoderDecompress': 'brotli',
            'SystemNative_GetEnv': 'system_native',
            'GlobalizationNative_Init': 'system_native',
            'DllCanUnloadNow': 'com_or_zlib',
            'CreateZStream': 'com_or_zlib',
            'CloseNLSocket': 'com_or_zlib',
            'Flush': 'com_or_zlib',
            'ReadEvents': 'com_or_zlib',
            'mono_string_new': 'other',
        }
        for sym, bucket in expected.items():
            self.assertEqual(nr.categorize_pe_export(sym), bucket)

    def test_synthetic_metadata_indexing_and_corruption(self):
        meta = synthetic_metadata()
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('PRAGMA foreign_keys=ON')
        db.executescript(nr.SCHEMA)
        redactions = nr.Counter()
        info = nr.index_metadata_tables(db, meta, redactions, set())
        self.assertEqual(info['assemblies'], 2)
        self.assertEqual(info['redacted_assemblies'], 1)
        self.assertEqual(info['assembly_csharp_refs'], 1)
        self.assertEqual(info['indirect_call_params_resolved'], 1)
        self.assertEqual(info['field_refs_resolved'], 1)
        self.assertEqual(info['field_marshaled_sizes_resolved'], 1)
        self.assertEqual(info['nested_types'], 1)
        self.assertEqual(info['type_interfaces_resolved'], 1)
        self.assertEqual(info['exported_types'], 1)
        self.assertEqual(info['method_mapping_categories'], {'abstract': 1, 'generic_method': 1, 'other': 1})
        self.assertEqual(
            db.execute('SELECT name, name_redacted FROM assemblies ORDER BY assembly_id').fetchall(),
            [('Assembly-CSharp', 0), ('[REDACTED]', 1)],
        )
        self.assertEqual(db.execute('SELECT field_id FROM field_refs').fetchall(), [(1,)])

        # Corruption checks
        bad_meta = synthetic_metadata()
        bad_meta.tables[22] = [(100, 99)]
        db2 = sqlite3.connect(':memory:')
        self.addCleanup(db2.close)
        db2.executescript(nr.SCHEMA)
        with self.assertRaisesRegex(ValueError, 'Field ref local index'):
            nr.index_metadata_tables(db2, bad_meta, nr.Counter(), set())

        bad_meta2 = synthetic_metadata()
        bad_meta2.tables[27] = [(1, 1)]
        db3 = sqlite3.connect(':memory:')
        self.addCleanup(db3.close)
        db3.executescript(nr.SCHEMA)
        with self.assertRaisesRegex(ValueError, 'indirect_call_params'):
            nr.index_metadata_tables(db3, bad_meta2, nr.Counter(), set())

    def test_synthetic_end_to_end_pe_elf_and_target_rejection(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pe_path = root / 'GameAssembly.dll'
            pe_path.write_bytes(make_minimal_pe64())

            apk_buf = io.BytesIO()
            with zipfile.ZipFile(apk_buf, 'w') as apk:
                apk.writestr('lib/arm64-v8a/libil2cpp.so', make_minimal_elf64())
            xapk_path = root / 'game.xapk'
            with zipfile.ZipFile(xapk_path, 'w') as outer:
                outer.writestr('config.arm64_v8a.apk', apk_buf.getvalue())

            native_db = root / 'native.sqlite3'
            with closing(sqlite3.connect(native_db)) as ndb:
                ndb.executescript(
                    'CREATE TABLE windows(start_rva INTEGER, end_rva INTEGER, unwind_rva INTEGER, '
                    'range_file_backed INTEGER, unwind_file_backed INTEGER);'
                    'CREATE TABLE android(start_va INTEGER, end_va INTEGER, fde INTEGER, '
                    'cie INTEGER, lsda INTEGER, empty_bytes INTEGER, profile INTEGER);'
                    'CREATE TABLE targets(token INTEGER PRIMARY KEY, owner TEXT, method TEXT, signature TEXT, category TEXT);'
                )
                ndb.execute('INSERT INTO targets VALUES(1, "BattleCharacter", "Foo", "void Foo()", "other")')
                ndb.commit()

            audit_path = root / 'audit.json'
            audit_path.write_text(json.dumps({
                'version': '4.6.4',
                'windows': {'sha256': ''},
                'android': {'sha256': '', 'aligned_return_encodings': 0, 'defined_function_symbols': 0},
                'verified_gameplay_bodies': 0,
            }), encoding='utf-8')
            code_path = root / 'code.json'
            code_path.write_text(json.dumps({'version': '4.6.4'}), encoding='utf-8')

            out_dir = root / 'out'
            meta_bytes = nr.DEFAULT_METADATA.read_bytes()
            meta_path = root / 'global-metadata.dat'
            meta_path.write_bytes(meta_bytes)

            summary = nr.build(
                out=out_dir,
                code_path=code_path,
                native_db_path=native_db,
                native_audit_path=audit_path,
                pe_path=pe_path,
                xapk_path=xapk_path,
                metadata_path=meta_path,
                verify_pins=False,
            )
            self.assertEqual(summary['pe']['exports'], 2)
            self.assertEqual(summary['pe']['redacted_exports'], 1)
            self.assertEqual(summary['elf']['segments'], 2)
            self.assertEqual(summary['elf']['load_segments'], 1)
            self.assertEqual(summary['elf']['sections'], 1)
            self.assertEqual(summary['verified_native_bodies'], 0)

            # Target owner leak in PE exports must raise and leave previous output untouched
            before = (out_dir / nr.DB_NAME).read_bytes()
            pe_bad = root / 'BadGameAssembly.dll'
            pe_bad.write_bytes(make_minimal_pe64((b'BattleCharacter_Foo',)))
            with self.assertRaisesRegex(ValueError, 'target class export'):
                nr.build(
                    out=out_dir,
                    code_path=code_path,
                    native_db_path=native_db,
                    native_audit_path=audit_path,
                    pe_path=pe_bad,
                    xapk_path=xapk_path,
                    metadata_path=meta_path,
                    verify_pins=False,
                )
            self.assertEqual(before, (out_dir / nr.DB_NAME).read_bytes())


class NativeRegistrationLiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db_path = nr.DEFAULT_RECOVERY / nr.DB_NAME
        cls.summary_path = nr.DEFAULT_RECOVERY / nr.SUMMARY_NAME
        cls.summary = json.loads(cls.summary_path.read_text(encoding='utf-8'))

    def test_live_row_counts_and_metrics(self):
        expected_counts = {
            'pe_sections': 7,
            'pe_data_directories': 6,
            'pe_imports': 2,
            'pe_exports': 386,
            'elf_segments': 10,
            'elf_sections': 4,
            'anchor_checks': 10,
            'assemblies': 66,
            'assembly_refs': 364,
            'indirect_call_ranges': 2994,
            'indirect_call_params': 9177,
            'field_refs': 838,
            'field_marshaled_sizes': 6636,
            'nested_types': 9901,
            'type_interfaces': 9501,
            'exported_types': 2046,
            'method_mapping_categories': 5,
            'provenance': 1,
        }
        with closing(nr.readonly(self.db_path)) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            for table, expected in expected_counts.items():
                actual = db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                self.assertEqual(actual, expected, table)

            self.assertEqual(
                db.execute('SELECT sum(name_redacted) FROM assemblies').fetchone()[0], 1
            )
            self.assertEqual(
                db.execute("SELECT ref_count FROM assemblies WHERE name='Assembly-CSharp'").fetchone()[0], 32
            )
            self.assertEqual(
                db.execute('SELECT count(type_id) FROM indirect_call_params').fetchone()[0], 7810
            )
            self.assertEqual(
                db.execute('SELECT count(field_id) FROM field_refs').fetchone()[0], 838
            )
            self.assertEqual(
                db.execute('SELECT count(type_id) FROM field_marshaled_sizes').fetchone()[0], 6618
            )
            self.assertEqual(
                db.execute('SELECT count(interface_type_id) FROM type_interfaces').fetchone()[0], 6760
            )
            self.assertEqual(
                dict(db.execute('SELECT category, method_count FROM method_mapping_categories')),
                {'other': 80327, 'abstract': 1164, 'runtime': 492, 'generic_method': 483, 'platform_import': 49},
            )
            prov = db.execute('SELECT metadata_sha256, pe_sha256, elf_sha256, verified_native_bodies FROM provenance').fetchone()
            self.assertEqual(prov, (nr.METADATA_SHA256, nr.PE_HASH, nr.ELF_HASH, 0))
            self.assertEqual(
                db.execute("SELECT count(*) FROM pe_exports WHERE name='[REDACTED]'").fetchone()[0],
                121,
            )

    def test_live_privacy_and_summary_digest(self):
        usernames = nr.local_usernames()
        nr.scan_db_privacy(self.db_path, usernames)
        nr.validate_json(self.summary, usernames)
        self.assertEqual(nr.sha256_file(self.db_path), self.summary['sqlite_sha256'])
        self.assertEqual(self.summary['verified_native_bodies'], 0)
        self.assertEqual(self.summary['pe']['target_class_exports'], 0)

    def test_isolated_deterministic_rebuild(self):
        with TemporaryDirectory() as tmp:
            rebuilt_summary = nr.build(out=Path(tmp))
            self.assertEqual(
                nr.sha256_file(Path(tmp) / nr.DB_NAME),
                nr.sha256_file(self.db_path),
            )
            self.assertEqual(rebuilt_summary, self.summary)
            self.assertEqual(
                (Path(tmp) / nr.SUMMARY_NAME).read_bytes(),
                self.summary_path.read_bytes(),
            )


if __name__ == '__main__':
    unittest.main()
