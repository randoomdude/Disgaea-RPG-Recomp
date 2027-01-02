"""Pass 14 Track 1: Offline read-only native registration & remaining IL2CPP v31 tables.

Inspects the pinned Windows PE (GameAssembly.dll), Android ARM64 ELF (libil2cpp.so
inside disgaea-rpg-jp-4-6-4.xapk), and IL2CPP v31 metadata (global-metadata.dat)
without importing UnityPy, unpacking, executing, or recovering native method bodies.
"""
from collections import Counter
from contextlib import closing
from functools import lru_cache
import getpass
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
from tempfile import TemporaryDirectory
import zipfile

NATIVE_TOOLS = Path(__file__).resolve().parent / '.local/native_tools'
if NATIVE_TOOLS.is_dir() and str(NATIVE_TOOLS) not in sys.path:
    sys.path.insert(0, str(NATIVE_TOOLS))

from elftools.elf.elffile import ELFFile
import pefile

from metadata31 import GAME, Metadata31
from ui_trace import _definitions, recover_media_and_ui

filters = _definitions('metadata_extract', 'EXCLUDED', 'SENSITIVE', re=re)
publish_atomic_set = recover_media_and_ui.publish_atomic_set
readonly = recover_media_and_ui.readonly

VERSION = '4.6.4'
PE_HASH = 'e350d230336fa977fb3fb2d84466b232a63775fa336f97bb32763fbf40a7c35b'
ELF_HASH = '3b20523e2036f7fab2ff3c5f59dcd98532634757800e7acc2d6e20bb16544faf'
METADATA_SHA256 = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'

DEFAULT_ROOT = Path(__file__).resolve().parent / '.local/dmm'
DEFAULT_RECOVERY = DEFAULT_ROOT / 'recovery'
DEFAULT_PE = Path.home() / 'DisgaeaRPG/GameAssembly.dll'
DEFAULT_XAPK = Path(__file__).resolve().parent / 'disgaea-rpg-jp-4-6-4.xapk'
DEFAULT_METADATA = Path.home() / 'DisgaeaRPG/DisgaeaRPG_Data/il2cpp_data/Metadata/global-metadata.dat'
DEFAULT_CODE_JSON = DEFAULT_ROOT / 'code.json'
DEFAULT_NATIVE_DB = DEFAULT_RECOVERY / 'native/native.sqlite3'
DEFAULT_NATIVE_AUDIT = DEFAULT_RECOVERY / 'native/audit.json'

DB_NAME = 'native_registration.sqlite3'
SUMMARY_NAME = 'native_registration_summary.json'

WINDOWS_ANCHORS = ('il2cpp_init', 'global-metadata.dat', 'mscorlib.dll', 'Assembly-CSharp.dll', 'GameAssembly.pdb')
ANDROID_ANCHORS = ('il2cpp_init', 'global-metadata.dat', 'mscorlib.dll', 'Assembly-CSharp.dll', 'libil2cpp.so')
ELF_ENTROPY_CHUNK = 256 * 1024

PATH_PATTERN = re.compile(
    r'file:|[a-z]:[/\\]|\\\\|//|(?<![\w.])/(?:[^\s]|$)|'
    r'/(?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    r'private|volumes|system|applications|library)(?:[/\\]|\b)', re.I)
EXTRA = re.compile(r'key|crypt|sign|cert|license', re.I)

