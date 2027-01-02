"""Build and verify the standalone clean-room C# UnityFS + Texture2D pixel codec and Crunch validator."""
from contextlib import ExitStack, closing, contextmanager
from functools import lru_cache
import getpass
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
from tempfile import TemporaryDirectory

from ui_trace import CATALOG_464, CATALOG_PATH, METADATA, OUT, _definitions, recover_media_and_ui

filters = _definitions('metadata_extract', 'EXCLUDED', 'SENSITIVE', re=re)
locations = _definitions('compare_dmm', 'DEFAULT_CACHE', 'OUT', Path=Path)
catalog_def = _definitions('snapshot', 'CATALOG', 'catalog_from', gzip=gzip, json=json)
publish_atomic_set = recover_media_and_ui.publish_atomic_set

VERSION = '4.6.4'
METADATA_464 = '13a3adb0b50be36b0e0dd087d175ec18a572f70b6149cc5360cef26169a425bf'
DATA_DIR = Path.home() / 'DisgaeaRPG/DisgaeaRPG_Data'
TEMPLATES = Path(__file__).resolve().parent / 'recovery_templates'
SOURCES = ('UnityFsTexReader.cs', 'TextureCodec.cs', 'CheckTextureRuntime.cs')
PROJECT = 'TextureCodecRuntime.csproj'
DLL = 'TextureCodecRuntime.dll'
CONFIG = 'TextureCodecRuntime.runtimeconfig.json'
ARTIFACTS = (*SOURCES, PROJECT, DLL, CONFIG, 'verified.json')
SUMMARY = 'texture_runtime_summary.json'
MANIFEST = 'texture_manifest.bin'
ENV = {'DOTNET_CLI_TELEMETRY_OPTOUT': '1', 'DOTNET_NOLOGO': '1'}

PATH_PATTERN = re.compile(
    r'file:|[a-z]:[/\\]|\\\\|//|(?<![\w.])/(?:[^\s]|$)|'
    r'/(?:etc|home|users|usr|lib|bin|sbin|srv|var|tmp|opt|root|mnt|workspace|'
    r'private|volumes|system|applications|library)(?:[/\\]|\b)', re.I)
EXTRA = re.compile(r'key|crypt|sign|cert|license', re.I)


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
    if not isinstance(value, str):
        raise TypeError('Expected text')
    if usernames is None:
        usernames = local_usernames()
    if (PATH_PATTERN.search(value) or filters.EXCLUDED.search(value)
            or filters.SENSITIVE.search(value) or EXTRA.search(value)
            or any(n and username_pattern(n).search(value) for n in usernames)):
        raise ValueError('Disallowed texture runtime text')


