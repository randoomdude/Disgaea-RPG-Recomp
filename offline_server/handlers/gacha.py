"""Gacha handlers; engine imported lazily so this module loads independently."""
from __future__ import annotations

from ..rpc import ApiError, AppContext


def _bad(msg: str) -> ApiError:
    return ApiError(400, 400, msg)


def _req_int(params: dict, key: str, default=None, minimum: int | None = None) -> int:
    value = params.get(key, default)
    if type(value) is not int:
        raise _bad(f"{key} must be an integer")
    if minimum is not None and value < minimum:
        raise _bad(f"{key} must be >= {minimum}")
    return value


def _opt_int(params: dict, key: str, default: int = 0) -> int:
    value = params.get(key)
    if value is None:
        return default
    if type(value) is not int:
        raise _bad(f"{key} must be an integer")
    return value


def _flag(params: dict, key: str) -> bool:
    value = params.get(key, False)
    if value is None:
        return False
    if isinstance(value, (bool, int)):
        return bool(value)
    raise _bad(f"{key} must be boolean")


def _id_list(params: dict, *keys: str) -> list[int]:
    for key in keys:
        if key in params:
            value = params[key]
            if not isinstance(value, list) or any(type(v) is not int for v in value):
                raise _bad(f"{key} must be a list of integers")
            return value
    return []


def _engine():
    from .. import gacha_engine
    return gacha_engine


def _tx(ctx: AppContext):
    return ctx.save.tx()


def handle_gacha_available(ctx: AppContext, params: dict) -> dict:
    with _tx(ctx) as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        return _engine().list_available_gachas(ctx, conn)


def handle_gacha_sums(ctx: AppContext, params: dict) -> dict:
    with _tx(ctx) as (conn, delta):
        return {"gacha_sums": ctx.save.get_gacha_sums(conn),
                "t_gacha_bingos": ctx.save.get_gacha_bingos(conn)}


def handle_gacha_select_item(ctx: AppContext, params: dict) -> dict:
    gid = _req_int(params, "m_gacha_id")
    ids = _id_list(params, "m_gacha_selection_character_ids", "selection_ids")
    with _tx(ctx) as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        return _engine().select_gacha_items(ctx, conn, delta, gid, ids)


def handle_gacha_do(ctx: AppContext, params: dict) -> dict:
    gid = _req_int(params, "m_gacha_id")
    num = _req_int(params, "num", minimum=0)
    total = params.get("total_draw_count")
    if total is not None and type(total) is not int:
        raise _bad("total_draw_count must be an integer")
    with _tx(ctx) as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        return _engine().execute_gacha(
            ctx, conn, delta, m_gacha_id=gid, num=num, is_gacha_free=_flag(params, "is_gacha_free"),
            item_type=_opt_int(params, "item_type"), item_id=_opt_int(params, "item_id"),
            total_draw_count=total, rng=ctx.rng)


def handle_keep_lottery(ctx: AppContext, params: dict) -> dict:
    gid = _req_int(params, "m_gacha_id")
    num = _req_int(params, "num", minimum=1)
    with _tx(ctx) as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        return _engine().execute_keep_lottery(
            ctx, conn, delta, m_gacha_id=gid, num=num, item_type=_opt_int(params, "item_type"),
            item_id=_opt_int(params, "item_id"), rng=ctx.rng)


def handle_keep_confirm(ctx: AppContext, params: dict) -> dict:
    gid = _req_int(params, "m_gacha_id")
    count = _req_int(params, "select_count", minimum=0)
    ids = _id_list(params, "select_m_gacha_group_item_ids", "select_group_item_ids")
    with _tx(ctx) as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        return _engine().execute_keep_confirm(
            ctx, conn, delta, m_gacha_id=gid, select_count=count, select_group_item_ids=ids)


def handle_keep_resume(ctx: AppContext, params: dict) -> dict:
    gid = _req_int(params, "m_gacha_id")
    with _tx(ctx) as (conn, delta):
        return _engine().execute_keep_resume(ctx, conn, m_gacha_id=gid)


def handle_stone_sum(ctx: AppContext, params: dict) -> dict:
    with _tx(ctx) as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        return {"after_stone_sum": ctx.save.get_stones(conn)}


HANDLERS = {
    "gacha/available": handle_gacha_available,
    "gacha/sums": handle_gacha_sums,
    "gacha/select_item": handle_gacha_select_item,
    "gacha/do": handle_gacha_do,
    "gacha_keep/lottery": handle_keep_lottery,
    "gacha_keep/keep": handle_keep_confirm,
    "gacha_keep/resume": handle_keep_resume,
    "player/stone_sum": handle_stone_sum,
}
