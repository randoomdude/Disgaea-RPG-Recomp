"""Index v31 method declarations, accessors and virtual dispatch. Run after unity_code.py.

All IDs are zero-based metadata row indexes. Only declaration tokens are
assembly-relative. The index contains no method bodies or native addresses.
"""
from bisect import bisect_right
from collections import Counter
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from metadata31 import GAME, Metadata31

ROOT = Path(__file__).resolve().parent / '.local/dmm'
DATA = Path.home() / 'DisgaeaRPG/DisgaeaRPG_Data/il2cpp_data/Metadata/global-metadata.dat'
SCHEMA = """
CREATE TABLE methods(method_id INTEGER PRIMARY KEY, owner INTEGER, token INTEGER UNIQUE,
    flags INTEGER, impl_flags INTEGER, slot INTEGER, arity INTEGER);
CREATE INDEX method_owner ON methods(owner, slot);
CREATE TABLE signature_types(method_id INTEGER REFERENCES methods, position INTEGER,
    parameter_id INTEGER UNIQUE, token INTEGER, type_ref INTEGER, type_id INTEGER,
    PRIMARY KEY(method_id, position));
CREATE INDEX signature_ref ON signature_types(type_ref);
CREATE TABLE parameter_defaults(parameter_id INTEGER PRIMARY KEY REFERENCES signature_types(parameter_id),
    storage_ref INTEGER NOT NULL, storage_type_id INTEGER, has_data INTEGER NOT NULL);
CREATE TABLE signature_differences(kind TEXT, owner INTEGER, declaration INTEGER,
    target INTEGER, position INTEGER, declared_ref INTEGER, target_ref INTEGER,
    declared_type_id INTEGER, target_type_id INTEGER,
    evidence TEXT NOT NULL CHECK(evidence IN ('generic_pattern','default_storage','unclassified')),
    PRIMARY KEY(kind, owner, declaration, target, position));
CREATE TABLE generic_annotations(declaration INTEGER, position INTEGER,
    family TEXT NOT NULL, role TEXT NOT NULL, source_shape TEXT, test_module TEXT NOT NULL,
    PRIMARY KEY(declaration, position));
CREATE INDEX generic_family ON generic_annotations(family, role);
CREATE INDEX difference_lookup ON signature_differences(declaration, position);
CREATE VIEW generic_evidence AS
    SELECT d.*, a.family, a.role, a.source_shape, a.test_module
    FROM signature_differences d LEFT JOIN generic_annotations a USING(declaration, position)
    WHERE d.evidence='generic_pattern';
CREATE VIEW differing_relationships AS
    SELECT kind, owner, declaration, target, count(*) AS positions,
           CASE WHEN count(DISTINCT evidence)=1 THEN min(evidence) ELSE 'mixed' END AS evidence
    FROM signature_differences GROUP BY kind, owner, declaration, target;
CREATE TABLE inheritance(owner INTEGER PRIMARY KEY, parent_ref INTEGER, parent_id INTEGER);
CREATE INDEX by_parent ON inheritance(parent_id);
CREATE TABLE overrides(method_id INTEGER PRIMARY KEY REFERENCES methods,
    base_method INTEGER REFERENCES references_by_id, depth INTEGER NOT NULL CHECK(depth > 0));
CREATE INDEX by_base ON overrides(base_method);
CREATE VIEW override_edges AS
    SELECT m.owner, m.method_id, m.slot, o.depth, r.owner AS base_owner, o.base_method,
           (r.flags & 1024) != 0 AS base_abstract
    FROM overrides o JOIN methods m USING(method_id)
    JOIN references_by_id r ON r.method_id = o.base_method;
CREATE TABLE generic_owners(container_id INTEGER PRIMARY KEY, owner INTEGER,
    is_method INTEGER, parameter_count INTEGER, UNIQUE(owner, is_method));
-- Multiple raw references can also reflect modifiers. Do not infer a type shape.
CREATE VIEW generic_reference_groups AS
    SELECT d.kind, d.owner, d.declaration, d.target, g.parameter_count,
           d.declared_ref, d.target_ref, count(*) AS positions,
           count(*) OVER (PARTITION BY d.kind,d.owner,d.declaration,d.target) AS distinct_pairs
    FROM signature_differences d JOIN generic_owners g
      ON g.owner=d.declaration AND g.is_method=1
    WHERE d.evidence='generic_pattern'
    GROUP BY d.kind,d.owner,d.declaration,d.target,g.parameter_count,d.declared_ref,d.target_ref;
CREATE TABLE generic_parameters(parameter_id INTEGER PRIMARY KEY,
    container_id INTEGER REFERENCES generic_owners, position INTEGER, flags INTEGER,
    UNIQUE(container_id, position));
CREATE TABLE generic_constraints(parameter_id INTEGER REFERENCES generic_parameters,
    position INTEGER, type_ref INTEGER, type_id INTEGER, PRIMARY KEY(parameter_id, position));
CREATE TABLE accessors(owner INTEGER, member_token INTEGER, role TEXT,
    method_id INTEGER REFERENCES methods, PRIMARY KEY(owner, member_token, role));
CREATE TABLE references_by_id(method_id INTEGER PRIMARY KEY, owner INTEGER, token INTEGER,
    flags INTEGER, arity INTEGER);
CREATE TABLE dispatch(owner INTEGER, slot INTEGER, kind TEXT, target_method INTEGER REFERENCES references_by_id,
    method_spec INTEGER, PRIMARY KEY(owner, slot));
CREATE INDEX by_target ON dispatch(target_method);
CREATE TABLE interfaces(owner INTEGER, type_ref INTEGER, interface_id INTEGER,
    slot_offset INTEGER, PRIMARY KEY(owner, type_ref));
CREATE TABLE contracts(owner INTEGER, declaration INTEGER REFERENCES references_by_id, slot INTEGER,
    PRIMARY KEY(owner, declaration), FOREIGN KEY(owner, slot) REFERENCES dispatch);
CREATE VIEW targets AS
    SELECT d.*, r.owner AS target_owner, r.token AS target_token,
           (r.flags & 1024) != 0 AS is_abstract
    FROM dispatch d LEFT JOIN references_by_id r ON d.target_method = r.method_id;
-- A slot can come from a distant ancestor. Never promote its owner to parent_id.
CREATE INDEX inheritance_ref ON inheritance(parent_ref);
CREATE VIEW unresolved_parents AS
    SELECT owner, parent_ref, count(*) OVER (PARTITION BY parent_ref) AS sharing_types
    FROM inheritance WHERE parent_id IS NULL AND parent_ref >= 0;
CREATE VIEW parent_slot_evidence AS
    SELECT u.parent_ref, u.sharing_types, t.*,
           CASE WHEN t.kind != 'direct' THEN t.kind
                WHEN t.target_owner=t.owner THEN 'local' ELSE 'external' END AS origin
    FROM unresolved_parents u JOIN targets t USING(owner);
-- Count slots independently of contracts: multiple declarations can share a slot.
CREATE VIEW parent_spec_usage AS
    SELECT e.parent_ref,e.method_spec,count(*) AS slot_count,
           count(DISTINCT e.owner) AS owner_count,count(DISTINCT e.slot) AS slot_numbers,
           sum(EXISTS(SELECT 1 FROM contracts c WHERE c.owner=e.owner AND c.slot=e.slot))
               AS contract_slots
    FROM parent_slot_evidence e WHERE e.kind='spec'
    GROUP BY e.parent_ref,e.method_spec;
CREATE VIEW parent_spec_contracts AS
    SELECT e.parent_ref,e.method_spec,e.owner,e.slot,c.declaration
    FROM parent_slot_evidence e JOIN contracts c USING(owner,slot)
    WHERE e.kind='spec';
-- Structural candidates only. A matching interface may be inherited indirectly.
CREATE INDEX interface_layout ON interfaces(interface_id, slot_offset);
CREATE TABLE candidate_layouts(owner INTEGER PRIMARY KEY, slot_count INTEGER NOT NULL);
CREATE VIEW generic_base_candidates AS
    SELECT p.owner,p.parent_ref,i.interface_id,b.owner AS candidate,
           count(DISTINCT p.declaration) AS matched_contracts
    FROM parent_spec_contracts p
    JOIN references_by_id r ON r.method_id=p.declaration
    JOIN interfaces i ON i.owner=p.owner AND i.interface_id=r.owner
    JOIN interfaces b ON b.interface_id=i.interface_id AND b.slot_offset=i.slot_offset
                     AND b.owner!=p.owner
    JOIN candidate_layouts layout ON layout.owner=b.owner
    JOIN dispatch last_slot ON last_slot.owner=p.owner AND last_slot.slot=layout.slot_count-1
    JOIN contracts c ON c.owner=b.owner AND c.slot=p.slot AND c.declaration=p.declaration
    JOIN targets t ON t.owner=b.owner AND t.slot=c.slot AND t.target_owner=b.owner
    GROUP BY p.owner,p.parent_ref,i.interface_id,b.owner;
CREATE VIEW implementations AS
    SELECT c.owner, c.declaration, c.slot, d.kind, d.target_method, d.method_spec
    FROM contracts c JOIN dispatch d USING(owner, slot);
-- Exact raw references only. Neighbouring indices do not imply type identity.
CREATE INDEX interface_ref ON interfaces(type_ref);
CREATE VIEW unresolved_constraint_usage AS
    SELECT c.type_ref,count(*) AS constraint_count,
           count(DISTINCT p.container_id) AS container_count,
           (SELECT count(*) FROM signature_types s WHERE s.type_ref=c.type_ref) AS signature_count,
           (SELECT count(*) FROM inheritance i WHERE i.parent_ref=c.type_ref) AS parent_count,
           (SELECT count(*) FROM interfaces f WHERE f.type_ref=c.type_ref) AS interface_count
    FROM generic_constraints c JOIN generic_parameters p USING(parameter_id)
    WHERE c.type_id IS NULL GROUP BY c.type_ref;
-- Equality of raw references within one type, independent of base identification.
CREATE VIEW parent_constraint_matches AS
    SELECT i.owner,i.parent_ref,g.container_id,p.parameter_id,
           p.position AS parameter_position,c.position AS constraint_position
    FROM unresolved_parents i JOIN generic_owners g ON g.owner=i.owner AND g.is_method=0
    JOIN generic_parameters p USING(container_id)
    JOIN generic_constraints c USING(parameter_id)
    WHERE c.type_id IS NULL AND c.type_ref=i.parent_ref;
CREATE TABLE unresolved_overrides(
    method_id INTEGER PRIMARY KEY REFERENCES methods, boundary_owner INTEGER NOT NULL,
    parent_ref INTEGER NOT NULL, resolved_depth INTEGER NOT NULL);
-- Declaration compatibility only. A generic ancestor need not be the immediate parent.
CREATE TABLE override_candidates(
    method_id INTEGER REFERENCES unresolved_overrides, candidate_method INTEGER,
    candidate_owner INTEGER NOT NULL, PRIMARY KEY(method_id,candidate_method));
CREATE INDEX candidate_owner_lookup ON override_candidates(candidate_owner);
CREATE TABLE provenance(metadata_sha256 TEXT, summary TEXT);
"""