SCHEMA = """
CREATE TABLE pe_sections(
    ordinal INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    virtual_address INTEGER NOT NULL,
    virtual_size INTEGER NOT NULL,
    raw_offset INTEGER NOT NULL,
    raw_size INTEGER NOT NULL,
    characteristics INTEGER NOT NULL,
    nonzero_bytes INTEGER NOT NULL,
    entropy REAL NOT NULL
);
CREATE TABLE pe_data_directories(
    dir_index INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    virtual_address INTEGER NOT NULL,
    size INTEGER NOT NULL
);
CREATE TABLE pe_imports(
    dll TEXT PRIMARY KEY,
    function_count INTEGER NOT NULL
);
CREATE TABLE pe_exports(
    ordinal INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    rva INTEGER NOT NULL,
    category TEXT NOT NULL
);
CREATE TABLE elf_segments(
    ordinal INTEGER PRIMARY KEY,
    p_type TEXT NOT NULL,
    p_offset INTEGER NOT NULL,
    p_vaddr INTEGER NOT NULL,
    p_filesz INTEGER NOT NULL,
    p_memsz INTEGER NOT NULL,
    p_flags INTEGER NOT NULL,
    nonzero_bytes INTEGER,
    entropy_head REAL,
    entropy_mid REAL
);
CREATE TABLE elf_sections(
    ordinal INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    sh_type TEXT NOT NULL,
    sh_addr INTEGER NOT NULL,
    sh_offset INTEGER NOT NULL,
    sh_size INTEGER NOT NULL,
    nonzero_bytes INTEGER NOT NULL
);
CREATE TABLE anchor_checks(
    platform TEXT NOT NULL,
    anchor TEXT NOT NULL,
    present INTEGER NOT NULL,
    PRIMARY KEY(platform, anchor)
);
CREATE TABLE assemblies(
    assembly_id INTEGER PRIMARY KEY,
    image_id INTEGER NOT NULL,
    token INTEGER NOT NULL,
    name TEXT NOT NULL,
    name_redacted INTEGER NOT NULL,
    ref_start INTEGER NOT NULL,
    ref_count INTEGER NOT NULL
);
CREATE TABLE assembly_refs(
    assembly_id INTEGER NOT NULL REFERENCES assemblies(assembly_id),
    position INTEGER NOT NULL,
    target_assembly_id INTEGER NOT NULL REFERENCES assemblies(assembly_id),
    PRIMARY KEY(assembly_id, position)
);
CREATE TABLE indirect_call_ranges(
    range_id INTEGER PRIMARY KEY,
    start_idx INTEGER NOT NULL,
    param_count INTEGER NOT NULL,
    resolved_count INTEGER NOT NULL
);
CREATE TABLE indirect_call_params(
    range_id INTEGER NOT NULL REFERENCES indirect_call_ranges(range_id),
    position INTEGER NOT NULL,
    type_ref INTEGER NOT NULL,
    type_id INTEGER,
    PRIMARY KEY(range_id, position)
);
CREATE TABLE field_refs(
    field_ref_id INTEGER PRIMARY KEY,
    type_ref INTEGER NOT NULL,
    type_id INTEGER,
    field_local_index INTEGER NOT NULL,
    field_id INTEGER
);
CREATE TABLE field_marshaled_sizes(
    ordinal INTEGER PRIMARY KEY,
    field_id INTEGER NOT NULL,
    type_ref INTEGER NOT NULL,
    type_id INTEGER,
    marshaled_size INTEGER NOT NULL
);
CREATE TABLE nested_types(
    ordinal INTEGER PRIMARY KEY,
    declaring_type_id INTEGER NOT NULL,
    nested_type_id INTEGER NOT NULL
);
CREATE TABLE type_interfaces(
    ordinal INTEGER PRIMARY KEY,
    owner_type_id INTEGER NOT NULL,
    interface_type_ref INTEGER NOT NULL,
    interface_type_id INTEGER
);
CREATE TABLE exported_types(
    ordinal INTEGER PRIMARY KEY,
    image_id INTEGER NOT NULL,
    type_id INTEGER NOT NULL
);
CREATE TABLE method_mapping_categories(
    category TEXT PRIMARY KEY,
    method_count INTEGER NOT NULL
);
CREATE TABLE provenance(
    metadata_sha256 TEXT NOT NULL,
    pe_sha256 TEXT NOT NULL,
    elf_sha256 TEXT NOT NULL,
    verified_native_bodies INTEGER NOT NULL CHECK(verified_native_bodies = 0),
    summary_json TEXT NOT NULL
);
"""


def safe_getpass_user():
    try:
        return getpass.getuser()
    except Exception:
        return None


