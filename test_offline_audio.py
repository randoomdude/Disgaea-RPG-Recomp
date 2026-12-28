"""Synthetic CRI fixtures, bridge contract tests and optional local DMM smoke tests."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from importlib.util import find_spec
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

from offline_server import audio
from offline_server.cri_formats import (CueRef, list_cues, parse_afs2, parse_hca_header,
                                        parse_utf, resolve_cue)


def utf(*columns):
    """Columns are (name, storage+type flags, values...) for a single table."""
    strings, schema, blobs = bytearray(b"Test\0"), bytearray(), bytearray()
    rows = [bytearray() for _ in range(max((len(c) - 2 for c in columns), default=1))]

    def string(value):
        offset = len(strings)
        strings.extend(value.encode() + b"\0")
        return offset

    for name, flags, *values in columns:
        schema.extend(struct.pack(">BI", flags, string(name)))
        kind = flags & 15
        for i, value in enumerate(values):
            dest = schema if flags >> 4 == 3 else rows[i]
            if kind == 11:
                dest.extend(struct.pack(">II", len(blobs), len(value)))
                blobs.extend(value)
            elif kind == 12:
                dest.extend(value)
            else:
                dest.extend(struct.pack(">" + "BbHhIiQqfdI"[kind],
                                        string(value) if kind == 10 else value))
    start = 24 + len(schema)
    pool = start + sum(map(len, rows))
    data = pool + len(strings)
    head = struct.pack(">4sIBBHIIIHHI", b"@UTF", data + len(blobs), 0, 1, start,
                       pool, data, 0, len(columns), len(rows[0]), len(rows))
    return head + schema + b"".join(rows) + strings + blobs


def afs(*entries, alignment=16, width=4, id_size=2, version=2):
    count = len(entries)
    header = struct.pack("<4sBBHIHH", b"AFS2", version, width, id_size, count, alignment, 0)
    ids = b"".join(i.to_bytes(id_size, "little") for i, _ in entries)
    start = len(header + ids) + (count + 1) * width
    offsets, data = [start], b""
    for _, blob in entries:
        data += bytes(-offsets[-1] % alignment) + blob
        offsets.append(start + len(data))
    return header + ids + b"".join(i.to_bytes(width, "little") for i in offsets) + data


def hca(mask=False, ciph=0, loop=True):
    def tag(name):
        return bytes(c | 128 for c in name) if mask else name

    chunks = tag(b"fmt\0") + struct.pack(">IIHH", 2 << 24 | 48000, 100, 128, 256)
    chunks += tag(b"comp") + struct.pack(">H", 8) + bytes(10)
    if loop:
        chunks += tag(b"loop") + struct.pack(">IIHH", 10, 90, 32, 12)
    chunks += tag(b"ciph") + struct.pack(">H", ciph) + tag(b"pad\0") + bytes(6)
    return tag(b"HCA\0") + struct.pack(">HH", 0x200, 8 + len(chunks)) + chunks + bytes(8 * 100)


def acb(cue="bgm_test", embedded=None, kind=3, index=0):
    tables = {
        "CueNameTable": utf(("CueName", 0x5a, cue), ("CueIndex", 0x32, 0)),
        "CueTable": utf(("ReferenceType", 0x50, kind), ("ReferenceIndex", 0x52, index)),
        "SequenceTable": utf(("TrackIndex", 0x5b, b"\0\1\0\0")),
        "TrackTable": utf(("EventIndex", 0x52, 99, 0)),
        "TrackEventTable": utf(("Command", 0x5b, bytes.fromhex("00010100 07d00400020000 000000"))),
        "SynthTable": utf(("ReferenceItems", 0x5b, struct.pack(">HH", 1, 0))),
        "WaveformTable": utf(("EncodeType", 0x50, 2), ("Streaming", 0x50, int(embedded is None)),
                             ("MemoryAwbId", 0x52, 70), ("StreamAwbId", 0x52, 91)),
    }
    if embedded is not None:
        tables["AwbFile"] = embedded
    return utf(*[(name, 0x5b, blob) for name, blob in tables.items()])


class Formats(unittest.TestCase):
    def test_utf_types_and_storage(self):
        values = [255, -100, 1234, -1234, 2**31, -2**31, 2**63, -2**63, 1.5, -0.125,
                  "テスト", b"data", bytes(range(16))]
        columns = [(str(i), 0x50 + i, v, v) for i, v in enumerate(values)]
        rows = parse_utf(utf(*columns, ("constant", 0x3a, "cue"), ("zero", 0x14)))
        expected = {str(i): v for i, v in enumerate(values)}
        expected.update(constant="cue", zero=0)
        self.assertEqual(rows, [expected, expected])

    def test_utf_depth_limit(self):
        buf = utf(("name", 0x5a, "nested"))
        nested = utf(("child", 0x3b, buf))
        self.assertEqual(parse_utf(nested), [{"child": [{"name": "nested"}]}])
        with self.assertRaises(ValueError):
            parse_utf(nested, max_depth=0)
        for _ in range(4):
            nested = utf(("child", 0x5b, nested))
        with self.assertRaises(ValueError):
            parse_utf(nested)

    def test_utf_corruption(self):
        buf = utf(("test", 0x5b, b"data"))
        for pos, bad in [(0, b"oops"), (10, b"\0\0"), (16, bytes(4)), (20, b"\xff"*4),
                         (26, bytes(2)), (28, b"\xff"*4), (32, b"\x7b"), (37, b"\xff"*4)]:
            with self.subTest(pos=pos), self.assertRaises(ValueError):
                parse_utf(buf[:pos] + bad + buf[pos+len(bad):])
        with self.assertRaises(ValueError):
            parse_utf(buf[:-1])

    def test_sparse_ids_and_alignment(self):
        for version, width, size in [(1, 2, 1), (2, 4, 2), (2, 8, 4)]:
            buf = afs((91, b"hello"), (3, b"abc"), width=width, id_size=size, version=version)
            entries = parse_afs2(buf)
            self.assertEqual([(i, p % 16, buf[p:p+n]) for i, p, n in entries],
                             [(91, 0, b"hello"), (3, 0, b"abc")])

    def test_duplicate_archive_ids(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            parse_afs2(afs((72, b"hello"), (72, b"world")))

    def test_truncated_containers(self):
        for parse, blob in [(parse_utf, utf(("text", 0x5a, "hello"))),
                            (parse_afs2, afs((70, b"clip"))), (parse_hca_header, hca())]:
            for n in range(len(blob)):
                with self.assertRaises(ValueError):
                    parse(blob[:n])

    def test_masked_tags_and_loop_bounds(self):
        info = parse_hca_header(hca(True))
        self.assertEqual(info, parse_hca_header(hca()))
        self.assertEqual((info.version, info.channels, info.sample_rate), (512, 2, 48000))
        start, end = (10240 + 32 - 128) / 48000, (91*1024 - 12 - 128) / 48000
        self.assertEqual(info.loop_seconds(end), (start, end))
        for duration in (end - 0.1, float("nan"), float("inf"), -1):
            self.assertIsNone(info.loop_seconds(duration))
        for invalid in (replace(info, loop_start_frame=0), replace(info, loop_end_frame=9),
                        parse_hca_header(hca(loop=False))):
            self.assertIsNone(invalid.loop_seconds(10))

    def test_hca_requires_compression_descriptor(self):
        prefix = hca()[:6]
        fmt = hca()[8:24]
        with self.assertRaisesRegex(ValueError, "compression"):
            parse_hca_header(prefix + struct.pack(">H", 24) + fmt)
        with self.assertRaises(audio.EncryptedHcaError):
            parse_hca_header(prefix + struct.pack(">H", 30) + fmt + b"ciph\0\1")

    def test_encrypted_refused(self):
        for ciph in (1, 56, 123):
            with self.assertRaises(ValueError):
                parse_hca_header(hca(True, ciph))

    def test_waveform_synth_and_sequence(self):
        for kind in (1, 2, 3):
            buf = acb(kind=kind)
            self.assertEqual(list_cues(buf), ["bgm_test"])
            self.assertEqual(resolve_cue(buf, "bgm_test"), CueRef("bgm_test", 2, True, 91, None))
        memory = afs((70, hca()))
        self.assertEqual(resolve_cue(acb("se_test", memory), "se_test"),
                         CueRef("se_test", 2, False, 70, memory))
        for buf, name in [(acb(), "missing"), (acb(index=9), "bgm_test")]:
            with self.assertRaises(ValueError):
                resolve_cue(buf, name)


PREFIX = "/assets/audio/"
TRACK = "bgm/bgm_test.ogg"
OGG = b"OggS" + bytes(range(100))


class Bridge(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.assets, self.sound, self.cache = [self.base / name for name in ("assets", "sound", "cache")]
        (self.sound / "BGM").mkdir(parents=True)
        self.acb = self.sound / "BGM/bgm_test.acb"
        self.awb = self.acb.with_suffix(".awb")
        self.acb.write_bytes(acb())
        self.awb.write_bytes(afs((5, b"bad"), (91, hca())))
        self.encoders = b"libopus libvorbis pcm_s16le"
        self.run = self.enterContext(patch("offline_server.audio.subprocess.run", side_effect=self.ffmpeg))
        self.bridge = self.make_bridge()
        self.run.reset_mock()

    def make_bridge(self, **kwargs):
        config = SimpleNamespace(ffmpeg_path=str(self.base / "ffmpeg"), **kwargs)
        return audio.AudioBridge(self.assets, self.sound, self.cache, config)

    def ffmpeg(self, args, **kwargs):
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], 60)
        if "-encoders" in args:
            return subprocess.CompletedProcess(args, 0, self.encoders)
        src = Path(args[args.index("-i") + 1])
        self.assertEqual(src.read_bytes(), hca())
        self.assertTrue(src.is_relative_to(self.cache))
        dst = Path(args[-1])
        dst.write_bytes(OGG if dst.suffix == ".ogg" else b"RIFF" + bytes(64))
        return subprocess.CompletedProcess(args, 0)

    def request(self, path=TRACK, method="GET", **headers):
        return self.bridge.handle(method, PREFIX + path, headers)

    def test_full_metadata_and_cache(self):
        status, mime, data, headers = self.request()
        self.assertEqual((status, mime, data), (200, "audio/ogg", OGG))
        self.assertEqual(headers["Content-Type"], mime)
        self.assertEqual(headers["ETag"], '"' + sha256(OGG).hexdigest() + '"')
        self.assertEqual(headers["Cache-Control"], "public, max-age=86400")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        meta = json.loads(self.request("meta/bgm/bgm_test.json")[2])
        self.assertEqual(meta["loop"]["end"], float(headers["X-Loop-End"]))
        self.assertEqual(self.request()[2], data)
        self.run.assert_called_once()
        self.assertFalse(list((self.cache / "tmp").iterdir()))

    def test_preparation_limit(self):
        for _ in range(4):
            self.assertTrue(audio._PREP_SLOTS.acquire(blocking=False))
            self.addCleanup(audio._PREP_SLOTS.release)
        for path in (TRACK, "index/bgm.json"):
            status, _, _, headers = self.request(path)
            self.assertEqual((status, headers["Retry-After"], headers["X-Audio-Fallback"]),
                             (503, "5", "silence"))
        self.run.assert_not_called()

    def test_bad_cached_loop(self):
        self.assertEqual(self.request()[0], 200)
        path = next(self.cache.rglob("*.json"))
        for start, end, duration in [("0\r\nX-Bad: yes", 1, 2), (False, 1, 2), (0, True, 2),
                                     (0, 1, True), (0, 1, float("inf")), (float("nan"), 1, 2),
                                     (-1, 1, 2), (1, 1, 2), (0, 3, 2)]:
            path.write_text(json.dumps(dict(duration=duration, loop=dict(start=start, end=end))))
            status, _, data, headers = self.request()
            self.assertEqual((status, data), (200, OGG))
            self.assertNotIn("X-Loop-Start", headers)
            self.assertNotIn("X-Loop-End", headers)
        self.run.assert_called_once()

    def test_extension_mismatch(self):
        for fmt, path in (("ogg", "bgm/bgm_test.wav"), ("wav", TRACK)):
            self.bridge = self.make_bridge(format=fmt)
            self.assertEqual(self.request(path)[0], 404)
            self.assertEqual(self.request(path + "?fallback=silent")[2][:4], b"RIFF")

    def test_cache_above_source(self):
        for assets, sound in ((self.cache / "assets", self.sound), (self.assets, self.cache / "sound")):
            with self.assertRaises(ValueError):
                audio.AudioBridge(assets, sound, self.cache)

    def test_redirected_cache(self):
        target = self.base / "target"
        target.mkdir()
        try:
            self.cache.symlink_to(target, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            from _winapi import CreateJunction
            CreateJunction(str(target), str(self.cache))
        for root in (self.cache, self.cache / "audio"):
            with self.assertRaises(ValueError):
                audio.AudioBridge(self.assets, self.sound, root)
        self.assertEqual(self.request()[0], 404)
        self.assertFalse(list(target.iterdir()))

    def test_not_modified_before_range(self):
        tag = self.request()[3]["ETag"]
        for match in (tag, "W/" + tag, '"x", W/' + tag, "*"):
            status, _, data, headers = self.request(**{"If-None-Match": match, "Range": "bytes=999-"})
            self.assertEqual((status, data, headers["ETag"]), (304, b"", tag))
            self.assertNotIn("Content-Range", headers)

    def test_partial_get(self):
        for span, start, end in (("2-7", 2, 7), ("100-", 100, 103), ("-3", 101, 103),
                                 ("99-999", 99, 103), ("-999", 0, 103)):
            status, _, data, headers = self.request(range="bytes=" + span)
            self.assertEqual((status, data), (206, OGG[start:end+1]))
            self.assertEqual(headers["Content-Range"], f"bytes {start}-{end}/104")
            self.assertEqual(headers["Content-Length"], str(len(data)))

    def test_unsatisfiable_ranges(self):
        for span in ("104-", "5-2", "-0", "9"*5000 + "-"):
            status, _, data, headers = self.request(Range="bytes=" + span)
            self.assertEqual((status, data, headers["Content-Range"]), (416, b"", "bytes */104"))

    def test_ignored_ranges(self):
        tag = self.request()[3]["ETag"]
        for headers in ({"Range": "bytes=1-2,5-7"}, {"Range": "bytes=0-2", "If-Range": '"other"'},
                        {"Range": "bytes=0-2", "If-Range": "W/" + tag}):
            status, _, data, result = self.request(**headers)
            self.assertEqual((status, data), (200, OGG))
            self.assertNotIn("Content-Range", result)
        self.assertEqual(self.request(**{"Range": "bytes=0-1", "If-Range": tag})[0], 206)

    def test_head_and_method(self):
        status, _, data, headers = self.request(method="HEAD", Range="bytes=3-5")
        self.assertEqual((status, data, headers["Content-Length"]), (200, b"", str(len(OGG))))
        self.assertNotIn("Content-Range", headers)
        self.assertEqual(self.request(method="POST")[0], 405)

    def test_traversal_and_bad_names(self):
        for path in ("../bgm/a.ogg", "bgm/bgm_%2e.ogg", "se/se_a\\b.ogg", "se/se_a\0.ogg",
                     "voice/story/1_1/a.ogg", "bgm/bgm_" + "a"*49 + ".ogg", "bgm/bgm_X.ogg",
                     "index/voice-battle/a.json", "voice/preview/1/foo.ogg", "bgm/bgm_test.mp3"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 400)
        self.run.assert_not_called()

    def test_missing_and_disabled(self):
        status, _, _, headers = self.request("se/se_missing.ogg")
        self.assertEqual((status, headers["X-Audio-Fallback"]), (404, "silence"))
        self.bridge = self.make_bridge(enabled=False)
        self.assertFalse(self.bridge.available)
        self.assertEqual(self.request()[0], 404)
        status, mime, data, _ = self.request(TRACK + "?fallback=silent")
        self.assertEqual((status, mime), (200, "audio/wav"))
        with wave.open(BytesIO(data)) as wav:
            self.assertEqual(wav.getnframes() / wav.getframerate(), 0.1)
            self.assertFalse(any(wav.readframes(wav.getnframes())))
        self.run.assert_not_called()

    def test_ciph_and_duplicate_rejected_before_ffmpeg(self):
        for data in (afs((91, hca(ciph=1))), afs((91, hca()), (91, hca()))):
            self.awb.write_bytes(data)
            self.assertEqual(self.request()[0], 404)
        self.run.assert_not_called()

    def test_timeout_and_decode_error(self):
        self.run.side_effect = subprocess.TimeoutExpired("ffmpeg", 60)
        status, _, _, headers = self.request()
        self.assertEqual((status, headers["Retry-After"], headers["X-Audio-Fallback"]),
                         (503, "5", "silence"))
        self.run.side_effect = None
        self.run.return_value = subprocess.CompletedProcess([], 1)
        self.assertEqual(self.request()[0], 404)
        self.assertFalse(list((self.cache / "tmp").iterdir()))

    def test_signature_changes(self):
        for path in (self.awb, self.acb):
            self.assertEqual(self.request()[0], 200)
            stamp = path.stat().st_mtime_ns + 2_000_000_000
            os.utime(path, ns=(stamp, stamp))
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.run.call_count, 3)

    def test_tutorial_priority_and_encrypted_source(self):
        bgm = self.sound / "TUTORIAL/sounds/bgm"
        bgm.mkdir(parents=True)
        (bgm / "bgm_test_acb.bytes").write_bytes(self.acb.read_bytes())
        (bgm / "bgm_test_awb.bytes").write_bytes(self.awb.read_bytes())
        self.awb.write_bytes(afs((91, hca(ciph=56))))
        self.assertEqual(self.request()[0], 404)
        self.run.assert_not_called()
        self.awb.unlink()
        meta = json.loads(self.request("meta/bgm/bgm_test.json")[2])
        self.assertEqual(meta["source"], "tutorial")
        self.run.assert_called_once()

    def test_index_tracks_sheet_updates(self):
        folder = self.sound / "SE"
        folder.mkdir()
        sheet = folder / "SE.acb"
        for cue in ("se_one", "se_changed"):
            sheet.write_bytes(acb(cue, afs((70, hca()))))
            self.assertEqual(json.loads(self.request("index/se.json")[2]), [cue])
        self.run.assert_not_called()

    def test_configured_wav(self):
        self.bridge = self.make_bridge(format="wav")
        self.assertTrue(self.bridge.available)
        self.assertEqual(self.request("bgm/bgm_test.wav")[1], "audio/wav")
        self.assertIn("pcm_s16le", self.run.call_args.args[0])

    def test_concurrent_requests(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            replies = list(pool.map(lambda _: self.request()[0], range(12)))
        self.assertEqual(replies, [200]*12)
        self.run.assert_called_once()

    def test_cache_safety_and_eviction(self):
        for root in (self.sound, self.assets):
            with self.assertRaises(ValueError):
                audio.AudioBridge(self.assets, self.sound, root / "cache")
        self.bridge = self.make_bridge(cache_max_mb=0)
        self.assertEqual(self.request()[0], 200)
        self.assertFalse(list(self.cache.rglob("*.ogg")))

    def test_encoder_fallback(self):
        self.encoders = b"libvorbis pcm_s16le"
        self.bridge = self.make_bridge()
        self.assertEqual(self.request()[0], 200)
        self.assertIn("libvorbis", self.run.call_args.args[0])
        self.encoders = b"pcm_s16le"
        self.bridge = self.make_bridge()
        self.assertEqual(self.bridge.output_format, "wav")
        self.assertEqual(self.request("bgm/bgm_test.wav")[1], "audio/wav")

    def test_memory_effect_index_and_runtime_files_ignored(self):
        folder = self.sound / "SE"
        folder.mkdir()
        (folder / "SE.acb").write_bytes(acb("jingle_a", afs((70, hca()))))
        path = self.assets / "sounds/se/se_a_0100_acb.bytes"
        path.parent.mkdir(parents=True)
        path.write_bytes(acb("se_wrong", afs((70, hca()))))
        self.assertEqual(json.loads(self.request("index/se.json")[2]), ["jingle_a"])
        self.assertEqual(json.loads(self.request("index/bgm.json")[2]), ["bgm_test"])
        status, _, _, headers = self.request("se/jingle_a.ogg")
        self.assertEqual(status, 200)
        self.assertNotIn("X-Loop-Start", headers)


@unittest.skipUnless((audio._STREAMING / "BGM/bgm_battle01.awb").is_file()
                     and (audio._STREAMING / "SE/SE.acb").is_file()
                     and (audio._ASSETS / "sounds/voice/battle/1/1_awb").is_file()
                     and (audio._FFMPEG.is_file() or shutil.which("ffmpeg")) and find_spec("UnityPy"),
                     "requires local DMM audio, UnityPy and ffmpeg")
class LocalAudio(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bridge = audio.AudioBridge(cache_dir=Path(tmp.name))

    def decode(self, name):
        path = PREFIX + name + "." + self.bridge.output_format
        with patch("offline_server.audio.subprocess.run", wraps=subprocess.run) as run:
            response = self.bridge.handle("GET", path)
            status, mime, data, headers = response
            self.assertEqual(status, 200)
            self.assertTrue(data.startswith(b"OggS" if mime == "audio/ogg" else b"RIFF"))
            self.assertGreater(len(data), 512)
            self.assertEqual(response, self.bridge.handle("GET", path))
            meta = json.loads(self.bridge.handle("GET", PREFIX + "meta/" + name + ".json")[2])
            run.assert_called_once()
        return headers, meta

    def test_battle_bgm(self):
        headers, meta = self.decode("bgm/bgm_battle01")
        start, end = float(headers["X-Loop-Start"]), float(headers["X-Loop-End"])
        self.assertTrue(0 <= start < end <= meta["duration"])
        self.assertEqual(meta["loop"], {"start": start, "end": end})
        data = self.bridge.handle("GET", PREFIX + "bgm/bgm_battle01.ogg")[2]
        if b"OpusHead" in data[:64]:
            pre_skip = struct.unpack_from("<H", data, data.index(b"OpusHead") + 10)[0]
            granule = struct.unpack_from("<q", data, data.rindex(b"OggS") + 6)[0]
            self.assertAlmostEqual(meta["duration"], (granule - pre_skip) / 48000, places=4)

    def test_win_jingle(self):
        self.assertEqual(self.decode("se/jingle_win")[1]["source"], "loose")

    def test_attack_voice(self):
        self.assertEqual(self.decode("voice/battle/1/voice_attack")[1]["source"], "bundle")

    def test_se_action_target(self):
        sheet = (audio._STREAMING / "SE/SE.acb").read_bytes()
        self.assertEqual(resolve_cue(sheet, "se_0723_short").awb_id,
                         resolve_cue(sheet, "se_0723").awb_id)

    @unittest.skipUnless((audio._ASSETS / "sounds/se/se_a_0700_acb").is_file()
                         and (audio._ASSETS / "sounds/voice/story/1/story_1_awb").is_file(),
                         "requires bundled effects and story voices")
    def test_bundled_effect_and_story(self):
        for name in ("se/se_a_0732_1", "voice/story/1/story_voice01"):
            self.assertEqual(self.decode(name)[1]["source"], "bundle")