def decode_entry(value, method_count):
    # EncodedMethodIndex uses the high three bits for usage and bit 0 as a tag.
    if value == 1:
        return 'empty', None, None
    index = (value & 0x1fffffff) >> 1
    if value & 1:
        if value >> 29 == 3 and index < method_count:
            return 'direct', index, None
        if value >> 29 == 6:
            return 'spec', None, index
    raise ValueError('Unsupported or invalid dispatch entry')


def signature(meta, params, key):
    """Return raw return and argument references, including unresolved types."""
    method = meta.methods[key]
    args = meta.span(params, method[4], method[10])
    return (method[2], *(p[2] for p in args))


def index_signature(db, meta, params, byval, key, counts):
    method = meta.methods[key]
    complete = True
    for pos, ref in enumerate(signature(meta, params, key), -1):
        # ParamDef RID zero is a repeated sentinel. Only the row ID is unique.
        pid = None if pos == -1 else method[4] + pos
        token = method[3] if pid is None else params[pid][1]
        if token >> 24 != 8 or ref < 0:
            raise ValueError('Invalid signature token or type reference')
        resolved = byval.get(ref)
        db.execute('INSERT INTO signature_types VALUES(?,?,?,?,?,?)',
                   (key, pos, pid, token, ref, resolved))
        role = 'returns' if pid is None else 'parameters'
        counts[role + ('_resolved' if resolved is not None else '_unresolved')] += 1
        complete &= resolved is not None
    if complete:
        counts['directly_resolved_signatures'] += 1


