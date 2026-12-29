"""Read-only battle payload builder for the Phase 3 interactive combat engine."""
from __future__ import annotations

import json
from threading import Lock
from weakref import WeakKeyDictionary

from .progression import STATS as _STATS, innocent_stat_bonuses, retrofit_element_resists

RULES_VERSION = "p3.5"
_CLEAN_DEL_FLGS = (0, [], None, "")

_MASTER_CACHE: WeakKeyDictionary = WeakKeyDictionary()
_CACHE_LOCK = Lock()


def fnv1a32(text: str) -> int:
    """Return unsigned 32-bit FNV-1a hash for deterministic battle seeding."""
    h = 0x811C9DC5
    for byte in text.encode("utf-8"):
        h = ((h ^ byte) * 0x01000193) & 0xFFFFFFFF
    return h


def _int_list(row, column, context, warnings) -> list[int]:
    raw = row[column]
    try:
        values = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(values, list) and all(type(v) in (int, str) for v in values):
            return [int(v) for v in values]
    except (ValueError, RecursionError):
        pass
    warnings.append(f"malformed integer list {column} for {context}")
    return []


def _check_lengths(context, warnings, **columns):
    if len({len(v) for v in columns.values()}) > 1:
        warnings.append(f"length mismatch for {context}: {', '.join(columns)}")


def _new_cache() -> dict:
    return {
        "crit": None,
        "rank_bands": None,
        "commands": {},
        "evilities": {},
        "enemy_ai": {},
        "enemy_angry": {},
        "enemy_ls": {},
        "enemy_warnings": {},
    }


def _get_cache(master) -> dict:
    with _CACHE_LOCK:
        try:
            cache = _MASTER_CACHE.get(master)
            if cache is None:
                cache = _new_cache()
                _MASTER_CACHE[master] = cache
            return cache
        except TypeError:
            return _new_cache()


def _load_crit(master, cache: dict) -> dict[str, list[int]]:
    with _CACHE_LOCK:
        if cache["crit"] is None:
            rows = master._query(
                "SELECT weapon_type, base_rate, base_damage "
                "FROM m_criticalbaserate ORDER BY weapon_type"
            )
            cache["crit"] = {
                str(int(r["weapon_type"])): [int(r["base_rate"]), int(r["base_damage"])]
                for r in rows
            }
        return {k: list(v) for k, v in cache["crit"].items()}


def _load_rank_bands(master, cache: dict) -> dict[int, list[tuple[int, int, int]]]:
    with _CACHE_LOCK:
        if cache["rank_bands"] is None:
            rows = master._query(
                "SELECT effect_target, rank, effect_value_min, effect_value_max "
                "FROM m_commandrank ORDER BY effect_target, rank"
            )
            bands: dict[int, list[tuple[int, int, int]]] = {}
            for r in rows:
                bands.setdefault(int(r["effect_target"]), []).append(
                    (int(r["effect_value_min"]), int(r["effect_value_max"]), int(r["rank"]))
                )
            cache["rank_bands"] = bands
        return cache["rank_bands"]


def _compute_rank(
    rank_bands: dict[int, list[tuple[int, int, int]]],
    types: list[int],
    v_min: list[int],
    targets: list[int],
) -> int:
    try:
        idx = types.index(1)
    except ValueError:
        return 0
    if idx >= len(v_min):
        return 0
    val = v_min[idx]
    tgt = targets[idx] if idx < len(targets) else 1
    effect_target = 2 if tgt == 2 else 1
    bands = rank_bands.get(effect_target) or rank_bands.get(1) or ()
    for lo, hi, rank in bands:
        if lo <= val <= hi:
            return rank
    if bands and val > bands[-1][1]:
        return bands[-1][2]
    return 0


