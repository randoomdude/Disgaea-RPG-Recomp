"""Build and verify the standalone UnityFS and CRI metadata readers."""
import ast
from collections import Counter
from contextlib import closing
from hashlib import sha256
import getpass
import gzip
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import uuid


def _definitions(module, *names, **dependencies):
    path = Path(__file__).with_name(module + '.py')
    tree = ast.parse(path.read_bytes(), filename=str(path))
    found = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            found[node.name] = node
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            found[node.targets[0].id] = node
    tree.body = [found[name] for name in names]
    scope = dict(__name__=module, **dependencies)
    exec(compile(tree, str(path), 'exec'), scope)
    return SimpleNamespace(**{name: scope[name] for name in names})


filters = _definitions('metadata_extract', 'EXCLUDED', 'SENSITIVE', re=re)
locations = _definitions('compare_dmm', 'DEFAULT_CACHE', 'OUT', Path=Path)
catalog_def = _definitions('snapshot', 'CATALOG', 'catalog_from', gzip=gzip, json=json)
publish_atomic_set = _definitions('recover_media_and_ui', 'publish_atomic_set',
                                  Path=Path, uuid=uuid).publish_atomic_set
VERSION = '4.6.4'
TEMPLATES = Path(__file__).resolve().parent / 'recovery_templates'
STREAMING = Path.home() / 'DisgaeaRPG/DisgaeaRPG_Data/StreamingAssets'
EXTRA_SENSITIVE = re.compile(r'key|sign|cert|license|crypt', re.I)
PATH_PATTERN = re.compile(
    r'[a-z]:[/\\]|\\\\[^\\/\s]+|(?<![\w.])/(?:[^\s]|$)|'
    r'/(?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    r'private|volumes|system|applications|library)(?:/|$)', re.I)


def validate_text(value, usernames=None):
    if not isinstance(value, str):
        raise TypeError('Expected text')
    if (PATH_PATTERN.search(value) or filters.EXCLUDED.search(value) or
            filters.SENSITIVE.search(value) or EXTRA_SENSITIVE.search(value)):
        raise ValueError('Disallowed text')
    if usernames is None:
        try:
            username = getpass.getuser()
        except Exception:
            username = ''
        usernames = {os.environ.get('USERNAME', ''), os.environ.get('USER', ''),
                     username, Path.home().name}
    for name in usernames:
        if not name:
            continue
        escaped = re.escape(name)
        pattern = escaped if len(name) >= 3 else rf'(?<![^\W_]){escaped}(?![^\W_])'
        if re.search(pattern, value, re.I):
            raise ValueError('Disallowed text')


def validate_json(value, usernames=None):
    # Repeated fields and values share a validation result only within this document.
    seen = set()

    def check(text):
        if text not in seen:
            validate_text(text, usernames)
            seen.add(text)

    def visit(value):
        if isinstance(value, dict):
            for name, child in value.items():
                if not isinstance(name, str):
                    raise TypeError('Expected JSON object name')
                if name != 'dll_sha256':
                    check(name)
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
        elif isinstance(value, str):
            check(value)
        elif value is not None and not isinstance(value, (int, float, bool)):
            raise TypeError('Expected JSON value')

    visit(value)


def read_pins(out=None, cache=None, metadata=None):
    out = Path(out) if out is not None else locations.OUT
    cache = Path(cache) if cache is not None else locations.DEFAULT_CACHE
    metadata = Path(metadata) if metadata is not None else (
        Path.home() / 'DisgaeaRPG/DisgaeaRPG_Data/il2cpp_data/Metadata/global-metadata.dat')
    paths = {'code': out / 'code.json', 'catalog': cache / catalog_def.CATALOG,
             'metadata': metadata, 'summary': out / 'recovery/audio_video_summary.json',
             'database': out / 'recovery/audio_video.sqlite3'}
    data = {name: path.read_bytes() for name, path in paths.items()}
    pins = {name: sha256(blob).hexdigest() for name, blob in data.items()}
    code, summary = json.loads(data['code']), json.loads(data['summary'])
    if (code.get('version') != VERSION or code.get('dmm_catalog') != pins['catalog']
            or code.get('dmm_metadata_sha256') != pins['metadata']
            or summary.get('version') != VERSION or summary.get('catalog') != pins['catalog']
            or summary.get('errors') != []):
        raise ValueError('Audio snapshot pin mismatch')
    with closing(sqlite3.connect(':memory:')) as db:
        db.deserialize(data['database'])
        db.execute('PRAGMA query_only=ON')
        if (db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                or db.execute('SELECT catalog, version FROM source').fetchall()
                != [(pins['catalog'], VERSION)]):
            raise ValueError('Audio database pin or integrity mismatch')
    pins['assets'] = _digest(out / 'recovery/assets.sqlite3')
    return pins


