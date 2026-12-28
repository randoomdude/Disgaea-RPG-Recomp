"""Roster handlers: sell, character detail, basic status-up and rebirth."""
from __future__ import annotations

from ..rpc import ApiError, AppContext
from ..save import _one

HL_ITEM_ID = 101
STATS = ("hp", "atk", "def", "inte", "res")
MAX_LV = 9999


def _bad(msg: str) -> ApiError:
    return ApiError(400, 400, msg)


def _char_id(params: dict, key: str = "t_character_id") -> int:
    value = params.get(key)
    if type(value) is not int or value <= 0:
        raise _bad(f"{key} must be a positive integer")
    return value


def _owned(ctx: AppContext, conn, cid: int) -> dict:
    row = ctx.save.get_character(conn, cid)
    if row is None:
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
            merged[stat] = merged.get(stat, 0) + (num if type(num) is int else 0)
        value = merged
    if not isinstance(value, dict):
        raise _bad("status_ups must be an object or list")
    out = {}
    for stat, num in value.items():
        if stat not in STATS:
            raise _bad(f"unknown status: {stat}")
        if type(num) is not int or num < 0:
            raise _bad(f"status_ups.{stat} must be a non-negative integer")
        out[stat] = num
    return out


def handle_status_up(ctx: AppContext, params: dict) -> dict:
    cid = _char_id(params)
    updates: dict = {}
    increments = _status_increments(params["status_ups"]) if "status_ups" in params else {}
    for key in ("exp", "lv"):
        if key in params and (type(params[key]) is not int or params[key] < 0):
            raise _bad(f"{key} must be a non-negative integer")
    if "lv" in params and not 1 <= params["lv"] <= MAX_LV:
        raise _bad("lv out of range")
    with ctx.save.tx() as (conn, delta):
        char = _owned(ctx, conn, cid)
        for stat, num in increments.items():
            col = f"status_up_{stat}"
            updates[col] = char[col] + num
        if "lv" in params:
            updates["lv"] = params["lv"]
            ctx.save.upsert_character_collection(conn, delta, char["m_character_id"], params["lv"])
        if "exp" in params:
            updates["exp"] = char["exp"] + params["exp"]
            updates["exp_total"] = char["exp_total"] + params["exp"]
        if updates:
            ctx.save.update_character(conn, delta, cid, **updates)
        return {"after_t_data": delta.to_update_player_data()}


def handle_rebirth(ctx: AppContext, params: dict) -> dict:
    cid = _char_id(params)
    with ctx.save.tx() as (conn, delta):
        char = _owned(ctx, conn, cid)
        row = ctx.save.update_character(conn, delta, cid, rebirth_num=char["rebirth_num"] + 1,
                                        lv=1, exp=0)
        record = _one(conn, "t_player_record", t_player_id=1)
        if record is not None:
            record = ctx.save._put(conn, delta, "t_player_record",
                                   {"t_player_id": 1, "rebirth_total": record["rebirth_total"] + 1})
        return {"after_character": row, "after_t_items": ctx.save.get_items(conn),
                "after_t_record": record}


HANDLERS = {
    "character/sells": handle_character_sells,
    "player/update_chara_detail": handle_update_chara_detail,
    "character/status_up": handle_status_up,
    "character/rebirth": handle_rebirth,
}
