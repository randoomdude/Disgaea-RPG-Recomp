"""Unit, synthetic, privacy, and live-metadata verification tests for Pass 14 custom attributes."""
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import recover_attributes as ra
from metadata31 import Metadata31


def enc_cu(val):
    if val < 128:
        return bytes([val])
    if val < 16384:
        return bytes([0x80 | (val >> 8), val & 0xFF])
    if val < 0x20000000:
        return struct.pack('>I', val | 0xC0000000)
    if val == 0xFFFFFFFE:
        return b'\xFE'
    if val == 0xFFFFFFFF:
        return b'\xFF'
    return b'\xF0' + struct.pack('<I', val)


def enc_ci(val):
    if val == -2147483648:
        return enc_cu(0xFFFFFFFF)
    u = (-val << 1) - 1 if val < 0 else (val << 1)
    return enc_cu(u)


def make_synthetic_metadata(
    strings,
    types,
    methods,
    fields,
    props,
    params,
    events,
    images,
    assemblies,
    attr_data,
    attr_ranges,
):
    """Assemble a valid IL2CPP v31 global-metadata.dat byte buffer for tests."""
    str_blob = bytearray()
    str_offsets = {}
    for s in strings:
        if s not in str_offsets:
            str_offsets[s] = len(str_blob)
            str_blob.extend(s.encode('utf-8') + b'\x00')

    sections_data = {
        2: bytes(str_blob),
        3: b''.join(struct.pack('<6i', *e) for e in events),
        4: b''.join(struct.pack('<iiiII', *p) for p in props),
        5: b''.join(struct.pack('<7i4H', *m) for m in methods),
        10: b''.join(struct.pack('<iIi', *p) for p in params),
        11: b''.join(struct.pack('<iii', *f) for f in fields),
        19: b''.join(struct.pack('<16i8H2I', *t) for t in types),
        20: b''.join(struct.pack('<10i', *im) for im in images),
        21: b''.join(struct.pack('<16i', *a) for a in assemblies),
        24: attr_data,
        25: b''.join(struct.pack('<II', *r) for r in attr_ranges),
    }
    header_size = 256
    cursor = header_size
    sec_table = []
    body = bytearray()
    for idx in range(31):
        chunk = sections_data.get(idx, b'')
        sec_table.append((cursor, len(chunk)))
        body.extend(chunk)
        cursor += len(chunk)
    header = bytearray(struct.pack('<II', 0xFAB11BAF, 31))
    for off, sz in sec_table:
        header.extend(struct.pack('<II', off, sz))
    return bytes(header) + bytes(body), str_offsets


