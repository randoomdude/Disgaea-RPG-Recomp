"""Bounded readers for the CRI containers used by the local audio bridge."""
from dataclasses import dataclass
from math import isfinite
import struct


_TYPES = tuple(struct.Struct(">" + fmt) for fmt in
               ("B", "b", "H", "h", "I", "i", "Q", "q", "f", "d", "I", "II", "16s"))


def parse_utf(buf: bytes, *, max_depth: int = 4) -> list[dict]:
    """Read @UTF tables. Data cells contain bytes or recursively decoded rows."""
    if not isinstance(buf, bytes) or not isinstance(max_depth, int) or max_depth < 0:
        raise ValueError("invalid UTF input or depth")
    # Include repeated references and zero-width rows in the allocation budget.
    cells = 1_000_000
    payload = 128 << 20

    def table(data, depth):
        nonlocal cells
        if depth > min(max_depth, 4) or len(data) < 32 or data[:4] != b"@UTF":
            raise ValueError("invalid or too deeply nested @UTF")
        size, _, enc, rows, strings, blobs, name, count, width, n = struct.unpack_from(
            ">IBBHIIIHHI", data, 4)
        rows, strings, blobs, end = rows + 8, strings + 8, blobs + 8, size + 8
        cells -= max(1, count) * max(1, n)
        if (enc > 1 or cells < 0 or n > 200_000 or
                not 32 <= rows <= rows + n * width <= strings <= blobs <= end <= len(data)):
            raise ValueError("invalid @UTF layout")

        def string(off):
            nonlocal payload
            start = strings + off
            stop = data.find(b"\0", start, blobs)
            if stop < 0 or stop - start > payload:
                raise ValueError("invalid @UTF string")
            payload -= stop - start
            return data[start:stop].decode("utf-8" if enc else "shift_jis")

        def value(kind, pos):
            nonlocal payload
            fields = _TYPES[kind].unpack_from(data, pos)
            if kind == 10:
                return string(fields[0])
            if kind == 11:
                offset, length = fields
                start = blobs + offset
                if start + length > end or length > payload:
                    raise ValueError("invalid @UTF blob")
                payload -= length
                raw = data[start:start + length]
                return table(raw, depth + 1) if raw.startswith(b"@UTF") else raw
            return fields[0]

        string(name)
        pos, used = 32, 0
        defaults, dynamic = {}, []
        for _ in range(count):
            if pos + 5 > rows:
                raise ValueError("truncated @UTF schema")
            flags, key = struct.unpack_from(">BI", data, pos)
            pos += 5
            storage, kind = divmod(flags, 16)
            key = string(key)
            if kind >= len(_TYPES) or storage not in (1, 3, 5) or key in defaults:
                raise ValueError("invalid @UTF column")
            size = _TYPES[kind].size
            defaults[key] = {10: "", 11: b"", 12: bytes(16)}.get(kind, 0)
            if storage == 3:
                if pos + size > rows:
                    raise ValueError("truncated @UTF constant")
                defaults[key] = value(kind, pos)
                pos += size
            elif storage == 5:
                dynamic.append((key, kind, used))
                used += size
        if used > width:
            raise ValueError("invalid @UTF row width")
        result = []
        for i in range(n):
            row = defaults.copy()
            for key, kind, offset in dynamic:
                row[key] = value(kind, rows + i * width + offset)
            result.append(row)
        return result

    return table(buf, 0)


