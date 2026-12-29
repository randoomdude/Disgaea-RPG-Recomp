"""Unit tests for offline_server/battle_payload.py (Phase 3 Wave 1, Track T3)."""
from __future__ import annotations

import json
from pathlib import Path
import random
import re
import tempfile
import time
import unittest
from unittest.mock import patch

from offline_server import battle_engine
from offline_server.battle_payload import build_battle_payload, fnv1a32
from offline_server.config import ServerConfig
from offline_server.gacha_engine import grant_character
from offline_server.master import MasterData
from offline_server.rpc import AppContext
from offline_server.save import SaveStore

REPO_ROOT = Path(__file__).resolve().parent
MASTER_DB = REPO_ROOT / ".local" / "database" / "disgaea.sqlite3"

_MASTER: MasterData | None = None
_JSON_TEXT_RE = re.compile(r"^\s*[\[{].*[\]}]\s*$", re.DOTALL)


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


def _make_ctx(tmp: str | Path, *, seed: int = 42) -> AppContext:
    cfg = ServerConfig()
    save = SaveStore(Path(tmp) / "save.sqlite3", cfg)
    ctx = AppContext(
        config=cfg,
        master=_master(),
        save=save,
        rng=random.Random(seed),
    )
    with ctx.save.tx() as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
    return ctx


