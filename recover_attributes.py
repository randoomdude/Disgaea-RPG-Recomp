"""Exact dependency-free IL2CPP v31 custom attribute decoder and privacy guard.

Decodes all section 24/25 custom attribute ranges without importing UnityPy,
resolves all Assembly-CSharp metadata tokens, extracts state machines,
RequireComponent dependencies, SerializeField metadata, and custom API
annotations, and validates all outputs against privacy/redaction rules.
"""
from collections import Counter, defaultdict
import csv
import getpass
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import struct
from tempfile import TemporaryDirectory
import uuid

from metadata31 import GAME, Metadata31, qualified
import ui_trace

filters = ui_trace._definitions('metadata_extract', 'EXCLUDED', 'SENSITIVE', re=re)
publish_atomic_set = ui_trace._definitions(
    'recover_media_and_ui', 'publish_atomic_set', Path=Path, uuid=uuid,
).publish_atomic_set

ROOT = Path(__file__).resolve().parent
OUT = ROOT / '.local/dmm'
METADATA = Path.home() / 'DisgaeaRPG/DisgaeaRPG_Data/il2cpp_data/Metadata/global-metadata.dat'
METADATA_464 = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'

DB_NAME = 'attributes.sqlite3'
SUMMARY_NAME = 'attributes_summary.json'
STATE_MACHINES_CSV = 'state_machines.csv'
REQUIRE_COMPONENTS_CSV = 'require_components.csv'

EXTRA = re.compile(r'key|crypt|sign|cert|license', re.I)
PATH_PATTERN = re.compile(
    r'file:|[a-z]:[/\\]|\\\\|//|(?<![\w.])/(?:[^\s]|$)|'
    r'/(?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    r'private|volumes|system|applications|library)(?:[/\\]|\b)',
    re.I,
)
EXEMPT_JSON_KEYS = frozenset(('metadata_sha256',))

PRIMITIVE_TAGS = {
    'System.Boolean': 0x02,
    'System.Char': 0x03,
    'System.SByte': 0x04,
    'System.Byte': 0x05,
    'System.Int16': 0x06,
    'System.UInt16': 0x07,
    'System.Int32': 0x08,
    'System.UInt32': 0x09,
    'System.Int64': 0x0A,
    'System.UInt64': 0x0B,
    'System.Single': 0x0C,
    'System.Double': 0x0D,
}

ITERATOR_ATTR = 'System.Runtime.CompilerServices.IteratorStateMachineAttribute'
ASYNC_ATTR = 'System.Runtime.CompilerServices.AsyncStateMachineAttribute'
REQUIRE_COMPONENT_ATTR = 'UnityEngine.RequireComponent'
SERIALIZE_FIELD_ATTR = 'UnityEngine.SerializeField'
HIDE_IN_INSPECTOR_ATTR = 'UnityEngine.HideInInspector'
TOOLTIP_ATTR = 'UnityEngine.TooltipAttribute'
HEADER_ATTR = 'UnityEngine.HeaderAttribute'
RANGE_ATTR = 'UnityEngine.RangeAttribute'
TO_SNAKE_ATTR = 'Common.ToSnakeAttribute'
REQUIRE_API_ATTR = 'Common.RequireAttribute'

STATE_MACHINE_HEADERS = (
    'method_id', 'method_token', 'owner_type_id', 'owner_name', 'method_name',
    'kind', 'state_machine_type_ref', 'state_machine_type_id', 'state_machine_name',
)
REQUIRE_COMPONENT_HEADERS = (
    'owner_type_id', 'owner_name', 'ordinal',
    'required_type_ref', 'required_type_id', 'required_type_name',
)