def parse_afs2(buf: bytes) -> list[tuple[int, int, int]]:
    """Return archive IDs, aligned starts and exact byte lengths in file order."""
    if not isinstance(buf, bytes) or len(buf) < 16 or buf[:4] != b"AFS2":
        raise ValueError("invalid AFS2 header")
    version, width, id_size, count, alignment = struct.unpack_from("<BBHIH", buf, 4)
    offsets = 16 + count * id_size
    end = offsets + (count + 1) * width
    if (version not in (1, 2) or width not in (2, 4, 8) or id_size not in (1, 2, 4, 8)
            or not alignment or count > 1_000_000 or end > len(buf)):
        raise ValueError("invalid AFS2 directory")
    start = int.from_bytes(buf[offsets:offsets + width], "little")
    if not end <= start <= len(buf):
        raise ValueError("invalid AFS2 data offset")
    seen = set()
    entries = []
    for i in range(count):
        pos = 16 + i * id_size
        ident = int.from_bytes(buf[pos:pos + id_size], "little")
        if ident in seen:
            raise ValueError("duplicate AFS2 ID")
        seen.add(ident)
        start += -start % alignment
        offsets += width
        stop = int.from_bytes(buf[offsets:offsets + width], "little")
        if not start <= stop <= len(buf):
            raise ValueError("invalid AFS2 entry bounds")
        entries.append((ident, start, stop - start))
        start = stop
    return entries


@dataclass(frozen=True)
class HcaInfo:
    version: int
    channels: int
    sample_rate: int
    frame_count: int
    encoder_delay: int
    encoder_padding: int
    loop_start_frame: int = 0
    loop_end_frame: int = 0
    loop_start_delay: int = 0
    loop_end_padding: int = 0
    ciph: int = 0
    has_loop: bool = False

    def loop_seconds(self, decoded_duration: float) -> tuple[float, float] | None:
        if not self.has_loop or self.sample_rate <= 0 or not isfinite(decoded_duration):
            return None
        start = (1024 * self.loop_start_frame + self.loop_start_delay - self.encoder_delay)
        end = (1024 * (self.loop_end_frame + 1) - self.loop_end_padding - self.encoder_delay)
        start, end = start / self.sample_rate, end / self.sample_rate
        if 0 <= start < end <= decoded_duration:
            return start, end
        return None


class EncryptedHcaError(ValueError):
    """Stop lookup without trying another source for this cue."""


def parse_hca_header(buf: bytes) -> HcaInfo:
    """Read only unencrypted HCA. High bits are ignored on chunk tags only."""
    def tag(pos):
        return bytes(c & 127 for c in buf[pos:pos + 4])

    if not isinstance(buf, bytes) or len(buf) < 8 or tag(0) != b"HCA\0":
        raise ValueError("invalid HCA header")
    version, end = struct.unpack_from(">HH", buf, 4)
    if not 24 <= end <= len(buf) or tag(8) != b"fmt\0":
        raise ValueError("invalid HCA format")
    packed, frames, delay, padding = struct.unpack_from(">IIHH", buf, 12)
    channels, rate = packed >> 24, packed & 0xffffff
    sizes = {b"comp": 16, b"dec\0": 12, b"vbr\0": 8, b"ath\0": 6,
             b"loop": 16, b"ciph": 6, b"rva\0": 8}
    pos, loop = 24, None
    descriptors = 0
    while pos + 4 <= end:
        key = tag(pos)
        if key in (b"pad\0", bytes(4)):
            break
        if key == b"comm":
            if pos + 5 > end or pos + 5 + buf[pos + 4] > end:
                raise ValueError("truncated HCA comment")
            break
        if key not in sizes or pos + sizes[key] > end:
            raise ValueError("unknown or truncated HCA chunk")
        if key == b"ciph" and buf[pos + 4:pos + 6] != b"\0\0":
            raise EncryptedHcaError("encrypted HCA is unsupported")
        if key in (b"comp", b"dec\0"):
            descriptors += 1
        if key == b"loop":
            loop = struct.unpack_from(">IIHH", buf, pos + 4)
        pos += sizes[key]
    if descriptors != 1 or tag(24) not in (b"comp", b"dec\0"):
        raise ValueError("invalid HCA compression descriptor")
    if not channels or not rate or not frames or delay + padding >= frames * 1024:
        raise ValueError("invalid HCA dimensions")
    frame_size = struct.unpack_from(">H", buf, 28)[0]
    if frame_size and frames * frame_size > len(buf) - end:
        raise ValueError("truncated HCA frames")
    return HcaInfo(version, channels, rate, frames, delay, padding, *(loop or ()),
                   has_loop=loop is not None)


