"""Battle session and skip endpoints."""
from .. import battle_engine as engine
from ..battle_engine import _require
from ..rpc import ApiError


def info(ctx, params):
    return engine.get_stage_info(ctx, params.get("m_stage_id"), params.get("level", 0))


def _party(ctx, params):
    return dict(t_deck_no=params.get("t_deck_no", 0),
                t_character_ids=params.get("t_character_ids"),
                t_memory_ids=params.get("t_memory_ids", params.get("t_memery_ids")),
                battle_type=params.get("battle_type", 1), rng=ctx.rng)


def start(ctx, params):
    with ctx.save.tx() as (conn, delta):
        return engine.start_battle(ctx, conn, delta, m_stage_id=params.get("m_stage_id"),
                                   act=params.get("act"), request_params=params, **_party(ctx, params))


def end(ctx, params):
    result = params.get("result")
    _require(type(result) is int and result in (1, 2), "Invalid battle result")
    common = params.get("common_battle_result")
    missions = common.get("stage_mission") if isinstance(common, dict) else None
    with ctx.save.tx() as (conn, delta):
        return engine.end_battle(ctx, conn, delta, result=result, m_stage_id=params.get("m_stage_id"),
                                 battle_session_id=params.get("battle_session_id"),
                                 battle_exp_data=params.get("battle_exp_data"),
                                 common_battle_result=common,
                                 skip_party_update_flg=params.get("skip_party_update_flg", False),
                                 stage_mission=params.get("stage_mission", missions))


def skip(ctx, params):
    with ctx.save.tx() as (conn, delta):
        return engine.skip_battle(ctx, conn, delta, m_stage_id=params.get("m_stage_id"),
                                  skip_num=params.get("skip_num", 1), **_party(ctx, params))


def skip_stages(ctx, params):
    ids = params.get("m_stage_ids", params.get("stage_ids"))
    _require(isinstance(ids, list) and 1 <= len(ids) <= 50, "Expected 1 to 50 stages")
    with ctx.save.tx() as (conn, delta):
        results = [engine.skip_battle(ctx, conn, delta, m_stage_id=sid, skip_num=1,
                                      **_party(ctx, params)) for sid in ids]
        data = delta.to_update_player_data()
        return dict(results=results, after_t_status=ctx.save.get_status(conn),
                    after_t_characters=data["characters"], after_t_items=data["items"],
                    clear_stages=list(delta.rows.get("t_clear_stage", {}).values()),
                    after_t_data=data)


def parties(ctx, params):
    with ctx.save.tx() as (conn, _):
        return dict(skip_parties=ctx.save.get_skip_parties(conn))


def reset(ctx, params):
    sid = params.get("battle_session_id")
    if "battle_session_id" in params and (type(sid) is not int or sid <= 0):
        raise ValueError("Invalid battle session ID")
    with ctx.save.tx() as (conn, _):
        active = ctx.save.get_active_battle_session(conn)
        if active and sid is not None and active["id"] != sid:
            raise ApiError(409, 409, "Battle session mismatch")
        if active:
            ctx.save.end_battle_session(conn, active["id"], "abandoned")
        return dict(reset=bool(active), session_id=active["id"] if active else 0)


def status(ctx, params):
    with ctx.save.tx() as (conn, _):
        active = ctx.save.get_active_battle_session(conn)
        return dict(active=bool(active), session=active)


HANDLERS = {
    "stage/info": info, "battle/start": start, "battle/end": end, "battle/skip": skip,
    "battle/skip_stages": skip_stages, "battle/skip_parties": parties,
    "battle/reset": reset, "battle/status": status,
}
