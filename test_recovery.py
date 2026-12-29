"""Synthetic checks for the offline recovery tools."""
import json
import sqlite3
import struct
import unittest
from types import SimpleNamespace

from UnityPy.helpers.TypeTreeNode import TypeTreeNode

from asset_index import layout
from metadata_extract import Metadata
from recover_declarations import field_evidence, unique_types
from recover_models import describe, identifier, payload
from recover_scenes import connections
from test_dmm import fixture


def node(kind, name, *children, flags=0):
    return SimpleNamespace(m_Type=kind, m_Name=name, m_Children=children, m_MetaFlag=flags)


class RecoveryTests(unittest.TestCase):
    def test_sanitized_code(self):
        self.assertEqual(identifier('class'), '@class')
        for invalid in ['a b', 'a;', '0bad', 'foo\n', 'x.y', 'foo()']:
            with self.assertRaises(ValueError):
                identifier(invalid)

    def test_record_array(self):
        row = node('Row', 'data', node('int', 'id'), node('UInt8', 'flag', flags=0x4000))
        models = {}
        cs, read, write = describe(node('Row', 'list', node('Array', 'Array', row)), models)
        self.assertEqual(cs, '@Row[]')
        self.assertIn('r.Many', read)
        self.assertIn('item.Write(w)', write)
        self.assertEqual(models['@Row'][1][2], 'r.ReadAlignedByte()')
        with self.assertRaises(ValueError):
            describe(node('Row', 'data', node('string', 'id')), models)

    def test_padded_name(self):
        for size in range(9):
            data = bytes(28) + struct.pack('<I', size) + b'a' * size + bytes(-size % 4)
            self.assertEqual(payload(data + bytes(4)), bytes(4))
            with self.assertRaises(ValueError):
                payload(data)

    def test_event_and_object_edges(self):
        local = {'m_FileID': 0, 'm_PathID': 21}
        data = {'actions': [{'m_Target': local, 'm_MethodName': 'OnPress'}],
                'icon': {'m_FileID': 2, 'm_PathID': -1}, 'missing': dict(local, m_PathID=0)}
        self.assertEqual(list(connections(data)),
                         [('actions[0]', 0, 21, 'OnPress'), ('icon', 2, -1, '')])

    def test_conflicting_evidence(self):
        self.assertEqual(unique_types({1: {'A': {}, 'B': {}}, 2: {'C': {}}}), {2: 'C'})

    def test_auto_property(self):
        with sqlite3.connect(':memory:') as db:
            db.executescript('CREATE TABLE scripts(class,assembly,hash); CREATE TABLE layouts(hash,nodes);')
            evidence = field_evidence(Metadata(fixture()), db)
            self.assertEqual(evidence[999]['System.Int32'], {'auto-property'})

    def test_layout_round_trip(self):
        data = [dict(m_Level=i, m_Type=t, m_Name=n, m_ByteSize=4, m_Version=1,
                     m_TypeFlags=0, m_Index=i, m_MetaFlag=0x4000, m_RefTypeHash=0)
                for i, (t, n) in enumerate([('Row', 'Base'), ('int', 'value')])]
        tree = TypeTreeNode.from_list(data)
        copy = TypeTreeNode.from_list(json.loads(layout(tree)))
        self.assertEqual(copy.m_Children[0].m_Name, 'value')
        self.assertEqual(copy.m_Children[0].m_MetaFlag, 0x4000)


if __name__ == '__main__':
    unittest.main()