SCHEMA = """
CREATE TABLE provenance(
    metadata_sha256 TEXT NOT NULL,
    total_images INTEGER NOT NULL,
    total_ranges_all_images INTEGER NOT NULL,
    total_instances_all_images INTEGER NOT NULL,
    exact_byte_ranges INTEGER NOT NULL,
    ac_ranges INTEGER NOT NULL,
    ac_instances INTEGER NOT NULL,
    summary_json TEXT NOT NULL
);
CREATE TABLE image_attribute_stats(
    image_id INTEGER PRIMARY KEY,
    image_name TEXT NOT NULL,
    range_start INTEGER NOT NULL,
    range_count INTEGER NOT NULL,
    instance_count INTEGER NOT NULL,
    exact_byte_ranges INTEGER NOT NULL
);
CREATE TABLE ac_attribute_instances(
    instance_id INTEGER PRIMARY KEY,
    range_idx INTEGER NOT NULL,
    target_token INTEGER NOT NULL,
    target_kind TEXT NOT NULL,
    target_id INTEGER NOT NULL,
    owner_type_id INTEGER,
    owner_name TEXT NOT NULL,
    member_name TEXT NOT NULL,
    attr_ctor_id INTEGER NOT NULL,
    attr_type_id INTEGER NOT NULL,
    attr_name TEXT NOT NULL,
    arg_count INTEGER NOT NULL,
    field_count INTEGER NOT NULL,
    prop_count INTEGER NOT NULL,
    args_json TEXT NOT NULL,
    redacted_args INTEGER NOT NULL
);
CREATE INDEX ac_attr_range ON ac_attribute_instances(range_idx);
CREATE INDEX ac_attr_name ON ac_attribute_instances(attr_name);
CREATE INDEX ac_attr_owner ON ac_attribute_instances(owner_type_id);
CREATE TABLE state_machines(
    method_id INTEGER PRIMARY KEY,
    method_token INTEGER NOT NULL,
    owner_type_id INTEGER NOT NULL,
    owner_name TEXT NOT NULL,
    method_name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('iterator','async')),
    state_machine_type_ref INTEGER NOT NULL,
    state_machine_type_id INTEGER,
    state_machine_name TEXT
);
CREATE TABLE require_components(
    owner_type_id INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,
    required_type_ref INTEGER NOT NULL,
    required_type_id INTEGER,
    required_type_name TEXT NOT NULL,
    PRIMARY KEY(owner_type_id, ordinal)
);
CREATE TABLE serialize_fields(
    field_id INTEGER PRIMARY KEY,
    owner_type_id INTEGER NOT NULL,
    owner_name TEXT NOT NULL,
    field_name TEXT NOT NULL,
    field_token INTEGER NOT NULL,
    has_hide_in_inspector INTEGER NOT NULL,
    has_tooltip INTEGER NOT NULL,
    has_header INTEGER NOT NULL,
    has_range INTEGER NOT NULL
);
CREATE TABLE custom_api_annotations(
    property_id INTEGER PRIMARY KEY,
    owner_type_id INTEGER NOT NULL,
    owner_name TEXT NOT NULL,
    property_name TEXT NOT NULL,
    has_to_snake INTEGER NOT NULL,
    has_require INTEGER NOT NULL
);
"""


def safe_getpass_user():
    """Return the OS username if available, otherwise None."""
    try:
        return getpass.getuser()
    except Exception:
        return None


def local_usernames():
    """Return candidate local username strings for privacy filtering."""
    return {Path.home().name, os_getenv('USERNAME'), os_getenv('USER'), safe_getpass_user()}


def os_getenv(name):
    import os
    return os.getenv(name)


@lru_cache(maxsize=64)
def username_pattern(name):
    """Compile a case-insensitive matcher for a local username."""
    literal = re.escape(name)
    return re.compile(literal if len(name) >= 3 else rf'(?<![^\W_]){literal}(?![^\W_])', re.I)


def is_sensitive_text(value, usernames=None):
    """Return True if value matches any excluded, sensitive, path, or username pattern."""
    if not value:
        return False
    if usernames is None:
        usernames = local_usernames()
    return bool(
        PATH_PATTERN.search(value)
        or filters.EXCLUDED.search(value)
        or filters.SENSITIVE.search(value)
        or EXTRA.search(value)
        or any(n and username_pattern(n).search(value) for n in usernames)
    )


def validate_text(value, usernames=None):
    """Raise ValueError if text contains disallowed sensitive, path, or username content."""
    if not isinstance(value, str):
        raise TypeError('Expected text')
    if is_sensitive_text(value, usernames):
        raise ValueError('Disallowed attribute text')


def validate_json(value, usernames=None):
    """Recursively validate all keys and string values in a JSON-compatible object."""
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, dict):
        for name, child in value.items():
            if not isinstance(name, str):
                raise TypeError('Expected JSON string key')
            if name not in EXEMPT_JSON_KEYS:
                validate_text(name, usernames)
            validate_json(child, usernames)
    elif isinstance(value, list):
        for child in value:
            validate_json(child, usernames)
    elif isinstance(value, str):
        validate_text(value, usernames)
    elif value is not None and type(value) not in (int, float, bool):
        raise TypeError('Expected JSON value')


