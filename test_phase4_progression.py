"""Phase 4 progression contracts against read-only master data and disposable saves."""
import json
from pathlib import Path
import random
import tempfile
import time
import unittest
from unittest.mock import patch

from offline_server.battle_payload import build_battle_payload
from offline_server.config import ServerConfig
from offline_server.gacha_engine import grant_character
from offline_server.handlers import dispatch
from offline_server.master import MasterData
from offline_server.progression import (STATS, innocent_stat_bonuses, level_cap_for_character,
                                        recalculate_character_stats, retrofit_element_resists)
from offline_server.rpc import ApiError, AppContext
from offline_server.save import SaveStore

MASTER = Path(__file__).resolve().parent / ".local/database/disgaea.sqlite3"


class MasterTests(unittest.TestCase):
    def test_lazy_indexes_and_startup(self):
        start = time.perf_counter()
        master = MasterData(MASTER)
        elapsed = time.perf_counter() - start
        self.addCleanup(master.close)
        self.assertLess(elapsed, 0.5)
        keys = ("character_retrofits", "mana_ranks", "weapon_mastery_ranks",
                "weapon_type_commands", "character_magic_commands", "command_ids")
        for name in ("gachas", "gacha_groups", "gacha_lots", "gacha_selection_chars",
                     "areas", "character_levels", "character_levels_sorted"):
            self.assertNotIn(name, vars(master))
        for name in keys:
            self.assertNotIn(name, vars(master))
        for name in keys:
            index = getattr(master, name)
            self.assertTrue(index)
            self.assertIs(index, vars(master)[name])
        self.assertEqual(master.mana_ranks[21]["need_super_mana_potion"], 1)
        self.assertEqual(master.weapon_mastery_ranks[2, 50]["rank"], 50)
        for index, order in [(master.character_retrofits, "order_no"),
                             (master.weapon_type_commands, "weapon_mastery_lv"),
                             (master.character_magic_commands, "weapon_mastery_lv")]:
            for rows in index.values():
                pairs = [(r[order], r["id"]) for r in rows]
                self.assertEqual(pairs, sorted(pairs))


class ProgressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.master = MasterData(MASTER)
        cls.addClassCleanup(cls.master.close)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = ServerConfig()
        self.save = SaveStore(Path(tmp.name) / "save.sqlite3", config)
        self.addCleanup(self.save.close)
        self.ctx = AppContext(config, self.master, self.save, random.Random(42))
        with self.save.tx() as (conn, delta):
            self.save.ensure_seeded(conn, delta, self.master)
            self.char = grant_character(self.ctx, conn, delta, 1)[0]
            self.cid = self.char["id"]
            self.save.upsert_deck(conn, delta, 1, positions=[self.cid])
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)

    def call(self, method, **params):
        return dispatch(self.ctx, "character/" + method, {"t_character_id": self.cid, **params})

    def reject(self, method, **params):
        with self.assertRaises(ApiError) as caught:
            self.call(method, **params)
        self.assertEqual(caught.exception.status, 400)

    def preview(self):
        with self.save.tx() as (conn, _):
            payload = build_battle_payload(self.ctx, conn, m_stage_id=100101, t_deck_no=1)
        self.assertEqual(payload["rules_version"], "p3.5")
        return payload["party"][0]

    def test_stat_model_and_caps(self):
        char = dict(self.char, lv=10, rarity=5, rebirth_num=2, status_up_hp=7,
                    mana_rank_atk=3, mana_rank_spd=30,
                    m_character_retrofit_ids=json.dumps([102, 112, 113, 102, 712]))
        stats = recalculate_character_stats(self.master, char)
        self.assertEqual(stats["hp"], round((217 + 43 * 9) * 1.1 * 1.04 * 1.45) + 7)
        self.assertEqual(stats["atk"], round((57 + 11 * 9) * 1.1 * 1.04 * 1.48))
        self.assertEqual(stats["inte"], round((57 + 11 * 9) * 1.1 * 1.04 * 1.40))
        self.assertEqual(stats["spd"], 51)
        with patch.dict(self.master.mana_ranks[30], up_spd=3):
            self.assertEqual(recalculate_character_stats(self.master, char)["spd"], 54)
        mage = dict(m_character_id=7, lv=1, m_character_retrofit_ids=[712])
        self.assertEqual(recalculate_character_stats(self.master, mage)["inte"],
                         round(self.master.characters[7]["inte_min"] * 1.05))
        self.assertEqual(level_cap_for_character(char), 9999)
        self.assertEqual(level_cap_for_character(char, unlimited=False), 300)
        self.assertEqual(level_cap_for_character(dict(rebirth_num=100), unlimited=False), 9999)
        self.assertEqual(level_cap_for_character(dict(rebirth_num=-2), unlimited=False), 100)

    def test_status_up_and_command_sync(self):
        out = self.call("status_up", lv=5, exp=100, mana=70, status_ups={"hp": 2, "atk": 3})
        row = out["after_t_data"]["character"]
        self.assertEqual(row, out["t_character"])
        self.assertEqual((row["lv"], row["status_up_hp"], row["status_up_atk"]), (5, 2, 3))
        self.assertEqual((row["hp"], row["atk"], row["mana"], row["exp_total"]), (391, 104, 70, 100))
        out = self.call("status_up", add_lv=45, mana=10)
        data = out["after_t_data"]
        self.assertEqual(data["character_collection"]["max_lv"], 50)
        self.assertEqual(data["record"]["character_lv_max"], 50)
        self.assertEqual(out["t_character"]["mana"], 80)
        self.assertIn(3000012, [r["m_command_id"] for r in data["character_commands"]])
        self.assertEqual(self.call("status_up", lv=1)["after_t_data"]["character_commands"], [])
        with self.save.tx() as (conn, _):
            self.assertEqual(self.save.get_record(conn)["character_lv_max"], 50)
        self.ctx.config.gacha.mode = "authentic"
        self.assertEqual(self.call("status_up", add_lv=300)["t_character"]["lv"], 100)

    def test_status_up_rejects_invalid_input(self):
        for params in (dict(lv=True), dict(lv=0), dict(lv=10000), dict(exp=-1), dict(mana=False),
                       dict(add_lv=-1), dict(add_lv=2, lv=1), dict(status_ups={"spd": 2}),
                       dict(status_ups=[dict(stat="hp", num=True)]),
                       dict(status_ups=[dict(stat="atk", num=2), dict(stat="atk", num=-1)])):
            self.reject("status_up", **params)

    def test_rebirth(self):
        self.call("status_up", lv=58, mana=10, exp=120)
        result = self.call("rebirth")
        row = result["after_character"]
        self.assertEqual((row["lv"], row["exp"], row["exp_total"], row["rebirth_num"]), (1, 0, 0, 1))
        self.assertEqual((result["mana_gained"], row["mana"]), (150, 160))
        self.assertEqual(row["hp"], round(217 * 1.02))
        self.assertEqual(result["after_t_record"]["rebirth_total"], 1)
        self.assertIn("after_t_items", result)

    def test_awakening_optional_and_max(self):
        out = self.call("awakening")
        self.assertEqual(out["after_character"]["hp"], round(217 * 1.1))
        self.assertEqual(out["delete_t_character_ids"], [])
        with self.save.tx() as (conn, delta):
            materials = [grant_character(self.ctx, conn, delta, 2)[0]["id"] for _ in range(6)]
        # Reject surplus materials in unlimited mode without deleting any.
        self.reject("awakening", material_t_character_ids=materials)
        with self.save.tx() as (conn, _):
            self.assertEqual(len(self.save.get_characters(conn)), 7)
        second = self.call("awakening", material_t_character_ids=[materials[0]])
        self.assertEqual(second["delete_t_character_ids"], [materials[0]])
        self.assertEqual(second["after_t_record"]["awakening_total"], 2)
        self.reject("awakening")

    def test_awakening_material_validation_and_rollback(self):
        with self.save.tx() as (conn, delta):
            ids = [grant_character(self.ctx, conn, delta, 2)[0]["id"] for _ in range(6)]
            self.save.update_character(conn, delta, ids[4], lock_flg=1)
            self.save.upsert_deck(conn, delta, 2, positions=[0, 0, 0, 0, ids[5]])
            self.save.update_status(conn, delta, favorite_char_id=ids[0], favorite_m_char_id=2)
        for invalid in (ids[4], ids[5], ids[0], self.cid, 99999, False, 0):
            self.reject("awakening", material_t_character_ids=[ids[0], invalid])
        self.reject("awakening", material_t_character_ids="wrong")
        self.reject("awakening", t_character_id=ids[4])
        self.ctx.config.gacha.mode = "authentic"
        self.reject("awakening")
        self.reject("awakening", material_t_character_ids=ids[:3])
        with self.save.tx() as (conn, _):
            self.assertEqual(len(self.save.get_characters(conn)), 7)
            self.assertEqual(self.save.get_record(conn)["awakening_total"], 0)
            self.assertEqual(self.save.get_character(conn, self.cid)["rarity"], 4)
        out = self.call("awakening", material_t_character_ids=ids[:4])
        self.assertEqual(out["delete_t_character_ids"], ids[:4])
        self.assertEqual(out["after_t_data"]["status"]["favorite_char_id"], 0)
        with self.save.tx() as (conn, _):
            self.assertFalse(self.save.get_character_commands(conn, ids[0]))
            self.assertIsNone(self.save.get_character(conn, ids[0]))

    def test_retrofit_and_resists(self):
        before = self.preview()
        self.reject("retrofit", steps=True)
        self.reject("retrofit", steps=21)
        out = self.call("retrofit", steps=3)
        self.assertEqual([r["id"] for r in out["applied"]], [101, 102, 103])
        self.assertEqual(out["after_character"]["unlock_m_leader_skill_sub_1"], 1)
        self.assertEqual(out["after_character"]["hp"], round(217 * 1.4))
        self.assertIn(3000014, [r["m_command_id"] for r in out["learning_commands"]])
        out = self.call("retrofit", steps=20)
        self.assertEqual(out["after_character"]["m_character_retrofit_ids"], list(range(101, 121)))
        self.assertEqual(out["learning_commands"], [])
        self.assertEqual(self.preview()["attr"], [before["attr"][0] + 5, *before["attr"][1:]])
        self.reject("retrofit")
        for index, mid in enumerate((1, 2, 6, 7)):
            char = dict(m_character_id=mid, m_character_retrofit_ids=[mid * 100 + 15])
            self.assertEqual(retrofit_element_resists(self.master, char)[index], 5)

    def test_missing_retrofit_command_is_skipped(self):
        with self.save.tx() as (conn, delta):
            cid = grant_character(self.ctx, conn, delta, 26)[0]["id"]
        out = self.call("retrofit", t_character_id=cid, steps=3)
        self.assertEqual(out["applied"][-1]["retrofit_value"], 3000260)
        self.assertNotIn(3000260, [r["m_command_id"] for r in out["learning_commands"]])

    def test_mana_costs_mastery_learning_and_reset(self):
        self.reject("mana_allocate", stat="atk")
        self.call("status_up", mana=3000)
        out = self.call("mana_allocate", stat="atk", steps=2)["after_character"]
        self.assertEqual((out["mana"], out["mana_used"], out["mana_rank_atk"]), (2900, 100, 2))
        self.assertEqual(out["atk"], round(57 * 1.02))
        for wt, steps, cmd in [(1, 5, 100003), (7, 5, 200068)]:
            out = self.call("mana_allocate", weapon_type=wt, steps=steps)
            self.assertIn(cmd, [r["m_command_id"] for r in out["learning_commands"]])
        row = self.call("mana_allocate", action="reset")["after_character"]
        self.assertEqual((row["mana_reset_count"], row["mana_rank_atk"], row["atk"]), (1, 0, 57))
        self.assertEqual((row["weapon_mastery_rank_1"], row["weapon_mastery_rank_7"]), (15, 9))
        self.assertEqual((row["mana_used"], row["mana"]), (550 + 340, 3000 - 890))
        self.assertEqual(self.call("mana_allocate", action="reset")["after_character"]["mana"], 2110)

    def test_mana_authentic_potion_atomicity(self):
        self.ctx.config.gacha.mode = "authentic"
        self.call("status_up", mana=50000)
        self.call("mana_allocate", stat="hp", steps=20)
        with self.save.tx() as (conn, delta):
            self.save.add_item(conn, delta, 5501, 2)
            before = self.save.get_character(conn, self.cid)
        self.reject("mana_allocate", stat="hp", steps=3)
        with self.save.tx() as (conn, _):
            self.assertEqual(self.save.get_item(conn, 5501)["num"], 2)
            self.assertEqual(self.save.get_character(conn, self.cid), before)
        out = self.call("mana_allocate", stat="hp", steps=2)
        self.assertEqual(out["after_character"]["mana_rank_hp"], 22)
        self.assertEqual(out["after_t_data"]["items"][0]["num"], 0)
        self.assertEqual(out["after_character"]["mana"], before["mana"] - 7500)

    def test_mana_validation(self):
        for params in ({}, dict(stat="bad"), dict(stat="hp", weapon_type=2), dict(weapon_type=False),
                       dict(action="reset", stat="spd"), dict(action="reset", steps=1),
                       dict(action="other"), dict(weapon_type=10), dict(stat="hp", steps=31),
                       dict(stat="atk", steps=0), dict(weapon_type=1, steps=50)):
            self.reject("mana_allocate", **params)
        with patch.dict(self.master.weapon_mastery_ranks, {}, clear=True):
            self.reject("mana_allocate", weapon_type=1)

    def test_command_slots_and_level(self):
        self.call("status_up", lv=50)
        a, b = 3000011, 3000012
        for ids in ([a, a], [3000013], [True], [-1], [0] * 5, None):
            self.reject("update_commands", command_ids=ids)
        row = self.call("update_commands", command_ids=[b, 0, a])["after_character"]
        self.assertEqual([row[f"m_command_id_{i}"] for i in range(1, 5)], [b, 0, a, 0])
        self.call("level_command", m_command_id=b, lv=45)
        out = self.call("level_command", m_command_id=b, add_lv=5)
        self.assertEqual(out["after_t_character_command"]["lv"], 50)
        self.assertEqual(out["after_t_data"]["character_commands"], [out["after_t_character_command"]])
        self.assertEqual(self.preview()["commands"][0]["lv"], 50)
        for params in ({}, dict(lv=0), dict(lv=False), dict(lv=51), dict(add_lv=1),
                       dict(add_lv=-1), dict(add_lv=0), dict(lv=3, add_lv=1)):
            self.reject("level_command", m_command_id=b, **params)
        self.reject("level_command", m_command_id=3000013, lv=5)
        self.call("update_commands", command_ids=[])
        self.assertFalse(self.preview()["commands"])

    def test_socketed_bonuses_and_malformed_effects(self):
        with self.save.tx() as (conn, delta):
            weapon = self.save.insert_weapon(conn, delta, dict(
                m_weapon_id=next(iter(self.master.weapons)), atk=200, set_chara_id=self.cid))
            gear = self.save.insert_equipment(conn, delta, dict(
                m_equipment_id=next(iter(self.master.equipments)), atk=50, set_chara_id=self.cid))
            self.assertEqual(gear["id"], weapon["id"])  # Same ID in two different place namespaces.
            for place, iid, values in [(1, 2, [12.5]), (3, 12, [7]), (2, 39, [10, 2, 3, 4, 5, 6]),
                                       (4, 6, [1]), (1, 7, [100]), (1, 2, []), (3, 2, ["junk"])]:
                self.save.insert_innocent(conn, delta, dict(
                    place=place, place_id=weapon["id"], m_innocent_id=iid, effect_values=values))
        member = self.preview()
        self.assertEqual(member["weapon_stats"]["atk"], 232)
        self.assertEqual(member["weapon_stats"]["spd"], 0)
        self.assertEqual([member[s] - self.char[s] for s in STATS], [10, 284, 3, 4, 5, 7])
        socket = dict(place=1, place_id=weapon["id"], m_innocent_id=2)
        for raw in ("bad", None, {}, [float("nan")], [True], [10**1000], [[]], [1] * 100):
            bonuses = innocent_stat_bonuses(self.master, weapon, [dict(socket, effect_values=raw)])
            self.assertFalse(any(bonuses.values()))
        with patch.dict(self.master.innocents[2], description_format="ATK{0}%増加"):
            bonuses = innocent_stat_bonuses(self.master, weapon, [dict(socket, effect_values="[5]")])
            self.assertEqual(bonuses["atk"], 10)
        with self.save.tx() as (conn, _):
            conn.execute("UPDATE t_innocent SET effect_values='bad' WHERE m_innocent_id=7")
        self.assertEqual(self.preview(), member)

    def start(self):
        return dispatch(self.ctx, "battle/start", dict(m_stage_id=100101, t_character_ids=[self.cid]))

    def test_battle_records_and_boosts(self):
        self.start()
        loss = dispatch(self.ctx, "battle/end", dict(result=1, common_battle_result=dict(
            record_delta=dict(damage_taken=123, kos=9, damage_max=55, tower_attacks=2))))
        record = loss["after_t_record"]
        self.assertEqual((record["defeat_total"], record["killed_character_total"]), (1, 5))
        self.assertEqual((record["damage_taken_total"], record["damage_max"]), (123, 55))
        self.assertEqual(record["kill_enemy_total"], 0)
        self.call("awakening")
        start = self.start()
        with self.save.tx() as (conn, delta):
            for kind, value, year in [(1, 200, 2099), (2, 300, 2099), (1, 500, 2000),
                                      (1, 150, 2099), (2, 1001, 2099)]:
                self.save._put(conn, delta, "t_boost", dict(
                    m_boost_type=kind, effect_value=value, close_at=f"{year}-01-01 00:00:00"))
        win = dispatch(self.ctx, "battle/end", dict(result=2, common_battle_result=dict(
            record_delta=dict(damage_taken=7, kos=True, damage_max=14, tower_attacks=5))))
        self.assertEqual(win["player_exp"], 20)
        self.assertEqual(win["drop_result"]["hl"], max(start["pre_rolled_hl"], 100) * 3)
        row = win["after_t_data"]["character"]
        self.assertEqual(row["exp_total"], 20)
        self.assertEqual(row["hp"], round((217 + 43 * (row["lv"] - 1)) * 1.1))
        record = win["after_t_record"]
        self.assertEqual(record["character_lv_max"], row["lv"])
        self.assertEqual(record["kill_enemy_total"], len(start["enemy_list"]))
        self.assertEqual((record["defeat_total"], record["killed_character_total"]), (1, 5))
        self.assertEqual((record["damage_taken_total"], record["damage_max"]), (130, 55))
        self.assertEqual(record["tower_attack_total"], 7)
        self.start()
        result = dispatch(self.ctx, "battle/end", dict(result=1, common_battle_result={"record_delta": []}))
        self.assertEqual(result["after_t_record"]["defeat_total"], 2)

    def test_drop_boost_is_rolled_at_start(self):
        enemy = dict(drop_point_min=0, drop_point_max=0, drop_present_type="[1]",
                     drop_present_id="[101]", drop_present_num="[2]", drop_present_rarity="[0]",
                     drop_present_rate="[100]")
        waves = [dict(wave=1, positions=[dict(m_enemy_id=1, position=1)])]
        with patch("offline_server.battle_engine._waves", return_value=(waves, {1: enemy})), \
                patch.object(self.ctx.rng, "random", return_value=0.15):
            self.assertEqual(self.start()["reward_id"], [])
            dispatch(self.ctx, "battle/reset", {})
            with self.save.tx() as (conn, delta):
                self.save._put(conn, delta, "t_boost", dict(
                    m_boost_type=3, effect_value=200, close_at="2099-01-01 00:00:00"))
            self.assertEqual(self.start()["reward_id"], [101])


if __name__ == "__main__":
    unittest.main()
