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

ASYNC_BUILDER_RETURNS = {
    'System.Runtime.CompilerServices.AsyncVoidMethodBuilder': 'System.Void',
    'System.Runtime.CompilerServices.AsyncTaskMethodBuilder': 'System.Threading.Tasks.Task',
    'Cysharp.Threading.Tasks.CompilerServices.AsyncUniTaskVoidMethodBuilder':
        'Cysharp.Threading.Tasks.UniTaskVoid',
}


def named(kind):
    return bool(kind) and not kind.startswith('Type#') and not EXCLUDED.search(kind)


def byval_owner(meta, known, index):
    pos = bisect_right(known, index)
    return meta.byval[known[pos - 1]] if pos else None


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
        resolved = [meta.resolve(kind) for kind in kinds]
        if not any(kind and EXCLUDED.search(kind) for kind in resolved):
            for kind in resolved:
                evidence[index][kind].add(source)


def layout_fields(meta, db, short_names):
    owners = defaultdict(list)
    for i, name in enumerate(meta.names):
        if not EXCLUDED.search(name):
            owners[meta.image[i].removesuffix('.dll'), name].append(i)
    cache = {}

    def fields_for(owner):
        if owner not in cache:
            fields = defaultdict(list)
            for i in meta.chain(owner):
                t = meta.types[i]
                for f in meta.span(meta.fields, t[8], t[18]):
                    fields[meta.string(f[0])].append(f[1])
            cache[owner] = fields
        return cache[owner]

    # Match script roots by assembly and qualified name. Nested structures
    # can also be identified in layouts without a matching script.
    for assembly, name, data in db.execute("""
            SELECT s.assembly, s.class, l.nodes FROM layouts l
            LEFT JOIN (SELECT DISTINCT assembly, class, hash FROM scripts) s
            ON l.hash=s.hash"""):
        matches = owners.get((assembly, name), ())
        root = matches[0] if len(matches) == 1 else None
        stack = []
        nodes = json.loads(data)
        for j, node in enumerate(nodes):
            level, kind, name = node['m_Level'], node['m_Type'], node['m_Name']
            while stack and stack[-1][0] >= level:
                stack.pop()
            parent = root if level == 1 else None
            if level > 1 and stack and stack[-1][0] == level - 1:
                parent = stack[-1][1]
            # An array's data node can own struct fields even though the
            # container and the synthetic data field cast no votes.
            types = short_names.get(kind, ())
            owner = types[0] if len(types) == 1 and kind not in ('Array', 'vector') else None
            stack.append((level, owner))
            if parent is None or EXCLUDED.search(meta.names[parent]):
                continue
            if level > 1 and name in ('Array', 'size', 'data'):
                continue
            indices = fields_for(parent).get(name, ())
            if len(indices) != 1:
                continue
            # Master DataList and some other containers use the element name
            # instead of "vector". Neither form distinguishes T[] from List<T>.
            child = nodes[j + 1] if j + 1 < len(nodes) else None
            array = child and child['m_Level'] == level + 1 and child['m_Type'] == 'Array'
            if kind in ('vector', 'Array') or (kind != 'string' and array):
                continue
            yield indices[0], node


def serialized_evidence(meta, db, evidence, known):
    short_names = defaultdict(list)
    for i, t in enumerate(meta.types):
        short_names[meta.string(t[0])].append(i)
    for index, node in layout_fields(meta, db, short_names):
        kind = node['m_Type']
        # Booleans, bytes and byte-backed enums share this representation.
        # Leave any independent metadata evidence intact without casting a vote.
        if kind == 'UInt8':
            continue
        owner = byval_owner(meta, known, index)
        declared = meta.names[owner] if owner is not None else None
        ptr = re.fullmatch(r'PPtr<\$?(\w+)>', kind)
        if ptr:
            if owner is None or meta.string(meta.types[owner][0]) != ptr[1]:
                continue
            candidate, source = declared, 'serialized pointer'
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
            source = 'serialized type'
        elif owner is not None and short_names.get(kind) == [owner]:
            candidate, source = declared, 'serialized class'
        else:
            continue
        if named(candidate):
            evidence[index][candidate].add('nested layout' if node['m_Level'] > 1 else source)