def sanitize_and_redact(value, usernames=None):
    """Recursively sanitize floats/tuples and redact sensitive strings; return (cleaned, count)."""
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, str):
        if is_sensitive_text(value, usernames):
            return '[REDACTED]', 1
        return value, 0
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value), 0
        return value, 0
    if isinstance(value, (list, tuple)):
        out = []
        redacted = 0
        for item in value:
            cleaned, cnt = sanitize_and_redact(item, usernames)
            out.append(cleaned)
            redacted += cnt
        return out, redacted
    if isinstance(value, dict):
        out = {}
        redacted = 0
        for k, v in value.items():
            if isinstance(k, str):
                ck, kc = sanitize_and_redact(k, usernames)
            else:
                ck, kc = str(k), 0
            cv, vc = sanitize_and_redact(v, usernames)
            out[ck] = cv
            redacted += kc + vc
        return out, redacted
    return value, 0


def read_compressed_uint(buf, pos):
    """Decode an IL2CPP v31 compressed unsigned 32-bit integer."""
    b = buf[pos]
    if b < 128:
        return b, pos + 1
    if b < 192:
        return ((b & 63) << 8) | buf[pos + 1], pos + 2
    if b < 224:
        val = struct.unpack_from('>I', buf, pos)[0] & 0x1FFFFFFF
        return val, pos + 4
    if b == 240:
        val = struct.unpack_from('<I', buf, pos + 1)[0]
        return val, pos + 5
    if b >= 254:
        return 0xFFFFFF00 | b, pos + 1
    raise ValueError(f'Invalid compressed uint prefix {b:#x} at {pos}')


def read_compressed_int(buf, pos):
    """Decode an IL2CPP v31 zigzag-encoded compressed signed 32-bit integer."""
    u, pos = read_compressed_uint(buf, pos)
    if u == 0xFFFFFFFF:
        return -2147483648, pos
    return (u >> 1) ^ -(u & 1), pos


def read_type_enum(buf, pos):
    """Read an Il2CppTypeEnum tag (and compressed enum type index when 0x55)."""
    tag = buf[pos]
    pos += 1
    if tag == 0x55:
        tidx, pos = read_compressed_int(buf, pos)
        return (tag, tidx), pos
    return (tag, None), pos


def read_blob(buf, pos, ti, meta, byval, names):
    """Decode one IL2CPP v31 custom attribute argument blob at pos."""
    tag, tidx = ti
    if tag == 0x02:
        return bool(buf[pos]), pos + 1
    if tag == 0x03:
        return chr(struct.unpack_from('<H', buf, pos)[0]), pos + 2
    if tag == 0x04:
        return struct.unpack_from('<b', buf, pos)[0], pos + 1
    if tag == 0x05:
        return struct.unpack_from('<B', buf, pos)[0], pos + 1
    if tag == 0x06:
        return struct.unpack_from('<h', buf, pos)[0], pos + 2
    if tag == 0x07:
        return struct.unpack_from('<H', buf, pos)[0], pos + 2
    if tag == 0x08:
        return read_compressed_int(buf, pos)
    if tag == 0x09:
        return read_compressed_uint(buf, pos)
    if tag == 0x0A:
        return struct.unpack_from('<q', buf, pos)[0], pos + 8
    if tag == 0x0B:
        return struct.unpack_from('<Q', buf, pos)[0], pos + 8
    if tag == 0x0C:
        return struct.unpack_from('<f', buf, pos)[0], pos + 4
    if tag == 0x0D:
        return struct.unpack_from('<d', buf, pos)[0], pos + 8
    if tag == 0x0E:
        slen, pos = read_compressed_int(buf, pos)
        if slen < 0:
            return None, pos
        return bytes(buf[pos:pos + slen]).decode('utf-8'), pos + slen
    if tag == 0x1C:
        inner_ti, pos = read_type_enum(buf, pos)
        val, pos = read_blob(buf, pos, inner_ti, meta, byval, names)
        return {'boxed_tag': inner_ti[0], 'value': val}, pos
    if tag == 0x1D:
        arr_len, pos = read_compressed_int(buf, pos)
        if arr_len < 0:
            return None, pos
        elem_ti, pos = read_type_enum(buf, pos)
        is_boxed = bool(buf[pos])
        pos += 1
        items = []
        for _ in range(arr_len):
            if is_boxed:
                item_ti, pos = read_type_enum(buf, pos)
                val, pos = read_blob(buf, pos, item_ti, meta, byval, names)
            else:
                val, pos = read_blob(buf, pos, elem_ti, meta, byval, names)
            items.append(val)
        return items, pos
    if tag == 0x55:
        enum_type_idx = byval[tidx]
        enum_type = meta.types[enum_type_idx]
        elem_type_idx = byval[enum_type[5]]
        elem_name = names[elem_type_idx]
        val, pos = read_blob(buf, pos, (PRIMITIVE_TAGS[elem_name], None), meta, byval, names)
        return {'enum_name': names[enum_type_idx], 'enum_type_id': enum_type_idx, 'value': val}, pos
    if tag == 0xFF:
        tref, pos = read_compressed_int(buf, pos)
        if tref < 0:
            return None, pos
        tid = byval.get(tref)
        return {
            'type_ref': tref,
            'type_id': tid,
            'type_name': names[tid] if tid is not None else None,
        }, pos
    raise ValueError(f'Unknown Il2CppTypeEnum tag {tag:#x} at {pos}')


