"""Overlord's Tower, Item World and Dark Gate RPCs."""
from .. import endgame
from ..battle_engine import _number, _require
from ..save import _one, now_str


def tower_index(ctx, params):
    with ctx.save.tx() as (conn, _):
        return endgame.tower_index(ctx, conn)


def tower_start(ctx, params):
    with ctx.save.tx() as (conn, delta):
        return endgame.start_tower(ctx, conn, params)


def item_world_index(ctx, params):
    with ctx.save.tx() as (conn, _):
        return endgame.item_world_index(ctx, conn)


def item_world_start(ctx, params):
    with ctx.save.tx() as (conn, delta):
        return endgame.start_item_world(ctx, conn, params)


def gate_unlock(ctx, params):
    area = _number(params.get("m_area_id"), 1)
    use_key = params.get("use_key", False)
    _require(type(use_key) is bool, "Invalid use_key")
    gate = endgame.tables(ctx.master).gates.get(area)
    _require(gate, "Unknown gate")
    with ctx.save.tx() as (conn, delta):
        old = _one(conn, "t_gate", m_area_id=area)
        used = old["use_item_num"] if old else 0
        _require(used < gate["max_use_item"], "Gate key limit reached")
        if use_key or ctx.config.gacha.mode != "unlimited":
            ctx.save.spend_item(conn, delta, gate["m_item_id"], 1)
        row = ctx.save._merge_row(conn, delta, "t_gate", dict(m_area_id=area),
                                  dict(use_item_num=used + 1, use_item_at=now_str()))
        return dict(after_t_gate=row, after_t_data=delta.to_update_player_data())


HANDLERS = {
    "tower/index": tower_index,
    "tower/start": tower_start,
    "item_world/index": item_world_index,
    "item_world/start": item_world_start,
    "gate/unlock": gate_unlock,
}