UNITY_FS = r'''using System.Buffers.Binary;
using System.Text;
using static Recovered.AudioRuntime.Fields;

namespace Recovered.AudioRuntime;

public sealed record TextAsset(string Name, ReadOnlyMemory<byte> Script);

public static class UnityFsReader
{
    const int Limit = 64 << 20;
    static readonly Encoding Utf8 = new UTF8Encoding(false, true);

    ref struct Cursor
    {
        readonly ReadOnlySpan<byte> data;
        public int Pos { get; private set; }
        public int Remaining => data.Length - Pos;
        public Cursor(ReadOnlySpan<byte> bytes) { data = bytes; Pos = 0; }
        public ReadOnlySpan<byte> Take(int n)
        {
            Require(n >= 0 && n <= Remaining);
            var result = data.Slice(Pos, n);
            Pos += n;
            return result;
        }
        public int Byte() => Take(1)[0];
        public int Big() => BinaryPrimitives.ReadInt32BigEndian(Take(4));
        public long Big64() => BinaryPrimitives.ReadInt64BigEndian(Take(8));
        public int Little() => BinaryPrimitives.ReadInt32LittleEndian(Take(4));
        public long Little64() => BinaryPrimitives.ReadInt64LittleEndian(Take(8));
        public void Align(int n) => Take(-Pos & (n - 1));
        public string CString()
        {
            int n = data[Pos..].IndexOf((byte)0);
            Require(n >= 0 && n <= 4096);
            return Utf8.GetString(Take(n + 1)[..n]);
        }
    }

    static int Length(ref Cursor input, int part, int room)
    {
        int n = part;
        Require(n <= room);
        if (part == 15)
        {
            int extra;
            do
            {
                extra = input.Byte();
                Require(extra <= room - n);
                n += extra;
            } while (extra == 255);
        }
        return n;
    }

    public static void DecodeLz4(ReadOnlySpan<byte> src, Span<byte> dst)
    {
        var input = new Cursor(src);
        int pos = 0;
        while (true)
        {
            int control = input.Byte();
            int n = Length(ref input, control >> 4, dst.Length - pos);
            input.Take(n).CopyTo(dst[pos..]);
            pos += n;
            if (input.Remaining == 0)
            {
                Require(pos == dst.Length);
                return;
            }
            int distance = BinaryPrimitives.ReadUInt16LittleEndian(input.Take(2));
            Require(distance > 0 && distance <= pos);
            n = 4 + Length(ref input, control & 15, dst.Length - pos - 4);
            for (int i = 0; i < n; i++, pos++) dst[pos] = dst[pos - distance];
        }
    }

    static void Decode(ReadOnlySpan<byte> src, Span<byte> dst, int flags)
    {
        int mode = flags & 63;
        if (mode == 0)
        {
            Require(src.Length == dst.Length);
            src.CopyTo(dst);
        }
        else
        {
            Require(mode is 2 or 3);
            DecodeLz4(src, dst);
        }
    }

    public static TextAsset Read(string path)
    {
        using var file = File.OpenRead(path);
        Require(file.Length is > 0 and <= Limit);
        using var reader = new BinaryReader(file);
        var bytes = reader.ReadBytes((int)file.Length);
        var h = new Cursor(bytes);
        Require(h.CString() == "UnityFS" && h.Big() is 7 or 8);
        h.CString();
        h.CString();
        Require(h.Big64() == bytes.Length);
        int packed = h.Big(), raw = h.Big(), flags = h.Big();
        h.Align(16);
        Require((flags & ~0x2ff) == 0 && (flags & 64) != 0 &&
            packed > 0 && packed <= h.Remaining && raw is > 0 and <= (4 << 20));
        bool atEnd = (flags & 128) != 0;
        var info = new byte[raw];
        Decode(atEnd ? bytes.AsSpan(bytes.Length - packed) : h.Take(packed), info, flags);
        if ((flags & 512) != 0) h.Align(16);
        var blocks = new Cursor(info);
        blocks.Take(16);
        int count = blocks.Big();
        Require(count > 0 && count <= blocks.Remaining / 10);
        var sizes = new (int Raw, int Packed, int Mode)[count];
        int total = 0, available = h.Remaining - (atEnd ? packed : 0);
        for (int i = 0; i < count; i++)
        {
            int n = blocks.Big(), m = blocks.Big();
            Require(n > 0 && n <= Limit - total && m > 0 && m <= available);
            sizes[i] = (n, m, U16(blocks.Take(2), 0));
            total += n;
            available -= m;
        }
        Require(available == 0 && blocks.Big() == 1);
        long start = blocks.Big64(), length = blocks.Big64();
        Require(start >= 0 && length > 0 && length <= total && start <= total - length);
        blocks.Take(4);
        blocks.CString();
        Require(blocks.Remaining == 0);
        var data = new byte[total];
        int pos = 0;
        foreach (var b in sizes)
        {
            Decode(h.Take(b.Packed), data.AsSpan(pos, b.Raw), b.Mode);
            pos += b.Raw;
        }
        return Serialized(data.AsMemory((int)start, (int)length));
    }

    static TextAsset Serialized(ReadOnlyMemory<byte> file)
    {
        var h = new Cursor(file.Span);
        h.Take(8);
        Require(h.Big() == 22);
        h.Take(4);
        Require(h.Byte() == 0);
        h.Take(3);
        int length = h.Big();
        Require(h.Big64() == file.Length);
        long offset = h.Big64();
        h.Take(8);
        Require(length > 0 && offset >= 48L + length && offset <= file.Length);
        var meta = new Cursor(h.Take(length));
        meta.CString();
        meta.Take(4);
        int tree = meta.Byte(), count = meta.Little();
        Require(tree <= 1 && count > 0 && count <= meta.Remaining / 23);
        var classes = new int[count];
        for (int i = 0; i < count; i++)
        {
            classes[i] = meta.Little();
            meta.Take(3);
            if (classes[i] == 114) meta.Take(16);
            meta.Take(16);
            if (tree == 0) continue;
            int nodes = meta.Little(), strings = meta.Little();
            Require(nodes >= 0 && nodes <= meta.Remaining / 32);
            meta.Take(nodes * 32);
            meta.Take(strings);
            int deps = meta.Little();
            Require(deps >= 0 && deps <= meta.Remaining / 4);
            meta.Take(deps * 4);
        }
        int objects = meta.Little();
        Require(objects > 0 && objects <= meta.Remaining / 24);
        TextAsset result = null;
        for (int i = 0; i < objects; i++)
        {
            meta.Align(4);
            meta.Little64();
            long start = meta.Little64();
            int size = meta.Little(), type = meta.Little();
            Require(type >= 0 && type < count && start >= 0 && size >= 0 &&
                    start <= file.Length - offset - size);
            if (classes[type] == 142) continue;
            Require(classes[type] == 49 && result == null);
            var obj = file.Slice((int)(offset + start), size);
            var text = new Cursor(obj.Span);
            int nameSize = text.Little();
            Require(nameSize is > 0 and <= 4096);
            string name = Utf8.GetString(text.Take(nameSize));
            text.Align(4);
            int n = text.Little();
            Require(n >= 0 && n <= text.Remaining && text.Remaining - n <= 3);
            result = new(name, obj.Slice(text.Pos, n));
        }
        return result ?? throw new InvalidDataException("Missing TextAsset");
    }
}
'''