def index_defaults(db, meta, params, byval, counts):
    # A constant can use an enum's underlying storage type. Keep the evidence
    # separate from the declared type, and never copy the constant's value.
    defaults = {}
    for pid, ref, offset in meta.records(6, '<iii'):
        if (not 0 <= pid < len(params) or pid in defaults or ref < 0 or
                (offset != -1 and not 0 <= offset < meta.sections[8][1])):
            raise ValueError('Invalid parameter default')
        defaults[pid] = ref
        if db.execute('SELECT 1 FROM signature_types WHERE parameter_id=?', (pid,)).fetchone():
            db.execute('INSERT INTO parameter_defaults VALUES(?,?,?,?)',
                       (pid, ref, byval.get(ref), offset != -1))
            counts['parameter_defaults'] += 1
            counts['default_storage_resolved' if ref in byval else 'default_storage_unresolved'] += 1
    return defaults


def generic_pattern(left, right, byval, uses):
    # Require a one-to-one renaming across the entire signature. Even a match
    # cannot distinguish T from a constructed type such as List<T>.
    pairs = set(zip(left, right, strict=True))
    return (len(set(left)) == len(pairs) == len(set(right)) and
            all(ref not in byval and uses[ref] == 1
                for a, b in pairs if a != b for ref in (a, b)))