def event_evidence(meta, evidence, known, events, methods, fields):
    for name, index, add, remove, _, _ in events:
        kinds = [meta.resolve(index)]
        for accessor in (add, remove):
            if accessor >= 0:
                params = methods[accessor]['params']
                if params:
                    kinds.append(params[-1]['type_name'])
        if any(kind and EXCLUDED.search(kind) for kind in kinds):
            continue
        candidates = {kind for kind in kinds if named(kind)}
        if len(candidates) != 1:
            continue
        candidate, = candidates
        backing = fields.get(meta.string(name), ())
        if len(backing) == 1:
            owner = byval_owner(meta, known, backing[0])
            if owner is not None and meta.names[owner] == candidate:
                evidence[backing[0]][candidate].add('event backing')
        if index not in meta.byval:
            owner = byval_owner(meta, known, index)
            if owner is not None and meta.names[owner] == candidate:
                evidence[index][candidate].add('event accessor')


def async_builder(meta, known, index, i, methods):
    owner = byval_owner(meta, known, index)
    if owner is None or meta.types[owner][6] >= 0:
        return None
    kind = meta.names[owner]
    expected = ASYNC_BUILDER_RETURNS.get(kind)
    if not expected or not named(kind):
        return None
    t = meta.types[i]
    match = re.search(r'\+<([^<>]+)>d__[0-9]+$', meta.names[i])
    if not match or '`' in meta.names[i] or t[6] >= 0 or t[3] not in meta.byval:
        return None
    if not {'MoveNext', 'SetStateMachine'} <= {m['name'] for m in methods}:
        return None
    # The generated name does not identify an overload. Require every matching
    # method on the exact enclosing type to return the same concrete type.
    enclosing = meta.types[meta.byval[t[3]]]
    returns = {meta.resolve(m[2]) for m in meta.span(meta.methods, enclosing[9], enclosing[16])
               if meta.string(m[0]) == match[1]}
    return kind if returns == {expected} else None


def _norm_ident(name):
    return re.sub(r'^(?:m_|_)', '', name or '').replace('_', '').lower()


def _non_generic_owner(meta, known, index):
    owner = byval_owner(meta, known, index)
    if owner is None or meta.types[owner][6] >= 0:
        return None
    name = meta.names[owner]
    if '`' in name or not named(name):
        return None
    return owner, name


