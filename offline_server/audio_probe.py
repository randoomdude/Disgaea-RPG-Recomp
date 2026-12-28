"""Read-only CRIWARE audio inspector and BGM/SE/voice crosswalk tool.

Usage (from the repository root)::

    .\\.local\\venv\\Scripts\\python.exe -m offline_server.audio_probe --summary
    .\\.local\\venv\\Scripts\\python.exe -m offline_server.audio_probe --json

What it does
------------
* Parses CRIWARE ``@UTF`` table headers (:func:`parse_utf_header`) and ``AFS2``
  (AWB) archives (:func:`parse_afs2`), including the inner codec / HCA header
  (declared ``ciph`` type only -- no key is ever guessed or cracked).
* Inspects UnityFS ``assetbundle/sounds/`` bundles *in memory* (UnityPy is
  imported lazily, only inside :func:`extract_text_assets`).
* Cross-walks ``m_stage`` / ``m_storytalk`` audio names from the master DB with
  the loose ``StreamingAssets/Sound`` files, the on-disk sound bundles and the
  ``resources`` catalog table.
* Probes whether ``ffmpeg`` can decode a sample subsong and whether
  ``vgmstream-cli`` is installed.

Everything is strictly read-only: the SQLite DB is opened with ``mode=ro`` and
game directories are only ever read.  Decode probes write into a
``tempfile.TemporaryDirectory`` that is removed before returning.  Only the
standard library is imported at module import time.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = REPO_ROOT / ".local" / "database" / "disgaea.sqlite3"
DEFAULT_STREAMING_SOUND = Path(r"C:\Users\Reiwa\DisgaeaRPG\DisgaeaRPG_Data\StreamingAssets\Sound")
DEFAULT_BUNDLE_SOUNDS = Path.home() / "AppData/LocalLow/disgaearpg/DisgaeaRPG/assetbundle/sounds"
DEFAULT_FFMPEG = Path(r"C:\ffmpeg\bin\ffmpeg.exe")

# (table, column, label) read from the master DB for the crosswalk.
MASTER_AUDIO_COLUMNS = (
    ("m_stage", "bgm", "stage_bgm"),
    ("m_stage", "boss_bgm", "stage_boss_bgm"),
    ("m_storytalk", "bgm", "story_bgm"),
    ("m_storytalk", "se", "story_se"),
    ("m_storytalk", "voice_name", "story_voice_name"),
)
# Values that are placeholders rather than real audio names.
PLACEHOLDER_NAMES = frozenset({"0", "1", "-1", "none", "null"})

MAX_UTF_ROWS = 200_000          # hard cap for row decoding (anti-hang)
MAX_AFS2_SUBSONGS = 1_000_000   # sanity cap
UNITYFS_MAGIC = b"UnityFS"
PROBE_SAMPLE_BYTES = 128 * 1024  # bytes of a subsong kept in memory for decode probes


# --------------------------------------------------------------------------- #
# @UTF table parsing
# --------------------------------------------------------------------------- #

_UTF_TYPES = {
    0x0: ("u8", "B", 1),
    0x1: ("s8", "b", 1),
    0x2: ("u16", ">H", 2),
    0x3: ("s16", ">h", 2),
    0x4: ("u32", ">I", 4),
    0x5: ("s32", ">i", 4),
    0x6: ("u64", ">Q", 8),
    0x7: ("s64", ">q", 8),
    0x8: ("f32", ">f", 4),
    0x9: ("f64", ">d", 8),
    0xA: ("string", None, 4),
    0xB: ("data", None, 8),
    0xC: ("guid", None, 16),
}
_UTF_STORAGE = {0x1: "zero", 0x3: "constant", 0x5: "row"}
_UTF_ENCODINGS = {0: "shift_jis", 1: "utf-8"}


def _as_bytes(data, what: str) -> bytes:
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data)
    raise ValueError(f"{what}: expected bytes-like input, got {type(data).__name__}")


def _read_cstr(data: bytes, start: int, limit: int, encoding: str) -> str:
    if start < 0 or start >= limit:
        raise ValueError(f"string offset {start} outside string pool (limit {limit})")
    end = data.find(b"\x00", start, limit)
    if end < 0:
        raise ValueError(f"unterminated string at offset {start}")
    return data[start:end].decode(encoding, errors="replace")


def _parse_utf_layout(data) -> dict:
    """Validate an ``@UTF`` table and return layout + schema (no row values)."""
    data = _as_bytes(data, "@UTF")
    if len(data) < 0x20:
        raise ValueError(f"@UTF truncated: need at least 32 header bytes, got {len(data)}")
    if data[:4] != b"@UTF":
        raise ValueError(f"not an @UTF table (magic {data[:4]!r})")
    table_size = struct.unpack_from(">I", data, 4)[0]
    table_end = 8 + table_size
    if table_end > len(data):
        raise ValueError(f"@UTF truncated: table needs {table_end} bytes, got {len(data)}")
    version, encoding_byte = data[8], data[9]
    rows_off = struct.unpack_from(">H", data, 10)[0] + 8
    strings_off = struct.unpack_from(">I", data, 12)[0] + 8
    data_off = struct.unpack_from(">I", data, 16)[0] + 8
    name_off = struct.unpack_from(">I", data, 20)[0]
    column_count, row_length, row_count = struct.unpack_from(">HHI", data, 24)
    if not (0x20 <= rows_off <= strings_off <= data_off <= table_end):
        raise ValueError(
            "@UTF invalid offsets: "
            f"rows={rows_off} strings={strings_off} data={data_off} end={table_end}"
        )
    if row_count > MAX_UTF_ROWS * 50:
        raise ValueError(f"@UTF implausible row count {row_count}")
    if rows_off + row_count * row_length > strings_off:
        raise ValueError("@UTF row area exceeds string pool offset (truncated or corrupt)")
    encoding = _UTF_ENCODINGS.get(encoding_byte, "utf-8")
    pool_limit = data_off
    table_name = _read_cstr(data, strings_off + name_off, pool_limit, encoding)

    columns = []
    pos = 0x20
    row_cursor = 0
    for index in range(column_count):
        if pos + 5 > rows_off:
            raise ValueError(f"@UTF schema overruns row area at column {index}")
        flags = data[pos]
        col_name_off = struct.unpack_from(">I", data, pos + 1)[0]
        pos += 5
        storage_id, type_id = flags >> 4, flags & 0x0F
        if storage_id not in _UTF_STORAGE:
            raise ValueError(f"@UTF column {index}: unsupported storage 0x{storage_id:X}")
        if type_id not in _UTF_TYPES:
            raise ValueError(f"@UTF column {index}: unsupported type 0x{type_id:X}")
        type_name, _fmt, size = _UTF_TYPES[type_id]
        col = {
            "name": _read_cstr(data, strings_off + col_name_off, pool_limit, encoding),
            "type": type_name,
            "type_id": type_id,
            "storage": _UTF_STORAGE[storage_id],
            "size": size,
            "const_off": None,
            "row_off": None,
        }
        if col["storage"] == "constant":
            if pos + size > rows_off:
                raise ValueError(f"@UTF constant for column {index} overruns schema")
            col["const_off"] = pos
            pos += size
        elif col["storage"] == "row":
            col["row_off"] = row_cursor
            row_cursor += size
        columns.append(col)
    if row_cursor > row_length:
        raise ValueError(f"@UTF per-row columns need {row_cursor} bytes but row length is {row_length}")
    return {
        "data": data,
        "table_size": table_size,
        "table_end": table_end,
        "version": version,
        "encoding_byte": encoding_byte,
        "encoding": encoding,
        "rows_offset": rows_off,
        "strings_offset": strings_off,
        "data_offset": data_off,
        "name_offset": name_off,
        "table_name": table_name,
        "column_count": column_count,
        "row_length": row_length,
        "row_count": row_count,
        "row_bytes_used": row_cursor,
        "columns": columns,
    }


def parse_utf_header(data: bytes) -> dict:
    """Parse and validate the header/schema of a CRIWARE ``@UTF`` table.

    Raises :class:`ValueError` for truncated or invalid input.
    """
    layout = _parse_utf_layout(data)
    return {
        "magic": "@UTF",
        "table_size": layout["table_size"],
        "total_size": layout["table_end"],
        "version": layout["version"],
        "encoding_byte": layout["encoding_byte"],
        "encoding": layout["encoding"],
        "rows_offset": layout["rows_offset"],
        "strings_offset": layout["strings_offset"],
        "data_offset": layout["data_offset"],
        "name_offset": layout["name_offset"],
        "table_name": layout["table_name"],
        "column_count": layout["column_count"],
        "row_count": layout["row_count"],
        "row_length": layout["row_length"],
        "column_names": [c["name"] for c in layout["columns"]],
        "columns": [{"name": c["name"], "type": c["type"], "storage": c["storage"]} for c in layout["columns"]],
    }


def _utf_cell(layout: dict, col: dict, row: int):
    data = layout["data"]
    if col["storage"] == "zero":
        return None
    if col["storage"] == "constant":
        pos = col["const_off"]
    else:
        pos = layout["rows_offset"] + row * layout["row_length"] + col["row_off"]
    type_name, fmt, size = _UTF_TYPES[col["type_id"]]
    if pos + size > layout["table_end"]:
        raise ValueError("@UTF cell outside table")
    if type_name == "string":
        off = struct.unpack_from(">I", data, pos)[0]
        return _read_cstr(data, layout["strings_offset"] + off, layout["data_offset"], layout["encoding"])
    if type_name == "data":
        off, length = struct.unpack_from(">II", data, pos)
        start = layout["data_offset"] + off
        if start + length > layout["table_end"]:
            raise ValueError("@UTF data blob outside table")
        return data[start:start + length]
    if type_name == "guid":
        return data[pos:pos + 16].hex()
    if fmt == "B":
        return data[pos]
    if fmt == "b":
        return struct.unpack_from("b", data, pos)[0]
    return struct.unpack_from(fmt, data, pos)[0]


def read_utf_rows(data: bytes, max_rows: int = 1000) -> tuple[dict, list[dict]]:
    """Return ``(layout, rows)`` where each row maps column name -> value (bounded)."""
    layout = _parse_utf_layout(data)
    count = min(layout["row_count"], max(0, int(max_rows)), MAX_UTF_ROWS)
    rows = []
    for r in range(count):
        rows.append({c["name"]: _utf_cell(layout, c, r) for c in layout["columns"]})
    return layout, rows


# --------------------------------------------------------------------------- #
# HCA / codec detection
# --------------------------------------------------------------------------- #

_CIPH_NAMES = {0: "none", 1: "static", 56: "keyed"}
_HCA_MASK = 0x7F7F7F7F


def parse_hca_header(data: bytes) -> dict:
    """Parse a (possibly masked) HCA header.  Only *reports* the declared ``ciph``."""
    data = _as_bytes(data, "HCA")
    if len(data) < 8:
        raise ValueError("HCA truncated: header needs 8 bytes")
    magic = struct.unpack_from(">I", data, 0)[0]
    masked = magic & _HCA_MASK != magic
    if magic & _HCA_MASK != 0x48434100:
        raise ValueError(f"not an HCA header (magic {data[:4]!r})")
    version, data_offset = struct.unpack_from(">HH", data, 4)
    info: dict = {
        "masked_header": masked,
        "version": f"{version >> 8}.{version & 0xFF}",
        "version_raw": version,
        "data_offset": data_offset,
        "chunks": [],
        "ciph_type": 0,        # HCA default when no ciph chunk is present
        "ciph_declared": False,
    }
    pos = 8
    limit = min(len(data), data_offset)
    sizes = {"fmt": 16, "comp": 16, "dec": 12, "vbr": 8, "ath": 6, "loop": 16, "ciph": 6, "rva": 8}
    while pos + 4 <= limit:
        raw = struct.unpack_from(">I", data, pos)[0]
        name = (raw & _HCA_MASK).to_bytes(4, "big").rstrip(b"\x00 ").decode("ascii", errors="replace")
        if name == "pad":
            info["chunks"].append(name)
            break
        if name == "comm":
            info["chunks"].append(name)
            break
        if name not in sizes:
            info["chunks"].append(f"?{name!r}")
            break
        size = sizes[name]
        if pos + size > len(data):
            raise ValueError(f"HCA truncated inside '{name}' chunk")
        body = data[pos + 4:pos + size]
        info["chunks"].append(name)
        if name == "fmt":
            info["channels"] = body[0]
            info["sample_rate"] = int.from_bytes(body[1:4], "big")
            info["block_count"] = struct.unpack_from(">I", body, 4)[0]
            info["encoder_delay"] = struct.unpack_from(">H", body, 8)[0]
            info["encoder_padding"] = struct.unpack_from(">H", body, 10)[0]
        elif name == "comp":
            info["comp"] = {
                "frame_size": struct.unpack_from(">H", body, 0)[0],
                "min_resolution": body[2],
                "max_resolution": body[3],
                "track_count": body[4],
                "channel_config": body[5],
                "total_band_count": body[6],
                "base_band_count": body[7],
                "stereo_band_count": body[8],
                "bands_per_hfr_group": body[9],
            }
        elif name == "dec":
            info["dec"] = {
                "frame_size": struct.unpack_from(">H", body, 0)[0],
                "min_resolution": body[2],
                "max_resolution": body[3],
                "total_band_count": body[4] + 1,
                "base_band_count": body[5] + 1,
                "track_count": body[6] >> 4,
                "channel_config": body[6] & 0x0F,
                "stereo_type": body[7],
            }
        elif name == "loop":
            info["loop"] = {
                "start_frame": struct.unpack_from(">I", body, 0)[0],
                "end_frame": struct.unpack_from(">I", body, 4)[0],
            }
        elif name == "ciph":
            info["ciph_type"] = struct.unpack_from(">H", body, 0)[0]
            info["ciph_declared"] = True
        pos += size
    info["ciph_name"] = _CIPH_NAMES.get(info["ciph_type"], f"unknown({info['ciph_type']})")
    if "sample_rate" in info and info["sample_rate"]:
        samples = info["block_count"] * 1024 - info["encoder_delay"] - info["encoder_padding"]
        info["duration_seconds"] = round(max(samples, 0) / info["sample_rate"], 3)
    return info


_CODEC_SIGNATURES = (
    (b"HCA\x00", "HCA"),
    (bytes((0xC8, 0xC3, 0xC1, 0x00)), "HCA(masked)"),
    (b"RIFF", "RIFF"),
    (b"OggS", "OGG"),
    (b"fLaC", "FLAC"),
    (b"ID3", "MP3(ID3)"),
    (b"@UTF", "@UTF"),
    (b"AFS2", "AFS2"),
    (b"UnityFS", "UnityFS"),
)


def detect_codec(head: bytes) -> str:
    """Identify an inner audio payload from its first bytes."""
    head = bytes(head[:16])
    for magic, name in _CODEC_SIGNATURES:
        if head.startswith(magic):
            return name
    # ADX: 0x80 0x00 <copyright offset u16> ... and "(c)CRI" near the offset.
    if len(head) >= 4 and head[0] == 0x80 and head[1] == 0x00:
        return "ADX"
    return "unknown"


def inspect_payload(head: bytes) -> dict:
    """Codec magic + HCA details for a subsong's first bytes."""
    codec = detect_codec(head)
    out: dict = {"codec": codec}
    if codec.startswith("HCA"):
        try:
            out["hca"] = parse_hca_header(head)
        except ValueError as exc:
            out["hca_error"] = str(exc)
    elif codec == "ADX" and len(head) >= 16:
        out["adx"] = {
            "encoding": head[4],
            "block_size": head[5],
            "bit_depth": head[6],
            "channels": head[7],
            "sample_rate": struct.unpack_from(">I", head, 8)[0],
        }
    return out