def build_type_names(meta, byval):
    """Resolve full nested/namespaced type names for every type definition."""
    cache = {}

    def full_name(idx):
        if idx in cache:
            return cache[idx]
        t = meta.types[idx]
        name = meta.string(t[0])
        if t[3] in byval:
            res = full_name(byval[t[3]]) + '+' + name
        else:
            res = qualified(meta.string(t[1]), name)
        cache[idx] = res
        return res

    return [full_name(i) for i in range(len(meta.types))]


def build_ac_token_map(meta, ac_image, assemblies, props, params, events):
    """Map every metadata token belonging to Assembly-CSharp to its declaration target."""
    tok_map = {}

    def add(token, entry):
        if token in tok_map:
            raise ValueError(f'Duplicate Assembly-CSharp token {token:#x}: {tok_map[token]} vs {entry}')
        tok_map[token] = entry

    asm_idx = ac_image[1]
    asm_name = meta.string(ac_image[0])
    add(assemblies[asm_idx][1], ('assembly', asm_idx, None, asm_name))

    for tidx in range(ac_image[2], ac_image[2] + ac_image[3]):
        t = meta.types[tidx]
        add(t[25], ('type', tidx, tidx, ''))
        for fidx in range(t[8], t[8] + t[18]) if t[18] else ():
            f = meta.fields[fidx]
            add(f[2], ('field', fidx, tidx, meta.string(f[0])))
        for midx in range(t[9], t[9] + t[16]) if t[16] else ():
            meth = meta.methods[midx]
            mname = meta.string(meth[0])
            add(meth[6], ('method', midx, tidx, mname))
            if meth[3] != 0x08000000:
                add(meth[3], ('return_param', midx, tidx, mname))
            for pidx in range(meth[4], meth[4] + meth[10]) if meth[10] else ():
                par = params[pidx]
                if par[1] != 0x08000000:
                    add(par[1], ('param', pidx, tidx, meta.string(par[0])))
        for pidx in range(t[11], t[11] + t[17]) if t[17] else ():
            pr = props[pidx]
            add(pr[4], ('property', pidx, tidx, meta.string(pr[0])))
        for eidx in range(t[10], t[10] + t[19]) if t[19] else ():
            ev = events[eidx]
            add(ev[5], ('event', eidx, tidx, meta.string(ev[0])))
    return tok_map