CRI_FORMATS = r'''using System.Buffers.Binary;
using System.Globalization;
using System.Text;
using static Recovered.AudioRuntime.Fields;

namespace Recovered.AudioRuntime;

internal static class Fields
{
    internal static void Require(bool ok)
    {
        if (!ok) throw new InvalidDataException("Invalid container structure");
    }

    internal static int U16(ReadOnlySpan<byte> data, int pos) =>
        BinaryPrimitives.ReadUInt16BigEndian(data[pos..]);
    internal static uint U32(ReadOnlySpan<byte> data, int pos) =>
        BinaryPrimitives.ReadUInt32BigEndian(data[pos..]);

    internal static long Number(this Dictionary<string, object> row, string name)
    {
        Require(row.TryGetValue(name, out var value) &&
            value is byte or sbyte or ushort or short or uint or int or ulong or long);
        return Convert.ToInt64(value);
    }

    internal static ReadOnlyMemory<byte> Blob(this Dictionary<string, object> row, string name) =>
        row.TryGetValue(name, out var value) && value is ReadOnlyMemory<byte> data
            ? data : throw new InvalidDataException("Missing binary field");

    internal static string Text(this Dictionary<string, object> row, string name) =>
        row.TryGetValue(name, out var value) && value is string s
            ? s : throw new InvalidDataException("Missing text field");

    internal static string SimpleName(string s)
    {
        var name = s[(Math.Max(s.LastIndexOf((char)47), s.LastIndexOf((char)92)) + 1)..];
        Require(name.Length > 0 && name != "." && name != ".." &&
            !name.Contains(':') && !name.Any(char.IsControl));
        return name;
    }

    internal static double Ratio(long n, long d)
    {
        Require(d > 0);
        var culture = CultureInfo.InvariantCulture;
        return double.Parse(((double)n / d).ToString("F6", culture), culture);
    }
}

public sealed class UtfTable
{
    static readonly int[] Sizes = { 1, 1, 2, 2, 4, 4, 8, 8, 4, 8, 4, 8, 16 };
    readonly ReadOnlyMemory<byte> data;
    readonly int strings, blobs, end;
    readonly Encoding encoding;
    int stringBudget = 128 << 20;
    public string Name { get; }
    public List<Dictionary<string, object>> Rows { get; } = new();
    public Dictionary<string, object> SingleRow =>
        Rows.Count == 1 ? Rows[0] : throw new InvalidDataException("Expected one row");

    static UtfTable() => Encoding.RegisterProvider(CodePagesEncodingProvider.Instance);

    public UtfTable(ReadOnlyMemory<byte> source)
    {
        data = source;
        var b = data.Span;
        Require(b.Length >= 32 && U32(b, 0) == 0x40555446 && b[9] <= 1);
        encoding = b[9] == 1 ? new UTF8Encoding(false, true) :
            Encoding.GetEncoding(932, EncoderFallback.ExceptionFallback, DecoderFallback.ExceptionFallback);
        int rows = 8 + U16(b, 10), columns = U16(b, 24), width = U16(b, 26);
        uint count = U32(b, 28);
        Require(U32(b, 4) <= b.Length - 8 && U32(b, 16) <= U32(b, 4) &&
                U32(b, 12) <= U32(b, 16));
        end = 8 + (int)U32(b, 4);
        strings = 8 + (int)U32(b, 12);
        blobs = 8 + (int)U32(b, 16);
        Require(rows >= 32 && rows + (long)count * width <= strings &&
                count <= 200000 && (long)columns * count <= 1000000);
        Name = ReadString(U32(b, 20));
        var defaults = new Dictionary<string, object>();
        var dynamicFields = new List<(string Name, int Kind, int Offset)>();
        int p = 32, used = 0;
        for (int i = 0; i < columns; i++)
        {
            Require(p + 5 <= rows);
            int storage = b[p] & 0xf0, kind = b[p] & 15;
            Require(kind < Sizes.Length && storage is 0x10 or 0x30 or 0x50);
            string name = ReadString(U32(b, p + 1));
            p += 5;
            int size = Sizes[kind];
            object value = kind switch {
                0 => (byte)0, 1 => (sbyte)0, 2 => (ushort)0, 3 => (short)0,
                4 => 0u, 5 => 0, 6 => 0ul, 7 => 0L, 8 => 0f, 9 => 0d,
                10 => "", 11 => ReadOnlyMemory<byte>.Empty, _ => new ReadOnlyMemory<byte>(new byte[16])
            };
            if (storage == 0x30)
            {
                Require(p + size <= rows);
                value = ReadValue(kind, p);
                p += size;
            }
            if (storage == 0x50)
            {
                dynamicFields.Add((name, kind, used));
                used += size;
            }
            Require(defaults.TryAdd(name, value));
        }
        Require(used <= width);
        for (int i = 0; i < count; i++)
        {
            var row = new Dictionary<string, object>(defaults);
            foreach (var col in dynamicFields)
                row[col.Name] = ReadValue(col.Kind, rows + i * width + col.Offset);
            Rows.Add(row);
        }
    }

    string ReadString(uint offset)
    {
        Require(offset < blobs - strings);
        int start = strings + (int)offset;
        var text = data.Span[start..blobs];
        int n = text.IndexOf((byte)0);
        Require(n >= 0 && n <= stringBudget);
        stringBudget -= n;
        return encoding.GetString(text[..n]);
    }

    object ReadValue(int kind, int p)
    {
        var b = data.Span[p..];
        if (kind == 11)
        {
            uint offset = U32(b, 0), length = U32(b, 4);
            Require((long)offset + length <= end - blobs);
            return data.Slice(blobs + (int)offset, (int)length);
        }
        return kind switch {
            0 => b[0], 1 => (sbyte)b[0],
            2 => BinaryPrimitives.ReadUInt16BigEndian(b), 3 => BinaryPrimitives.ReadInt16BigEndian(b),
            4 => U32(b, 0), 5 => BinaryPrimitives.ReadInt32BigEndian(b),
            6 => BinaryPrimitives.ReadUInt64BigEndian(b), 7 => BinaryPrimitives.ReadInt64BigEndian(b),
            8 => BinaryPrimitives.ReadSingleBigEndian(b), 9 => BinaryPrimitives.ReadDoubleBigEndian(b),
            10 => ReadString(U32(b, 0)), 12 => data.Slice(p, 16),
            _ => throw new InvalidDataException()
        };
    }
}

public sealed record AcfTable(string Name, int Count, string[] Columns);

public sealed class AcfReader
{
    public string Name { get; }
    public string Version { get; }
    public List<AcfTable> Tables { get; } = new();

    public AcfReader(ReadOnlyMemory<byte> data)
    {
        var root = new UtfTable(data);
        var row = root.SingleRow;
        Name = SimpleName(row.Text("Name"));
        Version = (row.GetValueOrDefault("VersionString") as string)?.Trim();
        if (string.IsNullOrEmpty(Version)) Version = row.Number("Version").ToString();
        Add("__root__", root);
        foreach (string name in Tables[0].Columns)
            if (row[name] is ReadOnlyMemory<byte> sub && sub.Length >= 4 &&
                U32(sub.Span, 0) == 0x40555446)
                Add(name, new UtfTable(sub));
    }

    static IEnumerable<string> ColumnNames(Dictionary<string, object> row)
    {
        foreach (var (name, _) in row) yield return name;
    }

    void Add(string name, UtfTable table)
    {
        var columns = table.Rows.Count == 0 ? Array.Empty<string>() :
            ColumnNames(table.Rows[0]).OrderBy(s => s, StringComparer.Ordinal).ToArray();
        Tables.Add(new(name, table.Rows.Count, columns));
    }
}

public sealed record HcaInfo(int Version, int Channels, int Rate, uint Frames, int FrameSize,
    long Samples, long? LoopStart, long? LoopEnd, int Ciph)
{
    public double Duration => Ratio(Samples, Rate);
}

public static class HcaHeaderReader
{
    static void VerifyCrc(ReadOnlySpan<byte> data)
    {
        int crc = 0;
        foreach (byte value in data[..^2])
        {
            crc ^= value << 8;
            for (int bit = 0; bit < 8; bit++)
                crc = ((crc << 1) ^ ((crc & 0x8000) != 0 ? 0x8005 : 0)) & 65535;
        }
        if (crc != U16(data, data.Length - 2)) throw new InvalidDataException("Invalid HCA CRC");
    }

    public static void VerifyFrame(ReadOnlySpan<byte> data, int size)
    {
        Require(data.Length == size && size >= 4 && U16(data, 0) == 0xffff);
        VerifyCrc(data);
    }

    static uint Tag(ReadOnlySpan<byte> data, int p) => U32(data, p) & 0x7f7f7f7f;

    public static HcaInfo Read(ReadOnlySpan<byte> data, bool headerOnly = false)
    {
        Require(data.Length >= 24 && Tag(data, 0) == 0x48434100 && Tag(data, 8) == 0x666d7400);
        int headerSize = U16(data, 6), channels = data[12], rate = (int)(U32(data, 12) & 0xffffff);
        uint frames = U32(data, 16);
        int delay = U16(data, 20), padding = U16(data, 22);
        long samples = frames * 1024L - delay - padding;
        Require(headerSize >= 36 && headerSize <= data.Length && channels > 0 && rate > 0 && samples > 0);
        VerifyCrc(data[..headerSize]);
        int end = headerSize - 2;
        long? start = null, stop = null;
        int frameSize = -1, ciph = 0;
        for (int p = 24; p + 4 <= end;)
        {
            uint tag = Tag(data, p);
            if (tag is 0 or 0x70616400) break;
            string name = Encoding.ASCII.GetString(new[] {
                (byte)(tag >> 24), (byte)(tag >> 16), (byte)(tag >> 8), (byte)tag
            });
            int size = name switch {
                "comp" or "loop" => 16, "dec\0" => 12, "ath\0" or "ciph" => 6,
                "vbr\0" or "rva\0" => 8, "comm" when p + 5 <= end => 5 + data[p + 4],
                _ => throw new InvalidDataException("Unknown HCA field")
            };
            Require(p + size <= end);
            if (name is "comp" or "dec\0")
            {
                Require(p == 24);
                frameSize = U16(data, p + 4);
            }
            if (name == "ciph")
            {
                ciph = U16(data, p + 4);
                if (ciph != 0) throw new InvalidDataException("Unsupported HCA ciph");
            }
            if (name == "loop")
            {
                Require(start == null);
                start = Math.Max(0, U32(data, p + 4) * 1024L + U16(data, p + 12) - delay);
                stop = Math.Max(0, (U32(data, p + 8) + 1L) * 1024 - U16(data, p + 14) - delay);
            }
            p += size;
        }
        Require(frameSize >= 0 && (headerOnly || frames * (long)frameSize <= data.Length - headerSize));
        return new(U16(data, 4), channels, rate, frames, frameSize, samples, start, stop, ciph);
    }
}

public sealed record Wave(long Id, int Offset, int Size, HcaInfo Info);
public sealed record Archive(int Version, int Alignment, int Size, Dictionary<long, Wave> Entries);

public sealed class AcbAwbReader
{
    public string Name { get; }
    public long Version { get; }
    public List<string> Cues { get; } = new();
    public int WaveformCount { get; }
    public Archive Embedded { get; }
    public Archive External { get; }

    public AcbAwbReader(ReadOnlyMemory<byte> acb, ReadOnlyMemory<byte> awb = default)
    {
        var root = new UtfTable(acb).SingleRow;
        Name = SimpleName(root.Text("Name"));
        Version = root.Number("Version");
        var cues = new UtfTable(root.Blob("CueTable")).Rows;
        foreach (var row in new UtfTable(root.Blob("CueNameTable")).Rows)
        {
            long pos = row.Number("CueIndex");
            Require(pos >= 0 && pos < cues.Count);
            Cues.Add(SimpleName(row.Text("CueName")));
        }
        if (root.GetValueOrDefault("AwbFile") is ReadOnlyMemory<byte> embedded && !embedded.IsEmpty)
            Embedded = ReadArchive(embedded.Span);
        if (!awb.IsEmpty) External = ReadArchive(awb.Span);
        Require(Embedded != null || External != null);
        var table = root.Blob("WaveformTable");
        if (table.IsEmpty) return;
        var waves = new UtfTable(table).Rows;
        WaveformCount = waves.Count;
        foreach (var row in waves)
        {
            bool stream = row.Number("Streaming") != 0;
            var bank = stream ? External : Embedded;
            string field = stream ? "StreamAwbId" : "MemoryAwbId";
            long id = row.Number(row.TryGetValue(field, out _) ? field : "Id");
            Require(bank != null && bank.Entries.TryGetValue(id, out _));
        }
    }

    static long Little(ReadOnlySpan<byte> b, int p, int width) => width switch {
        1 => b[p], 2 => BinaryPrimitives.ReadUInt16LittleEndian(b[p..]),
        4 => BinaryPrimitives.ReadUInt32LittleEndian(b[p..]),
        8 => BinaryPrimitives.ReadInt64LittleEndian(b[p..]),
        _ => throw new InvalidDataException()
    };

    public static Archive ReadArchive(ReadOnlySpan<byte> b)
    {
        Require(b.Length >= 16 && U32(b, 0) == 0x41465332 && b[4] is 1 or 2);
        int width = b[5], idSize = (int)Little(b, 6, 2), align = (int)Little(b, 12, 2);
        long count = Little(b, 8, 4);
        Require(width is 2 or 4 && idSize is 1 or 2 or 4 or 8 && align > 0 && count <= 1000000);
        int p = 16 + (int)count * idSize, end = p + ((int)count + 1) * width;
        Require(end <= b.Length);
        long start = Little(b, p, width);
        Require(start >= end && start <= b.Length);
        var entries = new Dictionary<long, Wave>();
        for (int i = 0; i < count; i++)
        {
            long id = Little(b, 16 + i * idSize, idSize);
            p += width;
            start = (start + align - 1) / align * align;
            long stop = Little(b, p, width);
            Require(id >= 0 && start < stop && stop <= b.Length);
            int length = (int)(stop - start);
            var info = HcaHeaderReader.Read(b.Slice((int)start, length));
            Require(entries.TryAdd(id, new(id, (int)start, length, info)));
            start = stop;
        }
        return new(b[4], align, b.Length, entries);
    }
}

public sealed record UsmStream(string filename, long filesize, long stmid, long chno,
    long minchk, long minbuf, long avbps, long fmtver);
public sealed record UsmGroup(string magic, int data_type, int chunk_count, long total_bytes);
public sealed record Video(long Width, long Height, long Codec, long Frames, long Numerator, long Denominator)
{
    public double Fps => Ratio(Numerator, Denominator);
}
public sealed record Audio(long Codec, long Rate, long Channels, long Samples)
{
    public double Duration => Ratio(Samples, Rate);
}

public sealed class Vp9Reader
{
    public int Intra { get; private set; }
    public int Inter { get; private set; }
    public int Frames => Intra + Inter;
    public int Width { get; private set; }
    public int Height { get; private set; }
    int refs;

    ref struct Bits
    {
        readonly ReadOnlySpan<byte> data;
        int pos;
        public Bits(ReadOnlySpan<byte> src) { data = src; pos = 0; }
        public int Read(int n)
        {
            int value = 0;
            while (n-- > 0)
            {
                Require(pos / 8 < data.Length);
                value = (value << 1) | ((data[pos / 8] >> (7 - pos % 8)) & 1);
                pos++;
            }
            return value;
        }
    }

    static void Color(ref Bits b, int profile)
    {
        if (profile >= 2) b.Read(1);
        int space = b.Read(3);
        Require(space != 6);
        if (space == 7) Require((profile & 1) != 0 && b.Read(1) == 0);
        else
        {
            b.Read(1);
            if ((profile & 1) != 0) Require(b.Read(2) != 3 && b.Read(1) == 0);
        }
    }

    void Dimensions(ref Bits b)
    {
        Require(b.Read(16) + 1 == Width && b.Read(16) + 1 == Height);
    }

    void Frame(ReadOnlySpan<byte> src)
    {
        var b = new Bits(src);
        Require(b.Read(2) == 2);
        int profile = b.Read(1) | (b.Read(1) << 1);
        if (profile == 3) Require(b.Read(1) == 0);
        if (b.Read(1) != 0)
        {
            Require((refs & (1 << b.Read(3))) != 0);
            Inter++;
            return;
        }
        bool inter = b.Read(1) != 0, show = b.Read(1) != 0, resilient = b.Read(1) != 0;
        bool intraOnly = inter && !show && b.Read(1) != 0;
        if (inter && !resilient) Require(b.Read(2) != 1);
        int refresh = 255;
        if (!inter || intraOnly)
        {
            Require(b.Read(24) == 0x498342);
            if (!intraOnly || profile > 0) Color(ref b, profile);
            if (intraOnly) refresh = b.Read(8);
            Dimensions(ref b);
        }
        else
        {
            refresh = b.Read(8);
            for (int i = 0; i < 3; i++)
            {
                Require((refs & (1 << b.Read(3))) != 0);
                b.Read(1);
            }
            if (b.Read(1) == 0 && b.Read(1) == 0 && b.Read(1) == 0) Dimensions(ref b);
        }
        if (b.Read(1) != 0) { b.Read(16); b.Read(16); }
        if (inter && !intraOnly)
        {
            b.Read(1);
            if (b.Read(1) == 0) b.Read(2);
        }
        if (!resilient) b.Read(2);
        b.Read(2);
        refs |= refresh;
        if (inter) Inter++; else Intra++;
    }

    public void ReadChunk(ReadOnlySpan<byte> data, Video video)
    {
        if (Frames == 0)
        {
            Require(data.Length >= 32 && U32(data, 0) == 0x444b4946 && U32(data, 4) == 0x00002000 &&
                U32(data, 8) == 0x56503930 && U32(data, 28) == 0);
            Width = BinaryPrimitives.ReadUInt16LittleEndian(data[12..]);
            Height = BinaryPrimitives.ReadUInt16LittleEndian(data[14..]);
            Require(Width == video.Width && Height == video.Height &&
                BinaryPrimitives.ReadUInt32LittleEndian(data[16..]) == video.Numerator &&
                BinaryPrimitives.ReadUInt32LittleEndian(data[20..]) == video.Denominator &&
                BinaryPrimitives.ReadUInt32LittleEndian(data[24..]) == video.Frames);
            data = data[32..];
        }
        Require(Frames < video.Frames && data.Length > 12 &&
            BinaryPrimitives.ReadUInt32LittleEndian(data) == data.Length - 12 &&
            BinaryPrimitives.ReadInt64LittleEndian(data[4..]) == Frames);
        Frame(data[12..]);
    }
}

public sealed class UsmReader
{
    public List<UsmStream> Streams { get; } = new();
    public Dictionary<(string, int), UsmGroup> Groups { get; } = new();
    public Video Picture { get; private set; }
    public Audio Sound { get; private set; }
    public HcaInfo Hca { get; private set; }
    public long Size { get; }
    public long TotalBytes { get; private set; }
    public int Count { get; private set; }
    HcaInfo metadata;
    public int AudioFrames { get; private set; }
    public Vp9Reader Vp9 { get; } = new();

    static byte[] Read(BinaryReader reader, int n)
    {
        byte[] bytes = reader.ReadBytes(n);
        Require(bytes.Length == n);
        return bytes;
    }

    public UsmReader(Stream input)
    {
        Require(input.CanSeek && input.Position == 0);
        Size = input.Length;
        using var reader = new BinaryReader(input, Encoding.ASCII, true);
        while (TotalBytes < Size)
        {
            var h = Read(reader, 32);
            string magic = Encoding.ASCII.GetString(h, 0, 4);
            int kind = U16(h, 14) & 3, offset = h[9], pad = U16(h, 10);
            long size = U32(h, 4), total = 8 + size, length = size - offset - pad;
            Require(offset >= 24 && length >= 0 && total % 32 == 0 && total <= Size - TotalBytes);
            Require(Count > 0 || (magic == "CRID" && kind == 1));
            var group = Groups.GetValueOrDefault((magic, kind)) ?? new(magic, kind, 0, 0);
            Groups[(magic, kind)] = group with {
                chunk_count = group.chunk_count + 1, total_bytes = group.total_bytes + total
            };
            Count++;
            input.Position = TotalBytes + 8 + offset;
            if ((kind == 1 && magic is "CRID" or "@SFV" or "@SFA") ||
                (kind == 3 && magic == "@SFA"))
            {
                Require(length <= 1 << 20);
                ReadTable(magic, kind, new UtfTable(Read(reader, (int)length)));
            }
            else if (kind == 0 && magic == "@SFA")
            {
                if (Hca == null)
                {
                    Require(length <= ushort.MaxValue);
                    var data = Read(reader, (int)length);
                    Hca = HcaHeaderReader.Read(data, true);
                    Require(U16(data, 6) == length && Hca.FrameSize >= 2);
                }
                else
                {
                    Require(length == Hca.FrameSize);
                    HcaHeaderReader.VerifyFrame(Read(reader, (int)length), Hca.FrameSize);
                    AudioFrames++;
                }
            }
            else if (kind == 0 && magic == "@SFV")
            {
                Require(length is > 0 and <= (16 << 20) && Picture != null);
                Vp9.ReadChunk(Read(reader, (int)length), Picture);
            }
            TotalBytes += total;
            input.Position = TotalBytes;
        }
        Require(Streams.Count > 0 && Picture != null && Sound != null && Hca != null &&
            metadata == Hca && AudioFrames == Hca.Frames && Vp9.Frames == Picture.Frames &&
            Sound.Rate == Hca.Rate && Sound.Channels == Hca.Channels && Sound.Samples == Hca.Samples);
    }

    void ReadTable(string magic, int kind, UtfTable table)
    {
        if (magic == "CRID")
        {
            Require(Streams.Count == 0);
            foreach (var r in table.Rows)
                Streams.Add(new(SimpleName(r.Text("filename")), r.Number("filesize"), r.Number("stmid"),
                    r.Number("chno"), r.Number("minchk"), r.Number("minbuf"), r.Number("avbps"), r.Number("fmtver")));
            return;
        }
        var row = table.SingleRow;
        if (magic == "@SFV")
        {
            Require(Picture == null);
            Picture = new(row.Number("width"), row.Number("height"), row.Number("mpeg_codec"),
                row.Number("total_frames"), row.Number("framerate_n"), row.Number("framerate_d"));
            Require(Picture.Codec == 9 && Picture.Width > 0 && Picture.Height > 0 &&
                Picture.Frames > 0 && Picture.Numerator > 0 && Picture.Denominator > 0);
        }
        else if (kind == 1)
        {
            Require(Sound == null);
            Sound = new(row.Number("audio_codec"), row.Number("sampling_rate"),
                row.Number("num_channels"), row.Number("total_samples"));
            Require(Sound.Codec == 4);
        }
        else
        {
            Require(metadata == null);
            metadata = HcaHeaderReader.Read(row.Blob("hca_header").Span, true);
        }
    }
}
'''


