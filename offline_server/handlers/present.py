"""Present box handlers."""
from __future__ import annotations

from ..rpc import ApiError, AppContext
from ..save import _one

MAX_GRANT = 100
# present_type 5 is intentionally unsupported (never granted, never marked received).
SUPPORTED_TYPES = {1, 2, 3, 4, 6, 8, 9, 10}


def _bad(msg: str) -> ApiError:
    return ApiError(400, 400, msg)


def handle_present_index(ctx: AppContext, params: dict) -> dict:
    with ctx.save.tx() as (conn, delta):
        return {"t_presents": ctx.save.get_presents(conn, status=0)}


def _num(row: dict) -> int:
    return max(1, min(int(row["present_num"] or 1), MAX_GRANT))


def _grant(ctx: AppContext, conn, delta, row: dict) -> bool:
    from .. import gacha_engine
    kind, pid = row["present_type"], row["present_id"]
    s, m = ctx.save, ctx.master
    if kind == 1:
        if pid not in m.items:
            return False
        s.add_item(conn, delta, pid, max(0, int(row["present_num"])))
    elif kind == 2:
        if pid not in m.characters:
            return False
        for _ in range(_num(row)):
            gacha_engine.grant_character(ctx, conn, delta, pid, rarity=row["present_rarity"] or None)
    elif kind in (3, 4):
        table, col, master = (("t_weapon", "m_weapon_id", m.weapons) if kind == 3
                              else ("t_equipment", "m_equipment_id", m.equipments))
        if pid not in master:
            return False
        for _ in range(_num(row)):
            s._put(conn, delta, table, {col: pid, "lv": 1, "lv_max": 0,
                                        "rarity_value": row["present_rarity"]}, insert=True)
    elif kind == 6:
        existing = _one(conn, "t_home_customize", m_home_customize_id=pid)
        s._put(conn, delta, "t_home_customize",
               {**({"id": existing["id"]} if existing else {}), "m_home_customize_id": pid, "new_flg": 1})
    elif kind == 8:
        for _ in range(_num(row)):
            s._put(conn, delta, "t_innocent", {"m_innocent_id": pid, "effect_rank": row["present_rarity"],
                                               "innocent_type": row["option_value"]}, insert=True)
    elif kind == 9:
        existing = _one(conn, "t_memory", m_memory_id=pid)
        s._put(conn, delta, "t_memory",
               {**({"id": existing["id"]} if existing else {}), "m_memory_id": pid,
                "piece_num": (existing["piece_num"] if existing else 0) + max(1, int(row["present_num"]))})
    elif kind == 10:
        existing = _one(conn, "t_award", m_award_id=pid)
        if not existing:
            s._put(conn, delta, "t_award", {"m_award_id": pid, "m_character_id": row["option_value"]},
                   insert=True)
    return True


def handle_present_receive(ctx: AppContext, params: dict) -> dict:
    ids = params.get("receive_ids", [])
    if ids is None:
        ids = []
    if not isinstance(ids, list) or len(ids) > 1000 or any(type(i) is not int for i in ids):
        raise _bad("receive_ids must be a list of integers")
    with ctx.save.tx() as (conn, delta):
        eligible = []
        for pid in dict.fromkeys(ids):
            row = _one(conn, "t_present", id=pid, status=0)
            if row and row["present_type"] in SUPPORTED_TYPES:
                eligible.append(row)
        granted = [row["id"] for row in eligible if _grant(ctx, conn, delta, row)]
        ctx.save.mark_presents_received(conn, delta, granted)
        return {"after_t_data": delta.to_update_player_data(),
                "after_present_count": len(ctx.save.get_presents(conn, status=0))}


HANDLERS = {
    "present/index": handle_present_index,
    "present/receive": handle_present_receive,
}
