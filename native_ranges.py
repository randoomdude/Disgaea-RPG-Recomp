"""Read standard PE and ELF unwind records for the pinned DMM and Android 4.6.4 builds.

Unwind entries can cover fragments, shared code and native libraries. Never pair them
with managed declarations by ordinal, and never treat file coverage as body recovery.
"""
from collections import Counter
import io
import json
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import uuid
import zipfile

from compare_dmm import OUT, write_csv
from metadata_extract import DEFAULT_DATA, Metadata
from snapshot import sha

DEST = OUT / 'recovery/native'
PE_HASH = 'e350d230336fa977fb3fb2d84466b232a63775fa336f97bb32763fbf40a7c35b'
ELF_HASH = '3b20523e2036f7fab2ff3c5f59dcd98532634757800e7acc2d6e20bb16544faf'
TARGETS = ('CommandUtility', 'BattleCharacter', 'BattleCharacterParameter', 'BattleController',
           'BattleCommandData', 'BattleCharaLockOnParam', 'BattleCharaWeaknessParam',
           'MasterCommandData', 'MasterEnemyAiCommandData', 'MasterEnemyData')
SCHEMA = """
CREATE TABLE windows(start_rva INTEGER PRIMARY KEY, end_rva INTEGER, unwind_rva INTEGER,
                     range_file_backed INTEGER, unwind_file_backed INTEGER);
CREATE TABLE android(start_va INTEGER PRIMARY KEY, end_va INTEGER, fde INTEGER UNIQUE,
                     cie INTEGER, lsda INTEGER, empty_bytes INTEGER, profile INTEGER);
CREATE TABLE frames(id INTEGER PRIMARY KEY, rules_json TEXT);
CREATE TABLE exceptions(function_va INTEGER, start_va INTEGER, end_va INTEGER,
                        landing_va INTEGER, action_index INTEGER);
CREATE INDEX by_function ON exceptions(function_va);
CREATE TABLE targets(token INTEGER PRIMARY KEY, owner TEXT, method TEXT, signature TEXT, category TEXT);
CREATE TABLE builds(platform TEXT PRIMARY KEY, digest TEXT, identity TEXT);
"""


def require(test, message):
    if not test:
        raise ValueError(message)


def checked(raw, expected):
    require(sha(raw) == expected, 'Build mismatch. Recheck identities before indexing a new release.')
    return raw


def uleb(data, pos, end):
    val = 0
    for shift in range(0, 35, 7):
        require(pos < end, 'Truncated ULEB128')
        b = data[pos]
        pos += 1
        val |= (b & 127) << shift
        if b < 128:
            require(val <= 0xffffffff, 'Oversized ULEB128')
            return val, pos
    raise ValueError('Invalid ULEB128')


def exception_sites(data, pos, base, size):
    """Parse the two LSDA layouts used here. Landing addresses are function-relative."""
    require(data[pos:pos+2] in (b'\xff\xff', b'\xff\x9c'), 'Unknown LSDA layout')
    typed = data[pos+1] != 255
    pos += 2
    if typed:
        delta, pos = uleb(data, pos, len(data))
        require(pos + delta <= len(data), 'Type table out of bounds')
    require(data[pos:pos+1] == b'\x01', 'Expected ULEB call sites')
    length, pos = uleb(data, pos+1, len(data))
    end = pos + length
    require(end <= len(data), 'Truncated call sites')
    previous = 0
    while pos < end:
        start, pos = uleb(data, pos, end)
        span, pos = uleb(data, pos, end)
        pad, pos = uleb(data, pos, end)
        action, pos = uleb(data, pos, end)
        require(previous <= start <= start+span <= size, 'Invalid protected interval')
        require(pad == 0 or pad < size, 'Landing pad outside function')
        require(not (start % 4 or span % 4 or pad % 4), 'Unaligned ARM64 exception interval')
        previous = start+span
        yield base, base+start, base+previous, base+pad if pad else None, action


