"""Cross-reference IL2CPP fields with compiler metadata and Unity script layouts."""
from bisect import bisect_right
from collections import Counter, defaultdict
import json
import re
import sqlite3

from asset_index import DEST
from compare_dmm import OUT, write_csv
from metadata_extract import DEFAULT_DATA, EXCLUDED, Metadata
from snapshot import sha


SERIALIZED_TYPES = {
    'int': 'System.Int32', 'unsigned int': 'System.UInt32',
    'SInt64': 'System.Int64', 'UInt64': 'System.UInt64',
    'float': 'System.Single', 'double': 'System.Double', 'string': 'System.String',
    'SInt16': 'System.Int16', 'UInt16': 'System.UInt16', 'SInt8': 'System.SByte',
    'char': 'System.Char', 'ColorRGBA': 'UnityEngine.Color',
    'Vector2f': 'UnityEngine.Vector2', 'Vector3f': 'UnityEngine.Vector3',
    'Vector4f': 'UnityEngine.Vector4', 'Quaternionf': 'UnityEngine.Quaternion',
    'Rectf': 'UnityEngine.Rect', 'AnimationCurve': 'UnityEngine.AnimationCurve',
    'UnityEvent': 'UnityEngine.Events.UnityEvent',
}


def default_evidence(meta, evidence, known, section, members, slot, source):
    # v31 stores the constant's storage type. Even unanimous defaults can be
    # underlying integers of enums (including constants outside the enum).
    # Require a matching byval group, then check *all* defaults for that index.
    defaults = defaultdict(set)
    for member, default, _ in meta.records(section, '<iii'):
        defaults[members[member][slot]].add(default)
    for index, kinds in defaults.items():
        pos = bisect_right(known, index)
        if not pos or known[pos - 1] not in kinds:
            continue
        # An unresolved storage index still votes against a known candidate.
        for kind in kinds:
            evidence[index][meta.resolve(kind)].add(source)


def layout_fields(meta, db):
    owners = defaultdict(list)
    for i, name in enumerate(meta.names):
        if not EXCLUDED.search(name):
            owners[meta.image[i].removesuffix('.dll'), name].append(i)
    # The same layout may be shared across scripts. Match the assembly and
    # qualified owner, and reject fields shadowed anywhere in its base chain.
    for assembly, name, data in db.execute("""
            SELECT s.assembly, s.class, l.nodes FROM layouts l
            LEFT JOIN (SELECT DISTINCT assembly, class, hash FROM scripts) s
            ON l.hash=s.hash"""):
        matches = owners.get((assembly, name), ())
        if len(matches) != 1:
            continue
        fields = defaultdict(list)
        for i in meta.chain(matches[0]):
            t = meta.types[i]
            for f in meta.span(meta.fields, t[8], t[18]):
                fields[meta.string(f[0])].append(f[1])
        nodes = json.loads(data)
        for j, node in enumerate(nodes):
            if node['m_Level'] != 1:
                continue
            indices = fields.get(node['m_Name'], ())
            if len(indices) != 1:
                continue
            kind = node['m_Type']
            # Master DataList and some other containers use the element name
            # instead of "vector". Neither form distinguishes T[] from List<T>.
            child = nodes[j + 1] if j + 1 < len(nodes) else None
            array = child and child['m_Level'] == 2 and child['m_Type'] == 'Array'
            if kind in ('vector', 'Array') or (kind != 'string' and array):
                continue
            yield indices[0], node


def serialized_evidence(meta, db, evidence, known):
    short_names = defaultdict(list)
    for i, t in enumerate(meta.types):
        short_names[meta.string(t[0])].append(i)
    for index, node in layout_fields(meta, db):
        kind = node['m_Type']
        # Booleans, bytes and byte-backed enums share this representation.
        # Leave any independent metadata evidence intact without casting a vote.
        if kind == 'UInt8':
            continue
        pos = bisect_right(known, index)
        owner = meta.byval[known[pos - 1]] if pos else None
        declared = meta.names[owner] if owner is not None else None
        ptr = re.fullmatch(r'PPtr<\$?(\w+)>', kind)
        if ptr:
            if owner is not None and meta.string(meta.types[owner][0]) == ptr[1]:
                evidence[index][declared].add('serialized pointer')
        elif kind in SERIALIZED_TYPES:
            candidate = SERIALIZED_TYPES[kind]
            # An integer wire type does not override an enum declaration.
            if (owner is not None and meta.types[owner][24] & 2
                    and meta.resolve(meta.types[owner][5]) == candidate):
                continue
            if kind == 'ColorRGBA' and node.get('m_ByteSize') == 4:
                candidate = 'UnityEngine.Color32'
            if kind == 'UInt16' and declared == 'System.Char':
                candidate = declared
            evidence[index][candidate].add('serialized type')
        elif owner is not None and short_names.get(kind) == [owner]:
            evidence[index][declared].add('serialized class')