def member_evidence(meta, evidence, known, i, t, props, methods):
    f_by_norm = defaultdict(list)
    for f in meta.span(meta.fields, t[8], t[18]):
        fn = meta.string(f[0])
        if '<' in fn:
            continue
        norm = _norm_ident(fn)
        if not norm:
            continue
        if EXCLUDED.search(fn):
            f_by_norm[norm].append(None)
        else:
            f_by_norm[norm].append((fn, f[1]))

    def unique_field(norm):
        matches = f_by_norm.get(norm, ()) if norm else ()
        if len(matches) != 1 or matches[0] is None:
            return None
        return matches[0]

    for p in props:
        if EXCLUDED.search(p['name']):
            continue
        pair = (p['getter_type'], p['setter_type'])
        if any(k and EXCLUDED.search(k) for k in pair):
            continue
        kinds = {k for k in pair if named(k)}
        if len(kinds) != 1:
            continue
        pk, = kinds
        match_field = unique_field(_norm_ident(p['name']))
        if match_field is not None:
            _, fi = match_field
            bo = _non_generic_owner(meta, known, fi)
            if bo and bo[1] == pk:
                evidence[fi][pk].add('property field')

    for m in methods:
        mname = m['name']
        if EXCLUDED.search(mname):
            continue
        source = 'ctor param field' if mname == '.ctor' else 'method param field'
        params = m.get('params', ())
        for p in params:
            if EXCLUDED.search(p['name']) or not named(p['type_name']):
                continue
            match_field = unique_field(_norm_ident(p['name']))
            if match_field is not None:
                _, fi = match_field
                bo = _non_generic_owner(meta, known, fi)
                if bo and bo[1] == p['type_name']:
                    evidence[fi][p['type_name']].add(source)

        ret = m.get('return_type')
        if (not params and named(ret)
                and ret != 'System.Void'
                and mname.startswith(('Get', 'get_'))):
            stem = mname[4:] if mname.startswith('get_') else mname[3:]
            match_field = unique_field(_norm_ident(stem))
            if match_field is not None:
                _, fi = match_field
                bo = _non_generic_owner(meta, known, fi)
                if bo and bo[1] == ret:
                    evidence[fi][ret].add('getter field')

    if (t[6] < 0 and '`' not in meta.names[i] and named(meta.names[i])
            and any(not EXCLUDED.search(p['name']) and p['getter_type'] == meta.names[i] for p in props)):
        for f in meta.span(meta.fields, t[8], t[18]):
            fn = meta.string(f[0])
            if '<' in fn or EXCLUDED.search(fn):
                continue
            if (re.fullmatch(r'(?:m_|s_|_)?(?:instance|Instance|current|Current|default|Default|empty|Empty)', fn)
                    and byval_owner(meta, known, f[1]) == i):
                evidence[f[1]][meta.names[i]].add('self field')


def closure_delegate_evidence(meta, evidence, known):
    invoke_sigs = {}
    for i, t in enumerate(meta.types):
        if (meta.resolve(t[4]) != 'System.MulticastDelegate'
                or t[6] >= 0 or '`' in meta.names[i]
                or not named(meta.names[i])):
            continue
        _, _, methods = meta.members(i)
        invokes = [m for m in methods if m['name'] == 'Invoke']
        if len(invokes) != 1:
            continue
        inv = invokes[0]
        sig_types = [inv['return_type'], *(p['type_name'] for p in inv['params'])]
        if any(not k or EXCLUDED.search(k) for k in sig_types):
            continue
        invoke_sigs[i] = (inv['return_type'], tuple(p['type_name'] for p in inv['params']))

    for i, t in enumerate(meta.types):
        if (t[6] >= 0 or '`' in meta.names[i]
                or EXCLUDED.search(meta.names[i])
                or not re.search(r'(?:^|\+)<>c$', meta.names[i])):
            continue
        _, _, methods = meta.members(i)
        lambdas = {}
        dup_suffixes = set()
        for m in methods:
            match = re.search(r'>b__([0-9]+_[0-9]+)$', m['name'])
            if not match:
                continue
            suffix = match[1]
            if suffix in dup_suffixes or suffix in lambdas:
                dup_suffixes.add(suffix)
                lambdas.pop(suffix, None)
                continue
            sig_types = [m['return_type'], *(p['type_name'] for p in m['params'])]
            if EXCLUDED.search(m['name']) or any(not k or EXCLUDED.search(k) for k in sig_types):
                dup_suffixes.add(suffix)
                continue
            lambdas[suffix] = (m['return_type'], tuple(p['type_name'] for p in m['params']))
        if not lambdas:
            continue
        for f in meta.span(meta.fields, t[8], t[18]):
            fn = meta.string(f[0])
            if EXCLUDED.search(fn):
                continue
            match = re.search(r'<>9__([0-9]+_[0-9]+)$', fn)
            if not match:
                continue
            sig = lambdas.get(match[1])
            if sig is None:
                continue
            bo = byval_owner(meta, known, f[1])
            if bo in invoke_sigs and named(meta.names[bo]) and invoke_sigs[bo] == sig:
                evidence[f[1]][meta.names[bo]].add('closure delegate')