PROJECT = 'AudioVideoRuntime'
SOURCES = ('CriFormats.cs', 'CheckAudioRuntime.cs', 'UnityFsReader.cs')
ARTIFACTS = (*SOURCES, PROJECT + '.csproj', PROJECT + '.dll', PROJECT + '.runtimeconfig.json')
DOTNET_ENV = {'DOTNET_CLI_TELEMETRY_OPTOUT': '1', 'DOTNET_NOLOGO': '1'}


def compile_runtime(stage):
    stage = stage.resolve()
    (stage / SOURCES[0]).write_text(CRI_FORMATS, encoding='utf-8', newline='\n')
    (stage / SOURCES[1]).write_bytes((TEMPLATES / 'CheckAudioRuntime.cs.in').read_bytes())
    (stage / SOURCES[2]).write_text(UNITY_FS, encoding='utf-8', newline='\n')
    project = PROJECT + '.csproj'
    (stage / project).write_bytes((TEMPLATES / 'Recovery.csproj.in').read_bytes())
    for name in SOURCES:
        validate_text((stage / name).read_text('utf-8'))
    subprocess.run(['dotnet', 'build', project, '-c', 'Release', '--nologo', '-v:q',
                    f'-p:RestoreSources={stage}', '-p:TreatWarningsAsErrors=true',
                    '-p:UseAppHost=false', '-p:DebugType=None', '-p:Deterministic=true',
                    f'-p:PathMap={stage}=.'], cwd=stage, check=True,
                   env={**os.environ, **DOTNET_ENV})
    for name in ARTIFACTS[-2:]:
        (stage / 'bin/Release/net6.0' / name).replace(stage / name)
    validate_json(json.loads((stage / ARTIFACTS[-1]).read_bytes()))
    return stage / (PROJECT + '.dll')


