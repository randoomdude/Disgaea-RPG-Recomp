"""Tests for Pass 15 Track 1 exact missing-layout recovery."""
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import struct
from tempfile import TemporaryDirectory
import unittest

import recover_missing_layouts as rml

RECOVERY = Path('.local/dmm/recovery')
DB_PATH = RECOVERY / rml.DB_NAME
SUMMARY_PATH = RECOVERY / rml.SUMMARY_NAME


def pack_unity_string(text):
    raw = text.encode('utf-8')
    pad = (-len(raw)) & 3
    return struct.pack('<i', len(raw)) + raw + (b'\x00' * pad)


def pack_header(go_fid=0, go_pid=100, enabled=1, sc_fid=1, sc_pid=200, name=''):
    return (
        struct.pack('<iq', go_fid, go_pid)
        + struct.pack('<Bxxx', enabled)
        + struct.pack('<iq', sc_fid, sc_pid)
        + pack_unity_string(name)
    )


class SyntheticDecoderTests(unittest.TestCase):
    def test_header_empty_and_named(self):
        raw0 = pack_header(name='')
        self.assertEqual(len(raw0), 32)
        hdr, end = rml.parse_monobehaviour_header(raw0, expected_size=32, max_file_id=2)
        self.assertEqual(end, 32)
        self.assertEqual(hdr['m_Name'], '')
        self.assertEqual(hdr['m_GameObject'], {'m_FileID': 0, 'm_PathID': 100})

        raw1 = pack_header(name='SR_')
        self.assertEqual(len(raw1), 36)
        hdr1, end1 = rml.parse_monobehaviour_header(raw1, expected_size=36, max_file_id=2)
        self.assertEqual(end1, 36)
        self.assertEqual(hdr1['m_Name'], 'SR_')

        with self.assertRaises(rml.LayoutError):
            rml.parse_monobehaviour_header(raw0, expected_size=36)
        with self.assertRaises(rml.LayoutError):
            rml.parse_monobehaviour_header(pack_header(enabled=2))

    def test_stock_canvas_scaler_exact_and_rejections(self):
        payload = struct.pack(
            '<iff ff i f i fff Bxxx',
            1, 100.0, 1.0, 1280.0, 720.0, 0, 0.5, 3, 96.0, 96.0, 1.0, 0,
        )
        raw = pack_header() + payload
        _, he = rml.parse_monobehaviour_header(raw, expected_size=80)
        d = rml.decode_canvas_scaler(raw, he)
        self.assertEqual(d['m_UiScaleMode'], 1)
        self.assertEqual(d['m_ReferenceResolution'], {'x': 1280.0, 'y': 720.0})
        self.assertFalse(d['m_PresetInfoIsWorld'])

        # Trailing bytes rejected
        with self.assertRaises(rml.LayoutError):
            rml.decode_canvas_scaler(raw + b'\x00\x00\x00\x00', he)
        # Non-finite float rejected
        bad_f = struct.pack(
            '<iff ff i f i fff Bxxx',
            1, math.nan, 1.0, 1280.0, 720.0, 0, 0.5, 3, 96.0, 96.0, 1.0, 0,
        )
        with self.assertRaises(rml.LayoutError):
            rml.decode_canvas_scaler(pack_header() + bad_f, he)
        # Invalid bool rejected
        bad_b = struct.pack(
            '<iff ff i f i fff Bxxx',
            1, 100.0, 1.0, 1280.0, 720.0, 0, 0.5, 3, 96.0, 96.0, 1.0, 2,
        )
        with self.assertRaises(rml.LayoutError):
            rml.decode_canvas_scaler(pack_header() + bad_b, he)

    def test_stock_event_system_exact_and_rejections(self):
        payload = struct.pack('<iqBxxxi', 0, 42, 1, 10)
        raw = pack_header() + payload
        _, he = rml.parse_monobehaviour_header(raw, expected_size=52)
        d = rml.decode_event_system(raw, he, max_file_id=1)
        self.assertEqual(d['m_FirstSelected'], {'m_FileID': 0, 'm_PathID': 42})
        self.assertTrue(d['m_sendNavigationEvents'])
        self.assertEqual(d['m_DragThreshold'], 10)

        with self.assertRaises(rml.LayoutError):
            rml.decode_event_system(raw[:-4], he)

    def test_stock_standalone_input_module_exact_and_rejections(self):
        payload = (
            struct.pack('<Bxxx', 1)
            + pack_unity_string('Horizontal')
            + pack_unity_string('Vertical')
            + pack_unity_string('Submit')
            + pack_unity_string('Cancel')
            + struct.pack('<ffBxxx', 10.0, 0.5, 0)
        )
        raw = pack_header() + payload
        _, he = rml.parse_monobehaviour_header(raw, expected_size=100)
        d = rml.decode_standalone_input_module(raw, he)
        self.assertTrue(d['m_SendPointerHoverToParent'])
        self.assertEqual(d['m_HorizontalAxis'], 'Horizontal')
        self.assertEqual(d['m_CancelButton'], 'Cancel')
        self.assertFalse(d['m_ForceModuleActive'])

        with self.assertRaises(rml.LayoutError):
            rml.decode_standalone_input_module(raw + b'\x00', he)

    def test_stock_button_exact_roundtrip(self):
        col = struct.pack('<ffff', 1.0, 1.0, 1.0, 1.0)
        pptr0 = struct.pack('<iq', 0, 0)
        payload = (
            struct.pack('<iBxxx', 3, 0)
            + pptr0 * 4
            + struct.pack('<i', 1)
            + col * 5
            + struct.pack('<ff', 1.0, 0.1)
            + pptr0 * 4
            + pack_unity_string('Normal')
            + pack_unity_string('Highlighted')
            + pack_unity_string('Pressed')
            + pack_unity_string('Selected')
            + pack_unity_string('Disabled')
            + struct.pack('<Bxxx', 1)
            + struct.pack('<iq', 0, 999)
            + struct.pack('<i', 1)  # 1 persistent call
            + pptr0
            + pack_unity_string('')
            + pack_unity_string('OnTap')
            + struct.pack('<i', 1)
            + pptr0
            + pack_unity_string('UnityEngine.Object, UnityEngine')
            + struct.pack('<if', 0, 0.0)
            + pack_unity_string('')
            + struct.pack('<Bxxxi', 0, 2)
        )
        raw = pack_header(name='Btn') + payload
        _, he = rml.parse_monobehaviour_header(raw, expected_size=len(raw))
        d = rml.decode_button(raw, he, max_file_id=1)
        self.assertEqual(d['m_Navigation']['m_Mode'], 3)
        self.assertEqual(d['m_TargetGraphic']['m_PathID'], 999)
        self.assertEqual(d['m_OnClick']['m_PersistentCalls']['m_Calls'][0]['m_MethodName'], 'OnTap')
        self.assertEqual(d['m_OnClick']['m_PersistentCalls']['m_Calls'][0]['m_CallState'], 2)

    def test_synthesized_layout_accept_and_reject(self):
        plan = [
            ('flag', ('bool',)),
            ('count', ('i32',)),
            ('target', ('pptr',)),
            ('items', ('array', ('i32',))),
        ]
        payload = (
            struct.pack('<Bxxx', 1)
            + struct.pack('<i', 7)
            + struct.pack('<iq', 0, 55)
            + struct.pack('<iii', 2, 10, 20)
        )
        raw = pack_header() + payload
        _, he = rml.parse_monobehaviour_header(raw, expected_size=len(raw))
        decoded = rml.decode_synthesized(raw, he, plan, max_file_id=1)
        self.assertEqual(decoded, {
            'flag': True,
            'count': 7,
            'target': {'m_FileID': 0, 'm_PathID': 55},
            'items': [10, 20],
        })

        # Trailing byte rejected
        with self.assertRaises(rml.LayoutError):
            rml.decode_synthesized(raw + b'\x00', he, plan, max_file_id=1)
        # m_FileID exceeding externals rejected
        bad_fid = (
            struct.pack('<Bxxx', 1)
            + struct.pack('<i', 7)
            + struct.pack('<iq', 5, 55)
            + struct.pack('<iii', 2, 10, 20)
        )
        with self.assertRaises(rml.LayoutError):
            rml.decode_synthesized(pack_header() + bad_fid, he, plan, max_file_id=1)
        # Invalid UTF-8 string rejected
        bad_utf8 = struct.pack('<i', 2) + b'\xff\xfe\x00\x00'
        with self.assertRaises(rml.LayoutError):
            rml.decode_synthesized(pack_header() + bad_utf8, he, [('s', ('string',))])

    def test_privacy_redaction_and_exempt_key_scope(self):
        fake_user = 'TestOwnerXYZ'
        payload = {
            'm_SendPointerHoverToParent': True,
            'label': 'safe',
            'path': r'C:\Users\someone\secret.txt',
            'note_str': 'auth_token',
            'user_str': f'hello {fake_user}',
        }
        redacted, cnt = rml.redact_payload(payload, usernames={fake_user})
        self.assertEqual(cnt, 3)
        self.assertEqual(redacted['label'], 'safe')
        self.assertEqual(redacted['path'], '[REDACTED]')
        self.assertEqual(redacted['note_str'], '[REDACTED]')
        self.assertEqual(redacted['user_str'], '[REDACTED]')
        rml.validate_json(redacted, usernames={fake_user})

        # Exempt key name must NOT exempt values
        with self.assertRaises(ValueError):
            rml.validate_json({'m_SendPointerHoverToParent': 'm_SendPointerHoverToParent'}, usernames={fake_user})
        # Non-finite float rejected
        with self.assertRaises(ValueError):
            rml.validate_json({'x': float('inf')}, usernames={fake_user})

    def test_classify_header_only_verifier(self):
        class FakeMeta:
            def __init__(self, types, names, byval, image, fields, defaults):
                self.types = types
                self.names = names
                self.byval = byval
                self.image = image
                self.fields = fields
                self.defaults = defaults

            def chain(self, i):
                cur = i
                while cur is not None:
                    yield cur
                    cur = self.byval.get(self.types[cur][4])

            def resolve(self, idx):
                if idx < 0:
                    return None
                return self.names[self.byval[idx]] if idx in self.byval else f'Type#{idx}'

            @staticmethod
            def span(records, start, count):
                return records[start:start + count] if count else ()

            @staticmethod
            def string(idx):
                return f'f{idx}'

        def t(byval_i, parent_i, fstart, fcount):
            row = [0] * 26
            row[2] = byval_i
            row[4] = parent_i
            row[8] = fstart
            row[18] = fcount
            return tuple(row)

        # 0: MonoBehaviour, 1: EmptyOk, 2: UnresolvedParent, 3: HasField, 4: ConstOnly, 5: HasSF
        names = [
            'UnityEngine.MonoBehaviour', 'EmptyOk', 'UnresolvedParent',
            'HasField', 'ConstOnly', 'HasSF',
        ]
        types = [
            t(10, -1, 0, 0),
            t(11, 10, 0, 0),
            t(12, 999, 0, 0),
            t(13, 10, 0, 1),
            t(14, 10, 1, 1),
            t(15, 10, 2, 1),
        ]
        byval = {10: 0, 11: 1, 12: 2, 13: 3, 14: 4, 15: 5}
        image = {i: 'Assembly-CSharp.dll' for i in range(6)}
        fields = [(0, 100, 1), (1, 100, 2), (2, 100, 3)]
        defaults = {1: 0}  # field idx 1 is const
        meta = FakeMeta(types, names, byval, image, fields, defaults)
        by_name = {n: [i] for i, n in enumerate(names)}
        from collections import defaultdict
        sf = defaultdict(set, {5: {'f2'}})

        self.assertEqual(
            rml.classify_header_only(meta, by_name, sf, 'Assembly-CSharp', 'EmptyOk'),
            (True, 'metadata_verified_zero_serializable_fields'),
        )
        self.assertEqual(
            rml.classify_header_only(meta, by_name, sf, 'Assembly-CSharp', 'ConstOnly'),
            (True, 'metadata_verified_zero_serializable_fields'),
        )
        self.assertEqual(
            rml.classify_header_only(meta, by_name, sf, 'Assembly-CSharp', 'UnresolvedParent'),
            (False, 'empty_payload_unverified_metadata:unresolved_base_chain'),
        )
        self.assertEqual(
            rml.classify_header_only(meta, by_name, sf, 'Assembly-CSharp', 'HasField'),
            (False, 'empty_payload_unverified_metadata:field_flags_unavailable'),
        )
        self.assertEqual(
            rml.classify_header_only(meta, by_name, sf, 'Assembly-CSharp', 'HasSF'),
            (False, 'empty_payload_unverified_metadata:unexpected_serialize_fields'),
        )
        self.assertEqual(
            rml.classify_header_only(meta, by_name, sf, 'Assembly-CSharp', 'LoginBonusController'),
            (False, 'excluded_or_sensitive_class'),
        )