def validate_json(value, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    if isinstance(value, dict):
        for name, child in value.items():
            if not isinstance(name, str):
                raise TypeError('Expected JSON object name')
            if name not in ('dll_sha256',):
                validate_text(name, usernames)
            validate_json(child, usernames)
    elif isinstance(value, list):
        for child in value:
            validate_json(child, usernames)
    elif isinstance(value, str):
        validate_text(value, usernames)
    elif value is not None and type(value) not in (int, float, bool):
        raise TypeError('Expected JSON value')


def validate_dll(data, usernames=None):
    if usernames is None:
        usernames = local_usernames()
    for name in filter(None, usernames):
        for encoding in ('utf-8', 'utf-16le'):
            literal = re.escape(name.encode(encoding))
            if len(name) < 3:
                sep = rb'[/\\]' if encoding == 'utf-8' else rb'[/\\]\x00'
                literal = sep + literal + rb'(?:' + sep + rb'|$)'
            if re.search(literal, data, re.I):
                raise ValueError('Local user in texture runtime binary')


def digest(path):
    h = sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def check(ok, label):
    if not ok:
        raise ValueError('Texture runtime mismatch in ' + label)


UNITY_FS_TEX_READER = r'''using System.Buffers.Binary;
using System.Text;
using static Recovered.TextureRuntime.TexCheck;

namespace Recovered.TextureRuntime;

public static class TexCheck
{
    public static void Require(bool ok)
    {
        if (!ok) throw new InvalidDataException("Invalid container structure");
    }

    internal static int U16BE(ReadOnlySpan<byte> data, int pos) =>
        BinaryPrimitives.ReadUInt16BigEndian(data[pos..]);
    internal static uint U32BE(ReadOnlySpan<byte> data, int pos) =>
        BinaryPrimitives.ReadUInt32BigEndian(data[pos..]);
}

public sealed record Texture2DRecord(
    long PathId,
    int Width,
    int Height,
    int Format,
    int MipCount,
    uint CompleteImageSize,
    ReadOnlyMemory<byte> Data)
{
    public bool IsEmpty => Width == 0 || Height == 0 || Data.Length == 0;
}

public static class UnityFsTexReader
{
    const int Limit = 128 << 20;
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
        public byte Byte() => Take(1)[0];
        public int Big() => BinaryPrimitives.ReadInt32BigEndian(Take(4));
        public long Big64() => BinaryPrimitives.ReadInt64BigEndian(Take(8));
        public int Little() => BinaryPrimitives.ReadInt32LittleEndian(Take(4));
        public uint LittleU32() => BinaryPrimitives.ReadUInt32LittleEndian(Take(4));
        public short Little16() => BinaryPrimitives.ReadInt16LittleEndian(Take(2));
        public long Little64() => BinaryPrimitives.ReadInt64LittleEndian(Take(8));
        public ulong LittleU64() => BinaryPrimitives.ReadUInt64LittleEndian(Take(8));
        public void Align(int n) => Take(-Pos & (n - 1));
        public string CString()
        {
            int n = data[Pos..].IndexOf((byte)0);
            Require(n >= 0 && n <= 4096);
            return Utf8.GetString(Take(n + 1)[..n]);
        }
        public string AlignedString()
        {
            int n = Little();
            Require(n >= 0 && n <= Remaining && n <= 65536);
            string s = Utf8.GetString(Take(n));
            Align(4);
            return s;
        }
    }

    static int Lz4Length(ref Cursor input, int part, int room)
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
            int n = Lz4Length(ref input, control >> 4, dst.Length - pos);
            input.Take(n).CopyTo(dst[pos..]);
            pos += n;
            if (input.Remaining == 0)
            {
                Require(pos == dst.Length);
                return;
            }
            int distance = BinaryPrimitives.ReadUInt16LittleEndian(input.Take(2));
            Require(distance > 0 && distance <= pos);
            n = 4 + Lz4Length(ref input, control & 15, dst.Length - pos - 4);
            for (int i = 0; i < n; i++, pos++) dst[pos] = dst[pos - distance];
        }
    }

    static void DecodeBlock(ReadOnlySpan<byte> src, Span<byte> dst, int flags)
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

    static string BaseName(string s)
    {
        int slash = Math.Max(s.LastIndexOf((char)47), s.LastIndexOf((char)92));
        return slash >= 0 ? s[(slash + 1)..] : s;
    }

    public static List<Texture2DRecord> ReadBundle(string path)
    {
        using var file = File.OpenRead(path);
        Require(file.Length is > 0 and <= Limit);
        var bytes = new byte[(int)file.Length];
        int totalRead = 0;
        while (totalRead < bytes.Length)
        {
            int got = file.Read(bytes, totalRead, bytes.Length - totalRead);
            Require(got > 0);
            totalRead += got;
        }
        var h = new Cursor(bytes);
        Require(h.CString() == "UnityFS" && h.Big() is 7 or 8);
        h.CString();
        h.CString();
        Require(h.Big64() == bytes.Length);
        int packed = h.Big(), raw = h.Big(), flags = h.Big();
        h.Align(16);
        Require((flags & ~0x2ff) == 0 && (flags & 64) != 0 &&
            packed > 0 && packed <= h.Remaining && raw is > 0 and <= (8 << 20));
        bool atEnd = (flags & 128) != 0;
        var info = new byte[raw];
        DecodeBlock(atEnd ? bytes.AsSpan(bytes.Length - packed) : h.Take(packed), info, flags);
        if ((flags & 512) != 0) h.Align(16);
        var blocks = new Cursor(info);
        blocks.Take(16);
        int blockCount = blocks.Big();
        Require(blockCount > 0 && blockCount <= blocks.Remaining / 10);
        var sizes = new (int Raw, int Packed, int Mode)[blockCount];
        int total = 0, available = h.Remaining - (atEnd ? packed : 0);
        for (int i = 0; i < blockCount; i++)
        {
            int n = blocks.Big(), m = blocks.Big();
            Require(n > 0 && n <= Limit - total && m > 0 && m <= available);
            sizes[i] = (n, m, U16BE(blocks.Take(2), 0));
            total += n;
            available -= m;
        }
        Require(available == 0);
        int nodeCount = blocks.Big();
        Require(nodeCount > 0 && nodeCount <= 1024);
        var nodes = new (long Start, long Length, int NodeFlags, string Path)[nodeCount];
        for (int i = 0; i < nodeCount; i++)
        {
            long start = blocks.Big64(), length = blocks.Big64();
            int nflags = blocks.Big();
            string npath = blocks.CString();
            Require(start >= 0 && length >= 0 && length <= total && start <= total - length);
            nodes[i] = (start, length, nflags, npath);
        }
        Require(blocks.Remaining == 0);

        var data = new byte[total];
        int pos = 0;
        foreach (var b in sizes)
        {
            DecodeBlock(h.Take(b.Packed), data.AsSpan(pos, b.Raw), b.Mode);
            pos += b.Raw;
        }

        var resources = new Dictionary<string, ReadOnlyMemory<byte>>(StringComparer.OrdinalIgnoreCase);
        foreach (var node in nodes)
        {
            if (node.Path.EndsWith(".resS", StringComparison.OrdinalIgnoreCase)
                || node.Path.EndsWith(".resource", StringComparison.OrdinalIgnoreCase))
            {
                resources[BaseName(node.Path)] = data.AsMemory((int)node.Start, (int)node.Length);
            }
        }

        ReadOnlyMemory<byte> ResolveBundleStream(string streamPath, ulong offset, uint size)
        {
            if (size == 0) return ReadOnlyMemory<byte>.Empty;
            string name = BaseName(streamPath);
            Require(resources.TryGetValue(name, out var res));
            Require(offset <= (ulong)res.Length && size <= (ulong)res.Length - offset);
            return res.Slice((int)offset, (int)size);
        }

        var result = new List<Texture2DRecord>();
        foreach (var node in nodes)
        {
            if ((node.NodeFlags & 4) == 0) continue;
            if (node.Path.EndsWith(".resS", StringComparison.OrdinalIgnoreCase)
                || node.Path.EndsWith(".resource", StringComparison.OrdinalIgnoreCase)) continue;
            ParseSerialized(data.AsMemory((int)node.Start, (int)node.Length), ResolveBundleStream, result);
        }
        result.Sort((a, b) => a.PathId.CompareTo(b.PathId));
        return result;
    }

    public static List<Texture2DRecord> ReadBaseFile(string filePath, string dataDir)
    {
        var bytes = File.ReadAllBytes(filePath);
        Require(bytes.Length > 0 && bytes.Length <= Limit);
        var openStreams = new Dictionary<string, FileStream>(StringComparer.OrdinalIgnoreCase);
        try
        {
            ReadOnlyMemory<byte> ResolveDiskStream(string streamPath, ulong offset, uint size)
            {
                if (size == 0) return ReadOnlyMemory<byte>.Empty;
                string name = BaseName(streamPath);
                Require(name.Length > 0 && !name.Contains("..") && !name.Contains(':'));
                if (!openStreams.TryGetValue(name, out var fs))
                {
                    fs = File.OpenRead(Path.Combine(dataDir, name));
                    openStreams[name] = fs;
                }
                Require(offset <= (ulong)fs.Length && size <= (ulong)fs.Length - offset);
                var buf = new byte[(int)size];
                fs.Position = (long)offset;
                int got = 0;
                while (got < buf.Length)
                {
                    int n = fs.Read(buf, got, buf.Length - got);
                    Require(n > 0);
                    got += n;
                }
                return buf;
            }

            var result = new List<Texture2DRecord>();
            ParseSerialized(bytes, ResolveDiskStream, result);
            result.Sort((a, b) => a.PathId.CompareTo(b.PathId));
            return result;
        }
        finally
        {
            foreach (var fs in openStreams.Values) fs.Dispose();
        }
    }

    static void ParseSerialized(
        ReadOnlyMemory<byte> file,
        Func<string, ulong, uint, ReadOnlyMemory<byte>> resolveStream,
        List<Texture2DRecord> output)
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
            meta.Take(1);
            short scriptIdx = meta.Little16();
            if (classes[i] == 114 || scriptIdx >= 0) meta.Take(16);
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
        Require(objects >= 0 && objects <= meta.Remaining / 24);
        for (int i = 0; i < objects; i++)
        {
            meta.Align(4);
            long pathId = meta.Little64();
            long start = meta.Little64();
            int size = meta.Little(), type = meta.Little();
            Require(type >= 0 && type < count && start >= 0 && size >= 0 &&
                start <= file.Length - offset - size);
            if (classes[type] != 28) continue;
            var obj = file.Slice((int)(offset + start), size);
            output.Add(ParseTexture2D(pathId, obj, resolveStream));
        }
    }

    static Texture2DRecord ParseTexture2D(
        long pathId,
        ReadOnlyMemory<byte> obj,
        Func<string, ulong, uint, ReadOnlyMemory<byte>> resolveStream)
    {
        var c = new Cursor(obj.Span);
        c.AlignedString();
        c.Little();
        c.Byte();
        c.Byte();
        c.Align(4);
        int width = c.Little();
        int height = c.Little();
        uint completeSize = c.LittleU32();
        c.Little();
        int format = c.Little();
        int mipCount = c.Little();
        c.Byte();
        c.Byte();
        c.Byte();
        c.Align(4);
        c.AlignedString();
        c.Byte();
        c.Align(4);
        c.Little();
        c.Little();
        c.Little();
        c.Take(24);
        c.Little();
        c.Little();
        int blobLen = c.Little();
        Require(blobLen >= 0 && blobLen <= c.Remaining);
        c.Take(blobLen);
        c.Align(4);
        int imgLen = c.Little();
        Require(imgLen >= 0 && imgLen <= c.Remaining);
        int imgPos = c.Pos;
        c.Take(imgLen);
        c.Align(4);
        ulong streamOffset = c.LittleU64();
        uint streamSize = c.LittleU32();
        string streamPath = c.AlignedString();
        Require(c.Remaining == 0);
        Require(width >= 0 && height >= 0);

        ReadOnlyMemory<byte> payload;
        if (imgLen > 0)
        {
            payload = obj.Slice(imgPos, imgLen);
        }
        else if (streamSize > 0)
        {
            payload = resolveStream(streamPath, streamOffset, streamSize);
        }
        else
        {
            payload = ReadOnlyMemory<byte>.Empty;
        }
        return new(pathId, width, height, format, mipCount, completeSize, payload);
    }
}
'''


TEXTURE_CODEC = r'''using System.Buffers.Binary;
using static System.Numerics.BitOperations;
using static Recovered.TextureRuntime.TexCheck;

namespace Recovered.TextureRuntime;

public sealed record CrunchValidation(
    bool HeaderCrcOk,
    bool DataCrcOk,
    int HeaderSize,
    int Levels,
    int Faces,
    int CrnFmt);

public static class TextureCodec
{
    static int Expand5(int v) => (v << 3) | (v >> 2);
    static int Expand6(int v) => (v << 2) | (v >> 4);

    public static void DecodeMip0(int width, int height, int format, ReadOnlySpan<byte> src, Span<byte> dst)
    {
        Require(width > 0 && height > 0 && dst.Length == checked(width * height * 4));
        switch (format)
        {
            case 1:
                DecodeAlpha8(width, height, src, dst);
                break;
            case 3:
                DecodeRgb24(width, height, src, dst);
                break;
            case 4:
                DecodeRgba32(width, height, src, dst);
                break;
            case 10:
                DecodeDxt1(width, height, src, dst);
                break;
            case 12:
                DecodeDxt5(width, height, src, dst);
                break;
            default:
                throw new InvalidDataException("Unsupported texture format");
        }
    }

    static void DecodeAlpha8(int width, int height, ReadOnlySpan<byte> src, Span<byte> dst)
    {
        int pixels = checked(width * height);
        Require(src.Length >= pixels);
        for (int i = 0, p = 0; i < pixels; i++, p += 4)
        {
            dst[p] = 255;
            dst[p + 1] = 255;
            dst[p + 2] = 255;
            dst[p + 3] = src[i];
        }
    }

    static void DecodeRgb24(int width, int height, ReadOnlySpan<byte> src, Span<byte> dst)
    {
        int pixels = checked(width * height);
        Require(src.Length >= checked(pixels * 3));
        for (int s = 0, d = 0; d < dst.Length; s += 3, d += 4)
        {
            dst[d] = src[s];
            dst[d + 1] = src[s + 1];
            dst[d + 2] = src[s + 2];
            dst[d + 3] = 255;
        }
    }

    static void DecodeRgba32(int width, int height, ReadOnlySpan<byte> src, Span<byte> dst)
    {
        Require(src.Length >= dst.Length);
        src[..dst.Length].CopyTo(dst);
    }

    static void DecodeDxt1(int width, int height, ReadOnlySpan<byte> src, Span<byte> dst)
    {
        int bw = (width + 3) >> 2;
        int bh = (height + 3) >> 2;
        Require(src.Length >= checked(bw * bh * 8));
        Span<byte> pal = stackalloc byte[16];
        int off = 0;
        for (int by = 0; by < bh; by++)
        {
            for (int bx = 0; bx < bw; bx++)
            {
                ushort c0 = BinaryPrimitives.ReadUInt16LittleEndian(src.Slice(off, 2));
                ushort c1 = BinaryPrimitives.ReadUInt16LittleEndian(src.Slice(off + 2, 2));
                uint idx = BinaryPrimitives.ReadUInt32LittleEndian(src.Slice(off + 4, 4));
                off += 8;

                int r0 = Expand5((c0 >> 11) & 31);
                int g0 = Expand6((c0 >> 5) & 63);
                int b0 = Expand5(c0 & 31);
                int r1 = Expand5((c1 >> 11) & 31);
                int g1 = Expand6((c1 >> 5) & 63);
                int b1 = Expand5(c1 & 31);

                pal[0] = (byte)r0; pal[1] = (byte)g0; pal[2] = (byte)b0; pal[3] = 255;
                pal[4] = (byte)r1; pal[5] = (byte)g1; pal[6] = (byte)b1; pal[7] = 255;
                if (c0 > c1)
                {
                    pal[8] = (byte)((2 * r0 + r1) / 3);
                    pal[9] = (byte)((2 * g0 + g1) / 3);
                    pal[10] = (byte)((2 * b0 + b1) / 3);
                    pal[11] = 255;
                    pal[12] = (byte)((r0 + 2 * r1) / 3);
                    pal[13] = (byte)((g0 + 2 * g1) / 3);
                    pal[14] = (byte)((b0 + 2 * b1) / 3);
                    pal[15] = 255;
                }
                else
                {
                    pal[8] = (byte)((r0 + r1) >> 1);
                    pal[9] = (byte)((g0 + g1) >> 1);
                    pal[10] = (byte)((b0 + b1) >> 1);
                    pal[11] = 255;
                    pal[12] = 0; pal[13] = 0; pal[14] = 0; pal[15] = 0;
                }

                int yBase = by << 2;
                int xBase = bx << 2;
                for (int py = 0; py < 4; py++)
                {
                    int y = yBase + py;
                    if (y >= height) break;
                    int rowBase = y * width;
                    for (int px = 0; px < 4; px++)
                    {
                        int x = xBase + px;
                        int code = (int)((idx >> (2 * ((py << 2) + px))) & 3);
                        if (x >= width) continue;
                        int d = (rowBase + x) << 2;
                        int s = code << 2;
                        dst[d] = pal[s];
                        dst[d + 1] = pal[s + 1];
                        dst[d + 2] = pal[s + 2];
                        dst[d + 3] = pal[s + 3];
                    }
                }
            }
        }
    }

    static void DecodeDxt5(int width, int height, ReadOnlySpan<byte> src, Span<byte> dst)
    {
        int bw = (width + 3) >> 2;
        int bh = (height + 3) >> 2;
        Require(src.Length >= checked(bw * bh * 16));
        Span<byte> apal = stackalloc byte[8];
        Span<byte> cpal = stackalloc byte[12];
        int off = 0;
        for (int by = 0; by < bh; by++)
        {
            for (int bx = 0; bx < bw; bx++)
            {
                int a0 = src[off];
                int a1 = src[off + 1];
                ulong abits = (ulong)src[off + 2]
                    | ((ulong)src[off + 3] << 8)
                    | ((ulong)src[off + 4] << 16)
                    | ((ulong)src[off + 5] << 24)
                    | ((ulong)src[off + 6] << 32)
                    | ((ulong)src[off + 7] << 40);
                ushort c0 = BinaryPrimitives.ReadUInt16LittleEndian(src.Slice(off + 8, 2));
                ushort c1 = BinaryPrimitives.ReadUInt16LittleEndian(src.Slice(off + 10, 2));
                uint idx = BinaryPrimitives.ReadUInt32LittleEndian(src.Slice(off + 12, 4));
                off += 16;

                apal[0] = (byte)a0;
                apal[1] = (byte)a1;
                if (a0 > a1)
                {
                    apal[2] = (byte)((6 * a0 + 1 * a1) / 7);
                    apal[3] = (byte)((5 * a0 + 2 * a1) / 7);
                    apal[4] = (byte)((4 * a0 + 3 * a1) / 7);
                    apal[5] = (byte)((3 * a0 + 4 * a1) / 7);
                    apal[6] = (byte)((2 * a0 + 5 * a1) / 7);
                    apal[7] = (byte)((1 * a0 + 6 * a1) / 7);
                }
                else
                {
                    apal[2] = (byte)((4 * a0 + 1 * a1) / 5);
                    apal[3] = (byte)((3 * a0 + 2 * a1) / 5);
                    apal[4] = (byte)((2 * a0 + 3 * a1) / 5);
                    apal[5] = (byte)((1 * a0 + 4 * a1) / 5);
                    apal[6] = 0;
                    apal[7] = 255;
                }

                int r0 = Expand5((c0 >> 11) & 31);
                int g0 = Expand6((c0 >> 5) & 63);
                int b0 = Expand5(c0 & 31);
                int r1 = Expand5((c1 >> 11) & 31);
                int g1 = Expand6((c1 >> 5) & 63);
                int b1 = Expand5(c1 & 31);

                cpal[0] = (byte)r0; cpal[1] = (byte)g0; cpal[2] = (byte)b0;
                cpal[3] = (byte)r1; cpal[4] = (byte)g1; cpal[5] = (byte)b1;
                cpal[6] = (byte)((2 * r0 + r1) / 3);
                cpal[7] = (byte)((2 * g0 + g1) / 3);
                cpal[8] = (byte)((2 * b0 + b1) / 3);
                cpal[9] = (byte)((r0 + 2 * r1) / 3);
                cpal[10] = (byte)((g0 + 2 * g1) / 3);
                cpal[11] = (byte)((b0 + 2 * b1) / 3);

                int yBase = by << 2;
                int xBase = bx << 2;
                for (int py = 0; py < 4; py++)
                {
                    int y = yBase + py;
                    if (y >= height) break;
                    int rowBase = y * width;
                    for (int px = 0; px < 4; px++)
                    {
                        int x = xBase + px;
                        if (x >= width) continue;
                        int pi = (py << 2) + px;
                        int code = (int)((idx >> (2 * pi)) & 3);
                        int acode = (int)((abits >> (3 * pi)) & 7);
                        int d = (rowBase + x) << 2;
                        int s = code * 3;
                        dst[d] = cpal[s];
                        dst[d + 1] = cpal[s + 1];
                        dst[d + 2] = cpal[s + 2];
                        dst[d + 3] = apal[acode];
                    }
                }
            }
        }
    }

    public static ushort CrnCrc16(ReadOnlySpan<byte> buf)
    {
        uint crc = 0xFFFF;
        for (int i = 0; i < buf.Length; i++)
        {
            crc = ((crc >> 8) | (crc << 8)) & 0xFFFF;
            crc ^= buf[i];
            crc ^= (crc & 0xFF) >> 4;
            crc ^= (crc << 12) & 0xFFFF;
            crc ^= ((crc & 0xFF) << 5) & 0xFFFF;
        }
        return (ushort)((~crc) & 0xFFFF);
    }

    public static CrunchValidation ValidateCrunch(ReadOnlySpan<byte> data, int expectedWidth, int expectedHeight)
    {
        Require(data.Length >= 62);
        int sig = U16BE(data, 0);
        int hdrSize = U16BE(data, 2);
        int hdrCrc = U16BE(data, 4);
        uint dataSize = U32BE(data, 6);
        int dataCrc = U16BE(data, 10);
        int width = U16BE(data, 12);
        int height = U16BE(data, 14);
        int levels = data[16];
        int faces = data[17];
        int crnFmt = data[18];

        Require(sig == 0x4878);
        Require(hdrSize >= 62 && hdrSize <= data.Length);
        Require(dataSize == (uint)data.Length);
        Require(width == expectedWidth && height == expectedHeight);
        Require(faces >= 1 && levels >= 1 && crnFmt == 2);

        bool headerCrcOk = hdrCrc == CrnCrc16(data[6..hdrSize]);
        bool dataCrcOk = dataCrc == CrnCrc16(data[hdrSize..]);
        return new(headerCrcOk, dataCrcOk, hdrSize, levels, faces, crnFmt);
    }
}

public sealed class RollingDigest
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

    public void Append(ReadOnlySpan<byte> input)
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

    public byte[] FinishBytes()
    {
        FinalizeState();
        var outBytes = new byte[32];
        for (int i = 0; i < 8; i++)
            BinaryPrimitives.WriteUInt32BigEndian(outBytes.AsSpan(i * 4, 4), state[i]);
        return outBytes;
    }

    public string FinishHex()
    {
        FinalizeState();
        return string.Concat(state.Select(x => x.ToString("x8")));
    }

    void FinalizeState()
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


@contextmanager
def snapshot(out=OUT, catalog=CATALOG_PATH, metadata=METADATA):
    """Hold validated read transactions across all 4 texture-bearing SQLite DBs."""
    recovery = out / 'recovery'
    db_specs = (
        ('images_and_manifest', 'images_and_manifest.sqlite3', 'images_manifest_summary.json', False),
        ('atlases', 'atlases.sqlite3', 'media_ui_summary.json', False),
        ('static_assets', 'static_assets.sqlite3', 'media_ui_summary.json', False),
        ('base_assets', 'base_assets.sqlite3', 'base_assets_summary.json', True),
    )
    paths = [out / 'code.json', catalog, metadata]
    seen_summaries = set()
    for _, db_name, sum_name, _ in db_specs:
        paths.append(recovery / db_name)
        if sum_name not in seen_summaries:
            paths.append(recovery / sum_name)
            seen_summaries.add(sum_name)
    before = {path: digest(path) for path in paths}
    code = json.loads(paths[0].read_bytes())
    check(code['version'] == VERSION
          and code['dmm_catalog'] == before[catalog] == CATALOG_464
          and code['dmm_metadata_sha256'] == before[metadata] == METADATA_464, 'code pins')
    pins = dict(catalog=before[catalog], metadata=before[metadata], version=VERSION)
    databases = {}
    with ExitStack() as stack:
        for name, db_name, sum_name, has_meta in db_specs:
            summary = json.loads((recovery / sum_name).read_bytes())
            check(summary.get('version') == VERSION
                  and summary.get('catalog') == pins['catalog']
                  and (not has_meta or summary.get('metadata') == pins['metadata'])
                  and summary.get('errors') in ([], 0), name + ' summary')
            db = stack.enter_context(closing(recover_media_and_ui.readonly(recovery / db_name)))
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            check(db.execute('PRAGMA quick_check').fetchall() == [('ok',)], name + ' integrity')
            cols = 'catalog,metadata,version' if has_meta else 'catalog,version'
            expected = (pins['catalog'], pins['metadata'], VERSION) if has_meta else (pins['catalog'], VERSION)
            check(db.execute(f'SELECT {cols} FROM source').fetchall() == [expected], name + ' source')
            databases[name] = db
        yield pins, databases
        check(all(digest(path) == value for path, value in before.items()), 'input drift')


def _pack_string(stream, value):
    raw = value.encode('utf-8')
    stream.write(struct.pack('<i', len(raw)))
    stream.write(raw)


def write_manifest(path, databases, cache=None, data_dir=None):
    cache = locations.DEFAULT_CACHE if cache is None else Path(cache)
    data_dir = DATA_DIR if data_dir is None else Path(data_dir)
    bundle_root = (cache / 'assetbundle').resolve()
    base_root = data_dir.resolve()

    containers = []

    def add_domain(domain_id, is_bundle, container_names, tex_rows):
        grouped = {}
        for cname, pid, w, h, fmt in tex_rows:
            grouped.setdefault(cname, []).append((pid, w, h, fmt))
        for cname in sorted(set(container_names) | set(grouped)):
            rows = sorted(grouped.get(cname, ()), key=lambda r: r[0])
            containers.append((domain_id, is_bundle, cname, rows))

    add_domain(
        0, True,
        [r[0] for r in databases['images_and_manifest'].execute(
            "SELECT bundle FROM manifest WHERE category='images' ORDER BY bundle")],
        databases['images_and_manifest'].execute(
            'SELECT bundle, path_id, width, height, format FROM image_textures').fetchall(),
    )
    add_domain(
        1, True,
        [r[0] for r in databases['atlases'].execute('SELECT bundle FROM bundles ORDER BY bundle')],
        databases['atlases'].execute(
            'SELECT bundle, path_id, width, height, format FROM textures').fetchall(),
    )
    add_domain(
        2, True,
        [r[0] for r in databases['static_assets'].execute(
            'SELECT DISTINCT bundle FROM textures ORDER BY bundle')],
        databases['static_assets'].execute(
            'SELECT bundle, path_id, width, height, format FROM textures').fetchall(),
    )
    add_domain(
        3, False,
        [r[0] for r in databases['base_assets'].execute(
            "SELECT DISTINCT file FROM textures ORDER BY file")],
        databases['base_assets'].execute(
            'SELECT file, path_id, width, height, format FROM textures').fetchall(),
    )

    with path.open('wb') as stream:
        stream.write(b'TEXM')
        _pack_string(stream, str(bundle_root))
        _pack_string(stream, str(base_root))
        stream.write(struct.pack('<i', len(containers)))
        for domain_id, is_bundle, cname, rows in containers:
            stream.write(struct.pack('<BB', domain_id, 1 if is_bundle else 0))
            _pack_string(stream, cname)
            stream.write(struct.pack('<i', len(rows)))
            for pid, w, h, fmt in rows:
                stream.write(struct.pack('<qiii', pid, w, h, fmt))

    return containers


def compile_runtime(stage):
    stage = Path(stage).resolve()
    (stage / SOURCES[0]).write_text(UNITY_FS_TEX_READER, encoding='utf-8', newline='\n')
    (stage / SOURCES[1]).write_text(TEXTURE_CODEC, encoding='utf-8', newline='\n')
    (stage / SOURCES[2]).write_bytes((TEMPLATES / (SOURCES[2] + '.in')).read_bytes())
    (stage / PROJECT).write_bytes((TEMPLATES / 'Recovery.csproj.in').read_bytes())
    for name in SOURCES:
        validate_text((stage / name).read_text('utf-8'))
    subprocess.run(
        ['dotnet', 'build', PROJECT, '-c', 'Release', '--nologo', '-v:q',
         f'-p:RestoreSources={stage}', '-p:TreatWarningsAsErrors=true',
         '-p:UseAppHost=false', '-p:DebugType=None', '-p:Deterministic=true',
         f'-p:PathMap={stage}=.'],
        cwd=stage, check=True, env={**os.environ, **ENV})
    for name in (DLL, CONFIG):
        (stage / 'bin/Release/net6.0' / name).replace(stage / name)
    validate_json(json.loads((stage / CONFIG).read_bytes()))
    validate_dll((stage / DLL).read_bytes())
    return stage / DLL


def run_runtime(dll, manifest):
    proc = subprocess.run(
        ['dotnet', str(dll), str(manifest)],
        capture_output=True, env={**os.environ, **ENV})
    if proc.returncode:
        raise ValueError('Compiled texture runtime failed: ' + proc.stderr.decode('utf-8', 'replace').strip())
    result = json.loads(proc.stdout)
    validate_json(result)
    return result


def decode_one(dll, file_path, path_id):
    proc = subprocess.run(
        ['dotnet', str(dll), '--decode-one', str(file_path), str(path_id)],
        capture_output=True, env={**os.environ, **ENV})
    if proc.returncode:
        raise ValueError('Texture decode-one failed: ' + proc.stderr.decode('utf-8', 'replace').strip())
    result = json.loads(proc.stdout)
    validate_json(result)
    return result


def verify_report(report, databases, containers):
    check(report['errors'] == [], 'errors')
    check(report['parity_mismatches'] == 0, 'parity_mismatches')
    check(report['crn_header_crc_bad'] == 0 and report['crn_data_crc_bad'] == 0, 'crunch crc')
    check(report['crn_header_crc_ok'] == report['crunched_validated']
          and report['crn_data_crc_ok'] == report['crunched_validated'], 'crunch crc totals')
    check(report['uncrunched_decoded'] + report['crunched_validated'] + report['empty_textures']
          == report['total_textures'], 'texture partition')
    check(bool(re.fullmatch(r'[0-9a-f]{64}', report['rgba_digest'])), 'rgba_digest')
    check(report['total_containers'] == len(containers), 'container count')

    expected_domain = {0: 0, 1: 0, 2: 0, 3: 0}
    expected_formats = {}
    for domain_id, _, _, rows in containers:
        expected_domain[domain_id] += len(rows)
        for _, _, _, fmt in rows:
            k = str(fmt)
            expected_formats[k] = expected_formats.get(k, 0) + 1

    check(report['total_textures'] == sum(expected_domain.values()), 'total_textures')
    check(report['domains']['images']['textures'] == expected_domain[0], 'images textures')
    check(report['domains']['atlas']['textures'] == expected_domain[1], 'atlas textures')
    check(report['domains']['static_assets']['textures'] == expected_domain[2], 'static_assets textures')
    check(report['domains']['base_assets']['textures'] == expected_domain[3], 'base_assets textures')
    check(report['formats'] == expected_formats, 'format counts')


def publish(stage, recovery, summary):
    check(not (stage / MANIFEST).exists(), 'manifest cleanup')
    validate_json(summary)
    target = recovery / 'texture_runtime'
    payload = (json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()
    pairs = [(stage / name, target / name) for name in ARTIFACTS]
    pairs.append((stage / SUMMARY, recovery / SUMMARY))
    for path, _ in pairs:
        if path.name in (SUMMARY, 'verified.json'):
            path.write_bytes(payload)
        if path.suffix == '.json':
            validate_json(json.loads(path.read_bytes()))
        if path.suffix == '.cs':
            validate_text(path.read_text('utf-8'))
    validate_dll((stage / DLL).read_bytes())
    check(digest(stage / DLL) == summary['dll_sha256'], 'binary')
    target.mkdir(exist_ok=True)
    publish_atomic_set(pairs)


def build(out=OUT, catalog=CATALOG_PATH, metadata=METADATA, cache=None, data_dir=None):
    recovery = Path(out) / 'recovery'
    with ExitStack() as stack:
        with snapshot(Path(out), Path(catalog), Path(metadata)) as (pins, databases):
            stage = Path(stack.enter_context(TemporaryDirectory(dir=recovery))).resolve()
            dll = compile_runtime(stage)
            manifest = stage / MANIFEST
            containers = write_manifest(manifest, databases, cache=cache, data_dir=data_dir)
            try:
                result = run_runtime(dll, manifest)
            finally:
                if manifest.exists():
                    manifest.unlink()
            verify_report(result, databases, containers)
            summary = dict(**pins, **result, dll_sha256=digest(dll))
        publish(stage, recovery, summary)
    return summary


if __name__ == '__main__':
    print(json.dumps(build(), indent=2, sort_keys=True))