class PrivacyTests(unittest.TestCase):
    def test_clean_import_has_no_unitypy(self):
        subprocess.run(
            [
                sys.executable, '-B', '-c',
                "import sys, recover_attributes; "
                "assert not any(n.split('.')[0] == 'UnityPy' for n in sys.modules)",
            ],
            check=True,
        )

    def test_paths_and_sensitive_patterns(self):
        roots = (
            'etc home Users usr lib bin sbin srv var tmp opt root mnt workspace private '
            'Volumes System Applications Library'
        ).split()
        for value in [
            r'Z:\a', 'c:/a', r'\\pc\folder', '//pc/share', 'FiLE:///foo', '/foo',
            *('nested/' + root.upper() + '/a' for root in roots),
            'Org.BouncyCastle.Crypto', 'AppGuard.Agent', 'App.Fuji.Dmm.Client',
            'Unagi.Payment.Store', 'my_secret_val', 'api_token', 'private_key', 'cert_chain',
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                ra.validate_text(value, set())
        ra.validate_text('Assets/Prefabs/UI/HeroPanel', set())
        ra.validate_text('Game.BattleController', set())

    def test_json_exemptions_exact(self):
        ra.validate_json({'metadata_sha256': '0123abcd'}, set())
        for value in ('metadata_sha256', 'Xmetadata_sha256', 'key', 'token', 'secret'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ra.validate_json({'metadata_sha256': [{'a': value}]}, set())
            if value != 'metadata_sha256':
                with self.subTest(value=value), self.assertRaises(ValueError):
                    ra.validate_json({value: 1}, set())

    def test_usernames(self):
        with patch.object(Path, 'home', return_value=Path('Alice')), \
                patch.dict(os.environ, USERNAME='Bob', USER='Jo'), \
                patch.object(ra.getpass, 'getuser', return_value='X'):
            for value in ('aAlicEb', 'xbOb!', 'hi_JO_there', 'x', 'a_X_2'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    ra.validate_json({'a': [value]})
            ra.validate_text('joined 2Jo abcX')
        with patch.object(ra.getpass, 'getuser', side_effect=OSError):
            self.assertIsNone(ra.safe_getpass_user())

    def test_recursive_redaction(self):
        payload = {
            'args': [
                'safe',
                r'C:\Users\Alice\proj',
                ('Org.BouncyCastle.X', 42),
                {'boxed_tag': 0x0E, 'value': 'secret_password'},
                float('nan'),
                float('inf'),
            ],
            'fields': {'keyName': 'plain', 'ok': 'hello'},
            'props': {'Prop': ['token123', 'normal']},
        }
        cleaned, count = ra.sanitize_and_redact(payload, {'Alice'})
        self.assertEqual(count, 5)
        self.assertEqual(cleaned['args'][0], 'safe')
        self.assertEqual(cleaned['args'][1], '[REDACTED]')
        self.assertEqual(cleaned['args'][2], ['[REDACTED]', 42])
        self.assertEqual(cleaned['args'][3], {'boxed_tag': 0x0E, 'value': '[REDACTED]'})
        self.assertEqual(cleaned['args'][4], 'nan')
        self.assertEqual(cleaned['args'][5], 'inf')
        self.assertIn('[REDACTED]', cleaned['fields'])
        self.assertEqual(cleaned['props']['Prop'], ['[REDACTED]', 'normal'])
        ra.validate_json(cleaned, {'Alice'})
        encoded = json.dumps(cleaned, allow_nan=False)
        self.assertIn('nan', encoded)


class BinaryDecoderUnitTests(unittest.TestCase):
    def test_compressed_uint_and_int_all_cases(self):
        for val in (0, 1, 127, 128, 16383, 16384, 0x1FFFFFFF, 0x20000000, 0xFFFFFFFE, 0xFFFFFFFF):
            enc = enc_cu(val)
            decoded, pos = ra.read_compressed_uint(enc, 0)
            self.assertEqual((decoded, pos), (val, len(enc)))
        with self.assertRaises(ValueError):
            ra.read_compressed_uint(b'\xE0\x00\x00\x00', 0)

        for val in (0, 1, -1, 2, -2, 123456, -123456, -2147483648):
            enc = enc_ci(val)
            decoded, pos = ra.read_compressed_int(enc, 0)
            self.assertEqual((decoded, pos), (val, len(enc)))

    def _build_attr_fixture(self):
        """Build a synthetic metadata object supporting all blob tags and inherited members."""
        strings = [
            '', '.ctor', 'System', 'Int16', 'Enum', 'MyEnum', 'BaseAttr', 'SubAttr',
            'BaseField', 'SubField', 'BaseProp', 'SubProp', 'TargetType', 'OtherType',
        ]
        s = {}
        blob = bytearray()
        for name in strings:
            s[name] = len(blob)
            blob.extend(name.encode('utf-8') + b'\x00')

        def make_type(name, ns='', byval=-1, parent=-1, elem=-1, fstart=-1, fcnt=0, mstart=-1, mcnt=0, pstart=-1, pcnt=0, tok=0x02000001):
            row = [0] * 26
            row[0] = s[name]
            row[1] = s[ns]
            row[2] = byval
            row[3] = -1
            row[4] = parent
            row[5] = elem
            row[6] = -1
            row[8], row[9], row[10], row[11], row[12] = fstart, mstart, -1, pstart, -1
            row[16], row[17], row[18] = mcnt, pcnt, fcnt
            row[25] = tok
            return row

        # Types: 0=System.Int16, 1=System.Enum, 2=MyEnum(i2), 3=BaseAttr, 4=SubAttr, 5=TargetType, 6=OtherType
        types = [
            make_type('Int16', 'System', byval=100, tok=0x02000001),
            make_type('Enum', 'System', byval=101, tok=0x02000002),
            make_type('MyEnum', '', byval=102, parent=101, elem=100, tok=0x02000003),
            make_type('BaseAttr', '', byval=103, fstart=0, fcnt=1, pstart=0, pcnt=1, tok=0x02000004),
            make_type('SubAttr', '', byval=104, parent=103, fstart=1, fcnt=1, mstart=0, mcnt=1, pstart=1, pcnt=1, tok=0x02000005),
            make_type('TargetType', '', byval=105, tok=0x02000006),
            make_type('OtherType', '', byval=106, tok=0x02000007),
        ]
        fields = [
            (s['BaseField'], 100, 0x04000001),
            (s['SubField'], 100, 0x04000002),
        ]
        props = [
            (s['BaseProp'], -1, -1, 0, 0x17000001),
            (s['SubProp'], -1, -1, 0, 0x17000002),
        ]
        methods = [
            (s['.ctor'], 4, 0, 0x08000000, 0, -1, 0x06000001, 0, 0, 0xFFFF, 0),
            (s['TargetType'], 5, 0, 0x08000000, 0, -1, 0x06000002, 0, 0, 0xFFFF, 0),
        ]
        meta = Metadata31.__new__(Metadata31)
        meta.data = b''
        meta.sections = [(0, 0)] * 31
        meta.strings, meta.length = 0, len(blob)
        meta.string = lambda idx: blob[idx:blob.index(0, idx)].decode('utf-8')
        meta.types = types
        meta.methods = methods
        meta.fields = fields
        meta.images = []
        byval = {t[2]: i for i, t in enumerate(types)}
        names = ra.build_type_names(meta, byval)
        return meta, byval, names, props

    def test_all_blob_tags_and_inherited_fields_props(self):
        meta, byval, names, props = self._build_attr_fixture()
        buf = bytearray()
        buf.extend(enc_cu(1))  # 1 ctor
        buf.extend(struct.pack('<I', 0))  # midx=0 (SubAttr..ctor)
        # 18 positional args covering every tag + nulls
        args_bytes = [
            b'\x02\x01',                                    # 0x02 bool True
            b'\x03' + struct.pack('<H', ord('Z')),          # 0x03 char 'Z'
            b'\x04' + struct.pack('<b', -128),              # 0x04 i1
            b'\x05\xFF',                                    # 0x05 u1
            b'\x06' + struct.pack('<h', -32768),            # 0x06 i2
            b'\x07' + struct.pack('<H', 65535),             # 0x07 u2
            b'\x08' + enc_ci(-999),                         # 0x08 i4
            b'\x09' + enc_cu(424242),                       # 0x09 u4
            b'\x0A' + struct.pack('<q', -(1 << 60)),        # 0x0A i8
            b'\x0B' + struct.pack('<Q', 1 << 62),           # 0x0B u8
            b'\x0C' + struct.pack('<f', 1.5),               # 0x0C f4
            b'\x0D' + struct.pack('<d', -2.25),             # 0x0D f8
            b'\x0E' + enc_ci(-1),                           # 0x0E null string
            b'\x0E' + enc_ci(5) + b'hello',                 # 0x0E utf8 string
            b'\x1C\x08' + enc_ci(77),                       # 0x1C boxed object
            b'\x1D' + enc_ci(-1),                           # 0x1D null szarray
            b'\x1D' + enc_ci(2) + b'\x08\x00' + enc_ci(10) + enc_ci(-10),  # 0x1D unboxed i4[]
            b'\x1D' + enc_ci(2) + b'\x1C\x01\x02\x01\x0E' + enc_ci(2) + b'ok',  # 0x1D boxed object[]
            b'\x55' + enc_ci(102) + struct.pack('<h', -7),  # 0x55 enum (MyEnum -> i2)
            b'\xFF' + enc_ci(-1),                           # 0xFF null TypeRef
            b'\xFF' + enc_ci(106),                          # 0xFF TypeRef -> OtherType
        ]
        buf.extend(enc_cu(len(args_bytes)))
        buf.extend(enc_cu(2))  # 2 named fields (1 direct, 1 inherited negative)
        buf.extend(enc_cu(2))  # 2 named props (1 direct, 1 inherited negative)
        for chunk in args_bytes:
            buf.extend(chunk)
        # Direct field: SubField (fidx=0)
        buf.extend(b'\x08' + enc_ci(11) + enc_ci(0))
        # Inherited field: BaseField (fidx=-1 -> -( -1 + 1 ) = 0 on decl_tidx=3)
        buf.extend(b'\x08' + enc_ci(22) + enc_ci(-1) + enc_cu(3))
        # Direct prop: SubProp (pidx=0)
        buf.extend(b'\x0E' + enc_ci(3) + b'yes' + enc_ci(0))
        # Inherited prop: BaseProp (pidx=-1 -> 0 on decl_tidx=3)
        buf.extend(b'\x0E' + enc_ci(2) + b'no' + enc_ci(-1) + enc_cu(3))

        decoded = ra.decode_range(bytes(buf), 0, len(buf), meta, byval, names, props)
        self.assertEqual(len(decoded), 1)
        midx, attr_tidx, attr_name, pos_args, named_fields, named_props = decoded[0]
        self.assertEqual((midx, attr_tidx, attr_name), (0, 4, 'SubAttr'))
        self.assertEqual(pos_args[:14], [
            True, 'Z', -128, 255, -32768, 65535, -999, 424242,
            -(1 << 60), 1 << 62, 1.5, -2.25, None, 'hello',
        ])
        self.assertEqual(pos_args[14], {'boxed_tag': 0x08, 'value': 77})
        self.assertIsNone(pos_args[15])
        self.assertEqual(pos_args[16], [10, -10])
        self.assertEqual(pos_args[17], [True, 'ok'])
        self.assertEqual(pos_args[18], {'enum_name': 'MyEnum', 'enum_type_id': 2, 'value': -7})
        self.assertIsNone(pos_args[19])
        self.assertEqual(pos_args[20], {'type_ref': 106, 'type_id': 6, 'type_name': 'OtherType'})
        self.assertEqual(named_fields, {'SubField': 11, 'BaseField': 22})
        self.assertEqual(named_props, {'SubProp': 'yes', 'BaseProp': 'no'})

    def test_bad_ctor_and_mismatch_end_rejected(self):
        meta, byval, names, props = self._build_attr_fixture()
        bad_ctor = enc_cu(1) + struct.pack('<I', 1) + b'\x00\x00\x00'
        with self.assertRaises(ValueError):
            ra.decode_range(bad_ctor, 0, len(bad_ctor), meta, byval, names, props)
        good_range = enc_cu(1) + struct.pack('<I', 0) + b'\x00\x00\x00'
        with self.assertRaises(ValueError):
            ra.decode_range(good_range, 0, len(good_range) - 1, meta, byval, names, props)

    def test_synthetic_end_to_end_build_and_privacy(self):
        strings = [
            '', '.ctor', 'Assembly-CSharp.dll', 'Mono.Security.dll',
            'System.Runtime.CompilerServices', 'IteratorStateMachineAttribute', 'AsyncStateMachineAttribute',
            'UnityEngine', 'RequireComponent', 'SerializeField', 'HideInInspector', 'TooltipAttribute',
            'HeaderAttribute', 'RangeAttribute',
            'Common', 'ToSnakeAttribute', 'RequireAttribute',
            'AppSecretAttribute',
            'Game', 'SafeClass', 'token_field', 'SafeField', 'SafeProp',
            'RunSafe', 'RunSafeAsync', 'LoginFlow', 'SafeSM', 'LoginSM',
            'Org.BouncyCastle', 'CipherHelper', 'RunCipher', 'CipherSM',
            'CompA', 'CompB',
        ]
        s = {}
        blob = bytearray()
        for name in strings:
            s[name] = len(blob)
            blob.extend(name.encode('utf-8') + b'\x00')

        def t_row(name, ns, byval, fstart=-1, fcnt=0, mstart=-1, mcnt=0, pstart=-1, pcnt=0, tok=0):
            r = [0] * 26
            r[0], r[1], r[2], r[3], r[4], r[5], r[6] = s[name], s[ns], byval, -1, -1, -1, -1
            r[8], r[9], r[10], r[11], r[12] = fstart, mstart, -1, pstart, -1
            r[16], r[17], r[18] = mcnt, pcnt, fcnt
            r[25] = tok
            return r

        # Types 0..17
        types = [
            t_row('IteratorStateMachineAttribute', 'System.Runtime.CompilerServices', 10, mstart=0, mcnt=1, tok=0x02000001),
            t_row('AsyncStateMachineAttribute', 'System.Runtime.CompilerServices', 11, mstart=1, mcnt=1, tok=0x02000002),
            t_row('RequireComponent', 'UnityEngine', 12, mstart=2, mcnt=1, tok=0x02000003),
            t_row('SerializeField', 'UnityEngine', 13, mstart=3, mcnt=1, tok=0x02000004),
            t_row('HideInInspector', 'UnityEngine', 14, mstart=4, mcnt=1, tok=0x02000005),
            t_row('TooltipAttribute', 'UnityEngine', 15, mstart=5, mcnt=1, tok=0x02000006),
            t_row('HeaderAttribute', 'UnityEngine', 16, mstart=6, mcnt=1, tok=0x02000007),
            t_row('RangeAttribute', 'UnityEngine', 17, mstart=7, mcnt=1, tok=0x02000008),
            t_row('ToSnakeAttribute', 'Common', 18, mstart=8, mcnt=1, tok=0x02000009),
            t_row('RequireAttribute', 'Common', 19, mstart=9, mcnt=1, tok=0x0200000A),
            t_row('AppSecretAttribute', '', 20, mstart=10, mcnt=1, tok=0x0200000B),
            t_row('SafeClass', 'Game', 21, fstart=0, fcnt=2, mstart=11, mcnt=3, pstart=0, pcnt=1, tok=0x0200000C),
            t_row('CipherHelper', 'Org.BouncyCastle', 22, mstart=14, mcnt=1, tok=0x0200000D),
            t_row('SafeSM', 'Game', 23, tok=0x0200000E),
            t_row('LoginSM', 'Game', 24, tok=0x0200000F),
            t_row('CipherSM', 'Org.BouncyCastle', 25, tok=0x02000010),
            t_row('CompA', 'UnityEngine', 26, tok=0x02000011),
            t_row('CompB', 'UnityEngine', 27, tok=0x02000012),
        ]
        # Methods: 0..10 attribute ctors, 11..14 target methods
        methods = [
            (s['.ctor'], i, 0, 0x08000000, 0, -1, 0x06000001 + i, 0, 0, 0xFFFF, 0)
            for i in range(11)
        ] + [
            (s['RunSafe'], 11, 0, 0x08000000, 0, -1, 0x06000020, 0, 0, 0xFFFF, 0),
            (s['RunSafeAsync'], 11, 0, 0x08000000, 0, -1, 0x06000021, 0, 0, 0xFFFF, 0),
            (s['LoginFlow'], 11, 0, 0x08000000, 0, -1, 0x06000022, 0, 0, 0xFFFF, 0),
            (s['RunCipher'], 12, 0, 0x08000000, 0, -1, 0x06000023, 0, 0, 0xFFFF, 0),
        ]
        fields = [
            (s['SafeField'], 21, 0x04000001),
            (s['token_field'], 21, 0x04000002),
        ]
        props = [
            (s['SafeProp'], -1, -1, 0, 0x17000001),
        ]
        images = [
            (s['Assembly-CSharp.dll'], 0, 0, 18, 0, 0, 0, 0, 0, 9),
            (s['Mono.Security.dll'], 1, 18, 0, 0, 0, 0, 0, 9, 1),
        ]
        assemblies = [
            (0, 0x20000001) + (0,) * 14,
            (1, 0x20000002) + (0,) * 14,
        ]

        # Build attributeData & attributeDataRange
        attr_data = bytearray()
        attr_ranges = []

        def add_range(tok, payload):
            attr_ranges.append((tok, len(attr_data)))
            attr_data.extend(payload)

        def inst(midx, args):
            out = bytearray(enc_cu(len(args)) + b'\x00\x00')
            for a in args:
                out.extend(a)
            return midx, bytes(out)

        def pack_range(tok, items):
            b = bytearray(enc_cu(len(items)))
            for midx, _ in items:
                b.extend(struct.pack('<I', midx))
            for _, body in items:
                b.extend(body)
            add_range(tok, b)

        # Range 0: SafeClass type -> RequireComponent(CompA, null, CompB) + type-level SerializeField
        pack_range(0x0200000C, [
            inst(2, [b'\xFF' + enc_ci(26), b'\xFF' + enc_ci(-1), b'\xFF' + enc_ci(27)]),
            inst(3, []),
        ])
        # Range 1: SafeField -> SerializeField + HideInInspector + Tooltip(with secret string) + Header + Range
        pack_range(0x04000001, [
            inst(3, []),
            inst(4, []),
            inst(5, [b'\x0E' + enc_ci(9) + b'my_secret']),
            inst(6, [b'\x0E' + enc_ci(4) + b'Main']),
            inst(7, []),
        ])
        # Range 2: token_field -> SerializeField + AppSecretAttribute (attr excluded, field excluded from serialize_fields)
        pack_range(0x04000002, [
            inst(3, []),
            inst(10, [b'\x0E' + enc_ci(3) + b'sec']),
        ])
        # Range 3: SafeProp -> ToSnake + Require
        pack_range(0x17000001, [inst(8, []), inst(9, [])])
        # Range 4: RunSafe -> IteratorStateMachineAttribute(SafeSM)
        pack_range(0x06000020, [inst(0, [b'\xFF' + enc_ci(23)])])
        # Range 5: RunSafeAsync -> AsyncStateMachineAttribute(SafeSM)
        pack_range(0x06000021, [inst(1, [b'\xFF' + enc_ci(23)])])
        # Range 6: LoginFlow -> IteratorStateMachineAttribute(LoginSM) (excluded from state_machines)
        pack_range(0x06000022, [inst(0, [b'\xFF' + enc_ci(24)])])
        # Range 7: CipherHelper (excluded owner) -> RequireComponent(CompA)
        pack_range(0x0200000D, [inst(2, [b'\xFF' + enc_ci(26)])])
        # Range 8: RunCipher (excluded owner) -> IteratorStateMachineAttribute(CipherSM)
        pack_range(0x06000023, [inst(0, [b'\xFF' + enc_ci(25)])])
        # Range 9 (Mono.Security.dll): empty ctor_count=0
        pack_range(0x02000099, [])
        # Sentinel
        attr_ranges.append((0, len(attr_data)))

        raw, _ = make_synthetic_metadata(
            strings, types, methods, fields, props, [], [], images, assemblies,
            bytes(attr_data), attr_ranges,
        )
        digest = hashlib.sha256(raw).hexdigest()

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta_path = root / 'global-metadata.dat'
            meta_path.write_bytes(raw)
            (root / 'code.json').write_text(
                json.dumps({'dmm_metadata_sha256': digest, 'assembly': 'Assembly-CSharp'}),
                encoding='utf-8',
            )
            summary = ra.build(source=meta_path, out=root)
            self.assertEqual(summary['total_ranges_all_images'], 10)
            self.assertEqual(summary['exact_byte_ranges'], 10)
            self.assertEqual(summary['ac_ranges'], 9)
            self.assertEqual(summary['excluded_owner_ranges'], 2)
            self.assertEqual(summary['excluded_ranges'], 2)
            self.assertEqual(summary['excluded_instances'], 3)  # AppSecret + 2 on CipherHelper/RunCipher
            self.assertEqual(summary['redacted_image_names'], 1)  # Mono.Security.dll
            self.assertEqual(summary['redacted_member_names'], 2)  # token_field + LoginFlow
            self.assertEqual(summary['redacted_strings_total'], 2)  # my_secret + LoginSM in range 6
            self.assertEqual(summary['state_machines_total'], 4)
            self.assertEqual(summary['state_machines_retained'], 2)
            self.assertEqual(summary['state_machines_excluded'], 2)
            self.assertEqual(summary['require_components_retained'], 2)
            self.assertEqual(summary['require_components_null_args'], 1)
            self.assertEqual(summary['require_components_excluded'], 1)
            self.assertEqual(summary['serialize_fields_retained'], 1)
            self.assertEqual(summary['serialize_fields_excluded'], 1)
            self.assertEqual(summary['serialize_field_non_field_targets'], 1)
            self.assertEqual(summary['custom_api_annotations_retained'], 1)

            db = sqlite3.connect(root / 'recovery' / ra.DB_NAME)
            try:
                imgs = db.execute('SELECT image_name FROM image_attribute_stats ORDER BY image_id').fetchall()
                self.assertEqual(imgs, [('Assembly-CSharp.dll',), ('[REDACTED]',)])
                sf = db.execute('SELECT field_name, has_hide_in_inspector, has_tooltip, has_header, has_range FROM serialize_fields').fetchall()
                self.assertEqual(sf, [('SafeField', 1, 1, 1, 1)])
            finally:
                db.close()


@unittest.skipUnless(ra.METADATA.exists() and (ra.OUT / 'code.json').exists(), 'Live metadata unavailable')
class LiveVerificationTests(unittest.TestCase):
    def test_live_outputs_parity_privacy_and_deterministic_rebuild(self):
        recovery = ra.OUT / 'recovery'
        db_path = recovery / ra.DB_NAME
        summary_path = recovery / ra.SUMMARY_NAME
        sm_csv_path = recovery / ra.STATE_MACHINES_CSV
        rc_csv_path = recovery / ra.REQUIRE_COMPONENTS_CSV

        for p in (db_path, summary_path, sm_csv_path, rc_csv_path):
            self.assertTrue(p.is_file(), f'Missing output: {p}')

        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        ra.validate_json(summary)
        self.assertEqual(summary['metadata_sha256'], ra.METADATA_464)
        self.assertEqual(summary['total_images'], 66)
        self.assertEqual(summary['total_ranges_all_images'], 58990)
        self.assertEqual(summary['exact_byte_ranges'], 58990)
        self.assertEqual(summary['mismatch_byte_ranges'], 0)
        self.assertEqual(summary['bad_ctors'], 0)
        self.assertEqual(summary['ac_ranges'], 41208)
        self.assertEqual(summary['unmatched_ac_targets'], 0)
        self.assertEqual(summary['retained_ranges'] + summary['excluded_ranges'], 41208)
        self.assertEqual(summary['retained_instances'] + summary['excluded_instances'], summary['ac_instances'])
        self.assertEqual(summary['state_machines_total'], 1571)
        self.assertEqual(summary['state_machines_iterator_total'], 1564)
        self.assertEqual(summary['state_machines_async_total'], 7)
        self.assertEqual(
            summary['state_machines_retained'] + summary['state_machines_excluded'],
            1571,
        )
        self.assertEqual(
            summary['ac_target_kinds'],
            {
                'assembly': 1,
                'event': 1,
                'field': 16704,
                'method': 19095,
                'param': 338,
                'property': 48,
                'return_param': 118,
                'type': 4903,
            },
        )

        db = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)
        try:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
            self.assertEqual(
                db.execute(
                    'SELECT count(*), sum(range_count), sum(instance_count), sum(exact_byte_ranges) '
                    'FROM image_attribute_stats'
                ).fetchone(),
                (66, 58990, summary['total_instances_all_images'], 58990),
            )
            self.assertEqual(
                db.execute('SELECT count(*), count(DISTINCT range_idx) FROM ac_attribute_instances').fetchone(),
                (summary['retained_instances'], summary['retained_ranges']),
            )

            # Full privacy scan across all SQLite text columns
            text_queries = [
                'SELECT metadata_sha256 FROM provenance',
                'SELECT image_name FROM image_attribute_stats',
                'SELECT target_kind, owner_name, member_name, attr_name FROM ac_attribute_instances',
                'SELECT owner_name, method_name, kind, state_machine_name FROM state_machines',
                'SELECT required_type_name FROM require_components',
                'SELECT owner_name, field_name FROM serialize_fields',
                'SELECT owner_name, property_name FROM custom_api_annotations',
            ]
            for query in text_queries:
                for row in db.execute(query):
                    for cell in row:
                        if cell is not None:
                            ra.validate_text(cell)
            for (args_json,) in db.execute('SELECT args_json FROM ac_attribute_instances'):
                ra.validate_json(json.loads(args_json))
            for (prov_json,) in db.execute('SELECT summary_json FROM provenance'):
                ra.validate_json(json.loads(prov_json))

            # CSV parity checks + cell privacy validation
            sm_db = [
                ['' if v is None else str(v) for v in r]
                for r in db.execute(
                    'SELECT method_id, method_token, owner_type_id, owner_name, method_name, '
                    'kind, state_machine_type_ref, state_machine_type_id, state_machine_name '
                    'FROM state_machines ORDER BY method_id'
                )
            ]
            with sm_csv_path.open('r', encoding='utf-8', newline='') as f:
                header, *sm_csv = list(csv.reader(f))
            self.assertEqual(tuple(header), ra.STATE_MACHINE_HEADERS)
            self.assertEqual(sm_csv, sm_db)
            for row in sm_csv:
                for cell in row:
                    ra.validate_text(cell)

            rc_db = [
                ['' if v is None else str(v) for v in r]
                for r in db.execute(
                    'SELECT r.owner_type_id, COALESCE(t.owner_name, ""), r.ordinal, '
                    'r.required_type_ref, r.required_type_id, r.required_type_name '
                    'FROM require_components r '
                    'LEFT JOIN (SELECT DISTINCT owner_type_id, owner_name FROM ac_attribute_instances) t '
                    'ON t.owner_type_id = r.owner_type_id '
                    'ORDER BY r.owner_type_id, r.ordinal'
                )
            ]
            with rc_csv_path.open('r', encoding='utf-8', newline='') as f:
                header, *rc_csv = list(csv.reader(f))
            self.assertEqual(tuple(header), ra.REQUIRE_COMPONENT_HEADERS)
            self.assertEqual(rc_csv, rc_db)
            for row in rc_csv:
                for cell in row:
                    ra.validate_text(cell)
        finally:
            db.close()

        # Deterministic isolated rebuild check
        live_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
        with TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            ra.build(source=ra.METADATA, out=out_dir)
            rebuilt_sha = hashlib.sha256((out_dir / 'recovery' / ra.DB_NAME).read_bytes()).hexdigest()
            self.assertEqual(rebuilt_sha, live_sha)


if __name__ == '__main__':
    unittest.main()
