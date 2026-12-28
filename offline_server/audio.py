"""Read-only local sound sources, with a disposable transcoded audio cache."""
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from urllib.parse import urlsplit
import wave
from weakref import WeakValueDictionary

from .assets import _inside, _is_link
from .cri_formats import EncryptedHcaError, list_cues, parse_afs2, parse_hca_header, resolve_cue


_ASSETS = Path.home() / "AppData/LocalLow/disgaearpg/DisgaeaRPG/assetbundle"
_STREAMING = Path(r"C:\Users\Reiwa\DisgaeaRPG\DisgaeaRPG_Data\StreamingAssets\Sound")
_CACHE = Path(__file__).resolve().parent.parent / ".local" / "asset_cache" / "audio"
_FFMPEG = Path(r"C:\ffmpeg\bin\ffmpeg.exe")
_VERSION = "audio-v1"
_LIMIT = 64 << 20
_PREP_SLOTS = threading.BoundedSemaphore(4)
_SLOTS = threading.BoundedSemaphore(2)
_BATTLE = r"[0-9]{1,8}(?:_[0-9]{1,3})?"
_TRACK = re.compile(
    r"bgm/bgm_[a-z0-9_]{1,48}|se/(?:se|jingle)_[a-z0-9_]{1,48}"
    rf"|voice/battle/{_BATTLE}/voice_[a-z0-9_]{{1,40}}"
    r"|voice/story/[0-9]{1,8}/[a-z0-9_]{1,48}"
    r"|voice/common/voice_[a-z0-9_]{1,48}"
    r"|voice/preview/[0-9]{1,8}_[0-9]{1,3}/[a-z0-9_]{1,48}")
_INDEX = re.compile(rf"bgm|se|voice-battle/{_BATTLE}|voice-story/[0-9]{{1,8}}")
_JSON = "application/json"


class _Busy(Exception):
    pass


@contextmanager
def _preparing():
    if not _PREP_SLOTS.acquire(timeout=0.25):
        raise _Busy
    try:
        yield
    finally:
        _PREP_SLOTS.release()


def _check_cache_root(path):
    for part in (*reversed(path.parents), path):
        try:
            if _is_link(part):
                raise ValueError("redirected audio cache")
        except FileNotFoundError:
            continue


def _cached_loop(meta):
    loop = meta.get("loop")
    if isinstance(loop, dict):
        start, end, duration = loop.get("start"), loop.get("end"), meta.get("duration")
        if (all(type(v) is int or (type(v) is float and math.isfinite(v))
                for v in (start, end, duration)) and 0 <= start < end <= duration):
            return {"start": start, "end": end}
    return None


def _route(path):
    if (not path.startswith("/assets/audio/") or any(t in path for t in ("..", "\\", "%", "#"))
            or any(ord(c) < 32 for c in path)):
        raise ValueError("invalid audio path")
    url = urlsplit(path)
    name, _, ext = url.path.removeprefix("/assets/audio/").rpartition(".")
    if ext == "json" and name.startswith("index/") and _INDEX.fullmatch(name[6:]):
        return name[6:], "index", url.query
    if ext == "json" and name.startswith("meta/"):
        name, ext = name[5:], "meta"
    elif ext not in ("wav", "ogg"):
        raise ValueError("invalid audio extension")
    if not _TRACK.fullmatch(name):
        raise ValueError("invalid track")
    return name, ext, url.query


def _silence():
    buf = BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(bytes(1600))
    return buf.getvalue()


def _response(method, status, mime, data, **extra):
    headers = {"Content-Type": mime, "Content-Length": str(len(data)),
               "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store", **extra}
    if status == 304:
        headers.pop("Content-Length")
    return status, mime, b"" if method == "HEAD" else data, headers


