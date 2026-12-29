"""Comprehensive unittest suite for the Windows offline desktop client.

Covers:
1. AssetBridge (offline_server/assets.py): real PNG decoding, disk cache hit,
   ETag / If-None-Match 304, missing numeric ID placeholder, missing DMM root
   placeholder, traversal/invalid paths, symlink outside root rejection,
   has_banner_art.
2. /client/api/* (offline_server/client_api.py): bootstrap schema, banners
   ordering/filtering/search/pagination, stories ordering and clear transition,
   story/<id> joins and error codes, stages ordering/combat_only/clear
   transition, 405 on POST, 403 on cross-origin Origin.
3. Static client routes (offline_server/server.py + client/): HTML/CSS/JS MIME
   types and refs, raw traversal rejection, root 404, zero literal http(s)://
   URLs, optional `node --check client/app.js`.
4. Launcher (offline_server/launcher.py): Edge --app launch args, browser
   fallback when Edge missing, _healthy() against live and unused ports.
5. Live end-to-end client flow mirroring client/app.js.

All save DBs, configs, and asset caches live inside tempfile.TemporaryDirectory().
`.local/database/disgaea.sqlite3` is opened read-only via MasterData.
"""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import random
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from offline_server.assets import AssetBridge, _ROOT as DEFAULT_ASSET_ROOT
from offline_server.config import ServerConfig
from offline_server.launcher import _healthy, _open
from offline_server.master import MasterData
from offline_server.rpc import AppContext
from offline_server.save import SaveStore
from offline_server.server import create_server

REPO_ROOT = Path(__file__).resolve().parent
MASTER_DB = REPO_ROOT / ".local" / "database" / "disgaea.sqlite3"
CLIENT_DIR = REPO_ROOT / "client"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_MASTER: MasterData | None = None


def setUpModule() -> None:
    global _MASTER
    _MASTER = MasterData(MASTER_DB)


def tearDownModule() -> None:
    global _MASTER
    if _MASTER is not None:
        _MASTER.close()
        _MASTER = None


def _master() -> MasterData:
    assert _MASTER is not None, "MasterData not initialized"
    return _MASTER


def _has_dmm_assets() -> bool:
    return DEFAULT_ASSET_ROOT.is_dir()


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _make_server(
    tmp: str | Path,
    *,
    asset_root: Path | None = None,
    cfg: ServerConfig | None = None,
    seed: int = 12345,
    seeded: bool = True,
):
    tmp_path = Path(tmp)
    cfg = cfg or ServerConfig()
    config_path = tmp_path / "config.json"
    save = SaveStore(tmp_path / "save.sqlite3", cfg)
    ctx = AppContext(
        config=cfg,
        master=_master(),
        save=save,
        rng=random.Random(seed),
        config_path=config_path,
    )
    if seeded:
        with ctx.save.tx() as (conn, delta):
            ctx.save.ensure_seeded(conn, delta, ctx.master)
    assets = AssetBridge(
        asset_root=DEFAULT_ASSET_ROOT if asset_root is None else asset_root,
        cache_dir=tmp_path / "asset_cache",
        master=ctx.master,
    )
    server = create_server(ctx, host="127.0.0.1", port=0, assets=assets)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return ctx, assets, server, thread


def _stop_server(server, thread, ctx: AppContext) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    ctx.save.close()


