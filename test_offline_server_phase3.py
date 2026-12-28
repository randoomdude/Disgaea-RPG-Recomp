"""Live Phase 3 HTTP contracts, using a disposable save and cache."""
from http.client import HTTPConnection
import json
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from offline_server import audio
from offline_server.assets import AssetBridge
from offline_server.battle_payload import fnv1a32
from offline_server.config import AudioConfig, ServerConfig, load_config
from offline_server.gacha_engine import grant_character
from offline_server.master import MasterData
from offline_server.rpc import AppContext
from offline_server.save import SaveStore
from offline_server.server import create_server

ROOT = Path(__file__).resolve().parent
PAYLOAD = "/client/api/battle/payload"
AUDIO = "/assets/audio/bgm/bgm_battle01.ogg"


class ConfigTests(unittest.TestCase):
    def test_defaults_and_legacy_config(self):
        cfg = ServerConfig()
        self.assertTrue(cfg.battle.interactive)
        self.assertEqual(cfg.audio, AudioConfig(True, "", "ffmpeg", "ogg", 160, 96, 2048, ""))
        old = cfg.to_dict()
        del old["audio"], old["battle"]["interactive"]
        old["battle"]["hl_per_exp"] = 42
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.json"
            path.write_text(json.dumps(old), encoding="utf-8")
            loaded = load_config(path)
        self.assertEqual(loaded.audio, cfg.audio)
        self.assertTrue(loaded.battle.interactive)
        self.assertEqual(loaded.battle.hl_per_exp, 42)

    def test_validation(self):
        cfg = ServerConfig()
        valid = dict(format="wav", decoder="ffmpeg", streaming_assets=str(ROOT), bgm_bitrate_kbps=16,
                     sfx_bitrate_kbps=512, cache_max_mb=0)
        self.assertEqual(cfg.apply_patch({"audio": valid}).audio, AudioConfig(**valid))
        for key, values in {"format": ["mp3"], "decoder": ["auto", "vgmstream"],
                            "streaming_assets": ["relative", str(ROOT) + "\x00"], "cache_max_mb": [-1],
                            "bgm_bitrate_kbps": [15, 513], "sfx_bitrate_kbps": [15, 513]}.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    cfg.apply_patch({"audio": {key: value}})