# --------------------------------------------------------------------------- #
# AFS2 (AWB)
# --------------------------------------------------------------------------- #

def parse_afs2(data: bytes, *, inspect_codecs: bool = True) -> dict:
    """Parse a CRIWARE ``AFS2`` archive.  Raises :class:`ValueError` on bad input.

    Subsong ``start`` is the alignment-rounded offset; ``size`` is the exact byte
    length (``raw_end - start``) where ``raw_end`` is the next table entry.
    """
    data = _as_bytes(data, "AFS2")
    if len(data) < 16:
        raise ValueError(f"AFS2 truncated: need 16 header bytes, got {len(data)}")
    if data[:4] != b"AFS2":
        raise ValueError(f"not an AFS2 archive (magic {data[:4]!r})")
    version = data[4]
    offset_size = data[5]
    id_size = struct.unpack_from("<H", data, 6)[0]
    subsong_count = struct.unpack_from("<I", data, 8)[0]
    alignment = struct.unpack_from("<H", data, 12)[0]
    subkey = struct.unpack_from("<H", data, 14)[0]
    if offset_size not in (2, 4, 8):
        raise ValueError(f"AFS2 unsupported offset_size {offset_size}")
    if id_size not in (1, 2, 4, 8):
        raise ValueError(f"AFS2 unsupported id_size {id_size}")
    if alignment == 0:
        raise ValueError("AFS2 alignment is zero")
    if subsong_count > MAX_AFS2_SUBSONGS:
        raise ValueError(f"AFS2 implausible subsong count {subsong_count}")
    ids_pos = 16
    offs_pos = ids_pos + subsong_count * id_size
    table_end = offs_pos + (subsong_count + 1) * offset_size
    if table_end > len(data):
        raise ValueError(f"AFS2 truncated: tables need {table_end} bytes, got {len(data)}")
    ids = [int.from_bytes(data[ids_pos + i * id_size:ids_pos + (i + 1) * id_size], "little")
           for i in range(subsong_count)]
    raw = [int.from_bytes(data[offs_pos + i * offset_size:offs_pos + (i + 1) * offset_size], "little")
           for i in range(subsong_count + 1)]
    subsongs = []
    ciph_counter: Counter = Counter()
    codec_counter: Counter = Counter()
    problems = []
    for i in range(subsong_count):
        start = -(-raw[i] // alignment) * alignment
        end = raw[i + 1]
        if end < start or end > len(data) or start < table_end:
            raise ValueError(
                f"AFS2 subsong {i} has invalid range start={start} end={end} (file size {len(data)})"
            )
        entry = {"index": i, "cue_id": ids[i], "raw_offset": raw[i], "start": start, "end": end,
                 "size": end - start}
        if inspect_codecs:
            info = inspect_payload(data[start:start + min(end - start, 512)])
            entry.update(info)
            codec_counter[info["codec"]] += 1
            hca = info.get("hca")
            if hca:
                ciph_counter[hca["ciph_type"]] += 1
            if "hca_error" in info:
                problems.append(f"subsong {i}: {info['hca_error']}")
        subsongs.append(entry)
    return {
        "magic": "AFS2",
        "version": version,
        "offset_size": offset_size,
        "id_size": id_size,
        "subsong_count": subsong_count,
        "alignment": alignment,
        "subkey": subkey,
        "header_end": table_end,
        "declared_end": raw[-1],
        "file_size": len(data),
        "trailing_bytes": len(data) - raw[-1],
        "subsongs": subsongs,
        "codec_counts": dict(codec_counter),
        "ciph_counts": {str(k): v for k, v in sorted(ciph_counter.items())},
        "problems": problems,
    }


def _summarize_afs2(info: dict, keep_subsongs: int = 3) -> dict:
    """Compact JSON-friendly view of :func:`parse_afs2` output."""
    subs = info["subsongs"]
    sample_rates = Counter()
    channels = Counter()
    durations = []
    for s in subs:
        hca = s.get("hca")
        if hca and "sample_rate" in hca:
            sample_rates[hca["sample_rate"]] += 1
            channels[hca["channels"]] += 1
            if "duration_seconds" in hca:
                durations.append(hca["duration_seconds"])
    out = {k: info[k] for k in ("version", "offset_size", "id_size", "subsong_count", "alignment", "subkey",
                                "file_size", "declared_end", "trailing_bytes", "codec_counts", "ciph_counts")}
    out["sample_rates"] = {str(k): v for k, v in sample_rates.items()}
    out["channels"] = {str(k): v for k, v in channels.items()}
    if durations:
        out["duration_seconds_total"] = round(sum(durations), 2)
    out["total_subsong_bytes"] = sum(s["size"] for s in subs)
    out["first_subsongs"] = [_compact_subsong(s) for s in subs[:keep_subsongs]]
    if info["problems"]:
        out["problems"] = info["problems"][:5]
    return out


def _compact_subsong(s: dict) -> dict:
    out = {k: s[k] for k in ("index", "cue_id", "start", "end", "size", "codec") if k in s}
    hca = s.get("hca")
    if hca:
        out["hca"] = {k: hca[k] for k in (
            "version", "masked_header", "data_offset", "channels", "sample_rate", "block_count",
            "encoder_delay", "encoder_padding", "ciph_type", "ciph_name", "ciph_declared",
            "duration_seconds", "comp", "dec", "chunks") if k in hca}
    elif "adx" in s:
        out["adx"] = s["adx"]
    return out


# --------------------------------------------------------------------------- #
# Blob classification + ACB helpers
# --------------------------------------------------------------------------- #

def identify_blob(data: bytes) -> str:
    head = bytes(data[:8])
    if head.startswith(b"@UTF"):
        return "utf"
    if head.startswith(b"AFS2"):
        return "afs2"
    return "unknown"


def inspect_acb(data: bytes, cue_limit: int = 5000) -> dict:
    """Inspect an ACB (``@UTF`` ``Header`` table): name, cue names, embedded AWB."""
    layout, rows = read_utf_rows(data, max_rows=1)
    header = parse_utf_header(data)
    out: dict = {"utf": {k: header[k] for k in (
        "table_name", "encoding", "column_count", "row_count", "row_length", "total_size")}}
    out["utf"]["column_names"] = header["column_names"][:40]
    if not rows:
        return out
    row = rows[0]
    out["acb_name"] = row.get("Name")
    out["acb_version"] = row.get("Version")
    cue_names: list[str] = []
    blob = row.get("CueNameTable")
    if isinstance(blob, (bytes, bytearray)) and blob:
        try:
            _lay, cue_rows = read_utf_rows(bytes(blob), max_rows=cue_limit)
            cue_names = [str(r.get("CueName")) for r in cue_rows if r.get("CueName")]
        except ValueError as exc:
            out["cue_error"] = str(exc)
    out["cue_count"] = len(cue_names)
    out["cue_names"] = cue_names
    awb = row.get("AwbFile")
    out["embedded_awb_bytes"] = len(awb) if isinstance(awb, (bytes, bytearray)) else 0
    if out["embedded_awb_bytes"]:
        try:
            out["embedded_awb"] = _summarize_afs2(parse_afs2(bytes(awb)))
        except ValueError as exc:
            out["embedded_awb_error"] = str(exc)
    return out


# --------------------------------------------------------------------------- #
# UnityFS bundle extraction (in memory only)
# --------------------------------------------------------------------------- #

def _is_under_sounds(path: Path, sounds_root: Path | None) -> bool:
    resolved = path.resolve()
    if sounds_root is not None:
        try:
            resolved.relative_to(sounds_root.resolve())
            return True
        except ValueError:
            return False
    parts = [p.lower() for p in resolved.parts]
    return any(parts[i] == "assetbundle" and parts[i + 1] == "sounds" for i in range(len(parts) - 1))


def extract_text_assets(bundle_path, sounds_root: Path | None = None) -> list[tuple[str, bytes]]:
    """Load a ``sounds/`` UnityFS bundle and return ``[(asset_name, raw_bytes)]``.

    UnityPy is imported lazily here.  Nothing is written to disk.
    """
    path = Path(bundle_path)
    if not _is_under_sounds(path, sounds_root):
        raise ValueError(f"refusing bundle outside assetbundle/sounds: {path}")
    if not path.is_file():
        raise ValueError(f"bundle not found: {path}")
    try:
        import UnityPy  # lazy: keep module import stdlib-only
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise RuntimeError("UnityPy is required to read UnityFS bundles") from exc
    env = UnityPy.load(str(path))
    assets: list[tuple[str, bytes]] = []
    for obj in env.objects:
        if obj.type.name != "TextAsset":
            continue
        asset = obj.read()
        script = asset.m_Script
        if isinstance(script, str):
            raw = script.encode("utf-8", "surrogateescape")
        else:
            raw = bytes(script)
        assets.append((getattr(asset, "m_Name", "") or "", raw))
    return assets


def read_audio_blobs(path: Path, sounds_root: Path | None = None) -> list[tuple[str, bytes]]:
    """Return ``[(name, bytes)]`` for a UnityFS bundle or a raw ``.bytes``/``.awb``/``.acb`` file."""
    with open(path, "rb") as fh:
        head = fh.read(8)
    if head.startswith(UNITYFS_MAGIC):
        return extract_text_assets(path, sounds_root)
    return [(path.name, path.read_bytes())]


def inspect_blob(name: str, data: bytes, samples: list | None = None, label: str = "") -> dict:
    """Identify + inspect an ACB/AWB blob.  Optionally collects decode-probe samples."""
    kind = identify_blob(data)
    out: dict = {"asset": name, "bytes": len(data), "kind": kind}
    try:
        if kind == "utf":
            out["acb"] = inspect_acb(data)
        elif kind == "afs2":
            full = parse_afs2(data)
            out["afs2"] = _summarize_afs2(full)
            if samples is not None:
                for s in full["subsongs"][:64]:
                    hca = s.get("hca")
                    if s.get("codec") == "HCA" and hca:
                        samples.append({
                            "label": f"{label}#{s['index']}",
                            "codec": s["codec"],
                            "ciph": hca["ciph_type"],
                            "channels": hca.get("channels"),
                            "sample_rate": hca.get("sample_rate"),
                            "data": data[s["start"]:s["start"] + min(s["size"], PROBE_SAMPLE_BYTES)],
                        })
        else:
            out["head_hex"] = data[:8].hex()
    except ValueError as exc:
        out["error"] = str(exc)
    return out


# --------------------------------------------------------------------------- #
# Filesystem scanning
# --------------------------------------------------------------------------- #

def _logical_name(filename: str) -> str:
    """``bgm_1_10_acb`` / ``bgm_x_awb.bytes`` / ``bgm_x.acb`` -> ``bgm_1_10`` style stem."""
    name = filename
    if name.lower().endswith(".bytes"):
        name = name[:-6]
    for ext in (".acb", ".awb"):
        if name.lower().endswith(ext):
            return name[:-4]
    for suf in ("_acb", "_awb"):
        if name.endswith(suf):
            return name[:-4]
    return name


def _walk_files(root: Path):
    for dirpath, _dirs, files in os.walk(root):
        for fname in files:
            yield Path(dirpath) / fname


def scan_streaming_sound(root: Path) -> dict:
    """Index loose ``StreamingAssets/Sound`` files (names only; no content)."""
    files = []
    ext_counter: Counter = Counter()
    logical: dict[str, list[str]] = {}
    for p in sorted(_walk_files(root)):
        rel = p.relative_to(root).as_posix()
        files.append(rel)
        ext_counter["".join(p.suffixes) or "(none)"] += 1
        logical.setdefault(_logical_name(p.name), []).append(rel)
    return {"root": str(root), "file_count": len(files), "extensions": dict(ext_counter),
            "files": files, "logical": logical}


def scan_bundle_sounds(root: Path) -> dict:
    """Index ``assetbundle/sounds`` files (names only; no content)."""
    entries = []
    ext_counter: Counter = Counter()
    by_cat: Counter = Counter()
    logical: dict[str, list[str]] = {}
    for p in sorted(_walk_files(root)):
        rel = p.relative_to(root).as_posix()
        entries.append(rel)
        suffix = p.suffix if p.suffix in (".bytes", ".awb", ".acb") else "(bundle)"
        ext_counter[suffix] += 1
        by_cat[rel.split("/", 1)[0]] += 1
        logical.setdefault(_logical_name(p.name), []).append(rel)
    return {"root": str(root), "file_count": len(entries), "extensions": dict(ext_counter),
            "categories": dict(by_cat), "files": entries, "logical": logical}


# --------------------------------------------------------------------------- #
# Master DB crosswalk
# --------------------------------------------------------------------------- #

def _open_ro(db_path: Path) -> sqlite3.Connection:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def read_master_names(db_path: Path) -> dict:
    """Distinct non-empty audio names per master column (read-only)."""
    out: dict = {}
    conn = _open_ro(db_path)
    try:
        for table, column, label in MASTER_AUDIO_COLUMNS:
            try:
                rows = conn.execute(
                    f'SELECT DISTINCT "{column}" FROM "{table}" '
                    f'WHERE "{column}" IS NOT NULL AND TRIM(CAST("{column}" AS TEXT)) != \'\''
                ).fetchall()
            except sqlite3.Error as exc:
                out[label] = {"table": table, "column": column, "error": str(exc), "names": []}
                continue
            names = sorted({str(r[0]).strip() for r in rows})
            real = [n for n in names if n.lower() not in PLACEHOLDER_NAMES]
            out[label] = {"table": table, "column": column, "names": real,
                          "ignored_placeholders": [n for n in names if n.lower() in PLACEHOLDER_NAMES]}
    finally:
        conn.close()
    return out


def read_sound_catalog(db_path: Path) -> list[str]:
    """``resources`` catalog rows under ``sounds/`` (read-only)."""
    conn = _open_ro(db_path)
    try:
        return [r[0] for r in conn.execute(
            "SELECT path FROM resources WHERE path LIKE 'sounds/%' ORDER BY path")]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def crosswalk(db_path: Path, streaming: dict | None, bundles: dict | None,
              cue_index: dict[str, list[str]] | None = None, sample_n: int = 8) -> dict:
    """Compare master DB audio names against loose files, bundles, catalog and ACB cue names."""
    names = read_master_names(db_path)
    catalog_paths = read_sound_catalog(db_path)
    catalog_logical: dict[str, list[str]] = {}
    for p in catalog_paths:
        catalog_logical.setdefault(_logical_name(p.rsplit("/", 1)[-1]), []).append(p)
    disk_set = set(bundles["files"]) if bundles else set()
    catalog_on_disk = sum(1 for p in catalog_paths if p[len("sounds/"):] in disk_set) if bundles else None
    disk_not_in_catalog = None
    if bundles:
        cat_rel = {p[len("sounds/"):] for p in catalog_paths}
        disk_not_in_catalog = sorted(f for f in bundles["files"] if f not in cat_rel)

    stream_logical = streaming["logical"] if streaming else {}
    bundle_logical = bundles["logical"] if bundles else {}
    cue_index = cue_index or {}

    result: dict = {
        "database": str(db_path),
        "catalog": {
            "sound_entries": len(catalog_paths),
            "present_on_disk": catalog_on_disk,
            "missing_on_disk": (len(catalog_paths) - catalog_on_disk) if catalog_on_disk is not None else None,
            "on_disk_not_in_catalog": len(disk_not_in_catalog) if disk_not_in_catalog is not None else None,
            "on_disk_not_in_catalog_examples": (disk_not_in_catalog or [])[:sample_n],
        },
        "columns": {},
    }
    for label, spec in names.items():
        distinct = spec["names"]
        matched = {"loose_streaming": 0, "bundle_on_disk": 0, "catalog": 0, "acb_cue": 0, "any": 0}
        unmatched = []
        matched_examples = []
        for n in distinct:
            hit_loose = n in stream_logical
            hit_disk = n in bundle_logical
            hit_cat = n in catalog_logical
            hit_cue = n in cue_index
            matched["loose_streaming"] += hit_loose
            matched["bundle_on_disk"] += hit_disk
            matched["catalog"] += hit_cat
            matched["acb_cue"] += hit_cue
            if hit_loose or hit_disk or hit_cat or hit_cue:
                matched["any"] += 1
                if len(matched_examples) < 4:
                    via = [k for k, h in (("loose", hit_loose), ("bundle", hit_disk),
                                          ("catalog", hit_cat), ("cue", hit_cue)) if h]
                    matched_examples.append({"name": n, "via": via})
            else:
                unmatched.append(n)
        total = len(distinct)
        result["columns"][label] = {
            "source": f"{spec['table']}.{spec['column']}",
            "distinct": total,
            "matched": matched,
            "missing": total - matched["any"],
            "match_rate": round(matched["any"] / total, 4) if total else None,
            "unmatched_examples": unmatched[:sample_n],
            "matched_examples": matched_examples,
            "ignored_placeholders": spec.get("ignored_placeholders", []),
            **({"error": spec["error"]} if "error" in spec else {}),
        }
    return result


# --------------------------------------------------------------------------- #
# Sampling + inspection of loose files / bundles
# --------------------------------------------------------------------------- #

def _spread(items: list, n: int) -> list:
    """Pick ``n`` evenly spaced items (deterministic)."""
    if n <= 0 or not items:
        return []
    if len(items) <= n:
        return list(items)
    step = len(items) / n
    return [items[int(i * step)] for i in range(n)]


def inspect_streaming_files(streaming: dict, limit: int, samples: list) -> dict:
    """Inspect loose ``.acb/.awb/.bytes`` files (header parse only, in memory)."""
    root = Path(streaming["root"])
    candidates = [f for f in streaming["files"]
                  if f.lower().endswith((".acb", ".awb", ".bytes"))]
    # Always include the non-tutorial files first (they are the real shipped assets).
    primary = [f for f in candidates if not f.startswith("TUTORIAL/")]
    tutorial = [f for f in candidates if f.startswith("TUTORIAL/")]
    chosen = primary + _spread(tutorial, max(0, limit - len(primary)))
    inspected = []
    cue_index: dict[str, list[str]] = {}
    for rel in chosen:
        item: dict = {"file": rel}
        try:
            data = (root / rel).read_bytes()
        except OSError as exc:
            item["error"] = str(exc)
            inspected.append(item)
            continue
        item.update(inspect_blob(rel, data, samples, label=f"loose:{rel}"))
        acb = item.get("acb")
        if acb:
            for cue in acb.get("cue_names", []):
                cue_index.setdefault(cue, []).append(rel)
            acb["cue_names"] = acb["cue_names"][:8]
        inspected.append(item)
    return {"inspected": inspected, "inspected_count": len(inspected),
            "candidate_count": len(candidates), "cue_index": cue_index}


def _bundle_units(bundles: dict) -> dict[str, list[str]]:
    """Group on-disk bundle files into acb/awb units by category."""
    units: dict[str, dict[str, list[str]]] = {"bgm": {}, "se": {}, "voice": {}}
    for rel in bundles["files"]:
        if rel.lower().endswith(".bytes") or not (rel.endswith("_acb") or rel.endswith("_awb") or rel.endswith(".awb")):
            continue
        cat = rel.split("/", 1)[0]
        if cat not in units:
            continue
        stem = rel[:-4] if rel.endswith(("_acb", "_awb")) else rel
        units[cat].setdefault(stem, []).append(rel)
    return {cat: [files for _stem, files in sorted(group.items())] for cat, group in units.items()}


def inspect_bundle_samples(bundles: dict, limit: int, samples: list, started: float,
                           time_budget: float = 40.0) -> dict:
    """Inspect a bounded, evenly spread set of BGM/SE/voice bundle units."""
    root = Path(bundles["root"])
    units = _bundle_units(bundles)
    per_cat = {"bgm": max(1, limit // 3), "se": max(1, limit // 3)}
    per_cat["voice"] = max(1, limit - per_cat["bgm"] - per_cat["se"])
    inspected = []
    cue_index: dict[str, list[str]] = {}
    errors = 0
    for cat in ("bgm", "se", "voice"):
        # Prefer units that have an AWB (the interesting subsong data); SE only has ACBs.
        pool = units.get(cat, [])
        if cat != "se":
            with_awb = [u for u in pool if any(f.endswith(("_awb", ".awb")) for f in u)]
            pool = with_awb or pool
        for unit in _spread(pool, per_cat[cat]):
            if time.monotonic() - started > time_budget:
                break
            entry: dict = {"category": cat, "files": unit, "blobs": []}
            for rel in sorted(unit):
                try:
                    blobs = read_audio_blobs(root / rel, root)
                except (ValueError, RuntimeError, OSError) as exc:
                    entry["blobs"].append({"file": rel, "error": str(exc)})
                    errors += 1
                    continue
                for name, data in blobs:
                    item = inspect_blob(name, data, samples, label=f"bundle:{rel}")
                    item["file"] = rel
                    acb = item.get("acb")
                    if acb:
                        for cue in acb.get("cue_names", []):
                            cue_index.setdefault(cue, []).append(rel)
                        acb["cue_names"] = acb["cue_names"][:8]
                    if "error" in item:
                        errors += 1
                    entry["blobs"].append(item)
            inspected.append(entry)
    return {"inspected": inspected, "inspected_units": len(inspected), "errors": errors,
            "unit_counts": {cat: len(v) for cat, v in units.items()},
            "per_category_limit": per_cat, "cue_index": cue_index}


def scan_cues(bundles: dict, prefixes: tuple[str, ...], cue_index: dict[str, list[str]],
              needed: set[str] | None = None) -> int:
    """Read ACB bundles under ``prefixes`` and add their cue names to ``cue_index``.

    Returns the number of ACBs read.  Each cue keeps at most 3 source paths.  If ``needed``
    is given, scanning stops as soon as every needed name has been seen.
    """
    root = Path(bundles["root"])
    read = 0
    for rel in bundles["files"]:
        if not rel.startswith(prefixes) or rel.endswith(".bytes") or not rel.endswith("_acb"):
            continue
        try:
            for _name, data in read_audio_blobs(root / rel, root):
                if identify_blob(data) != "utf":
                    continue
                read += 1
                for cue in inspect_acb(data).get("cue_names", []):
                    srcs = cue_index.setdefault(cue, [])
                    if len(srcs) < 3:
                        srcs.append(rel)
                if needed is not None and needed <= cue_index.keys():
                    return read
        except (ValueError, RuntimeError, OSError):
            continue
    return read

# --------------------------------------------------------------------------- #
# ffmpeg / vgmstream probe
# --------------------------------------------------------------------------- #

def find_ffmpeg() -> str | None:
    if DEFAULT_FFMPEG.is_file():
        return str(DEFAULT_FFMPEG)
    return shutil.which("ffmpeg")


def find_vgmstream() -> str | None:
    return shutil.which("vgmstream-cli") or shutil.which("vgmstream-cli.exe")


def _short(text: str, width: int = 220) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return (lines[-1] if lines else "")[:width]


def _run(cmd: list[str], timeout: float) -> tuple[int | None, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return None, "", "timeout"
    except OSError as exc:
        return None, "", str(exc)


def ffmpeg_probe(samples: list, timeout: float = 10.0, max_runs: int = 3) -> dict:
    """Decode up to ``max_runs`` sample subsongs (one per ``ciph`` x loose/bundle source) with ffmpeg."""
    ffmpeg = find_ffmpeg()
    vgm = find_vgmstream()
    report: dict = {"ffmpeg_path": ffmpeg, "vgmstream_cli": vgm, "vgmstream_installed": vgm is not None,
                    "runs": []}
    if not ffmpeg:
        report["verdict"] = "ffmpeg not found; cannot probe decode"
        return report
    rc, out, err = _run([ffmpeg, "-hide_banner", "-version"], timeout)
    report["ffmpeg_version"] = _short(out.splitlines()[0] if out else err)
    rc, out, err = _run([ffmpeg, "-hide_banner", "-decoders"], timeout)
    report["hca_decoder_listed"] = any(
        ln.split()[1:2] == ["hca"] for ln in out.splitlines() if ln.startswith(" ") and len(ln.split()) > 1)
    rc, out, err = _run([ffmpeg, "-hide_banner", "-demuxers"], timeout)
    report["hca_demuxer_listed"] = any(
        ln.split()[1:2] == ["hca"] for ln in out.splitlines() if ln.startswith(" ") and len(ln.split()) > 1)

    # One sample per distinct ciph type, unencrypted first.
    by_ciph: dict[int, dict] = {}
    by_key: dict[tuple[int, str], dict] = {}
    for s in samples:
        by_ciph.setdefault(s["ciph"], s)
        by_key.setdefault((s["ciph"], s["label"].split(":", 1)[0]), s)  # per source (loose/bundle)
    ordered = [by_key[k] for k in sorted(by_key, key=lambda k: (k[0] != 0, k))][:max_runs]
    report["samples_available"] = len(samples)
    report["ciph_types_available"] = sorted(by_ciph)
    if not ordered:
        report["verdict"] = "no HCA sample subsong available to decode"
        return report
    for sample in ordered:
        run = {"label": sample["label"], "ciph": sample["ciph"],
               "channels": sample.get("channels"), "sample_rate": sample.get("sample_rate"),
               "sample_bytes": len(sample["data"])}
        try:
            with tempfile.TemporaryDirectory(prefix="audio_probe_") as tmp:
                src = Path(tmp) / "sample.hca"
                dst = Path(tmp) / "sample.wav"
                src.write_bytes(sample["data"])
                started = time.monotonic()
                rc, _out, err = _run([ffmpeg, "-hide_banner", "-v", "error", "-y", "-t", "1",
                                      "-i", str(src), str(dst)], timeout)
                run["exit_code"] = rc
                run["seconds"] = round(time.monotonic() - started, 2)
                run["stderr"] = _short(err)
                run["wav_bytes"] = dst.stat().st_size if dst.exists() else 0
        except OSError as exc:
            run["exit_code"] = None
            run["stderr"] = f"temp I/O error: {exc}"
            run["wav_bytes"] = 0
        run["decoded"] = run.get("exit_code") == 0 and run.get("wav_bytes", 0) > 44
        report["runs"].append(run)
    plain = sorted((r for r in report["runs"] if r["ciph"] == 0), key=lambda r: not r["decoded"])
    keyed = [r for r in report["runs"] if r["ciph"] != 0]
    if plain and plain[0]["decoded"]:
        verdict = "ffmpeg decodes unencrypted HCA (ciph=0) natively"
    elif plain:
        verdict = "ffmpeg could NOT decode unencrypted HCA (ciph=0); vgmstream-cli likely needed"
    else:
        verdict = "no unencrypted (ciph=0) HCA sample found"
    if keyed:
        ok = [r for r in keyed if r["decoded"]]
        verdict += ("; keyed/static-cipher sample decoded" if ok else
                    f"; ciph={','.join(str(r['ciph']) for r in keyed)} sample did NOT decode "
                    "(HCA cipher key / vgmstream with the game key required)")
    if not vgm:
        verdict += "; vgmstream-cli is not on PATH"
    report["verdict"] = verdict
    return report


# --------------------------------------------------------------------------- #
# Orchestration + CLI
# --------------------------------------------------------------------------- #

def detect_paths(db=None, streaming=None, bundles=None) -> dict:
    db_path = Path(db) if db else DEFAULT_DB
    stream = Path(streaming) if streaming else DEFAULT_STREAMING_SOUND
    bund = Path(bundles) if bundles else DEFAULT_BUNDLE_SOUNDS
    return {"db": db_path if db_path.is_file() else None,
            "streaming": stream if stream.is_dir() else None,
            "bundles": bund if bund.is_dir() else None}


def streaming_idx_logical(streaming_idx: dict | None) -> dict:
    return streaming_idx["logical"] if streaming_idx else {}


def run_probe(*, master: bool, streaming_sound: bool, bundle_sounds: bool, sample_limit: int = 12,
              db=None, streaming_dir=None, bundles_dir=None, ffmpeg: bool = True,
              cue_scan: bool = True) -> dict:
    started = time.monotonic()
    paths = detect_paths(db, streaming_dir, bundles_dir)
    report: dict = {
        "tool": "offline_server.audio_probe",
        "read_only": True,
        "sample_limit": sample_limit,
        "paths": {k: (str(v) if v else None) for k, v in paths.items()},
    }
    samples: list = []
    need_streaming = streaming_sound or master
    need_bundles = bundle_sounds or master
    streaming_idx = scan_streaming_sound(paths["streaming"]) if (need_streaming and paths["streaming"]) else None
    bundles_idx = scan_bundle_sounds(paths["bundles"]) if (need_bundles and paths["bundles"]) else None
    cue_index: dict[str, list[str]] = {}

    if streaming_sound:
        if streaming_idx:
            res = inspect_streaming_files(streaming_idx, sample_limit, samples)
            cue_index.update(res.pop("cue_index"))
            report["streaming_sound"] = {
                "root": streaming_idx["root"], "file_count": streaming_idx["file_count"],
                "extensions": streaming_idx["extensions"], **res}
        else:
            report["streaming_sound"] = {"available": False}

    if bundle_sounds:
        if bundles_idx:
            res = inspect_bundle_samples(bundles_idx, sample_limit, samples, started)
            res.pop("cue_index", None)
            report["bundle_sounds"] = {
                "root": bundles_idx["root"], "file_count": bundles_idx["file_count"],
                "extensions": bundles_idx["extensions"], "categories": bundles_idx["categories"], **res}
        else:
            report["bundle_sounds"] = {"available": False}

    if master:
        if paths["db"]:
            # Cue names from the small, cheap sources: loose ACBs + all SE bundles.
            if streaming_idx and "streaming_sound" not in report:
                res = inspect_streaming_files(streaming_idx, sample_limit, [])
                cue_index.update(res["cue_index"])
            acbs_scanned = {}
            if bundles_idx and cue_scan:
                # SE ACBs hold the se_xxxx cue names; story voice ACBs hold story_voiceNN.
                # Battle/preview voice ACBs are only read if names are still unmatched.
                names = read_master_names(paths["db"])
                for prefixes in (("se/",), ("voice/story/",), ("voice/battle/", "voice/preview/")):
                    scope = names["story_se"]["names"] if prefixes[0] == "se/" else names["story_voice_name"]["names"]
                    pending = {n for n in scope if n not in cue_index}
                    needed = None if prefixes[0] != "voice/battle/" else pending
                    if prefixes[0] != "se/" and not pending:
                        break
                    acbs_scanned[",".join(prefixes)] = scan_cues(bundles_idx, prefixes, cue_index, needed)
            report["master_crosswalk"] = crosswalk(paths["db"], streaming_idx, bundles_idx, cue_index)
            report["master_crosswalk"]["cue_names_indexed"] = len(cue_index)
            report["master_crosswalk"]["acb_bundles_scanned_for_cues"] = acbs_scanned
        else:
            report["master_crosswalk"] = {"available": False}

    if ffmpeg and (streaming_sound or bundle_sounds):
        report["decode_probe"] = ffmpeg_probe(samples)
    else:
        vgm = find_vgmstream()
        report["decode_probe"] = {"skipped": True, "vgmstream_cli": vgm, "vgmstream_installed": vgm is not None}
    report["elapsed_seconds"] = round(time.monotonic() - started, 2)
    return report


def _fmt_hca(h: dict) -> str:
    return (f"HCA v{h.get('version')} ch={h.get('channels')} {h.get('sample_rate')}Hz "
            f"blocks={h.get('block_count')} delay={h.get('encoder_delay')} pad={h.get('encoder_padding')} "
            f"ciph={h.get('ciph_type')}({h.get('ciph_name')}) masked={h.get('masked_header')}")


def _fmt_blob(b: dict, indent: str = "    ") -> list[str]:
    lines = []
    label = b.get("file") or b.get("asset")
    if "error" in b:
        return [f"{indent}{label}: ERROR {b['error']}"]
    if b.get("kind") == "utf":
        acb = b["acb"]
        u = acb["utf"]
        lines.append(f"{indent}{label}: @UTF '{u['table_name']}' cols={u['column_count']} rows={u['row_count']} "
                     f"enc={u['encoding']} acb_name={acb.get('acb_name')} cues={acb.get('cue_count')} "
                     f"embedded_awb={acb.get('embedded_awb_bytes')}B")
        if acb.get("cue_names"):
            lines.append(f"{indent}  cue sample: {', '.join(acb['cue_names'][:5])}")
        emb = acb.get("embedded_awb")
        if emb:
            lines.append(f"{indent}  embedded AFS2: subsongs={emb['subsong_count']} codecs={emb['codec_counts']} "
                         f"ciph={emb['ciph_counts']} rates={emb['sample_rates']}")
    elif b.get("kind") == "afs2":
        a = b["afs2"]
        lines.append(f"{indent}{label}: AFS2 v{a['version']} off={a['offset_size']} id={a['id_size']} "
                     f"subsongs={a['subsong_count']} align={a['alignment']} subkey={a['subkey']} "
                     f"size={a['file_size']} trailing={a['trailing_bytes']}")
        lines.append(f"{indent}  codecs={a['codec_counts']} ciph={a['ciph_counts']} "
                     f"rates={a['sample_rates']} channels={a['channels']} "
                     f"dur={a.get('duration_seconds_total')}s")
        for s in a["first_subsongs"][:1]:
            if "hca" in s:
                lines.append(f"{indent}  #{s['index']} cue={s['cue_id']} [{s['start']}..{s['end']}) "
                             f"size={s['size']} {_fmt_hca(s['hca'])}")
    else:
        lines.append(f"{indent}{label}: unrecognised blob head={b.get('head_hex')}")
    return lines


def format_summary(report: dict) -> str:
    out: list[str] = []
    out.append("CRIWARE audio probe (read-only)")
    out.append("=" * 60)
    for k, v in report["paths"].items():
        out.append(f"  {k:10s}: {v or '(not found)'}")
    ss = report.get("streaming_sound")
    if ss is not None:
        out.append("")
        out.append("[StreamingAssets/Sound]")
        if ss.get("available") is False:
            out.append("  not available")
        else:
            out.append(f"  files={ss['file_count']} ext={ss['extensions']} inspected={ss['inspected_count']}")
            for item in ss["inspected"]:
                out.extend(_fmt_blob(item | {"file": item["file"]}, "  "))
    bs = report.get("bundle_sounds")
    if bs is not None:
        out.append("")
        out.append("[assetbundle/sounds]")
        if bs.get("available") is False:
            out.append("  not available")
        else:
            out.append(f"  files={bs['file_count']} ext={bs['extensions']} categories={bs['categories']}")
            out.append(f"  units={bs['unit_counts']} sampled={bs['inspected_units']} errors={bs['errors']}")
            for unit in bs["inspected"]:
                out.append(f"  - {unit['category']}: {', '.join(unit['files'])}")
                for blob in unit["blobs"]:
                    out.extend(_fmt_blob(blob, "      "))
    mc = report.get("master_crosswalk")
    if mc is not None:
        out.append("")
        out.append("[Master DB crosswalk]")
        if mc.get("available") is False:
            out.append("  database not available")
        else:
            cat = mc["catalog"]
            out.append(f"  catalog sound entries={cat['sound_entries']} present_on_disk={cat['present_on_disk']} "
                       f"missing_on_disk={cat['missing_on_disk']} "
                       f"on_disk_not_in_catalog={cat['on_disk_not_in_catalog']}")
            out.append(f"  acb cue names indexed={mc.get('cue_names_indexed')} "
                       f"acb bundles read={mc.get('acb_bundles_scanned_for_cues')}")
            for label, c in mc["columns"].items():
                m = c["matched"]
                rate = f"{c['match_rate'] * 100:.1f}%" if c["match_rate"] is not None else "n/a"
                out.append(f"  {label:18s} {c['source']:24s} distinct={c['distinct']:4d} matched={m['any']:4d} "
                           f"missing={c['missing']:4d} ({rate}) "
                           f"[loose={m['loose_streaming']} bundle={m['bundle_on_disk']} "
                           f"catalog={m['catalog']} cue={m['acb_cue']}]")
                if c["unmatched_examples"]:
                    out.append(f"      unmatched e.g.: {', '.join(c['unmatched_examples'])}")
                if c["ignored_placeholders"]:
                    out.append(f"      ignored placeholders: {c['ignored_placeholders']}")
    dp = report.get("decode_probe")
    if dp:
        out.append("")
        out.append("[Decode probe]")
        if dp.get("skipped"):
            out.append(f"  skipped; vgmstream-cli: {dp.get('vgmstream_cli') or 'not on PATH'}")
        else:
            out.append(f"  ffmpeg: {dp.get('ffmpeg_path')} ({dp.get('ffmpeg_version')})")
            out.append(f"  hca decoder listed={dp.get('hca_decoder_listed')} "
                       f"demuxer listed={dp.get('hca_demuxer_listed')} "
                       f"vgmstream-cli={dp.get('vgmstream_cli') or 'not on PATH'}")
            out.append(f"  samples available={dp.get('samples_available')} ciph types={dp.get('ciph_types_available')}")
            for r in dp.get("runs", []):
                out.append(f"  - {r['label']} ciph={r['ciph']} {r.get('channels')}ch {r.get('sample_rate')}Hz "
                           f"exit={r['exit_code']} wav={r['wav_bytes']}B decoded={r['decoded']} "
                           f"stderr='{r['stderr']}'")
            out.append(f"  VERDICT: {dp.get('verdict')}")
    out.append("")
    out.append(f"elapsed: {report['elapsed_seconds']}s")
    return "\n".join(out)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m offline_server.audio_probe",
                                description="Read-only CRIWARE audio inspector / audio-name crosswalk.")
    fmt = p.add_mutually_exclusive_group()
    fmt.add_argument("--summary", action="store_true", help="human-readable report (default)")
    fmt.add_argument("--json", action="store_true", help="emit JSON")
    p.add_argument("--master", action="store_true", help="master DB crosswalk section")
    p.add_argument("--streaming-sound", action="store_true", help="inspect loose StreamingAssets/Sound files")
    p.add_argument("--bundle-sounds", action="store_true", help="sample assetbundle/sounds bundles")
    p.add_argument("--sample-limit", type=int, default=12, help="bounded sample size (default 12)")
    p.add_argument("--no-ffmpeg", action="store_true", help="skip the ffmpeg decode probe")
    p.add_argument("--no-cue-scan", action="store_true",
                   help="crosswalk by file/catalog names only (skip reading ACB cue names)")
    p.add_argument("--db", help="override master DB path (opened read-only)")
    p.add_argument("--streaming-dir", help="override StreamingAssets/Sound path")
    p.add_argument("--bundles-dir", help="override assetbundle/sounds path")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.sample_limit < 1:
        print("--sample-limit must be >= 1", file=sys.stderr)
        return 2
    selected = args.master or args.streaming_sound or args.bundle_sounds
    report = run_probe(
        master=args.master or not selected,
        streaming_sound=args.streaming_sound or not selected,
        bundle_sounds=args.bundle_sounds or not selected,
        sample_limit=args.sample_limit,
        db=args.db, streaming_dir=args.streaming_dir, bundles_dir=args.bundles_dir,
        ffmpeg=not args.no_ffmpeg, cue_scan=not args.no_cue_scan,
    )
    if args.json:
        text = json.dumps(report, indent=2, ensure_ascii=True)
    else:
        text = format_summary(report)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