def local_usernames():
    return {Path.home().name, os.getenv('USERNAME'), os.getenv('USER'), safe_getpass_user()}


@lru_cache(maxsize=64)
def username_pattern(name):
    literal = re.escape(name)
    return re.compile(literal if len(name) >= 3 else rf'(?<![^\W_]){literal}(?![^\W_])', re.I)


def validate_text(value, usernames=None):
    """Reject paths, local usernames, and sensitive/excluded/extra tokens."""
    if not isinstance(value, str):
        raise TypeError('Expected text')
    if usernames is None:
        usernames = local_usernames()
    if (PATH_PATTERN.search(value) or filters.EXCLUDED.search(value)
            or filters.SENSITIVE.search(value) or EXTRA.search(value)
            or any(n and username_pattern(n).search(value) for n in usernames)):
        raise ValueError('Disallowed registration text')


def validate_json(value, usernames=None):
    """Recursively validate JSON keys and string values (exempting *_sha256 digest keys)."""
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, dict):
        for name, child in value.items():
            if not name.endswith('_sha256'):
                validate_text(name, usernames)
            validate_json(child, usernames)
    elif isinstance(value, list):
        for child in value:
            validate_json(child, usernames)
    elif isinstance(value, str):
        validate_text(value, usernames)
    elif value is not None and type(value) not in (int, float, bool):
        raise TypeError('Expected JSON value')


def sanitize_text(field, value, redactions, usernames):
    """Return (clean_text, was_redacted) for a text cell, redacting if privacy rules match."""
    try:
        validate_text(value, usernames)
        return value, 0
    except ValueError:
        redactions[field] += 1
        return '[REDACTED]', 1


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha256_bytes(data):
    return sha256(data).hexdigest()


def sha256_file(path):
    h = sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def shannon_entropy(buf):
    """Compute Shannon entropy in bits/byte over buf, avoiding signed negative zero."""
    total = len(buf)
    if not total:
        return 0.0
    counts = [buf.count(b) for b in range(256)]
    value = -sum((c / total) * math.log2(c / total) for c in counts if c)
    return 0.0 if value == 0.0 else value


def categorize_pe_export(name):
    """Bucket a PE export symbol into one of the five registration categories."""
    if name.startswith('il2cpp_'):
        return 'il2cpp_api'
    if name.startswith('Brotli'):
        return 'brotli'
    if name.startswith(('SystemNative_', 'GlobalizationNative_')):
        return 'system_native'
    if name.startswith('Dll') or name.endswith(('ZStream', 'NLSocket')) or name in ('Flush', 'ReadEvents'):
        return 'com_or_zlib'
    return 'other'