def run_runtime(dll, streaming, schemas=None, root=None, manifest=None):
    command = ['dotnet', str(dll), str(streaming)]
    if manifest is not None:
        command.extend([str(root), str(manifest)])
    if schemas is not None:
        command.append('--check-columns')
    proc = subprocess.run(command, input=json.dumps(schemas).encode(), capture_output=True,
                          env={**os.environ, **DOTNET_ENV})
    if proc.returncode:
        raise ValueError('Compiled runtime rejected audio input')
    report = json.loads(proc.stdout)
    validate_json(report)
    return report


def _digest(path):
    with path.open('rb') as stream:
        return sha256_stream(stream)


def sha256_stream(stream):
    digest = sha256()
    for block in iter(lambda: stream.read(1 << 20), b''):
        digest.update(block)
    return digest.hexdigest()


def _check(ok, table):
    if not ok:
        raise ValueError(f'Audio runtime mismatch in {table}')


def _manifest(db, streaming):
    sound = streaming / 'Sound'
    root = sound.resolve()
    files = sorted(p.relative_to(sound).as_posix() for p in sound.rglob('*') if p.is_file())
    expected = db.execute('SELECT * FROM streaming_files ORDER BY rel_path').fetchall()
    _check(files == [r[0] for r in expected], 'streaming_files')
    for rel, size, digest, category, magic, status in expected:
        path = sound / rel
        _check(path.resolve().is_relative_to(root), 'streaming_files')
        parts = rel.lower().split('/')
        actual = 'acf' if rel == 'sound.acf' else parts[2] if parts[:2] == ['tutorial', 'sounds'] else parts[0]
        with path.open('rb') as fh:
            tag = fh.read(4)
            fh.seek(0)
            _check((path.stat().st_size, sha256_stream(fh), actual, tag, 'ok') ==
                   (size, digest, category, magic.encode(), status), 'streaming_files')
    movie = streaming / 'op_h.usm'
    _check(movie.resolve().is_relative_to(streaming.resolve()), 'usm_files')
    movie_digest = _digest(movie)
    _check(db.execute('SELECT rel_path,sha256 FROM usm_files').fetchall() ==
           [('op_h.usm', movie_digest)], 'usm_files')
    return files, movie_digest