class LiveDatabaseTests(unittest.TestCase):
    def test_row_accounting_and_provenance(self):
        self.assertTrue(DB_PATH.exists(), 'Run recover_missing_layouts.py first')
        self.assertTrue(SUMMARY_PATH.exists(), 'Run recover_missing_layouts.py first')
        summary = json.loads(SUMMARY_PATH.read_text(encoding='utf-8'))

        with closing(sqlite3.connect(DB_PATH)) as con:
            prov = con.execute('SELECT * FROM provenance').fetchone()
            self.assertEqual(prov[0], rml.METADATA_SHA256)
            self.assertEqual(prov[1], 566)
            self.assertEqual(prov[2], 142)
            self.assertEqual(prov[3] + prov[4], 708)
            self.assertEqual(json.loads(prov[5]), summary)
            self.assertEqual(summary['verified_native_bodies'], 0)

            dec_n = con.execute('SELECT count(*) FROM decoded_components').fetchone()[0]
            unres_n = con.execute('SELECT count(*) FROM unresolved_components').fetchone()[0]
            self.assertEqual(dec_n, prov[3])
            self.assertEqual(unres_n, prov[4])
            self.assertEqual(dec_n + unres_n, 708)

            co_sum = con.execute('SELECT sum(instance_count) FROM class_outcomes').fetchone()[0]
            self.assertEqual(co_sum, 708)

            # Stock UI exact counts
            stock = dict(con.execute(
                "SELECT class, count(*) FROM decoded_components "
                "WHERE recovery_method='stock_ui_verified' GROUP BY class"
            ).fetchall())
            self.assertEqual(stock, {
                'UnityEngine.UI.CanvasScaler': 94,
                'UnityEngine.EventSystems.EventSystem': 67,
                'UnityEngine.EventSystems.StandaloneInputModule': 67,
                'UnityEngine.UI.Button': 1,
            })

            # Base excluded rows must remain untouched/absent
            with closing(sqlite3.connect(RECOVERY / 'base_assets.sqlite3')) as ba:
                excl = ba.execute("SELECT file, id FROM components WHERE status='excluded'").fetchall()
            self.assertEqual(len(excl), 3)
            for fname, oid in excl:
                hit = con.execute(
                    "SELECT 1 FROM decoded_components WHERE domain='base' AND container=? AND id=?",
                    (fname, oid),
                ).fetchone()
                self.assertIsNone(hit)
                hit_u = con.execute(
                    "SELECT 1 FROM unresolved_components WHERE domain='base' AND container=? AND id=?",
                    (fname, oid),
                ).fetchone()
                self.assertIsNone(hit_u)

            # Sensitive/excluded classes must never be decoded
            for bad_cls in ('LoginBonusController', 'LoginBonusPreviewEngine'):
                self.assertEqual(
                    con.execute('SELECT count(*) FROM decoded_components WHERE class=?', (bad_cls,)).fetchone()[0],
                    0,
                )
            self.assertEqual(
                con.execute(
                    "SELECT count(*) FROM unresolved_components WHERE reason='excluded_or_sensitive_class'"
                ).fetchone()[0],
                3,
            )

            # Full privacy validation across every cell and JSON payload
            usernames = rml.local_usernames()
            rml.validate_all_db_text(con, usernames)
            rml.validate_json(summary, usernames)

    def test_deterministic_isolated_rebuild_sha256(self):
        expected_sha = rml.file_sha256(DB_PATH)
        with TemporaryDirectory() as tmp:
            summary, rebuilt_sha = rml.build(out_dir=Path(tmp))
            self.assertEqual(rebuilt_sha, expected_sha)
            self.assertEqual(summary['decoded_rows'] + summary['unresolved_rows'], 708)


if __name__ == '__main__':
    unittest.main()