def ranges_pe(data, db):
    import pefile
    pe = pefile.PE(data=data, fast_load=True)
    require(pe.FILE_HEADER.Machine == 0x8664, 'Expected AMD64')
    pe.parse_data_directories(directories=[0, 6])
    debug, = (x.struct for x in pe.DIRECTORY_ENTRY_DEBUG if x.struct.Type == 2)
    p = debug.PointerToRawData
    require(data[p:p+4] == b'RSDS', 'Missing CodeView ID')
    pdb = data[p+24:p+debug.SizeOfData].split(b'\0', 1)[0].split(b'\\')[-1].decode('ascii')
    require(pdb == 'GameAssembly.pdb', 'Unexpected symbol file')
    pdb_id = str(uuid.UUID(bytes_le=data[p+4:p+20]))
    age, = struct.unpack_from('<I', data, p+20)
    db.execute('INSERT INTO builds VALUES(?,?,?)', ('windows', sha(data), f'{pdb_id}/{age}'))
    tables = pe.OPTIONAL_HEADER.DATA_DIRECTORY
    entries = pe.get_data(tables[3].VirtualAddress, tables[3].Size)
    require(len(entries) == tables[3].Size and len(entries) % 12 == 0, 'Bad exception directory')
    raw_sections = [(s.VirtualAddress, s.VirtualAddress+s.SizeOfRawData)
                    for s in pe.sections if s.PointerToRawData+s.SizeOfRawData <= len(data)]

    def backed(start, end):
        return any(a <= start < end <= b for a, b in raw_sections)

    last = 0
    for start, end, unwind in struct.iter_unpack('<III', entries):
        require(last <= start < end <= pe.OPTIONAL_HEADER.SizeOfImage, 'Invalid Windows range')
        require(unwind+4 <= pe.OPTIONAL_HEADER.SizeOfImage, 'Invalid Windows unwind pointer')
        db.execute('INSERT INTO windows VALUES(?,?,?,?,?)',
                   (start, end, unwind, backed(start, end), backed(unwind, unwind+4)))
        last = end
    exports = pe.DIRECTORY_ENTRY_EXPORT.symbols
    return dict(sha256=sha(data), pdb=pdb, guid=pdb_id, age=age,
                assembly_name_present=b'Assembly-CSharp.dll' in data,
                exports=len(exports), ranges=len(entries)//12,
                fully_file_backed=db.execute('SELECT sum(range_file_backed) FROM windows').fetchone()[0],
                backed_with_unwind=db.execute('SELECT count(*) FROM windows WHERE range_file_backed '
                                               'AND unwind_file_backed').fetchone()[0],
                target_class_exports=sum(any(owner.encode() in (s.name or b'') for owner in TARGETS)
                                         for s in exports))


def frame_key(entry, start, size):
    """Canonicalize stack and saved-register rules relative to the entry's first PC."""
    rows = []
    for row in entry.get_decoded().table:
        delta = row['pc'] - start
        require(0 <= delta <= size and delta % 4 == 0, 'Bad frame row PC')
        cfa = row['cfa']
        regs = tuple(sorted((k, r.type, r.arg) for k, r in row.items() if isinstance(k, int)))
        rows.append((delta, cfa.reg, cfa.offset, regs))
    return tuple(rows)


def return_count(segment):
    """Count aligned A64 RET Xn, RETAA and RETAB encodings. This is only a sanity check."""
    return sum((word & 0xfffffc1f) == 0xd65f0000 or word in (0xd65f0bff, 0xd65f0fff)
               for word, in struct.iter_unpack('<I', segment))


def ranges_elf(data, db):
    from elftools.dwarf.callframe import CallFrameInfo, FDE
    from elftools.dwarf.structs import DWARFStructs
    from elftools.elf.elffile import ELFFile
    stream = io.BytesIO(data)
    elf = ELFFile(stream)
    require(elf['e_machine'] == 'EM_AARCH64' and elf.little_endian, 'Expected arm64-v8a')
    build_id, = (n['n_desc'] for s in elf.iter_segments(type='PT_NOTE')
                 for n in s.iter_notes() if n['n_type'] == 'NT_GNU_BUILD_ID')
    db.execute('INSERT INTO builds VALUES(?,?,?)', ('android', sha(data), build_id))
    dyn = elf.get_section_by_name('.dynsym')
    named = sum(bool(s.name) and s['st_info']['type'] == 'STT_FUNC' and s['st_shndx'] != 'SHN_UNDEF'
                for s in dyn.iter_symbols())
    header, = elf.iter_segments(type='PT_GNU_EH_FRAME')
    text, = (s for s in elf.iter_segments(type='PT_LOAD') if s['p_flags'] & 1)
    base, extent = text['p_vaddr'], text['p_filesz']
    hdr = header['p_vaddr']
    # Both EH tables and the exception data are in the first, identity-mapped segment.
    require(next(elf.address_offsets(0, hdr+header['p_filesz'])) == 0, 'Unexpected ELF mapping')
    enc, disp, count = struct.unpack_from('<4siI', data, hdr)
    used = 12 + 8*count
    require(enc == b'\x01\x1b\x03\x3b' and 0 <= header['p_filesz']-used <= 8
            and not any(data[hdr+used:hdr+header['p_filesz']]), 'Unknown EH header')
    frame_start = hdr+4+disp
    require(next(elf.address_offsets(frame_start)) == frame_start, 'Unexpected EH base')
    cfi = CallFrameInfo(stream, len(data), 0, DWARFStructs(little_endian=True, dwarf_format=32,
                        address_size=8), for_eh_frame=True)
    previous = base
    profiles = {}
    stats = Counter()
    for offset in range(hdr+12, hdr+12+count*8, 8):
        pc, fde = struct.unpack_from('<ii', data, offset)
        start, record = hdr+pc, hdr+fde
        require(frame_start <= record < text['p_offset'], 'FDE outside unwind segment')
        # Parse each indexed entry rather than retaining the entire image in Python objects.
        entry = cfi._parse_entry_at(record)
        cfi._entry_cache.pop(record, None)
        require(isinstance(entry, FDE) and entry['initial_location'] == start, 'FDE address mismatch')
        size = entry['address_range']
        require(previous <= start <= start+size <= base+extent and not (start % 4 or size % 4),
                'Invalid or overlapping ARM64 range')
        previous = start + size
        if not size:
            stats['zero_length'] += 1
            continue
        pos = start - base + text['p_offset']
        empty = not data[pos:pos+size].strip(b'\0')
        key = frame_key(entry, start, size)
        if key not in profiles:
            profiles[key] = len(profiles)+1
            db.execute('INSERT INTO frames VALUES(?,?)', (profiles[key], json.dumps(key)))
        if any(row[3] for row in key):
            stats['ranges_with_saved_registers'] += 1
        lsda = entry.lsda_pointer
        if lsda is not None:
            require(0 < lsda < hdr, 'Unknown LSDA location')
            sites = list(exception_sites(data, lsda, start, size))
            db.executemany('INSERT INTO exceptions VALUES(?,?,?,?,?)', sites)
            stats['ranges_with_lsda'] += 1
            stats['intervals'] += len(sites)
            stats['intervals_with_landing'] += sum(r[3] is not None for r in sites)
        db.execute('INSERT INTO android VALUES(?,?,?,?,?,?,?)',
                   (start, start+size, record, entry.cie.offset, lsda, empty, profiles[key]))
        stats['ranges'] += 1
        stats['all_zero_ranges'] += empty
    start_offset = text['p_offset']
    segment = memoryview(data)[start_offset:start_offset+extent]
    return dict(sha256=sha(data), build_id=build_id, defined_function_symbols=named, entries=count,
                assembly_name_present=b'Assembly-CSharp.dll' in data,
                executable_bytes=extent, aligned_return_encodings=return_count(segment),
                frame_profiles=len(profiles), **stats)