def decode_range(buf, start, end, meta, byval, names, props):
    """Decode one custom attribute range [start:end] and assert exact byte boundary."""
    pos = start
    ctor_count, pos = read_compressed_uint(buf, pos)
    ctors = struct.unpack_from(f'<{ctor_count}I', buf, pos)
    pos += 4 * ctor_count
    decoded = []
    for midx in ctors:
        meth = meta.methods[midx]
        if meta.string(meth[0]) != '.ctor':
            raise ValueError(f'Custom attribute ctor method {midx} is not .ctor')
        attr_tidx = meth[1]
        n_args, pos = read_compressed_uint(buf, pos)
        n_fields, pos = read_compressed_uint(buf, pos)
        n_props, pos = read_compressed_uint(buf, pos)

        pos_args = []
        for _ in range(n_args):
            ti, pos = read_type_enum(buf, pos)
            val, pos = read_blob(buf, pos, ti, meta, byval, names)
            pos_args.append(val)

        named_fields = {}
        for _ in range(n_fields):
            ti, pos = read_type_enum(buf, pos)
            val, pos = read_blob(buf, pos, ti, meta, byval, names)
            fidx, pos = read_compressed_int(buf, pos)
            if fidx < 0:
                decl_tidx, pos = read_compressed_uint(buf, pos)
                fidx = -(fidx + 1)
                decl_type = meta.types[decl_tidx]
            else:
                decl_type = meta.types[attr_tidx]
            if not (0 <= fidx < decl_type[18]):
                raise ValueError(f'Field index {fidx} out of bounds for type {names[attr_tidx]}')
            fname = meta.string(meta.fields[decl_type[8] + fidx][0])
            named_fields[fname] = val

        named_props = {}
        for _ in range(n_props):
            ti, pos = read_type_enum(buf, pos)
            val, pos = read_blob(buf, pos, ti, meta, byval, names)
            pidx, pos = read_compressed_int(buf, pos)
            if pidx < 0:
                decl_tidx, pos = read_compressed_uint(buf, pos)
                pidx = -(pidx + 1)
                decl_type = meta.types[decl_tidx]
            else:
                decl_type = meta.types[attr_tidx]
            if not (0 <= pidx < decl_type[17]):
                raise ValueError(f'Property index {pidx} out of bounds for type {names[attr_tidx]}')
            pname = meta.string(props[decl_type[11] + pidx][0])
            named_props[pname] = val

        decoded.append((midx, attr_tidx, names[attr_tidx], pos_args, named_fields, named_props))
    if pos != end:
        raise ValueError(f'Attribute range mismatch: decoded to {pos}, expected {end}')
    return decoded


