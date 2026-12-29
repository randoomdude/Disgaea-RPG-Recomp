"""Phase 4 town RPCs and read-only client views over real loopback HTTP."""
import http.client
import json
from pathlib import Path
import random
import tempfile
import threading
import unittest
from unittest.mock import patch

from offline_server import battle_engine
from offline_server.assets import AssetBridge
from offline_server.config import ServerConfig
from offline_server.gacha_engine import grant_character
from offline_server.handlers import build_registry, stubs, town
from offline_server.master import MasterData
from offline_server.rpc import AppContext
from offline_server.save import SaveStore, now_str
from offline_server.server import _STATIC, create_server


class TownTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.master = MasterData(Path(__file__).resolve().parent / ".local/database/disgaea.sqlite3")
        cls.addClassCleanup(cls.master.close)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = ServerConfig()
        config.player.act_max = 100
        config.player.start_hl = 100_000
        self.save = SaveStore(root / "save.sqlite3", config)
        self.addCleanup(self.save.close)
        self.ctx = AppContext(config, self.master, self.save, random.Random(42))
        with self.save.tx() as (conn, delta):
            self.save.ensure_seeded(conn, delta, self.master)
            self.cid = grant_character(self.ctx, conn, delta, 1)[0]["id"]
        assets = AssetBridge(asset_root=root / "assets", cache_dir=root / "cache", master=self.master)
        server = create_server(self.ctx, host="127.0.0.1", port=0, assets=assets)
        self.addCleanup(server.server_close)
        self.address = server.server_address
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

    def request(self, path, status=200, method="GET", body=None, headers=None):
        client = http.client.HTTPConnection(*self.address, timeout=15)
        try:
            client.request(method, path, body=body, headers=headers or {})
            response = client.getresponse()
            raw = response.read()
            self.assertEqual(response.status, status, (path, raw[:500]))
            return json.loads(raw)
        finally:
            client.close()

    def get(self, route, status=200, **kwargs):
        return self.request("/client/api/" + route, status, **kwargs)

    def rpc(self, method, *, error=False, **params):
        body = json.dumps(dict(id=1, method=method, params=params))
        reply = self.request("/api/v1", method="POST", body=body)
        if error:
            self.assertEqual(reply.get("api_error", {}).get("status"), 400, reply)
            return reply["error"]
        self.assertNotIn("error", reply)
        return reply["result"]

    def balance(self, mid=101):
        with self.save.tx() as (conn, _):
            return (self.save.get_item(conn, mid) or {}).get("num", 0)

    def set_hl(self, amount):
        spend = self.balance() - amount
        with self.save.tx() as (conn, delta):
            self.save.spend_item(conn, delta, 101, spend)

    def buy(self, kind, num=1):
        base = self.rpc("shop/index")[kind + "s"][0]
        reply = self.rpc("shop/buy", kind=kind, id=base["id"], num=num)
        self.assertEqual(reply["hl_spent"], base["price"] * num)
        self.assertEqual(reply["granted"], reply["after_t_data"][kind + "s"])
        return base, reply["granted"]

    def test_registry_scripts_and_schema(self):
        self.assertNotIn("shop/index", stubs.EMPTY)
        self.assertIs(build_registry()["shop/index"], town.shop_index)
        for script in ("progression_ui.js", "town_ui.js"):
            self.assertEqual(_STATIC[script], "text/javascript; charset=utf-8")
            self.request("/client/" + script, 405, method="POST")
        with self.save.tx() as (conn, _):
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)

    def test_shop_inventory_filters_and_rank(self):
        shop = self.rpc("shop/index")
        self.assertEqual((shop["shop_rank"], shop["hl"]), (1, 100_000))
        self.assertEqual({i["id"]: i["price"] for i in shop["items"]},
                         {301: 5000, 302: 2500, 401: 3000, 2301: 10000, 5501: 50000})
        for kind in ("weapon", "equipment"):
            rows = shop[kind + "s"]
            self.assertTrue(rows and all(r["item_rank"] == 1 and r["price"] > 0 for r in rows))
            mid = next(i for i, r in getattr(self.master, kind + "s").items() if r["item_rank"] == 2)
            self.rpc("shop/buy", kind=kind, id=mid, error=True)
        self.rpc("agenda/pass", m_agenda_id=1)
        rows = self.rpc("shop/index", rank_min=2, rank_max=2, limit=3)["weapons"]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["item_rank"] == 2 for r in rows))
        self.assertEqual(rows, sorted(rows, key=lambda r: r["id"]))
        self.assertIn(rows[0], self.rpc("shop/index", q=rows[0]["name"])["weapons"])
        self.rpc("shop/buy", kind="item", id=101, error=True)
        self.assertEqual(self.balance(), 100_000)

    def test_shop_buy_rarity_and_insufficient_hl(self):
        weapon, weapons = self.buy("weapon", 10)
        equip, equips = self.buy("equipment", 10)
        self.assertEqual([r["rarity_value"] for r in weapons + equips],
                         [43, 17, 14, 6, 63, 5, 53, 1, 13, 32, 40, 12, 60, 57, 14, 37, 0, 95, 27, 17])
        self.rpc("shop/buy", kind="item", id=301, num=2)
        self.assertEqual(self.balance(301), 2)
        self.assertEqual(self.balance(), 90_000 - 10 * (weapon["price"] + equip["price"]))
        self.set_hl(20)
        msg = self.rpc("shop/buy", kind="weapon", id=weapon["id"], error=True)
        self.assertEqual(msg, "Insufficient HL")
        self.assertEqual(self.balance(), 20)
        with self.save.tx() as (conn, _):
            self.assertEqual(self.save.get_weapons(conn), weapons)

    def test_sell_batch_guards_and_payment(self):
        for kind, places in (("weapon", (1, 3)), ("equipment", (2, 4))):
            base, rows = self.buy(kind, 2)
            ids = [r["id"] for r in rows]
            funds = self.balance()
            update = getattr(self.save, "update_" + kind)
            for field in ("lock_flg", "set_chara_id", "del_flg"):
                with self.save.tx() as (conn, delta):
                    update(conn, delta, ids[1], **{field: 1})
                self.rpc("shop/sell_gear", kind=kind, ids=ids, error=True)
                with self.save.tx() as (conn, delta):
                    update(conn, delta, ids[1], **{field: 0})
            for place in places:
                with self.save.tx() as (conn, delta):
                    gem = self.save.insert_innocent(conn, delta, dict(place=place, place_id=ids[1]))
                msg = self.rpc("shop/sell_gear", kind=kind, ids=ids, error=True)
                self.assertEqual(msg, "Remove socketed innocents first")
                with self.save.tx() as (conn, delta):
                    self.save.delete_row(conn, delta, "t_innocent", gem["id"])
            self.assertEqual(self.balance(), funds)
            result = self.rpc("shop/sell_gear", kind=kind, ids=ids)
            self.assertEqual(result["deleted_ids"], ids)
            self.assertEqual(result["hl_gained"], 2 * max(100, base["price"] // 2))
            self.assertEqual(self.balance(), funds + result["hl_gained"])
            with self.save.tx() as (conn, _):
                self.assertEqual(getattr(self.save, "get_" + kind + "s")(conn), [])

    def test_level_up_clamp_scaling_and_rollback(self):
        for kind in ("weapon", "equipment"):
            base, rows = self.buy(kind)
            iid = rows[0]["id"]
            with self.save.tx() as (conn, delta):
                getattr(self.save, "update_" + kind)(conn, delta, iid,
                                                    reinforce_hp=7, reinforce_def=8, reinforce_res=9)
            reply = self.rpc("equipment/level_up", kind=kind, id=iid, steps=100)
            gear = reply["after_gear"]
            self.assertEqual(gear["lv"], rows[0]["lv_max"])
            self.assertEqual(gear["stage"], 1 + reply["steps"])
            self.assertEqual(reply["hl_spent"], 200 * base["item_rank"] * (gear["lv"] - 1))
            for stat in ("hp", "atk", "def", "inte", "res", "spd"):
                self.assertEqual(gear[stat], base[stat + "_min"] + base[stat + "_per_stage"] * (gear["lv"] - 1))
            self.assertEqual([gear["reinforce_" + k] for k in ("hp", "def", "res")], [7, 8, 9])
            self.rpc("equipment/level_up", kind=kind, id=iid, error=True)
        row = self.buy("weapon")[1][0]
        self.set_hl(50)
        self.assertEqual(self.rpc("equipment/level_up", kind="weapon", id=row["id"], error=True),
                         "Insufficient HL")
        with self.save.tx() as (conn, _):
            self.assertEqual(self.save.get_weapon(conn, row["id"]), row)
        self.assertEqual(self.balance(), 50)

    def test_item_ap_and_mana(self):
        for mid in (301, 302, 2301):
            self.rpc("shop/buy", kind="item", id=mid, num=2)
        self.assertEqual(self.rpc("item/use", m_item_id=302)["after_t_status"]["act"], 150)
        self.assertEqual(self.rpc("item/use", m_item_id=301)["after_t_status"]["act"], 200)
        self.rpc("item/use", m_item_id=301, num=2, error=True)
        self.rpc("item/use", m_item_id=401, error=True)
        self.rpc("item/use", m_item_id=2301, error=True)
        self.rpc("item/use", m_item_id=2301, t_character_id=99999, error=True)
        self.assertEqual(self.balance(2301), 2)
        result = self.rpc("item/use", m_item_id=2301, num=2, t_character_id=self.cid)
        self.assertEqual(result["after_t_data"]["character"]["mana"], 1000)
        self.assertEqual(self.balance(2301), 0)

    def test_invalid_numbers_and_flags(self):
        for bad in (True, False, 0, -1, 2**63, 1.0, "1", None, []):
            self.rpc("shop/buy", kind="item", id=301, num=bad, error=True)
            self.rpc("agenda/pass", m_agenda_id=bad, error=True)
            self.rpc("shop/sell_gear", kind="weapon", ids=[bad], error=True)
        for ids in ([], [1, 1], list(range(1, 202))):
            self.rpc("shop/sell_gear", kind="weapon", ids=ids, error=True)
        self.rpc("shop/index", limit=501, error=True)
        self.rpc("shop/index", rank_min=True, error=True)
        self.rpc("shop/buy", kind="weapon", id=10001, num=11, error=True)
        self.rpc("shop/buy", kind="item", id=301, num=51, error=True)
        self.rpc("hospital/claim", claim_all=1, error=True)
        self.rpc("hospital/claim", claim_all=True, m_hospital_id=1001, error=True)
        self.rpc("agenda/pass", m_agenda_id=1, bribe=1, error=True)
        self.assertEqual(self.balance(), 100_000)

    def test_hospital_claim_single_all_and_dedup(self):
        rows = self.rpc("hospital/index")["milestones"]
        self.assertEqual(len(rows), 69)
        self.assertFalse(any(r["eligible"] for r in rows))
        self.rpc("hospital/claim", m_hospital_id=1001, error=True)
        self.rpc("hospital/claim", m_hospital_id=1, error=True)
        with self.save.tx() as (conn, delta):
            self.save.update_record(conn, delta, damage_taken_total=10**13,
                                    killed_character_total=5000, defeat_total=1000)
        one = self.rpc("hospital/claim", m_hospital_id=1001)
        self.assertEqual(one["claimed_ids"], [1001])
        self.assertEqual(self.balance(201), 25)
        self.rpc("hospital/claim", m_hospital_id=1001, error=True)
        rest = self.rpc("hospital/claim", claim_all=True)
        self.assertEqual(len(rest["rewards"]), 68)
        self.assertEqual(len(rest["after_t_data"]["equipments"]), 7)
        self.assertNotIn(1001, rest["claimed_ids"])
        self.assertTrue(all(r["claimed"] and not r["eligible"]
                            for r in self.rpc("hospital/index")["milestones"]))
        self.assertEqual(self.rpc("hospital/claim", claim_all=True)["claimed_ids"], [])
        with self.save.tx() as (conn, _):
            row = conn.execute("SELECT status,now_num FROM t_mission WHERE id=800001001").fetchone()
            self.assertEqual(tuple(row), (1, 10**13))

    def test_claim_batch_rolls_back_after_partial_grant(self):
        with self.save.tx() as (conn, delta):
            self.save.update_record(conn, delta, damage_taken_total=5000)
        grant = battle_engine.grant_present_reward

        def fail_second(*args, **kwargs):
            result = grant(*args, **kwargs)
            if result["rows"][0]["num"] > 25:
                raise ValueError("Second grant failed")
            return result

        with patch.object(battle_engine, "grant_present_reward", fail_second):
            self.rpc("hospital/claim", claim_all=True, error=True)
        self.assertEqual(self.balance(201), 0)
        self.assertEqual(self.rpc("hospital/claim", claim_all=True)["claimed_ids"], [1001, 1002])

    def test_hospital_heal_paid_free_and_overflow(self):
        for act, expected in ((140, 0), (50, 100), (100, 0), (0, 0)):
            if act == 0:
                self.set_hl(99)
            funds = self.balance()
            with self.save.tx() as (conn, delta):
                self.save.update_status(conn, delta, act=act)
            result = self.rpc("hospital/heal_ap")
            self.assertEqual(result["hl_spent"], expected)
            self.assertEqual(result["after_t_status"]["act"], max(100, act))
            self.assertEqual(self.balance(), funds - expected)
            if act < 100:
                self.assertTrue(self.rpc("hospital/index")["record"]["last_healed_at"])

    def test_bills_prerequisite_ap_and_gift(self):
        def bills():
            return {b["id"]: b for b in self.rpc("agenda/index")["bills"]}

        initial = bills()
        self.assertEqual({b["agenda_type"] for b in initial.values()}, {2, 4, 5, 7, 8, 11})
        self.assertFalse(initial[2]["available"])
        self.rpc("agenda/pass", m_agenda_id=2, error=True)
        self.rpc("agenda/pass", m_agenda_id=28, error=True)
        result = self.rpc("agenda/pass", m_agenda_id=1)
        self.assertEqual(result["after_t_status"]["shop_rank"], 2)
        self.assertTrue(bills()[2]["available"])
        self.assertTrue(bills()[1]["passed"])
        status = self.rpc("agenda/pass", m_agenda_id=36)["after_t_status"]
        self.assertEqual((status["act"], status["act_max"]), (110, 110))
        self.rpc("agenda/pass", m_agenda_id=56)
        for aid in (1, 36, 56):
            self.rpc("agenda/pass", m_agenda_id=aid, error=True)
        self.assertEqual(self.balance(403), 10)
        with self.save.tx() as (conn, _):
            row = conn.execute("SELECT status,now_num FROM t_mission WHERE id=900000056").fetchone()
            self.assertEqual(tuple(row), (1, 1))

    def test_bribes_and_customization(self):
        self.rpc("shop/buy", kind="item", id=401)
        for aid, key, mid, funds in ((20, "backgrounds", 3, 97000), (24, "bgms", 103, 92000)):
            result = self.rpc("agenda/pass", m_agenda_id=aid, bribe=True)
            self.assertTrue(result["passed"])
            self.assertEqual(result["rate"], 100)
            self.assertEqual(self.balance(), funds)
            self.assertEqual(self.balance(401), 0)
            self.assertEqual(result["after_t_data"]["t_home_customizes"][0]["new_flg"], 1)
            choices = self.get("town/customize")[key]
            self.assertTrue(next(r["unlocked"] for r in choices if r["id"] == mid))
            self.rpc("agenda/pass", m_agenda_id=aid, bribe=True, error=True)
        self.rpc("agenda/recharge")
        self.set_hl(4999)
        self.rpc("agenda/pass", m_agenda_id=21, bribe=True, error=True)
        self.assertEqual(self.rpc("agenda/index")["agenda_point"], 100)
        self.assertEqual(self.balance(), 4999)
        # Reject locked or wrong-type customization IDs; allow 0, default, and unlocked IDs.
        self.rpc("player/update_home_customize", home_bg_image_id=2, error=True)
        self.rpc("player/update_home_customize", home_bg_image_id=103, error=True)
        self.rpc("player/update_home_customize", home_bg_music_id=3, error=True)
        self.rpc("player/update_home_customize", home_bg_image_id=3, home_bg_music_id=103)
        self.rpc("player/update_home_customize", home_bg_image_id=0, home_bg_music_id=101)
        # Already-unlocked customization bill (via present/direct row) rejects without spending points.
        with self.save.tx() as (conn, delta):
            self.save.upsert_home_customize(conn, delta, dict(m_home_customize_id=2, new_flg=1))
            self.save.update_status(conn, delta, agenda_point=100)
        self.rpc("agenda/pass", m_agenda_id=21, error=True)
        self.assertEqual(self.rpc("agenda/index")["agenda_point"], 100)

    def test_boosts_and_deterministic_vote(self):
        def vote(seed):
            self.ctx.rng.seed(seed)
            reply = self.rpc("agenda/pass", m_agenda_id=89)
            votes = reply["votes"]
            self.assertEqual(len(votes), 5)
            self.assertTrue(all(v["name"] and v["vote"] in ("aye", "nay") for v in votes))
            self.assertEqual(sum(v["vote"] == "aye" for v in votes) >= 3, reply["passed"])
            self.assertEqual(reply["passed"], random.Random(seed).randrange(100) < reply["rate"])
            return votes

        self.assertEqual(vote(42), vote(42))
        self.assertEqual(self.rpc("agenda/index")["active_boosts"], [])
        self.assertEqual(vote(1), vote(1))
        boosts = self.rpc("agenda/index")["active_boosts"]
        self.assertEqual(sorted(b["m_boost_type"] for b in boosts), [7, 8, 9])
        self.assertTrue(all(b["m_boost_id"] == 89 and b["effect_value"] == 200
                            and b["close_at"] > now_str() for b in boosts))
        with self.save.tx() as (conn, delta):
            self.save._put(conn, delta, "t_boost", dict(id=boosts[0]["id"], close_at=now_str()))
        self.assertEqual(len(self.rpc("agenda/index")["active_boosts"]), 2)

    def test_recharge_and_authentic_point_costs(self):
        self.assertEqual(self.rpc("agenda/recharge")["hl_spent"], 0)
        self.ctx.config.gacha.mode = "authentic"
        hl_before = self.balance()
        self.assertEqual(self.rpc("agenda/recharge")["hl_spent"], 0)
        self.assertEqual(self.balance(), hl_before)
        self.rpc("agenda/pass", m_agenda_id=1)
        self.assertEqual(self.rpc("agenda/index")["agenda_point"], 80)
        self.rpc("agenda/pass", m_agenda_id=20, error=True)
        result = self.rpc("agenda/recharge")
        self.assertEqual(result["hl_spent"], 1000)
        self.assertEqual(result["after_t_status"]["agenda_point"], 100)
        self.assertEqual(self.balance(), 99000)
        self.rpc("agenda/pass", m_agenda_id=20, bribe=True)
        self.set_hl(0)
        self.rpc("agenda/recharge", error=True)
        self.assertEqual(self.rpc("agenda/index")["agenda_point"], 0)

    def test_character_stories_and_talks(self):
        stories = self.get("character_stories")
        self.assertEqual(len(stories["stories"]), 135)
        first = stories["stories"][0]
        self.assertEqual(first["character_name"], self.master.characters[1]["name"])
        self.assertEqual((first["owned"], first["read"], first["max_lv"]), (True, False, 1))
        self.assertEqual(self.get("character_stories?m_character_id=1&limit=1&offset=1")["stories"],
                         stories["stories"][1:2])
        self.assertEqual(self.get("character_stories?q=missing")["total"], 0)
        story = self.get("character_story/1")
        self.assertEqual(story["reward"], first["reward"])
        self.assertEqual(story["m_character_story_id"], 1)
        self.assertEqual([t["no"] for t in story["talks"]], list(range(1, 7)))
        talk = story["talks"][0]
        self.assertEqual(talk["chara1"], dict(name=first["character_name"], img_base=1, disabled=False))
        self.assertEqual((talk["talk_chara_no"], talk["chara2"], talk["chara3"]), (1, None, None))
        self.assertEqual((talk["voice_name"], talk["voice_character_id"], talk["se"]), ("", 0, ""))
        self.rpc("player/update_character_story", m_character_story_id=1)
        self.assertTrue(self.get("character_stories")["stories"][0]["read"])

    def test_memories_and_home_profile(self):
        memories = self.get("memories")["memories"]
        self.assertEqual(len(memories), 172)
        self.assertTrue(all(m["t_memory_id"] is None for m in memories))
        self.assertEqual(self.get("memories?offset=3&limit=1")["memories"], memories[3:4])
        self.assertEqual(self.get("memories?q=missing")["total"], 0)
        memory = next(m for m in memories if m["stories"])
        mid = memory["id"]
        self.assertEqual(memory["stories"], self.master.memory_stories[mid])
        read = [memory["stories"][0]["m_story_id"]]
        with self.save.tx() as (conn, delta):
            saved = self.save.upsert_memory(conn, delta, mid, piece_num=7, read_m_story_ids=read)
            self.save.update_profile(conn, delta, home_bg_image_id=1, home_bg_music_id=101)
        owned = next(m for m in self.get("memories")["memories"] if m["id"] == mid)
        self.assertEqual((owned["piece_num"], owned["t_memory_id"], owned["read_m_story_ids"]),
                         (7, saved["id"], read))
        home = self.get("town/customize")
        self.assertEqual((home["home_bg_image_id"], home["home_bg_music_id"]), (1, 101))
        for key, kind in (("backgrounds", 1), ("bgms", 2)):
            self.assertTrue(home[key])
            for row in home[key]:
                self.assertEqual(row["custom_type"], kind)
                self.assertEqual(row["unlocked"], row["default_flg"] == 1)

    def test_codex_counts_filters_and_collections(self):
        self.assertEqual(self.get("codex")["kind"], "characters")
        weapon = self.buy("weapon", 2)[0]
        equip = self.buy("equipment")[0]
        for kind, mid in (("characters", 1), ("weapons", weapon["id"]), ("equipments", equip["id"])):
            result = self.get(f"codex?kind={kind}&owned_only=1&q={mid}")
            self.assertEqual(result["counts"][kind], dict(owned=1, total=len(getattr(self.master, kind))))
            self.assertEqual(result["total"], 1)
            self.assertEqual(result["entries"][0]["id"], mid)
            self.assertTrue(result["entries"][0]["owned"])
        self.assertEqual(self.get("codex?limit=1&offset=1")["entries"], self.get("codex")["entries"][1:2])

    def test_progression_joins_cap_and_deleted(self):
        path = f"progression/{self.cid}"
        result = self.get(path)
        self.assertEqual(result["character"]["id"], self.cid)
        self.assertEqual(result["lv_cap"], 9999)
        self.assertEqual(result["base_rare"], self.master.characters[1]["base_rare"])
        self.assertEqual([r["mana_rank"] for r in result["mana_ranks"]], list(range(1, 31)))
        self.assertEqual([r["rank"] for r in result["wm_ranks"]], list(range(1, 51)))
        self.assertTrue(all(r["character_type"] == result["character_type"] for r in result["wm_ranks"]))
        self.assertEqual(len(result["evilities"]), 4)
        self.assertTrue(result["evilities"][0]["unlocked"])
        self.assertEqual(result["retrofits"][0]["evility_name"], result["evilities"][1]["name"])
        self.assertTrue(result["retrofits"][2]["command_name"])
        self.assertTrue(all(not r["unlocked"] and r["label"] for r in result["retrofits"]))
        self.assertTrue(result["learned_commands"][0]["name"])
        self.assertTrue({"icon_type", "attr", "max_lv", "sp_min", "description"}
                        <= result["learned_commands"][0].keys())
        self.ctx.config.gacha.mode = "authentic"
        with self.save.tx() as (conn, delta):
            self.save.update_character(conn, delta, self.cid, rebirth_num=2,
                                       m_character_retrofit_ids=[101], unlock_m_leader_skill_sub_1=1)
        updated = self.get(path)
        self.assertEqual(updated["lv_cap"], 300)
        self.assertTrue(updated["retrofits"][0]["unlocked"])
        self.assertTrue(updated["evilities"][1]["unlocked"])
        with self.save.tx() as (conn, delta):
            self.save.update_character(conn, delta, self.cid, del_flg=1)
        self.get(path, 404)

    def test_read_only_routes_and_guards(self):
        with self.save.tx() as (conn, _):
            before = conn.total_changes
        for route in ("character_stories", "character_story/1", "memories", "town/customize",
                      "codex", f"progression/{self.cid}"):
            with self.subTest(route=route):
                self.get(route)
                self.get(route, 405, method="POST")
                self.get(route, 403, headers={"Origin": "https://example.org"})
        for route in ("character_story/abc", "character_story/-1", "progression/0", "progression/true",
                      f"progression/{2**63}", "codex?kind=items", "memories?limit=0", "codex?offset=-1",
                      "character_stories?limit=201", "character_stories?m_character_id=abc"):
            self.get(route, 400)
        for route in ("character_story/999999", "progression/999999", "town/unknown"):
            self.get(route, 404)
        with self.save.tx() as (conn, _):
            self.assertEqual(conn.total_changes, before)


if __name__ == "__main__":
    unittest.main()