def compare_signatures(db, meta, params, byval, profiles, defaults, counts):
    # Differences can reflect generic substitution. Preserve the slot evidence.
    # Count each ref once per method, including methods outside the game image.
    uses = Counter(ref for key in range(len(meta.methods))
                   for ref in set(signature(meta, params, key)))
    known = sorted(byval)

    def matches_default(key, pos, raw, other):
        # Require the same byval group too. An enum default may otherwise
        # appear to match an unrelated integral parameter.
        end = bisect_right(known, raw)
        return (pos >= 0 and end > 0 and raw != other and known[end-1] == other
                and defaults.get(meta.methods[key][4] + pos) == other)

    edges = db.execute("""
        SELECT 'override', owner, base_method, method_id FROM override_edges
        UNION ALL
        SELECT 'interface', owner, declaration, target_method FROM implementations
        WHERE kind='direct'
    """)
    for kind, owner, declaration, target in edges:
        left = signature(meta, params, declaration)
        right = signature(meta, params, target)
        counts[kind + ('_raw_equal' if left == right else '_raw_different')] += 1
        if left == right:
            continue
        generic = (declaration in profiles and profiles[declaration] == profiles.get(target)
                   and generic_pattern(left, right, byval, uses))
        for pos, (a, b) in enumerate(zip(left, right, strict=True), -1):
            if a != b:
                if matches_default(declaration, pos, a, b) or matches_default(target, pos, b, a):
                    evidence = 'default_storage'
                elif generic:
                    evidence = 'generic_pattern'
                else:
                    evidence = 'unclassified'
                counts['difference_' + evidence] += 1
                db.execute('INSERT INTO signature_differences VALUES(?,?,?,?,?,?,?,?,?,?)',
                           (kind, owner, declaration, target, pos, a, b, byval.get(a), byval.get(b),
                            evidence))


def accessor_rows(meta, owner, typ, props, events, params, counts):
    for table, start, count, tag, roles, base in (
        (props, typ[11], typ[17], 0x17, ('get', 'set'), 1),
        (events, typ[10], typ[19], 0x14, ('add', 'remove', 'raise'), 2),
    ):
        for row in meta.span(table, start, count):
            if row[-1] >> 24 != tag:
                raise ValueError('Invalid member token')
            signatures = {}
            static = None
            for role, local in zip(roles, row[base:]):
                if local == -1:
                    continue
                if not 0 <= local < typ[16]:
                    raise ValueError('Accessor outside declaring type')
                key = typ[9] + local
                method = meta.methods[key]
                if method[1] != owner or (role in ('set', 'add', 'remove') and not method[10]):
                    raise ValueError('Invalid accessor method')
                if static is not None and static != (method[7] & 0x10):
                    raise ValueError('Accessor static flag mismatch')
                static = method[7] & 0x10
                signatures[role] = signature(meta, params, key)
                if role in ('add', 'remove') and signatures[role][1:] != (row[1],):
                    raise ValueError('Event handler type mismatch')
                yield owner, row[-1], role, key
            if 'get' in signatures and 'set' in signatures:
                result, *indices = signatures['get']
                if signatures['set'][1:] != (*indices, result):
                    raise ValueError('Property accessor signature mismatch')
                counts['paired_properties'] += 1
                if indices:
                    counts['paired_indexers'] += 1


