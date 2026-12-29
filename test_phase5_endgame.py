"""Phase 5 endgame RPCs against the read-only master and disposable version-1 saves."""
import json
from pathlib import Path
import random
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from offline_server import battle_engine
from offline_server.battle_payload import build_battle_payload, fnv1a32
from offline_server.client_api import handle_client_api
from offline_server.config import ServerConfig
from offline_server.gacha_engine import grant_character
from offline_server.handlers import dispatch
from offline_server.master import MasterData
from offline_server.progression import STATS
from offline_server.rpc import ApiError, AppContext
from offline_server.save import SaveStore

ROOT = Path(__file__).resolve().parent


class EndgameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.master = MasterData(ROOT / ".local/database/disgaea.sqlite3")
        cls.addClassCleanup(cls.master.close)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = ServerConfig()
        self.save = SaveStore(Path(tmp.name) / "save.sqlite3", cfg)
        self.addCleanup(self.save.close)
        self.ctx = AppContext(cfg, self.master, self.save, random.Random(42))
        with self.save.tx() as (conn, delta):
            self.save.ensure_seeded(conn, delta, self.master)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            self.cid = grant_character(self.ctx, conn, delta, 1)[0]["id"]
            self.save.upsert_deck(conn, delta, 1, positions=[self.cid])

    def call(self, method, **params):
        return dispatch(self.ctx, method, params)

    def reject(self, method, message=None, **params):
        with self.assertRaises(ApiError) as error:
            self.call(method, **params)
        self.assertEqual(error.exception.status, 400)
        if message:
            self.assertEqual(error.exception.message, message)

    def gear(self, kind="weapon", floor=1, rank=1, rarity=70):
        weapon = kind == "weapon"
        grant = battle_engine.grant_weapon if weapon else battle_engine.grant_equipment
        update = self.save.update_weapon if weapon else self.save.update_equipment
        table = self.master.weapons if weapon else self.master.equipments
        mid = next(mid for mid, base in table.items() if base["item_rank"] == rank)
        with self.save.tx() as (conn, delta):
            row = grant(self.ctx, conn, delta, mid, rarity_value=rarity, lv=floor)
            return update(conn, delta, row["id"], stage=floor,
                          reinforce_hp=11, reinforce_def=12, reinforce_res=13)

    def start_item(self, row):
        kind = "weapon" if "m_weapon_id" in row else "equipment"
        return self.call("item_world/start", kind=kind, id=row["id"], t_character_ids=[self.cid])

    def payload(self, start):
        sid = start["battle_session_id"]
        status, _, data = handle_client_api(self.ctx, None, "GET", "/client/api/battle/payload",
                                            {"session": [str(sid)]})
        self.assertEqual(status, 200)
        obj = json.loads(data)
        with self.save.tx() as (conn, _):
            self.assertEqual(obj, build_battle_payload(self.ctx, conn))
            session = self.save.get_active_battle_session(conn)
            self.assertEqual((session["act_spent"], session["rank"]), (0, 1))
        self.assertEqual(obj["rules_version"], "p3.5")
        self.assertEqual(obj["missions"], [])
        self.assertEqual(obj["session"]["seed"], fnv1a32(f"{sid}|{start['created_at']}"))
        self.assertEqual(obj["stage"]["id"], start["m_stage_id"])
        self.assertEqual(obj["party"][0]["t_character_id"], self.cid)
        self.assertTrue(obj["crit"])
        for wave in obj["waves"]:
            for slot in wave["enemies"]:
                enemy = obj["enemies"][str(slot["m_enemy_id"])]
                self.assertEqual(enemy["m_enemy_id"], slot["m_enemy_id"])
                self.assertIn(enemy["m_character_id"], self.master.characters)
                self.assertIn(enemy["enemy_type"], (1, 2))
                self.assertEqual(enemy["timeline_position"], -1)
                for key in ("attr", "resist"):
                    self.assertEqual(len(enemy[key]), 4)
                    self.assertTrue(all(type(val) is int for val in enemy[key]))
                for key in STATS:
                    self.assertIs(type(enemy[key]), int)
                    self.assertGreater(enemy[key], 0)
                self.assertEqual(len(enemy["commands"]), 4)
                self.assertTrue(any(enemy["commands"]))
                for cmd in filter(None, enemy["commands"]):
                    self.assertIn(str(cmd[0]), obj["commands"])
        return obj

    def auto_win(self, start):
        script = """
            const sim = require('./client/battle_sim.js');
            const effects = require('./client/battle_effects.js');
            effects.install(sim);
            require('./client/battle_ai.js').install(sim);
            const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
            for (const enemy of Object.values(input.enemies)) {
                if (!enemy.commands.some(c => c && effects.isExecutableCommand(input.commands[c[0]])))
                    throw Error('No executable command');
            }
            const battle = sim.create(input);
            for (let i = 0; !battle.state.result && i < 1000; ++i) battle.act(battle.autoAction());
            process.stdout.write(JSON.stringify(battle.endParams()));
        """
        proc = subprocess.run(["node", "-e", script], cwd=ROOT, timeout=30, capture_output=True,
                              input=json.dumps(self.payload(start)).encode())
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))
        params = json.loads(proc.stdout)
        self.assertEqual(params["result"], 2)
        return self.call("battle/end", **params)

    def strengthen_party(self):
        # Force deterministic victories independent of crit/AI rolls, leaving enemies untouched.
        with self.save.tx() as (conn, delta):
            self.save.update_character(conn, delta, self.cid, spd=100,
                                       **{key: 10**7 for key in STATS if key != "spd"})

    def test_tower_auto_win_and_replay(self):
        self.strengthen_party()
        index = self.call("tower/index")
        self.assertEqual((index["current_floor"], index["max_floor"]), (0, 140))
        self.assertEqual([f["no"] for f in index["floors"]], list(range(1, 141)))
        self.assertTrue(all(f["enemies"] and not f["cleared"] for f in index["floors"]))
        floor = index["floors"][0]
        start = self.call("tower/start", floor_no=1, t_deck_no=1)
        self.assertEqual(start["floor"], floor)
        self.assertEqual(start["battle_type"], 2)
        self.assertEqual(len(start["wave_enemy_group"]), 1)
        self.assertEqual([r["id"] for r in start["m_enemies"]], list(range(10011, 10016)))
        win = self.auto_win(start)
        self.assertTrue(win["first_clear"])
        self.assertEqual(win["tower_floor_cleared"], 1)
        self.assertEqual(win["after_t_record"]["current_m_tower_no"], 1)
        self.assertEqual(win["after_t_record"]["kill_enemy_total"], 5)
        self.assertEqual(win["player_exp"], 8500)
        self.assertEqual(win["drop_result"]["hl"], 21250)
        self.assertEqual(len(win["drop_result"]["drop_list"]), 1)
        self.reject("battle/end", result=2)
        self.call("tower/start", floor_no=1, t_character_ids=[self.cid])
        replay = self.call("battle/end", result=2)
        self.assertFalse(replay["first_clear"])
        self.assertEqual(replay["drop_result"]["rewards"], [])
        self.assertTrue(self.call("tower/index")["floors"][0]["cleared"])
        with self.save.tx() as (conn, _):
            self.assertEqual(self.save.get_item(conn, 201)["num"], 250)
            self.assertEqual(conn.execute("SELECT status FROM t_mission WHERE id=700000001").fetchone()[0], 1)
            self.assertFalse(self.save.get_clear_stages(conn))

    def test_tower_unlock_highest_floor_and_labeled_levels(self):
        self.ctx.config.gacha.mode = "authentic"
        self.assertFalse(self.call("tower/index")["floors"][1]["unlocked"])
        self.reject("tower/start", floor_no=2, t_deck_no=1)
        self.call("tower/start", floor_no=1, t_deck_no=1)
        self.call("battle/end", result=2)
        self.assertTrue(self.call("tower/index")["floors"][1]["unlocked"])
        self.ctx.config.gacha.mode = "unlimited"
        self.call("tower/start", floor_no=140, t_deck_no=1)
        self.assertEqual(self.call("battle/end", result=2)["player_exp"], 99990)
        self.call("tower/start", floor_no=2, t_deck_no=1)
        with patch.object(battle_engine, "grant_present_reward", return_value={"granted": False}):
            self.assertTrue(self.call("battle/end", result=2)["first_clear"])
        index = self.call("tower/index")
        self.assertEqual(index["current_floor"], 140)
        self.assertFalse(index["floors"][2]["cleared"])
        self.assertTrue(index["floors"][-1]["cleared"])

    def test_validation_and_loss(self):
        row = self.gear()
        for value in (True, False, -1, 2**65, 1.0, "1", None):
            self.reject("tower/start", floor_no=value, t_deck_no=1)
            self.reject("tower/start", floor_no=1, t_deck_no=value)
            self.reject("item_world/start", kind="weapon", id=value, t_deck_no=1)
            self.reject("gate/unlock", m_area_id=value)
        self.reject("tower/start", floor_no=141, t_deck_no=1)
        self.reject("tower/start", floor_no=1, t_deck_no=2)
        self.reject("item_world/start", kind="armor", id=row["id"], t_deck_no=1)
        for ids in ([], [True], [99], [self.cid] * 2):
            self.reject("item_world/start", kind="weapon", id=row["id"], t_character_ids=ids)
        for kind in (2, 3):
            self.reject("battle/start", battle_type=kind, m_stage_id=100101, t_deck_no=1)
        start = self.call("tower/start", floor_no=1, t_deck_no=1)
        self.reject("item_world/start", kind="weapon", id=row["id"], t_deck_no=1)
        self.reject("tower/start", floor_no=1, t_deck_no=1)
        self.reject("battle/end", result=True)
        self.reject("battle/end", result=2, m_stage_id=2)
        self.reject("battle/end", result=2, battle_session_id=start["battle_session_id"] + 1)
        self.reject("battle/end", result=2, battle_session_id=True)
        loss = self.call("battle/end", result=1, common_battle_result=dict(
            record_delta=dict(kos=10, damage_taken=10**15, tower_attacks=True)))
        record = loss["after_t_record"]
        self.assertEqual((record["defeat_total"], record["killed_character_total"]), (1, 5))
        self.assertEqual((record["damage_taken_total"], record["tower_attack_total"]), (10**12, 0))
        self.assertEqual((loss["player_exp"], loss["drop_result"]["hl"]), (0, 0))
        self.assertEqual(self.call("tower/index")["current_floor"], 0)
        self.start_item(row)
        loss = self.call("battle/end", result=1, common_battle_result=dict(record_delta=dict(damage_max=55)))
        self.assertEqual(loss["after_t_record"]["defeat_total"], 2)
        self.assertEqual(loss["after_t_record"]["damage_max"], 55)
        with self.save.tx() as (conn, _):
            self.assertEqual(self.save.get_weapon(conn, row["id"]), row)
            self.assertFalse(self.save.get_clear_stages(conn))

    def test_item_world_auto_win_and_growth(self):
        self.strengthen_party()
        row = self.gear()
        self.assertEqual(row["del_flg"], [])
        index = self.call("item_world/index")
        item = index["weapons"][0]
        self.assertEqual((item["next_floor"], item["boss_label"]), (1, ""))
        self.assertEqual(item["stats"], {s: row[s] for s in STATS})
        start = self.start_item(row)
        self.assertEqual((start["battle_type"], start["m_stage_id"]), (3, 1))
        self.assertEqual(start["item_world"]["enemy_lv"], 3)
        self.assertEqual([len(w["positions"]) for w in start["wave_enemy_group"]], [3, 3, 3])
        self.assertFalse(start["item_world"]["innocent_id"])
        win = self.auto_win(start)
        self.assertEqual(win["after_t_record"]["kill_enemy_total"], 9)
        result = win["item_world_result"]
        self.assertIsNone(result["chest_gear"])
        self.assertIsNone(result["subdued_innocent"])
        self.assertEqual(result["next_floor"], 2)
        gear = result["gear"]
        self.assertEqual((gear["lv"], gear["stage"]), (2, 2))
        base = self.master.weapons[row["m_weapon_id"]]
        for stat in STATS:
            self.assertEqual(gear[stat], base[stat + "_min"] + base[stat + "_per_stage"])
        for key in ("reinforce_hp", "reinforce_def", "reinforce_res"):
            self.assertEqual(gear[key], row[key])
        self.assertEqual(self.start_item(gear)["m_stage_id"], 2)

    def test_innocent_and_equipment(self):
        row = self.gear("equipment", floor=5)
        self.assertEqual(self.call("item_world/index")["equipments"][0]["next_floor"], 5)
        start = self.start_item(row)
        obj = self.payload(start)
        resident, = [e for e in obj["enemies"].values() if "m_innocent_id" in e]
        self.assertIn(resident["m_enemy_id"], start["wave_enemy_group"][1]["m_enemy_ids"])
        self.assertEqual(resident["name"], "Resident Innocent")
        self.assertIn(resident["m_innocent_id"], self.master.innocents)
        win = self.call("battle/end", result=2)
        result = win["item_world_result"]
        innocent = result["subdued_innocent"]
        self.assertEqual(innocent["m_innocent_id"], resident["m_innocent_id"])
        self.assertEqual(innocent["effect_rank"], start["item_world"]["innocent_rank"])
        self.assertIn(innocent["effect_rank"], (1, 2, 3))
        self.assertTrue(innocent["effect_values"])
        self.assertIn(innocent, win["after_t_data"]["innocents"])
        self.assertEqual(result["gear"]["lv"], 6)
        self.assertEqual(result["next_floor"], 6)
        self.assertIsNone(result["chest_gear"])

    def test_boss_floors_chests_and_completion(self):
        for no, boss, name, bonus, rank, rarity in (
            (10, 3, "Item General", 15, 1, 0),
            (30, 4, "Item King", 35, 8, 0),
            (100, 5, "Item God", 80, 36, 70),
            (100, 5, "Item God", 80, 40, 70),
        ):
            with self.subTest(no=no, rank=rank):
                row = self.gear(floor=no, rank=rank, rarity=rarity)
                info = self.call("item_world/index")["weapons"][-1]
                self.assertEqual((info["next_boss_type"], info["boss_label"]), (boss, name))
                start = self.start_item(row)
                self.assertEqual(start["item_world"]["enemy_lv"], (rank - 1) * 15 + no * 3 + bonus)
                obj = self.payload(start)
                self.assertTrue(obj["stage"]["boss_bgm"])
                leader, = [e for e in obj["enemies"].values() if e["enemy_type"] == 2]
                self.assertEqual(leader["name"], name)
                self.assertIn(leader["m_enemy_id"], start["wave_enemy_group"][2]["m_enemy_ids"])
                win = self.call("battle/end", result=2)
                result = win["item_world_result"]
                self.assertEqual(result["boss_type"], boss)
                self.assertTrue(result["subdued_innocent"])
                chest = result["chest_gear"]
                kind = chest["kind"]
                table = self.master.weapons if kind == "weapon" else self.master.equipments
                self.assertEqual(table[chest[f"m_{kind}_id"]]["item_rank"], min(40, rank + (2 if boss == 5 else 1)))
                self.assertGreaterEqual(chest["rarity_value"], {3: 0, 4: 40, 5: 70}[boss])
                self.assertEqual(win["drop_result"]["drop_" + kind][0]["id"], chest["id"])
                self.assertEqual(result["gear"]["all_clear_flg"], int(no == row["lv_max"]))
                if no == row["lv_max"]:
                    self.assertTrue(result["all_clear"])
                    self.assertIsNone(result["next_floor"])
                    self.assertEqual(result["gear"]["lv"], no)
                    self.reject("item_world/start", "Item World already cleared",
                                kind="weapon", id=row["id"], t_deck_no=1)

    def test_deleted_gear_and_atomic_failure(self):
        row = self.gear(floor=10)
        self.start_item(row)
        with self.save.tx() as (conn, delta):
            self.save.update_weapon(conn, delta, row["id"], del_flg=[1])
        self.assertFalse(self.call("item_world/index")["weapons"])
        self.reject("battle/end", result=2)
        with self.save.tx() as (conn, delta):
            self.save.update_weapon(conn, delta, row["id"], del_flg=0)
        with patch.object(battle_engine, "_give_exp", side_effect=ValueError("rollback")):
            self.reject("battle/end", "rollback", result=2)
        with self.save.tx() as (conn, _):
            self.assertTrue(self.save.get_active_battle_session(conn))
            self.assertEqual(len(self.save.get_weapons(conn)), 1)
            self.assertFalse(self.save.get_equipments(conn))
            self.assertEqual(self.save.get_weapon(conn, row["id"])["stage"], 10)
            self.assertFalse(self.save.get_innocents(conn))
        self.assertTrue(self.call("battle/end", result=2)["item_world_result"]["chest_gear"])

    def test_boosts_and_party_exp(self):
        self.ctx.config.battle.exp_multiplier = 1.5
        with self.save.tx() as (conn, delta):
            for kind, value in ((1, 200), (2, 150)):
                self.save._put(conn, delta, "t_boost", dict(m_boost_type=kind, effect_value=value,
                                                            close_at="2999-01-01 00:00:00"))
        self.call("tower/start", floor_no=1, t_deck_no=1)
        win = self.call("battle/end", result=2, common_battle_result=dict(record_delta=dict(kos=2)))
        self.assertEqual(win["after_t_record"]["killed_character_total"], 2)
        self.assertEqual(win["player_exp"], 25500)
        self.assertEqual(win["drop_result"]["hl"], 31875)
        self.assertEqual(win["after_t_characters"][0]["exp_total"], 25500)
        self.start_item(self.gear())
        win = self.call("battle/end", result=2)
        self.assertEqual(win["player_exp"], 90)
        self.assertEqual(win["drop_result"]["hl"], 750)
        self.assertEqual(win["after_t_characters"][0]["exp_total"], 25590)

    def test_gate_spend_and_limit(self):
        self.ctx.config.gacha.mode = "authentic"
        self.reject("gate/unlock", m_area_id=50101)
        with self.save.tx() as (conn, delta):
            self.assertEqual(conn.execute("SELECT count(*) FROM t_gate").fetchone()[0], 0)
            self.save.add_item(conn, delta, 1401, 11)
        self.reject("gate/unlock", m_area_id=50103)
        for n in range(1, 11):
            result = self.call("gate/unlock", m_area_id=50101, use_key=False)
            gate = result["after_t_gate"]
            self.assertEqual(gate["use_item_num"], n)
            self.assertTrue(gate["use_item_at"])
            self.assertEqual(result["after_t_data"]["items"][0]["num"], 11 - n)
        self.reject("gate/unlock", "Gate key limit reached", m_area_id=50101)
        with self.save.tx() as (conn, _):
            self.assertEqual(self.save.get_item(conn, 1401)["num"], 1)
            self.assertEqual(conn.execute("SELECT use_item_num FROM t_gate").fetchall()[0][0], 10)

    def test_gate_unlimited_and_explicit_key(self):
        for area in (50101, 50102, 50107, 50108):
            result = self.call("gate/unlock", m_area_id=area)
            self.assertEqual(result["after_t_gate"]["use_item_num"], 1)
            self.assertFalse(result["after_t_data"]["items"])
        self.reject("gate/unlock", m_area_id=50108, use_key=True)
        self.reject("gate/unlock", m_area_id=50108, use_key=1)
        with self.save.tx() as (conn, delta):
            self.save.add_item(conn, delta, 1401, 1)
        result = self.call("gate/unlock", m_area_id=50108, use_key=True)
        self.assertEqual(result["after_t_gate"]["use_item_num"], 2)
        self.assertEqual(result["after_t_data"]["items"][0]["num"], 0)

    def test_town_level_up_and_item_world_sync(self):
        with self.save.tx() as (conn, delta):
            self.save.add_item(conn, delta, 101, 100_000)
        mid = next(i for i, b in self.master.weapons.items() if b["item_rank"] == 1)
        with self.save.tx() as (conn, delta):
            fresh = battle_engine.grant_weapon(self.ctx, conn, delta, mid, rarity_value=0, lv=1)
            capped = battle_engine.grant_weapon(self.ctx, conn, delta, mid, rarity_value=0, lv=1)
        self.assertEqual((fresh["lv"], fresh["stage"], fresh["lv_max"]), (1, 1, 30))

        # 1. Town level-up on fresh gear keeps Item World at Floor 1; clearing Floor 1 advances both.
        up1 = self.call("equipment/level_up", kind="weapon", id=fresh["id"], steps=5)["after_gear"]
        self.assertEqual((up1["lv"], up1["stage"]), (6, 1))
        info1 = next(w for w in self.call("item_world/index")["weapons"] if w["id"] == fresh["id"])
        self.assertEqual(info1["next_floor"], 1)
        start1 = self.start_item(up1)
        self.assertEqual(start1["m_stage_id"], 1)
        win1 = self.call("battle/end", result=2)["item_world_result"]
        self.assertEqual((win1["gear"]["lv"], win1["gear"]["stage"], win1["next_floor"]), (7, 2, 2))

        # 2. Town level-up during partial Item World progress preserves Floor 2 pointer.
        up2 = self.call("equipment/level_up", kind="weapon", id=fresh["id"], steps=3)["after_gear"]
        self.assertEqual((up2["lv"], up2["stage"]), (10, 2))
        info2 = next(w for w in self.call("item_world/index")["weapons"] if w["id"] == fresh["id"])
        self.assertEqual(info2["next_floor"], 2)
        start2 = self.start_item(up2)
        self.assertEqual(start2["m_stage_id"], 2)
        win2 = self.call("battle/end", result=2)["item_world_result"]
        self.assertEqual((win2["gear"]["lv"], win2["gear"]["stage"], win2["next_floor"]), (11, 3, 3))

        # 3. Leveling fresh gear to cap keeps Item World at Floor 1 without premature all_clear.
        up_cap = self.call("equipment/level_up", kind="weapon", id=capped["id"], steps=100)["after_gear"]
        self.assertEqual((up_cap["lv"], up_cap["stage"], up_cap["all_clear_flg"]), (30, 1, 0))
        info_cap = next(w for w in self.call("item_world/index")["weapons"] if w["id"] == capped["id"])
        self.assertEqual(info_cap["next_floor"], 1)
        start_cap = self.start_item(up_cap)
        self.assertEqual(start_cap["m_stage_id"], 1)
        win_cap = self.call("battle/end", result=2)["item_world_result"]
        self.assertEqual(
            (win_cap["gear"]["lv"], win_cap["gear"]["stage"], win_cap["gear"]["all_clear_flg"], win_cap["next_floor"]),
            (30, 2, 0, 2),
        )


if __name__ == "__main__":
    unittest.main()