def _http(
    port: int,
    method: str,
    path: str,
    body: dict | bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        req_headers = dict(headers or {})
        payload: bytes | None = None
        if isinstance(body, dict):
            payload = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        elif body is not None:
            payload = body
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw
    finally:
        conn.close()


def _http_json(
    port: int,
    method: str,
    path: str,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict]:
    status, resp_headers, raw = _http(port, method, path, body=body, headers=headers)
    data = json.loads(raw.decode("utf-8")) if raw else {}
    return status, resp_headers, data


def _rpc(port: int, method: str, params: dict | None = None, req_id: int = 1) -> dict:
    status, _headers, data = _http_json(
        port,
        "POST",
        "/api/v1",
        {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
    )
    if status != 200:
        raise AssertionError(f"RPC {method} returned HTTP {status}: {data}")
    if data.get("error") or data.get("api_error"):
        raise AssertionError(f"RPC {method} returned error: {data}")
    return data["result"]


def _probe_asset_id(category: str) -> int | None:
    """Find a numeric ID present in both disgaea.sqlite3 and the DMM asset folder."""
    master = _master()
    if category == "item":
        folders = (
            DEFAULT_ASSET_ROOT / "images/item_icon/normal",
            DEFAULT_ASSET_ROOT / "images/item_icon/small",
        )
        candidates = set(master.items.keys())
        icon_nos = {
            int(row["icon_no"])
            for row in master.items.values()
            if isinstance(row.get("icon_no"), int) and row["icon_no"] > 0
        }
        candidates.update(icon_nos)
    elif category == "chara/command":
        folders = (DEFAULT_ASSET_ROOT / "images/chara/command",)
        rows = master._query("SELECT id, resource_id, icon_type FROM m_command")
        candidates = set()
        for row in rows:
            for key in ("id", "resource_id", "icon_type"):
                val = row.get(key)
                if isinstance(val, int) and val > 0:
                    candidates.add(val)
    else:
        return None

    for folder in folders:
        if not folder.is_dir():
            continue
        for entry in sorted(os.listdir(folder)):
            if entry.isdecimal() and int(entry) in candidates and (folder / entry).is_file():
                return int(entry)
    for folder in folders:
        if not folder.is_dir():
            continue
        for entry in sorted(os.listdir(folder)):
            if entry.isdecimal() and (folder / entry).is_file():
                return int(entry)
    return None


class TestAssetBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cache_dir = self.tmp / "cache"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _require_dmm(self) -> None:
        if not _has_dmm_assets():
            self.skipTest(f"DMM assetbundle directory missing: {DEFAULT_ASSET_ROOT}")

    def test_real_png_decoding_core_and_probed_categories(self) -> None:
        self._require_dmm()
        bridge = AssetBridge(asset_root=DEFAULT_ASSET_ROOT, cache_dir=self.cache_dir, master=_master())

        item_id = _probe_asset_id("item")
        command_id = _probe_asset_id("chara/command")
        self.assertIsNotNone(item_id, "Expected at least one item icon bundle in DMM folder")
        self.assertIsNotNone(command_id, "Expected at least one chara/command icon bundle in DMM folder")

        targets = [
            "chara/illust/1",
            "chara/face/1",
            "gacha/100001",
            "bg/1002",
            "equipment/1",
            f"item/{item_id}",
            f"chara/command/{command_id}",
        ]
        for rel in targets:
            with self.subTest(asset=rel):
                status, mime, data, headers = bridge.handle_asset(f"/assets/{rel}.png")
                self.assertEqual(status, 200)
                self.assertEqual(mime, "image/png")
                self.assertTrue(data.startswith(PNG_SIGNATURE), f"{rel} did not decode to PNG")
                self.assertNotIn(b"<svg", data[:128].lower())
                self.assertIn("ETag", headers)
                self.assertIn("Cache-Control", headers)

    def test_disk_png_cache_hit_skips_redecode(self) -> None:
        self._require_dmm()
        bridge = AssetBridge(asset_root=DEFAULT_ASSET_ROOT, cache_dir=self.cache_dir, master=_master())
        status1, mime1, data1, headers1 = bridge.handle_asset("/assets/chara/face/1.png")
        self.assertEqual(status1, 200)
        self.assertEqual(mime1, "image/png")
        self.assertTrue(data1.startswith(PNG_SIGNATURE))

        cached_file = self.cache_dir / "chara" / "face" / "1.png"
        self.assertTrue(cached_file.is_file(), f"Expected cached PNG at {cached_file}")
        self.assertEqual(cached_file.read_bytes(), data1)

        with patch.object(AssetBridge, "_decode", side_effect=AssertionError("cache miss on second fetch")):
            status2, mime2, data2, headers2 = bridge.handle_asset("/assets/chara/face/1.png")
        self.assertEqual(status2, 200)
        self.assertEqual(mime2, "image/png")
        self.assertEqual(data2, data1)
        self.assertEqual(headers2["ETag"], headers1["ETag"])

    def test_etag_and_if_none_match_returns_304(self) -> None:
        self._require_dmm()
        bridge = AssetBridge(asset_root=DEFAULT_ASSET_ROOT, cache_dir=self.cache_dir, master=_master())
        status, mime, data, headers = bridge.handle_asset("/assets/chara/face/1.png")
        self.assertEqual(status, 200)
        self.assertEqual(mime, "image/png")
        etag = headers["ETag"]
        self.assertTrue(etag.startswith('"') and etag.endswith('"'))

        status304, _mime304, body304, headers304 = bridge.handle_asset(
            "/assets/chara/face/1.png", if_none_match=etag
        )
        self.assertEqual(status304, 304)
        self.assertEqual(body304, b"")
        self.assertEqual(headers304["ETag"], etag)

        # Weak ETag comparison should also match.
        status_weak, _mime_w, body_w, headers_w = bridge.handle_asset(
            "/assets/chara/face/1.png", if_none_match=f"W/{etag}"
        )
        self.assertEqual(status_weak, 304)
        self.assertEqual(body_w, b"")
        self.assertEqual(headers_w["ETag"], etag)

    def test_missing_numeric_id_returns_svg_placeholder(self) -> None:
        bridge = AssetBridge(asset_root=DEFAULT_ASSET_ROOT, cache_dir=self.cache_dir, master=_master())
        status, mime, data, headers = bridge.handle_asset("/assets/chara/illust/999999999.png")
        self.assertEqual(status, 200)
        self.assertTrue(mime.startswith("image/svg+xml"))
        self.assertIn(b"<svg", data)
        self.assertIn("ETag", headers)

    def test_missing_dmm_directory_returns_svg_placeholder(self) -> None:
        bridge = AssetBridge(
            asset_root=self.tmp / "missing",
            cache_dir=self.cache_dir,
            master=_master(),
        )
        self.assertFalse(bridge.available)
        status, mime, data, _headers = bridge.handle_asset("/assets/chara/illust/1.png")
        self.assertEqual(status, 200)
        self.assertTrue(mime.startswith("image/svg+xml"))
        self.assertIn(b"<svg", data)
        self.assertFalse(bridge.has_banner_art(100001))

    def test_invalid_and_traversal_paths_rejected(self) -> None:
        bridge = AssetBridge(asset_root=self.tmp / "missing", cache_dir=self.cache_dir, master=_master())
        bad_paths = [
            "/assets/../offline_server/server.py",
            "/assets/chara/illust/../1.png",
            "/assets/chara/illust/abc.png",
            "/assets/chara/illust/%2e%2e.png",
            "/assets/chara/illust/1%2e2.png",
            "/assets/chara\\illust/1.png",
            "/assets/chara/illust/1\\2.png",
            "/assets/",
            "/assets/chara/illust/.png",
            "/assets/chara/illust/1/extra.png",
            "/assets/unknown/1.png",
            "/assets/chara/illust/1.jpg",
        ]
        for path in bad_paths:
            with self.subTest(path=path):
                status, _mime, _data, _headers = bridge.handle_asset(path)
                self.assertIn(status, (400, 404), f"Unexpected status {status} for {path!r}")

    def test_symlink_outside_root_rejected(self) -> None:
        outside_dir = self.tmp / "outside"
        outside_dir.mkdir(parents=True)
        outside_file = outside_dir / "secret"
        outside_file.write_bytes(PNG_SIGNATURE + b"fake")

        fake_root = self.tmp / "asset_root"
        illust_dir = fake_root / "images" / "chara" / "illust"
        banner_dir = fake_root / "images" / "gacha" / "top_banner"
        illust_dir.mkdir(parents=True)
        banner_dir.mkdir(parents=True)

        link_illust = illust_dir / "123"
        link_banner = banner_dir / "100001"
        try:
            os.symlink(outside_file, link_illust)
            os.symlink(outside_file, link_banner)
        except OSError as exc:
            self.skipTest(f"OS symlink privilege unavailable: {exc}")

        bridge = AssetBridge(asset_root=fake_root, cache_dir=self.cache_dir, master=_master())
        status, _mime, _data, _headers = bridge.handle_asset("/assets/chara/illust/123.png")
        self.assertEqual(status, 400)
        self.assertFalse(bridge.has_banner_art(100001))
        self.assertNotIn(100001, bridge.banner_ids)

    def test_has_banner_art_100001(self) -> None:
        self._require_dmm()
        bridge = AssetBridge(asset_root=DEFAULT_ASSET_ROOT, cache_dir=self.cache_dir, master=_master())
        self.assertTrue(bridge.has_banner_art(100001))
        self.assertIn(100001, bridge.banner_ids)


class TestClientApiAndStaticRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ctx, self.assets, self.server, self.thread = _make_server(self.tmp)
        self.port = self.server.server_port

    def tearDown(self) -> None:
        _stop_server(self.server, self.thread, self.ctx)
        self._tmp.cleanup()

    def test_bootstrap_exact_keys_and_populated_dicts(self) -> None:
        status, headers, data = _http_json(self.port, "GET", "/client/api/bootstrap")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["content-type"])
        expected_keys = {
            "audio",
            "version",
            "assets_available",
            "asset_root",
            "config",
            "characters",
            "commands",
            "weapons",
            "equipments",
            "items",
            "innocents",
        }
        self.assertEqual(set(data.keys()), expected_keys)
        for key in ("characters", "commands", "weapons", "equipments", "items", "innocents"):
            self.assertIsInstance(data[key], dict)
            self.assertGreater(len(data[key]), 0, f"{key} should be populated")
        self.assertIsInstance(data["config"], dict)
        self.assertIn("gacha", data["config"])
        self.assertIn("battle", data["config"])
        self.assertIsInstance(data["assets_available"], bool)

    def test_banners_ordering_filters_search_and_pagination(self) -> None:
        status, _h, data = _http_json(self.port, "GET", "/client/api/banners?limit=20&offset=0")
        self.assertEqual(status, 200)
        self.assertGreater(data["total"], 20)
        self.assertEqual(len(data["banners"]), 20)
        self.assertEqual(data["banners"][0]["id"], 100001)

        # Pagination: offset slices deterministically.
        status_p2, _h, page2 = _http_json(self.port, "GET", "/client/api/banners?limit=10&offset=10")
        self.assertEqual(status_p2, 200)
        self.assertEqual(
            [b["id"] for b in page2["banners"]],
            [b["id"] for b in data["banners"][10:20]],
        )

        # Search by ID.
        status_q, _h, qdata = _http_json(self.port, "GET", "/client/api/banners?q=100001")
        self.assertEqual(status_q, 200)
        self.assertGreaterEqual(qdata["total"], 1)
        self.assertEqual(qdata["banners"][0]["id"], 100001)

        # Selectable-only filter.
        status_sel, _h, seldata = _http_json(
            self.port, "GET", "/client/api/banners?selectable_only=1&limit=200"
        )
        self.assertEqual(status_sel, 200)
        self.assertGreater(seldata["total"], 0)
        self.assertTrue(all(b["selectable_count"] > 0 for b in seldata["banners"]))

        # has_art=1 filter.
        if _has_dmm_assets():
            status_art, _h, artdata = _http_json(
                self.port, "GET", "/client/api/banners?has_art=1&limit=50"
            )
            self.assertEqual(status_art, 200)
            self.assertGreater(artdata["total"], 0)
            self.assertTrue(all(b["has_art"] is True for b in artdata["banners"]))
        else:
            status_art, _h, artdata = _http_json(self.port, "GET", "/client/api/banners?has_art=1")
            self.assertEqual(status_art, 200)
            self.assertEqual(artdata["total"], 0)

    def test_stories_ordering_and_clear_flip(self) -> None:
        status, _h, data = _http_json(self.port, "GET", "/client/api/stories?limit=20&offset=0")
        self.assertEqual(status, 200)
        self.assertGreater(data["total"], 0)
        first = data["stories"][0]
        self.assertEqual(first["m_stage_id"], 101101)
        self.assertFalse(first["cleared"])

        _rpc(self.port, "battle/story", {"m_stage_id": 101101})
        status2, _h, data2 = _http_json(self.port, "GET", "/client/api/stories?limit=5&offset=0")
        self.assertEqual(status2, 200)
        self.assertEqual(data2["stories"][0]["m_stage_id"], 101101)
        self.assertTrue(data2["stories"][0]["cleared"])

    def test_story_detail_and_error_codes(self) -> None:
        status, _h, story = _http_json(self.port, "GET", "/client/api/story/111")
        self.assertEqual(status, 200)
        self.assertEqual(story["m_story_id"], 111)
        self.assertIsInstance(story["talks"], list)
        self.assertGreater(len(story["talks"]), 0)
        found_char = False
        for talk in story["talks"]:
            for slot in ("chara1", "chara2", "chara3"):
                entry = talk[slot]
                if entry is not None:
                    self.assertIn("name", entry)
                    self.assertIn("img_base", entry)
                    self.assertIn("disabled", entry)
                    found_char = True
        self.assertTrue(found_char, "Expected at least one joined character in story 111")

        status_bad, _h, _d = _http_json(self.port, "GET", "/client/api/story/abc")
        self.assertEqual(status_bad, 400)

        status_404, _h, _d = _http_json(self.port, "GET", "/client/api/story/999999999")
        self.assertEqual(status_404, 404)

    def test_stages_ordering_combat_only_and_clear_update(self) -> None:
        status, _h, data = _http_json(self.port, "GET", "/client/api/stages?combat_only=1&limit=20")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(data["stages"]), 2)
        self.assertEqual(data["stages"][0]["id"], 100101)
        self.assertEqual(data["stages"][1]["id"], 5010101)
        self.assertTrue(all(s["m_story_id"] == 0 for s in data["stages"]))
        self.assertFalse(data["stages"][0]["cleared"])

        started = _rpc(self.port, "battle/start", {"m_stage_id": 100101, "t_deck_no": 1})
        _rpc(
            self.port,
            "battle/end",
            {
                "result": 2,
                "m_stage_id": 100101,
                "battle_session_id": started["battle_session_id"],
                "stage_mission": [1, 1, 1],
            },
        )
        status2, _h, data2 = _http_json(self.port, "GET", "/client/api/stages?combat_only=1&limit=5")
        self.assertEqual(status2, 200)
        self.assertEqual(data2["stages"][0]["id"], 100101)
        self.assertTrue(data2["stages"][0]["cleared"])

    def test_post_bootstrap_405_and_cross_origin_403(self) -> None:
        status405, _h, _b = _http(self.port, "POST", "/client/api/bootstrap", body={})
        self.assertEqual(status405, 405)

        status403, _h, _b = _http(
            self.port,
            "GET",
            "/client/api/bootstrap",
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(status403, 403)

    def test_static_client_routes_mime_types_and_refs(self) -> None:
        for path, expected_mime in (
            ("/client", "text/html"),
            ("/client/", "text/html"),
            ("/client/styles.css", "text/css"),
            ("/client/progression_ui.js", "text/javascript"),
            ("/client/town_ui.js", "text/javascript"),
            ("/client/endgame_ui.js", "text/javascript"),
            ("/client/app.js", "text/javascript"),
        ):
            with self.subTest(path=path):
                status, headers, raw = _http(self.port, "GET", path)
                self.assertEqual(status, 200)
                self.assertIn(expected_mime, headers["content-type"])
                self.assertGreater(len(raw), 0)
                if expected_mime == "text/html":
                    html = raw.decode("utf-8")
                    self.assertIn("/client/styles.css", html)
                    self.assertIn("/client/progression_ui.js", html)
                    self.assertIn("/client/town_ui.js", html)
                    self.assertIn("/client/endgame_ui.js", html)
                    self.assertIn("/client/app.js", html)

    def test_static_traversal_and_root_return_404(self) -> None:
        status_trav, _h, _b = _http(self.port, "GET", "/client/../offline_server/server.py")
        self.assertEqual(status_trav, 404)

        status_root, _h, _b = _http(self.port, "GET", "/")
        self.assertEqual(status_root, 404)

    def test_client_files_have_no_literal_http_urls(self) -> None:
        url_re = re.compile(r"https?://", re.IGNORECASE)
        for name in ("index.html", "styles.css", "app.js", "progression_ui.js", "town_ui.js", "endgame_ui.js"):
            text = (CLIENT_DIR / name).read_text(encoding="utf-8")
            with self.subTest(file=name):
                self.assertIsNone(url_re.search(text), f"Found literal http(s):// in client/{name}")
                self.assertNotIn("innerHTML", text, f"Found innerHTML in client/{name}")

    def test_app_js_node_syntax_check(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node executable not found on PATH")
        for name in ("app.js", "progression_ui.js", "town_ui.js", "endgame_ui.js"):
            with self.subTest(file=name):
                result = subprocess.run(
                    [node, "--check", str(CLIENT_DIR / name)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, f"node --check {name} failed:\n{result.stderr}")


class TestLauncher(unittest.TestCase):
    def test_open_launches_edge_with_app_flags(self) -> None:
        port = 18765
        with (
            patch("offline_server.launcher.Path.is_file", return_value=True),
            patch("offline_server.launcher.subprocess.Popen") as mock_popen,
            patch("offline_server.launcher.webbrowser.open") as mock_web,
        ):
            _open(port)
        mock_popen.assert_called_once()
        mock_web.assert_not_called()
        argv = mock_popen.call_args.args[0]
        self.assertTrue(argv[0].lower().endswith("msedge.exe"), f"Unexpected Edge binary: {argv[0]}")
        self.assertIn(f"--app=http://127.0.0.1:{port}/client", argv)
        self.assertTrue(any(arg.startswith("--user-data-dir=") for arg in argv))

    def test_open_falls_back_to_webbrowser_when_edge_missing(self) -> None:
        port = 18766
        with (
            patch("offline_server.launcher.Path.is_file", return_value=False),
            patch("offline_server.launcher.subprocess.Popen") as mock_popen,
            patch("offline_server.launcher.webbrowser.open") as mock_web,
        ):
            _open(port)
        mock_popen.assert_not_called()
        mock_web.assert_called_once_with(f"http://127.0.0.1:{port}/client")

    def test_healthy_true_for_live_server_and_false_for_unused_port(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx, _assets, server, thread = _make_server(tmp)
            try:
                status, _h, health = _http_json(server.server_port, "GET", "/health")
                self.assertEqual(status, 200)
                self.assertEqual(health.get("app"), "disgaea-offline-server")
                self.assertTrue(_healthy(server.server_port))
            finally:
                _stop_server(server, thread, ctx)
        self.assertFalse(_healthy(_unused_port()))

    def test_healthy_rejects_unrelated_service(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class DummyHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        dummy = HTTPServer(("127.0.0.1", 0), DummyHandler)
        thread = threading.Thread(target=dummy.serve_forever, daemon=True)
        thread.start()
        try:
            self.assertFalse(_healthy(dummy.server_port))
        finally:
            dummy.shutdown()
            dummy.server_close()
            thread.join(timeout=5)

    def test_open_falls_back_when_edge_popen_raises_oserror(self) -> None:
        port = 18767
        with (
            patch("offline_server.launcher.Path.is_file", return_value=True),
            patch("offline_server.launcher.subprocess.Popen", side_effect=OSError("launch failed")) as mock_popen,
            patch("offline_server.launcher.webbrowser.open") as mock_web,
        ):
            _open(port)
        self.assertGreaterEqual(mock_popen.call_count, 1)
        mock_web.assert_called_once_with(f"http://127.0.0.1:{port}/client")


class TestEndToEndClientFlow(unittest.TestCase):
    def test_full_client_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx, _assets, server, thread = _make_server(tmp)
            port = server.server_port
            try:
                # 1. Boot
                status, _h, boot = _http_json(port, "GET", "/client/api/bootstrap")
                self.assertEqual(status, 200)
                self.assertIn("characters", boot)
                idx = _rpc(port, "player/index")
                self.assertIn("after_t_status", idx)
                profile = _rpc(port, "player/profile")
                self.assertTrue(profile)

                # 2. Rename player
                new_name = "TestOverlord"
                _rpc(port, "player/update_name", {"name": new_name})
                profile_after = _rpc(port, "player/profile")
                prof_row = profile_after[0] if isinstance(profile_after, list) else profile_after
                self.assertEqual(prof_row["name"], new_name)

                # 3. Summon 10x on 100001
                summon = _rpc(port, "gacha/do", {"m_gacha_id": 100001, "num": 10})
                self.assertEqual(len(summon["gacha_result"]), 10)

                idx2 = _rpc(port, "player/index")
                chars = idx2["after_t_characters"]
                self.assertGreaterEqual(len(chars), 10)
                target = chars[-1]
                cid = target["id"]
                start_lv = target["lv"]

                # 4. Favorite, lock, and level up; verify favorite_char_id on player/index
                _rpc(port, "player/update_chara_detail", {"t_character_id": cid, "lock_flg": 1})
                _rpc(port, "player/update_chara_detail", {"t_character_id": cid, "favorite_flg": 1})
                _rpc(port, "character/status_up", {"t_character_id": cid, "lv": start_lv + 10})

                idx3 = _rpc(port, "player/index")
                self.assertEqual(idx3["after_t_status"]["favorite_char_id"], cid)
                updated_char = next(c for c in idx3["after_t_characters"] if c["id"] == cid)
                self.assertEqual(updated_char["lock_flg"], 1)
                self.assertEqual(updated_char["lv"], start_lv + 10)

                # 5. Grant starter gear and equip
                st_w, _h, _dw = _http_json(port, "POST", "/admin/grant", {"m_weapon_id": 10001})
                st_e, _h, _de = _http_json(port, "POST", "/admin/grant", {"m_equipment_id": 10001})
                self.assertEqual(st_w, 200)
                self.assertEqual(st_e, 200)

                weapons = _rpc(port, "player/weapons")
                equips = _rpc(port, "player/equipments")
                wid = weapons[-1]["id"]
                eid = equips[-1]["id"]

                equip_res = _rpc(
                    port,
                    "player/change_chara_equipment",
                    {
                        "t_character_id": cid,
                        "set_weapon_id_list": [wid],
                        "set_equipment_id_list": [eid],
                    },
                )
                self.assertTrue(any(w["id"] == wid and w["set_chara_id"] == cid for w in equip_res["t_weapons"]))
                self.assertTrue(any(e["id"] == eid and e["set_chara_id"] == cid for e in equip_res["t_equipments"]))

                # 6. Save deck 1
                deck_res = _rpc(
                    port,
                    "player/update_deck",
                    {
                        "selectDeckNo": 1,
                        "deck_data": [
                            {
                                "deck_no": 1,
                                "name": "Test Party",
                                "t_character_ids": [cid, 0, 0, 0, 0],
                                "leader_t_character_id": cid,
                            }
                        ],
                    },
                )
                self.assertEqual(deck_res["after_t_decks"][0]["deck_no"], 1)
                self.assertEqual(deck_res["after_t_decks"][0]["pos1"], cid)

                # 7. Read story 111 and mark cleared (m_stage_id=101101)
                st_story, _h, story = _http_json(port, "GET", "/client/api/story/111")
                self.assertEqual(st_story, 200)
                self.assertEqual(story["m_story_id"], 111)
                self.assertGreater(len(story["talks"]), 0)

                _rpc(port, "battle/story", {"m_stage_id": 101101})
                st_stories, _h, stories_data = _http_json(
                    port, "GET", "/client/api/stories?" + urlencode({"q": "101101"})
                )
                self.assertEqual(st_stories, 200)
                story_row = next(r for r in stories_data["stories"] if r["m_stage_id"] == 101101)
                self.assertTrue(story_row["cleared"])

                # 8. stage/info, battle/start, battle/end (result=2) on 100101
                info = _rpc(port, "stage/info", {"m_stage_id": 100101})
                self.assertTrue(info)
                battle_start = _rpc(port, "battle/start", {"m_stage_id": 100101, "t_deck_no": 1})
                bsid = battle_start["battle_session_id"]
                self.assertTrue(bsid)
                _rpc(
                    port,
                    "battle/end",
                    {
                        "result": 2,
                        "m_stage_id": 100101,
                        "battle_session_id": bsid,
                        "stage_mission": [1, 1, 1],
                    },
                )
                st_stages, _h, stages_data = _http_json(
                    port, "GET", "/client/api/stages?combat_only=1&limit=10"
                )
                self.assertEqual(st_stages, 200)
                stage_row = next(r for r in stages_data["stages"] if r["id"] == 100101)
                self.assertTrue(stage_row["cleared"])

                # 9. Patch gacha.rates.pickup_boost via /admin/config and confirm via /admin/status
                st_cfg, _h, cfg_res = _http_json(
                    port,
                    "POST",
                    "/admin/config",
                    {"gacha": {"rates": {"pickup_boost": 2.5}}},
                )
                self.assertEqual(st_cfg, 200)
                self.assertEqual(cfg_res["config"]["gacha"]["rates"]["pickup_boost"], 2.5)

                st_stat, _h, admin_status = _http_json(port, "GET", "/admin/status")
                self.assertEqual(st_stat, 200)
                self.assertEqual(admin_status["config"]["gacha"]["rates"]["pickup_boost"], 2.5)
            finally:
                _stop_server(server, thread, ctx)


if __name__ == "__main__":
    unittest.main()
