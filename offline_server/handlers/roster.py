"""Roster management, character progression and command handlers."""
from __future__ import annotations

from ..progression import (STATS, level_cap_for_character, recalculate_character_stats,
                           retrofit_ids, sync_learned_commands)
from ..rpc import ApiError, AppContext

HL_ITEM_ID = 101
SUPER_MANA_POTION = 5501


def _integer(value, name, minimum=0, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise _bad(f"{name} must be an integer in {minimum}..{maximum}")
    return value


def _bad(msg: str) -> ApiError:
    return ApiError(400, 400, msg)


def _char_id(params: dict, key: str = "t_character_id") -> int:
    return _integer(params.get(key), key, 1)


def _owned(ctx: AppContext, conn, cid: int) -> dict:
    row = ctx.save.get_character(conn, cid)
    if row is None or row.get("del_flg"):
        raise _bad(f"character not owned: {cid}")
    return row


def handle_character_sells(ctx: AppContext, params: dict) -> dict:
    ids = None
    for key in ("t_character_ids", "delete_t_character_ids", "ids"):
        if key in params:
            ids = params[key]
            break
    if not isinstance(ids, list) or not ids or len(ids) > 1000:
        raise _bad("t_character_ids must be a non-empty list")
    if any(type(i) is not int for i in ids):
        raise _bad("t_character_ids must contain integers")
    ids = list(dict.fromkeys(ids))
    with ctx.save.tx() as (conn, delta):
        total = 0
        for cid in ids:
            row = _owned(ctx, conn, cid)
            if row.get("lock_flg"):
                raise _bad(f"character is locked: {cid}")
            master = ctx.master.characters.get(row["m_character_id"], {})
            total += int(master.get("sell_point") or 0)
        removed = ctx.save.delete_characters(conn, delta, ids)
        status = ctx.save.get_status(conn)
        if status and status["favorite_char_id"] in set(removed):
            ctx.save.update_status(conn, delta, favorite_char_id=0, favorite_m_char_id=0)
        if total > 0:
            ctx.save.add_item(conn, delta, HL_ITEM_ID, total)
        return {
            "after_t_items": list(delta.rows.get("t_player_item", {}).values()),
            "delete_t_character_ids": removed,
            "after_t_weapons": [],
            "after_t_equipments": [],
        }


def handle_update_chara_detail(ctx: AppContext, params: dict) -> dict:
    cid = _char_id(params)
    fields: dict = {}
    if "nickname" in params:
        nick = params["nickname"]
        if not isinstance(nick, str) or len(nick) > 32:
            raise _bad("nickname must be a string (<= 32 chars)")
        fields["nickname"] = nick
    if "lock_flg" in params:
        fields["lock_flg"] = int(bool(params["lock_flg"]))
    with ctx.save.tx() as (conn, delta):
        char = _owned(ctx, conn, cid)
        if fields:
            char = ctx.save.update_character(conn, delta, cid, **fields)
        status = ctx.save.get_status(conn)
        if "favorite_flg" in params:
            # t_character has no favorite column; favorites live on t_player_status.
            if params["favorite_flg"]:
                status = ctx.save.update_status(conn, delta, favorite_char_id=cid,
                                                favorite_m_char_id=char["m_character_id"])
            elif status and status["favorite_char_id"] == cid:
                status = ctx.save.update_status(conn, delta, favorite_char_id=0, favorite_m_char_id=0)
        return {"t_character": char, "t_status": status}


def _status_increments(value) -> dict[str, int]:
    if isinstance(value, list):
        merged: dict = {}
        for entry in value:
            if not isinstance(entry, dict):
                raise _bad("status_ups entries must be objects")
            stat = entry.get("stat", entry.get("status", entry.get("type")))
            num = entry.get("num", entry.get("value", entry.get("n", 1)))
            if not isinstance(stat, str):
                raise _bad("status_ups entry needs a stat name")
            merged[stat] = merged.get(stat, 0) + _integer(num, stat)
        value = merged
    if not isinstance(value, dict):
        raise _bad("status_ups must be an object or list")
    out = {}
    for stat, num in value.items():
        if stat not in STATS[:-1]:  # There is no status_up_spd column.
            raise _bad(f"unknown status: {stat}")
        out[stat] = _integer(num, stat)
    return out


def _update_stats(ctx, conn, delta, char, **fields):
    stats = recalculate_character_stats(ctx.master, {**char, **fields})
    for key, value in {**fields, **stats}.items():
        if isinstance(value, int):
            _integer(value, key)
    return ctx.save.update_character(conn, delta, char["id"], **fields, **stats)


def handle_status_up(ctx: AppContext, params: dict) -> dict:
    cid = _char_id(params)
    increments = _status_increments(params.get("status_ups", {}))
    if "lv" in params and "add_lv" in params:
        raise _bad("choose lv or add_lv")
    with ctx.save.tx() as (conn, delta):
        char = _owned(ctx, conn, cid)
        cap = level_cap_for_character(char, unlimited=ctx.config.gacha.mode == "unlimited")
        fields = {"status_up_" + s: char["status_up_" + s] + n for s, n in increments.items()}
        if "lv" in params:
            fields["lv"] = _integer(params["lv"], "lv", 1, cap)
        elif "add_lv" in params:
            fields["lv"] = min(cap, char["lv"] + _integer(params["add_lv"], "add_lv"))
        if "exp" in params:
            exp = _integer(params["exp"], "exp")
            fields.update(exp=char["exp"] + exp, exp_total=char["exp_total"] + exp)
        if "mana" in params:
            fields["mana"] = char["mana"] + _integer(params["mana"], "mana")
        row = _update_stats(ctx, conn, delta, char, **fields)
        _, row = sync_learned_commands(ctx.save, ctx.master, conn, delta, row)
        ctx.save.upsert_character_collection(conn, delta, row["m_character_id"], row["lv"])
        record = ctx.save.get_record(conn)
        ctx.save.update_record(conn, delta, character_lv_max=max(record["character_lv_max"], row["lv"]))
        return {"after_t_data": delta.to_update_player_data(), "t_character": row}


def handle_rebirth(ctx: AppContext, params: dict) -> dict:
    cid = _char_id(params)
    with ctx.save.tx() as (conn, delta):
        char = _owned(ctx, conn, cid)
        gain = 100 + 10 * (char["lv"] // 10)
        # Battle level lookup uses exp_total, so restart that counter with the new life.
        row = _update_stats(ctx, conn, delta, char, rebirth_num=char["rebirth_num"] + 1,
                            mana=char["mana"] + gain, lv=1, exp=0, exp_total=0)
        record = ctx.save.get_record(conn)
        record = ctx.save.update_record(conn, delta, rebirth_total=record["rebirth_total"] + 1)
        return {"after_character": row, "after_t_items": ctx.save.get_items(conn),
                "after_t_record": record, "mana_gained": gain}


def handle_awakening(ctx: AppContext, params: dict) -> dict:
    cid = _char_id(params)
    materials = params.get("material_t_character_ids", [])
    if not isinstance(materials, list):
        raise _bad("material_t_character_ids must be a list")
    for mid in materials:
        _integer(mid, "material id", 1)
    if cid in materials or len(set(materials)) != len(materials):
        raise _bad("materials must be unique and exclude the target")
    with ctx.save.tx() as (conn, delta):
        char = _owned(ctx, conn, cid)
        if char["lock_flg"] or char["rarity"] >= 6:
            raise _bad("character is locked or at maximum rarity")
        # Offline authentic rule: require exactly one material per current star;
        # unlimited mode allows 0..required (rejecting surplus so extra units are never destroyed).
        required = max(1, char["rarity"])
        if ctx.config.gacha.mode != "unlimited":
            if len(materials) != required:
                raise _bad("awakening requires exact material count")
        elif len(materials) > required:
            raise _bad("too many awakening materials")
        assigned = {deck[f"pos{i}"] for deck in ctx.save.get_decks(conn) for i in range(1, 6)}
        for mid in materials:
            if _owned(ctx, conn, mid)["lock_flg"] or mid in assigned:
                raise _bad(f"material is locked or assigned to a deck: {mid}")
        removed = ctx.save.delete_characters(conn, delta, materials)
        status = ctx.save.get_status(conn)
        if status and status["favorite_char_id"] in removed:
            ctx.save.update_status(conn, delta, favorite_char_id=0, favorite_m_char_id=0)
        row = _update_stats(ctx, conn, delta, char, rarity=char["rarity"] + 1)
        record = ctx.save.get_record(conn)
        record = ctx.save.update_record(conn, delta, awakening_total=record["awakening_total"] + 1)
        return {"after_character": row, "delete_t_character_ids": removed,
                "after_t_record": record, "after_t_data": delta.to_update_player_data()}


def handle_retrofit(ctx: AppContext, params: dict) -> dict:
    cid = _char_id(params)
    steps = _integer(params.get("steps", 1), "steps", 1, 20)
    with ctx.save.tx() as (conn, delta):
        char = _owned(ctx, conn, cid)
        ids = retrofit_ids(char)
        options = ctx.master.character_retrofits.get(char["m_character_id"], ())
        applied = [r for r in options if r["id"] not in ids][:steps]
        if not applied:
            raise _bad("no more retrofits")
        fields = {}
        for upgrade in applied:
            ids.append(upgrade["id"])
            value = upgrade["retrofit_value"]
            if upgrade["retrofit_type"] == 2 and 1 <= value <= 3:
                fields[f"unlock_m_leader_skill_sub_{value}"] = 1
        row = _update_stats(ctx, conn, delta, char, m_character_retrofit_ids=ids, **fields)
        learned, row = sync_learned_commands(ctx.save, ctx.master, conn, delta, row)
        return {"after_character": row, "applied": applied, "learning_commands": learned,
                "after_t_data": delta.to_update_player_data()}


def _reset_mana(master, char):
    ranks = {"mana_rank_" + stat: 0 for stat in STATS}
    refund = sum(master.mana_ranks[i]["need_mana"] for key in ranks
                 for i in range(1, _integer(char[key], key, 0, 30) + 1))
    return dict(ranks, mana=char["mana"] + refund, mana_used=max(0, char["mana_used"] - refund),
                mana_reset_count=char["mana_reset_count"] + 1)


def _rank_up(ctx, conn, delta, char, params):
    if "stat" in params:
        stat = params["stat"]
        if stat not in STATS:
            raise _bad("invalid mana stat")
        key, limit = "mana_rank_" + stat, 30
        kind = None
    else:
        wt = _integer(params["weapon_type"], "weapon_type", 1, 9)
        key, limit = f"weapon_mastery_rank_{wt}", 50
        kind = ctx.master.characters[char["m_character_id"]]["character_type"]
    target = char[key] + _integer(params.get("steps", 1), "steps", 1, limit)
    if target > limit:
        raise _bad("rank exceeds maximum")
    cost = potions = 0
    for rank in range(char[key] + 1, target + 1):
        row = (ctx.master.mana_ranks.get(rank) if kind is None else
               ctx.master.weapon_mastery_ranks.get((kind, rank)))
        if row is None:
            raise _bad("rank unavailable")
        cost += row["need_mana"]
        potions += row.get("need_super_mana_potion", 0)
    if cost > char["mana"]:
        raise _bad("insufficient mana")
    if potions and ctx.config.gacha.mode != "unlimited":
        item = ctx.save.get_item(conn, SUPER_MANA_POTION)
        if not item or item["num"] < potions:
            raise _bad("insufficient Super Mana Potions")
        ctx.save.spend_item(conn, delta, SUPER_MANA_POTION, potions)
    return {key: target, "mana": char["mana"] - cost, "mana_used": char["mana_used"] + cost}


def handle_mana_allocate(ctx: AppContext, params: dict) -> dict:
    cid = _char_id(params)
    if len(params.keys() & {"action", "stat", "weapon_type"}) != 1:
        raise _bad("choose one of reset, stat or weapon_type")
    with ctx.save.tx() as (conn, delta):
        char = _owned(ctx, conn, cid)
        if "action" in params:
            if params["action"] != "reset" or "steps" in params:
                raise _bad("invalid mana reset")
            fields = _reset_mana(ctx.master, char)
        else:
            fields = _rank_up(ctx, conn, delta, char, params)
        row = _update_stats(ctx, conn, delta, char, **fields)
        learned = []
        if "weapon_type" in params:
            learned, row = sync_learned_commands(ctx.save, ctx.master, conn, delta, row)
        return {"after_character": row, "learning_commands": learned,
                "after_t_data": delta.to_update_player_data()}


def handle_update_commands(ctx: AppContext, params: dict) -> dict:
    cid = _char_id(params)
    ids = params.get("command_ids")
    if not isinstance(ids, list) or len(ids) > 4:
        raise _bad("command_ids must be a list of up to four commands")
    chosen = [_integer(i, "command id") for i in ids]
    nonzero = [i for i in chosen if i]
    if len(nonzero) != len(set(nonzero)):
        raise _bad("duplicate command")
    with ctx.save.tx() as (conn, delta):
        _owned(ctx, conn, cid)
        known = {r["m_command_id"] for r in ctx.save.get_character_commands(conn, cid)}
        if not known.issuperset(nonzero):
            raise _bad("unlearned command")
        slots = {f"m_command_id_{i}": cmd for i, cmd in enumerate(chosen + [0] * (4 - len(chosen)), 1)}
        row = ctx.save.update_character(conn, delta, cid, **slots)
        return {"after_character": row, "after_t_data": delta.to_update_player_data()}


def handle_level_command(ctx: AppContext, params: dict) -> dict:
    cid = _char_id(params)
    cmd = _char_id(params, "m_command_id")
    if ("lv" in params) == ("add_lv" in params):
        raise _bad("choose lv or add_lv")
    with ctx.save.tx() as (conn, delta):
        _owned(ctx, conn, cid)
        row = next((r for r in ctx.save.get_character_commands(conn, cid)
                    if r["m_command_id"] == cmd), None)
        if row is None:
            raise _bad("unlearned command")
        lv = params.get("lv")
        if "add_lv" in params:
            lv = row["lv"] + _integer(params["add_lv"], "add_lv", 1, 50)
        row["lv"] = _integer(lv, "lv", 1, 50)
        row = ctx.save._put(conn, delta, "t_character_command", row)
        return {"after_t_character_command": row, "after_t_data": delta.to_update_player_data()}


HANDLERS = {
    "character/sells": handle_character_sells,
    "player/update_chara_detail": handle_update_chara_detail,
    "character/status_up": handle_status_up,
    "character/rebirth": handle_rebirth,
    "character/awakening": handle_awakening,
    "character/retrofit": handle_retrofit,
    "character/mana_allocate": handle_mana_allocate,
    "character/update_commands": handle_update_commands,
    "character/level_command": handle_level_command,
}