def _decode_command(row: dict, rank_bands: dict[int, list[tuple[int, int, int]]]) -> dict:
    context = f"m_command {row['id']}"
    issues = []

    def column(name):
        return _int_list(row, name, context, issues)

    types = column("command_types")
    v_min = column("effect_values_min")
    targets = column("effect_targets")
    result = {
        "_warnings": issues,
        "name_battle": str(row["name_battle"] or ""),
        "category": int(row["command_category"]),
        "attr": int(row["attr"]),
        "rel": int(row["relational_param"]),
        "sp": [
            int(row["sp_min"]),
            int(row["sp_max_30"]),
            int(row["sp_max_40"]),
            int(row["sp_max_50"]),
        ],
        "types": types,
        "v_min": v_min,
        "v_max": {
            "30": column("effect_values_max_30"),
            "40": column("effect_values_max_40"),
            "50": column("effect_values_max_50"),
        },
        "variance": column("variance_rates"),
        "sub_min": column("effect_values_sub_min"),
        "sub_max": column("effect_values_sub_max"),
        "targets": targets,
        "trigger": {
            "types": column("trigger_types"),
            "params": column("trigger_type_params"),
            "targets": column("trigger_targets"),
        },
        "continuous": column("continuous_attack_rates"),
        "rank": _compute_rank(rank_bands, types, v_min, targets),
    }
    _check_lengths(context, issues, command_types=types, effect_values_min=v_min,
                   effect_targets=targets, **result["v_max"])
    _check_lengths(context, issues, effect_values_sub_min=result["sub_min"],
                   effect_values_sub_max=result["sub_max"])
    _check_lengths(context + " trigger", issues, **result["trigger"])
    return result


def _copy_command(cmd: dict) -> dict:
    return {
        "name_battle": cmd["name_battle"],
        "category": cmd["category"],
        "attr": cmd["attr"],
        "rel": cmd["rel"],
        "sp": list(cmd["sp"]),
        "types": list(cmd["types"]),
        "v_min": list(cmd["v_min"]),
        "v_max": {k: list(v) for k, v in cmd["v_max"].items()},
        "variance": list(cmd["variance"]),
        "sub_min": list(cmd["sub_min"]),
        "sub_max": list(cmd["sub_max"]),
        "targets": list(cmd["targets"]),
        "trigger": {k: list(v) for k, v in cmd["trigger"].items()},
        "continuous": list(cmd["continuous"]),
        "rank": cmd["rank"],
    }


def _fetch_commands(master, cache: dict, cmd_ids: set[int], warnings) -> dict[int, dict]:
    if not cmd_ids:
        return {}
    rank_bands = _load_rank_bands(master, cache)
    with _CACHE_LOCK:
        cached = cache["commands"]
        missing = [cid for cid in sorted(cmd_ids) if cid not in cached]
    if missing:
        fetched: dict[int, dict | None] = dict.fromkeys(missing, None)
        for start in range(0, len(missing), 500):
            batch = missing[start:start + 500]
            marks = ",".join("?" for _ in batch)
            rows = master._query(
                "SELECT id, name_battle, command_category, attr, relational_param, "
                "sp_min, sp_max_30, sp_max_40, sp_max_50, command_types, "
                "effect_values_min, effect_values_max_30, effect_values_max_40, "
                "effect_values_max_50, variance_rates, effect_values_sub_min, "
                "effect_values_sub_max, effect_targets, trigger_types, "
                "trigger_type_params, trigger_targets, continuous_attack_rates "
                f"FROM m_command WHERE id IN ({marks})",
                *batch,
            )
            for r in rows:
                fetched[int(r["id"])] = _decode_command(r, rank_bands)
        with _CACHE_LOCK:
            cache["commands"].update(fetched)
    with _CACHE_LOCK:
        cached = cache["commands"]
        for ident in sorted(cmd_ids):
            if cached.get(ident):
                warnings.extend(cached[ident]["_warnings"])
        return {cid: _copy_command(cached[cid]) for cid in sorted(cmd_ids) if cached.get(cid) is not None}


def _decode_evility(row: dict) -> dict:
    context = f"m_leaderskill {row['id']}"
    issues = []

    def column(name):
        return _int_list(row, name, context, issues)

    result = {
        "_warnings": issues,
        "timing": int(row["timing_type"]),
        "tt": int(row["trigger_target"]),
        "ts": int(row["trigger_status"]),
        "tp": int(row["trigger_param"]),
        "tp2": int(row["trigger_param2"]),
        "target": int(row["target_type"]),
        "target_params": column("target_params"),
        "effect": int(row["effect_type"]),
        "effect_params": column("effect_type_params"),
        "value": int(row["effect_value_min"]),
        "turns": column("effect_turn"),
        "correct": int(row["effect_correct_type"]),
        "description": str(row["description"] or ""),
    }
    return result


def _copy_evility(ev: dict) -> dict:
    return {
        **ev,
        "target_params": list(ev["target_params"]),
        "effect_params": list(ev["effect_params"]),
        "turns": list(ev["turns"]),
    }