def _serve(method, headers, mime, data, loop):
    size = len(data)
    if size > _LIMIT:
        raise ValueError("oversize audio response")
    request = {k.lower(): v.strip() for k, v in (headers or {}).items()}
    tag = '"' + sha256(data).hexdigest() + '"'
    extra = {"ETag": tag, "Cache-Control": "public, max-age=86400", "Accept-Ranges": "bytes"}
    if loop:
        extra.update({"X-Loop-Start": str(loop["start"]), "X-Loop-End": str(loop["end"])})
    if any(t.strip().removeprefix("W/") in ("*", tag)
           for t in request.get("if-none-match", "").split(",")):
        return _response(method, 304, mime, b"", **extra)
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", request.get("range", ""), re.I)
    if method == "GET" and match and request.get("if-range", tag) == tag:
        first, last = match.groups()
        # Saturate huge integer fields without overflowing Python's conversion limit.
        def number(s):
            return int((s.lstrip("0") or "0")[:10])

        start = number(first) if first else max(0, size - number(last))
        end = min(size - 1, number(last)) if first and last else size - 1
        if start > end:
            extra["Content-Range"] = f"bytes */{size}"
            return _response(method, 416, mime, b"", **extra)
        extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        return _response(method, 206, mime, data[start:end + 1], **extra)
    return _response(method, 200, mime, data, **extra)


def _read(path, limit=_LIMIT):
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > limit:
            raise ValueError("oversize audio file")
        data = stream.read(size + 1)
    if len(data) != size:
        raise ValueError("audio file changed while reading")
    return data


def _bundle(path, signature):
    """The signature is part of the LRU key even when the path is unchanged."""
    raw = _read(path)
    if not raw.startswith(b"UnityFS\0"):
        raise ValueError("invalid sound bundle")
    try:
        import UnityPy

        for obj in UnityPy.load(raw).objects:
            if obj.type.name == "TextAsset":
                script = obj.read().m_Script
                data = script.encode("utf-8", "surrogateescape") if isinstance(script, str) else bytes(script)
                if len(data) <= _LIMIT:
                    return data
                break
    except Exception as exc:
        raise ValueError("unreadable sound bundle") from exc
    raise ValueError("missing or oversized TextAsset")


def _run(args):
    with _SLOTS:
        return subprocess.run(args, shell=False, stdin=subprocess.DEVNULL, timeout=60,
                              capture_output=True)


def _encoder(exe, preferred):
    if not exe:
        return None
    proc = _run([exe, "-hide_banner", "-encoders"])
    if proc.returncode:
        return None
    available = proc.stdout.decode("ascii", "ignore").split()
    choices = ["libopus", "libvorbis", "pcm_s16le"]
    if preferred in ("vorbis", "libvorbis"):
        choices = ["libvorbis", "libopus", "pcm_s16le"]
    elif preferred in ("wav", "pcm_s16le"):
        choices = ["pcm_s16le"]
    return next((codec for codec in choices if codec in available), None)


@dataclass(frozen=True)
class _Sheet:
    acb: Path
    awb: Path | None
    source: str

    def signature(self):
        digest = sha256()
        for path in (self.acb, self.awb):
            if path:
                stat = path.stat()
                digest.update(f"{path}|{stat.st_size}|{stat.st_mtime_ns}".encode())
        return digest.hexdigest()[:12]