def record_reference(db, meta, key):
    # Referenced methods can belong to a different assembly. Their tokens alone
    # are not unique, and they must not inflate the selected image's count.
    m = meta.methods[key]
    if not 0 <= m[1] < len(meta.types) or m[6] >> 24 != 6:
        raise ValueError('Invalid reference owner or token')
    owner = meta.types[m[1]]
    if not owner[9] <= key < owner[9] + owner[16]:
        raise ValueError('Reference outside owner span')
    db.execute('INSERT OR IGNORE INTO references_by_id VALUES(?,?,?,?,?)',
               (key, m[1], m[6], m[7], m[10]))


def index_generics(db, meta, byval, owners, counts):
    profiles = {}
    containers = meta.records(14, '<4i')
    parameters = meta.records(12, '<iihhHH')
    constraints = meta.records(13, '<i')
    for owner, is_method, cid in owners:
        if cid == -1:
            continue
        if not 0 <= cid < len(containers):
            raise ValueError('Generic container outside table')
        key, count, kind, start = containers[cid]
        if (key, kind) != (owner, is_method) or count <= 0:
            raise ValueError('Generic owner mismatch')
        db.execute('INSERT INTO generic_owners VALUES(?,?,?,?)', (cid, owner, kind, count))
        counts['generic_methods' if kind else 'generic_types'] += 1
        profile = []
        for pos, row in enumerate(meta.span(parameters, start, count)):
            container, _, first, size, ordinal, flags = row
            if container != cid or ordinal != pos or size < 0:
                raise ValueError('Invalid generic parameter')
            pid = start + pos
            db.execute('INSERT INTO generic_parameters VALUES(?,?,?,?)', (pid, cid, pos, flags))
            counts['generic_parameters'] += 1
            bounds = meta.span(constraints, first, size)
            profile.append((flags, tuple(bounds)))
            for order, (ref,) in enumerate(bounds):
                if ref < 0:
                    raise ValueError('Invalid constraint reference')
                db.execute('INSERT INTO generic_constraints VALUES(?,?,?,?)',
                           (pid, order, ref, byval.get(ref)))
                counts['constraints_resolved' if ref in byval else 'constraints_unresolved'] += 1
        if is_method:
            profiles[owner] = profile
    return profiles


def ancestors(meta, byval, owner):
    seen = {owner}
    ref = meta.types[owner][4]
    while ref != -1:
        if ref < 0:
            raise ValueError('Invalid parent reference')
        if ref not in byval:
            break
        parent = byval[ref]
        if parent in seen or meta.types[parent][7] & 0x20:
            raise ValueError('Cyclic or interface class parent')
        seen.add(parent)
        yield parent
        ref = meta.types[parent][4]


def index_override(db, meta, chain, key, method, entries, counts):
    # Interface entries can repeat targets. Match class declarations, including
    # abstract ones whose dispatch cell is empty, and stop at the nearest match.
    if method[7] & 0x100:
        return
    for depth, parent in enumerate(chain, 1):
        t = meta.types[parent]
        matches = [(k, r) for k, r in enumerate(meta.span(meta.methods, t[9], t[16]), t[9])
                   if r[9] == method[9]]
        if not matches:
            continue
        if len(matches) != 1:
            raise ValueError('Ambiguous base slot')
        base, r = matches[0]
        if (r[1] != parent or not r[7] & 0x40 or r[7] & 0x20 or
                r[10] != method[10] or meta.string(r[0]) != meta.string(method[0])):
            raise ValueError('Invalid override declaration')
        # Cross-check the effective slot on the immediate parent even when
        # the declaration came from farther up the chain.
        direct = meta.types[chain[0]]
        cells = meta.span(entries, direct[14], direct[21])
        expected = ('empty', None, None) if r[7] & 0x400 else ('direct', base, None)
        slot = method[9]
        if slot >= len(cells) or decode_entry(cells[slot][0], len(meta.methods)) != expected:
            raise ValueError('Parent dispatch mismatch')
        record_reference(db, meta, base)
        db.execute('INSERT INTO overrides VALUES(?,?,?)', (key, base, depth))
        counts['overrides'] += 1
        if r[7] & 0x400:
            counts['overrides_abstract_base'] += 1
        if depth > 1:
            counts['overrides_indirect'] += 1
        return
    boundary = chain[-1] if chain else method[1]
    db.execute('INSERT INTO unresolved_overrides VALUES(?,?,?,?)',
               (key, boundary, meta.types[boundary][4], len(chain)))
    counts['overrides_unresolved'] += 1