def field_evidence(meta, db):
    evidence = defaultdict(lambda: defaultdict(set))
    known = sorted(meta.byval)
    events = meta.records(3, '<iiiiii')
    for i, t in enumerate(meta.types):
        if EXCLUDED.search(meta.names[i]):
            continue
        _, properties, methods = meta.members(i)
        props = {p['name']: p for p in properties}
        fields = defaultdict(list)
        for f in meta.span(meta.fields, t[8], t[18]):
            name, index = meta.string(f[0]), f[1]
            fields[name].append(index)
            if t[24] & 2:
                kind = meta.resolve(t[5]) if name == 'value__' else meta.names[i]
                if named(kind):
                    evidence[index][kind].add('enum')
            match = re.fullmatch(r'<(.+)>k__BackingField', name)
            if match and match[1] in props:
                prop = props[match[1]]
                for kind in (prop['getter_type'], prop['setter_type']):
                    if named(kind):
                        evidence[index][kind].add('auto-property')
            if name == '<>4__this' and t[3] in meta.byval:
                pos = bisect_right(known, index)
                enclosing = meta.names[meta.byval[t[3]]]
                if pos and known[pos - 1] == t[3] and named(enclosing):
                    evidence[index][enclosing].add('closure this')
            if (name == '<>9' and re.search(r'(?:^|\+)<>c$', meta.names[i])
                    and '`' not in meta.names[i] and byval_owner(meta, known, index) == i
                    and named(meta.names[i])):
                evidence[index][meta.names[i]].add('closure cache')
            if re.fullmatch(r'(?:<>8__[0-9]+|CS\$<>8__locals[0-9]+)', name):
                owner = byval_owner(meta, known, index)
                if (owner is not None and named(meta.names[owner])
                        and re.search(r'\+<>c__DisplayClass[0-9]+_[0-9]+$', meta.names[owner])
                        and '`' not in meta.names[owner]
                        and t[3] >= 0 and meta.types[owner][3] == t[3]):
                    evidence[index][meta.names[owner]].add('closure display')
            if name == '<>t__builder':
                kind = async_builder(meta, known, index, i, methods)
                if kind:
                    evidence[index][kind].add('async builder')
            if name == '<>1__state':
                owner = byval_owner(meta, known, index)
                if owner is not None and meta.names[owner] == 'System.Int32':
                    evidence[index]['System.Int32'].add('state machine state')
        if t[19]:
            event_evidence(meta, evidence, known, meta.span(events, t[10], t[19]), methods, fields)
        member_evidence(meta, evidence, known, i, t, properties, methods)

    closure_delegate_evidence(meta, evidence, known)
    default_evidence(meta, evidence, known, 7, meta.fields, 1, 'default type')
    default_evidence(meta, evidence, known, 6, meta.params, 2, 'parameter default')
    serialized_evidence(meta, db, evidence, known)
    for index, kinds in list(evidence.items()):
        if index in meta.byval and meta.resolve(index) not in kinds:
            kind = meta.resolve(index)
            if EXCLUDED.search(kind):
                # A hidden byval conflict must not turn into a unanimous vote.
                del evidence[index]
            else:
                kinds[kind].add('byval')
    return evidence