def _bundle_manifest(db, recovery, cache):
    catalog = catalog_def.catalog_from((cache / catalog_def.CATALOG).read_bytes())
    query = "SELECT bundle, size, digest FROM bundles WHERE bundle LIKE 'sounds/%' ORDER BY bundle"
    index_uri = (recovery / 'assets.sqlite3').resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(index_uri, uri=True)) as index:
        _check(index.execute('SELECT catalog FROM source').fetchall() ==
               db.execute('SELECT catalog FROM source').fetchall(), 'assets source')
        bundles = index.execute(query).fetchall()
    _check(bundles == db.execute('SELECT bundle,size,digest FROM bundles ORDER BY bundle').fetchall(),
           'bundle pins')
    _check([(name, size) for name, size, _ in bundles] ==
           sorted((n, v['size']) for n, v in catalog.items() if n.startswith('sounds/')), 'catalog')
    root = (cache / 'assetbundle').resolve()
    for name, size, digest in bundles:
        validate_text(name)
        path = (root / name).resolve()
        _check(not any(c in name for c in '\r\n\\:') and path.is_relative_to(root) and
               path.stat().st_size == size and _digest(path) == digest, 'bundle contents')
    return bundles


def inspect_runtime(dll, streaming, cache, bundles, schemas):
    with TemporaryDirectory() as tmp:
        manifest = Path(tmp) / 'sounds.txt'
        with manifest.open('x', encoding='utf-8', newline='\n') as stream:
            stream.writelines(name + '\n' for name, _, _ in bundles)
        try:
            return run_runtime(dll, streaming, schemas, cache / 'assetbundle', manifest)
        finally:
            manifest.unlink()


