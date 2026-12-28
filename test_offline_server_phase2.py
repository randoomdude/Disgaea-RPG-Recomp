"""Comprehensive unittest suite for Phase 2 Offline Server backend features.

Covers:
1. Decks (DeckChange single/multi, legacy DeckUpdate, validation, leader default, groups, persistence)
2. Equipment & Innocents (grants, exclusive swap, presets, equip detail, remove/replace/sell, locks)
3. Story Viewer (memory/index, memory/read_story, character story idempotency, battle/story, unlock_stories)
4. Battle Loop (stage/info, start/status/reset, seeded drops, AP cost, lose/win/replay, rank/lv/skill,
   missions idempotency, area clear + m_areareward, skip with t_memery_ids typo, authentic skip rules,
   skip_stages, skip_parties)
5. Live HTTP end-to-end & Phase 2 /admin endpoints (HTML zero external URLs, stage search, decks,
   grant, unlock_stories, restart persistence, non-seeding 404/405 checks)

All save DBs and config files live strictly inside tempfile.TemporaryDirectory().
Master SQLite database is opened read-only (mode=ro).
"""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import random
import re
import sqlite3
import tempfile
import threading
import unittest
from urllib.parse import quote

from offline_server import battle_engine
from offline_server.config import ServerConfig, load_config, save_config
from offline_server.gacha_engine import grant_character
from offline_server.handlers import dispatch
from offline_server.master import MasterData
from offline_server.rpc import ApiError, AppContext
from offline_server.save import SaveStore
from offline_server.server import create_server

REPO_ROOT = Path(__file__).resolve().parent
MASTER_DB = REPO_ROOT / ".local" / "database" / "disgaea.sqlite3"

# Shared read-only MasterData loaded once across the suite for speed.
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


def _make_ctx(
    tmp: str | Path,
    cfg: ServerConfig | None = None,
    *,
    seed: int = 42,
    save_name: str = "save.sqlite3",
    config_path: Path | None = None,
    seeded: bool = True,
) -> AppContext:
    cfg = cfg or ServerConfig()
    save = SaveStore(Path(tmp) / save_name, cfg)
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
    return ctx


def _grant_chars(ctx: AppContext, *master_ids: int) -> list[dict]:
    rows = []
    with ctx.save.tx() as (conn, delta):
        for mid in master_ids:
            char, _cmds, _col = grant_character(ctx, conn, delta, mid, level=1)
            rows.append(char)
    return rows


def _grant_gear(
    ctx: AppContext,
    *,
    weapons: tuple[int, ...] = (),
    equipments: tuple[int, ...] = (),
    innocents: tuple[tuple[int, int], ...] = (),
) -> tuple[list[dict], list[dict], list[dict]]:
    ws, es, ins = [], [], []
    with ctx.save.tx() as (conn, delta):
        for wid in weapons:
            ws.append(battle_engine.grant_weapon(ctx, conn, delta, wid))
        for eid in equipments:
            es.append(battle_engine.grant_equipment(ctx, conn, delta, eid))
        for iid, rank in innocents:
            ins.append(battle_engine.grant_innocent(ctx, conn, delta, iid, effect_rank=rank))
    return ws, es, ins