def _assert_no_json_text(testcase: unittest.TestCase, obj, path: str = "root") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            testcase.assertIsInstance(k, str, f"non-str key at {path}.{k}")
            _assert_no_json_text(testcase, v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _assert_no_json_text(testcase, item, f"{path}[{i}]")
    elif isinstance(obj, str):
        testcase.assertFalse(
            bool(_JSON_TEXT_RE.match(obj)),
            f"undecoded JSON TEXT at {path}: {obj!r}",
        )


def _assert_reference_closure(testcase: unittest.TestCase, payload: dict) -> None:
    expected_cmds: set[int] = set()
    expected_evs: set[int] = set()

    for member in payload["party"]:
        for cmd in member["commands"]:
            expected_cmds.add(cmd["id"])
        expected_evs.update(member["evilities"])

    for enemy in payload["enemies"].values():
        testcase.assertEqual(len(enemy["commands"]), 4)
        slot_cmds = [c[0] if c else None for c in enemy["commands"]]
        expected_cmds.update(cid for cid in slot_cmds if cid)
        for c in enemy["fixed_turn"]["cmd"]:
            if 1 <= c <= len(slot_cmds):
                expected_cmds.add(slot_cmds[c - 1])
            elif c > 4:
                expected_cmds.add(c)
        reg_cmd, reg_turn = enemy["regular_turn"]
        if reg_cmd and reg_turn:
            if 1 <= reg_cmd <= len(slot_cmds):
                expected_cmds.add(slot_cmds[reg_cmd - 1])
            elif reg_cmd > 4:
                expected_cmds.add(reg_cmd)
        for ai in enemy["ai"]:
            expected_cmds.add(ai["cmd"])
        expected_cmds.update(enemy["angry"]["commands"])
        expected_evs.update(enemy["evilities"])

    testcase.assertEqual(
        set(payload["commands"].keys()),
        {str(cid) for cid in expected_cmds},
    )
    testcase.assertEqual(
        set(payload["evilities"].keys()),
        {str(lid) for lid in expected_evs},
    )


class TestBattlePayload(unittest.TestCase):
    def test_stage_100101_payload_contract_and_closure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                with ctx.save.tx() as (conn, delta):
                    c1, _, _ = grant_character(ctx, conn, delta, 1, level=10)
                    c2, _, _ = grant_character(ctx, conn, delta, 2, level=5)
                    ctx.save.upsert_deck(conn, delta, 1, positions=[c1["id"], c2["id"]])
                    battle_engine.start_battle(ctx, conn, delta, m_stage_id=100101, t_deck_no=1)
                    session = ctx.save.get_active_battle_session(conn)
                    assert session is not None
                    payload = build_battle_payload(ctx, conn, session=session)

                self.assertEqual(payload["rules_version"], "p3.5")
                self.assertEqual(payload["session"]["battle_session_id"], session["id"])
                self.assertEqual(payload["session"]["m_stage_id"], 100101)
                self.assertEqual(
                    payload["session"]["seed"],
                    fnv1a32(f"{session['id']}|{payload['session']['created_at']}"),
                )

                self.assertEqual(payload["stage"]["id"], 100101)
                self.assertEqual(payload["stage"]["bgm"], "bgm_battle01")
                self.assertEqual(payload["stage"]["boss_bgm"], "bgm_boss01")
                self.assertEqual(payload["stage"]["clear_num"], 0)

                # Stage 100101: 3 waves, 15 enemies
                self.assertEqual(len(payload["waves"]), 3)
                total_enemies = sum(len(w["enemies"]) for w in payload["waves"])
                self.assertEqual(total_enemies, 15)
                self.assertEqual(payload["waves"][0]["wave"], 1)
                self.assertEqual(payload["waves"][0]["enemies"][0]["uid"], "e1-1")
                self.assertEqual(payload["waves"][2]["enemies"][4]["uid"], "e3-5")

                # 3 missions (1001011..1001013)
                self.assertEqual([m["id"] for m in payload["missions"]], [1001011, 1001012, 1001013])

                # 10 crit rows (0..9)
                self.assertEqual(set(payload["crit"].keys()), {str(i) for i in range(10)})
                self.assertEqual(payload["crit"]["1"], [10, 140])

                # Party order and fields
                self.assertEqual([p["uid"] for p in payload["party"]], ["p1", "p2"])
                self.assertEqual(
                    payload["party"][0]["weapon_stats"],
                    {"hp": 0, "atk": 0, "def": 0, "inte": 0, "res": 0, "spd": 0},
                )
                self.assertEqual(
                    payload["party"][1]["weapon_stats"],
                    {"hp": 0, "atk": 0, "def": 0, "inte": 0, "res": 0, "spd": 0},
                )
                self.assertEqual(payload["party"][0]["m_character_id"], 1)
                self.assertEqual(payload["party"][0]["voice_dir"], "1")
                self.assertEqual(payload["party"][0]["linkage"]["base"], 40)
                self.assertEqual(payload["party"][0]["linkage"]["correct"], 200)
                self.assertIsInstance(payload["party"][0]["linkage"]["ids"], list)
                self.assertIn(11, payload["party"][0]["evilities"])

                # Zero undecoded JSON TEXT strings & exact reference closure
                _assert_no_json_text(self, payload)
                _assert_reference_closure(self, payload)
                self.assertEqual(payload["warnings"], [])

                # Check command structure on known command 3300091
                cmd_3300091 = payload["commands"]["3300091"]
                self.assertEqual(cmd_3300091["sp"], [25, 20, 19, 18])
                self.assertEqual(cmd_3300091["v_min"], [60])
                self.assertEqual(cmd_3300091["v_max"], {"30": [90], "40": [91], "50": [92]})
                self.assertEqual(cmd_3300091["variance"], [33, 33, 33])
                self.assertEqual(cmd_3300091["rank"], 2)

                # JSON round-trip succeeds cleanly
                encoded = json.dumps(payload, ensure_ascii=False)
                self.assertGreater(len(encoded), 1000)

                # Timing check on repeated cached calls (< 50ms)
                with ctx.save.tx() as (conn, _delta):
                    t0 = time.perf_counter()
                    for _ in range(10):
                        build_battle_payload(ctx, conn, session=session)
                    avg_ms = (time.perf_counter() - t0) * 1000.0 / 10.0
                self.assertLess(avg_ms, 50.0)
            finally:
                ctx.save.close()

    def test_equipped_gear_stat_summation_and_sub_evilities(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                weapon_id = next(iter(ctx.master.weapons))
                weapon_master = ctx.master.weapons[weapon_id]
                equip_id = next(iter(ctx.master.equipments))

                with ctx.save.tx() as (conn, delta):
                    c1, cmds, _ = grant_character(ctx, conn, delta, 1, level=1)
                    # Level up first command, unlock sub_1 evility, raise weapon mastery
                    if cmds:
                        ctx.save._put(conn, delta, "t_character_command", {"id": cmds[0]["id"], "lv": 15})
                    ctx.save.update_character(
                        conn,
                        delta,
                        c1["id"],
                        unlock_m_leader_skill_sub_1=1,
                        **{f"weapon_mastery_rank_{weapon_master['weapon_type']}": 12}
                        if 1 <= weapon_master["weapon_type"] <= 9
                        else {},
                    )
                    w_eq = battle_engine.grant_weapon(ctx, conn, delta, weapon_id, lv=5)
                    ctx.save.update_weapon(conn, delta, w_eq["id"], set_chara_id=c1["id"], set_no=1)

                    # Unequipped weapon should NOT be added
                    battle_engine.grant_weapon(ctx, conn, delta, weapon_id, lv=10)

                    # Equipped armor IS added
                    e_eq = battle_engine.grant_equipment(ctx, conn, delta, equip_id, lv=3)
                    ctx.save.update_equipment(conn, delta, e_eq["id"], set_chara_id=c1["id"], set_no=1)

                    # Deleted equipment with same set_chara_id must NOT be added
                    e_del = battle_engine.grant_equipment(ctx, conn, delta, equip_id, lv=4)
                    ctx.save.update_equipment(
                        conn, delta, e_del["id"], set_chara_id=c1["id"], set_no=2, del_flg=[1]
                    )

                    ctx.save.upsert_deck(conn, delta, 1, positions=[c1["id"]])
                    battle_engine.start_battle(ctx, conn, delta, m_stage_id=100101, t_deck_no=1)
                    session = ctx.save.get_active_battle_session(conn)
                    payload = build_battle_payload(ctx, conn, session=session)

                p1 = payload["party"][0]
                for stat in ("hp", "atk", "def", "inte", "res", "spd"):
                    expected = c1[stat] + w_eq[stat] + e_eq[stat]
                    self.assertEqual(p1[stat], expected, f"stat mismatch for {stat}")
                    self.assertEqual(
                        p1["weapon_stats"][stat],
                        int(w_eq[stat]),
                        f"weapon_stats mismatch for {stat}",
                    )
                self.assertTrue(any(v > 0 for v in p1["weapon_stats"].values()))
                self.assertTrue(any(int(e_eq[s]) > 0 for s in ("hp", "atk", "def", "inte", "res", "spd")))

                self.assertEqual(p1["weapon_type"], weapon_master["weapon_type"])
                expected_wm = 12 if 1 <= weapon_master["weapon_type"] <= 9 else 0
                self.assertEqual(p1["wm_lv"], expected_wm)
                self.assertEqual(p1["commands"][0]["lv"], 15)
                self.assertEqual(p1["commands"][0]["max_lv"], 50)
                # Laharl main 11 (+ additional 15) + sub_1 12
                self.assertIn(11, p1["evilities"])
                self.assertIn(12, p1["evilities"])
                _assert_no_json_text(self, payload)
                _assert_reference_closure(self, payload)
            finally:
                ctx.save.close()

    def test_weapon_stats_barehanded_and_excludes_armor_equipment(self) -> None:
        stats_keys = ("hp", "atk", "def", "inte", "res", "spd")
        zero_stats = {s: 0 for s in stats_keys}
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                weapon_id = next(iter(ctx.master.weapons))
                equip_ids = list(ctx.master.equipments)[:2]

                with ctx.save.tx() as (conn, delta):
                    # p1: equipped with weapon + armor/equipment (+ deleted weapon that must be ignored)
                    c1, _, _ = grant_character(ctx, conn, delta, 1, level=10)
                    # p2: bare-handed, but wearing armor/equipment
                    c2, _, _ = grant_character(ctx, conn, delta, 2, level=10)
                    # p3: completely bare-handed (no weapon, no armor/equipment)
                    c3, _, _ = grant_character(ctx, conn, delta, 3, level=10)

                    w_eq = battle_engine.grant_weapon(ctx, conn, delta, weapon_id, lv=8)
                    ctx.save.update_weapon(conn, delta, w_eq["id"], set_chara_id=c1["id"], set_no=1)

                    w_del = battle_engine.grant_weapon(ctx, conn, delta, weapon_id, lv=9)
                    ctx.save.update_weapon(
                        conn, delta, w_del["id"], set_chara_id=c1["id"], set_no=1, del_flg=[1]
                    )

                    e1_a = battle_engine.grant_equipment(ctx, conn, delta, equip_ids[0], lv=6)
                    ctx.save.update_equipment(conn, delta, e1_a["id"], set_chara_id=c1["id"], set_no=1)
                    e1_b = battle_engine.grant_equipment(ctx, conn, delta, equip_ids[-1], lv=7)
                    ctx.save.update_equipment(conn, delta, e1_b["id"], set_chara_id=c1["id"], set_no=2)

                    e2_a = battle_engine.grant_equipment(ctx, conn, delta, equip_ids[0], lv=5)
                    ctx.save.update_equipment(conn, delta, e2_a["id"], set_chara_id=c2["id"], set_no=1)

                    ctx.save.upsert_deck(conn, delta, 1, positions=[c1["id"], c2["id"], c3["id"]])
                    battle_engine.start_battle(ctx, conn, delta, m_stage_id=100101, t_deck_no=1)
                    session = ctx.save.get_active_battle_session(conn)
                    payload = build_battle_payload(ctx, conn, session=session)

                p1, p2, p3 = payload["party"]

                # p1: weapon_stats has ONLY equipped weapon stats; top-level stats include char + weapon + armor
                expected_w1 = {s: int(w_eq[s]) for s in stats_keys}
                self.assertEqual(p1["weapon_stats"], expected_w1)
                self.assertNotEqual(p1["weapon_stats"], zero_stats)
                self.assertTrue(any(int(e1_a[s]) + int(e1_b[s]) > 0 for s in stats_keys))
                for s in stats_keys:
                    self.assertEqual(p1[s], int(c1[s]) + int(w_eq[s]) + int(e1_a[s]) + int(e1_b[s]))

                # p2: bare-handed with armor -> weapon_stats is all zeros, top-level includes char + armor
                self.assertEqual(p2["weapon_stats"], zero_stats)
                self.assertEqual(p2["weapon_type"], 0)
                for s in stats_keys:
                    self.assertEqual(p2[s], int(c2[s]) + int(e2_a[s]))

                # p3: completely bare-handed -> weapon_stats is all zeros, top-level equals char stats
                self.assertEqual(p3["weapon_stats"], zero_stats)
                self.assertEqual(p3["weapon_type"], 0)
                for s in stats_keys:
                    self.assertEqual(p3[s], int(c3[s]))

                _assert_no_json_text(self, payload)
                _assert_reference_closure(self, payload)
            finally:
                ctx.save.close()

    def test_real_ai_angry_evility_and_scripted_enemy_closure(self) -> None:
        master = _master()
        ai_enemy = master._query(
            """
            SELECT e.id FROM m_enemy e
            WHERE EXISTS (SELECT 1 FROM m_enemyaicommand a WHERE a.m_enemy_id=e.id AND a.battle_type=1)
              AND EXISTS (SELECT 1 FROM m_angryenemy g WHERE g.m_enemy_id=e.id AND g.battle_type=1)
              AND EXISTS (SELECT 1 FROM m_enemyleaderskill l WHERE l.m_enemy_id=e.id AND l.battle_type=1)
            LIMIT 1
            """
        )[0]["id"]
        scripted_enemy = master._query(
            """
            SELECT id FROM m_enemy
            WHERE regularly_turn_command > 0 AND regularly_turn_command_turn > 0
              AND fixed_turn_command NOT IN ('[]', '[0]', '')
            LIMIT 1
            """
        )[0]["id"]
        overwrite_enemy = master._query(
            "SELECT id FROM m_enemy WHERE overwrite_attr=1 LIMIT 1"
        )[0]["id"]

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                with ctx.save.tx() as (conn, delta):
                    c1, _, _ = grant_character(ctx, conn, delta, 1, level=1)
                    synthetic_session = {
                        "id": 99,
                        "m_stage_id": 100101,
                        "battle_type": 1,
                        "t_character_ids": [c1["id"]],
                        "response_json": {
                            "created_at": "2026-12-28 00:00:00",
                            "t_stage": {"clear_num": 2},
                            "wave_enemy_group": [
                                {
                                    "wave": 1,
                                    "positions": [
                                        {"position": 1, "m_enemy_id": ai_enemy},
                                        {"position": 2, "m_enemy_id": scripted_enemy},
                                        {"position": 3, "m_enemy_id": overwrite_enemy},
                                    ],
                                }
                            ],
                        },
                    }
                    payload = build_battle_payload(ctx, conn, session=synthetic_session)

                self.assertEqual(payload["stage"]["clear_num"], 2)
                e_ai = payload["enemies"][str(ai_enemy)]
                self.assertGreater(len(e_ai["ai"]), 0)
                keys = [(row["priority"], row["id"]) for row in e_ai["ai"]]
                self.assertEqual(keys, sorted(keys))
                self.assertGreater(len(e_ai["angry"]["params"]), 0)
                self.assertEqual(len(e_ai["angry"]["params"]), len(e_ai["angry"]["commands"]))
                self.assertGreater(len(e_ai["evilities"]), 0)

                e_script = payload["enemies"][str(scripted_enemy)]
                self.assertGreater(len(e_script["fixed_turn"]["cmd"]), 0)
                self.assertGreater(e_script["regular_turn"][0], 0)
                self.assertGreater(e_script["regular_turn"][1], 0)

                e_ow_row = master.get_enemies([overwrite_enemy])[overwrite_enemy]
                e_ow = payload["enemies"][str(overwrite_enemy)]
                self.assertEqual(
                    e_ow["attr"],
                    [e_ow_row["attr_fire"], e_ow_row["attr_water"], e_ow_row["attr_wind"], e_ow_row["attr_star"]],
                )

                _assert_no_json_text(self, payload)
                _assert_reference_closure(self, payload)
                self.assertEqual(payload["warnings"], [])
            finally:
                ctx.save.close()

    def test_sparse_slots_and_invalid_lists(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                original = ctx.master.get_enemies

                def sparse(ids):
                    return {eid: dict(row, m_command_id_1=0, m_command_id_2=99999991,
                                      m_command_id_3=3300091, command_lv_3=7, m_command_id_4=0,
                                      command_rate_fine="[broken", fixed_turn_command="[3, 1]",
                                      fixed_turn_command_turn="[2]", regularly_turn_command=3,
                                      regularly_turn_command_turn=1)
                            for eid, row in original(ids).items()}

                with patch.object(ctx.master, "get_enemies", sparse), ctx.save.tx() as (conn, _):
                    result = build_battle_payload(ctx, conn, m_stage_id=100101)
                eid, enemy = next(iter(result["enemies"].items()))
                self.assertEqual(enemy["commands"], [None, None, [3300091, 7], None])
                self.assertEqual(enemy["fixed_turn"], {"cmd": [3], "turn": [2]})
                self.assertEqual(enemy["regular_turn"], [3, 1])
                for column in ("command_rate_fine", "fixed_turn_command_turn"):
                    self.assertTrue(any(column in w and eid in w for w in result["warnings"]))
                _assert_reference_closure(self, result)
            finally:
                ctx.save.close()

    def test_deterministic_seed_and_preview_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                with ctx.save.tx() as (conn, delta):
                    c1, _, _ = grant_character(ctx, conn, delta, 1, level=1)
                    ctx.save.upsert_deck(conn, delta, 1, positions=[c1["id"]])

                    # No active session and no m_stage_id -> ValueError
                    with self.assertRaises(ValueError):
                        build_battle_payload(ctx, conn)

                    # Unknown stage -> ValueError
                    with self.assertRaises(ValueError):
                        build_battle_payload(ctx, conn, m_stage_id=999999999)

                    # Preview mode works for valid stage
                    preview = build_battle_payload(ctx, conn, m_stage_id=100101, t_deck_no=1)
                    self.assertEqual(preview["session"]["battle_session_id"], 0)
                    self.assertEqual(len(preview["waves"]), 3)
                    self.assertEqual(sum(len(w["enemies"]) for w in preview["waves"]), 15)

                    battle_engine.start_battle(ctx, conn, delta, m_stage_id=100101, t_deck_no=1)
                    session = ctx.save.get_active_battle_session(conn)
                    p_a = build_battle_payload(ctx, conn, session=session)
                    p_b = build_battle_payload(ctx, conn, session=session)
                    self.assertEqual(p_a["session"]["seed"], p_b["session"]["seed"])
                    self.assertEqual(p_a, p_b)

                    # Stage mismatch -> ValueError
                    with self.assertRaises(ValueError):
                        build_battle_payload(ctx, conn, session=session, m_stage_id=100102)
            finally:
                ctx.save.close()

    def test_missing_references_emit_warnings_without_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                with ctx.save.tx() as (conn, delta):
                    c1, _, _ = grant_character(ctx, conn, delta, 1, level=1)
                    # Point character's command slot 4 & sub_1 evility to nonexistent master IDs
                    ctx.save.update_character(
                        conn,
                        delta,
                        c1["id"],
                        m_command_id_4=99999991,
                        unlock_m_leader_skill_sub_1=1,
                        m_leader_skill_id_sub_1=99999992,
                    )
                    bad_session = {
                        "id": 7,
                        "m_stage_id": 100101,
                        "battle_type": 1,
                        "t_character_ids": [c1["id"], 88888888],
                        "response_json": {
                            "created_at": "2026-12-28 00:00:00",
                            "t_stage": {"clear_num": 0},
                            "wave_enemy_group": [
                                {
                                    "wave": 1,
                                    "positions": [
                                        {"position": 1, "m_enemy_id": 100101011},
                                        {"position": 2, "m_enemy_id": 999999999},
                                    ],
                                }
                            ],
                        },
                    }
                    payload = build_battle_payload(ctx, conn, session=bad_session)

                self.assertEqual(len(payload["waves"][0]["enemies"]), 1)
                self.assertEqual(len(payload["party"]), 1)
                self.assertNotIn(99999991, [c["id"] for c in payload["party"][0]["commands"]])
                self.assertNotIn(99999992, payload["party"][0]["evilities"])
                _assert_reference_closure(self, payload)
                joined = "\n".join(payload["warnings"])
                self.assertIn("999999999", joined)
                self.assertIn("88888888", joined)
                self.assertIn("99999991", joined)
                self.assertIn("99999992", joined)
            finally:
                ctx.save.close()


if __name__ == "__main__":
    unittest.main()