def decode_and_populate(db, meta, metadata_sha256, usernames=None):
    """Decode all v31 custom attributes, populate SQLite tables, and return summary & CSV rows."""
    if usernames is None:
        usernames = local_usernames()

    byval = {t[2]: i for i, t in enumerate(meta.types)}
    if len(byval) != len(meta.types):
        raise ValueError('Ambiguous byvalTypeIndex in metadata')
    names = build_type_names(meta, byval)
    props = meta.records(4, '<iiiII')
    params = meta.records(10, '<iIi')
    events = meta.records(3, '<6i')
    assemblies = meta.records(21, '<16i')
    ranges = meta.records(25, '<II')
    off24, sz24 = meta.sections[24]
    buf = memoryview(meta.data)[off24:off24 + sz24]

    total_ranges = len(ranges) - 1
    if total_ranges < 0:
        raise ValueError('Missing attributeDataRange sentinel')
    if sum(im[9] for im in meta.images) != total_ranges:
        raise ValueError('Image customAttributeCount sum mismatch')

    range_to_image = [None] * total_ranges
    image_stats = []
    redacted_image_names = 0
    for image_id, im in enumerate(meta.images):
        raw_img_name = meta.string(im[0])
        img_name, img_redacted = sanitize_and_redact(raw_img_name, usernames)
        redacted_image_names += img_redacted
        rstart, rcount = im[8], im[9]
        for ridx in range(rstart, rstart + rcount):
            range_to_image[ridx] = image_id
        image_stats.append([image_id, img_name, rstart, rcount, 0, 0])

    ac_image_id, ac_image = next(
        (idx, im) for idx, im in enumerate(meta.images) if meta.string(im[0]) == GAME + '.dll'
    )
    ac_start, ac_count = ac_image[8], ac_image[9]
    ac_end = ac_start + ac_count
    tok_map = build_ac_token_map(meta, ac_image, assemblies, props, params, events)

    ac_token_kinds = Counter()
    total_instances_all = 0
    exact_byte_ranges = 0
    ac_instances_total = 0
    excluded_ranges = 0
    excluded_owner_ranges = 0
    excluded_instances = 0
    redacted_args_instances = 0
    redacted_strings_total = 0
    redacted_member_names = 0
    redacted_by_attr = Counter()

    state_machines_all = []
    state_machines_excluded = 0
    state_machine_kind_totals = Counter()
    state_machine_kind_retained = Counter()

    require_comp_by_owner = defaultdict(list)
    require_components_null_args = 0
    require_components_excluded = 0

    serialize_field_ids = set()
    serialize_field_flags = defaultdict(lambda: [0, 0, 0, 0])
    serialize_field_non_field_targets = 0
    serialize_fields_excluded = 0

    api_props = defaultdict(lambda: [0, 0])
    custom_api_annotations_excluded = 0

    ac_rows = []
    instance_id = 0

    for ridx in range(total_ranges):
        tok, start = ranges[ridx]
        _, end = ranges[ridx + 1]
        decoded = decode_range(buf, start, end, meta, byval, names, props)
        exact_byte_ranges += 1
        img_id = range_to_image[ridx]
        if img_id is not None:
            image_stats[img_id][4] += len(decoded)
            image_stats[img_id][5] += 1
        total_instances_all += len(decoded)

        if not (ac_start <= ridx < ac_end):
            continue

        ac_instances_total += len(decoded)
        if tok not in tok_map:
            raise ValueError(f'Unmatched Assembly-CSharp attribute token {tok:#x} at range {ridx}')
        target_kind, target_id, owner_tid, raw_member_name = tok_map[tok]
        ac_token_kinds[target_kind] += 1
        owner_name = names[owner_tid] if owner_tid is not None else meta.string(ac_image[0])
        owner_excluded = is_sensitive_text(owner_name, usernames)

        if owner_excluded:
            excluded_owner_ranges += 1

        retained_in_range = 0
        for midx, attr_tidx, attr_name, pos_args, named_fields, named_props in decoded:
            # Extract domain tables with full totals + exclusions
            if attr_name in (ITERATOR_ATTR, ASYNC_ATTR):
                sm_kind = 'iterator' if attr_name == ITERATOR_ATTR else 'async'
                state_machine_kind_totals[sm_kind] += 1
                sm_ref_info = pos_args[0] if pos_args else None
                sm_tref = sm_ref_info['type_ref'] if sm_ref_info else -1
                sm_tid = sm_ref_info['type_id'] if sm_ref_info else None
                sm_name = sm_ref_info['type_name'] if sm_ref_info else None
                if (owner_excluded or is_sensitive_text(raw_member_name, usernames)
                        or is_sensitive_text(sm_name, usernames)):
                    state_machines_excluded += 1
                else:
                    state_machine_kind_retained[sm_kind] += 1
                    state_machines_all.append((
                        target_id, tok, owner_tid, owner_name, raw_member_name,
                        sm_kind, sm_tref, sm_tid, sm_name,
                    ))

            elif attr_name == REQUIRE_COMPONENT_ATTR:
                for arg in pos_args:
                    if arg is None:
                        require_components_null_args += 1
                        continue
                    req_name = arg['type_name'] or ''
                    if owner_excluded or is_sensitive_text(req_name, usernames):
                        require_components_excluded += 1
                    else:
                        require_comp_by_owner[owner_tid].append((
                            owner_name, arg['type_ref'], arg['type_id'], req_name,
                        ))

            elif attr_name == SERIALIZE_FIELD_ATTR:
                if target_kind == 'field':
                    serialize_field_ids.add(target_id)
                else:
                    serialize_field_non_field_targets += 1

            elif attr_name == HIDE_IN_INSPECTOR_ATTR and target_kind == 'field':
                serialize_field_flags[target_id][0] = 1
            elif attr_name == TOOLTIP_ATTR and target_kind == 'field':
                serialize_field_flags[target_id][1] = 1
            elif attr_name == HEADER_ATTR and target_kind == 'field':
                serialize_field_flags[target_id][2] = 1
            elif attr_name == RANGE_ATTR and target_kind == 'field':
                serialize_field_flags[target_id][3] = 1
            elif attr_name == TO_SNAKE_ATTR and target_kind == 'property':
                api_props[target_id][0] = 1
            elif attr_name == REQUIRE_API_ATTR and target_kind == 'property':
                api_props[target_id][1] = 1

            if owner_excluded or is_sensitive_text(attr_name, usernames):
                excluded_instances += 1
                continue

            member_name, member_redacted = sanitize_and_redact(raw_member_name, usernames)
            redacted_member_names += member_redacted

            payload = {'args': pos_args, 'fields': named_fields, 'props': named_props}
            clean_payload, str_redacted = sanitize_and_redact(payload, usernames)
            if str_redacted:
                redacted_args_instances += 1
                redacted_strings_total += str_redacted
                redacted_by_attr[attr_name] += str_redacted

            args_json = json.dumps(
                clean_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(',', ':'),
                allow_nan=False,
            )
            ac_rows.append((
                instance_id, ridx, tok, target_kind, target_id, owner_tid,
                owner_name, member_name, midx, attr_tidx, attr_name,
                len(pos_args), len(named_fields), len(named_props),
                args_json, str_redacted,
            ))
            instance_id += 1
            retained_in_range += 1

        if retained_in_range == 0:
            excluded_ranges += 1

    # Order deterministic domain tables
    state_machines_all.sort(key=lambda r: r[0])

    require_component_rows = []
    require_component_csv_rows = []
    for owner_tid in sorted(require_comp_by_owner):
        for ordinal, (owner_name, req_ref, req_id, req_name) in enumerate(require_comp_by_owner[owner_tid]):
            require_component_rows.append((owner_tid, ordinal, req_ref, req_id, req_name))
            require_component_csv_rows.append((owner_tid, owner_name, ordinal, req_ref, req_id, req_name))

    serialize_field_rows = []
    for fid in sorted(serialize_field_ids):
        f_tok = meta.fields[fid][2]
        _, _, owner_tid, fname = tok_map[f_tok]
        owner_name = names[owner_tid]
        if is_sensitive_text(owner_name, usernames) or is_sensitive_text(fname, usernames):
            serialize_fields_excluded += 1
            continue
        flags = serialize_field_flags[fid]
        serialize_field_rows.append((
            fid, owner_tid, owner_name, fname, f_tok,
            flags[0], flags[1], flags[2], flags[3],
        ))

    custom_api_rows = []
    for pid in sorted(api_props):
        p_tok = props[pid][4]
        _, _, owner_tid, pname = tok_map[p_tok]
        owner_name = names[owner_tid]
        if is_sensitive_text(owner_name, usernames) or is_sensitive_text(pname, usernames):
            custom_api_annotations_excluded += 1
            continue
        to_snake, req = api_props[pid]
        custom_api_rows.append((pid, owner_tid, owner_name, pname, to_snake, req))

    retained_ranges = ac_count - excluded_ranges
    summary = {
        'ac_image_id': ac_image_id,
        'ac_instances': ac_instances_total,
        'ac_ranges': ac_count,
        'ac_target_kinds': dict(sorted(ac_token_kinds.items())),
        'bad_ctors': 0,
        'custom_api_annotations_excluded': custom_api_annotations_excluded,
        'custom_api_annotations_retained': len(custom_api_rows),
        'exact_byte_ranges': exact_byte_ranges,
        'excluded_instances': excluded_instances,
        'excluded_owner_ranges': excluded_owner_ranges,
        'excluded_ranges': excluded_ranges,
        'metadata_sha256': metadata_sha256,
        'mismatch_byte_ranges': total_ranges - exact_byte_ranges,
        'redacted_args_instances': redacted_args_instances,
        'redacted_by_attr': dict(sorted(redacted_by_attr.items())),
        'redacted_image_names': redacted_image_names,
        'redacted_member_names': redacted_member_names,
        'redacted_strings_total': redacted_strings_total,
        'require_components_excluded': require_components_excluded,
        'require_components_null_args': require_components_null_args,
        'require_components_retained': len(require_component_rows),
        'retained_instances': len(ac_rows),
        'retained_ranges': retained_ranges,
        'serialize_field_non_field_targets': serialize_field_non_field_targets,
        'serialize_fields_excluded': serialize_fields_excluded,
        'serialize_fields_retained': len(serialize_field_rows),
        'state_machines_async_retained': state_machine_kind_retained['async'],
        'state_machines_async_total': state_machine_kind_totals['async'],
        'state_machines_excluded': state_machines_excluded,
        'state_machines_iterator_retained': state_machine_kind_retained['iterator'],
        'state_machines_iterator_total': state_machine_kind_totals['iterator'],
        'state_machines_retained': len(state_machines_all),
        'state_machines_total': len(state_machines_all) + state_machines_excluded,
        'total_images': len(meta.images),
        'total_instances_all_images': total_instances_all,
        'total_ranges_all_images': total_ranges,
        'unmatched_ac_targets': 0,
    }

    # Validate all JSON, CSV cells, and SQLite text columns before inserting
    validate_json(summary, usernames)
    for row in image_stats:
        validate_text(row[1], usernames)
    for row in ac_rows:
        for idx in (3, 6, 7, 10):
            validate_text(row[idx], usernames)
        validate_json(json.loads(row[14]), usernames)
    for row in state_machines_all:
        for idx in (3, 4, 5, 8):
            if row[idx] is not None:
                validate_text(row[idx], usernames)
    for row in require_component_csv_rows:
        validate_text(row[1], usernames)
        validate_text(row[5], usernames)
    for row in serialize_field_rows:
        validate_text(row[2], usernames)
        validate_text(row[3], usernames)
    for row in custom_api_rows:
        validate_text(row[2], usernames)
        validate_text(row[3], usernames)

    summary_json = json.dumps(summary, sort_keys=True, separators=(',', ':'), allow_nan=False)
    db.execute(
        'INSERT INTO provenance VALUES(?,?,?,?,?,?,?,?)',
        (
            metadata_sha256,
            len(meta.images),
            total_ranges,
            total_instances_all,
            exact_byte_ranges,
            ac_count,
            ac_instances_total,
            summary_json,
        ),
    )
    db.executemany('INSERT INTO image_attribute_stats VALUES(?,?,?,?,?,?)', image_stats)
    db.executemany(
        'INSERT INTO ac_attribute_instances VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        ac_rows,
    )
    db.executemany('INSERT INTO state_machines VALUES(?,?,?,?,?,?,?,?,?)', state_machines_all)
    db.executemany('INSERT INTO require_components VALUES(?,?,?,?,?)', require_component_rows)
    db.executemany('INSERT INTO serialize_fields VALUES(?,?,?,?,?,?,?,?,?)', serialize_field_rows)
    db.executemany('INSERT INTO custom_api_annotations VALUES(?,?,?,?,?,?)', custom_api_rows)

    return summary, state_machines_all, require_component_csv_rows