def _http_request(
    port: int,
    method: str,
    path: str,
    body: dict | bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, str, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        hdrs = dict(headers or {})
        raw: bytes | None
        if isinstance(body, dict):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        else:
            raw = body
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type", ""), resp.read()
    finally:
        conn.close()


def _rpc_call(port: int, method: str, params: dict | None = None, req_id: int = 1) -> tuple[int, dict]:
    payload: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    status, _ct, data = _http_request(port, "POST", "/api/v1", payload)
    return status, json.loads(data.decode("utf-8"))


class _RunningServer:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx
        self.server = create_server(ctx, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_RunningServer":
        self.thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class TestDecks(unittest.TestCase):
    def test_deck_change_single_and_multi_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                c1, c2, c3 = _grant_chars(ctx, 1, 2, 6)

                # Single DeckChange with flat charaIdList and nested t_memory_ids_list.
                res = dispatch(
                    ctx,
                    "player/update_deck",
                    {
                        "selectDeckNo": 2,
                        "charaIdList": [c1["id"], c2["id"], 0, 0, 0],
                        "names": ["Alpha"],
                        "t_memory_ids_list": [[10, 20]],
                    },
                )
                self.assertEqual(res["after_t_status"]["deck_no"], 2)
                self.assertEqual(len(res["after_t_decks"]), 1)
                d2 = res["after_t_decks"][0]
                self.assertEqual(d2["deck_no"], 2)
                self.assertEqual(d2["name"], "Alpha")
                self.assertEqual([d2["pos1"], d2["pos2"], d2["pos3"]], [c1["id"], c2["id"], 0])
                self.assertEqual(d2["leader_t_character_id"], c1["id"])
                self.assertEqual(d2["leader_m_character_id"], c1["m_character_id"])
                self.assertEqual(d2["t_memory_ids"], [10, 20])

                # Single DeckChange also accepts flat integer list for t_memory_ids_list.
                res_flat = dispatch(
                    ctx,
                    "player/update_deck",
                    {
                        "selectDeckNo": 3,
                        "charaIdList": [0, c2["id"], c3["id"]],
                        "names": ["Beta"],
                        "t_memory_ids_list": [30, 40],
                    },
                )
                d3 = res_flat["after_t_decks"][0]
                self.assertEqual(d3["deck_no"], 3)
                # Leader defaults to first non-zero party member when omitted.
                self.assertEqual(d3["leader_t_character_id"], c2["id"])
                self.assertEqual(d3["leader_m_character_id"], c2["m_character_id"])
                self.assertEqual(d3["t_memory_ids"], [30, 40])

                # Multi DeckChange format.
                multi = dispatch(
                    ctx,
                    "player/update_deck",
                    {
                        "selectDeckNo": 1,
                        "charaIdList": [[c1["id"], c3["id"]], [c2["id"]]],
                        "names": ["Main", "Sub"],
                        "t_memory_ids_list": [[1], [2]],
                    },
                )
                self.assertEqual(multi["after_t_status"]["deck_no"], 1)
                self.assertEqual(len(multi["after_t_decks"]), 2)
                by_no = {d["deck_no"]: d for d in multi["after_t_decks"]}
                self.assertEqual(by_no[1]["name"], "Main")
                self.assertEqual(by_no[1]["pos1"], c1["id"])
                self.assertEqual(by_no[1]["pos2"], c3["id"])
                self.assertEqual(by_no[1]["t_memory_ids"], [1])
                self.assertEqual(by_no[2]["name"], "Sub")
                self.assertEqual(by_no[2]["pos1"], c2["id"])
                self.assertEqual(by_no[2]["t_memory_ids"], [2])
            finally:
                ctx.save.close()

    def test_legacy_deck_update_leader_default_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            save_path = Path(tmp) / "save.sqlite3"
            ctx = _make_ctx(tmp, save_name="save.sqlite3")
            try:
                c1, c2 = _grant_chars(ctx, 1, 2)

                # Legacy DeckUpdate list format with pos1..pos5 and omitted leader.
                res = dispatch(
                    ctx,
                    "player/update_deck",
                    {
                        "deck_data": [
                            {
                                "deck_no": 4,
                                "name": "LegacyList",
                                "pos1": c1["id"],
                                "pos2": c2["id"],
                                "t_memory_ids": [5],
                            }
                        ]
                    },
                )
                d4 = res["after_t_decks"][0]
                self.assertEqual(d4["deck_no"], 4)
                self.assertEqual(d4["name"], "LegacyList")
                self.assertEqual(d4["leader_t_character_id"], c1["id"])
                self.assertEqual(d4["leader_m_character_id"], c1["m_character_id"])
                self.assertEqual(res["after_t_status"]["deck_no"], 4)

                # Legacy DeckUpdate single dict format with explicit leader.
                res_one = dispatch(
                    ctx,
                    "player/update_deck",
                    {
                        "deck_data": {
                            "deck_no": 5,
                            "name": "LegacyDict",
                            "t_character_ids": [c1["id"], c2["id"]],
                            "leader_t_character_id": c2["id"],
                        }
                    },
                )
                d5 = res_one["after_t_decks"][0]
                self.assertEqual(d5["leader_t_character_id"], c2["id"])
                self.assertEqual(d5["leader_m_character_id"], c2["m_character_id"])

                # Deck group update.
                grp = dispatch(
                    ctx,
                    "player/update_deck_group",
                    {"deck_group_no": 2, "name": "Story Group"},
                )
                self.assertEqual(grp["after_t_deck_group"]["deck_group_no"], 2)
                self.assertEqual(grp["after_t_deck_group"]["name"], "Story Group")
            finally:
                ctx.save.close()

            # Reopen SaveStore and confirm persistence.
            store2 = SaveStore(save_path, ServerConfig())
            try:
                with store2.tx() as (conn, _delta):
                    d4_re = store2.get_deck(conn, 4)
                    d5_re = store2.get_deck(conn, 5)
                    groups = {g["deck_group_no"]: g["name"] for g in store2.get_deck_groups(conn)}
                self.assertEqual(d4_re["name"], "LegacyList")
                self.assertEqual([d4_re["pos1"], d4_re["pos2"]], [c1["id"], c2["id"]])
                self.assertEqual(d4_re["t_memory_ids"], [5])
                self.assertEqual(d5_re["leader_t_character_id"], c2["id"])
                self.assertEqual(groups[2], "Story Group")
            finally:
                store2.close()

    def test_deck_validation_rejects_bad_inputs_with_400(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                c1, c2, c3, c4, c5, c6 = _grant_chars(ctx, 1, 2, 6, 7, 8, 1)

                cases = [
                    # Duplicate characters (DeckChange)
                    {"selectDeckNo": 1, "charaIdList": [c1["id"], c1["id"]]},
                    # Duplicate characters (legacy DeckUpdate)
                    {"deck_data": [{"deck_no": 1, "t_character_ids": [c1["id"], c1["id"]]}]},
                    # Unowned character
                    {"selectDeckNo": 1, "charaIdList": [999999]},
                    # More than 5 slots
                    {
                        "selectDeckNo": 1,
                        "charaIdList": [c1["id"], c2["id"], c3["id"], c4["id"], c5["id"], c6["id"]],
                    },
                    # Leader not in party
                    {
                        "deck_data": [
                            {
                                "deck_no": 1,
                                "t_character_ids": [c1["id"]],
                                "leader_t_character_id": c2["id"],
                            }
                        ]
                    },
                    # Invalid deck number
                    {"selectDeckNo": 999, "charaIdList": [c1["id"]]},
                    # Missing selected deck on single DeckChange
                    {"charaIdList": [c1["id"]]},
                ]
                for payload in cases:
                    with self.assertRaises(ApiError, msg=str(payload)) as cm:
                        dispatch(ctx, "player/update_deck", payload)
                    self.assertEqual(cm.exception.status, 400)

                # Invalid deck group name / number
                for payload in (
                    {"deck_group_no": 1, "name": "   "},
                    {"deck_group_no": 0, "name": "Bad"},
                    {"deck_group_no": 101, "name": "TooHigh"},
                    {"deck_group_no": 1, "name": "x" * 33},
                ):
                    with self.assertRaises(ApiError, msg=str(payload)) as cm:
                        dispatch(ctx, "player/update_deck_group", payload)
                    self.assertEqual(cm.exception.status, 400)
            finally:
                ctx.save.close()


class TestEquipmentAndInnocents(unittest.TestCase):
    def test_grants_exclusive_swap_and_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                c1, c2 = _grant_chars(ctx, 1, 2)
                (w1, w2), (e1, e2, e3), (in1, in2) = _grant_gear(
                    ctx,
                    weapons=(10001, 10001),
                    equipments=(10001, 10001, 10001),
                    innocents=((1, 1), (1, 2)),
                )
                self.assertEqual(w1["m_weapon_id"], 10001)
                self.assertEqual(e1["m_equipment_id"], 10001)
                self.assertEqual(in1["m_innocent_id"], 1)
                self.assertTrue(in1["effect_values"])
                self.assertEqual(in1["effect_values"][0], 1.5)

                # Equip w1 + e1 + e2 onto char A.
                r1 = dispatch(
                    ctx,
                    "player/change_chara_equipment",
                    {
                        "t_character_id": c1["id"],
                        "set_weapon_id_list": [w1["id"]],
                        "set_equipment_id_list": [e1["id"], e2["id"]],
                    },
                )
                self.assertTrue(r1["t_weapons"])
                self.assertEqual(len(r1["t_equipments"]), 2)

                # Exclusive swap: move w1 and e1 from char A to char B.
                dispatch(
                    ctx,
                    "player/change_chara_equipment",
                    {
                        "t_character_id": c2["id"],
                        "set_weapon_id_list": [w1["id"]],
                        "set_equipment_id_list": [e1["id"]],
                    },
                )
                with ctx.save.tx() as (conn, _delta):
                    w1_now = ctx.save.get_weapon(conn, w1["id"])
                    e1_now = ctx.save.get_equipment(conn, e1["id"])
                    e2_now = ctx.save.get_equipment(conn, e2["id"])
                    c1_weapons = [w for w in ctx.save.get_weapons(conn) if w["set_chara_id"] == c1["id"]]
                self.assertEqual((w1_now["set_chara_id"], w1_now["set_no"]), (c2["id"], 1))
                self.assertEqual((e1_now["set_chara_id"], e1_now["set_no"]), (c2["id"], 1))
                # e2 was not moved, so char A keeps e2 while losing w1 and e1.
                self.assertEqual(e2_now["set_chara_id"], c1["id"])
                self.assertEqual(c1_weapons, [])

                # Invalid counts and unowned item rejected with 400.
                for bad in (
                    {"t_character_id": c1["id"], "set_weapon_id_list": [w1["id"], w2["id"]]},
                    {"t_character_id": c1["id"], "set_equipment_id_list": [e1["id"], e2["id"], e3["id"], 999]},
                    {"t_character_id": c1["id"], "set_weapon_id_list": [999999]},
                ):
                    with self.assertRaises(ApiError) as cm:
                        dispatch(ctx, "player/change_chara_equipment", bad)
                    self.assertEqual(cm.exception.status, 400)

                # Setup deck 1 with [c1, c2] and save equipment preset swapping w1->c1, w2->c2.
                dispatch(
                    ctx,
                    "player/update_deck",
                    {"selectDeckNo": 1, "charaIdList": [c1["id"], c2["id"]]},
                )
                p1 = dispatch(
                    ctx,
                    "weapon_equipment/update_equipment_deck",
                    {
                        "equipment_deck_no": 1,
                        "name": "Raid Preset",
                        "character_position": 1,
                        "deck_no": 1,
                        "t_character_id": c1["id"],
                        "t_weapon_ids": [w1["id"]],
                        "t_equipment_ids1": [e1["id"]],
                        "t_equipment_ids2": [e2["id"]],
                        "t_equipment_ids3": [],
                    },
                )
                self.assertEqual(p1["after_t_equipment_decks"][0]["name"], "Raid Preset")
                dispatch(
                    ctx,
                    "weapon_equipment/update_equipment_deck",
                    {
                        "equipment_deck_no": 1,
                        "character_position": 2,
                        "deck_no": 1,
                        "t_character_id": c2["id"],
                        "t_weapon_ids": [0, w2["id"]],
                        "t_equipment_ids1": [0, e3["id"]],
                        "t_equipment_ids2": [],
                        "t_equipment_ids3": [],
                    },
                )

                # Apply preset atomically swaps ownership cleanly.
                applied = dispatch(
                    ctx,
                    "weapon_equipment/change_deck_equipments",
                    {"deck_no": 1, "equipment_deck_no": 1},
                )
                self.assertEqual(len(applied["after_t_characters"]), 2)
                with ctx.save.tx() as (conn, _delta):
                    self.assertEqual(ctx.save.get_weapon(conn, w1["id"])["set_chara_id"], c1["id"])
                    self.assertEqual(ctx.save.get_weapon(conn, w2["id"])["set_chara_id"], c2["id"])
                    self.assertEqual(ctx.save.get_equipment(conn, e1["id"])["set_chara_id"], c1["id"])
                    self.assertEqual(ctx.save.get_equipment(conn, e2["id"])["set_chara_id"], c1["id"])
                    self.assertEqual(ctx.save.get_equipment(conn, e3["id"])["set_chara_id"], c2["id"])
            finally:
                ctx.save.close()

    def test_equip_detail_and_innocent_remove_replace_sell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                (w1,), (e1,), (in_locked, in_free, in_sell) = _grant_gear(
                    ctx,
                    weapons=(10001,),
                    equipments=(10001,),
                    innocents=((1, 1), (1, 2), (1, 3)),
                )

                # update_equip_detail on weapon (equip_type=1)
                dw = dispatch(
                    ctx,
                    "player/update_equip_detail",
                    {
                        "equip_type": 1,
                        "t_equip_id": w1["id"],
                        "lock_flg": 1,
                        "innocent_auto_obey_flg": 1,
                        "change_innocent_list": [
                            {"t_innocent_id": in_free["id"], "place_no": 1},
                            {"t_innocent_id": in_locked["id"], "place_no": 2},
                        ],
                    },
                )
                self.assertIsNotNone(dw["t_weapon"])
                self.assertIsNone(dw["t_equipment"])
                self.assertEqual(dw["t_weapon"]["lock_flg"], 1)
                self.assertEqual(dw["t_weapon"]["innocent_auto_obey_flg"], 1)
                self.assertEqual(len(dw["t_innocents"]), 2)

                # update_equip_detail on equipment (equip_type=2)
                de = dispatch(
                    ctx,
                    "player/update_equip_detail",
                    {
                        "equip_type": 2,
                        "t_equip_id": e1["id"],
                        "lock_flg": 1,
                        "innocent_auto_obey_flg": 0,
                        "change_innocent_list": [{"t_innocent_id": in_free["id"], "place_no": 1}],
                    },
                )
                self.assertIsNone(de["t_weapon"])
                self.assertIsNotNone(de["t_equipment"])
                self.assertEqual(de["t_equipment"]["lock_flg"], 1)
                self.assertEqual(de["t_innocents"][0]["place"], 2)
                self.assertEqual(de["t_innocents"][0]["place_id"], e1["id"])
                self.assertEqual(de["t_innocents"][0]["place_no"], 1)

                # Invalid flag rejected with 400.
                with self.assertRaises(ApiError) as cm:
                    dispatch(
                        ctx,
                        "player/update_equip_detail",
                        {"equip_type": 1, "t_equip_id": w1["id"], "lock_flg": 2},
                    )
                self.assertEqual(cm.exception.status, 400)

                # equip_type=3 also maps to weapon; equip_type=4 maps to equipment.
                dw3 = dispatch(
                    ctx,
                    "player/update_equip_detail",
                    {"equip_type": 3, "t_equip_id": w1["id"], "lock_flg": 1},
                )
                self.assertIsNotNone(dw3["t_weapon"])
                self.assertIsNone(dw3["t_equipment"])
                de4 = dispatch(
                    ctx,
                    "player/update_equip_detail",
                    {"equip_type": 4, "t_equip_id": e1["id"], "lock_flg": 1},
                )
                self.assertIsNone(de4["t_weapon"])
                self.assertIsNotNone(de4["t_equipment"])

                # innocent/replace moves unlocked innocent to weapon.
                rep = dispatch(
                    ctx,
                    "innocent/replace",
                    {
                        "change_innocent_list": [
                            {
                                "t_innocent_id": in_free["id"],
                                "place": 1,
                                "place_id": w1["id"],
                                "place_no": 1,
                            }
                        ]
                    },
                )
                self.assertEqual(rep["after_t_innocents"][0]["place"], 1)
                self.assertEqual(rep["after_t_innocents"][0]["place_id"], w1["id"])

                # Lock in_locked in DB and verify replace + sell reject with 400.
                with ctx.save.tx() as (conn, delta):
                    ctx.save.update_innocent(conn, delta, in_locked["id"], lock_flg=1)
                    hl_before = ctx.save.get_item(conn, 101)["num"]

                with self.assertRaises(ApiError) as cm:
                    dispatch(
                        ctx,
                        "innocent/replace",
                        {
                            "t_innocent_id": in_locked["id"],
                            "place": 2,
                            "place_id": e1["id"],
                            "place_no": 1,
                        },
                    )
                self.assertEqual(cm.exception.status, 400)

                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "innocent/sell", {"t_innocent_ids": [in_locked["id"], in_sell["id"]]})
                self.assertEqual(cm.exception.status, 400)

                # Verify failed sell rolled back completely (in_sell still exists, HL unchanged).
                with ctx.save.tx() as (conn, _delta):
                    self.assertIsNotNone(ctx.save.get_innocent(conn, in_sell["id"]))
                    self.assertEqual(ctx.save.get_item(conn, 101)["num"], hl_before)

                # innocent/remove now enforces lock protection consistently with replace/sell.
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "innocent/remove", {"t_innocent_ids": [in_locked["id"]]})
                self.assertEqual(cm.exception.status, 400)

                # innocent/remove succeeds on unlocked innocent and clears placement.
                rem = dispatch(ctx, "innocent/remove", {"t_innocent_ids": [in_free["id"]]})
                self.assertEqual(rem["remove_innocent_ids"], [in_free["id"]])
                self.assertEqual(rem["after_t_innocents"][0]["place"], 0)
                self.assertEqual(rem["after_t_innocents"][0]["place_id"], 0)
                self.assertEqual(rem["after_t_innocents"][0]["place_no"], 0)

                # innocent/sell sells unlocked innocents (rank 2 + rank 3 -> 200 + 300 = 500 HL).
                sold = dispatch(
                    ctx,
                    "innocent/sell",
                    {"t_innocent_ids": [in_free["id"], in_sell["id"]]},
                )
                self.assertEqual(sold["remove_innocent_ids"], [in_free["id"], in_sell["id"]])
                self.assertEqual(
                    sold["after_t_data"]["remove_innocent_ids"],
                    [in_free["id"], in_sell["id"]],
                )
                with ctx.save.tx() as (conn, _delta):
                    self.assertIsNone(ctx.save.get_innocent(conn, in_free["id"]))
                    self.assertIsNone(ctx.save.get_innocent(conn, in_sell["id"]))
                    self.assertIsNotNone(ctx.save.get_innocent(conn, in_locked["id"]))
                    self.assertEqual(ctx.save.get_item(conn, 101)["num"], hl_before + 500)
            finally:
                ctx.save.close()


class TestStoryViewer(unittest.TestCase):
    def test_memory_index_and_read_story_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                self.assertEqual(dispatch(ctx, "memory/index", {})["t_memories"], [])

                r1 = dispatch(ctx, "memory/read_story", {"id": 1, "m_story_id": 1001001})
                self.assertEqual(r1["t_memories"][0]["m_memory_id"], 1)
                self.assertEqual(r1["t_memories"][0]["read_m_story_ids"], [1001001])

                # Repeat read is idempotent (no duplicate).
                r2 = dispatch(ctx, "memory/read_story", {"id": 1, "m_story_id": 1001001})
                self.assertEqual(r2["t_memories"][0]["read_m_story_ids"], [1001001])

                # Second story appends cleanly.
                r3 = dispatch(ctx, "memory/read_story", {"id": 1, "m_story_id": 1001002})
                self.assertEqual(r3["t_memories"][0]["read_m_story_ids"], [1001001, 1001002])

                idx = dispatch(ctx, "memory/index", {})
                self.assertEqual(len(idx["t_memories"]), 1)
                self.assertEqual(idx["t_memories"][0]["read_m_story_ids"], [1001001, 1001002])

                # Reject unknown memory and mismatched story for memory.
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "memory/read_story", {"id": 999999, "m_story_id": 1001001})
                self.assertEqual(cm.exception.status, 400)
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "memory/read_story", {"id": 1, "m_story_id": 1002001})
                self.assertEqual(cm.exception.status, 400)
            finally:
                ctx.save.close()

    def test_character_story_reward_granted_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                story = ctx.master.character_stories[1]
                self.assertEqual(story["present_type"], 1)
                self.assertEqual(story["present_id"], 201)
                self.assertEqual(story["present_num"], 20)

                r1 = dispatch(ctx, "player/update_character_story", {"m_character_story_id": 1, "no": 1})
                self.assertEqual(r1["after_t_character_collections"][0]["story_status"], [1])
                with ctx.save.tx() as (conn, _delta):
                    item_after_first = ctx.save.get_item(conn, 201)["num"]
                self.assertEqual(item_after_first, 20)

                # Repeat read must NOT double-grant reward.
                r2 = dispatch(ctx, "player/update_character_story", {"m_character_story_id": 1, "no": 1})
                self.assertEqual(r2["after_t_character_collections"][0]["story_status"], [1])
                self.assertEqual(r2["after_t_data"]["items"], [])
                with ctx.save.tx() as (conn, _delta):
                    self.assertEqual(ctx.save.get_item(conn, 201)["num"], 20)
            finally:
                ctx.save.close()

    def test_battle_story_stage_101101_and_unlock_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                res = dispatch(ctx, "battle/story", {"m_stage_id": 101101})
                self.assertEqual(res["m_stage_id"], 101101)
                self.assertEqual(res["m_story_id"], 111)
                self.assertEqual(res["clear_stages"][0]["clear_flg"], 1)
                self.assertEqual(res["clear_stages"][0]["clear_num"], 1)
                self.assertEqual(res["after_t_stage_current"]["current_id"], 101101)

                # Combat stage rejected by battle/story.
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/story", {"m_stage_id": 100101})
                self.assertEqual(cm.exception.status, 400)

                # Unlock all stories via /admin/unlock_stories (direct SaveStore + HTTP covered below).
                expected_stages = len(ctx.master.all_story_stages())
                expected_memories = len(ctx.master.memory_stories)
                with ctx.save.tx() as (conn, delta):
                    summary = ctx.save.unlock_all_stories(conn, delta, ctx.master)
                self.assertEqual(summary["stages"], expected_stages)
                self.assertEqual(summary["memories"], expected_memories)
                self.assertGreater(summary["areas"], 0)
                self.assertGreater(summary["episodes"], 0)
                self.assertGreater(summary["memory_stories"], 0)

                memories = dispatch(ctx, "memory/index", {})["t_memories"]
                self.assertEqual(len(memories), expected_memories)
                with ctx.save.tx() as (conn, _delta):
                    cleared = ctx.save.get_clear_stages(conn)
                    clear_areas = ctx.save.get_clear_areas(conn, 1)
                    clear_eps = ctx.save.get_clear_episodes(conn, 1)
                self.assertEqual(len(cleared), expected_stages)
                self.assertTrue(clear_areas and clear_areas["m_area_ids"])
                self.assertTrue(clear_eps and clear_eps["m_episode_ids"])
            finally:
                ctx.save.close()


