"""Build and verify the standalone streaming CRI metadata readers."""
import ast
from collections import Counter
from contextlib import closing
from hashlib import sha256
import getpass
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
catalog_def = _definitions('snapshot', 'CATALOG')
publish_atomic_set = _definitions('recover_media_and_ui', 'publish_atomic_set',
                                  Path=Path, uuid=uuid).publish_atomic_set
VERSION = '4.6.4'
TEMPLATES = Path(__file__).resolve().parent / 'recovery_templates'
STREAMING = Path.home() / 'DisgaeaRPG/DisgaeaRPG_Data/StreamingAssets'
PATH_PATTERN = re.compile(
    r'[a-z]:[/\\]|\\\\[^\\/\s]+|(?<![\w.])/(?:[^\s]|$)|'
    r'/(?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    r'private|volumes|system|applications|library)(?:/|$)', re.I)


def validate_text(value, usernames=None):
    if not isinstance(value, str):
        raise TypeError('Expected text')
    if PATH_PATTERN.search(value) or filters.EXCLUDED.search(value) or filters.SENSITIVE.search(value):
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
    if isinstance(value, dict):
        for name, child in value.items():
            if not isinstance(name, str):
                raise TypeError('Expected JSON object name')
            if name != 'dll_sha256':
                validate_text(name, usernames)
            validate_json(child, usernames)
    elif isinstance(value, list):
        for child in value:
            validate_json(child, usernames)
    elif isinstance(value, str):
        validate_text(value, usernames)
    elif value is not None and not isinstance(value, (int, float, bool)):
        raise TypeError('Expected JSON value')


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
    return pins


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
    static uint Tag(ReadOnlySpan<byte> data, int p) => U32(data, p) & 0x7f7f7f7f;

    public static HcaInfo Read(ReadOnlySpan<byte> data, bool headerOnly = false)
    {
        Require(data.Length >= 24 && Tag(data, 0) == 0x48434100 && Tag(data, 8) == 0x666d7400);
        int end = U16(data, 6), channels = data[12], rate = (int)(U32(data, 12) & 0xffffff);
        uint frames = U32(data, 16);
        int delay = U16(data, 20), padding = U16(data, 22);
        long samples = frames * 1024L - delay - padding;
        Require(end >= 36 && end <= data.Length && channels > 0 && rate > 0 && samples > 0);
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
        Require(frameSize >= 0 && (headerOnly || frames * (long)frameSize <= data.Length - end));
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
        var waves = new UtfTable(root.Blob("WaveformTable")).Rows;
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
    long audioFrames, videoFrames;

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
                    Require(length == Hca.FrameSize && U16(Read(reader, 2), 0) == 0xffff);
                    audioFrames++;
                }
            }
            else if (kind == 0 && magic == "@SFV")
            {
                Require(length > 0 && Picture != null);
                if (videoFrames == 0)
                {
                    Require(length >= 32);
                    var ivf = Read(reader, 32);
                    Require(U32(ivf, 0) == 0x444b4946 && U32(ivf, 8) == 0x56503930 &&
                        BinaryPrimitives.ReadUInt16LittleEndian(ivf.AsSpan(12)) == Picture.Width &&
                        BinaryPrimitives.ReadUInt16LittleEndian(ivf.AsSpan(14)) == Picture.Height &&
                        BinaryPrimitives.ReadUInt32LittleEndian(ivf.AsSpan(16)) == Picture.Numerator &&
                        BinaryPrimitives.ReadUInt32LittleEndian(ivf.AsSpan(20)) == Picture.Denominator &&
                        BinaryPrimitives.ReadUInt32LittleEndian(ivf.AsSpan(24)) == Picture.Frames);
                }
                videoFrames++;
            }
            TotalBytes += total;
            input.Position = TotalBytes;
        }
        Require(Streams.Count > 0 && Picture != null && Sound != null && Hca != null &&
            metadata == Hca && audioFrames == Hca.Frames && videoFrames == Picture.Frames &&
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
SOURCES = ('CriFormats.cs', 'CheckAudioRuntime.cs')
ARTIFACTS = (*SOURCES, PROJECT + '.csproj', PROJECT + '.dll', PROJECT + '.runtimeconfig.json')
DOTNET_ENV = {'DOTNET_CLI_TELEMETRY_OPTOUT': '1', 'DOTNET_NOLOGO': '1'}


def compile_runtime(stage):
    stage = stage.resolve()
    (stage / SOURCES[0]).write_text(CRI_FORMATS, encoding='utf-8', newline='\n')
    (stage / SOURCES[1]).write_bytes((TEMPLATES / 'CheckAudioRuntime.cs.in').read_bytes())
    project = PROJECT + '.csproj'
    (stage / project).write_bytes((TEMPLATES / 'Recovery.csproj.in').read_bytes())
    for name in SOURCES:
        validate_text((stage / name).read_text('utf-8'))
    subprocess.run(['dotnet', 'build', project, '-c', 'Release', '--nologo', '-v:q',
                    f'-p:RestoreSources={stage}', '-p:TreatWarningsAsErrors=true',
                    '-p:UseAppHost=false', '-p:DebugType=None', '-p:Deterministic=true',
                    f'-p:PathMap={stage}=.'], cwd=stage, check=True,
                   env={**os.environ, **DOTNET_ENV})
    for name in ARTIFACTS[3:]:
        (stage / 'bin/Release/net6.0' / name).replace(stage / name)
    validate_json(json.loads((stage / ARTIFACTS[-1]).read_bytes()))
    return stage / (PROJECT + '.dll')


def run_runtime(dll, streaming, schemas=None):
    command = ['dotnet', str(dll), str(streaming)]
    if schemas is not None:
        command.append('--check-columns')
    proc = subprocess.run(command, input=json.dumps(schemas).encode(), capture_output=True,
                          env={**os.environ, **DOTNET_ENV})
    if proc.returncode:
        raise ValueError('Compiled runtime rejected streaming input')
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


def _schemas(db):
    schemas = {}
    for name, columns in db.execute('SELECT table_name,columns_json FROM acf_metadata'):
        names = json.loads(columns)
        _check(json.dumps(names, separators=(',', ':')) == columns, 'acf_metadata')
        schemas[name] = names
    return schemas


def _compare(db, table, records, condition=''):
    cursor = db.execute(f'SELECT * FROM {table} {condition}')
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
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError('Malformed audio runtime report') from exc


def _verify_rows(db, report, manifest):
    files, movie_digest = manifest
    _check(report['files'] == [Path(name).name for name in files], 'streaming_files')
    _check(report['columns_match'] is True, 'acf_metadata')
    schemas = _schemas(db)
    tables = report['acf_metadata']
    _compare(db, 'acf_metadata', [
        dict(t, rel_path='sound.acf', columns_json=json.dumps(schemas.get(t['table_name']), separators=(',', ':')))
        for t in tables])

    # Ordinals identify duplicate basenames without exporting relative paths.
    ids = dict(db.execute("SELECT acb_path,sheet_id FROM sheets WHERE source_kind='streaming'"))
    sheets, cues, waves = [], [], []
    used = {'sound.acf'}
    for original in report['sheets']:
        sheet = original.copy()
        i, j = sheet.pop('acb_index'), sheet.pop('awb_index')
        _check(0 <= i < len(files) and -1 <= j < len(files) and files[i] in ids, 'sheets')
        acb, awb = files[i], None if j == -1 else files[j]
        sid = ids[acb]
        used.add(acb)
        if awb:
            used.add(awb)
        for pos, name in enumerate(sheet.pop('cues')):
            cues.append(dict(sheet_id=sid, pos=pos, cue_name=name))
        for item in sheet.pop('waveforms'):
            row = dict(item, sheet_id=sid)
            row['encrypted'] = row.pop('encType')
            waves.append(row)
        sheets.append(dict(sheet, sheet_id=sid, acb_path=acb, awb_path=awb))
    _check(used == set(files), 'streaming_files')
    _compare(db, 'sheets', sheets, "WHERE source_kind='streaming'")
    condition = "WHERE sheet_id IN (SELECT sheet_id FROM sheets WHERE source_kind='streaming')"
    _compare(db, 'cues', cues, condition)
    _compare(db, 'waveforms', waves, condition)

    movie = dict(report['usm'], sha256=movie_digest)
    movie['hca_header_encrypted'] = movie.pop('encType')
    _compare(db, 'usm_files', [movie])
    streams, chunks = report['usm_streams'], report['usm_chunks']
    _compare(db, 'usm_streams', [dict(s, rel_path=movie['rel_path'], pos=i)
                                 for i, s in enumerate(streams)])
    _compare(db, 'usm_chunks', [dict(c, rel_path=movie['rel_path']) for c in chunks])
    _check(report['video_format'] == 'VP9' and report['audio_format'] == 'HCA', 'usm_files')
    counts = dict(acf_tables=len(tables) - 1,
                  acf_rows=sum(t['row_count'] for t in tables if t['table_name'] != '__root__'),
                  streaming_sheets=len(sheets), streaming_cues=len(cues), streaming_waveforms=len(waves),
                  plain_hca=sum(w['ciph'] == 0 for w in waves),
                  protected_hca=sum(w['ciph'] != 0 for w in waves))
    _check(all(report[k] == n for k, n in counts.items()) and counts['protected_hca'] == 0, 'totals')
    return dict(counts, usm_size=movie['size'], usm_chunks=movie['chunk_count'],
                usm_aligned=movie['aligned'], usm_streams=len(streams), usm_chunk_groups=len(chunks),
                usm_hca_ciph=movie['hca_header_ciph'], parity_mismatches=0, errors=[])


def build(out=None, cache=None, metadata=None, streaming=None):
    out = locations.OUT if out is None else Path(out)
    streaming = STREAMING if streaming is None else Path(streaming)
    recovery = out / 'recovery'
    target = recovery / 'audio_runtime'
    pins = read_pins(out, cache, metadata)
    data = (recovery / 'audio_video.sqlite3').read_bytes()
    _check(sha256(data).hexdigest() == pins['database'], 'database')
    with closing(sqlite3.connect(':memory:')) as db, TemporaryDirectory(dir=recovery) as tmp:
        db.deserialize(data)
        db.execute('PRAGMA query_only=ON')
        manifest = _manifest(db, streaming)
        stage = Path(tmp).resolve()
        dll = compile_runtime(stage)
        report = run_runtime(dll, streaming, _schemas(db))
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
        _check(_manifest(db, streaming) == manifest, 'streaming inputs')
        _check(read_pins(out, cache, metadata) == pins, 'input pins')
        target.mkdir(exist_ok=True)
        publish_atomic_set(pairs)
    return summary


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
