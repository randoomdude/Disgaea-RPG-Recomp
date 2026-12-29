"""Phase 5 Wave 1 Track B: campaigns, episodes, and Dark Gates read-only client API tests."""
import http.client
import json
from pathlib import Path
import random
import tempfile
import threading
import unittest
from urllib.parse import quote

from offline_server.assets import AssetBridge
from offline_server.config import ServerConfig
from offline_server.master import MasterData
from offline_server.rpc import AppContext
from offline_server.save import SaveStore
from offline_server.server import _STATIC, create_server


class CampaignsClientApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.master = MasterData(Path(__file__).resolve().parent / ".local/database/disgaea.sqlite3")
        cls.addClassCleanup(cls.master.close)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = ServerConfig()
        self.save = SaveStore(root / "save.sqlite3", config)
        self.addCleanup(self.save.close)
        self.ctx = AppContext(config, self.master, self.save, random.Random(42))
        with self.save.tx() as (conn, delta):
            self.save.ensure_seeded(conn, delta, self.master)
        assets = AssetBridge(asset_root=root / "assets", cache_dir=root / "cache", master=self.master)
        server = create_server(self.ctx, host="127.0.0.1", port=0, assets=assets)
        self.addCleanup(server.server_close)
        self.address = server.server_address
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

    def request(self, path, status=200, method="GET", headers=None):
        client = http.client.HTTPConnection(*self.address, timeout=15)
        try:
            client.request(method, path, headers=headers or {})
            response = client.getresponse()
            raw = response.read()
            self.assertEqual(response.status, status, (path, raw[:500]))
            return json.loads(raw)
        finally:
            client.close()

    def get(self, route, status=200, **kwargs):
        return self.request("/client/api/" + route, status, **kwargs)

    def test_static_allowlist_includes_endgame_ui(self):
        self.assertEqual(_STATIC.get("endgame_ui.js"), "text/javascript; charset=utf-8")

    def test_campaigns_categories_filters_search_and_pagination(self):
        data = self.get("campaigns")
        categories = data["categories"]
        expected_labels = {
            1: "Main Story",
            2: "Disgaea History",
            3: "Dark Gates",
            4: "Events",
            5: "Memory Events",
            6: "Extra",
            7: "Abyss Gate",
            8: "Research",
            9: "Special",
        }
        self.assertEqual({c["episode_type"]: c["label"] for c in categories}, expected_labels)
        self.assertTrue(all(c["count"] > 0 for c in categories))
        self.assertEqual(data["total"], sum(c["count"] for c in categories))
        self.assertEqual(len(data["episodes"]), 60)

        # Ordered by (episode_type, no, id).
        keys = [(e["episode_type"], e["no"], e["id"]) for e in data["episodes"]]
        self.assertEqual(keys, sorted(keys))

        # Required fields present.
        first = data["episodes"][0]
        self.assertEqual(
            set(first.keys()),
            {"id", "episode_type", "no", "name", "area_count", "stage_count",
             "combat_stage_count", "cleared_count", "cleared"},
        )
        self.assertGreater(first["area_count"], 0)
        self.assertGreater(first["stage_count"], 0)
        self.assertEqual(first["cleared_count"], 0)
        self.assertFalse(first["cleared"])

        # Filter by episode_type=1 (Main Story).
        main = self.get("campaigns?episode_type=1")
        main_count = next(c["count"] for c in categories if c["episode_type"] == 1)
        self.assertEqual(main["total"], main_count)
        self.assertTrue(all(e["episode_type"] == 1 for e in main["episodes"]))
        # Categories still report full breakdown across all episode types.
        self.assertEqual(main["categories"], categories)

        # Pagination.
        page = self.get("campaigns?episode_type=1&limit=3&offset=2")
        self.assertEqual(page["total"], main_count)
        self.assertEqual(page["episodes"], main["episodes"][2:5])

        # Search by ID and name.
        by_id = self.get("campaigns?q=501")
        self.assertTrue(any(e["id"] == 501 for e in by_id["episodes"]))
        dark_gate_name = next(e["name"] for e in by_id["episodes"] if e["id"] == 501)
        by_name = self.get(f"campaigns?q={quote(dark_gate_name)}")
        self.assertTrue(any(e["id"] == 501 for e in by_name["episodes"]))
        self.assertEqual(self.get("campaigns?q=no_such_campaign_xyz")["total"], 0)

        # Clear stage + clear episode updates campaigns response.
        ep1 = self.get("episode/1")
        st0 = ep1["areas"][0]["stages"][0]
        with self.save.tx() as (conn, delta):
            self.save.upsert_clear_stage(conn, delta, st0["id"], st0["rank"], clear_flg=1, clear_num=2)
            self.save.add_clear_episode(conn, delta, st0["rank"], 1)
        after = self.get("campaigns?episode_type=1")
        ep1_row = next(e for e in after["episodes"] if e["id"] == 1)
        self.assertEqual(ep1_row["cleared_count"], 1)
        self.assertTrue(ep1_row["cleared"])

        # Invalid episode_type / pagination -> 400.
        for bad in (
            "campaigns?episode_type=0",
            "campaigns?episode_type=10",
            "campaigns?episode_type=abc",
            "campaigns?episode_type=1&episode_type=2",
            "campaigns?limit=0",
            "campaigns?limit=201",
            "campaigns?offset=-1",
        ):
            with self.subTest(bad=bad):
                self.get(bad, 400)

    def test_episode_detail_ordering_progress_and_errors(self):
        detail = self.get("episode/1")
        self.assertEqual(set(detail.keys()), {"episode", "areas"})
        self.assertEqual(set(detail["episode"].keys()), {"id", "episode_type", "no", "name"})
        self.assertEqual(detail["episode"]["id"], 1)
        self.assertTrue(detail["areas"])

        # Verify areas ordered by (sort, id) and stages ordered by (no, sort, id).
        area_order = {
            r["id"]: (r["sort"], r["id"])
            for r in self.master._query("SELECT id,sort FROM m_area WHERE m_episode_id=1")
        }
        self.assertEqual([area_order[a["id"]] for a in detail["areas"]],
                         sorted(area_order[a["id"]] for a in detail["areas"]))
        stage_keys_expected = {
            "id", "name", "rank", "proper_level", "act", "exp", "skip_flg",
            "bg_id", "m_story_id", "is_combat", "cleared", "clear_num", "missions_cleared",
        }
        first_story = None
        first_combat = None
        for area in detail["areas"]:
            self.assertEqual(set(area.keys()), {"id", "name", "heading", "description", "bg_id", "stages"})
            stage_order = {
                r["id"]: (r["no"], r["sort"], r["id"])
                for r in self.master._query("SELECT id,no,sort FROM m_stage WHERE m_area_id=?",
                                            area["id"])
            }
            self.assertEqual([stage_order[s["id"]] for s in area["stages"]],
                             sorted(stage_order[s["id"]] for s in area["stages"]))
            for st in area["stages"]:
                self.assertEqual(set(st.keys()), stage_keys_expected)
                self.assertFalse(st["cleared"])
                self.assertEqual(st["clear_num"], 0)
                self.assertEqual(st["missions_cleared"], 0)
                if st["m_story_id"]:
                    self.assertFalse(st["is_combat"])
                    first_story = first_story or st
                elif st["is_combat"] and first_combat is None:
                    first_combat = st
        self.assertIsNotNone(first_story)
        self.assertIsNotNone(first_combat)

        # Upsert clear_stage and stage_mission and confirm reflection.
        with self.save.tx() as (conn, delta):
            self.save.upsert_clear_stage(
                conn, delta, first_combat["id"], first_combat["rank"], clear_flg=1, clear_num=5
            )
            self.save.upsert_stage_mission(
                conn, delta, first_combat["id"], first_combat["rank"],
                clear_flg_1=1, clear_flg_2=0, clear_flg_3=1,
            )
        updated = self.get("episode/1")
        refreshed = next(
            s for a in updated["areas"] for s in a["stages"] if s["id"] == first_combat["id"]
        )
        self.assertTrue(refreshed["cleared"])
        self.assertEqual(refreshed["clear_num"], 5)
        self.assertEqual(refreshed["missions_cleared"], 2)

        # Invalid and unknown IDs.
        for bad in ("episode/", "episode/abc", "episode/0", "episode/-5", "episode/1/extra"):
            with self.subTest(bad=bad):
                self.get(bad, 400)
        self.get("episode/999999", 404)

    def test_gates_all_four_keys_and_usage(self):
        data = self.get("gates")
        self.assertEqual(set(data.keys()), {"gate_keys", "gates"})
        self.assertEqual(data["gate_keys"], 0)
        gates = data["gates"]
        self.assertEqual([g["m_area_id"] for g in gates], [50101, 50102, 50107, 50108])
        for g in gates:
            self.assertEqual(
                set(g.keys()),
                {"id", "m_area_id", "m_item_id", "name", "max_count", "max_use_item",
                 "use_item_num", "use_item_at", "stages"},
            )
            self.assertEqual(g["use_item_num"], 0)
            self.assertEqual(g["use_item_at"], "")
            self.assertTrue(g["stages"])
            self.assertTrue(all(s["is_combat"] for s in g["stages"]))

        target_stage = gates[0]["stages"][0]
        with self.save.tx() as (conn, delta):
            self.save.add_item(conn, delta, 1401, 7)
            self.save._put(
                conn, delta, "t_gate",
                dict(m_area_id=50101, use_item_num=2, use_item_at="2026-12-28 12:00:00"),
                insert=True,
            )
            self.save.upsert_clear_stage(
                conn, delta, target_stage["id"], target_stage["rank"], clear_flg=1, clear_num=3
            )
            self.save.upsert_stage_mission(
                conn, delta, target_stage["id"], target_stage["rank"],
                clear_flg_1=1, clear_flg_2=1, clear_flg_3=1,
            )
        after = self.get("gates")
        self.assertEqual(after["gate_keys"], 7)
        g0 = after["gates"][0]
        self.assertEqual(g0["use_item_num"], 2)
        self.assertEqual(g0["use_item_at"], "2026-12-28 12:00:00")
        s0 = g0["stages"][0]
        self.assertTrue(s0["cleared"])
        self.assertEqual(s0["clear_num"], 3)
        self.assertEqual(s0["missions_cleared"], 3)

    def test_guards_and_read_only(self):
        with self.save.tx() as (conn, _):
            before = conn.total_changes
        for route in ("campaigns", "episode/1", "gates"):
            with self.subTest(route=route):
                self.get(route)
                self.get(route, 405, method="POST")
                self.get(route, 403, headers={"Origin": "http://evil.example"})
        with self.save.tx() as (conn, _):
            self.assertEqual(conn.total_changes, before)


if __name__ == "__main__":
    unittest.main()