def _schemas(db):
    schemas = {}
    for name, columns in db.execute('SELECT table_name,columns_json FROM acf_metadata'):
        names = json.loads(columns)
        _check(json.dumps(names, separators=(',', ':')) == columns, 'acf_metadata')
        schemas[name] = names
    return schemas


def _compare(db, table, records):
    cursor = db.execute(f'SELECT * FROM {table}')
    fields = [c[0] for c in cursor.description]
    # A JSON integral duration can be written as 1 even when SQLite returns 1.0.
    names = set(fields)
    _check(all(row.keys() == names and not any(isinstance(v, bool) for v in row.values())
               for row in records), table)
    actual = Counter(tuple(row[name] for name in fields) for row in records)
    _check(Counter(cursor) == actual, table)


def verify_report(db, report, manifest):
    try:
        return _verify_rows(db, report, manifest)
    except (KeyError, IndexError, TypeError, AttributeError, StopIteration) as exc:
        raise ValueError('Malformed audio runtime report') from exc


def _verify_rows(db, report, manifest):
    files, movie_digest, bundles = manifest
    _check(report['files'] == [Path(name).name for name in files], 'streaming_files')
    _check(report['columns_match'] is True, 'acf_metadata')
    schemas = _schemas(db)
    tables = report['acf_metadata']
    _compare(db, 'acf_metadata', [
        dict(t, rel_path='sound.acf', columns_json=json.dumps(schemas.get(t['table_name']), separators=(',', ':')))
        for t in tables])

    _check(len(report['bundles']) == len(bundles), 'bundles')
    _compare(db, 'bundles', [dict(record, bundle=name, digest=digest)
                             for (name, _, digest), record in zip(bundles, report['bundles'])])

    # Derive sheet ordinals from the same sorted stems used by the snapshot writer.
    sheets, cues, waves, anomalies = [], [], [], []
    counts = dict(acf_tables=len(tables) - 1,
                  acf_rows=sum(t['row_count'] for t in tables if t['table_name'] != '__root__'),
                  bundle_files=len(bundles))
    for kind, paths, rows in [('bundle', [b[0] for b in bundles], report['bundle_rows']),
                              ('streaming', files, report['sheets'])]:
        used = ['sound.acf'] if kind == 'streaming' else []
        start_cues, start_waves = len(cues), len(waves)
        ordered = []
        for original in rows:
            sheet = original.copy()
            i, j = sheet.pop('acb_index'), sheet.pop('awb_index')
            _check(all(type(n) is int and -1 <= n < len(paths) for n in (i, j)) and
                   max(i, j) >= 0 and sheet['source_kind'] == kind, 'sheets')
            acb, awb = (paths[n] if n >= 0 else None for n in (i, j))
            used.extend(p for p in (acb, awb) if p)
            if not acb:
                anomalies.append(dict(scope=kind, item=awb, kind='orphan_awb',
                                      detail='AWB without matching ACB'))
            stem = re.sub(r'[_.]a[wc]b(?:\.bytes)?$', '', acb or awb, flags=re.I)
            ordered.append((stem, dict(sheet, acb_path=acb, awb_path=awb)))
        _check(sorted(used) == paths, kind + ' files')
        for _, sheet in sorted(ordered, key=lambda item: item[0]):
            sid = len(sheets) + 1
            for pos, name in enumerate(sheet.pop('cues')):
                cues.append(dict(sheet_id=sid, pos=pos, cue_name=name))
            for item in sheet.pop('waveforms'):
                row = dict(item, sheet_id=sid)
                row['encrypted'] = row.pop('encType')
                waves.append(row)
            sheets.append(dict(sheet, sheet_id=sid))
        counts[kind + '_sheets'] = len(rows)
        counts[kind + '_cues'] = len(cues) - start_cues
        counts[kind + '_waveforms'] = len(waves) - start_waves
        prefix = 'bundle_' if kind == 'bundle' else ''
        counts[prefix + 'plain_hca'] = sum(w['ciph'] == 0 for w in waves[start_waves:])
        counts[prefix + 'protected_hca'] = sum(w['ciph'] != 0 for w in waves[start_waves:])
    _compare(db, 'sheets', sheets)
    _compare(db, 'cues', cues)
    _compare(db, 'waveforms', waves)
    _compare(db, 'anomalies', anomalies)
    _check([a['item'] for a in anomalies] == ['sounds/voice/battle/261/26_.awb'], 'anomalies')

    movie = dict(report['usm'], sha256=movie_digest)
    movie['hca_header_encrypted'] = movie.pop('encType')
    _compare(db, 'usm_files', [movie])
    streams, chunks = report['usm_streams'], report['usm_chunks']
    _compare(db, 'usm_streams', [dict(s, rel_path=movie['rel_path'], pos=i)
                                 for i, s in enumerate(streams)])
    _compare(db, 'usm_chunks', [dict(c, rel_path=movie['rel_path']) for c in chunks])
    _check(report['video_format'] == 'VP9' and report['audio_format'] == 'HCA', 'usm_files')
    counts.update(bundle_anomalies=len(anomalies), hca_header_crc_ok=len(waves), hca_header_crc_bad=0,
                  usm_hca_frames=next(c['chunk_count'] - 1 for c in chunks
                                      if c['magic'] == '@SFA' and c['data_type'] == 0),
                  usm_hca_frame_crc_bad=0, usm_vp9_errors=0,
                  usm_vp9_frames=movie['video_total_frames'], usm_vp9_width=movie['video_width'],
                  usm_vp9_height=movie['video_height'], usm_vp9_intra_frames=report['usm_vp9_intra_frames'],
                  usm_vp9_inter_frames=report['usm_vp9_inter_frames'])
    counts['usm_hca_frame_crc_ok'] = counts['usm_hca_frames']
    _check(all(type(report[k]) is int and report[k] == n for k, n in counts.items()) and
           counts['protected_hca'] == counts['bundle_protected_hca'] == movie['hca_header_ciph'] == 0 and
           counts['usm_vp9_intra_frames'] + counts['usm_vp9_inter_frames'] == counts['usm_vp9_frames'] and
           min(counts['usm_vp9_intra_frames'], counts['usm_vp9_inter_frames']) > 0, 'totals')
    _check((len(bundles), len(sheets), len(cues), len(waves), counts['usm_hca_frames'],
            counts['usm_vp9_frames'], counts['usm_vp9_width'], counts['usm_vp9_height'],
            movie['framerate_n'], movie['framerate_d']) ==
           (2865, 1471, 17673, 19472, 6345, 4059, 1600, 900, 30000, 1001), 'snapshot')
    return dict(counts, total_sheets=len(sheets), total_cues=len(cues), total_waveforms=len(waves),
                usm_size=movie['size'], usm_chunks=movie['chunk_count'],
                usm_aligned=movie['aligned'], usm_streams=len(streams), usm_chunk_groups=len(chunks),
                usm_hca_ciph=movie['hca_header_ciph'], parity_mismatches=0, errors=[])