class AudioBridge:
    def __init__(self, asset_root: Path | None = None, streaming_root: Path | None = None,
                 cache_dir: Path | None = None, config=None):
        self.asset_root = Path(asset_root or _ASSETS).resolve()
        self.streaming_root = Path(streaming_root or getattr(config, "streaming_assets", None)
                                   or _STREAMING).resolve()
        cache = Path(cache_dir or _CACHE).absolute()
        _check_cache_root(cache)
        self.cache_dir = cache.resolve()
        self._roots = (self.asset_root, self.streaming_root, _ASSETS.resolve(), _STREAMING.resolve())
        self._cache_path(".")
        self._limit = max(0, int(getattr(config, "cache_max_mb", 2048))) << 20
        self._bgm = int(getattr(config, "bgm_bitrate_kbps", 160))
        self._sfx = int(getattr(config, "sfx_bitrate_kbps", 96))
        self._decoder = getattr(config, "decoder", "ffmpeg") or "ffmpeg"
        exe = getattr(config, "ffmpeg_path", None)
        if exe:
            self._exe = str(exe) if Path(exe).is_absolute() else None
        else:
            self._exe = str(_FFMPEG) if _FFMPEG.is_file() else shutil.which("ffmpeg")
        self._codec = None
        self._timeout = False
        if getattr(config, "enabled", True) and self._decoder in ("auto", "ffmpeg"):
            try:
                self._codec = _encoder(self._exe, getattr(config, "format", "ogg"))
            except subprocess.TimeoutExpired:
                self._timeout = True
            except OSError:
                logging.debug("ffmpeg unavailable", exc_info=True)
        self._guard = threading.Lock()
        self._locks = WeakValueDictionary()
        self._sweep_lock = threading.Lock()
        self._bundle = lru_cache(maxsize=16)(_bundle)
        self._names = lru_cache(maxsize=64)(self._sheet_names)

    @property
    def available(self):
        return bool(self._codec and (self.asset_root.is_dir() or self.streaming_root.is_dir()))

    @property
    def ffmpeg_ready(self):
        return bool(self._exe and self._codec)

    @property
    def ffmpeg_path(self):
        return self._exe

    @property
    def output_format(self):
        return "wav" if self._codec == "pcm_s16le" else "ogg"

    def _cache_path(self, relative):
        _check_cache_root(self.cache_dir)
        if any(self.cache_dir.is_relative_to(root) or root.is_relative_to(self.cache_dir)
               for root in self._roots):
            raise ValueError("audio cache overlaps source tree")
        return _inside(self.cache_dir, relative)

    def _lock(self, key):
        with self._guard:
            return self._locks.setdefault(key, threading.Lock())

    def _sheet(self, source, stem, *, memory=False):
        if source == "bundle":
            root, pattern = self.asset_root, "sounds/" + stem + "_{}"
        elif source == "tutorial":
            root, pattern = self.streaming_root, "TUTORIAL/sounds/" + stem + "_{}.bytes"
        else:
            root, pattern = self.streaming_root, stem + ".{}"
        acb = _inside(root, pattern.format("acb"))
        awb = None if memory else _inside(root, pattern.format("awb"))
        if source == "bundle":
            sounds = root / "sounds"
            if any(p and (not p.is_relative_to(sounds) or p.suffix) for p in (acb, awb)):
                raise ValueError("invalid bundle path")
        if acb.is_file() and (memory or awb.is_file()):
            return _Sheet(acb, awb, source)

    def _effects(self):
        yield self._sheet("loose", "SE/SE", memory=True)
        folder = _inside(self.asset_root, "sounds/se")
        if folder.is_dir():
            for path in sorted(folder.glob("se_a_*_acb")):
                if re.fullmatch("se_a_[0-9]{4}_acb", path.name):
                    yield self._sheet("bundle", "se/" + path.name[:-4], memory=True)

    def _sheets(self, folder, cue):
        if folder == "bgm":
            yield self._sheet("loose", "BGM/" + cue)
            yield self._sheet("bundle", "bgm/" + cue)
            yield self._sheet("tutorial", "bgm/" + cue)
        elif folder == "se":
            yield from self._effects()
        elif folder == "voice/common":
            yield self._sheet("loose", "VOICE/common/common_voice")
        else:
            ident = folder.split("/")[-1]
            stem = folder + "/" + ("story_" if folder.startswith("voice/story/") else "") + ident
            yield self._sheet("bundle", stem)
            if folder.startswith("voice/battle/"):
                yield self._sheet("tutorial", stem)

    def _load(self, sheet, path, signature):
        if sheet.source == "bundle":
            with self._lock(path):
                return self._bundle(path, signature)
        return _read(path)

    def _sheet_names(self, sheet, signature):
        return tuple(list_cues(self._load(sheet, sheet.acb, signature)))

    def _index_sources(self, name):
        if name == "bgm":
            for root, folder, suffix, source in (
                    (self.streaming_root, "BGM", ".acb", "loose"),
                    (self.asset_root, "sounds/bgm", "_acb", "bundle"),
                    (self.streaming_root, "TUTORIAL/sounds/bgm", "_acb.bytes", "tutorial")):
                for path in sorted(_inside(root, folder).glob("*" + suffix)):
                    cue = path.name[:-len(suffix)]
                    if _TRACK.fullmatch("bgm/" + cue):
                        stem = ("BGM/" if source == "loose" else "bgm/") + cue
                        yield cue, self._sheet(source, stem)
        else:
            folder = name.replace("voice-", "voice/")
            for sheet in self._sheets(folder, ""):
                yield None, sheet

    def _index(self, name):
        sources = [(cue, sheet, sheet.signature()) for cue, sheet in self._index_sources(name)
                   if sheet]
        if not sources:
            raise ValueError("missing audio index")
        signature = sha256("".join(sig for _, _, sig in sources).encode()).hexdigest()[:12]
        version = sha256(_VERSION.encode()).hexdigest()[:12]
        relative = f"index/{name}.{signature}.{version}.json"
        with self._lock(relative):
            with self._sweep_lock:
                path = self._cache_path(relative)
                if path.is_file():
                    data = _read(path)
                    os.utime(path)
                    return data
            with _preparing():
                cues = set()
                for cue, sheet, sig in sources:
                    if cue:
                        cues.add(cue)
                    else:
                        try:
                            cues.update(self._names(sheet, sig))
                        except (ValueError, OSError):
                            continue
                        if name != "se":
                            break
                data = json.dumps(sorted(cues)).encode()
                if not cues or len(data) > _LIMIT:
                    raise ValueError("empty or oversized audio index")
                with self._sweep_lock:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
                        pending = Path(tmp) / "index.json"
                        pending.write_bytes(data)
                        os.replace(pending, path)
                    self._sweep()
                return data

    def _extract(self, sheet, signature, cue, bgm):
        ref = resolve_cue(self._load(sheet, sheet.acb, signature), cue)
        if ref.encode_type != 2:
            raise ValueError("unsupported waveform codec")
        if ref.streaming:
            if sheet.awb is None:
                raise ValueError("missing stream archive")
            archive = self._load(sheet, sheet.awb, signature)
        else:
            archive = ref.embedded_awb
        for ident, offset, length in parse_afs2(archive):
            if ident == ref.awb_id:
                if length > 48 << 20:
                    raise ValueError("oversized HCA")
                hca = archive[offset:offset + length]
                break
        else:
            raise ValueError("AWB ID not found")
        info = parse_hca_header(hca)
        stop = info.frame_count * 1024 - info.encoder_padding
        duration = (stop - info.encoder_delay) / info.sample_rate
        if duration <= 0:
            raise ValueError("empty HCA")
        points = info.loop_seconds(duration) if bgm else None
        meta = {"sample_rate": info.sample_rate, "channels": info.channels, "duration": duration,
                "loop": {"start": points[0], "end": points[1]} if points else None,
                "source": sheet.source}
        return hca, info.encoder_delay, stop, meta

    def _transcode(self, tmp, hca, delay, stop, bitrate):
        src = tmp / "clip.hca"
        dst = tmp / ("clip." + self.output_format)
        src.write_bytes(hca)
        # The native HCA decoder emits all 1024 samples of each frame.
        cmd = [self._exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-y",
               "-f", "hca", "-i", str(src), "-vn", "-map_metadata", "-1",
               "-af", f"atrim=start_sample={delay}:end_sample={stop},asetpts=PTS-STARTPTS",
               "-c:a", self._codec]
        if self.output_format == "ogg":
            cmd.extend(["-b:a", f"{bitrate}k"])
        proc = _run(cmd + ["-fs", str(_LIMIT + 1), str(dst)])
        if proc.returncode:
            raise ValueError("ffmpeg failed")
        data = _read(dst)
        if not data.startswith(b"OggS" if self.output_format == "ogg" else b"RIFF"):
            raise ValueError("invalid transcode")
        return dst, data

    def _clip(self, name, sheet, signature):
        bgm = name.startswith("bgm/")
        bitrate = self._bgm if bgm else self._sfx
        settings = f"{_VERSION}|{self._decoder}|{self._exe}|{self._codec}|{bitrate}"
        stem = f"{name}.{signature}.{sha256(settings.encode()).hexdigest()[:12]}"
        # Resolve only after locking. On Windows a concurrent rename can
        # make resolve() observe the temporary file's former path.
        with self._lock(stem):
            with self._sweep_lock:
                media = self._cache_path(stem + "." + self.output_format)
                sidecar = self._cache_path(stem + ".json")
                if media.is_file() and sidecar.is_file():
                    try:
                        meta = json.loads(_read(sidecar, 4096))
                        data = _read(media)
                        if isinstance(meta, dict) and data.startswith(
                                b"OggS" if self.output_format == "ogg" else b"RIFF"):
                            meta["loop"] = _cached_loop(meta)
                            os.utime(media)
                            os.utime(sidecar)
                            return data, meta
                    except (OSError, ValueError):
                        pass
            with _preparing():
                hca, delay, stop, meta = self._extract(sheet, signature, name.split("/")[-1], bgm)
                work = self._cache_path("tmp")
                work.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=work) as tmp:
                    dst, data = self._transcode(Path(tmp), hca, delay, stop, bitrate)
                    info = Path(tmp) / "meta.json"
                    info.write_text(json.dumps(meta), encoding="utf-8")
                    with self._sweep_lock:
                        media.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(dst, media)
                        os.replace(info, sidecar)
                        self._sweep()
                return data, meta

    def _sweep(self):
        """Evict only files we own. Never descend through reparse points."""
        groups, total = {}, 0
        folders = [self._cache_path(".")]
        while folders:
            with os.scandir(folders.pop()) as entries:
                for entry in entries:
                    if _is_link(entry) or entry.name == "tmp":
                        continue
                    path = Path(entry.path)
                    if path.parent == self.cache_dir and entry.name not in ("bgm", "se", "voice", "index"):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if path not in self._roots:
                            folders.append(path)
                    elif re.fullmatch(r"[a-z0-9_]+\.[a-f0-9]{12}\.[a-f0-9]{12}\.(ogg|wav|json)", entry.name):
                        stat = entry.stat()
                        total += stat.st_size
                        groups.setdefault(path.with_suffix(""), []).append(
                            (stat.st_mtime_ns, path, stat.st_size))
        # Keep the metadata and media together, even if only one is large.
        for files in sorted(groups.values(), key=lambda group: max(group)[0]):
            if total <= self._limit:
                break
            for _, path, size in files:
                path.unlink(missing_ok=True)
                total -= size

    def _lookup(self, name):
        folder, _, cue = name.rpartition("/")
        for sheet in self._sheets(folder, cue):
            if sheet:
                try:
                    signature = sheet.signature()
                    if folder == "se":
                        with _preparing():
                            if cue not in self._names(sheet, signature):
                                continue
                    return self._clip(name, sheet, signature)
                except EncryptedHcaError:
                    raise
                except (ValueError, OSError):
                    logging.debug("Unreadable audio cue %s in %s", cue, sheet.acb, exc_info=True)
        raise ValueError("no playable audio source")

    def handle(self, method: str, path: str, headers: dict | None = None
               ) -> tuple[int, str, bytes, dict[str, str]]:
        if method not in ("GET", "HEAD"):
            return _response(method, 405, _JSON, b'{"error":"method not allowed"}', Allow="GET, HEAD")
        try:
            name, ext, query = _route(path)
        except ValueError:
            return _response(method, 400, _JSON, b'{"error":"invalid audio path"}')
        fallback = {"X-Audio-Fallback": "silence"}
        try:
            if ext not in ("index", "meta", self.output_format):
                raise ValueError("audio format not configured")
            if self._timeout:
                raise subprocess.TimeoutExpired("ffmpeg", 60)
            if not self.available:
                raise ValueError("audio disabled")
            if ext == "index":
                return _serve(method, headers, _JSON, self._index(name), None)
            data, meta = self._lookup(name)
            if ext == "meta":
                return _serve(method, headers, _JSON, json.dumps(meta).encode(), None)
            return _serve(method, headers, "audio/" + self.output_format, data, meta["loop"])
        except (_Busy, subprocess.TimeoutExpired):
            return _response(method, 503, _JSON, b"", **fallback, **{"Retry-After": "5"})
        except (ValueError, OSError, RuntimeError):
            fallback["Cache-Control"] = "max-age=300"
            if query == "fallback=silent":
                return _response(method, 200, "audio/wav", _silence(), **fallback)
            return _response(method, 404, _JSON, b"", **fallback)