def field_evidence(meta, db):
    evidence = defaultdict(lambda: defaultdict(set))
    for i in meta.game:
        if EXCLUDED.search(meta.names[i]):
            continue
        t = meta.types[i]
        props = {p['name']: p for p in meta.members(i)[1]}
        for f in meta.span(meta.fields, t[8], t[18]):
            name, index = meta.string(f[0]), f[1]
            if t[24] & 2:
                kind = meta.resolve(t[5]) if name == 'value__' else meta.names[i]
                evidence[index][kind].add('enum')
            match = re.fullmatch(r'<(.+)>k__BackingField', name)
            if match and match[1] in props:
                prop = props[match[1]]
                for kind in (prop['getter_type'], prop['setter_type']):
                    if kind and not kind.startswith('Type#'):
                        evidence[index][kind].add('auto-property')

    known = sorted(meta.byval)
    default_evidence(meta, evidence, known, 7, meta.fields, 1, 'default type')
    default_evidence(meta, evidence, known, 6, meta.params, 2, 'parameter default')
    serialized_evidence(meta, db, evidence, known)
    for index, kinds in evidence.items():
        if index in meta.byval and meta.resolve(index) not in kinds:
            kinds[meta.resolve(index)].add('byval')
    return evidence


def unique_types(evidence):
    return {i: next(iter(kinds)) for i, kinds in evidence.items() if len(kinds) == 1}


def export(meta, evidence, metadata=None, catalog=None):
    inferred = unique_types(evidence)

    def named(kind):
        return bool(kind) and not kind.startswith('Type#')

    def render(kind):
        if kind and kind.startswith('Type#'):
            index = int(kind[5:])
            if named(inferred.get(index)):
                return '~' + inferred[index]
        return kind

    rows = [dict(index=k, candidate=name, source=', '.join(sorted(sources)),
                 accepted=len(evidence[k]) == 1) for k in sorted(evidence)
            for name, sources in sorted(evidence[k].items(), key=lambda item: item[0] or '')]
    write_csv(DEST / 'field_evidence.csv', rows, ['index', 'candidate', 'source', 'accepted'])
    stats = Counter()
    with (DEST / 'declarations.txt').open('w', encoding='utf-8') as out:
        print('// Declarations only. ~ marks inferred types. Type# marks unknowns.', file=out)
        for i in meta.game:
            t = meta.types[i]
            stats['types'] += 1
            stats['fields'] += t[18]
            stats['methods'] += t[16]
            if EXCLUDED.search(meta.names[i]):
                continue
            print(f'\n[{i}] {meta.names[i]}', file=out)
            stats['listed_types'] += 1
            for f in meta.span(meta.fields, t[8], t[18]):
                kind = render(meta.resolve(f[1]))
                stats['named_fields'] += named(kind)
                print(f'    {kind} {meta.string(f[0])};', file=out)
            for m in meta.members(i)[2]:
                types = [m['return_type'], *(p['type_name'] for p in m['params'])]
                stats['direct_named_signatures'] += all(map(named, types))
                rendered = [render(kind) for kind in types]
                params = ', '.join(f"{kind} {p['name']}" for kind, p in zip(rendered[1:], m['params']))
                sig = f"{rendered[0]} {m['name']}({params});"
                stats['listed_methods'] += 1
                stats['fully_named_signatures'] += all(map(named, rendered))
                print('    ' + sig, file=out)
    stats['ambiguous_indices'] = len(evidence) - len(inferred)
    stats['inferred_indices'] = len(inferred)
    stats['metadata'] = metadata
    stats['catalog'] = catalog
    stats['declarations_sha256'] = sha((DEST / 'declarations.txt').read_bytes())
    (DEST / 'declarations.json').write_text(json.dumps(stats, indent=2))
    print(dict(stats))


def main():
    raw = (DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat').read_bytes()
    code = json.loads((OUT / 'code.json').read_text())
    metadata = sha(raw)
    if metadata != code['dmm_metadata_sha256']:
        raise ValueError('Stale metadata')
    meta = Metadata(raw)
    db = sqlite3.connect((DEST / 'assets.sqlite3').resolve().as_uri() + '?mode=ro', uri=True)
    try:
        catalog = db.execute('SELECT catalog FROM source').fetchone()[0]
        if catalog != code['dmm_catalog']:
            raise ValueError('Catalog mismatch')
        export(meta, field_evidence(meta, db), metadata, catalog)
    finally:
        db.close()


if __name__ == '__main__':
    main()