def build(out=None, cache=None, metadata=None, streaming=None):
    out = locations.OUT if out is None else Path(out)
    cache = locations.DEFAULT_CACHE if cache is None else Path(cache)
    streaming = STREAMING if streaming is None else Path(streaming)
    recovery = out / 'recovery'
    target = recovery / 'audio_runtime'
    pins = read_pins(out, cache, metadata)
    data = (recovery / 'audio_video.sqlite3').read_bytes()
    _check(sha256(data).hexdigest() == pins['database'], 'database')
    with closing(sqlite3.connect(':memory:')) as db, TemporaryDirectory(dir=recovery) as tmp:
        db.deserialize(data)
        db.execute('PRAGMA query_only=ON')
        bundles = _bundle_manifest(db, recovery, cache)
        manifest = (*_manifest(db, streaming), bundles)
        stage = Path(tmp).resolve()
        dll = compile_runtime(stage)
        report = inspect_runtime(dll, streaming, cache, bundles, _schemas(db))
        metrics = verify_report(db, report, manifest)
        summary = dict(metrics, version=VERSION, catalog=pins['catalog'], metadata=pins['metadata'],
                       dll_sha256=_digest(dll))
        validate_json(summary)
        pairs = [(stage / name, target / name) for name in ARTIFACTS]
        for dest in (target / 'verified.json', recovery / 'audio_runtime_summary.json'):
            src = stage / dest.name
            src.write_text(json.dumps(summary, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            pairs.append((src, dest))
        for src, _ in pairs:
            if src.suffix == '.json':
                validate_json(json.loads(src.read_bytes()))
            if src.suffix == '.cs':
                validate_text(src.read_text('utf-8'))
        _check(_bundle_manifest(db, recovery, cache) == bundles, 'bundle inputs')
        _check(_manifest(db, streaming) == manifest[:2], 'streaming inputs')
        _check(read_pins(out, cache, metadata) == pins, 'input pins')
        target.mkdir(exist_ok=True)
        publish_atomic_set(pairs)
    return summary


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
