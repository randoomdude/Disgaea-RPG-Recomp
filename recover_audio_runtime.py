"""Build and verify the standalone UnityFS, CRI and HCA PCM runtime."""
import ast
from collections import Counter
from contextlib import closing
from hashlib import sha256
import getpass
import gzip
import json
import math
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


def _usernames():
    try:
        username = getpass.getuser()
    except Exception:
        username = ''
    return {os.environ.get('USERNAME', ''), os.environ.get('USER', ''), username, Path.home().name}


def validate_dll(data, usernames=None):
    for name in _usernames() if usernames is None else usernames:
        if not name:
            continue
        for encoding in ('utf-8', 'utf-16le'):
            pattern = re.escape(name.encode(encoding))
            if len(name) < 3:
                sep = b'[/\\\\]' + (b'\0' if encoding == 'utf-16le' else b'')
                pattern = sep + pattern + sep
            if re.search(pattern, data, re.I):
                raise ValueError('Disallowed DLL text')


def validate_text(value, usernames=None):
    if not isinstance(value, str):
        raise TypeError('Expected text')
    if (PATH_PATTERN.search(value) or filters.EXCLUDED.search(value) or
            filters.SENSITIVE.search(value) or EXTRA_SENSITIVE.search(value)):
        raise ValueError('Disallowed text')
    if usernames is None:
        usernames = _usernames()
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
    static readonly int[] Polynomial = Enumerable.Range(0, 256).Select(n => {
        int v = n << 8;
        for (int i = 0; i < 8; i++)
            v = ((v << 1) ^ ((v & 0x8000) != 0 ? 0x8005 : 0)) & 65535;
        return v;
    }).ToArray();

    internal static bool ValidCrc(ReadOnlySpan<byte> data)
    {
        int crc = 0;
        foreach (byte value in data[..^2])
            crc = ((crc << 8) & 65535) ^ Polynomial[(crc >> 8) ^ value];
        return crc == U16(data, data.Length - 2);
    }

    static void VerifyCrc(ReadOnlySpan<byte> data)
    {
        if (!ValidCrc(data)) throw new InvalidDataException("Invalid HCA CRC");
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
        var fields = new Dictionary<uint, byte>();
        for (int p = 24; p + 4 <= end;)
        {
            uint tag = Tag(data, p);
            if (tag is 0 or 0x70616400) break;
            Require(fields.TryAdd(tag, 0));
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

public sealed record Wave(long Id, int Offset, int Size, HcaInfo Info, PcmStats Pcm);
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
            var data = b.Slice((int)start, length);
            var decoder = new HcaDecoder(data);
            var stats = decoder.DecodeFrames(data[U16(data, 6)..]);
            Require(entries.TryAdd(id, new(id, (int)start, length, decoder.Info, stats)));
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
    public PcmStats Pcm { get; }
    public Vp9Reader Vp9 { get; } = new();

    static byte[] Read(BinaryReader reader, int n)
    {
        byte[] bytes = reader.ReadBytes(n);
        Require(bytes.Length == n);
        return bytes;
    }

    public UsmReader(Stream input)
    {
        HcaDecoder decoder = null;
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
                    decoder = new HcaDecoder(data);
                    Hca = decoder.Info;
                    Require(U16(data, 6) == length);
                }
                else
                {
                    Require(length <= ushort.MaxValue);
                    decoder.Frame(Read(reader, (int)length));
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
        Pcm = decoder.Finish();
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


# HCA v2 coding parameters and numeric tables reference VGAudio's public HCA
# format notes and UnpackedTables (AthCurve, MdctWindowF). The IMDCT uses a
# 64-point complex FFT with pre/post rotations for the orthonormal DCT-IV.
# Count interleaved scalar values = (1024 * frames - delay - padding) * channels.
# Digest each frame's trimmed s16le bytes with FNV-1a-64. Feed big-endian
# results in time order into SHA-256 (FIPS 180-4), then SHA-256 the sorted
# raw waveform digests including the movie, retaining duplicates.
HCA_DECODER = r'''using System.Buffers.Binary;
using System.Runtime.CompilerServices;
using static System.Numerics.BitOperations;
using static Recovered.AudioRuntime.Fields;

namespace Recovered.AudioRuntime;

public sealed record PcmStats(long Frames, long Samples, float PeakAbs, double Rms, string Digest)
{
    public bool Active => Rms > 1e-6;
}

public delegate void PcmSink(ReadOnlySpan<float> interleaved);

public sealed class HcaDecoder
{
    readonly HcaInfo info;
    public HcaInfo Info => info;
    readonly int delay, minRes, maxRes, total, low, coded, groupWidth, groups, variableLimit;
    readonly float volume;
    readonly Channel[] channels;
    readonly int[] threshold = new int[128];
    readonly float[] pcm;
    readonly PcmSink sink;
    readonly RollingDigest digest = new();
    long frames, samples;
    double energy;
    float peak;

    sealed class Channel
    {
        internal int Count;
        internal bool Secondary;
        internal readonly int[] Factors = new int[128], Pan = new int[8], Res = new int[128];
        internal readonly float[] Gain = new float[128], High = new float[128],
            Spectrum = new float[128], Tail = new float[128];
    }

    public HcaDecoder(ReadOnlySpan<byte> header, PcmSink output = null)
    {
        info = HcaHeaderReader.Read(header, true);
        Require(info.Version == 0x0200 && info.Ciph == 0 && info.Channels <= 16);
        sink = output;
        delay = U16(header, 20);
        minRes = header[30];
        maxRes = header[31];
        Require(minRes >= 1 && minRes <= maxRes && maxRes <= 15);
        int tracks, config, p;
        if ((header[24] & 127) == 'c')
        {
            tracks = header[32];
            config = header[33];
            total = header[34];
            low = header[35];
            coded = low + header[36];
            groupWidth = header[37];
            p = 40;
        }
        else
        {
            total = header[32] + 1;
            low = header[35] == 0 ? total : header[33] + 1;
            tracks = header[34] >> 4;
            config = header[34] & 15;
            coded = total;
            p = 36;
        }
        if (tracks == 0) tracks = 1;
        Require(info.Channels % tracks == 0 && low > 0 && coded <= total && total <= 128);
        if (coded < total)
        {
            Require(groupWidth > 0);
            groups = (total - coded + groupWidth - 1) / groupWidth;
        }
        int width = info.Channels / tracks;
        Require(coded == low || width is >= 2 and <= 8);
        channels = new Channel[info.Channels];
        pcm = new float[1024 * channels.Length];
        for (int c = 0; c < channels.Length; c++)
        {
            int slot = c % width;
            bool paired = coded > low && (slot == 1 || (width == 4 && config == 0 && slot == 3) ||
                (width == 5 && config <= 2 && slot == 4) || (width >= 6 && slot == 5) ||
                (width == 8 && slot == 7));
            channels[c] = new Channel { Count = paired ? low : coded, Secondary = paired };
        }

        volume = 1;
        int end = U16(header, 6) - 2;
        while (p + 4 <= end)
        {
            uint tag = U32(header, p) & 0x7f7f7f7f;
            if (tag is 0 or 0x70616400) break;
            switch (tag)
            {
                case 0x76627200:
                    variableLimit = U16(header, p + 4);
                    Require(info.FrameSize == 0 && variableLimit is > 8 and <= 511);
                    p += 8;
                    break;
                case 0x61746800:
                    int type = U16(header, p + 4);
                    Require(type <= 1);
                    for (int i = 0; i < 128 && type == 1; i++)
                    {
                        int k = (int)(((i + 1L) * info.Rate) >> 13);
                        threshold[i] = k < Ath.Length ? Ath[k] : 255;
                    }
                    p += 6;
                    break;
                case 0x72766100:
                    volume = BinaryPrimitives.ReadSingleBigEndian(header[(p + 4)..]);
                    Require(float.IsFinite(volume));
                    p += 8;
                    break;
                case 0x63697068: Require(U16(header, p + 4) == 0); p += 6; break;
                case 0x6c6f6f70: p += 16; break;
                case 0x636f6d6d: p += 5 + header[p + 4]; break;
                default: throw new InvalidDataException();
            }
        }
        Require(info.FrameSize >= 8 || variableLimit > 0);
    }

    public static PcmStats Decode(ReadOnlySpan<byte> data, PcmSink output = null)
    {
        var decoder = new HcaDecoder(data, output);
        return decoder.DecodeFrames(data[U16(data, 6)..]);
    }

    internal PcmStats DecodeFrames(ReadOnlySpan<byte> data)
    {
        while (frames < info.Frames)
        {
            int n = info.FrameSize;
            if (n == 0)
            {
                int limit = Math.Min(data.Length, variableLimit);
                for (n = 8; n <= limit; n++)
                    if ((n == data.Length || (n + 2 <= data.Length && U16(data, n) == 65535))
                        && HcaHeaderReader.ValidCrc(data[..n])) break;
                Require(n <= limit);
            }
            Require(n <= data.Length);
            Frame(data[..n]);
            data = data[n..];
        }
        Require(data.IsEmpty);
        return Finish();
    }

    ref struct Bits
    {
        readonly ReadOnlySpan<byte> data;
        readonly int end;
        int pos;
        internal Bits(ReadOnlySpan<byte> frame)
        {
            data = frame;
            end = (frame.Length - 2) * 8;
            pos = 16;
        }

        [MethodImpl(MethodImplOptions.AggressiveInlining)]
        internal int Peek(int n)
        {
            if (pos >= end) throw new InvalidDataException();
            int i = pos >> 3;
            int v = (data[i] << 16) | (data[i + 1] << 8) | data[i + 2];
            return (v >> (24 - (pos & 7) - n)) & ((1 << n) - 1);
        }

        [MethodImpl(MethodImplOptions.AggressiveInlining)]
        internal int Take(int n)
        {
            int v = Peek(n);
            pos += n;
            if (pos > end) throw new InvalidDataException();
            return v;
        }

        [MethodImpl(MethodImplOptions.AggressiveInlining)]
        internal int Coefficient(int r)
        {
            if (r == 0) return 0;
            if (r >= 8)
            {
                int code = Peek(r - 3);
                int magnitude = code >> 1;
                pos += r - (magnitude == 0 ? 4 : 3);
                if (pos > end) throw new InvalidDataException();
                return (code & 1) == 0 ? magnitude : -magnitude;
            }
            int packed = Prefix[(r << 4) + Peek(4)];
            pos += packed & 7;
            if (pos > end) throw new InvalidDataException();
            return packed >> 3;
        }
    }

    static readonly int[] Prefix = MakePrefix();
    static int[] MakePrefix()
    {
        var table = new int[128];
        for (int r = 1; r <= 7; r++)
        {
            int width = r == 1 ? 2 : r <= 3 ? 3 : 4;
            int shortCount = (1 << width) - (2 * r + 1);
            int pos = r << 4;
            for (int i = 0; i <= 2 * r; i++)
            {
                int bits = i < shortCount ? width - 1 : width;
                int value = (i & 1) == 0 ? -(i / 2) : (i + 1) / 2;
                for (int j = 0; j < (16 >> bits); j++) table[pos++] = (value << 3) | bits;
            }
        }
        return table;
    }

    static readonly byte[] Curve = {
        14,14,14,14,14,14,13,13,13,13,13,13,12,12,12,12,12,12,11,11,11,11,11,11,
        10,10,10,10,10,10,10,9,9,9,9,9,9,8,8,8,8,8,8,7,6,6,5,4,4,4,3,3,3,2,2,2,2
    };
    static readonly float[] Scale = Enumerable.Range(0, 64)
        .Select(i => (float)(Math.Sqrt(128) * Math.Pow(2, (i - 63) * 53.0 / 128))).ToArray();
    static readonly float[] Step = Enumerable.Range(0, 16)
        .Select(r => 2f / (r < 8 ? 2 * r + 1 : (1 << (r - 3)) - 1)).ToArray();
    static readonly float[] RatioTable = Enumerable.Range(-63, 127)
        .Select(i => (float)Math.Pow(2, i * 53.0 / 128)).ToArray();

    void SideInfo(ref Bits bits, Channel ch, int noise, int boundary)
    {
        int width = bits.Take(3), previous = 0;
        int escape = (1 << width) - 1;
        for (int i = 0; i < ch.Count; i++)
        {
            if (width != 0)
            {
                int delta = i == 0 || width >= 6 ? escape : bits.Take(width);
                previous = delta == escape ? bits.Take(6) : previous + delta - (escape >> 1);
                Require((uint)previous < 64);
            }
            ch.Factors[i] = previous;
            int at = threshold[i] + noise + (i < boundary ? 0 : 1) - ((5 * previous) >> 1);
            int r = at < 0 ? 15 : at >= Curve.Length ? 1 : Curve[at];
            ch.Res[i] = previous == 0 ? 0 : Math.Clamp(r, minRes, maxRes);
            ch.Gain[i] = Scale[previous] * Step[ch.Res[i]];
        }
        if (ch.Secondary)
        {
            ch.Pan[0] = bits.Peek(4);
            if (ch.Pan[0] < 15)
                for (int i = 0; i < 8; i++) ch.Pan[i] = bits.Take(4);
        }
        else
        {
            int band = coded;
            for (int g = 0; g < groups; g++)
            {
                int factor = bits.Take(6);
                for (int j = 0; j < groupWidth && band < total; j++, band++)
                {
                    int mirror = 2 * coded - band - 1;
                    if (mirror >= 0) ch.High[band] = RatioTable[63 + factor - ch.Factors[mirror]];
                }
            }
        }
    }

    public void Frame(ReadOnlySpan<byte> data)
    {
        Require(frames < info.Frames && data.Length >= 8);
        if (variableLimit > 0) Require(data.Length <= variableLimit);
        HcaHeaderReader.VerifyFrame(data, variableLimit > 0 ? data.Length : info.FrameSize);
        var bits = new Bits(data);
        int noise = bits.Take(9), boundary = bits.Take(7);
        foreach (var ch in channels) SideInfo(ref bits, ch, noise, boundary);
        for (int block = 0; block < 8; block++)
        {
            for (int c = 0; c < channels.Length; c++)
            {
                var ch = channels[c];
                var x = ch.Spectrum;
                for (int i = 0; i < ch.Count; i++) x[i] = bits.Coefficient(ch.Res[i]) * ch.Gain[i];
                if (ch.Secondary)
                {
                    var left = channels[c - 1].Spectrum;
                    float a = Math.Max(0, 14 - ch.Pan[block]) / 7f;
                    for (int i = low; i < total; i++)
                    {
                        x[i] = left[i] * (2 - a);
                        left[i] *= a;
                    }
                }
                else if (groups > 0)
                {
                    int limit = Math.Min(total, 2 * coded);
                    for (int i = coded; i < limit; i++)
                        x[i] = x[2 * coded - 1 - i] * ch.High[i];
                    x[limit - 1] = 0;
                }
            }
            for (int c = 0; c < channels.Length; c++)
                Synthesize(channels[c], block * 128 * channels.Length + c);
        }
        long start = frames++ * 1024 - delay;
        int from = (int)Math.Clamp(-start, 0, 1024);
        int to = (int)Math.Clamp(info.Samples - start, 0, 1024);
        Accumulate(pcm.AsSpan(from * channels.Length, (to - from) * channels.Length));
    }

    void Accumulate(Span<float> values)
    {
        ulong code = 14695981039346656037UL;
        foreach (ref float sample in values)
        {
            float raw = sample * volume;
            if (!float.IsFinite(raw)) throw new InvalidDataException("Non-finite PCM");
            peak = Math.Max(peak, Math.Abs(raw));
            sample = Math.Clamp(raw, -1f, 1f);
            energy += (double)sample * sample;
            int q = Math.Min(32767, (int)MathF.Round(sample * 32768));
            code = (code ^ (byte)q) * 1099511628211UL;
            code = (code ^ (byte)(q >> 8)) * 1099511628211UL;
        }
        samples += values.Length;
        Span<byte> bytes = stackalloc byte[8];
        BinaryPrimitives.WriteUInt64BigEndian(bytes, code);
        digest.Append(bytes);
        if (!values.IsEmpty) sink?.Invoke(values);
    }

    public PcmStats Finish()
    {
        Require(frames == info.Frames && samples == info.Samples * channels.Length);
        return new(frames, samples, peak, Math.Sqrt(energy / samples), digest.Finish());
    }

    static readonly int[] Order = Enumerable.Range(0, 64).Select(i =>
        ((i & 1) << 5) | ((i & 2) << 3) | ((i & 4) << 1) |
        ((i & 8) >> 1) | ((i & 16) >> 3) | ((i & 32) >> 5)).ToArray();
    static readonly float[] Cos = Enumerable.Range(0, 64)
        .Select(i => (float)Math.Cos(i * Math.PI / 128)).ToArray();
    static readonly float[] Sin = Enumerable.Range(0, 64)
        .Select(i => (float)Math.Sin(i * Math.PI / 128)).ToArray();
    static readonly float[] PreCos = Enumerable.Range(0, 64)
        .Select(i => (float)Math.Cos((i + 0.25) * Math.PI / 128)).ToArray();
    static readonly float[] PreSin = Enumerable.Range(0, 64)
        .Select(i => (float)Math.Sin((i + 0.25) * Math.PI / 128)).ToArray();
    static readonly float[] Twiddle = Enumerable.Range(0, 32)
        .SelectMany(i => new[] { (float)Math.Cos(i * Math.PI / 32), (float)Math.Sin(i * Math.PI / 32) })
        .ToArray();
    readonly float[] real = new float[64], imag = new float[64], dct = new float[128];

    void Synthesize(Channel ch, int offset)
    {
        for (int i = 0; i < 64; i++)
        {
            int k = Order[i];
            float a = ch.Spectrum[2 * i], b = ch.Spectrum[127 - 2 * i];
            real[k] = a * PreCos[i] + b * PreSin[i];
            imag[k] = b * PreCos[i] - a * PreSin[i];
        }
        for (int half = 1; half < 64; half *= 2)
        {
            int step = 64 / half;
            for (int start = 0; start < 64; start += 2 * half)
                for (int i = start, t = 0; i < start + half; i++, t += step)
                {
                    int j = i + half;
                    float a = real[j] * Twiddle[t] + imag[j] * Twiddle[t + 1];
                    float b = imag[j] * Twiddle[t] - real[j] * Twiddle[t + 1];
                    real[j] = real[i] - a;
                    imag[j] = imag[i] - b;
                    real[i] += a;
                    imag[i] += b;
                }
        }
        for (int i = 0; i < 64; i++)
        {
            dct[2 * i] = (real[i] * Cos[i] + imag[i] * Sin[i]) * 0.125f;
            dct[127 - 2 * i] = (real[i] * Sin[i] - imag[i] * Cos[i]) * 0.125f;
        }
        int stride = channels.Length;
        for (int i = 0; i < 64; i++, offset += stride)
        {
            pcm[offset] = ch.Tail[i] + Window[i] * dct[64 + i];
            pcm[offset + stride * 64] = ch.Tail[i + 64] - Window[i + 64] * dct[127 - i];
            ch.Tail[i] = -Window[127 - i] * dct[63 - i];
            ch.Tail[i + 64] = -Window[63 - i] * dct[i];
        }
    }

    static readonly float[] Window = {
        6.90533780e-4f, 1.97623484e-3f, 3.67386453e-3f, 5.72424009e-3f, 8.09670333e-3f, 1.07731819e-2f,
        1.37425177e-2f, 1.69978570e-2f, 2.05352642e-2f, 2.43529025e-2f, 2.84505188e-2f, 3.28290947e-2f,
        3.74906212e-2f, 4.24378961e-2f, 4.76744287e-2f, 5.32043017e-2f, 5.90321124e-2f, 6.51628822e-2f,
        7.16020092e-2f, 7.83552229e-2f, 8.54284912e-2f, 9.28280205e-2f, 1.00560151e-1f, 1.08631350e-1f,
        1.17048122e-1f, 1.25816986e-1f, 1.34944350e-1f, 1.44436508e-1f, 1.54299513e-1f, 1.64539129e-1f,
        1.75160721e-1f, 1.86169162e-1f, 1.97568730e-1f, 2.09362969e-1f, 2.21554622e-1f, 2.34145418e-1f,
        2.47135997e-1f, 2.60525763e-1f, 2.74312705e-1f, 2.88493186e-1f, 3.03061932e-1f, 3.18011731e-1f,
        3.33333343e-1f, 3.49015296e-1f, 3.65043819e-1f, 3.81402701e-1f, 3.98073107e-1f, 4.15033519e-1f,
        4.32259798e-1f, 4.49725032e-1f, 4.67399567e-1f, 4.85251158e-1f, 5.03244936e-1f, 5.21343827e-1f,
        5.39508522e-1f, 5.57697773e-1f, 5.75868905e-1f, 5.93978047e-1f, 6.11980557e-1f, 6.29831433e-1f,
        6.47486031e-1f, 6.64900243e-1f, 6.82031155e-1f, 6.98837578e-1f, 7.15280414e-1f, 7.31323123e-1f,
        7.46932149e-1f, 7.62077332e-1f, 7.76731849e-1f, 7.90872812e-1f, 8.04481268e-1f, 8.17542017e-1f,
        8.30044091e-1f, 8.41980159e-1f, 8.53346705e-1f, 8.64143789e-1f, 8.74374807e-1f, 8.84046197e-1f,
        8.93167078e-1f, 9.01749134e-1f, 9.09806132e-1f, 9.17353690e-1f, 9.24408972e-1f, 9.30990338e-1f,
        9.37117040e-1f, 9.42809045e-1f, 9.48086798e-1f, 9.52970862e-1f, 9.57481921e-1f, 9.61640537e-1f,
        9.65466917e-1f, 9.68980789e-1f, 9.72201586e-1f, 9.75147963e-1f, 9.77837980e-1f, 9.80289042e-1f,
        9.82517719e-1f, 9.84539866e-1f, 9.86370564e-1f, 9.88024116e-1f, 9.89514053e-1f, 9.90853190e-1f,
        9.92053449e-1f, 9.93126273e-1f, 9.94082093e-1f, 9.94930983e-1f, 9.95682180e-1f, 9.96344328e-1f,
        9.96925533e-1f, 9.97433305e-1f, 9.97874618e-1f, 9.98256087e-1f, 9.98583674e-1f, 9.98862922e-1f,
        9.99099135e-1f, 9.99296963e-1f, 9.99460995e-1f, 9.99595225e-1f, 9.99703407e-1f, 9.99789119e-1f,
        9.99855518e-1f, 9.99905586e-1f, 9.99941945e-1f, 9.99967217e-1f, 9.99983609e-1f, 9.99993265e-1f,
        9.99998033e-1f, 9.99999762e-1f
    };
    static readonly byte[] Ath = {
        120, 95, 86, 81, 78, 76, 75, 73, 72, 72, 71, 70, 70, 69, 69, 69, 68, 68, 68, 68,
        67, 67, 67, 67, 67, 67, 66, 66, 66, 66, 66, 66, 66, 66, 65, 65, 65, 65, 65, 65,
        65, 65, 65, 65, 64, 64, 64, 64, 64, 64, 64, 64, 64, 63, 63, 63, 63, 63, 63, 63,
        63, 63, 63, 63, 63, 63, 63, 62, 62, 62, 62, 62, 62, 61, 61, 61, 61, 61, 61, 61,
        60, 60, 60, 60, 60, 60, 60, 60, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59,
        59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59, 59,
        60, 60, 60, 60, 60, 60, 60, 60, 61, 61, 61, 61, 61, 61, 61, 61, 62, 62, 62, 62,
        62, 62, 62, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63, 63,
        63, 63, 63, 63, 64, 64, 64, 64, 64, 64, 64, 64, 64, 64, 64, 64, 64, 64, 64, 64,
        64, 64, 64, 64, 64, 65, 65, 65, 65, 65, 65, 65, 65, 65, 65, 65, 65, 65, 65, 65,
        65, 65, 65, 65, 65, 65, 65, 65, 65, 65, 65, 65, 65, 65, 65, 66, 66, 66, 66, 66,
        66, 66, 66, 66, 66, 66, 66, 66, 66, 66, 66, 66, 66, 66, 66, 66, 66, 67, 67, 67,
        67, 67, 67, 67, 67, 67, 67, 67, 67, 67, 67, 67, 67, 67, 68, 68, 68, 68, 68, 68,
        68, 68, 68, 68, 68, 68, 68, 68, 69, 69, 69, 69, 69, 69, 69, 69, 69, 69, 69, 69,
        70, 70, 70, 70, 70, 70, 70, 70, 70, 70, 71, 71, 71, 71, 71, 71, 71, 71, 71, 71,
        72, 72, 72, 72, 72, 72, 72, 72, 73, 73, 73, 73, 73, 73, 73, 73, 74, 74, 74, 74,
        74, 74, 74, 74, 75, 75, 75, 75, 75, 75, 75, 76, 76, 76, 76, 76, 76, 77, 77, 77,
        77, 77, 77, 78, 78, 78, 78, 78, 78, 79, 79, 79, 79, 79, 79, 80, 80, 80, 80, 80,
        81, 81, 81, 81, 81, 82, 82, 82, 82, 82, 83, 83, 83, 83, 84, 84, 84, 84, 84, 85,
        85, 85, 85, 86, 86, 86, 86, 87, 87, 87, 87, 87, 88, 88, 88, 89, 89, 89, 89, 90,
        90, 90, 90, 91, 91, 91, 91, 92, 92, 92, 93, 93, 93, 93, 94, 94, 94, 95, 95, 95,
        96, 96, 96, 97, 97, 97, 97, 98, 98, 98, 99, 99, 99, 100, 100, 100, 101, 101, 102, 102,
        102, 103, 103, 103, 104, 104, 104, 105, 105, 106, 106, 106, 107, 107, 107, 108, 108, 109, 109, 109,
        110, 110, 111, 111, 112, 112, 112, 113, 113, 114, 114, 115, 115, 115, 116, 116, 117, 117, 118, 118,
        119, 119, 120, 120, 120, 121, 121, 122, 122, 123, 123, 124, 124, 125, 125, 126, 126, 127, 127, 128,
        128, 129, 129, 130, 131, 131, 132, 132, 133, 133, 134, 134, 135, 136, 136, 137, 137, 138, 138, 139,
        140, 140, 141, 141, 142, 143, 143, 144, 144, 145, 146, 146, 147, 148, 148, 149, 149, 150, 151, 151,
        152, 153, 153, 154, 155, 155, 156, 157, 157, 158, 159, 160, 160, 161, 162, 162, 163, 164, 165, 165,
        166, 167, 167, 168, 169, 170, 170, 171, 172, 173, 174, 174, 175, 176, 177, 177, 178, 179, 180, 181,
        182, 182, 183, 184, 185, 186, 186, 187, 188, 189, 190, 191, 192, 193, 193, 194, 195, 196, 197, 198,
        199, 200, 201, 201, 202, 203, 204, 205, 206, 207, 208, 209, 210, 211, 212, 213, 214, 215, 216, 217,
        218, 219, 220, 221, 222, 223, 224, 225, 226, 227, 228, 229, 230, 231, 232, 233, 234, 235, 237, 238,
        239, 240, 241, 242, 243, 244, 245, 247, 248, 249, 250, 251, 252, 253
    };
}

internal sealed class RollingDigest
{
    readonly uint[] state = {
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19
    };
    static readonly uint[] K = {
        0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
        0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
        0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
        0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
        0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
    };
    readonly byte[] block = new byte[64];
    ulong length;

    internal void Append(ReadOnlySpan<byte> input)
    {
        while (!input.IsEmpty)
        {
            int p = (int)(length & 63);
            int n = Math.Min(64 - p, input.Length);
            input[..n].CopyTo(block.AsSpan(p));
            input = input[n..];
            length += (ulong)n;
            if (p + n == 64) Compress();
        }
    }

    internal string Finish()
    {
        int p = (int)(length & 63);
        block[p++] = 128;
        block.AsSpan(p).Clear();
        if (p > 56)
        {
            Compress();
            block.AsSpan().Clear();
        }
        BinaryPrimitives.WriteUInt64BigEndian(block.AsSpan(56), length * 8);
        Compress();
        return string.Concat(state.Select(x => x.ToString("x8")));
    }

    void Compress()
    {
        Span<uint> words = stackalloc uint[64];
        for (int i = 0; i < 16; i++)
            words[i] = BinaryPrimitives.ReadUInt32BigEndian(block.AsSpan(4 * i));
        for (int i = 16; i < 64; i++)
        {
            uint x = words[i - 15], y = words[i - 2];
            words[i] = words[i - 16] + words[i - 7] +
                (RotateRight(x, 7) ^ RotateRight(x, 18) ^ (x >> 3)) +
                (RotateRight(y, 17) ^ RotateRight(y, 19) ^ (y >> 10));
        }
        uint a = state[0], b = state[1], c = state[2], d = state[3];
        uint e = state[4], f = state[5], g = state[6], h = state[7];
        for (int i = 0; i < 64; i++)
        {
            uint u = h + (RotateRight(e, 6) ^ RotateRight(e, 11) ^ RotateRight(e, 25)) +
                ((e & f) ^ (~e & g)) + K[i] + words[i];
            uint v = (RotateRight(a, 2) ^ RotateRight(a, 13) ^ RotateRight(a, 22)) +
                ((a & b) ^ (a & c) ^ (b & c));
            h = g; g = f; f = e; e = d + u;
            d = c; c = b; b = a; a = u + v;
        }
        state[0] += a; state[1] += b; state[2] += c; state[3] += d;
        state[4] += e; state[5] += f; state[6] += g; state[7] += h;
    }
}
'''


PROJECT = 'AudioVideoRuntime'
SOURCES = ('CriFormats.cs', 'CheckAudioRuntime.cs', 'UnityFsReader.cs', 'HcaDecoder.cs')
ARTIFACTS = (*SOURCES, PROJECT + '.csproj', PROJECT + '.dll', PROJECT + '.runtimeconfig.json')
DOTNET_ENV = {'DOTNET_CLI_TELEMETRY_OPTOUT': '1', 'DOTNET_NOLOGO': '1'}


def compile_runtime(stage):
    stage = stage.resolve()
    (stage / SOURCES[0]).write_text(CRI_FORMATS, encoding='utf-8', newline='\n')
    (stage / SOURCES[1]).write_bytes((TEMPLATES / 'CheckAudioRuntime.cs.in').read_bytes())
    (stage / SOURCES[2]).write_text(UNITY_FS, encoding='utf-8', newline='\n')
    (stage / SOURCES[3]).write_text(HCA_DECODER, encoding='utf-8', newline='\n')
    project = PROJECT + '.csproj'
    spec = (TEMPLATES / 'Recovery.csproj.in').read_text('utf-8')
    (stage / project).write_text(spec.replace('</PropertyGroup>', '  <Version>3.0.0</Version>\n  </PropertyGroup>'),
                                 encoding='utf-8', newline='\n')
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
    validate_dll((stage / (PROJECT + '.dll')).read_bytes())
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
    pcm = []
    frame_totals = Counter()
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
                # SQLite durations are per channel, rounded to six decimals.
                stats = row.pop('pcm')
                _check(stats['Frames'] == row['frame_count'] and
                       stats['Samples'] == round(row['duration_sec'] * row['sample_rate']) * row['channels'],
                       'waveform PCM')
                frame_totals[kind] += stats['Frames']
                pcm.append(stats)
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
    audio = report['pcm_usm']
    _check(audio['Frames'] == counts['usm_hca_frames'] and
           audio['Samples'] == movie['audio_total_samples'] * movie['audio_channels'] and
           audio['Active'] is True and frame_totals == {'streaming': 109083, 'bundle': 2525911},
           'PCM sources')
    active = sum(p['Active'] is True for p in pcm)
    pcm.append(audio)
    for item in pcm:
        _check(type(item['Frames']) is int and type(item['Samples']) is int and
               math.isfinite(item['PeakAbs']) and math.isfinite(item['Rms']) and
               0 <= item['Rms'] <= min(1, item['PeakAbs'] + 1e-7) and
               item['Active'] is (item['Rms'] > 1e-6) and
               re.fullmatch('[0-9a-f]{64}', item['Digest']), 'PCM statistics')
    digest = sha256()
    for value in sorted(p['Digest'] for p in pcm):
        digest.update(bytes.fromhex(value))
    _check(active > 0 and digest.hexdigest() == report['pcm_digest'], 'PCM digest')
    counts.update(pcm_waveforms_decoded=len(waves), pcm_usm_frames_decoded=audio['Frames'],
                  pcm_total_frames_decoded=sum(p['Frames'] for p in pcm),
                  pcm_total_samples_decoded=sum(p['Samples'] for p in pcm),
                  pcm_non_silent_waveforms=active, pcm_usm_non_silent=1,
                  pcm_decode_errors=0, pcm_non_finite_samples=0)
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
                usm_hca_ciph=movie['hca_header_ciph'], pcm_digest=report['pcm_digest'],
                parity_mismatches=0, errors=[])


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