def index_pe(db, pe_raw, target_owners, redactions, usernames):
    """Inspect Windows PE headers, sections, directories, imports, exports, and anchors."""
    pe = pefile.PE(data=pe_raw, fast_load=True)
    pe.parse_data_directories(directories=[0, 1])

    section_rows = []
    for idx, sec in enumerate(pe.sections):
        raw_name = sec.Name.rstrip(b'\0').replace(b'\0', b' ').decode('ascii', 'replace').strip()
        clean_name, _ = sanitize_text('pe_sections', raw_name, redactions, usernames)
        off, sz = sec.PointerToRawData, sec.SizeOfRawData
        buf = pe_raw[off:off + sz] if sz and off + sz <= len(pe_raw) else b''
        nz = len(buf) - buf.count(0)
        section_rows.append((
            idx, clean_name, sec.VirtualAddress, sec.Misc_VirtualSize,
            off, sz, sec.Characteristics, nz, shannon_entropy(buf),
        ))
    db.executemany('INSERT INTO pe_sections VALUES(?,?,?,?,?,?,?,?,?)', section_rows)

    dir_rows = []
    for idx, directory in enumerate(pe.OPTIONAL_HEADER.DATA_DIRECTORY):
        if directory.VirtualAddress or directory.Size:
            dir_name = directory.name.removeprefix('IMAGE_DIRECTORY_ENTRY_')
            clean_dir, _ = sanitize_text('pe_data_directories', dir_name, redactions, usernames)
            dir_rows.append((idx, clean_dir, directory.VirtualAddress, directory.Size))
    db.executemany('INSERT INTO pe_data_directories VALUES(?,?,?,?)', dir_rows)

    import_counts = Counter()
    for entry in getattr(pe, 'DIRECTORY_ENTRY_IMPORT', ()):
        dll_name = entry.dll.decode('ascii', 'replace').lower()
        clean_dll, _ = sanitize_text('pe_imports', dll_name, redactions, usernames)
        import_counts[clean_dll] += len(entry.imports)
    db.executemany('INSERT INTO pe_imports VALUES(?,?)', sorted(import_counts.items()))

    export_symbols = sorted(pe.DIRECTORY_ENTRY_EXPORT.symbols, key=lambda s: s.ordinal)
    export_rows = []
    export_categories = Counter()
    target_class_exports = 0
    for sym in export_symbols:
        raw_name = sym.name.decode('ascii', 'replace') if sym.name else ''
        category = categorize_pe_export(raw_name)
        export_categories[category] += 1
        if any(owner in raw_name for owner in target_owners):
            target_class_exports += 1
        clean_name, _ = sanitize_text('pe_exports', raw_name, redactions, usernames)
        export_rows.append((sym.ordinal, clean_name, sym.address, category))
    db.executemany('INSERT INTO pe_exports VALUES(?,?,?,?)', export_rows)
    require(target_class_exports == 0, 'Unexpected Assembly-CSharp target class export')

    anchors = {anchor: int(anchor.encode('ascii') in pe_raw) for anchor in WINDOWS_ANCHORS}
    db.executemany('INSERT INTO anchor_checks VALUES(?,?,?)',
                   [('windows', anchor, present) for anchor, present in anchors.items()])

    return {
        'sections': len(section_rows),
        'data_directories': len(dir_rows),
        'imports': len(import_counts),
        'exports': len(export_rows),
        'export_categories': dict(sorted(export_categories.items())),
        'redacted_exports': redactions.get('pe_exports', 0),
        'target_class_exports': target_class_exports,
        'anchors_present': {k: bool(v) for k, v in anchors.items()},
    }