def targets(meta):
    seen = set()
    stats = Counter()
    rows = []
    for i in meta.game:
        t = meta.types[i]
        owner = meta.names[i]
        for m in meta.span(meta.methods, t[9], t[16]):
            token = m[6]
            require(m[1] == i and token >> 24 == 6 and token not in seen, 'Bad method declaration')
            seen.add(token)
            if m[7] & 0x400:
                category = 'abstract'
            elif m[7] & 0x2000:
                category = 'platform_import'
            elif (m[8] & 3) == 3 or m[8] & 0x1000:
                category = 'runtime'
            elif m[5] >= 0:
                category = 'generic_method'
            else:
                category = 'other'
            stats[category] += 1
            if owner not in TARGETS:
                continue
            method = meta.string(m[0])
            params = ', '.join(f'{meta.resolve(p[2])} {meta.string(p[0])}'
                               for p in meta.span(meta.params, m[4], m[10]))
            signature = f'{meta.resolve(m[2])} {method}({params})'
            rows.append(dict(token=token, owner=owner, method=method, signature=signature, category=category))
    return rows, dict(stats)


def main():
    tools = Path('.local/native_tools').resolve()
    if tools.is_dir():
        sys.path.insert(0, str(tools))
    build = json.loads((OUT / 'code.json').read_text())
    meta = Metadata(checked((DEFAULT_DATA / 'il2cpp_data/Metadata/global-metadata.dat').read_bytes(),
                            build['dmm_metadata_sha256']))
    rows, categories = targets(meta)
    require(sum(categories.values()) == build['methods'], 'Unexpected method count')
    DEST.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=DEST) as tmp:
        folder = Path(tmp)
        db = sqlite3.connect(folder / 'native.sqlite3')
        try:
            db.executescript(SCHEMA)
            db.executemany('INSERT INTO targets VALUES(:token,:owner,:method,:signature,:category)', rows)
            win = ranges_pe(checked((DEFAULT_DATA.parent / 'GameAssembly.dll').read_bytes(), PE_HASH), db)
            with zipfile.ZipFile('disgaea-rpg-jp-4-6-4.xapk') as outer:
                with zipfile.ZipFile(io.BytesIO(outer.read('config.arm64_v8a.apk'))) as apk:
                    android = ranges_elf(checked(apk.read('lib/arm64-v8a/libil2cpp.so'), ELF_HASH), db)
            db.commit()
            require(db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'Index integrity failed')
        finally:
            db.close()
        write_csv(folder / 'targets.csv', rows)
        audit = dict(version=build['version'], windows=win, android=android,
                     dmm_metadata=build['dmm_metadata_sha256'], method_categories=categories,
                     target_declarations=len(rows), verified_gameplay_bodies=0)
        (folder / 'audit.json').write_text(json.dumps(audit, indent=2) + '\n')
        for name in ('native.sqlite3', 'targets.csv', 'audit.json'):
            (folder / name).replace(DEST / name)
        print(json.dumps(audit, indent=2))


if __name__ == '__main__':
    main()
