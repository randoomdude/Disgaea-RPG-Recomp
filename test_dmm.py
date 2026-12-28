"""Synthetic fixtures only. No game installation or cache required."""
import struct
import unittest

from compare_dmm import compare_arrays
from metadata_extract import Metadata, category, compressed_uint
from unity_code import Metadata31


class ComparisonTests(unittest.TestCase):
    def compare(self, a, b):
        return compare_arrays(("DataList", a), ("DataList", b))

    def test_identical(self):
        self.assertEqual(self.compare([dict(id=1)], [dict(id=1)])["matched_rows"], 1)

    def test_reorder(self):
        rows = [dict(id=1), dict(id=2)]
        result = self.compare(rows, rows[::-1])
        self.assertTrue(result["reordered"])
        self.assertEqual(result["matched_rows"], 2)

    def test_change(self):
        result = self.compare([dict(id=1, a=None, b=1)], [dict(id=1, b=2, c=None)])
        self.assertEqual(result["changed_fields"], "a;b;c")
        self.assertEqual(result["changed_rows"], 1)

    def test_missing_extra(self):
        result = self.compare([dict(id=1), dict(id=2)], [dict(id=2), dict(id=3)])
        self.assertEqual([result[k] for k in ("android_only", "dmm_only", "matched_rows")], [1, 1, 1])

    def test_duplicate(self):
        with self.assertRaisesRegex(ValueError, "Non-unique"):
            self.compare([dict(id=1)] * 2, [dict(id=1)])


def fixture():
    sections = [bytearray() for _ in range(31)]

    def add(section, fmt, *values):
        sections[section].extend(struct.pack("<" + fmt, *values))

    def string(s):
        index = len(sections[2])
        sections[2].extend(s.encode() + b"\0")
        return index

    def typ(i, name, ns="", parent=-1, fields=0, methods=0, props=0, underlying=-1):
        start = len(sections[11]) // 12
        add(19, "16i8H2I", string(name), string(ns), 100+i, -1, parent, underlying, -1, 0,
            start, 0, -1, 0, -1, -1, -1, -1, methods, props, fields, 0, 0, 0, 0, 0,
            3 if underlying >= 0 else 0, 0x02000001+i)

    def field(name, type_index):
        add(11, "iii", string(name), type_index, 0x04000001 + len(sections[11])//12)

    cases = [
        ("Int32", [b"\x54", b"\x53", b"\xff"]),
        ("Byte", [b"\xfe"]),
        ("UInt16", [struct.pack("<H", 65530)]),
        ("UInt32", [b"\xf0" + struct.pack("<I", 4000000000)]),
        ("Int64", [struct.pack("<q", -2**40)]),
    ]
    for i, (name, _) in enumerate(cases):
        typ(i, name, "System")
    typ(5, "Base", fields=1)
    field("inherited", 100)
    typ(6, "Child", parent=105, fields=1, methods=2, props=1)
    field("<Value>k__BackingField", 999)
    add(4, "iiiII", string("Value"), 0, 1, 0, 0x17000001)
    add(10, "iIi", string("decoy"), 0x08000001, 101)
    add(10, "iIi", string("value"), 0x08000002, 100)
    add(5, "7i4H", string("get_Value"), 6, 100, 0x08000003, -1, -1, 0x06000001, 0, 0, 0, 0)
    add(5, "7i4H", string("set_Value"), 6, -1, 0x08000004, 1, -1, 0x06000002, 0, 0, 0, 1)
    for i, (name, values) in enumerate(cases):
        typ(7+i, "E"+name, fields=len(values)+2, underlying=100+i)
        field("value__", 100+i)
        field("missing", 107+i)
        for j, value in enumerate(values):
            add(7, "iii", len(sections[11])//12, 100+i, len(sections[8]))
            sections[8].extend(value)
            field("member"+str(j), 107+i)
    add(20, "10i", string("Core.dll"), 0, 0, 5, 0, 0, 0, 0, 0, 0)
    add(20, "10i", string("Assembly-CSharp.dll"), 0, 5, 7, 0, 0, 0, 0, 0, 0)
    for literal in (b"\xff", b"gacha/do", b"abc\0", "\u96ea".encode()):
        add(0, "II", len(literal), len(sections[1]))
        sections[1].extend(literal)
    data = bytearray(256)
    struct.pack_into("<II", data, 0, 0xFAB11BAF, 31)
    for i, section in enumerate(sections):
        struct.pack_into("<II", data, 8+i*8, len(data), len(section))
        data.extend(section)
    return data


class MetadataTests(unittest.TestCase):
    def test_declarations(self):
        rows = list(Metadata31(fixture()).declarations())
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[1]["methods"], [("get_Value", 0), ("set_Value", 1)])

    def test_bad_header_and_sections(self):
        for offset, value in [(0, 0), (4, 30), (8, 2**32-1), (12+19*8, 1)]:
            data = fixture()
            struct.pack_into("<I", data, offset, value)
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                Metadata31(data)

    def test_inheritance_and_parameters(self):
        m = Metadata(fixture())
        self.assertEqual([m.names[i] for i in m.chain(6)], ["Child", "Base"])
        self.assertEqual([m.members(i)[0][0]["name"] for i in m.chain(6)],
                         ["<Value>k__BackingField", "inherited"])
        fields, props, methods = m.members(6)
        self.assertEqual(fields[0]["type_name"], "Type#999")
        self.assertEqual(props, [dict(name="Value", getter_type="System.Int32", setter_type="System.Int32")])
        self.assertEqual(methods[1]["params"], [dict(name="value", type_name="System.Int32")])

    def test_enum_values(self):
        self.assertEqual([r["value"] for r in Metadata(fixture()).enum_rows()],
                         [42, -42, -2147483648, 254, 65530, 4000000000, -2**40])

    def test_compressed(self):
        for raw, value in [(b"\x81\x23", 0x123), (b"\xc1\x23\x45\x67", 0x1234567),
                           (b"\xfe", 0xfffffffe), (b"\xff", 0xffffffff)]:
            self.assertEqual(compressed_uint(raw, 0), value)
        with self.assertRaises(ValueError):
            compressed_uint(b"\xe0", 0)

    def test_literals(self):
        self.assertEqual(list(Metadata(fixture()).literals()), [(1, "gacha/do"), (3, "\u96ea")])
        for s, expected in [("gacha/do", "api_endpoints"), ("/api/v1", "api_endpoints"),
                            ("home_scene", "scene_names"), ("Assets/test.asset", "asset_paths"),
                            ("BGM_VOLUME_KEY", "playerprefs_or_keys"), ("NPGAMEMON_INIT_ERROR", None),
                            ("AppGuard/check", None), ("BASE64_PUBLIC_KEY", None)]:
            self.assertEqual(category(s), expected)


if __name__ == "__main__":
    unittest.main()