class TestBattleLoop(unittest.TestCase):
    def test_stage_info_100101(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                info = dispatch(ctx, "stage/info", {"m_stage_id": 100101})
                self.assertEqual(info["stage"]["id"], 100101)
                self.assertEqual(len(info["wave_enemy_group"]), 3)
                positions = sum(len(g["positions"]) for g in info["wave_enemy_group"])
                self.assertEqual(positions, 15)
                self.assertEqual(len(info["stage_mission"]), 3)
            finally:
                ctx.save.close()

    def test_start_determinism_ap_cost_duplicate_status_and_reset(self) -> None:
        # Seeded pre-rolled drops & HL match across two fresh saves.
        rolls = []
        for idx in range(2):
            with tempfile.TemporaryDirectory() as tmp:
                cfg = ServerConfig().apply_patch({"battle": {"drop_multiplier": 5.0}})
                ctx = _make_ctx(tmp, cfg, seed=12345, save_name=f"b{idx}.sqlite3")
                try:
                    c1, = _grant_chars(ctx, 1)
                    st = dispatch(
                        ctx,
                        "battle/start",
                        {"m_stage_id": 100101, "t_character_ids": [c1["id"]]},
                    )
                    rolls.append((
                        st["pre_rolled_hl"],
                        st["reward_wave"],
                        st["reward_no"],
                        st["reward_type"],
                        st["reward_id"],
                        st["reward_num"],
                        st["reward_rarity"],
                    ))
                finally:
                    ctx.save.close()
        self.assertEqual(rolls[0], rolls[1])
        self.assertGreater(rolls[0][0], 0)
        self.assertTrue(rolls[0][4], "Expected non-empty drops at 5x drop_multiplier")

        # AP deduction, insufficient AP, duplicate active session, status & reset.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServerConfig().apply_patch({
                "player": {"act_max": 15},
                "battle": {"ap_cost": "authentic"},
            })
            ctx = _make_ctx(tmp, cfg, seed=7)
            try:
                c1, = _grant_chars(ctx, 1)
                self.assertFalse(dispatch(ctx, "battle/status", {})["active"])

                started = dispatch(
                    ctx,
                    "battle/start",
                    {"m_stage_id": 100101, "t_character_ids": [c1["id"]]},
                )
                self.assertEqual(started["t_status"]["act"], 5)  # 15 - 10

                status = dispatch(ctx, "battle/status", {})
                self.assertTrue(status["active"])
                self.assertEqual(status["session"]["m_stage_id"], 100101)

                # Duplicate active session rejected.
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/start", {"m_stage_id": 100101, "t_character_ids": [c1["id"]]})
                self.assertEqual(cm.exception.status, 400)

                # Reset abandons session.
                rst = dispatch(ctx, "battle/reset", {})
                self.assertTrue(rst["reset"])
                self.assertFalse(dispatch(ctx, "battle/status", {})["active"])

                # Now AP=5 < stage act=10 -> rejected with 400.
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/start", {"m_stage_id": 100101, "t_character_ids": [c1["id"]]})
                self.assertEqual(cm.exception.status, 400)
            finally:
                ctx.save.close()

    def test_end_lose_replay_win_level_skill_drops_missions_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServerConfig().apply_patch({
                "battle": {"exp_multiplier": 10.0, "hl_per_exp": 10, "drop_multiplier": 5.0},
            })
            ctx = _make_ctx(tmp, cfg, seed=99)
            try:
                c1, = _grant_chars(ctx, 1)

                # 1) Lose (result=1) -> lose_num=1, zero rewards, closes session.
                with ctx.save.tx() as (conn, _delta):
                    hl_init = ctx.save.get_item(conn, 101)["num"]
                dispatch(ctx, "battle/start", {"m_stage_id": 100101, "t_character_ids": [c1["id"]]})
                lose = dispatch(ctx, "battle/end", {"m_stage_id": 100101, "result": 1})
                self.assertEqual(lose["player_exp"], 0)
                self.assertEqual(lose["drop_result"]["hl"], 0)
                self.assertEqual(lose["drop_result"]["drop_list"], [])
                self.assertEqual(lose["clear_stages"][0]["lose_num"], 1)
                self.assertEqual(lose["clear_stages"][0]["clear_flg"], 0)
                self.assertIsNone(lose["after_t_stage_current"])
                with ctx.save.tx() as (conn, _delta):
                    self.assertEqual(ctx.save.get_item(conn, 101)["num"], hl_init)

                # Replay of ended session rejected with 400.
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/end", {"m_stage_id": 100101, "result": 2})
                self.assertEqual(cm.exception.status, 400)

                # Stage mismatch on active battle rejected with 400.
                dispatch(ctx, "battle/start", {"m_stage_id": 100101, "t_character_ids": [c1["id"]]})
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/end", {"m_stage_id": 100102, "result": 2})
                self.assertEqual(cm.exception.status, 400)
                self.assertTrue(dispatch(ctx, "battle/reset", {})["reset"])
                self.assertFalse(dispatch(ctx, "battle/reset", {})["reset"])

                # 2) Win (result=2) -> rank up, level up to >=50, learn skill 3000012, drops, HL, missions.
                st = dispatch(ctx, "battle/start", {"m_stage_id": 100101, "t_character_ids": [c1["id"]]})
                expected_hl = max(st["pre_rolled_hl"], 100 * 10)  # exp=10 * 10 = 100
                expected_drops = list(zip(
                    st["reward_type"], st["reward_id"], st["reward_num"], st["reward_rarity"]
                ))
                win = dispatch(
                    ctx,
                    "battle/end",
                    {
                        "m_stage_id": 100101,
                        "result": 2,
                        "battle_exp_data": [{"t_character_id": c1["id"], "exp": 120}],
                        "common_battle_result": {"stage_mission": [1, 1, 1]},
                    },
                )
                self.assertEqual(win["player_exp"], 100)
                # m_playerrank: rank 3 needs 80 exp_total, so 100 -> rank >= 3.
                self.assertGreaterEqual(win["after_t_status"]["rank"], 3)
                # m_characterlevel: lv 50 needs 107 exp_total, so 120 -> lv >= 50 & learns 3000012.
                char_after = win["after_t_characters"][0]
                self.assertGreaterEqual(char_after["lv"], 50)
                self.assertEqual(char_after["m_command_id_2"], 3000012)
                self.assertIn(3000012, [lc["command_id"] for lc in win["learning_commands"]])
                self.assertEqual(win["drop_result"]["hl"], expected_hl)

                # Verify exact pre-rolled drops are included (plus 3 mission rewards of item 201 x25).
                mission_rewards = [(1, 201, 25, 0)] * 3
                actual_drops = [
                    (d["type"], d["id"], d["num"], d["rarity"])
                    for d in win["drop_result"]["drop_list"]
                ]
                self.assertEqual(sorted(actual_drops), sorted(expected_drops + mission_rewards))
                self.assertEqual(win["stage_mission_before"], [0, 0, 0])
                self.assertEqual(win["stage_mission_after"], [1, 1, 1])
                self.assertEqual(win["clear_stages"][0]["clear_flg"], 1)
                self.assertEqual(win["clear_stages"][0]["clear_num"], 1)
                self.assertEqual(win["after_t_stage_current"]["current_id"], 100101)
                self.assertEqual(win["after_t_record"]["kill_enemy_total"], 15)

                with ctx.save.tx() as (conn, _delta):
                    item201_after_first = ctx.save.get_item(conn, 201)["num"]
                    self.assertEqual(ctx.save.get_item(conn, 101)["num"], hl_init + expected_hl)
                    cmd_ids = {r["m_command_id"] for r in ctx.save.get_character_commands(conn, c1["id"])}
                self.assertIn(3000012, cmd_ids)

                # 3) Second clear with same missions -> NO double grant of mission rewards!
                dispatch(ctx, "battle/start", {"m_stage_id": 100101, "t_character_ids": [c1["id"]]})
                win2 = dispatch(
                    ctx,
                    "battle/end",
                    {
                        "m_stage_id": 100101,
                        "result": 2,
                        "common_battle_result": {"stage_mission": [1, 1, 1]},
                    },
                )
                self.assertEqual(win2["stage_mission_before"], [1, 1, 1])
                self.assertEqual(win2["stage_mission_after"], [1, 1, 1])
                self.assertEqual(win2["clear_stages"][0]["clear_num"], 2)
                with ctx.save.tx() as (conn, _delta):
                    item201_after_second = ctx.save.get_item(conn, 201)["num"]
                # Stage 100101 enemies don't drop item 201, so balance must stay identical.
                self.assertEqual(item201_after_second, item201_after_first)
            finally:
                ctx.save.close()

    def test_area_clear_and_m_areareward_granted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=21)
            try:
                c1, = _grant_chars(ctx, 1)
                # Area 11 rank-1 has 3 story stages (101101, 101104, 101106) and 3 combat stages (101102, 101103, 101105).
                # m_areareward[11] grants item 201 x 50 once all 6 rank-1 stages are cleared.
                for sid in (101101, 101104, 101106):
                    r = dispatch(ctx, "battle/story", {"m_stage_id": sid})
                    self.assertEqual(r["clear_m_area_id"], 0)
                for sid in (101102, 101103):
                    dispatch(ctx, "battle/start", {"m_stage_id": sid, "t_character_ids": [c1["id"]]})
                    r = dispatch(ctx, "battle/end", {"m_stage_id": sid, "result": 2})
                    self.assertEqual(r["clear_m_area_id"], 0)

                dispatch(ctx, "battle/start", {"m_stage_id": 101105, "t_character_ids": [c1["id"]]})
                final = dispatch(ctx, "battle/end", {"m_stage_id": 101105, "result": 2})
                self.assertEqual(final["clear_m_area_id"], 11)
                self.assertIn(11, final["clear_areas"]["m_area_ids"])
                reward_tuples = [
                    (d["type"], d["id"], d["num"]) for d in final["drop_result"]["drop_list"]
                ]
                self.assertIn((1, 201, 50), reward_tuples)
                with ctx.save.tx() as (conn, _delta):
                    self.assertGreaterEqual(ctx.save.get_item(conn, 201)["num"], 50)
            finally:
                ctx.save.close()

    def test_skip_typo_authentic_rules_skip_stages_and_skip_parties(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=33)
            try:
                c1, = _grant_chars(ctx, 1)

                # trust_client mode allows skipping 5010101 with client typo "t_memery_ids".
                res = dispatch(
                    ctx,
                    "battle/skip",
                    {
                        "m_stage_id": 5010101,
                        "skip_num": 2,
                        "t_character_ids": [c1["id"]],
                        "t_memery_ids": [1, 2],
                    },
                )
                self.assertEqual(res["skip_num"], 2)
                self.assertEqual(res["clear_stages"][0]["clear_num"], 2)
                self.assertEqual(res["player_exp"], 20)  # 10 exp * 2

                # skip_parties records the party for stage 5010101.
                parties = dispatch(ctx, "battle/skip_parties", {})["skip_parties"]
                self.assertEqual(len(parties), 1)
                self.assertEqual(parties[0]["m_stage_id"], 5010101)
                self.assertEqual(parties[0]["m_character_id1"], c1["m_character_id"])

                # skip_stages skips multiple stages in one call.
                multi = dispatch(
                    ctx,
                    "battle/skip_stages",
                    {"m_stage_ids": [5010101, 100101], "t_character_ids": [c1["id"]]},
                )
                self.assertEqual(len(multi["results"]), 2)

                # Invalid skip_stages sizes rejected.
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/skip_stages", {"m_stage_ids": []})
                self.assertEqual(cm.exception.status, 400)
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/skip_stages", {"m_stage_ids": [5010101] * 51})
                self.assertEqual(cm.exception.status, 400)
            finally:
                ctx.save.close()

        # Authentic mode enforces skip_flg == 1 AND prior clear.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServerConfig().apply_patch({
                "battle": {"mode": "authentic", "ap_cost": "authentic"},
                "player": {"act_max": 100},
            })
            ctx = _make_ctx(tmp, cfg, seed=44)
            try:
                c1, = _grant_chars(ctx, 1)

                # Uncleared 5010101 (skip_flg=1) rejected.
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/skip", {"m_stage_id": 5010101, "t_character_ids": [c1["id"]]})
                self.assertEqual(cm.exception.status, 400)

                # Clear 5010101 and 100101 once each.
                for sid in (5010101, 100101):
                    dispatch(ctx, "battle/start", {"m_stage_id": sid, "t_character_ids": [c1["id"]]})
                    dispatch(ctx, "battle/end", {"m_stage_id": sid, "result": 2})

                # Cleared 100101 has skip_flg=0 -> still rejected!
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/skip", {"m_stage_id": 100101, "t_character_ids": [c1["id"]]})
                self.assertEqual(cm.exception.status, 400)

                # Cleared 5010101 has skip_flg=1 -> succeeds and deducts AP (act=20).
                with ctx.save.tx() as (conn, _delta):
                    act_before = ctx.save.get_status(conn)["act"]
                ok = dispatch(
                    ctx,
                    "battle/skip",
                    {
                        "m_stage_id": 5010101,
                        "skip_num": 1,
                        "t_character_ids": [c1["id"]],
                        "t_memery_ids": [1],
                    },
                )
                self.assertEqual(ok["skip_num"], 1)
                self.assertEqual(ok["after_t_status"]["act"], act_before - 20)
            finally:
                ctx.save.close()


