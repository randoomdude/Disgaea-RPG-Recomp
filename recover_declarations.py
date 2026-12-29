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


def field_evidence(meta, db):
    evidence = defaultdict(lambda: defaultdict(set))
    owners = defaultdict(list)
    fields = {}
    for i in meta.game:
        if EXCLUDED.search(meta.names[i]):
            continue
        owners[meta.names[i]].append(i)
        t = meta.types[i]
        props = {p['name']: p for p in meta.members(i)[1]}
        fields[i] = {}
        for f in meta.span(meta.fields, t[8], t[18]):
            name, index = meta.string(f[0]), f[1]
            fields[i][name] = index
            if t[24] & 2:
                kind = meta.resolve(t[5]) if name == 'value__' else meta.names[i]
                evidence[index][kind].add('enum')
            match = re.fullmatch(r'<(.+)>k__BackingField', name)
            if match and match[1] in props:
                prop = props[match[1]]
                for kind in (prop['getter_type'], prop['setter_type']):
                    if kind and not kind.startswith('Type#'):
                        evidence[index][kind].add('auto-property')

    # Use only a matching declared type AND independent serialized pointer evidence.
    # Do not project the nearest type onto arbitrary gaps, generics or arrays.
    known = sorted(meta.byval)
    for index, default, _ in meta.records(7, '<iii'):
        field_type = meta.fields[index][1]
        if default in meta.byval and field_type >= known[0]:
            if known[bisect_right(known, field_type)-1] == default:
                evidence[field_type][meta.resolve(default)].add('default type')
    for name, nodes in db.execute("""
            SELECT DISTINCT s.class,l.nodes FROM scripts s JOIN layouts l ON l.hash=s.hash
            WHERE s.assembly='Assembly-CSharp'"""):
        if len(owners[name]) != 1:
            continue
        chain = list(meta.chain(owners[name][0]))
        for n in json.loads(nodes):
            ptr = re.fullmatch(r'PPtr<\$?(\w+)>', n['m_Type'])
            if n['m_Level'] != 1 or not ptr:
                continue
            matches = [fields[i][n['m_Name']] for i in chain if n['m_Name'] in fields.get(i, {})]
            if len(matches) != 1 or matches[0] < known[0]:
                continue
            index = matches[0]
            candidate = meta.resolve(known[bisect_right(known, index)-1])
            if candidate.split('.')[-1] == ptr[1]:
                evidence[index][candidate].add('serialized pointer')
    return evidence


def unique_types(evidence):
    return {i: next(iter(kinds)) for i, kinds in evidence.items() if len(kinds) == 1}


def export(meta, evidence):
    inferred = unique_types(evidence)
    rows = [dict(index=k, candidate=name, source=', '.join(sorted(sources)),
                 accepted=len(evidence[k]) == 1) for k in sorted(evidence)
            for name, sources in sorted(evidence[k].items())]
    write_csv(DEST / 'field_evidence.csv', rows)
    stats = Counter()
    with (DEST / 'declarations.txt').open('w', encoding='utf-8') as out:
        print('// Declarations only. ~ marks inferred field types. Type# marks unknowns.', file=out)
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
                kind = meta.resolve(f[1])
                if kind.startswith('Type#') and f[1] in inferred:
                    kind = '~' + inferred[f[1]]
                stats['named_fields'] += not kind.startswith('Type#')
                print(f'    {kind} {meta.string(f[0])};', file=out)
            for m in meta.members(i)[2]:
                params = ', '.join(f"{p['type_name']} {p['name']}" for p in m['params'])
                sig = f"{m['return_type']} {m['name']}({params});"
                stats['listed_methods'] += 1
                stats['fully_named_signatures'] += 'Type#' not in sig
                print('    ' + sig, file=out)
    stats['ambiguous_indices'] = len(evidence) - len(inferred)
    stats['inferred_indices'] = len(inferred)
    (DEST / 'declarations.json').write_text(json.dumps(stats, indent=2))
    print(dict(stats))


def main():
    raw = (DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat').read_bytes()
    if sha(raw) != json.loads((OUT / 'code.json').read_text())['dmm_metadata_sha256']:
        raise ValueError('Stale metadata')
    meta = Metadata(raw)
    db = sqlite3.connect((DEST / 'assets.sqlite3').resolve().as_uri() + '?mode=ro', uri=True)
    try:
        if db.execute('SELECT catalog FROM source').fetchone()[0] != json.loads((OUT / 'code.json').read_text())['dmm_catalog']:
            raise ValueError('Catalog mismatch')
        export(meta, field_evidence(meta, db))
    finally:
        db.close()


if __name__ == '__main__':
    main()
