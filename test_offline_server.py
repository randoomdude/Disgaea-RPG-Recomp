"""Comprehensive unittest suite for the Phase 1 Offline Server MVP.

Covers:
1. Schema validation (57 user tables: 50 t_* + 7 bookkeeping, C# column alignment)
2. app/constants (SyncDefineData 1,084 keys, verified enums, copy isolation)
3. All 1,381 banners & gacha edge cases (lot sums, special banners, full sweep, errors)
4. Seeded determinism & 50,000-draw Monte Carlo rate verification
5. Config modes, pricing, limits, rate overrides, pickup boost, hard & soft pity
6. Full live HTTP end-to-end integration (/health, /api/v1, persistence, /admin)

All save DBs and config files live strictly inside tempfile.TemporaryDirectory().
Master and metadata SQLite databases are opened read-only (mode=ro).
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
import time
import unittest
from urllib.parse import quote

from offline_server import gacha_engine
from offline_server.config import ServerConfig, load_config, save_config
from offline_server.constants import VERIFIED_KEYS, load_sync_constants
from offline_server.handlers import dispatch, stubs
from offline_server.master import MasterData
from offline_server.rpc import ApiError, AppContext
from offline_server.save import SAVE_TABLES, SaveStore
from offline_server.server import create_server

REPO_ROOT = Path(__file__).resolve().parent
MASTER_DB = REPO_ROOT / ".local" / "database" / "disgaea.sqlite3"
METADATA_DB = REPO_ROOT / ".local" / "dmm" / "extracted" / "metadata.sqlite3"
PLAYER_STATE_JSON = REPO_ROOT / ".local" / "dmm" / "extracted" / "player_state.json"
SCHEMA_SQL = REPO_ROOT / "offline_server" / "schema.sql"

EXPECTED_BOOKKEEPING_TABLES = {
    "battle_session",
    "gacha_history",
    "gacha_pity",
    "id_sequence",
    "request_log",
    "save_meta",
    "table_cursor",
}

# Flattened or renamed fields documented in schema.sql / blueprint §3.1.
DOCUMENTED_SQL_ONLY_COLUMNS: dict[str, set[str]] = {
    "t_deck": {"pos1", "pos2", "pos3", "pos4", "pos5"},
}

# Shared read-only MasterData loaded once for speed across the entire suite.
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


def _open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _make_ctx(
    tmp: str | Path,
    cfg: ServerConfig | None = None,
    *,
    seed: int | None = 42,
    save_name: str = "save.sqlite3",
    config_path: Path | None = None,
) -> AppContext:
    cfg = cfg or ServerConfig()
    if seed is not None:
        cfg = cfg.apply_patch({"gacha": {"seed": seed}})
    save = SaveStore(Path(tmp) / save_name, cfg)
    return AppContext(
        config=cfg,
        master=_master(),
        save=save,
        rng=random.Random(cfg.gacha.seed),
        config_path=config_path,
    )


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
        data = resp.read()
        return resp.status, resp.getheader("Content-Type", ""), data
    finally:
        conn.close()


def _rpc_call(port: int, method: str, params: dict | None = None, req_id: int = 1) -> tuple[int, dict]:
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    status, _ctype, data = _http_request(port, "POST", "/api/v1", payload)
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


class TestSchemaValidation(unittest.TestCase):
    def test_schema_executes_with_exact_57_tables(self) -> None:
        ddl = SCHEMA_SQL.read_text(encoding="utf-8")
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(ddl)
            all_tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            user_tables = {t for t in all_tables if not t.startswith("sqlite_")}
            t_tables = {t for t in user_tables if t.startswith("t_")}
            bookkeeping = user_tables - t_tables

            self.assertEqual(len(user_tables), 57, f"Expected 57 user tables, got {len(user_tables)}")
            self.assertEqual(len(t_tables), 50, f"Expected 50 t_* tables, got {len(t_tables)}")
            self.assertEqual(bookkeeping, EXPECTED_BOOKKEEPING_TABLES)
            self.assertEqual(t_tables, SAVE_TABLES)
        finally:
            conn.close()

    def test_t_tables_columns_match_player_state_and_metadata(self) -> None:
        ddl = SCHEMA_SQL.read_text(encoding="utf-8")
        pairs = re.findall(r"-- C# source:\s*(\S+).*?\nCREATE TABLE (\w+)", ddl, re.DOTALL)
        self.assertEqual(len(pairs), 50, "Every t_* table should declare a C# source comment")

        player_state = json.loads(PLAYER_STATE_JSON.read_text(encoding="utf-8"))
        ps_by_name = {cls["full_name"].split(".")[-1]: cls for cls in player_state}

        meta = _open_ro(METADATA_DB)
        mem = sqlite3.connect(":memory:")
        try:
            mem.executescript(ddl)
            for cs_name, table in pairs:
                sql_cols = {r[1] for r in mem.execute(f'PRAGMA table_info("{table}")')}
                if cs_name in ps_by_name:
                    cs_fields = {f["name"] for f in ps_by_name[cs_name].get("fields", [])}
                else:
                    row = meta.execute(
                        "SELECT id FROM types WHERE name=? ORDER BY id LIMIT 1", (cs_name,)
                    ).fetchone()
                    self.assertIsNotNone(row, f"C# type {cs_name} for {table} missing in metadata.sqlite3")
                    cs_fields = {
                        r[0]
                        for r in meta.execute("SELECT name FROM fields WHERE type_id=?", (row[0],))
                    }
                allowed_extra = DOCUMENTED_SQL_ONLY_COLUMNS.get(table, set())
                unexpected = sorted(sql_cols - cs_fields - allowed_extra)
                self.assertEqual(
                    unexpected,
                    [],
                    f"{table} ({cs_name}) has columns absent from C# metadata: {unexpected}",
                )

            # Specifically confirm documented flattened t_deck pos1..pos5 columns exist.
            deck_cols = {r[1] for r in mem.execute('PRAGMA table_info("t_deck")')}
            self.assertTrue({"pos1", "pos2", "pos3", "pos4", "pos5"} <= deck_cols)
        finally:
            meta.close()
            mem.close()


class TestAppConstants(unittest.TestCase):
    def test_sync_define_data_matches_metadata_and_verified_enums(self) -> None:
        constants = load_sync_constants()
        meta = _open_ro(METADATA_DB)
        try:
            meta_keys = {
                r[0] for r in meta.execute("SELECT name FROM fields WHERE type_id=7665")
            }
        finally:
            meta.close()

        self.assertEqual(len(meta_keys), 1084)
        self.assertEqual(len(constants), 1084)
        self.assertEqual(set(constants.keys()), meta_keys)
        self.assertTrue(VERIFIED_KEYS <= set(constants.keys()))

        # Present types: home_customize is 6; value 5 is unused/skipped.
        self.assertEqual(constants["present_type_home_customize"], 6)
        present_entries = {k: v for k, v in constants.items() if k.startswith("present_type_")}
        self.assertNotIn(5, present_entries.values())

        # Gacha enums
        self.assertEqual(
            {constants[k] for k in constants if k.startswith("gacha_type_")},
            {1, 2, 3, 4, 5},
        )
        self.assertEqual(
            {constants[k] for k in constants if k.startswith("gacha_price_type_")},
            {2, 3, 4},
        )
        self.assertEqual(
            {constants[k] for k in constants if k.startswith("gacha_limit_type_")},
            {0, 1, 2, 3},
        )
        self.assertEqual(
            {constants[k] for k in constants if k.startswith("gacha_campaign_type_")},
            {0, 1, 2},
        )

    def test_constants_returns_isolated_fresh_copies(self) -> None:
        first = load_sync_constants()
        first["__injected__"] = 123
        first["present_type_home_customize"] = 999
        nested_keys = [k for k, v in first.items() if isinstance(v, (dict, list))]
        for k in nested_keys:
            if isinstance(first[k], dict):
                first[k]["__mutated__"] = True
            else:
                first[k].append("__mutated__")

        second = load_sync_constants()
        self.assertNotIn("__injected__", second)
        self.assertEqual(second["present_type_home_customize"], 6)
        for k in nested_keys:
            if isinstance(second[k], dict):
                self.assertNotIn("__mutated__", second[k])
            else:
                self.assertNotIn("__mutated__", second[k])

        # Also verify dispatch("app/constants") returns isolated copies.
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp)
            try:
                r1 = dispatch(ctx, "app/constants", {})
                r1["present_type_item"] = -1
                r2 = dispatch(ctx, "app/constants", {})
                self.assertEqual(r2["present_type_item"], 1)
            finally:
                ctx.save.close()


class TestGachaBannersAndEdgeCases(unittest.TestCase):
    def test_all_1381_banners_loaded_and_lot_rates_sum_to_1000(self) -> None:
        master = _master()
        self.assertEqual(len(master.gachas), 1381)
        bad_sums = []
        missing_lots = []
        for gid in sorted(master.gachas):
            lots = master.gacha_lots.get(gid, [])
            if not lots:
                missing_lots.append(gid)
                continue
            total = sum(lot["rate"] for lot in lots)
            if total != 1000:
                bad_sums.append((gid, total))
        self.assertEqual(missing_lots, [], f"Banners missing lots: {missing_lots[:10]}")
        self.assertEqual(bad_sums, [], f"Banners with lot sum != 1000: {bad_sums[:10]}")

    def test_special_banners_and_tutorial_draws(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=123)
            try:
                # Normal banner 100001 single + guaranteed 10-draw (final slot rarity >= 3)
                with ctx.save.tx() as (conn, delta):
                    single = gacha_engine.execute_gacha(ctx, conn, delta, m_gacha_id=100001, num=1)
                    self.assertEqual(len(single["gacha_result"]), 1)
                    ten = gacha_engine.execute_gacha(ctx, conn, delta, m_gacha_id=100001, num=10)
                    self.assertEqual(len(ten["gacha_result"]), 10)
                    self.assertGreaterEqual(ten["gacha_result"][-1]["rarity"], 3)

                # Tutorial id=2 num=1 and id=3 num=0 & num=1 via both engine and gacha/do handler
                for gid, num in ((2, 1), (3, 0), (3, 1)):
                    with ctx.save.tx() as (conn, delta):
                        res = gacha_engine.execute_gacha(ctx, conn, delta, m_gacha_id=gid, num=num)
                    self.assertEqual(len(res["gacha_result"]), 1, f"engine gid={gid} num={num}")
                    rpc_res = dispatch(ctx, "gacha/do", {"m_gacha_id": gid, "num": num})
                    self.assertEqual(len(rpc_res["gacha_result"]), 1, f"gacha/do gid={gid} num={num}")

                # Selection banner (selectable_count > 0)
                sel_gid = 200684
                sel_count = ctx.master.gachas[sel_gid]["selectable_count"]
                self.assertGreater(sel_count, 0)
                pool = ctx.master.gacha_selection_chars[sel_gid]
                chosen_ids = [c["m_character_id"] for c in pool[:sel_count]]
                sel_resp = dispatch(
                    ctx,
                    "gacha/select_item",
                    {"m_gacha_id": sel_gid, "m_gacha_selection_character_ids": chosen_ids},
                )
                self.assertEqual(
                    sel_resp["after_gacha_sum"]["m_gacha_selection_character_ids"], chosen_ids
                )
                sel_draw = dispatch(ctx, "gacha/do", {"m_gacha_id": sel_gid, "num": 10})
                self.assertEqual(len(sel_draw["gacha_result"]), 10)

                # Count-bonus banner (200020: interval 5 -> 10-draw adds 2 count_bonus slots)
                cb_draw = dispatch(ctx, "gacha/do", {"m_gacha_id": 200020, "num": 10})
                self.assertEqual(len(cb_draw["gacha_result"]), 12)
                with ctx.save.tx() as (conn, _delta):
                    cb_sources = {
                        r["source"] for r in ctx.save.get_gacha_history(conn, 50, m_gacha_id=200020)
                    }
                self.assertIn("count_bonus", cb_sources)

                # Specific-count-bonus banner (200089: 10 base + 1 count_bonus [interval 3, loop_max 1] + 3 specific_bonus [2, 3, 4] = 14)
                sc_draw = dispatch(ctx, "gacha/do", {"m_gacha_id": 200089, "num": 10})
                self.assertEqual(len(sc_draw["gacha_result"]), 14)
                with ctx.save.tx() as (conn, _delta):
                    sc_sources = {
                        r["source"] for r in ctx.save.get_gacha_history(conn, 50, m_gacha_id=200089)
                    }
                self.assertIn("specific_bonus", sc_sources)
                self.assertIn("count_bonus", sc_sources)

                # Bonus-present banner (200010 has populated m_gachabonusgroup + m_gachabonus rows)
                bp_gid = 200010
                bp_num = ctx.master.gachas[bp_gid]["_gacha_nums"][0]
                bp_draw = dispatch(ctx, "gacha/do", {"m_gacha_id": bp_gid, "num": bp_num})
                self.assertTrue(bp_draw["m_gacha_bonus_group_ids"])
                with ctx.save.tx() as (conn, _delta):
                    presents = ctx.save.get_presents(conn, status=0)
                self.assertTrue(presents, "Expected bonus-present banner to insert t_present rows")

                # Keep-gacha banner (201008: keep_gacha_count=3, nums=[10])
                keep_gid = 201008
                self.assertGreater(ctx.master.gachas[keep_gid]["keep_gacha_count"], 0)
                lottery = dispatch(ctx, "gacha_keep/lottery", {"m_gacha_id": keep_gid, "num": 10})
                self.assertEqual(len(lottery["gacha_result"]), 10)
                resumed = dispatch(ctx, "gacha_keep/resume", {"m_gacha_id": keep_gid})
                self.assertEqual(len(resumed["gacha_result"]), 10)
                pick_ids = [r["id"] for r in resumed["gacha_result"][:3]]
                kept = dispatch(
                    ctx,
                    "gacha_keep/keep",
                    {
                        "m_gacha_id": keep_gid,
                        "select_count": 3,
                        "select_m_gacha_group_item_ids": pick_ids,
                    },
                )
                self.assertEqual(len(kept["gacha_result"]), 3)
                self.assertIsNone(kept["after_t_gacha_keep"])
            finally:
                ctx.save.close()

    def test_tutorial_banner_2_requires_num_one_while_banner_3_accepts_zero(self) -> None:
        # m_gacha id=2 has gacha_nums=[1] (rejects 0, accepts 1); id=3 has [0] (accepts 0 and 1).
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=7)
            try:
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "gacha/do", {"m_gacha_id": 2, "num": 0})
                self.assertEqual(cm.exception.status, 400)
                ok2 = dispatch(ctx, "gacha/do", {"m_gacha_id": 2, "num": 1})
                self.assertEqual(len(ok2["gacha_result"]), 1)
                for n in (0, 1):
                    ok3 = dispatch(ctx, "gacha/do", {"m_gacha_id": 3, "num": n})
                    self.assertEqual(len(ok3["gacha_result"]), 1)
            finally:
                ctx.save.close()

    def test_all_1381_banners_trial_draw_no_crashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=2026)
            try:
                # Single transaction keeps all 1,381 draws fast (<1s) with zero WAL fsync churn.
                with ctx.save.tx() as (conn, delta):
                    ctx.save.ensure_seeded(conn, delta, ctx.master)
                    for gid, g in sorted(ctx.master.gachas.items()):
                        nums = g["_gacha_nums"]
                        num = nums[0] if nums else 1
                        res = gacha_engine.execute_gacha(ctx, conn, delta, m_gacha_id=gid, num=num)
                        self.assertGreater(
                            len(res["gacha_result"]),
                            0,
                            f"Banner {gid} returned empty gacha_result",
                        )
            finally:
                ctx.save.close()

    def test_invalid_num_and_selection_rejected_with_400(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=1)
            try:
                # Invalid / negative / oversized / zero on normal banner 100001
                for bad_num in (0, -1, 2, 5, 11, 101, 9999):
                    with self.assertRaises(ApiError, msg=f"num={bad_num}") as cm:
                        dispatch(ctx, "gacha/do", {"m_gacha_id": 100001, "num": bad_num})
                    self.assertEqual(cm.exception.status, 400)

                # Non-integer num
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "gacha/do", {"m_gacha_id": 100001, "num": "10"})
                self.assertEqual(cm.exception.status, 400)

                # Duplicate and invalid IDs in gacha/select_item
                sel_gid = 200684
                first_char = ctx.master.gacha_selection_chars[sel_gid][0]["m_character_id"]
                with self.assertRaises(ApiError) as cm:
                    dispatch(
                        ctx,
                        "gacha/select_item",
                        {
                            "m_gacha_id": sel_gid,
                            "m_gacha_selection_character_ids": [first_char, first_char],
                        },
                    )
                self.assertEqual(cm.exception.status, 400)

                with self.assertRaises(ApiError) as cm:
                    dispatch(
                        ctx,
                        "gacha/select_item",
                        {
                            "m_gacha_id": sel_gid,
                            "m_gacha_selection_character_ids": [999999999],
                        },
                    )
                self.assertEqual(cm.exception.status, 400)

                # Non-selectable banner rejected
                with self.assertRaises(ApiError) as cm:
                    dispatch(
                        ctx,
                        "gacha/select_item",
                        {"m_gacha_id": 100001, "m_gacha_selection_character_ids": [1]},
                    )
                self.assertEqual(cm.exception.status, 400)
            finally:
                ctx.save.close()


class TestDeterminismAndStatistics(unittest.TestCase):
    def test_seeded_rng_determinism_across_two_fresh_saves(self) -> None:
        pulls = []
        for idx in range(2):
            with tempfile.TemporaryDirectory() as tmp:
                ctx = _make_ctx(tmp, seed=42, save_name=f"s{idx}.sqlite3")
                try:
                    seq = []
                    for _ in range(3):
                        r = dispatch(ctx, "gacha/do", {"m_gacha_id": 100001, "num": 10})
                        seq.extend((x["item_id"], x["rarity"]) for x in r["gacha_result"])
                    pulls.append(seq)
                finally:
                    ctx.save.close()
        self.assertEqual(pulls[0], pulls[1])

    def test_monte_carlo_50000_single_draws_banner_100001(self) -> None:
        master = _master()
        banner = master.gachas[100001]
        cfg = ServerConfig()
        rng = random.Random(20261228)
        counts = {2: 0, 3: 0, 4: 0}
        pity = {"since_r4": 0, "since_r3plus": 0}
        ctx = AppContext(config=cfg, master=master, save=None, rng=rng)  # type: ignore[arg-type]

        start = time.perf_counter()
        trials = 50_000
        for _ in range(trials):
            result, _meta = gacha_engine._draw(ctx, banner, {}, rng, pity)
            counts[result["rarity"]] = counts.get(result["rarity"], 0) + 1
        elapsed = time.perf_counter() - start

        # Banner 100001 master rates: 80% ★2, 17% ★3, 3% ★4 (tolerance ±0.6%).
        self.assertAlmostEqual(counts[2] / trials, 0.80, delta=0.006, msg=f"counts={counts} t={elapsed:.2f}s")
        self.assertAlmostEqual(counts[3] / trials, 0.17, delta=0.006, msg=f"counts={counts} t={elapsed:.2f}s")
        self.assertAlmostEqual(counts[4] / trials, 0.03, delta=0.006, msg=f"counts={counts} t={elapsed:.2f}s")


class TestConfigModesPricingOverridesAndPity(unittest.TestCase):
    def test_unlimited_mode_free_and_all_1381_available(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, ServerConfig(), seed=5)
            try:
                avail = dispatch(ctx, "gacha/available", {})
                self.assertEqual(len(avail["ids"]), 1381)
                before = {s["stone_type"]: s["num"] for s in dispatch(ctx, "player/stone_sum", {})["after_stone_sum"]}
                dispatch(ctx, "gacha/do", {"m_gacha_id": 100001, "num": 10})
                # Paid-only closed banner 110008 succeeds at zero cost in unlimited mode.
                dispatch(ctx, "gacha/do", {"m_gacha_id": 110008, "num": 1})
                dispatch(ctx, "gacha/do", {"m_gacha_id": 110008, "num": 1})
                after = {s["stone_type"]: s["num"] for s in dispatch(ctx, "player/stone_sum", {})["after_stone_sum"]}
                self.assertEqual(before, after)
            finally:
                ctx.save.close()

    def test_authentic_mode_pricing_tickets_and_limits(self) -> None:
        auth_cfg = ServerConfig().apply_patch({
            "player": {"start_free_stones": 100, "start_paid_stones": 250},
            "gacha": {
                "mode": "authentic",
                "price_multiplier": 1.0,
                "ignore_open_close": True,
                "ignore_limits": False,
                "ignore_series_limits": False,
                "all_gachas_available": False,
            },
        })
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, auth_cfg, seed=9)
            try:
                # price_type=2 (100001 single costs 150): free-first (100 free + 50 paid)
                dispatch(ctx, "gacha/do", {"m_gacha_id": 100001, "num": 1})
                stones = {s["stone_type"]: s["num"] for s in dispatch(ctx, "player/stone_sum", {})["after_stone_sum"]}
                self.assertEqual(stones, {0: 0, 1: 200})

                # Insufficient funds rejected cleanly (100001 single costs 150? wait 200 paid left,
                # so paid-only 110008 costing 250 fails with 400!)
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "gacha/do", {"m_gacha_id": 110008, "num": 1})
                self.assertEqual(cm.exception.status, 400)

                # Grant paid stones & free stones; price_type=3 (110008) must spend PAID only!
                with ctx.save.tx() as (conn, delta):
                    ctx.save.add_stones(conn, delta, 0, 500)
                    ctx.save.add_stones(conn, delta, 1, 100)  # now free=500, paid=300
                dispatch(ctx, "gacha/do", {"m_gacha_id": 110008, "num": 1})
                stones = {s["stone_type"]: s["num"] for s in dispatch(ctx, "player/stone_sum", {})["after_stone_sum"]}
                self.assertEqual(stones, {0: 500, 1: 50})

                # limit_type=3, limit_num=1 enforced on 110008!
                with ctx.save.tx() as (conn, delta):
                    ctx.save.add_stones(conn, delta, 1, 500)
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "gacha/do", {"m_gacha_id": 110008, "num": 1})
                self.assertEqual(cm.exception.status, 400)

                # price_type=4 (110001 ticket banner): reject without ticket, spend 1 with ticket
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "gacha/do", {"m_gacha_id": 110001, "num": 1, "item_id": 1901})
                self.assertEqual(cm.exception.status, 400)
                with ctx.save.tx() as (conn, delta):
                    ctx.save.add_item(conn, delta, 1901, 2)
                dispatch(ctx, "gacha/do", {"m_gacha_id": 110001, "num": 1, "item_id": 1901})
                with ctx.save.tx() as (conn, _delta):
                    ticket_row = ctx.save.get_item(conn, 1901)
                self.assertEqual(ticket_row["num"], 1)

                # Closed banner window enforced when ignore_open_close=False
                ctx.config = ctx.config.apply_patch({"gacha": {"ignore_open_close": False}})
                avail = dispatch(ctx, "gacha/available", {})
                self.assertNotIn(110007, avail["ids"])
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "gacha/do", {"m_gacha_id": 110007, "num": 10})
                self.assertEqual(cm.exception.status, 400)
            finally:
                ctx.save.close()

    def test_override_rates_pickup_boost_hard_and_soft_pity(self) -> None:
        # 1) override_lot_weights forces 100% ★4
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServerConfig().apply_patch({
                "gacha": {
                    "rates": {
                        "source": "override",
                        "override_lot_weights": {"2": 0, "3": 0, "4": 1000},
                    }
                }
            })
            ctx = _make_ctx(tmp, cfg, seed=11)
            try:
                res = dispatch(ctx, "gacha/do", {"m_gacha_id": 100001, "num": 10})
                # All 9 non-fixed slots must be ★4 (fixed slot 10 may be ★3 or ★4).
                self.assertTrue(all(r["rarity"] == 4 for r in res["gacha_result"][:9]))
            finally:
                ctx.save.close()

        # 2) pickup_boost greatly increases pickup frequency within ★4 pool
        master = _master()
        banner = master.gachas[100001]
        pickups = master.gacha_pickups[100001]
        base_cfg = ServerConfig().apply_patch({
            "gacha": {"rates": {"source": "override", "override_lot_weights": {"2": 0, "3": 0, "4": 1000}, "pickup_boost": 1.0}}
        })
        boost_cfg = base_cfg.apply_patch({"gacha": {"rates": {"pickup_boost": 10.0}}})
        rates_seen = []
        for c in (base_cfg, boost_cfg):
            rng = random.Random(77)
            ctx = AppContext(config=c, master=master, save=None, rng=rng)  # type: ignore[arg-type]
            pity = {"since_r4": 0, "since_r3plus": 0}
            hits = sum(
                1 for _ in range(1000)
                if gacha_engine._draw(ctx, banner, {}, rng, pity)[0]["item_id"] in pickups
            )
            rates_seen.append(hits / 1000)
        self.assertGreater(rates_seen[1], rates_seen[0] + 0.35, f"pickup rates: {rates_seen}")

        # 3) hard pity: forces ★4 once since_r4 >= hard_r4_every and resets since_r4
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServerConfig().apply_patch({
                "gacha": {"pity": {"mode": "hard", "hard_r4_every": 3}}
            })
            ctx = _make_ctx(tmp, cfg, seed=101)
            try:
                with ctx.save.tx() as (conn, _delta):
                    ctx.save.upsert_pity(conn, "gacha", 100001, since_r4=3, since_r3plus=3)
                res = dispatch(ctx, "gacha/do", {"m_gacha_id": 100001, "num": 1})
                self.assertEqual(res["gacha_result"][0]["rarity"], 4)
                with ctx.save.tx() as (conn, _delta):
                    pity_row = ctx.save.get_pity(conn, "gacha", 100001)
                    hist = ctx.save.get_gacha_history(conn, 1, m_gacha_id=100001)
                self.assertEqual(pity_row["since_r4"], 0)
                self.assertEqual(hist[0]["source"], "pity")
            finally:
                ctx.save.close()

        # 4) soft pity: markedly increases ★4 probability above soft_start
        soft_cfg = ServerConfig().apply_patch({
            "gacha": {"pity": {"mode": "soft", "soft_start": 10, "soft_step_permille": 100}}
        })
        rng = random.Random(55)
        ctx = AppContext(config=soft_cfg, master=master, save=None, rng=rng)  # type: ignore[arg-type]
        r4_hits = 0
        for _ in range(500):
            pity = {"since_r4": 15, "since_r3plus": 0}  # +600 permille boost -> 63% ★4
            if gacha_engine._draw(ctx, banner, {}, rng, pity)[0]["rarity"] == 4:
                r4_hits += 1
        self.assertGreater(r4_hits / 500, 0.50, f"soft pity r4 rate too low: {r4_hits / 500:.3f}")


class TestLiveHttpIntegration(unittest.TestCase):
    def test_full_end_to_end_rpc_persistence_and_admin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "server_config.json"
            save_path = Path(tmp) / "save.sqlite3"
            cfg = ServerConfig().apply_patch({"gacha": {"seed": 42}})
            save_config(cfg, cfg_path)
            loaded = load_config(cfg_path)

            ctx = _make_ctx(tmp, loaded, seed=42, save_name="save.sqlite3", config_path=cfg_path)
            persisted_ids: list[int] = []

            try:
                with _RunningServer(ctx) as srv:
                    port = srv.port

                    # GET /health
                    st, _ct, body = _http_request(port, "GET", "/health")
                    self.assertEqual(st, 200)
                    health = json.loads(body)
                    self.assertTrue(health["ok"])
                    self.assertEqual(health["gachas"], 1381)

                    # Boot sequence
                    st, r = _rpc_call(port, "app/constants", {}, 1)
                    self.assertEqual(st, 200)
                    self.assertEqual(len(r["result"]), 1084)

                    st, r = _rpc_call(port, "system/version_manage", {}, 2)
                    self.assertEqual(st, 200)
                    self.assertEqual(r["result"]["current_app_version"], "4.6.4")

                    # Deliberate client typo: "resouce_version"
                    st, r = _rpc_call(port, "system/version_update", {"resouce_version": "4.6.4"}, 3)
                    self.assertEqual(st, 200)
                    self.assertEqual(r["result"], {})

                    st, r = _rpc_call(port, "player/add", {}, 4)
                    self.assertEqual(st, 200)
                    self.assertEqual(r["result"]["t_profile"]["id"], 1)

                    st, r = _rpc_call(port, "player/index", {}, 5)
                    self.assertEqual(st, 200)
                    self.assertIn("after_t_status", r["result"])

                    st, r = _rpc_call(port, "gacha/available", {}, 6)
                    self.assertEqual(st, 200)
                    self.assertEqual(len(r["result"]["ids"]), 1381)

                    # gacha/select_item on selection banner 200684
                    sel_ids = [c["m_character_id"] for c in ctx.master.gacha_selection_chars[200684][:2]]
                    st, r = _rpc_call(
                        port,
                        "gacha/select_item",
                        {"m_gacha_id": 200684, "m_gacha_selection_character_ids": sel_ids},
                        7,
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(
                        r["result"]["after_gacha_sum"]["m_gacha_selection_character_ids"], sel_ids
                    )

                    # gacha/do 10-draw (100001) + tutorial banner 3 with num=0
                    st, r = _rpc_call(port, "gacha/do", {"m_gacha_id": 100001, "num": 10}, 8)
                    self.assertEqual(st, 200)
                    self.assertEqual(len(r["result"]["gacha_result"]), 10)
                    self.assertGreaterEqual(r["result"]["gacha_result"][-1]["rarity"], 3)
                    persisted_ids.extend(c["id"] for c in r["result"]["after_t_characters"])

                    st, r = _rpc_call(port, "gacha/do", {"m_gacha_id": 3, "num": 0}, 9)
                    self.assertEqual(st, 200)
                    self.assertEqual(len(r["result"]["gacha_result"]), 1)
                    persisted_ids.extend(c["id"] for c in r["result"]["after_t_characters"])
            finally:
                ctx.save.close()

            # Reopen fresh SaveStore & server against the SAME save.sqlite3 to prove persistence.
            ctx2 = AppContext(
                config=load_config(cfg_path),
                master=_master(),
                save=SaveStore(save_path, load_config(cfg_path)),
                rng=random.Random(42),
                config_path=cfg_path,
            )
            try:
                with _RunningServer(ctx2) as srv:
                    port = srv.port

                    st, r = _rpc_call(port, "player/characters", {"page": 1}, 10)
                    self.assertEqual(st, 200)
                    loaded_ids = [c["id"] for c in r["result"]]
                    self.assertEqual(sorted(loaded_ids), sorted(persisted_ids))

                    target_id = persisted_ids[0]
                    sell_id = persisted_ids[-1]

                    # update_chara_detail: nickname, lock, favorite
                    st, r = _rpc_call(
                        port,
                        "player/update_chara_detail",
                        {"t_character_id": target_id, "nickname": "LaharlX", "lock_flg": 1, "favorite_flg": 1},
                        11,
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(r["result"]["t_character"]["nickname"], "LaharlX")
                    self.assertEqual(r["result"]["t_character"]["lock_flg"], 1)
                    self.assertEqual(r["result"]["t_status"]["favorite_char_id"], target_id)

                    # character/status_up
                    st, r = _rpc_call(
                        port,
                        "character/status_up",
                        {"t_character_id": target_id, "status_ups": {"hp": 2, "atk": 3}, "lv": 5, "exp": 100},
                        12,
                    )
                    self.assertEqual(st, 200)
                    updated_char = r["result"]["after_t_data"]["character"]
                    self.assertEqual(updated_char["status_up_hp"], 2)
                    self.assertEqual(updated_char["status_up_atk"], 3)
                    self.assertEqual(updated_char["lv"], 5)

                    # character/rebirth
                    st, r = _rpc_call(port, "character/rebirth", {"t_character_id": target_id}, 13)
                    self.assertEqual(st, 200)
                    self.assertEqual(r["result"]["after_character"]["rebirth_num"], 1)
                    self.assertEqual(r["result"]["after_character"]["lv"], 1)

                    # character/sells: verify explicit delete_t_character_ids & HL increase
                    with ctx2.save.tx() as (conn, _delta):
                        hl_before = ctx2.save.get_item(conn, 101)["num"]
                        sold_master = ctx2.save.get_character(conn, sell_id)["m_character_id"]
                        expected_gain = int(ctx2.master.characters[sold_master].get("sell_point") or 0)
                    st, r = _rpc_call(port, "character/sells", {"t_character_ids": [sell_id]}, 14)
                    self.assertEqual(st, 200)
                    self.assertEqual(r["result"]["delete_t_character_ids"], [sell_id])
                    with ctx2.save.tx() as (conn, _delta):
                        hl_after = ctx2.save.get_item(conn, 101)["num"]
                    self.assertEqual(hl_after, hl_before + expected_gain)

                    # present/index & present/receive (seed types 1, 2, 5; type 5 stays unreceived!)
                    with ctx2.save.tx() as (conn, delta):
                        p1 = ctx2.save.insert_present(conn, delta, {
                            "present_type": 1, "present_id": 101, "present_num": 500, "message": "HL gift"
                        })["id"]
                        p2 = ctx2.save.insert_present(conn, delta, {
                            "present_type": 2, "present_id": 1, "present_num": 1, "message": "Char gift"
                        })["id"]
                        p5 = ctx2.save.insert_present(conn, delta, {
                            "present_type": 5, "present_id": 1, "present_num": 1, "message": "Unsupported"
                        })["id"]
                    st, r = _rpc_call(port, "present/index", {}, 15)
                    self.assertEqual(st, 200)
                    present_ids = {p["id"] for p in r["result"]["t_presents"]}
                    self.assertTrue({p1, p2, p5} <= present_ids)

                    st, r = _rpc_call(port, "present/receive", {"receive_ids": [p1, p2, p5]}, 16)
                    self.assertEqual(st, 200)
                    with ctx2.save.tx() as (conn, _delta):
                        remaining = {p["id"] for p in ctx2.save.get_presents(conn, status=0)}
                        self.assertNotIn(p1, remaining)
                        self.assertNotIn(p2, remaining)
                        self.assertIn(p5, remaining)
                        hl_after_gift = ctx2.save.get_item(conn, 101)["num"]
                    self.assertEqual(hl_after_gift, hl_after + 500)

                    # gacha_keep/lottery -> resume -> keep
                    st, r = _rpc_call(port, "gacha_keep/lottery", {"m_gacha_id": 201008, "num": 10}, 17)
                    self.assertEqual(st, 200)
                    self.assertEqual(len(r["result"]["gacha_result"]), 10)
                    st, r = _rpc_call(port, "gacha_keep/resume", {"m_gacha_id": 201008}, 18)
                    self.assertEqual(st, 200)
                    keep_ids = [x["id"] for x in r["result"]["gacha_result"][:3]]
                    st, r = _rpc_call(
                        port,
                        "gacha_keep/keep",
                        {"m_gacha_id": 201008, "select_count": 3, "select_m_gacha_group_item_ids": keep_ids},
                        19,
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(len(r["result"]["gacha_result"]), 3)

                    # master/download valid page + SQL injection rejected with 400
                    st, r = _rpc_call(port, "master/download", {"table_name": "m_gacha", "page": 1}, 20)
                    self.assertEqual(st, 200)
                    self.assertEqual(r["result"]["table_name"], "m_gacha")
                    self.assertEqual(len(r["result"]["rows"]), 1000)

                    st, r = _rpc_call(
                        port,
                        "master/download",
                        {"table_name": "m_gacha; DROP TABLE m_gacha;--", "page": 1},
                        21,
                    )
                    self.assertEqual(r["api_error"]["status"], 400)

                    # Stubs: EMPTY 200, CLOSED 403, unknown debug/foo 404 + request_log verification
                    empty_method = next(iter(stubs.EMPTY))
                    st, r = _rpc_call(port, empty_method, {}, 22)
                    self.assertEqual(st, 200)
                    self.assertEqual(r["result"], stubs.EMPTY[empty_method])

                    closed_method = stubs.CLOSED[0]
                    st, r = _rpc_call(port, closed_method, {}, 23)
                    self.assertEqual(r["api_error"]["status"], 403)

                    st, r = _rpc_call(port, "debug/foo", {"x": 1}, 24)
                    self.assertEqual(r["api_error"]["status"], 404)

                    with ctx2.save.tx() as (conn, _delta):
                        log_row = conn.execute(
                            "SELECT method, ok, error_code FROM request_log WHERE method='debug/foo' ORDER BY seq DESC LIMIT 1"
                        ).fetchone()
                    self.assertIsNotNone(log_row)
                    self.assertEqual((log_row[0], log_row[1], log_row[2]), ("debug/foo", 0, 404))

                    # --- /admin dashboard & API endpoints ---
                    st, ctype, html_bytes = _http_request(port, "GET", "/admin")
                    self.assertEqual(st, 200)
                    self.assertIn("text/html", ctype)
                    html_text = html_bytes.decode("utf-8")
                    self.assertNotIn("http://", html_text)
                    self.assertNotIn("https://", html_text)

                    st, _ct, body = _http_request(port, "GET", "/admin/status")
                    self.assertEqual(st, 200)
                    status_json = json.loads(body)
                    self.assertEqual(status_json["counts"]["banners"], 1381)

                    q = quote("プレミアム")
                    st, _ct, body = _http_request(port, "GET", f"/admin/banners?q={q}")
                    self.assertEqual(st, 200)
                    banners_json = json.loads(body)
                    self.assertGreater(banners_json["total"], 0)
                    self.assertTrue(any(b["id"] == 100001 for b in banners_json["banners"]))

                    st, _ct, body = _http_request(port, "GET", "/admin/roster")
                    self.assertEqual(st, 200)
                    self.assertGreater(json.loads(body)["total"], 0)

                    st, _ct, body = _http_request(port, "GET", "/admin/history")
                    self.assertEqual(st, 200)
                    self.assertGreater(len(json.loads(body)["history"]), 0)

                    st, _ct, body = _http_request(port, "POST", "/admin/summon", {"m_gacha_id": 100001, "num": 1})
                    self.assertEqual(st, 200)
                    self.assertEqual(len(json.loads(body)["gacha_result"]), 1)

                    st, _ct, body = _http_request(
                        port,
                        "POST",
                        "/admin/grant",
                        {"free_stones": 123, "paid_stones": 45, "hl": 678, "item_id": 1901, "item_num": 3, "m_character_id": 1},
                    )
                    self.assertEqual(st, 200)
                    self.assertTrue(json.loads(body)["after_t_data"]["characters"])

                    st, _ct, body = _http_request(
                        port,
                        "POST",
                        "/admin/config",
                        {"gacha": {"rates": {"pickup_boost": 2.5}}},
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(json.loads(body)["config"]["gacha"]["rates"]["pickup_boost"], 2.5)
                    self.assertEqual(load_config(cfg_path).gacha.rates["pickup_boost"], 2.5)

                    st, _ct, body = _http_request(port, "POST", "/admin/reset", {})
                    self.assertEqual(st, 200)
                    st, _ct, body = _http_request(port, "GET", "/admin/roster")
                    self.assertEqual(st, 200)
                    self.assertEqual(json.loads(body)["total"], 0)
            finally:
                ctx2.save.close()


class TestReviewSecurityAndEdgeCases(unittest.TestCase):
    def test_rpc_blocks_cross_origin_and_nonfinite_json(self) -> None:
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=5)
            try:
                with _RunningServer(ctx) as srv:
                    url = f"http://127.0.0.1:{srv.port}/api/v1"
                    # Cross-origin POST rejected with 403
                    req = urllib.request.Request(
                        url,
                        data=b'{"jsonrpc":"2.0","id":1,"method":"player/sync","params":{}}',
                        headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as cm:
                        urllib.request.urlopen(req)
                    self.assertEqual(cm.exception.code, 403)
                    # Originless local POST succeeds
                    st, r = _rpc_call(srv.port, "player/sync", {}, 2)
                    self.assertEqual(st, 200)
                    self.assertEqual(r["result"], {})
                    # Non-finite NaN JSON rejected with 400
                    nan_req = urllib.request.Request(
                        url,
                        data=b'{"jsonrpc":"2.0","id":NaN,"method":"player/sync","params":{}}',
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as cm_nan:
                        urllib.request.urlopen(nan_req)
                    self.assertEqual(cm_nan.exception.code, 400)
                    body = json.loads(cm_nan.exception.read())
                    self.assertEqual(body["api_error"]["status"], 400)
            finally:
                ctx.save.close()

    def test_locked_sale_rejected_and_favorite_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=9)
            try:
                with ctx.save.tx() as (conn, delta):
                    c1, _, _ = gacha_engine.grant_character(ctx, conn, delta, 1)
                    c2, _, _ = gacha_engine.grant_character(ctx, conn, delta, 1)
                dispatch(ctx, "player/update_chara_detail", {"t_character_id": c1["id"], "lock_flg": 1})
                dispatch(ctx, "player/update_chara_detail", {"t_character_id": c2["id"], "favorite_flg": 1})
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "character/sells", {"t_character_ids": [c1["id"]]})
                self.assertEqual(cm.exception.status, 400)
                dispatch(ctx, "character/sells", {"t_character_ids": [c2["id"]]})
                with ctx.save.tx() as (conn, _delta):
                    self.assertEqual(ctx.save.get_status(conn)["favorite_char_id"], 0)
            finally:
                ctx.save.close()

    def test_keep_gacha_guards_and_no_index_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=11)
            try:
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "gacha_keep/lottery", {"m_gacha_id": 100001, "num": 1})
                self.assertEqual(cm.exception.status, 400)
                lot = dispatch(ctx, "gacha_keep/lottery", {"m_gacha_id": 201008, "num": 10})
                cap = ctx.master.gachas[201008]["keep_gacha_count"]
                ids = [x["id"] for x in lot["gacha_result"]]
                if len(ids) > cap:
                    with self.assertRaises(ApiError) as cm:
                        dispatch(ctx, "gacha_keep/keep", {
                            "m_gacha_id": 201008,
                            "select_count": len(ids),
                            "select_m_gacha_group_item_ids": ids,
                        })
                    self.assertEqual(cm.exception.status, 400)
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "gacha_keep/keep", {
                        "m_gacha_id": 201008,
                        "select_count": 1,
                        "select_m_gacha_group_item_ids": [0],
                    })
                self.assertEqual(cm.exception.status, 400)
            finally:
                ctx.save.close()

    def test_authentic_mode_rejects_spoofed_free_and_projected_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=13)
            ctx.config = ctx.config.apply_patch({
                "gacha": {
                    "mode": "authentic",
                    "price_multiplier": 1.0,
                    "ignore_open_close": True,
                    "ignore_limits": False,
                    "ignore_series_limits": True,
                }
            })
            ctx.save.config = ctx.config
            try:
                paid_banner = next(
                    g for g in ctx.master.gachas.values()
                    if g["gacha_type"] == 3 and g["price_type"] in (2, 3) and g["_gacha_nums"] and g["_gacha_nums"][0] > 0 and g["_prices"] and g["_prices"][0] > 0
                )
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "gacha/do", {"m_gacha_id": paid_banner["id"], "num": paid_banner["_gacha_nums"][0], "is_gacha_free": True})
                self.assertEqual(cm.exception.status, 400)
                # Find a limited banner supporting 10-draw and set sum to limit_num - 1
                limited = next(
                    g for g in ctx.master.gachas.values()
                    if g["limit_type"] and g["limit_num"] >= 10 and 10 in g["_gacha_nums"]
                )
                with ctx.save.tx() as (conn, delta):
                    ctx.save.ensure_seeded(conn, delta, ctx.master)
                    ctx.save.upsert_gacha_sum(conn, delta, {
                        "m_gacha_id": limited["id"],
                        "sum": limited["limit_num"] - 1,
                    })
                with self.assertRaises(ApiError) as cm:
                    dispatch(ctx, "gacha/do", {"m_gacha_id": limited["id"], "num": 10})
                self.assertEqual(cm.exception.status, 400)
            finally:
                ctx.save.close()

    def test_admin_unknown_route_and_wrong_method_do_not_seed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _make_ctx(tmp, seed=17)
            try:
                with _RunningServer(ctx) as srv:
                    st, _ct, _b = _http_request(srv.port, "GET", "/admin/nope")
                    self.assertEqual(st, 404)
                    st, _ct, _b = _http_request(srv.port, "GET", "/admin/reset")
                    self.assertEqual(st, 405)
                    with ctx.save.tx() as (conn, _delta):
                        self.assertEqual(conn.execute("SELECT COUNT(*) FROM t_player_profile").fetchone()[0], 0)
            finally:
                ctx.save.close()


if __name__ == "__main__":
    unittest.main()