class TestLiveHttpPhase2AndAdmin(unittest.TestCase):
    def test_admin_html_no_external_urls_and_non_seeding_404_405(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Deliberately unseeded SaveStore!
            ctx = _make_ctx(tmp, seeded=False)
            try:
                with _RunningServer(ctx) as srv:
                    port = srv.port

                    st, ct, body = _http_request(port, "GET", "/admin")
                    self.assertEqual(st, 200)
                    self.assertIn("text/html", ct)
                    page = body.decode("utf-8")
                    self.assertIn("Decks and stories", page)
                    self.assertIsNone(
                        re.search(r"https?://", page, re.IGNORECASE),
                        "Admin HTML must not contain external http:// or https:// URLs",
                    )

                    # Stage search with Japanese query does not seed.
                    st, _ct, body = _http_request(port, "GET", "/admin/stages?q=" + quote("魔界"))
                    self.assertEqual(st, 200)
                    stages = json.loads(body)
                    self.assertEqual(stages["total"], 278)
                    self.assertEqual(len(stages["stages"]), 50)
                    self.assertTrue(all("魔界" in s["name"] for s in stages["stages"]))

                    # 404 unknown route & 405 wrong methods must NOT seed the save DB.
                    st, _ct, _b = _http_request(port, "GET", "/admin/nonexistent")
                    self.assertEqual(st, 404)
                    for method, path in (
                        ("POST", "/admin/decks"),
                        ("GET", "/admin/unlock_stories"),
                        ("POST", "/admin/stages"),
                    ):
                        st, _ct, _b = _http_request(port, method, path)
                        self.assertEqual(st, 405, f"{method} {path}")

                # Confirm save DB is still unseeded.
                with ctx.save.tx() as (conn, _delta):
                    self.assertIsNone(ctx.save.get_profile(conn))
            finally:
                ctx.save.close()

    def test_full_phase2_live_http_flow_and_restart_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "server_config.json"
            save_path = Path(tmp) / "save.sqlite3"
            cfg = ServerConfig()
            save_config(cfg, cfg_path)

            ctx = _make_ctx(tmp, load_config(cfg_path), seed=77, save_name="save.sqlite3", config_path=cfg_path)
            saved_ids: dict[str, int] = {}
            try:
                with _RunningServer(ctx) as srv:
                    port = srv.port

                    # Boot and grant characters via gacha.
                    st, r = _rpc_call(port, "player/add", {}, 1)
                    self.assertEqual(st, 200)
                    st, r = _rpc_call(port, "gacha/do", {"m_gacha_id": 100001, "num": 10}, 2)
                    self.assertEqual(st, 200)
                    chars = r["result"]["after_t_characters"]
                    saved_ids["c1"] = chars[0]["id"]
                    saved_ids["c2"] = chars[1]["id"]

                    # POST /admin/grant weapon, equipment, innocent, memory.
                    st, _ct, body = _http_request(
                        port,
                        "POST",
                        "/admin/grant",
                        {
                            "m_weapon_id": 10001,
                            "m_equipment_id": 10001,
                            "m_innocent_id": 1,
                            "m_memory_id": 1,
                        },
                    )
                    self.assertEqual(st, 200)
                    granted = json.loads(body)["after_t_data"]
                    saved_ids["w1"] = granted["weapons"][0]["id"]
                    saved_ids["e1"] = granted["equipments"][0]["id"]
                    saved_ids["in1"] = granted["innocents"][0]["id"]
                    self.assertEqual(granted["memories"][0]["m_memory_id"], 1)

                    # GET /admin/decks reflects granted items.
                    st, _ct, body = _http_request(port, "GET", "/admin/decks")
                    self.assertEqual(st, 200)
                    deck_info = json.loads(body)
                    self.assertEqual(len(deck_info["weapons"]), 1)
                    self.assertEqual(len(deck_info["equipments"]), 1)
                    self.assertEqual(len(deck_info["innocents"]), 1)
                    self.assertEqual(deck_info["memories"], 1)

                    # Deck update -> equip -> equip detail (assign innocent + lock).
                    st, r = _rpc_call(
                        port,
                        "player/update_deck",
                        {
                            "selectDeckNo": 2,
                            "charaIdList": [saved_ids["c1"], saved_ids["c2"]],
                            "names": ["E2E Squad"],
                            "t_memory_ids_list": [[1]],
                        },
                        3,
                    )
                    self.assertEqual(st, 200)
                    st, r = _rpc_call(
                        port,
                        "player/change_chara_equipment",
                        {
                            "t_character_id": saved_ids["c1"],
                            "set_weapon_id_list": [saved_ids["w1"]],
                            "set_equipment_id_list": [saved_ids["e1"]],
                        },
                        4,
                    )
                    self.assertEqual(st, 200)
                    st, r = _rpc_call(
                        port,
                        "player/update_equip_detail",
                        {
                            "equip_type": 1,
                            "t_equip_id": saved_ids["w1"],
                            "lock_flg": 1,
                            "change_innocent_list": [{"t_innocent_id": saved_ids["in1"], "place_no": 1}],
                        },
                        5,
                    )
                    self.assertEqual(st, 200)

                    # Story: memory/read_story, player/update_character_story, battle/story.
                    st, r = _rpc_call(port, "memory/read_story", {"id": 1, "m_story_id": 1001001}, 6)
                    self.assertEqual(st, 200)
                    st, r = _rpc_call(port, "player/update_character_story", {"m_character_story_id": 1, "no": 1}, 7)
                    self.assertEqual(st, 200)
                    st, r = _rpc_call(port, "battle/story", {"m_stage_id": 101101}, 8)
                    self.assertEqual(st, 200)

                    # Battle start -> status -> end (win) -> skip (with t_memery_ids).
                    st, r = _rpc_call(port, "stage/info", {"m_stage_id": 100101}, 9)
                    self.assertEqual(st, 200)
                    st, r = _rpc_call(port, "battle/start", {"m_stage_id": 100101, "t_deck_no": 2}, 10)
                    self.assertEqual(st, 200)
                    st, r = _rpc_call(port, "battle/status", {}, 11)
                    self.assertEqual(st, 200)
                    self.assertTrue(r["result"]["active"])
                    st, r = _rpc_call(
                        port,
                        "battle/end",
                        {"m_stage_id": 100101, "result": 2, "stage_mission": [1, 1, 1]},
                        12,
                    )
                    self.assertEqual(st, 200)
                    st, r = _rpc_call(
                        port,
                        "battle/skip",
                        {"m_stage_id": 5010101, "skip_num": 1, "t_deck_no": 2, "t_memery_ids": [1]},
                        13,
                    )
                    self.assertEqual(st, 200)

                    # POST /admin/unlock_stories.
                    st, _ct, body = _http_request(port, "POST", "/admin/unlock_stories", {})
                    self.assertEqual(st, 200)
                    unlocked = json.loads(body)
                    self.assertEqual(unlocked["stages"], len(ctx.master.all_story_stages()))
                    self.assertEqual(unlocked["memories"], len(ctx.master.memory_stories))
            finally:
                ctx.save.close()

            # Restart fresh server on the SAME save.sqlite3 and verify everything persisted.
            cfg2 = load_config(cfg_path)
            ctx2 = AppContext(
                config=cfg2,
                master=_master(),
                save=SaveStore(save_path, cfg2),
                rng=random.Random(77),
                config_path=cfg_path,
            )
            try:
                with _RunningServer(ctx2) as srv:
                    port = srv.port
                    st, _ct, body = _http_request(port, "GET", "/admin/decks")
                    self.assertEqual(st, 200)
                    snap = json.loads(body)
                    d2 = next(d for d in snap["decks"] if d["deck_no"] == 2)
                    self.assertEqual(d2["name"], "E2E Squad")
                    self.assertEqual([d2["pos1"], d2["pos2"]], [saved_ids["c1"], saved_ids["c2"]])
                    self.assertEqual(snap["weapons"][0]["set_chara_id"], saved_ids["c1"])
                    self.assertEqual(snap["weapons"][0]["lock_flg"], 1)
                    self.assertEqual(snap["equipments"][0]["set_chara_id"], saved_ids["c1"])
                    self.assertEqual(snap["innocents"][0]["place"], 1)
                    self.assertEqual(snap["innocents"][0]["place_id"], saved_ids["w1"])
                    self.assertIsNone(snap["active_battle"])
                    self.assertEqual(snap["memories"], len(ctx2.master.memory_stories))
                    self.assertGreaterEqual(snap["cleared_stages"], len(ctx2.master.all_story_stages()) + 2)

                    st, r = _rpc_call(port, "battle/skip_parties", {}, 20)
                    self.assertEqual(st, 200)
                    self.assertEqual(r["result"]["skip_parties"][0]["m_stage_id"], 5010101)
            finally:
                ctx2.save.close()


class TestPhase2ReviewFixes(unittest.TestCase):
    def test_character_story_rejects_spoofed_no(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                story = ctx.master.character_stories[1]
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "player/update_character_story", {"m_character_story_id": 1, "no": story["number"] + 99})
                self.assertEqual(cm.exception.status, 400)
                dispatch(ctx, "player/update_character_story", {"m_character_story_id": 1, "no": story["number"]})
                with ctx.save.tx() as (conn, _delta):
                    first = ctx.save.get_item(conn, 201)["num"]
                self.assertEqual(first, story["present_num"])
                # Repeat with canonical key does not double-grant.
                dispatch(ctx, "player/update_character_story", {"m_character_story_id": 1})
                with ctx.save.tx() as (conn, _delta):
                    self.assertEqual(ctx.save.get_item(conn, 201)["num"], first)
            finally:
                ctx.save.close()

    def test_battle_session_id_prevents_stale_end_and_authentic_exp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=21)
            ctx.config = ctx.config.apply_patch({"battle": {"mode": "authentic"}})
            ctx.save.config = ctx.config
            try:
                (c1,) = _grant_chars(ctx, 1)
                s1 = dispatch(ctx, "battle/start", {"m_stage_id": 100101, "t_character_ids": [c1["id"]]})
                self.assertIn("battle_session_id", s1)
                sid1 = s1["battle_session_id"]
                dispatch(ctx, "battle/reset", {})
                s2 = dispatch(ctx, "battle/start", {"m_stage_id": 100101, "t_character_ids": [c1["id"]]})
                sid2 = s2["battle_session_id"]
                self.assertNotEqual(sid1, sid2)
                # Stale session id rejected without consuming s2.
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/end", {"m_stage_id": 100101, "battle_session_id": sid1, "result": 2})
                self.assertEqual(cm.exception.status, 400)
                self.assertTrue(dispatch(ctx, "battle/status", {})["active"])
                # Authentic mode ignores inflated client battle_exp_data.
                res = dispatch(
                    ctx,
                    "battle/end",
                    {
                        "m_stage_id": 100101,
                        "battle_session_id": sid2,
                        "result": 2,
                        "battle_exp_data": [{"t_character_id": c1["id"], "exp": 9999999}],
                    },
                )
                self.assertEqual(res["player_exp"], 10)
                with ctx.save.tx() as (conn, _delta):
                    self.assertEqual(ctx.save.get_character(conn, c1["id"])["exp_total"], 10)
            finally:
                ctx.save.close()

    def test_equipment_slot_bounds_and_innocent_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                (c1,) = _grant_chars(ctx, 1)
                (w1,), (e1,), (in1, in2) = _grant_gear(
                    ctx, weapons=(10001,), equipments=(10001,), innocents=((1, 1), (1, 2))
                )
                # Zero-padded out-of-bounds equipment list rejected.
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "player/change_chara_equipment", {
                        "t_character_id": c1["id"],
                        "set_weapon_id_list": [w1["id"]],
                        "set_equipment_id_list": [0, 0, 0, e1["id"]],
                    })
                self.assertEqual(cm.exception.status, 400)
                # Duplicate destination slot rejected.
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "innocent/replace", {
                        "change_innocent_list": [
                            {"t_innocent_id": in1["id"], "place": 1, "place_id": w1["id"], "place_no": 1},
                            {"t_innocent_id": in2["id"], "place": 1, "place_id": w1["id"], "place_no": 1},
                        ]
                    })
                self.assertEqual(cm.exception.status, 400)
                # Assign in1 to slot 1, then colliding in2 must fail.
                dispatch(ctx, "innocent/replace", {
                    "t_innocent_id": in1["id"], "place": 1, "place_id": w1["id"], "place_no": 1
                })
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "innocent/replace", {
                        "t_innocent_id": in2["id"], "place": 1, "place_id": w1["id"], "place_no": 1
                    })
                self.assertEqual(cm.exception.status, 400)
            finally:
                ctx.save.close()

    def test_memory_grant_increments_and_deleted_char_and_unknown_memory_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                (c1,) = _grant_chars(ctx, 1)
                with ctx.save.tx() as (conn, delta):
                    ctx.save.update_character(conn, delta, c1["id"], del_flg=1)
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/start", {"m_stage_id": 100101, "t_character_ids": [c1["id"]]})
                self.assertEqual(cm.exception.status, 400)
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "player/update_deck", {"deck_data": [{"deck_no": 1, "t_character_ids": [], "t_memory_ids": [99999999]}]})
                self.assertEqual(cm.exception.status, 400)
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "battle/start", {"m_stage_id": 100101, "t_character_ids": [], "t_memory_ids": [99999999]})
                self.assertEqual(cm.exception.status, 400)

                with _RunningServer(ctx) as srv:
                    _http_request(srv.port, "POST", "/admin/grant", {"m_memory_id": 1})
                    _http_request(srv.port, "POST", "/admin/grant", {"m_memory_id": 1})
                    with ctx.save.tx() as (conn, _delta):
                        self.assertEqual(ctx.save.get_memory(conn, 1)["piece_num"], 2)
            finally:
                ctx.save.close()


if __name__ == "__main__":
    unittest.main()
