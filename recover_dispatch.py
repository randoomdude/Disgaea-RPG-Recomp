"""Index v31 method declarations, accessors and virtual dispatch. Run after unity_code.py.

All IDs are zero-based metadata row indexes. Only declaration tokens are
assembly-relative. The index contains no method bodies or native addresses.
"""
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
CREATE VIEW implementations AS
    SELECT c.owner, c.declaration, c.slot, d.kind, d.target_method, d.method_spec
    FROM contracts c JOIN dispatch d USING(owner, slot);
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


def accessor_rows(meta, owner, typ, props, events):
    for table, start, count, tag, roles, base in (
        (props, typ[11], typ[17], 0x17, ('get', 'set'), 1),
        (events, typ[10], typ[19], 0x14, ('add', 'remove', 'raise'), 2),
    ):
        for row in meta.span(table, start, count):
            if row[-1] >> 24 != tag:
                raise ValueError('Invalid member token')
            for role, local in zip(roles, row[base:]):
                if local == -1:
                    continue
                if not 0 <= local < typ[16]:
                    raise ValueError('Accessor outside declaring type')
                key = typ[9] + local
                method = meta.methods[key]
                if method[1] != owner or (role in ('set', 'add', 'remove') and not method[10]):
                    raise ValueError('Invalid accessor method')
                yield owner, row[-1], role, key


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


def populate(db, meta):
    image, = (r for r in meta.images if meta.string(r[0]) == GAME + '.dll')
    types = meta.span(meta.types, image[2], image[3])
    byval = {t[2]: i for i, t in enumerate(meta.types)}
    if len(byval) != len(meta.types):
        raise ValueError('Ambiguous type reference')
    props = meta.records(4, '<iiiII')
    events = meta.records(3, '<6i')
    entries = meta.records(17, '<I')
    offsets = meta.records(18, '<ii')
    counts = Counter(types=len(types))
    for owner, t in enumerate(types, image[2]):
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
        for row in accessor_rows(meta, owner, t, props, events):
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
    return dict(counts)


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