def index_override_candidates(db, meta, params, counts):
    # Use all images. Compare exact metadata signatures without substituting
    # generic arguments or treating a method specification as a method ID.
    def profile(key):
        row = meta.methods[key]
        return row[9], meta.string(row[0]), signature(meta, params, key)

    candidates = {}
    for owner, typ in enumerate(meta.types):
        # A sealed type or an interface cannot be a class ancestor.
        if typ[6] < 0 or typ[7] & 0x120:
            continue
        db.execute('INSERT INTO candidate_layouts VALUES(?,?)', (owner, typ[21]))
        for key, row in enumerate(meta.span(meta.methods, typ[9], typ[16]), typ[9]):
            if row[1] != owner:
                raise ValueError('Candidate method owner mismatch')
            if row[7] & 0x40 and not row[7] & 0x30 and row[5] == -1:
                candidates.setdefault(profile(key), []).append((key, owner))
    for key, boundary in db.execute(
            'SELECT method_id,boundary_owner FROM unresolved_overrides WHERE parent_ref>=0'):
        method = meta.methods[key]
        if method[5] != -1 or method[7] & 0x10:
            continue
        for target, owner in candidates.get(profile(key), ()):
            if owner in (method[1], boundary) or meta.types[owner][21] > meta.types[boundary][21]:
                continue
            db.execute('INSERT INTO override_candidates VALUES(?,?,?)', (key, target, owner))
            counts['override_candidate_pairs'] += 1


def populate(db, meta):
    image, = (r for r in meta.images if meta.string(r[0]) == GAME + '.dll')
    types = meta.span(meta.types, image[2], image[3])
    byval = {t[2]: i for i, t in enumerate(meta.types)}
    if len(byval) != len(meta.types):
        raise ValueError('Ambiguous type reference')
    props = meta.records(4, '<iiiII')
    params = meta.records(10, '<iIi')
    events = meta.records(3, '<6i')
    entries = meta.records(17, '<I')
    offsets = meta.records(18, '<ii')
    counts = Counter(types=len(types))
    generic_owners = []
    for owner, t in enumerate(types, image[2]):
        chain = list(ancestors(meta, byval, owner))
        parent = chain[0] if chain else None
        db.execute('INSERT INTO inheritance VALUES(?,?,?)', (owner, t[4], parent))
        counts['parents_resolved' if chain else
               'parents_absent' if t[4] == -1 else 'parents_unresolved'] += 1
        generic_owners.append((owner, 0, t[6]))
        slots = [decode_entry(v, len(meta.methods))
                 for v, in meta.span(entries, t[14], t[21])]
        for slot, (kind, target, spec) in enumerate(slots):
            if target is not None:
                record_reference(db, meta, target)
                method = meta.methods[target]
                if not method[7] & 0x40:
                    raise ValueError('Nonvirtual dispatch target')
                if method[7] & 0x400:
                    counts['direct_abstract'] += 1
            db.execute('INSERT INTO dispatch VALUES(?,?,?,?,?)', (owner, slot, kind, target, spec))
            counts[kind] += 1
        for key, m in enumerate(meta.span(meta.methods, t[9], t[16]), t[9]):
            if m[1] != owner or m[6] >> 24 != 6:
                raise ValueError('Invalid method owner or token')
            slot = None if m[9] == 0xffff else m[9]
            if bool(m[7] & 0x40) != (slot is not None):
                raise ValueError('Virtual flag/slot mismatch')
            if slot is not None and not t[7] & 0x20:
                expected = ('empty', None, None) if m[7] & 0x400 else ('direct', key, None)
                if slot >= len(slots) or slots[slot] != expected:
                    raise ValueError('Declared slot mismatch')
                counts['abstract_slots' if m[7] & 0x400 else 'verified_self_slots'] += 1
            db.execute('INSERT INTO methods VALUES(?,?,?,?,?,?,?)',
                       (key, owner, m[6], m[7], m[8], slot, m[10]))
            counts['methods'] += 1
            index_signature(db, meta, params, byval, key, counts)
            generic_owners.append((key, 1, m[5]))
            if slot is not None and not t[7] & 0x20:
                index_override(db, meta, chain, key, m, entries, counts)
        for row in accessor_rows(meta, owner, t, props, events, params, counts):
            db.execute('INSERT INTO accessors VALUES(?,?,?,?)', row)
            counts[row[2]] += 1
        for ref, offset in meta.span(offsets, t[15], t[23]):
            if ref < 0 or not 0 <= offset <= len(slots):
                raise ValueError('Invalid interface offset')
            interface = byval.get(ref)
            db.execute('INSERT INTO interfaces VALUES(?,?,?,?)', (owner, ref, interface, offset))
            if interface is None:
                counts['unresolved_interfaces'] += 1
                continue
            it = meta.types[interface]
            if not it[7] & 0x20:
                raise ValueError('Expected interface type')
            counts['resolved_interfaces'] += 1
            for pos, m in enumerate(meta.span(meta.methods, it[9], it[16])):
                if m[1] != interface or m[9] != pos or offset + pos >= len(slots):
                    raise ValueError('Invalid interface slot')
                record_reference(db, meta, it[9]+pos)
                target = slots[offset+pos][1]
                if target is not None and meta.methods[target][10] != m[10]:
                    raise ValueError('Interface parameter count mismatch')
                db.execute('INSERT INTO contracts VALUES(?,?,?)', (owner, it[9]+pos, offset+pos))
                counts['contracts_' + slots[offset+pos][0]] += 1
    profiles = index_generics(db, meta, byval, generic_owners, counts)
    index_override_candidates(db, meta, params, counts)
    defaults = index_defaults(db, meta, params, byval, counts)
    compare_signatures(db, meta, params, byval, profiles, defaults, counts)
    return dict(counts)