def _fetch_evilities(master, cache: dict, ls_ids: set[int], warnings) -> dict[int, dict]:
    if not ls_ids:
        return {}
    with _CACHE_LOCK:
        cached = cache["evilities"]
        missing = [lid for lid in sorted(ls_ids) if lid not in cached]
    if missing:
        fetched: dict[int, dict | None] = dict.fromkeys(missing, None)
        for start in range(0, len(missing), 500):
            batch = missing[start:start + 500]
            marks = ",".join("?" for _ in batch)
            rows = master._query(
                "SELECT id, timing_type, trigger_target, trigger_status, trigger_param, "
                "trigger_param2, target_type, target_params, effect_type, "
                "effect_type_params, effect_value_min, effect_turn, "
                "effect_correct_type, description "
                f"FROM m_leaderskill WHERE id IN ({marks})",
                *batch,
            )
            for r in rows:
                fetched[int(r["id"])] = _decode_evility(r)
        with _CACHE_LOCK:
            cache["evilities"].update(fetched)
    with _CACHE_LOCK:
        cached = cache["evilities"]
        for ident in sorted(ls_ids):
            if cached.get(ident):
                warnings.extend(cached[ident]["_warnings"])
        return {lid: _copy_evility(cached[lid]) for lid in sorted(ls_ids) if cached.get(lid) is not None}


def _fetch_enemy_extras(
    master, cache: dict, enemy_ids: list[int], battle_type: int, warnings
) -> tuple[dict[int, list[dict]], dict[int, dict | None], dict[int, list[int]]]:
    if not enemy_ids:
        return {}, {}, {}
    unique_ids = sorted(set(enemy_ids))
    with _CACHE_LOCK:
        missing = [eid for eid in unique_ids if (eid, battle_type) not in cache["enemy_ai"]]
    if missing:
        issues = {(eid, battle_type): [] for eid in missing}
        ai_map: dict[tuple[int, int], list[dict]] = {(eid, battle_type): [] for eid in missing}
        angry_map: dict[tuple[int, int], dict | None] = dict.fromkeys(
            ((eid, battle_type) for eid in missing), None
        )
        ls_map: dict[tuple[int, int], list[int]] = {(eid, battle_type): [] for eid in missing}
        for start in range(0, len(missing), 500):
            batch = missing[start:start + 500]
            marks = ",".join("?" for _ in batch)
            ai_rows = master._query(
                "SELECT id, m_enemy_id, priority, m_command_id, command_lv, "
                "trigger_target, trigger_status, trigger_param, use_count, rate, "
                "target_status, target_param "
                f"FROM m_enemyaicommand WHERE battle_type=? AND m_enemy_id IN ({marks}) "
                "ORDER BY priority, id",
                battle_type,
                *batch,
            )
            for r in ai_rows:
                ai_map[(int(r["m_enemy_id"]), battle_type)].append(
                    {
                        "id": int(r["id"]),
                        "priority": int(r["priority"]),
                        "cmd": int(r["m_command_id"]),
                        "lv": int(r["command_lv"]),
                        "tt": int(r["trigger_target"]),
                        "ts": int(r["trigger_status"]),
                        "tp": int(r["trigger_param"]),
                        "uses": int(r["use_count"]),
                        "rate": int(r["rate"]),
                        "xs": int(r["target_status"]),
                        "xp": int(r["target_param"]),
                    }
                )
            angry_rows = master._query(
                "SELECT m_enemy_id, angry_params, angry_commands "
                f"FROM m_angryenemy WHERE battle_type=? AND m_enemy_id IN ({marks})",
                battle_type,
                *batch,
            )
            for r in angry_rows:
                key = (int(r["m_enemy_id"]), battle_type)
                context = f"enemy {key[0]}"
                params = _int_list(r, "angry_params", context, issues[key])
                cmds = _int_list(r, "angry_commands", context, issues[key])
                _check_lengths(context, issues[key], angry_params=params, angry_commands=cmds)
                pairs = [(p, c) for p, c in zip(params, cmds) if p and c]
                angry_map[(int(r["m_enemy_id"]), battle_type)] = {
                    "params": [p for p, _ in pairs],
                    "commands": [c for _, c in pairs],
                }
            ls_rows = master._query(
                "SELECT m_enemy_id, enemy_leader_skill_ids "
                f"FROM m_enemyleaderskill WHERE battle_type=? AND m_enemy_id IN ({marks})",
                battle_type,
                *batch,
            )
            for r in ls_rows:
                key = (int(r["m_enemy_id"]), battle_type)
                ids = _int_list(r, "enemy_leader_skill_ids", f"enemy {key[0]}", issues[key])
                ls_map[key] = [lid for lid in ids if lid]
        with _CACHE_LOCK:
            cache["enemy_ai"].update(ai_map)
            cache["enemy_angry"].update(angry_map)
            cache["enemy_ls"].update(ls_map)
            cache["enemy_warnings"].update(issues)
    with _CACHE_LOCK:
        for eid in unique_ids:
            warnings.extend(cache["enemy_warnings"][(eid, battle_type)])
        return (
            {eid: [dict(row) for row in cache["enemy_ai"][(eid, battle_type)]] for eid in unique_ids},
            {
                eid: (
                    {
                        "params": list(val["params"]),
                        "commands": list(val["commands"]),
                    }
                    if (val := cache["enemy_angry"][(eid, battle_type)]) is not None
                    else None
                )
                for eid in unique_ids
            },
            {eid: list(cache["enemy_ls"][(eid, battle_type)]) for eid in unique_ids},
        )