def byval_span_evidence(meta, evidence, known=None, *, require_corroboration=False):
    """Validate the v31 index layout, then add field and parameter votes in place."""
    if known is None:
        known = sorted(meta.byval)
    if not known:
        return evidence

    # Check the entire metadata table, even for members omitted from the export.
    first = known[0]
    if any(m[2] >= first and m[2] not in meta.byval for m in meta.methods):
        raise ValueError('Non-byval method return in byval range')
    all_field_span = {f[1] for f in meta.fields if f[1] >= first and f[1] not in meta.byval}
    all_param_span = {p[2] for p in meta.params if p[2] >= first and p[2] not in meta.byval}
    if not all_field_span.isdisjoint(all_param_span):
        raise ValueError('Overlapping field and parameter indices')
    indices = all_field_span | all_param_span
    if indices and max(indices) > known[-1]:
        raise ValueError('Member index beyond last byval')

    # Cache each validated owner once. Generic groups cannot identify a concrete
    # type from the preceding byval index alone.
    candidates = {}
    for index in indices:
        owner = byval_owner(meta, known, index)
        if owner is None or meta.types[owner][6] >= 0 or '`' in meta.names[owner]:
            raise ValueError('Missing or generic byval owner')
        if named(meta.names[owner]):
            candidates[index] = meta.names[owner]

    corroborated = 0
    for index, kinds in evidence.items():
        if index < first or len(kinds) != 1:
            continue
        kind, = kinds
        if not kind or EXCLUDED.search(kind):
            continue
        owner = byval_owner(meta, known, index)
        if owner is None or meta.names[owner] != kind:
            raise ValueError('Byval owner disagrees with existing evidence')
        corroborated += 1
    if require_corroboration and not corroborated:
        raise ValueError('No corroborating byval evidence')

    def vote(index, source):
        if index not in candidates or any(
                kind and EXCLUDED.search(kind) for kind in evidence.get(index, ())):
            return
        evidence[index][candidates[index]].add(source)

    for i, t in enumerate(meta.types):
        if EXCLUDED.search(meta.names[i]):
            continue
        for f in meta.span(meta.fields, t[8], t[18]):
            if f[1] in all_field_span and not EXCLUDED.search(meta.string(f[0])):
                vote(f[1], 'byval field span')
        for m in meta.span(meta.methods, t[9], t[16]):
            if EXCLUDED.search(meta.string(m[0])):
                continue
            for p in meta.span(meta.params, m[4], m[10]):
                if p[2] in all_param_span and not EXCLUDED.search(meta.string(p[0])):
                    vote(p[2], 'byval param span')
    return evidence


def unique_types(evidence):
    return {i: next(iter(kinds)) for i, kinds in evidence.items() if len(kinds) == 1}


def export(meta, evidence, metadata=None, catalog=None):
    # Keep a hidden conflict from promoting another candidate at export time.
    evidence = {i: kinds for i, kinds in evidence.items()
                if not any(kind and EXCLUDED.search(kind) for kind in kinds)}
    inferred = unique_types(evidence)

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
                kind = meta.resolve(f[1])
                kind = f'Type#{f[1]}' if kind and EXCLUDED.search(kind) else render(kind)
                stats['named_fields'] += named(kind)
                name = EXCLUDED.sub('[excluded]', meta.string(f[0]))
                print(f'    {kind} {name};', file=out)
            for j, m in enumerate(meta.members(i)[2]):
                types = [m['return_type'], *(p['type_name'] for p in m['params'])]
                # Retain numeric metadata references for hidden direct types.
                if any(kind and EXCLUDED.search(kind) for kind in types):
                    raw = meta.methods[t[9] + j]
                    indices = [raw[2], *(p[2] for p in meta.span(meta.params, raw[4], raw[10]))]
                    types = [f'Type#{idx}' if kind and EXCLUDED.search(kind) else kind
                             for idx, kind in zip(indices, types)]
                stats['direct_named_signatures'] += all(map(named, types))
                rendered = [render(kind) for kind in types]
                params = ', '.join(f"{kind} {p['name']}" for kind, p in zip(rendered[1:], m['params']))
                sig = f"{rendered[0]} {m['name']}({params});"
                stats['listed_methods'] += 1
                stats['fully_named_signatures'] += all(map(named, rendered))
                print('    ' + EXCLUDED.sub('[excluded]', sig), file=out)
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
        evidence = field_evidence(meta, db)
        byval_span_evidence(meta, evidence, require_corroboration=True)
        export(meta, evidence, metadata, catalog)
    finally:
        db.close()


if __name__ == '__main__':
    main()