# Row IDs are specific to this metadata build. Source shapes are corroboration
# from YamlDotNet v6.0.0 only, never native type resolutions.
EVIDENCE_DIGEST = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'


def annotate_generics(db, digest):
    if digest != EVIDENCE_DIGEST:
        return

    def add(family, role, position, keys, shape=None):
        module = 'test_' + family + '_evidence'
        db.executemany('INSERT INTO generic_annotations VALUES(?,?,?,?,?,?)',
                       [(key, position, family, role, shape, module) for key in keys])

    add('manager_binding', 'changed_value', 1, [18538, 19955])
    add('database_dispatch', 'comparison', 0, [60271, 60275, 60276, 60277, 60278])
    add('database_dispatch', 'membership', 0, [60273])
    add('database_dispatch', 'record', 0, [60293, 60301, 60517, 60527])
    add('database_dispatch', 'records', 0, [60294, 60295, 60302])
    add('database_dispatch', 'query_result', -1, [60299, 60300, 60525])
    add('serializer', 'input', 0, [57162])
    add('serializer', 'result', -1, [57163, 65338])
    add('serializer', 'packer_factory', -1, [65174])
    add('serializer', 'unpacker_factory', -1, [65175])
    add('traversal', 'visitor', 1, [62166, 62890], 'IObjectGraphVisitor<TContext>')
    add('traversal', 'context', 2, [62166, 62890], 'TContext')
    add('traversal', 'result', -1, [62132, 62133, 62134, 62184], 'T')


def build(source=DATA, root=ROOT):
    manifest = json.loads((root / 'code.json').read_bytes())
    raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != manifest['dmm_metadata_sha256'] or manifest['assembly'] != GAME:
        raise ValueError('Metadata manifest mismatch')
    out = root / 'recovery'
    out.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=out) as tmp:
        path = Path(tmp) / 'dispatch.sqlite3'
        db = sqlite3.connect(path)
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.executescript(SCHEMA)
            counts = populate(db, Metadata31(raw))
            annotate_generics(db, digest)
            if any(counts[k] != manifest[k] for k in ('types', 'methods')):
                raise ValueError('Declaration count mismatch')
            db.execute('INSERT INTO provenance VALUES(?,?)', (digest, json.dumps(counts, sort_keys=True)))
            db.commit()
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('Dispatch index integrity check failed')
        finally:
            db.close()
        path.replace(out / path.name)
    return counts


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