def _preview_waves(master, stage_id: int) -> list[dict]:
    groups = master.get_stage_enemy_groups(stage_id)
    waves = []
    seen_waves: set[int] = set()
    for group in groups:
        wave_no = int(group["wave"])
        if wave_no in seen_waves:
            continue
        seen_waves.add(wave_no)
        positions = master.get_enemy_group_positions(int(group["id"]))
        waves.append({"wave": wave_no, "positions": positions})
    return waves


def _resolve_party_raw(
    ctx, conn, t_char_ids: list[int], warnings: list[str]
) -> tuple[list[dict], set[int], set[int]]:
    master, save = ctx.master, ctx.save
    weapons_by_char: dict[int, list[dict]] = {}
    for w in save.get_weapons(conn):
        cid = w.get("set_chara_id", 0)
        if cid and w.get("del_flg") in _CLEAN_DEL_FLGS:
            weapons_by_char.setdefault(int(cid), []).append(w)

    equips_by_char: dict[int, list[dict]] = {}
    for eq in save.get_equipments(conn):
        cid = eq.get("set_chara_id", 0)
        if cid and eq.get("del_flg") in _CLEAN_DEL_FLGS:
            equips_by_char.setdefault(int(cid), []).append(eq)

    sockets: dict[int, list[dict]] = {}
    try:
        innocents = save.get_innocents(conn)
    except (ValueError, RecursionError):
        # SaveStore normally decodes JSON eagerly. Isolate malformed saved effects
        # so the other sockets still contribute to this read-only preview.
        innocents = [dict(r) for r in conn.execute(
            "SELECT place, place_id, m_innocent_id, effect_values FROM t_innocent")]
    for innocent in innocents:
        if innocent["place"]:
            sockets.setdefault(innocent["place_id"], []).append(innocent)

    cmd_lvs: dict[tuple[int, int], int] = {}
    for row in save.get_character_commands(conn):
        key = (int(row["t_character_id"]), int(row["m_command_id"]))
        cmd_lvs[key] = max(cmd_lvs.get(key, 1), int(row["lv"]))

    party_entries: list[dict] = []
    needed_cmds: set[int] = set()
    needed_evilities: set[int] = set()

    for slot_idx, raw_cid in enumerate(t_char_ids, 1):
        tcid = int(raw_cid)
        if not tcid:
            continue
        char = save.get_character(conn, tcid)
        if char is None or char.get("del_flg"):
            warnings.append(f"missing t_character {tcid}")
            continue
        mcid = int(char["m_character_id"])
        mchar = master.characters.get(mcid)
        if mchar is None:
            warnings.append(f"missing m_character {mcid} for t_character {tcid}")
            continue

        char_weapons = weapons_by_char.get(tcid, [])
        char_equips = equips_by_char.get(tcid, [])
        weapon_stats = dict.fromkeys(_STATS, 0)
        stats = {stat: int(char[stat]) for stat in _STATS}
        for gear in char_weapons + char_equips:
            bonuses = innocent_stat_bonuses(master, gear, sockets.get(gear["id"], ()))
            for stat in _STATS:
                value = int(gear[stat]) + bonuses[stat]
                stats[stat] += value
                if "m_weapon_id" in gear:
                    weapon_stats[stat] += value

        weapon_type = 0
        if char_weapons:
            mwid = int(char_weapons[0]["m_weapon_id"])
            mw = master.weapons.get(mwid)
            if mw is None:
                warnings.append(f"missing m_weapon {mwid} for t_character {tcid}")
            else:
                weapon_type = int(mw["weapon_type"])
        wm_lv = int(char.get(f"weapon_mastery_rank_{weapon_type}", 0)) if 1 <= weapon_type <= 9 else 0

        raw_cmds: list[tuple[int, int]] = []
        for idx in range(1, 5):
            cmd_id = int(char.get(f"m_command_id_{idx}", 0) or 0)
            if cmd_id:
                lv = cmd_lvs.get((tcid, cmd_id), 1)
                raw_cmds.append((cmd_id, lv))
                needed_cmds.add(cmd_id)

        raw_evilities: list[int] = []
        main_ls = int(char.get("m_leader_skill_id", 0) or 0)
        if main_ls:
            raw_evilities.append(main_ls)
            add_ls = int(mchar.get("additional_m_leader_skill_id", 0) or 0)
            if add_ls and main_ls == int(mchar.get("m_leader_skill_id", 0) or 0):
                raw_evilities.append(add_ls)
        for sub_idx in range(1, 4):
            if char.get(f"unlock_m_leader_skill_sub_{sub_idx}"):
                sub_ls = int(char.get(f"m_leader_skill_id_sub_{sub_idx}", 0) or 0)
                if sub_ls:
                    raw_evilities.append(sub_ls)
                    add_sub = int(mchar.get(f"additional_m_leader_skill_id_sub_{sub_idx}", 0) or 0)
                    if add_sub and sub_ls == int(mchar.get(f"m_leader_skill_id_sub_{sub_idx}", 0) or 0):
                        raw_evilities.append(add_sub)
        evilities = list(dict.fromkeys(raw_evilities))
        needed_evilities.update(evilities)

        party_entries.append(
            {
                "uid": f"p{slot_idx}",
                "t_character_id": tcid,
                "m_character_id": mcid,
                "name": str(char.get("nickname") or mchar["name"]),
                "lv": int(char["lv"]),
                "character_type": int(mchar["character_type"]),
                "gender": int(mchar["gender"]),
                **stats,
                "weapon_stats": weapon_stats,
                "weapon_type": weapon_type,
                "wm_lv": wm_lv,
                "attr": [
                    int(mchar["attr_" + element]) + bonus
                    for element, bonus in zip(("fire", "water", "wind", "star"),
                                              retrofit_element_resists(master, char))
                ],
                "resist": [
                    int(mchar["resist_poison"]),
                    int(mchar["resist_paralyze"]),
                    int(mchar["resist_sleep"]),
                    int(mchar["resist_forget"]),
                ],
                "_raw_cmds": raw_cmds,
                "_raw_evilities": evilities,
                "linkage": {
                    "base": int(mchar["linkage_base"]),
                    "correct": int(mchar["linkage_correct"]),
                    "ids": _int_list(mchar, "linkage_character_ids", f"m_character {mcid}", warnings),
                },
                "voice_dir": str(mcid),
            }
        )

    return party_entries, needed_cmds, needed_evilities


