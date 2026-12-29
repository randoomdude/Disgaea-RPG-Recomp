"""Home / profile / settings handlers and generic player pull endpoints."""
from __future__ import annotations

from ..rpc import ApiError, AppContext
from ..save import PLAYER_PULL_TABLE_MAP, _one


def _bad(msg: str) -> ApiError:
    return ApiError(400, 400, msg)


def _flag(params: dict, key: str) -> int | None:
    if key not in params:
        return None
    v = params[key]
    if isinstance(v, bool):
        return int(v)
    if type(v) is int and v in (0, 1):
        return v
    raise _bad(f"{key} must be 0/1 or boolean")


def handle_player_index(ctx: AppContext, params: dict) -> dict:
    s = ctx.save
    with s.tx() as (conn, delta):
        s.ensure_seeded(conn, delta, ctx.master)
        keep = conn.execute("SELECT id FROM t_gacha_keep WHERE selected_count>=0 ORDER BY rowid LIMIT 1").fetchone()
        return {
            "after_t_status": s.get_status(conn),
            "after_t_record": _one(conn, "t_player_record", t_player_id=1),
            "after_stone_sum": s.get_stones(conn),
            "after_t_characters": s.get_characters(conn),
            "after_t_character_commands": s.get_character_commands(conn),
            "after_t_items": s.get_items(conn),
            "after_t_login_bonuses": [],
            "after_present_count": len(s.get_presents(conn, status=0)),
            "after_t_passports": [],
            "after_t_campaign_login_bonuses": [],
            "login_roulette_items": [],
            "memorial_login_bonuses": [],
            "hide_m_banner_ids": [],
            "converted_item_data": [],
            "help_reward": None,
            "not_kept_m_gacha_id": int(keep[0]) if keep else 0,
        }


def handle_player_sync(ctx: AppContext, params: dict) -> dict:
    return {}


def handle_update_name(ctx: AppContext, params: dict) -> dict:
    name = params.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 32:
        raise _bad("name must be a non-empty string (<= 32 chars)")
    with ctx.save.tx() as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        profile = ctx.save.update_profile(conn, delta, name=name)
    return {"t_profile": profile, "after_t_profile": profile}


def handle_update_comment(ctx: AppContext, params: dict) -> dict:
    comment = params.get("comment")
    if not isinstance(comment, str) or len(comment) > 200:
        raise _bad("comment must be a string (<= 200 chars)")
    with ctx.save.tx() as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        profile = ctx.save.update_profile(conn, delta, comment=comment)
    return {"t_profile": profile, "after_t_profile": profile}


def handle_update_setting(ctx: AppContext, params: dict) -> dict:
    fields = {k: _flag(params, k) for k in ("push_act_flg", "push_admin_flg", "friend_auto_accept_flg")}
    fields = {k: v for k, v in fields.items() if v is not None}
    with ctx.save.tx() as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        row = ctx.save._put(conn, delta, "t_player_setting", {"id": 1, **fields})
    return {"t_setting": row}


def handle_update_verify_age(ctx: AppContext, params: dict) -> dict:
    age = params.get("verify_age", params.get("age", 20))
    if type(age) is not int or not 0 <= age <= 150:
        raise _bad("verify_age must be an integer")
    with ctx.save.tx() as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        status = ctx.save.update_status(conn, delta, verify_age=age,
                                        verify_age_date=ctx.save.now_str())
    return {"after_t_status": status, "t_status": status}


def handle_update_home_customize(ctx: AppContext, params: dict) -> dict:
    fields = {}
    for key in ("home_bg_image_id", "home_bg_music_id"):
        if key in params:
            if type(params[key]) is not int or params[key] < 0:
                raise _bad(f"{key} must be a non-negative integer")
            fields[key] = params[key]
    if not fields:
        raise _bad("home_bg_image_id or home_bg_music_id is required")
    with ctx.save.tx() as (conn, delta):
        ctx.save.ensure_seeded(conn, delta, ctx.master)
        custom_rows = {
            r["id"]: r for r in ctx.master._query(
                "SELECT id, custom_type, default_flg FROM m_homecustomize"
            )
        }
        unlocked = {r[0] for r in conn.execute("SELECT m_home_customize_id FROM t_home_customize")}
        for key, expected_type in (("home_bg_image_id", 1), ("home_bg_music_id", 2)):
            cid = fields.get(key, 0)
            if cid:
                row = custom_rows.get(cid)
                if not row or row["custom_type"] != expected_type or (
                        row["default_flg"] != 1 and cid not in unlocked):
                    raise _bad(f"{key} is locked or unknown")
        profile = ctx.save.update_profile(conn, delta, **fields)
    return {"t_profile": profile, "after_t_profile": profile}


def _make_pull(table: str):
    def handler(ctx: AppContext, params: dict) -> list:
        if not table:
            return []
        page = params.get("page", 1)
        if type(page) is not int or page < 1:
            page = 1
        updated_at = params.get("updated_at")
        if not isinstance(updated_at, str):
            updated_at = None
        return ctx.save.pull_table(table, page, updated_at)
    return handler


HANDLERS = {
    "player/index": handle_player_index,
    "player/sync": handle_player_sync,
    "player/update_name": handle_update_name,
    "player/update_comment": handle_update_comment,
    "player/update_setting": handle_update_setting,
    "player/update_verify_age": handle_update_verify_age,
    "player/update_home_customize": handle_update_home_customize,
}

# Generic pull endpoints (everything in the map not specialized above).
PULL_HANDLERS = {m: _make_pull(t) for m, t in PLAYER_PULL_TABLE_MAP.items() if m not in HANDLERS}