class Phase3HTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.master = MasterData(ROOT / ".local/database/disgaea.sqlite3")
        cls.addClassCleanup(cls.master.close)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        cfg = ServerConfig()
        save = SaveStore(base / "save.sqlite3", cfg)
        self.addCleanup(save.close)
        self.ctx = AppContext(cfg, self.master, save, random.Random(42), base / "config.json")
        with save.tx() as (conn, delta):
            save.ensure_seeded(conn, delta, self.master)
        assets = AssetBridge(cache_dir=base / "cache", master=self.master)
        server = create_server(self.ctx, host="127.0.0.1", port=0, assets=assets)
        self.addCleanup(server.server_close)
        self.server = server
        self.address = server.server_address
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def request(self, path, status=200, method="GET", headers=None, body=None):
        conn = HTTPConnection(*self.address, timeout=90)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            data = response.read()
            self.assertEqual(response.status, status, (method, path, data[:200]))
            return response.headers, data
        finally:
            conn.close()

    def rpc(self, method, params):
        body = json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params))
        _, data = self.request("/api/v1", method="POST", body=body,
                               headers={"Content-Type": "application/json"})
        reply = json.loads(data)
        self.assertFalse(reply.get("error") or reply.get("api_error"), reply)
        return reply["result"]

    def start(self):
        with self.ctx.lock, self.ctx.save.tx() as (conn, delta):
            # Keep the clear deterministic across session seeds and critical hits.
            party = [grant_character(self.ctx, conn, delta, cid, level=9999)[0]["id"]
                     for cid in (1, 2)]
            self.ctx.save.upsert_deck(conn, delta, 1, positions=party)
        return self.rpc("battle/start", dict(m_stage_id=100101, t_deck_no=1))["battle_session_id"]

    def test_bootstrap(self):
        info = json.loads(self.request("/client/api/bootstrap")[1])["audio"]
        self.assertEqual(set(info), {"available", "ffmpeg", "format"})
        self.assertIsInstance(info["available"], bool)
        self.assertIsInstance(info["ffmpeg"], bool)
        self.assertIn(info["format"], ("ogg", "wav"))

    def test_admin_audio_settings_are_local_only(self):
        original = self.ctx.config.to_dict()
        for key, value in (("ffmpeg_path", str(ROOT / "other.exe")),
                           ("streaming_assets", str(ROOT)), ("decoder", "ffmpeg")):
            with self.subTest(key=key):
                body = json.dumps({"audio": {key: value, "enabled": False}})
                self.request("/admin/config", 400, "POST", body=body)
                self.assertEqual(self.ctx.config.to_dict(), original)
                self.assertFalse(self.ctx.config_path.exists())

    def test_bad_authorities_and_duplicate_headers(self):
        host = "localhost:" + str(self.address[1])
        for name, value, status in (("Host", host, 403), ("Origin", "http://" + host, 403),
                                    ("Content-Length", "0", 400)):
            with self.subTest(name=name):
                conn = HTTPConnection(*self.address, timeout=5)
                try:
                    conn.putrequest("POST", "/admin/config", skip_host=True)
                    conn.putheader("Host", host)
                    conn.putheader("Origin", "http://" + host)
                    conn.putheader("Content-Length", "0")
                    conn.putheader(name, value)
                    conn.endheaders()
                    self.assertEqual(conn.getresponse().status, status)
                finally:
                    conn.close()
        for port in ("", "0", "65536", "abc", "80:80", str(self.address[1] % 65535 + 1)):
            self.request("/health", 403, headers={"Host": "localhost:" + port})
        self.request("/health", 403, headers={"Origin": ""})
        self.request("/health", headers={"Host": host, "Origin": "http://" + host})

    def test_response_header_controls(self):
        for control in "\r\n\x00":
            for headers in ({"X-Test": "a" + control}, {"X" + control: "value"}):
                with self.assertRaises(ValueError):
                    self.server.RequestHandlerClass._send(None, 200, "text/plain", b"", headers)

    def test_reset_requires_matching_session(self):
        sid = self.start()
        for value, code in [(None, 400), (False, 400), (0, 400), ("1", 400), (sid + 1, 409)]:
            body = json.dumps(dict(jsonrpc="2.0", id=1, method="battle/reset",
                                   params={"battle_session_id": value}))
            error = json.loads(self.request("/api/v1", method="POST", body=body)[1])["api_error"]
            self.assertEqual((error["code"], error["status"]), (code, code))
            self.request(PAYLOAD + f"?session={sid}")
        self.assertTrue(self.rpc("battle/reset", {"battle_session_id": sid})["reset"])
        self.assertFalse(self.rpc("battle/reset", {"battle_session_id": sid})["reset"])

    def test_failed_probe(self):
        from offline_server.client_api import handle_client_api
        with patch.object(audio, "_encoder", return_value=None):
            bridge = audio.AudioBridge(cache_dir=self.ctx.config_path.parent / "audio",
                                       config=AudioConfig(ffmpeg_path=str(ROOT / "missing.exe")))
        assets = AssetBridge(cache_dir=self.ctx.config_path.parent / "assets", master=self.master)
        reply = handle_client_api(self.ctx, assets, "GET", "/client/api/bootstrap", {}, audio=bridge)
        self.assertTrue(bridge.ffmpeg_path)
        self.assertFalse(json.loads(reply[2])["audio"]["ffmpeg"])

    def test_story_audio(self):
        talks = json.loads(self.request("/client/api/story/111")[1])["talks"]
        self.assertTrue(talks)
        for talk, row in zip(talks, self.master.get_story_talks(111), strict=True):
            for field in ("bgm", "se", "voice_character_id", "voice_name"):
                self.assertEqual(talk[field], row[field])

    def test_session_validation(self):
        for query in ("", "?session=", "?session=-1", "?session=0", "?session=1.0",
                      "?session=+1", "?session=1&session=1", "?session=&session=1",
                      "?session=9223372036854775808", "?session=" + "9" * 5000):
            with self.subTest(query=query[:50]):
                self.request(PAYLOAD + query, 400)
        self.request(PAYLOAD + "?session=9223372036854775807", 404)
        self.request(PAYLOAD + "?session=1", 404)
        self.request(PAYLOAD + "?session=1", 405, "POST")
        self.request(PAYLOAD + f"?session={self.start() + 1}", 409)

    def test_session_payload(self):
        sid = self.start()
        headers, data = self.request(PAYLOAD + f"?session={sid}")
        self.assertEqual(headers["Cache-Control"], "no-store")
        payload = json.loads(data)
        self.assertEqual(set(payload), {"rules_version", "session", "stage", "waves", "enemies",
                                        "party", "commands", "evilities", "missions", "crit", "warnings"})
        self.assertEqual(payload["rules_version"], "p3.1")
        session = payload["session"]
        self.assertEqual(session["battle_session_id"], sid)
        self.assertEqual(session["m_stage_id"], 100101)
        self.assertEqual(session["seed"], fnv1a32(f"{sid}|{session['created_at']}"))
        self.assertEqual(payload["stage"]["id"], 100101)
        self.assertEqual(payload["stage"]["bgm"], "bgm_battle01")
        self.assertEqual([len(w["enemies"]) for w in payload["waves"]], [5, 5, 5])
        self.assertEqual([p["uid"] for p in payload["party"]], ["p1", "p2"])
        self.assertEqual([m["id"] for m in payload["missions"]], [1001011, 1001012, 1001013])

    def test_audio_errors_and_fallback(self):
        self.request(AUDIO, 405, "POST")
        self.request(AUDIO, 403, headers={"Origin": "https://example.invalid"})
        for segment in ("..", "%2e", "\\"):
            self.request("/assets/audio/" + segment + "/bgm/bgm_battle01.ogg", 400)
        missing = "/assets/audio/bgm/bgm_absent_phase3.ogg"
        self.request(missing, 404)
        headers, data = self.request(missing + "?fallback=silent")
        self.assertEqual(headers["Content-Type"], "audio/wav")
        self.assertEqual(headers["X-Audio-Fallback"], "silence")
        self.assertEqual(data[:4], b"RIFF")
        self.assertEqual(data[8:12], b"WAVE")
        self.assertEqual(set(data[44:]), {0})

    @unittest.skipUnless((audio._STREAMING / "BGM/bgm_battle01.awb").is_file()
                         and (audio._FFMPEG.is_file() or shutil.which("ffmpeg")), "DMM + ffmpeg required")
    def test_audio_http(self):
        headers, data = self.request(AUDIO)
        self.assertIn(data[:4], (b"OggS", b"RIFF"))
        self.assertGreater(len(data), 512)
        head, empty = self.request(AUDIO, method="HEAD")
        self.assertEqual(empty, b"")
        self.assertEqual(head.get_all("Content-Length"), [str(len(data))])
        part, chunk = self.request(AUDIO, 206, headers={"Range": "bytes=4-15"})
        self.assertEqual(part["Content-Range"], f"bytes 4-15/{len(data)}")
        self.assertEqual(chunk, data[4:16])
        cached, empty = self.request(AUDIO, 304, headers={"If-None-Match": headers["ETag"]})
        self.assertEqual(empty, b"")
        self.assertNotIn("Content-Length", cached)
        self.request(AUDIO, 416, headers={"Range": f"bytes={len(data)}-"})

    def test_static_scripts(self):
        for name in ("audio", "battle_sim", "battle_effects", "battle_ai", "battle_ui"):
            with self.subTest(name=name):
                headers, data = self.request(f"/client/{name}.js")
                self.assertEqual(headers.get_content_type(), "text/javascript")
                self.assertTrue(data)

    @unittest.skipUnless(shutil.which("node"), "Node required")
    def test_auto_battle(self):
        sid = self.start()
        _, payload = self.request(PAYLOAD + f"?session={sid}")
        script = """
            const BattleSim = require('./client/battle_sim.js');
            require('./client/battle_effects.js').install(BattleSim);
            require('./client/battle_ai.js').install(BattleSim);
            const sim = BattleSim.create(JSON.parse(require('fs').readFileSync(0, 'utf8')));
            for (let i = 0; !sim.state.result && i < 1000; i++) sim.act(sim.autoAction());
            process.stdout.write(JSON.stringify(sim.endParams()));
        """
        result = subprocess.run(["node", "-e", script], cwd=ROOT, input=payload,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        params = json.loads(result.stdout)
        self.assertEqual(params["result"], 2)
        self.assertTrue(any(params["stage_mission"]))
        self.rpc("battle/end", params)
        self.request(PAYLOAD + f"?session={sid}", 404)
        with self.ctx.lock, self.ctx.save.tx() as (conn, _):
            stage = self.ctx.save.get_clear_stage(conn, 100101)
            self.assertEqual(stage["clear_flg"], 1)
            self.assertEqual(stage["clear_num"], 1)
            saved = self.ctx.save.get_stage_mission(conn, 100101)
            self.assertEqual([saved[f"clear_flg_{i}"] for i in (1, 2, 3)], params["stage_mission"])


if __name__ == "__main__":
    unittest.main()