@dataclass(frozen=True)
class CueRef:
    cue_name: str
    encode_type: int
    streaming: bool
    awb_id: int
    embedded_awb: bytes | None


def _entry(root, table, index):
    rows = root.get(table)
    if not isinstance(rows, list) or not isinstance(index, int) or not 0 <= index < len(rows):
        raise ValueError(f"invalid {table} reference")
    return rows[index]


def _root(acb_bytes):
    rows = parse_utf(acb_bytes)
    if len(rows) != 1:
        raise ValueError("invalid ACB header")
    return rows[0]


def _names(root):
    names = root.get("CueNameTable")
    if not isinstance(names, list) or any(not isinstance(r.get("CueName"), str) for r in names):
        raise ValueError("invalid CueNameTable")
    return names


def list_cues(acb_bytes: bytes) -> list[str]:
    return [r["CueName"] for r in _names(_root(acb_bytes))]


def _track_reference(root, sequence):
    tracks = sequence.get("TrackIndex")
    # Some shortened/pitched SE variants only trigger another cue on this sheet.
    # Follow its ID for the base waveform, without emulating CRI mixer commands.
    if tracks == b"" and sequence.get("NumActionTracks"):
        action = _entry(root, "ActionTrackTable", sequence.get("ActionTrackStartIndex"))
        target = action.get("TargetId")
        if (action.get("TargetType") == 1 and isinstance(target, int)
                and action.get("TargetAcbName") == root.get("Name")):
            for cue in root["CueTable"]:
                if cue.get("CueId") == target:
                    return cue.get("ReferenceType"), cue.get("ReferenceIndex")
        raise ValueError("unresolved action track")
    if not isinstance(tracks, bytes) or len(tracks) < 2:
        raise ValueError("missing sequence track")
    track = _entry(root, "TrackTable", int.from_bytes(tracks[:2], "big"))
    table = "TrackEventTable" if root.get("TrackEventTable") else "CommandTable"
    command = _entry(root, table, track.get("EventIndex")).get("Command")
    pos = 0
    while isinstance(command, bytes) and pos + 3 <= len(command):
        opcode, length = struct.unpack_from(">HB", command, pos)
        pos += 3
        if pos + length > len(command):
            raise ValueError("truncated track command")
        if opcode in (2000, 2003) and length >= 4:
            return struct.unpack_from(">HH", command, pos)
        pos += length
    raise ValueError("missing note event")


def resolve_cue(acb_bytes: bytes, cue_name: str) -> CueRef:
    """Select the first track/variant and follow references to its AWB ID."""
    root = _root(acb_bytes)
    index = next((r.get("CueIndex") for r in _names(root) if r["CueName"] == cue_name), None)
    cue = _entry(root, "CueTable", index)
    kind, index = cue.get("ReferenceType"), cue.get("ReferenceIndex")
    for _ in range(32):
        if kind == 1:
            wave = _entry(root, "WaveformTable", index)
            streaming = wave.get("Streaming")
            codec = wave.get("EncodeType")
            key = "StreamAwbId" if streaming else "MemoryAwbId"
            ident = wave.get(key, wave.get("Id"))
            if (streaming not in (0, 1, 2) or not isinstance(codec, int)
                    or not isinstance(ident, int) or ident < 0 or ident == 65535):
                raise ValueError("invalid waveform")
            embedded = None if streaming else root.get("AwbFile")
            if not streaming and not isinstance(embedded, bytes):
                raise ValueError("missing memory AWB")
            return CueRef(cue_name, codec, bool(streaming), ident, embedded)
        if kind == 2:
            items = _entry(root, "SynthTable", index).get("ReferenceItems")
            if not isinstance(items, bytes) or len(items) < 4 or len(items) % 4:
                raise ValueError("invalid synth references")
            kind, index = struct.unpack_from(">HH", items)
        elif kind == 3:
            kind, index = _track_reference(root, _entry(root, "SequenceTable", index))
        else:
            raise ValueError("unsupported cue reference")
    raise ValueError("cyclic or too deeply nested cue")