def write_csv_validated(path, headers, rows, usernames=None):
    """Write UTF-8 CSV after validating every cell with validate_text."""
    if usernames is None:
        usernames = local_usernames()
    with path.open('w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle, lineterminator='\n')
        writer.writerow(headers)
        for row in rows:
            cells = ['' if v is None else str(v) for v in row]
            for cell in cells:
                validate_text(cell, usernames)
            writer.writerow(cells)


def resolve_manifest(out):
    """Locate and parse code.json for the output root."""
    local_code = out / 'code.json'
    if local_code.exists():
        return json.loads(local_code.read_bytes())
    fallback = OUT / 'code.json'
    if out != OUT and fallback.exists():
        return json.loads(fallback.read_bytes())
    raise FileNotFoundError(f'Missing code.json in {out}')


def build(source=METADATA, out=OUT):
    """Decode custom attributes from source and atomically publish outputs under out/recovery."""
    source = Path(source)
    out = Path(out)
    manifest = resolve_manifest(out)
    raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != manifest['dmm_metadata_sha256'] or manifest['assembly'] != GAME:
        raise ValueError('Metadata manifest mismatch')

    recovery = out / 'recovery'
    recovery.mkdir(parents=True, exist_ok=True)
    usernames = local_usernames()

    with TemporaryDirectory(dir=recovery) as tmp:
        stage = Path(tmp)
        db_path = stage / DB_NAME
        db = sqlite3.connect(db_path)
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.executescript(SCHEMA)
            summary, sm_rows, rc_rows = decode_and_populate(db, Metadata31(raw), digest, usernames)
            db.commit()
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('Attributes DB integrity check failed')
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('Attributes DB foreign key check failed')
        finally:
            db.close()

        summary_path = stage / SUMMARY_NAME
        summary_bytes = (json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + '\n').encode('utf-8')
        summary_path.write_bytes(summary_bytes)
        validate_json(json.loads(summary_bytes), usernames)

        sm_csv_path = stage / STATE_MACHINES_CSV
        write_csv_validated(sm_csv_path, STATE_MACHINE_HEADERS, sm_rows, usernames)

        rc_csv_path = stage / REQUIRE_COMPONENTS_CSV
        write_csv_validated(rc_csv_path, REQUIRE_COMPONENT_HEADERS, rc_rows, usernames)

        publish_atomic_set([
            (db_path, recovery / DB_NAME),
            (summary_path, recovery / SUMMARY_NAME),
            (sm_csv_path, recovery / STATE_MACHINES_CSV),
            (rc_csv_path, recovery / REQUIRE_COMPONENTS_CSV),
        ])

    return summary


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