def build_battle_payload(
    ctx,
    conn,
    *,
    session: dict | None = None,
    m_stage_id: int | None = None,
    t_deck_no: int | None = None,
) -> dict:
    """Build the read-only Phase 3 battle payload for a session or stage preview."""
    master, save = ctx.master, ctx.save
    cache = _get_cache(master)
    warnings: list[str] = []

    if session is None:
        if m_stage_id is None:
            session = save.get_active_battle_session(conn)
            if session is None:
                raise ValueError("No active battle session")
        else:
            if type(m_stage_id) is not int or m_stage_id <= 0:
                raise ValueError("Invalid stage ID")
            stage = master.get_stage(m_stage_id)
            if stage is None:
                raise ValueError(f"Unknown stage: {m_stage_id}")
            stage_id = m_stage_id
            sid = 0
            created_at = ""
            seed = fnv1a32(f"0|{stage_id}|preview")
            battle_type = 1
            wave_groups = _preview_waves(master, stage_id)
            t_stage = save.get_clear_stage(conn, stage_id, int(stage["rank"])) or {"clear_num": 0}
            if t_deck_no is None:
                status = save.get_status(conn)
                deck_no = int(status["deck_no"]) if status and status.get("deck_no") else 1
            else:
                if type(t_deck_no) is not int or t_deck_no < 0:
                    raise ValueError("Invalid deck number")
                deck_no = t_deck_no
            deck = save.get_deck(conn, deck_no) if deck_no else None
            if t_deck_no is not None and t_deck_no > 0 and deck is None:
                raise ValueError(f"Unknown deck: {t_deck_no}")
            t_char_ids = [int(deck[f"pos{i}"]) for i in range(1, 6) if deck and deck.get(f"pos{i}")]
    if session is not None:
        if not isinstance(session, dict) or "id" not in session or "m_stage_id" not in session:
            raise ValueError("Invalid battle session")
        sid = int(session["id"])
        stage_id = int(session["m_stage_id"])
        if m_stage_id is not None and int(m_stage_id) != stage_id:
            raise ValueError(f"Stage mismatch: session has {stage_id}, got {m_stage_id}")
        if session.get("battle_type") in (2, 3):
            from .endgame import build_endgame_payload
            return build_endgame_payload(ctx, conn, session)
        stage = master.get_stage(stage_id)
        if stage is None:
            raise ValueError(f"Unknown stage: {stage_id}")
        resp = session.get("response_json")
        if isinstance(resp, str):
            resp = json.loads(resp)
        if not isinstance(resp, dict):
            raise ValueError("Invalid session response_json")
        raw_party = session.get("t_character_ids", [])
        if isinstance(raw_party, str):
            raw_party = json.loads(raw_party)
        t_char_ids = [int(c) for c in raw_party]
        created_at = str(resp.get("created_at") or session.get("started_at") or "")
        seed = fnv1a32(f"{sid}|{created_at}")
        wave_groups = resp.get("wave_enemy_group") or []
        t_stage = resp.get("t_stage") or save.get_clear_stage(conn, stage_id, int(stage["rank"])) or {
            "clear_num": 0
        }
        battle_type = int(session.get("battle_type") or resp.get("battle_type") or 1)

    party_entries, needed_cmds, needed_evilities = _resolve_party_raw(ctx, conn, t_char_ids, warnings)

    raw_enemy_ids: list[int] = []
    for group in wave_groups:
        for pos in group.get("positions", ()):
            raw_enemy_ids.append(int(pos["m_enemy_id"]))
    enemy_rows = master.get_enemies(raw_enemy_ids)

    waves: list[dict] = []
    present_enemy_ids: list[int] = []
    missing_enemy_warned: set[int] = set()
    for group in wave_groups:
        wave_no = int(group["wave"])
        wave_enemies: list[dict] = []
        for pos in group.get("positions", ()):
            eid = int(pos["m_enemy_id"])
            if eid not in enemy_rows:
                if eid not in missing_enemy_warned:
                    warnings.append(f"missing m_enemy {eid}")
                    missing_enemy_warned.add(eid)
                continue
            slot = int(pos["position"])
            wave_enemies.append({"slot": slot, "m_enemy_id": eid, "uid": f"e{wave_no}-{slot}"})
            present_enemy_ids.append(eid)
        waves.append({"wave": wave_no, "enemies": wave_enemies})

    ai_map, angry_map, enemy_ls_map = _fetch_enemy_extras(master, cache, present_enemy_ids, battle_type, warnings)

    enemies_raw: dict[int, dict] = {}
    for eid in dict.fromkeys(present_enemy_ids):
        row = enemy_rows[eid]
        mcid = int(row["m_character_id"])
        mchar = master.characters.get(mcid)
        if mchar is None and mcid:
            warnings.append(f"missing m_character {mcid} for enemy {eid}")

        weapon_type = 0
        mwid = int(row["m_weapon_id"] or 0)
        if mwid:
            mw = master.weapons.get(mwid)
            if mw is None:
                warnings.append(f"missing m_weapon {mwid} for enemy {eid}")
                if mchar is not None:
                    weapon_type = int(mchar["best_weapon_type"])
            else:
                weapon_type = int(mw["weapon_type"])
        elif mchar is not None:
            weapon_type = int(mchar["best_weapon_type"])

        if row["overwrite_attr"] or mchar is None:
            attr = [int(row["attr_fire"]), int(row["attr_water"]), int(row["attr_wind"]), int(row["attr_star"])]
        else:
            attr = [
                int(mchar["attr_fire"]),
                int(mchar["attr_water"]),
                int(mchar["attr_wind"]),
                int(mchar["attr_star"]),
            ]

        slot_cmd_ids: dict[int, int] = {}
        raw_slot_cmds: list[tuple[int, int, int]] = []
        for idx in range(1, 5):
            cid = int(row[f"m_command_id_{idx}"] or 0)
            lv = int(row[f"command_lv_{idx}"] or 1)
            if cid:
                slot_cmd_ids[idx] = cid
                raw_slot_cmds.append((idx, cid, lv))
                needed_cmds.add(cid)

        fixed_cmds_raw = _int_list(row, "fixed_turn_command", f"enemy {eid}", warnings)
        fixed_turns_raw = _int_list(row, "fixed_turn_command_turn", f"enemy {eid}", warnings)
        _check_lengths(f"enemy {eid}", warnings, fixed_turn_command=fixed_cmds_raw,
                       fixed_turn_command_turn=fixed_turns_raw)
        fixed_pairs = [(c, t) for c, t in zip(fixed_cmds_raw, fixed_turns_raw) if c and t]
        for c, _ in fixed_pairs:
            resolved = slot_cmd_ids.get(c, 0) if 1 <= c <= 4 else c
            if resolved:
                needed_cmds.add(resolved)

        reg_cmd = int(row["regularly_turn_command"] or 0)
        reg_turn = int(row["regularly_turn_command_turn"] or 0)
        if reg_cmd and reg_turn:
            resolved = slot_cmd_ids.get(reg_cmd, 0) if 1 <= reg_cmd <= 4 else reg_cmd
            if resolved:
                needed_cmds.add(resolved)

        ai_rows = ai_map.get(eid, [])
        for ar in ai_rows:
            if ar["cmd"]:
                needed_cmds.add(ar["cmd"])

        angry_data = angry_map.get(eid) or {"params": [], "commands": []}
        for cid in angry_data["commands"]:
            if cid:
                needed_cmds.add(cid)

        ls_ids = enemy_ls_map.get(eid, [])
        needed_evilities.update(ls_ids)

        enemies_raw[eid] = {
            "name": str(row["name"]),
            "enemy_type": int(row["enemy_type"]),
            "m_character_id": mcid,
            "hp": int(row["hp"]),
            "atk": int(row["atk"]),
            "def": int(row["def"]),
            "inte": int(row["inte"]),
            "res": int(row["res"]),
            "spd": int(row["spd"]),
            "weapon_type": weapon_type,
            "attr": attr,
            "resist": [
                int(row["resist_poison"]),
                int(row["resist_paralyze"]),
                int(row["resist_sleep"]),
                int(row["resist_forget"]),
            ],
            "_slot_cmd_ids": slot_cmd_ids,
            "_raw_slot_cmds": raw_slot_cmds,
            "rates": {
                "fine": _int_list(row, "command_rate_fine", f"enemy {eid}", warnings),
                "medium": _int_list(row, "command_rate_medium", f"enemy {eid}", warnings),
                "desperate": _int_list(row, "command_rate_desperate", f"enemy {eid}", warnings),
            },
            "timeline_position": int(row["timeline_position"]),
            "_fixed_pairs": fixed_pairs,
            "_reg_pair": [reg_cmd, reg_turn],
            "_raw_ai": ai_rows,
            "_raw_angry": angry_data,
            "_raw_evilities": ls_ids,
        }

    fetched_cmds = _fetch_commands(master, cache, needed_cmds, warnings)
    fetched_evilities = _fetch_evilities(master, cache, needed_evilities, warnings)

    referenced_cmds: set[int] = set()
    referenced_evilities: set[int] = set()

    party: list[dict] = []
    for entry in party_entries:
        tcid = entry["t_character_id"]
        cmds = []
        for cmd_id, lv in entry.pop("_raw_cmds"):
            cmd_def = fetched_cmds.get(cmd_id)
            if cmd_def is None:
                warnings.append(f"missing m_command {cmd_id} for t_character {tcid}")
                continue
            referenced_cmds.add(cmd_id)
            cmds.append({"id": cmd_id, "lv": lv, "max_lv": 50})
        evs = []
        for ls_id in entry.pop("_raw_evilities"):
            if ls_id not in fetched_evilities:
                warnings.append(f"missing m_leaderskill {ls_id} for t_character {tcid}")
                continue
            referenced_evilities.add(ls_id)
            evs.append(ls_id)
        entry["commands"] = cmds
        entry["evilities"] = evs
        party.append(entry)

    enemies: dict[str, dict] = {}
    for eid, entry in enemies_raw.items():
        slot_cmd_ids = entry.pop("_slot_cmd_ids")
        cmds = [None] * 4
        for idx, cmd_id, lv in entry.pop("_raw_slot_cmds"):
            if cmd_id not in fetched_cmds:
                warnings.append(f"missing m_command {cmd_id} for enemy {eid}")
                continue
            referenced_cmds.add(cmd_id)
            cmds[idx - 1] = [cmd_id, lv]

        fixed_cmds: list[int] = []
        fixed_turns: list[int] = []
        for c, t in entry.pop("_fixed_pairs"):
            resolved = slot_cmd_ids.get(c, 0) if 1 <= c <= 4 else c
            if not resolved:
                warnings.append(f"missing command slot {c} in fixed_turn for enemy {eid}")
                continue
            if resolved not in fetched_cmds:
                warnings.append(f"missing m_command {resolved} in fixed_turn for enemy {eid}")
                continue
            referenced_cmds.add(resolved)
            fixed_cmds.append(c)
            fixed_turns.append(t)

        reg_cmd, reg_turn = entry.pop("_reg_pair")
        if reg_cmd and reg_turn:
            resolved = slot_cmd_ids.get(reg_cmd, 0) if 1 <= reg_cmd <= 4 else reg_cmd
            if not resolved:
                warnings.append(f"missing command slot {reg_cmd} in regular_turn for enemy {eid}")
                reg_cmd, reg_turn = 0, 0
            elif resolved not in fetched_cmds:
                warnings.append(f"missing m_command {resolved} in regular_turn for enemy {eid}")
                reg_cmd, reg_turn = 0, 0
            else:
                referenced_cmds.add(resolved)

        ai_list: list[dict] = []
        for ar in entry.pop("_raw_ai"):
            cid = ar["cmd"]
            if cid not in fetched_cmds:
                warnings.append(f"missing m_command {cid} in ai {ar['id']} for enemy {eid}")
                continue
            referenced_cmds.add(cid)
            ai_list.append(ar)

        raw_angry = entry.pop("_raw_angry")
        angry_params: list[int] = []
        angry_cmds: list[int] = []
        for p, cid in zip(raw_angry["params"], raw_angry["commands"]):
            if cid not in fetched_cmds:
                warnings.append(f"missing m_command {cid} in angry for enemy {eid}")
                continue
            referenced_cmds.add(cid)
            angry_params.append(p)
            angry_cmds.append(cid)

        evs: list[int] = []
        for ls_id in entry.pop("_raw_evilities"):
            if ls_id not in fetched_evilities:
                warnings.append(f"missing m_leaderskill {ls_id} for enemy {eid}")
                continue
            referenced_evilities.add(ls_id)
            evs.append(ls_id)

        entry["commands"] = cmds
        entry["fixed_turn"] = {"cmd": fixed_cmds, "turn": fixed_turns}
        entry["regular_turn"] = [reg_cmd, reg_turn]
        entry["ai"] = ai_list
        entry["angry"] = {"params": angry_params, "commands": angry_cmds}
        entry["evilities"] = evs
        enemies[str(eid)] = entry

    missions = [
        {
            "id": int(m["id"]),
            "condition_type": int(m["condition_type"]),
            "condition_num": int(m["condition_num"]),
            "title": str(m["title"]),
        }
        for m in master.get_stage_missions(stage_id)
    ]

    return {
        "rules_version": RULES_VERSION,
        "session": {
            "battle_session_id": sid,
            "m_stage_id": stage_id,
            "created_at": created_at,
            "seed": seed,
        },
        "stage": {
            "id": stage_id,
            "name": str(stage["name"]),
            "bgm": str(stage["bgm"] or ""),
            "boss_bgm": str(stage["boss_bgm"] or ""),
            "bg_id": int(stage["bg_id"]),
            "auto_flg": int(stage["auto_flg"]),
            "skip_flg": int(stage["skip_flg"]),
            "clear_num": int(t_stage.get("clear_num", 0)),
        },
        "waves": waves,
        "enemies": enemies,
        "party": party,
        "commands": {str(cid): fetched_cmds[cid] for cid in sorted(referenced_cmds)},
        "evilities": {str(lid): fetched_evilities[lid] for lid in sorted(referenced_evilities)},
        "missions": missions,
        "crit": _load_crit(master, cache),
        "warnings": list(dict.fromkeys(warnings)),
    }