def index_elf(db, elf_raw, redactions, usernames):
    """Inspect Android ARM64 ELF segments, non-empty sections, and static anchors."""
    elf = ELFFile(io.BytesIO(elf_raw))
    seg_rows = []
    load_segments = 0
    for idx, seg in enumerate(elf.iter_segments()):
        p_type = str(seg['p_type'])
        clean_type, _ = sanitize_text('elf_segments', p_type, redactions, usernames)
        off, filesz = seg['p_offset'], seg['p_filesz']
        if p_type == 'PT_LOAD':
            load_segments += 1
            require(off + filesz <= len(elf_raw), 'ELF PT_LOAD exceeds file size')
            seg_bytes = elf_raw[off:off + filesz]
            nz = filesz - seg_bytes.count(0)
            head = elf_raw[off:off + min(filesz, ELF_ENTROPY_CHUNK)]
            mid_off = off + max(0, (filesz - ELF_ENTROPY_CHUNK) // 2)
            mid = elf_raw[mid_off:mid_off + min(filesz, ELF_ENTROPY_CHUNK)]
            ent_head = shannon_entropy(head)
            ent_mid = shannon_entropy(mid)
        else:
            nz, ent_head, ent_mid = None, None, None
        seg_rows.append((
            idx, clean_type, off, seg['p_vaddr'], filesz, seg['p_memsz'],
            seg['p_flags'], nz, ent_head, ent_mid,
        ))
    db.executemany('INSERT INTO elf_segments VALUES(?,?,?,?,?,?,?,?,?,?)', seg_rows)

    sec_rows = []
    for idx, sec in enumerate(elf.iter_sections()):
        sz = sec['sh_size']
        if sz > 0:
            off = sec['sh_offset']
            require(off + sz <= len(elf_raw), 'ELF section exceeds file size')
            nz = sz - elf_raw[off:off + sz].count(0)
            clean_name, _ = sanitize_text('elf_sections', sec.name, redactions, usernames)
            clean_type, _ = sanitize_text('elf_sections', str(sec['sh_type']), redactions, usernames)
            sec_rows.append((idx, clean_name, clean_type, sec['sh_addr'], off, sz, nz))
    db.executemany('INSERT INTO elf_sections VALUES(?,?,?,?,?,?,?)', sec_rows)

    anchors = {anchor: int(anchor.encode('ascii') in elf_raw) for anchor in ANDROID_ANCHORS}
    db.executemany('INSERT INTO anchor_checks VALUES(?,?,?)',
                   [('android', anchor, present) for anchor, present in anchors.items()])

    return {
        'segments': len(seg_rows),
        'load_segments': load_segments,
        'sections': len(sec_rows),
        'anchors_present': {k: bool(v) for k, v in anchors.items()},
    }


def verify_partition(span_items, total_len, label):
    """Ensure a sequence of (start, count) spans covers [0, total_len) disjointly and completely."""
    cursor = 0
    for start, count in span_items:
        if count:
            require(start == cursor and start + count <= total_len, f'Non-contiguous {label} span')
            cursor += count
    require(cursor == total_len, f'Incomplete {label} partition: {cursor} != {total_len}')


def index_metadata_tables(db, meta, redactions, usernames):
    """Index remaining IL2CPP v31 metadata registration, reference, and method-category tables."""
    byval = {t[2]: i for i, t in enumerate(meta.types)}
    require(len(byval) == len(meta.types), 'Ambiguous metadata type reference')

    assemblies = meta.records(21, '<16i')
    refs = meta.records(23, '<i')
    verify_partition(((a[2], a[3]) for a in assemblies), len(refs), 'assembly_refs')

    assembly_rows = []
    ref_rows = []
    game_refs = None
    for aid, asm in enumerate(assemblies):
        raw_name = meta.string(asm[4])
        if raw_name == GAME:
            game_refs = asm[3]
        clean_name, was_redacted = sanitize_text('assemblies', raw_name, redactions, usernames)
        assembly_rows.append((aid, asm[0], asm[1], clean_name, was_redacted, asm[2], asm[3]))
        for pos, (target_id,) in enumerate(meta.span(refs, asm[2], asm[3])):
            require(0 <= target_id < len(assemblies), 'Assembly ref target out of bounds')
            ref_rows.append((aid, pos, target_id))
    db.executemany('INSERT INTO assemblies VALUES(?,?,?,?,?,?,?)', assembly_rows)
    db.executemany('INSERT INTO assembly_refs VALUES(?,?,?)', ref_rows)

    icr = meta.records(27, '<ii')
    icp = meta.records(26, '<i')
    verify_partition(icr, len(icp), 'indirect_call_params')
    icr_rows = []
    icp_rows = []
    icp_resolved = 0
    for rid, (start_idx, param_count) in enumerate(icr):
        span_rows = meta.span(icp, start_idx, param_count)
        resolved_here = 0
        for pos, (type_ref,) in enumerate(span_rows):
            type_id = byval.get(type_ref)
            if type_id is not None:
                resolved_here += 1
            icp_rows.append((rid, pos, type_ref, type_id))
        icp_resolved += resolved_here
        icr_rows.append((rid, start_idx, param_count, resolved_here))
    db.executemany('INSERT INTO indirect_call_ranges VALUES(?,?,?,?)', icr_rows)
    db.executemany('INSERT INTO indirect_call_params VALUES(?,?,?,?)', icp_rows)

    field_refs = meta.records(22, '<ii')
    field_ref_rows = []
    field_refs_resolved = 0
    for frid, (type_ref, local_idx) in enumerate(field_refs):
        type_id = byval.get(type_ref)
        if type_id is not None:
            field_refs_resolved += 1
            typ = meta.types[type_id]
            require(0 <= local_idx < typ[18], 'Field ref local index out of bounds')
            field_id = typ[8] + local_idx
            require(0 <= field_id < len(meta.fields), 'Resolved field_id out of bounds')
        else:
            field_id = None
        field_ref_rows.append((frid, type_ref, type_id, local_idx, field_id))
    db.executemany('INSERT INTO field_refs VALUES(?,?,?,?,?)', field_ref_rows)

    fms = meta.records(9, '<iii')
    fms_rows = []
    fms_resolved = 0
    for ordinal, (field_id, type_ref, marshaled_size) in enumerate(fms):
        require(0 <= field_id < len(meta.fields) and marshaled_size >= 0, 'Invalid field marshaled size row')
        type_id = byval.get(type_ref)
        if type_id is not None:
            fms_resolved += 1
        fms_rows.append((ordinal, field_id, type_ref, type_id, marshaled_size))
    db.executemany('INSERT INTO field_marshaled_sizes VALUES(?,?,?,?,?)', fms_rows)

    nested = meta.records(15, '<i')
    nested_rows = []
    for tid, typ in enumerate(meta.types):
        for pos, (nested_tid,) in enumerate(meta.span(nested, typ[12], typ[20])):
            require(0 <= nested_tid < len(meta.types), 'Nested type ID out of bounds')
            nested_rows.append((typ[12] + pos, tid, nested_tid))
    nested_rows.sort()
    require([r[0] for r in nested_rows] == list(range(len(nested))), 'Incomplete nested_types partition')
    db.executemany('INSERT INTO nested_types VALUES(?,?,?)', nested_rows)

    ifaces = meta.records(16, '<i')
    iface_rows = []
    ifaces_resolved = 0
    for tid, typ in enumerate(meta.types):
        for pos, (iface_ref,) in enumerate(meta.span(ifaces, typ[13], typ[22])):
            iface_tid = byval.get(iface_ref)
            if iface_tid is not None:
                ifaces_resolved += 1
            iface_rows.append((typ[13] + pos, tid, iface_ref, iface_tid))
    iface_rows.sort()
    require([r[0] for r in iface_rows] == list(range(len(ifaces))), 'Incomplete type_interfaces partition')
    db.executemany('INSERT INTO type_interfaces VALUES(?,?,?,?)', iface_rows)

    exported = meta.records(30, '<i')
    exported_rows = []
    for iid, img in enumerate(meta.images):
        for pos, (type_id,) in enumerate(meta.span(exported, img[4], img[5])):
            require(0 <= type_id < len(meta.types), 'Exported type ID out of bounds')
            exported_rows.append((img[4] + pos, iid, type_id))
    exported_rows.sort()
    require([r[0] for r in exported_rows] == list(range(len(exported))), 'Incomplete exported_types partition')
    db.executemany('INSERT INTO exported_types VALUES(?,?,?)', exported_rows)

    image, = (r for r in meta.images if meta.string(r[0]) == GAME + '.dll')
    method_cats = Counter()
    for tid, typ in enumerate(meta.span(meta.types, image[2], image[3]), image[2]):
        for method in meta.span(meta.methods, typ[9], typ[16]):
            require(method[1] == tid and method[6] >> 24 == 6, 'Method ownership or token mismatch')
            if method[7] & 0x400:
                cat = 'abstract'
            elif method[7] & 0x2000:
                cat = 'platform_import'
            elif (method[8] & 3) == 3 or method[8] & 0x1000:
                cat = 'runtime'
            elif method[5] >= 0:
                cat = 'generic_method'
            else:
                cat = 'other'
            method_cats[cat] += 1
    db.executemany('INSERT INTO method_mapping_categories VALUES(?,?)', sorted(method_cats.items()))

    return {
        'assemblies': len(assembly_rows),
        'redacted_assemblies': redactions.get('assemblies', 0),
        'assembly_refs': len(ref_rows),
        'assembly_csharp_refs': game_refs,
        'indirect_call_ranges': len(icr_rows),
        'indirect_call_params': len(icp_rows),
        'indirect_call_params_resolved': icp_resolved,
        'field_refs': len(field_ref_rows),
        'field_refs_resolved': field_refs_resolved,
        'field_marshaled_sizes': len(fms_rows),
        'field_marshaled_sizes_resolved': fms_resolved,
        'nested_types': len(nested_rows),
        'type_interfaces': len(iface_rows),
        'type_interfaces_resolved': ifaces_resolved,
        'exported_types': len(exported_rows),
        'assembly_csharp_methods': sum(method_cats.values()),
        'method_mapping_categories': dict(sorted(method_cats.items())),
    }


def read_elf_from_xapk(xapk_path):
    with zipfile.ZipFile(xapk_path) as outer:
        with zipfile.ZipFile(io.BytesIO(outer.read('config.arm64_v8a.apk'))) as apk:
            return apk.read('lib/arm64-v8a/libil2cpp.so')


def scan_db_privacy(db_path, usernames):
    """Validate every text cell in the generated SQLite database."""
    with closing(readonly(db_path)) as db:
        for table, in db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"):
            validate_text(table, usernames)
            quoted = '"' + table.replace('"', '""') + '"'
            for row in db.execute(f'SELECT * FROM {quoted}'):
                for cell in row:
                    if isinstance(cell, str):
                        if table == 'provenance' and cell.startswith('{'):
                            validate_json(json.loads(cell), usernames)
                        else:
                            validate_text(cell, usernames)


def verify_cross_checks(native_db_path, native_audit_path, pe_info, elf_info, meta_info,
                        pe_hash, elf_hash, meta_hash, verify_pins=True):
    """Cross-check counts against native.sqlite3 and native/audit.json."""
    audit = json.loads(Path(native_audit_path).read_text(encoding='utf-8'))
    if verify_pins:
        require(pe_hash == PE_HASH == audit['windows']['sha256'], 'PE hash mismatch')
        require(elf_hash == ELF_HASH == audit['android']['sha256'], 'ELF hash mismatch')
        require(meta_hash == METADATA_SHA256 == audit['dmm_metadata'], 'Metadata hash mismatch')
    require(audit['verified_gameplay_bodies'] == 0, 'Expected verified_gameplay_bodies == 0')

    with closing(readonly(native_db_path)) as ndb:
        ndb.execute('PRAGMA query_only=ON')
        target_owners = tuple(r[0] for r in ndb.execute('SELECT DISTINCT owner FROM targets ORDER BY 1'))
        win_ranges, win_backed, win_unwind = ndb.execute(
            'SELECT count(*), sum(range_file_backed), sum(range_file_backed AND unwind_file_backed) FROM windows'
        ).fetchone()
        and_ranges, and_zero = ndb.execute(
            'SELECT count(*), sum(empty_bytes) FROM android'
        ).fetchone()

    if verify_pins:
        require(win_ranges == audit['windows']['ranges'] == 181893, 'Windows range count mismatch')
        require(win_backed == audit['windows']['fully_file_backed'] == 90279, 'Windows backed count mismatch')
        require(win_unwind == audit['windows']['backed_with_unwind'] == 0, 'Windows unwind count mismatch')
        require(and_ranges == audit['android']['ranges'] == 250049, 'Android range count mismatch')
        require(and_zero == audit['android']['all_zero_ranges'] == 139342, 'Android zero range count mismatch')
        require(audit['android']['aligned_return_encodings'] == 0, 'Unexpected aligned return encodings')
        require(audit['android']['defined_function_symbols'] == 0, 'Unexpected defined function symbols')
        require(pe_info['exports'] == audit['windows']['exports'] == 386, 'PE export count mismatch')
        require(pe_info['target_class_exports'] == audit['windows']['target_class_exports'] == 0,
                'Unexpected target class export')
        require(meta_info['assembly_csharp_refs'] == 32, 'Assembly-CSharp ref count mismatch')
        require(meta_info['method_mapping_categories'] == audit['method_categories'],
                'Method category breakdown mismatch')
        require(meta_info['assembly_csharp_methods'] == 82515, 'Assembly-CSharp method count mismatch')

    pe_info.update(
        native_db_ranges=win_ranges,
        native_db_file_backed=win_backed,
        native_db_backed_with_unwind=win_unwind,
    )
    elf_info.update(
        native_db_ranges=and_ranges,
        native_db_all_zero_ranges=and_zero,
        aligned_return_encodings=audit['android']['aligned_return_encodings'],
        defined_function_symbols=audit['android']['defined_function_symbols'],
    )
    return target_owners


def build(
    out=DEFAULT_RECOVERY,
    *,
    code_path=DEFAULT_CODE_JSON,
    native_db_path=DEFAULT_NATIVE_DB,
    native_audit_path=DEFAULT_NATIVE_AUDIT,
    pe_path=DEFAULT_PE,
    xapk_path=DEFAULT_XAPK,
    metadata_path=DEFAULT_METADATA,
    verify_pins=True,
):
    """Build native_registration.sqlite3 and native_registration_summary.json atomically."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    usernames = local_usernames()

    code = json.loads(Path(code_path).read_text(encoding='utf-8'))
    meta_raw = Path(metadata_path).read_bytes()
    pe_raw = Path(pe_path).read_bytes()
    elf_raw = read_elf_from_xapk(xapk_path)

    meta_hash = sha256_bytes(meta_raw)
    pe_hash = sha256_bytes(pe_raw)
    elf_hash = sha256_bytes(elf_raw)

    if verify_pins:
        require(code['version'] == VERSION, 'code.json version mismatch')
        require(code['dmm_metadata_sha256'] == meta_hash == METADATA_SHA256, 'Metadata digest mismatch')
        require(pe_hash == PE_HASH, 'PE digest mismatch')
        require(elf_hash == ELF_HASH, 'ELF digest mismatch')

    with closing(readonly(native_db_path)) as ndb:
        target_owners = tuple(r[0] for r in ndb.execute('SELECT DISTINCT owner FROM targets ORDER BY 1'))

    meta = Metadata31(meta_raw)
    redactions = Counter()

    with TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        db_path = stage / DB_NAME
        db = sqlite3.connect(db_path)
        try:
            db.execute('PRAGMA foreign_keys=ON')
            db.executescript(SCHEMA)
            pe_info = index_pe(db, pe_raw, target_owners, redactions, usernames)
            elf_info = index_elf(db, elf_raw, redactions, usernames)
            meta_info = index_metadata_tables(db, meta, redactions, usernames)
            verify_cross_checks(
                native_db_path, native_audit_path, pe_info, elf_info, meta_info,
                pe_hash, elf_hash, meta_hash, verify_pins=verify_pins,
            )
            provenance_payload = {
                'version': code['version'],
                'verified_native_bodies': 0,
                'pe': pe_info,
                'elf': elf_info,
                'metadata': meta_info,
                'redacted_strings': sum(redactions.values()),
                'redacted_by_field': dict(sorted(redactions.items())),
            }
            validate_json(provenance_payload, usernames)
            db.execute(
                'INSERT INTO provenance VALUES(?,?,?,?,?)',
                (meta_hash, pe_hash, elf_hash, 0, json.dumps(provenance_payload, sort_keys=True)),
            )
            db.commit()
            require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)],
                    'native_registration integrity check failed')
        finally:
            db.close()

        scan_db_privacy(db_path, usernames)
        db_digest = sha256_file(db_path)
        summary = {
            'version': code['version'],
            'metadata_sha256': meta_hash,
            'pe_sha256': pe_hash,
            'elf_sha256': elf_hash,
            'sqlite_sha256': db_digest,
            **provenance_payload,
        }
        validate_json(summary, usernames)
        summary_path = stage / SUMMARY_NAME
        summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        publish_atomic_set([(db_path, out / DB_NAME), (summary_path, out / SUMMARY_NAME)])
    return summary


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
