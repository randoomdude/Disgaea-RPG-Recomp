"""Story viewer and read rewards."""
from .. import battle_engine
from ..battle_engine import _number, _require


def index(ctx, params):
    with ctx.save.tx() as (conn, _):
        return dict(t_memories=ctx.save.get_memories(conn))


def read_story(ctx, params):
    key = _number(params.get("id"), 1)
    sid = _number(params.get("m_story_id"), 1)
    with ctx.save.tx() as (conn, delta):
        row = next((r for r in ctx.save.get_memories(conn) if r["id"] == key), None)
        row = row or ctx.save.get_memory(conn, key)
        mid = row["m_memory_id"] if row else key
        _require(row or mid in ctx.master.memories, "Unknown memory")
        stories = ctx.master.memory_stories.get(mid)
        valid = (any(s["m_story_id"] == sid for s in stories) if stories
                 else ctx.master.get_story(sid))
        _require(valid, "Unknown story for memory")
        read = row["read_m_story_ids"] if row else []
        if sid not in read:
            row = ctx.save.upsert_memory(conn, delta, mid, read_m_story_ids=read + [sid])
        return dict(t_memories=[row])


def character_story(ctx, params):
    sid = _number(params.get("m_character_story_id"), 1)
    story = ctx.master.character_stories.get(sid)
    _require(story, "Unknown character story")
    key = story["number"] or sid
    if "no" in params and params["no"] is not None:
        _require(_number(params["no"]) == story["number"], "Character story number mismatch")
    mid = story["m_character_id"]
    with ctx.save.tx() as (conn, delta):
        col = ctx.save.upsert_character_collection(conn, delta, mid, 1)
        read = col["story_status"]
        if key not in read:
            col = ctx.save._merge_row(conn, delta, "t_character_collection",
                                      {"m_character_id": mid}, {"story_status": read + [key]})
            if story["present_type"] > 0 and story["present_num"] > 0:
                battle_engine.grant_present_reward(
                    ctx, conn, delta, present_type=story["present_type"],
                    present_id=story["present_id"], present_num=story["present_num"],
                    present_rarity=story["present_rarity"])
        return dict(after_t_character_collections=[col], after_t_data=delta.to_update_player_data())


def story_stage(ctx, params):
    with ctx.save.tx() as (conn, delta):
        return battle_engine.complete_story_stage(ctx, conn, delta, m_stage_id=params.get("m_stage_id"))


HANDLERS = {
    "memory/index": index, "memory/read_story": read_story,
    "player/update_character_story": character_story, "battle/story": story_stage,
}
