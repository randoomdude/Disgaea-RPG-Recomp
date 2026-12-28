"""Boot / profile / tutorial handlers (blueprint 4.2.1)."""
from __future__ import annotations

from ..constants import load_sync_constants
from ..rpc import ApiError, AppContext
from ..save import _one

TUTORIAL_GACHA_IDS = (2, 3)


def _bad(msg: str) -> ApiError:
    return ApiError(400, 400, msg)


def _id_list(value, key: str, limit: int = 100) -> list[int]:
    if not isinstance(value, list) or not value or len(value) > limit:
        raise _bad(f"{key} must be a non-empty list (max {limit})")
    if any(type(v) is not int for v in value):
        raise _bad(f"{key} must contain integers")
    return value


def _collections(conn) -> list[dict]:
    from ..save import _many
    return _many(conn, "t_character_collection")


def handle_app_constants(ctx: AppContext, params: dict) -> dict:
    return load_sync_constants()


def handle_version_manage(ctx: AppContext, params: dict) -> dict:
    v = ctx.config.versions
    return {
        "current_app_version": v.app_version,
        "current_database_version": v.database_version,
        "newest_database_version": v.database_version,
        "current_resource_version": v.resource_version,
        "newest_resource_version": v.resource_version,
    }


def handle_version_update(ctx: AppContext, params: dict) -> dict:
    # Client typo: "resouce_version". Nothing is persisted.
    return {}


def handle_master_download(ctx: AppContext, params: dict) -> dict:
    table = params.get("table_name")
    if not isinstance(table, str) or not table:
        raise _bad("table_name is required")
    page = params.get("page", 1)
    if page is None:
        page = 1
    if type(page) is not int:
        raise _bad("page must be an integer")
    try:
        return ctx.master.read_table_page(table, page, page_size=1000)
    except ValueError as exc:
        raise _bad(str(exc)) from exc


def handle_player_add(ctx: AppContext, params: dict) -> dict:
    with ctx.save.tx() as (conn, delta):
        profile = ctx.save.ensure_seeded(conn, delta, ctx.master)
        status = ctx.save.get_status(conn)
    return {**profile, "t_profile": profile, "t_status": status, "after_t_status": status}


def _set_tutorial_step(conn, step: int) -> None:
    conn.execute("INSERT OR REPLACE INTO save_meta(key,value) VALUES('tutorial_step',?)", (str(step),))


def _validate_name(name) -> str:
    if not isinstance(name, str) or not name.strip() or len(name) > 32:
        raise _bad("name must be a non-empty string (<= 32 chars)")
    return name


def handle_player_tutorial(ctx: AppContext, params: dict) -> dict:
    from .. import gacha_engine
    step = params.get("step", 0)
    if type(step) is not int or step < 0:
        raise _bad("step must be a non-negative integer")
    name = params.get("name")
    with ctx.save.tx() as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        if name:
            ctx.save.update_profile(conn, delta, name=_validate_name(name))
        if ctx.config.tutorial.skip:
            if not ctx.save.get_characters(conn):
                gacha_engine.execute_gacha(
                    ctx, conn, delta, m_gacha_id=ctx.config.tutorial.initial_gacha_id, num=1,
                    is_gacha_free=True, source_override="tutorial", rng=ctx.rng)
            _set_tutorial_step(conn, max(step, 999))
        else:
            _set_tutorial_step(conn, step)
        result = {
            "after_t_status": ctx.save.get_status(conn),
            "after_t_profile": ctx.save.get_profile(conn),
            "after_t_characters": ctx.save.get_characters(conn),
            "after_t_character_commands": ctx.save.get_character_commands(conn),
            "after_t_character_collections": _collections(conn),
            "after_t_data": delta.to_update_player_data(),
        }
    return result


def _tutorial_gacha(ctx: AppContext, params: dict, num: int) -> dict:
    from .. import gacha_engine
    gid = params.get("m_gacha_id", 2)
    if gid not in TUTORIAL_GACHA_IDS:
        raise _bad("m_gacha_id must be a tutorial gacha (2 or 3)")
    with ctx.save.tx() as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        res = gacha_engine.execute_gacha(
            ctx, conn, delta, m_gacha_id=gid, num=num, is_gacha_free=True,
            source_override="tutorial", rng=ctx.rng)
        chars = res.get("after_t_characters", []) if isinstance(res, dict) else []
        return {"character_user_datas": chars, "after_t_data": delta.to_update_player_data()}


def handle_tutorial_gacha_single(ctx: AppContext, params: dict) -> dict:
    return _tutorial_gacha(ctx, params, 1)


def handle_tutorial_gacha_multi(ctx: AppContext, params: dict) -> dict:
    return _tutorial_gacha(ctx, params, 10)


def handle_tutorial_choice_characters(ctx: AppContext, params: dict) -> dict:
    from .. import gacha_engine
    ids = params.get("m_character_ids")
    if ids is None:
        ids = params.get("charaIdList")
    ids = _id_list(ids, "m_character_ids", 50)
    for cid in ids:
        if cid not in ctx.master.characters:
            raise _bad(f"unknown m_character_id: {cid}")
    with ctx.save.tx() as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        granted = []
        for cid in ids:
            row, _cmds, _coll = gacha_engine.grant_character(ctx, conn, delta, cid)
            granted.append(row)
        return {"character_user_datas": granted, "after_t_data": delta.to_update_player_data()}


HANDLERS = {
    "app/constants": handle_app_constants,
    "system/version_manage": handle_version_manage,
    "system/version_update": handle_version_update,
    "master/download": handle_master_download,
    "player/add": handle_player_add,
    "player/tutorial": handle_player_tutorial,
    "player/tutorial_gacha_single": handle_tutorial_gacha_single,
    "player/tutorial_gacha_multi": handle_tutorial_gacha_multi,
    "player/tutorial_choice_characters": handle_tutorial_choice_characters,
}
