"""Offline battle rewards and progression. The caller owns the SaveStore transaction."""
import json
import random
from itertools import groupby

from .gacha_engine import grant_character
from .progression import (STATS as _STATS, level_cap_for_character, recalculate_character_stats,
                          sync_learned_commands)
from .rpc import ApiError
from .save import now_str


_REWARD_KEYS = ("wave", "no", "rank", "rarity", "type", "id", "num")


def _require(ok, message):
    if not ok:
        raise ApiError(400, 400, message)


def _number(value, minimum=0):
    _require(type(value) is int and minimum <= value < 2**63, "Invalid integer")
    return value


def _gear(master, key, mid, rarity, lv):
    base = master.get(_number(mid, 1))
    _require(base, "Unknown " + key)
    _number(lv, 1)
    _number(rarity)
    row = {key: mid, "rarity_value": rarity, "lv": lv, "stage": 1,
           "lv_max": max(lv, 100 if rarity >= 70 else 60 if rarity >= 40 else 30)}
    for stat in _STATS:
        row[stat] = _number(base[stat + "_min"] + base[stat + "_per_stage"] * (lv - 1), -(2**63))
    return row


def grant_weapon(ctx, conn, delta, m_weapon_id: int, *, rarity_value: int = 0, lv: int = 1) -> dict:
    row = _gear(ctx.master.weapons, "m_weapon_id", m_weapon_id, rarity_value, lv)
    owned = ctx.save.insert_weapon(conn, delta, row)
    ctx.save.upsert_weapon_collection(conn, delta, m_weapon_id, rarity_value)
    return owned


def grant_equipment(ctx, conn, delta, m_equipment_id: int, *, rarity_value: int = 0, lv: int = 1) -> dict:
    row = _gear(ctx.master.equipments, "m_equipment_id", m_equipment_id, rarity_value, lv)
    owned = ctx.save.insert_equipment(conn, delta, row)
    ctx.save.upsert_equipment_collection(conn, delta, m_equipment_id, rarity_value)
    return owned


def grant_innocent(ctx, conn, delta, m_innocent_id: int, *, effect_rank: int = 1,
                   place: int = 0, place_id: int = 0, place_no: int = 0) -> dict:
    base = ctx.master.innocents.get(_number(m_innocent_id, 1))
    _require(base, "Unknown innocent")
    _number(effect_rank, 1)
    effects = ctx.master.innocent_effect_values.get(base["effect_type"], [])
    values = [r["min_value"] for r in sorted(effects, key=lambda r: r["position"])
              if r["rank"] == effect_rank]
    return ctx.save.insert_innocent(conn, delta, dict(
        m_innocent_id=m_innocent_id, innocent_type=base["innocent_type"],
        m_character_id=base["m_character_id"], effect_rank=effect_rank, effect_values=values,
        place=_number(place), place_id=_number(place_id), place_no=_number(place_no)))


def grant_present_reward(ctx, conn, delta, *, present_type: int, present_id: int,
                         present_num: int = 1, present_rarity: int = 0) -> dict:
    kind = present_type
    if type(kind) is not int or kind not in (1, 2, 3, 4, 6, 8, 9, 10):
        return {"granted": False, "reason": f"unsupported present_type {kind}"}
    mid, num, rarity = _number(present_id, 1), _number(present_num, 1), _number(present_rarity)
    save = ctx.save
    if kind == 1:
        _require(mid in ctx.master.items, "Unknown item")
        rows = [save.add_item(conn, delta, mid, num)]
    elif kind == 6:
        _require(mid in ctx.master.home_customize_ids, "Unknown home customization")
        rows = [save.upsert_home_customize(conn, delta, dict(m_home_customize_id=mid, new_flg=1))]
    elif kind == 9:
        _require(mid in ctx.master.memories, "Unknown memory")
        old = save.get_memory(conn, mid) or {}
        rows = [save.upsert_memory(conn, delta, mid, piece_num=old.get("piece_num", 0) + num)]
    elif kind == 10:
        _require(mid in ctx.master.award_ids, "Unknown award")
        rows = [save.upsert_award(conn, delta, dict(m_award_id=mid))]
    else:
        rows = []
        for _ in range(num):
            if kind == 2:
                row = grant_character(ctx, conn, delta, mid, rarity=rarity or None)[0]
            elif kind == 8:
                row = grant_innocent(ctx, conn, delta, mid, effect_rank=rarity or 1)
            else:
                grant = grant_weapon if kind == 3 else grant_equipment
                row = grant(ctx, conn, delta, mid, rarity_value=rarity)
            rows.append(row)
    return dict(granted=True, present_type=kind, present_id=mid, present_num=num,
                present_rarity=rarity, rows=rows)


def _stage(ctx, sid):
    row = ctx.master.get_stage(_number(sid, 1))
    _require(row, "Unknown stage")
    return row


def _waves(master, sid, rng=None):
    groups = master.get_stage_enemy_groups(sid)
    waves = []
    for wave, candidates in groupby(groups, key=lambda g: g["wave"]):
        choices = list(candidates)
        if rng is not None and len(choices) > 1:
            weights = [max(0, g["rate"]) for g in choices]
            choices = rng.choices(choices, weights=weights if sum(weights) else None)
        for group in choices:
            positions = master.get_enemy_group_positions(group["id"])
            waves.append(dict(group, m_enemy_group_id=group["id"], positions=positions))
    enemies = master.get_enemies([p["m_enemy_id"] for g in waves for p in g["positions"]])
    for g in waves:
        g["positions"] = [p for p in g["positions"] if p["m_enemy_id"] in enemies]
        g["m_enemy_ids"] = [p["m_enemy_id"] for p in g["positions"]]
    return waves, enemies


def get_stage_info(ctx, m_stage_id: int, level: int = 0) -> dict:
    stage = _stage(ctx, m_stage_id)
    _number(level)
    waves, enemies = _waves(ctx.master, m_stage_id)
    return dict(stage=stage, m_enemies=list(enemies.values()), wave_enemy_group=waves,
                stage_mission=ctx.master.get_stage_missions(m_stage_id))


def _active_boosts(conn):
    """Use the strongest valid active percentage per type, without stacking."""
    boosts = {1: 100, 2: 100, 3: 100}
    for kind, value in conn.execute("SELECT m_boost_type, effect_value FROM t_boost WHERE close_at > ?",
                                    (now_str(),)):
        if kind in boosts and type(value) is int and boosts[kind] < value <= 1000:
            boosts[kind] = value
    return boosts


def _roll(ctx, waves, enemies, rng, rank, drop_percent=100):
    multiplier = ctx.config.battle.drop_multiplier * drop_percent / 100
    rewards = {"reward_" + key: [] for key in _REWARD_KEYS}
    hl, enemy_list = 0, []
    for group in waves:
        for pos in group["positions"]:
            enemy = enemies[pos["m_enemy_id"]]
            enemy_list.append(dict(pos, wave=group["wave"]))
            low, high = enemy["drop_point_min"], enemy["drop_point_max"]
            hl += rng.randint(min(low, high), max(low, high))
            columns = [json.loads(enemy["drop_present_" + key] or "[]")
                       for key in ("type", "id", "num", "rarity", "rate")]
            for kind, mid, num, rarity, rate in zip(*columns):
                if not kind or not mid or num <= 0 or rng.random() * 1000 >= rate * multiplier:
                    continue
                values = (group["wave"], pos["position"], rank, rarity, kind, mid, num)
                for key, value in zip(_REWARD_KEYS, values):
                    rewards["reward_" + key].append(value)
    return dict(rewards, pre_rolled_hl=hl, enemy_list=enemy_list)


def _party(save, master, conn, deck_no, ids, memories):
    deck = save.get_deck(conn, _number(deck_no)) if deck_no else None
    _require(type(deck_no) is int and (deck_no == 0 or deck), "Unknown deck")
    if ids is None:
        ids = [deck[f"pos{i}"] for i in range(1, 6)] if deck else []
    if memories is None:
        memories = deck["t_memory_ids"] if deck else []
    _require(isinstance(ids, list) and len(ids) <= 5 and isinstance(memories, list), "Invalid party")
    party = [cid for cid in ids if _number(cid)]
    _require(len(set(party)) == len(party), "Duplicate character")
    for cid in party:
        char = save.get_character(conn, cid)
        _require(char and not char["del_flg"], "Character not owned")
    owned_mems = {r["id"] for r in save.get_memories(conn)} if memories else set()
    for mid in memories:
        val = _number(mid)
        if val:
            _require(val in master.memories or val in owned_mems, "Unknown memory")
    return party, memories


def start_battle(ctx, conn, delta, *, m_stage_id: int, t_deck_no: int = 0,
                 t_character_ids: list[int] | None = None, t_memory_ids: list[int] | None = None,
                 battle_type: int = 1, act: int | None = None, request_params: dict | None = None,
                 rng: random.Random | None = None) -> dict:
    save = ctx.save
    _require(not save.get_active_battle_session(conn), "Active battle session exists")
    stage = _stage(ctx, m_stage_id)
    _number(battle_type)
    # Only the dedicated starts may create sessions with endgame reward metadata.
    _require(battle_type not in (2, 3), "Use tower/start or item_world/start")
    if act is not None:
        _number(act)
    _require(request_params is None or isinstance(request_params, dict), "Invalid battle parameters")
    party, memories = _party(save, ctx.master, conn, t_deck_no, t_character_ids, t_memory_ids)
    status = save.get_status(conn)
    cost = stage["act"] if ctx.config.battle.ap_cost == "authentic" else 0
    _require(status and status["act"] >= cost, "Insufficient AP")
    if cost:
        status = save.update_status(conn, delta, act=status["act"] - cost)
    rng = rng or getattr(ctx, "rng", None) or random.Random()
    waves, enemies = _waves(ctx.master, m_stage_id, rng)
    stamp = now_str()
    fields = dict(m_stage_id=m_stage_id, rank=stage["rank"], battle_type=battle_type,
                  t_deck_no=t_deck_no, t_character_ids=party)
    response = dict(**fields, t_memory_ids=memories, wave_enemy_group=waves,
                    m_enemies=list(enemies.values()), stage_mission=ctx.master.get_stage_missions(m_stage_id),
                    t_stage=save.get_clear_stage(conn, m_stage_id, stage["rank"]) or
                    dict(m_stage_id=m_stage_id, rank=stage["rank"], clear_flg=0, clear_num=0, lose_num=0),
                    t_status=status, created_at=stamp, updated_at=stamp,
                    **_roll(ctx, waves, enemies, rng, stage["rank"], _active_boosts(conn)[3]))
    session = save.create_battle_session(conn, **fields, act_spent=cost, request_json=request_params or {},
                                         response_json=response)
    response["battle_session_id"] = session["id"]
    return response


def _reward(ctx, conn, delta, reward):
    return grant_present_reward(ctx, conn, delta, **{
        k: reward[k] for k in ("present_type", "present_id", "present_num", "present_rarity")})


def _clear(ctx, conn, delta, stage, rewards):
    save, master = ctx.save, ctx.master
    sid, rank, aid = stage["id"], stage["rank"], stage["m_area_id"]
    old = save.get_clear_stage(conn, sid, rank) or {}
    cleared = save.upsert_clear_stage(conn, delta, sid, rank, clear_flg=1,
                                      clear_num=old.get("clear_num", 0) + 1)
    if not old.get("clear_flg"):
        rewards.extend(_reward(ctx, conn, delta, r) for r in stage["_presents"])
    eid = master.areas.get(aid, {}).get("m_episode_id", 0)
    episode_type = master.episodes.get(eid, {}).get("episode_type", 0)
    current = save.upsert_stage_current(conn, delta, episode_type, sid)
    areas = save.get_clear_areas(conn, rank)
    episodes = save.get_clear_episodes(conn, rank)
    new_area = new_episode = 0
    if aid and (not areas or aid not in areas["m_area_ids"]):
        stages = [s for s in master.get_area_stages(aid) if s["rank"] == rank]
        if stages and all((save.get_clear_stage(conn, s["id"], rank) or {}).get("clear_flg")
                          for s in stages):
            new_area = aid
            areas = save.add_clear_area(conn, delta, rank, aid)
            rewards.extend(_reward(ctx, conn, delta, r) for r in master.area_rewards.get(aid, []))
    if eid and areas and (not episodes or eid not in episodes["m_episode_ids"]):
        required = master.get_episode_areas(eid)
        if required and all(a["id"] in areas["m_area_ids"] for a in required):
            new_episode = eid
            episodes = save.add_clear_episode(conn, delta, rank, eid)
    return dict(clear_m_area_id=new_area, clear_m_episode_id=new_episode, clear_stage_rank=rank,
                clear_stages=[cleared], clear_areas=areas, clear_episodes=episodes,
                after_t_stage_current=current)


def _exp_amounts(data, party, default):
    amounts = dict.fromkeys(party, default)
    if data is None:
        return amounts
    if isinstance(data, dict):
        if "t_character_id" in data:
            data = [data]
        elif "t_character_ids" in data:
            ids, values = data["t_character_ids"], data.get("exps", data.get("exp"))
            _require(isinstance(ids, list) and isinstance(values, list) and len(ids) == len(values),
                     "Invalid EXP arrays")
            data = [dict(t_character_id=i, exp=v) for i, v in zip(ids, values)]
        else:
            data = [dict(t_character_id=k, exp=v) for k, v in data.items()]
    _require(isinstance(data, list), "Invalid battle EXP")
    for index, value in enumerate(data):
        cid = party[index] if index < len(party) else None
        if isinstance(value, dict):
            cid = value.get("t_character_id", value.get("id", cid))
            value = value.get("exp", value.get("get_exp", value.get("add_exp")))
        if isinstance(cid, str) and cid.isdecimal() and len(cid) <= 19:
            cid = int(cid)
        _require(_number(cid, 1) in amounts, "Character outside battle party")
        amounts[cid] = _number(value)
    return amounts


def _give_exp(ctx, conn, delta, exp, amounts):
    master, save = ctx.master, ctx.save
    status = save.get_status(conn)
    total = _number(status["exp_total"] + exp)
    rank = master.compute_rank_for_exp(total)
    save.update_status(conn, delta, rank=max(status["rank"], rank["rank"]),
                       exp_total=total, exp=total - rank["need_exp"],
                       act_max=max(status["act_max"], rank.get("act_max", 0)))
    learned, party = [], []
    for cid, amount in amounts.items():
        char = save.get_character(conn, cid)
        _require(char, "Character not owned")
        mid = char["m_character_id"]
        party.append(mid)
        total = _number(char["exp_total"] + amount)
        cap = level_cap_for_character(char, unlimited=ctx.config.gacha.mode == "unlimited")
        lv = max(char["lv"], min(cap, master.compute_level_for_exp(total)))
        change = lv - char["lv"]
        fields = dict(lv=lv, exp_total=total, exp=char["exp"] + amount)
        if change:
            fields["exp"] = total - next(r["need_exp"] for r in master.character_levels_sorted if r["lv"] == lv)
            fields.update(recalculate_character_stats(master, dict(char, lv=lv)))
        char = save.update_character(conn, delta, cid, **fields)
        if change:
            commands, _ = sync_learned_commands(save, master, conn, delta, char)
            learned.extend(dict(chara_id=cid, chara_lv=lv, command_id=r["m_command_id"]) for r in commands)
        save.upsert_character_collection(conn, delta, mid, lv)
    return learned, party


def _missions(ctx, conn, delta, stage, flags, rewards):
    sid, rank = stage["id"], stage["rank"]
    before = ctx.save.get_stage_mission(conn, sid, rank) or {}
    keys = [f"clear_flg_{i}" for i in range(1, 4)]
    previous = [before.get(k, 0) for k in keys]
    after = previous.copy()
    for i, mission in enumerate(ctx.master.get_stage_missions(sid)[:3]):
        if len(flags) == 3 and all(v in (0, 1) for v in flags):
            earned = flags[i]
        else:
            earned = i + 1 in flags or mission["id"] in flags
        if earned and not after[i]:
            after[i] = 1
            rewards.append(_reward(ctx, conn, delta, mission))
    ctx.save.upsert_stage_mission(conn, delta, sid, rank, **dict(zip(keys, after)))
    return previous, after


def _after(ctx, conn, delta):
    data = delta.to_update_player_data()
    return dict(after_t_data=data, after_t_status=ctx.save.get_status(conn),
                after_t_record=ctx.save.get_record(conn), after_t_items=data["items"],
                after_t_characters=data["characters"], after_t_character_commands=data["character_commands"],
                after_t_character_collections=data["t_character_collections"],
                after_t_weapon_collections=data["t_weapon_collections"],
                after_t_equipment_collections=data["t_equipment_collections"],
                after_t_sub_tutorials=list(delta.rows.get("t_sub_tutorial", {}).values()),
                after_t_skip_parties=list(delta.rows.get("t_skip_party", {}).values()))


def _drop_result(hl, rewards, rank, delta):
    drops = [dict(type=r["present_type"], id=r["present_id"], num=r["present_num"],
                  rarity=r["present_rarity"], rank=rank) for r in rewards if r["granted"]]
    def owned(kind):
        return [row for r in rewards if r.get("present_type") == kind for row in r["rows"]]

    chars = owned(2)
    ids = {c["id"] for c in chars}
    commands = [r for r in delta.rows.get("t_character_command", {}).values()
                if r["t_character_id"] in ids]
    return dict(hl=hl, rewards=rewards, drop_list=drops, drop_character=chars,
                drop_character_commands=commands, drop_weapon=owned(3), drop_equipment=owned(4),
                after_t_item=owned(1), stones=[])


def _fold_record_delta(ctx, conn, delta, common_battle_result, *, lost: bool):
    values = (common_battle_result or {}).get("record_delta")
    if not isinstance(values, dict):
        values = {}

    def bounded(key, limit):
        n = values.get(key)
        return min(n, limit) if type(n) is int and n > 0 else 0

    record = ctx.save.get_record(conn)
    ctx.save.update_record(
        conn, delta,
        defeat_total=record["defeat_total"] + int(lost),
        damage_taken_total=record["damage_taken_total"] + bounded("damage_taken", 10**12),
        killed_character_total=record["killed_character_total"] + bounded("kos", 5),
        damage_max=max(record["damage_max"], bounded("damage_max", 10**12)),
        tower_attack_total=record["tower_attack_total"] + bounded("tower_attacks", 1000),
    )


def end_battle(ctx, conn, delta, *, result: int, m_stage_id: int | None = None,
               battle_session_id: int | None = None,
               battle_exp_data: list | dict | None = None, common_battle_result: dict | None = None,
               skip_party_update_flg: bool = False, stage_mission: list[int] | None = None) -> dict:
    save = ctx.save
    session = save.get_active_battle_session(conn)
    _require(session, "No active battle session")
    if battle_session_id is not None:
        _require(_number(battle_session_id, 1) == session["id"], "Battle session mismatch")
    sid, rank = session["m_stage_id"], session["rank"]
    _require(m_stage_id is None or _number(m_stage_id, 1) == sid, "Battle stage mismatch")
    _require(type(result) is int and result in (1, 2), "Invalid battle result")
    _require(common_battle_result is None or isinstance(common_battle_result, dict), "Invalid result data")
    flags = [] if stage_mission is None else stage_mission
    _require(isinstance(flags, list) and all(type(v) is int and v >= 0 for v in flags), "Invalid missions")
    if session["battle_type"] in (2, 3):
        from . import endgame
        _require(all(v < 2**63 for v in flags), "Invalid missions")
        finish = endgame.end_tower_battle if session["battle_type"] == 2 else endgame.end_item_world_battle
        return finish(ctx, conn, delta, session, result, common_battle_result)
    stage = _stage(ctx, sid)
    boosts = _active_boosts(conn)
    base_exp = int(stage["exp"] * ctx.config.battle.exp_multiplier) if result == 2 else 0
    exp = base_exp * boosts[1] // 100
    exp_input = None if ctx.config.battle.mode == "authentic" else battle_exp_data
    amounts = _exp_amounts(exp_input, session["t_character_ids"], base_exp) if result == 2 else {}
    amounts = {cid: amount * boosts[1] // 100 for cid, amount in amounts.items()}
    _require(save.end_battle_session(conn, session["id"]), "No active battle session")
    _fold_record_delta(ctx, conn, delta, common_battle_result, lost=result == 1)
    if result == 1:
        old = save.get_clear_stage(conn, sid, rank) or {}
        row = save.upsert_clear_stage(conn, delta, sid, rank, lose_num=old.get("lose_num", 0) + 1)
        return dict(player_exp=0, learning_commands=[], drop_result=_drop_result(0, [], rank, delta),
                    stage_mission_before=[], stage_mission_after=[], clear_m_area_id=0,
                    clear_m_episode_id=0, clear_stage_rank=rank, clear_stages=[row],
                    clear_areas=save.get_clear_areas(conn, rank), clear_episodes=save.get_clear_episodes(conn, rank),
                    after_t_stage_current=None, **_after(ctx, conn, delta))

    rolled = session["response_json"]
    rewards = []
    progress = _clear(ctx, conn, delta, stage, rewards)
    learned, party = _give_exp(ctx, conn, delta, exp, amounts)
    if party and skip_party_update_flg:
        save.upsert_skip_party(conn, delta, sid, party)
    for kind, mid, num, rarity in zip(rolled["reward_type"], rolled["reward_id"],
                                      rolled["reward_num"], rolled["reward_rarity"]):
        rewards.append(grant_present_reward(ctx, conn, delta, present_type=kind, present_id=mid,
                                            present_num=num, present_rarity=rarity))
    hl = max(rolled["pre_rolled_hl"], base_exp * ctx.config.battle.hl_per_exp) * boosts[2] // 100
    if hl:
        save.add_item(conn, delta, 101, hl)
    before, after = _missions(ctx, conn, delta, stage, flags, rewards)
    record = save.get_record(conn)
    max_lv = max((r["lv"] for r in delta.rows.get("t_character", {}).values()), default=0)
    save.update_record(conn, delta, character_lv_max=max(record["character_lv_max"], max_lv),
                       kill_enemy_total=record["kill_enemy_total"] + len(rolled["enemy_list"]))
    return dict(player_exp=exp, learning_commands=learned, drop_result=_drop_result(hl, rewards, rank, delta),
                stage_mission_before=before, stage_mission_after=after, **progress, **_after(ctx, conn, delta))


def skip_battle(ctx, conn, delta, *, m_stage_id: int, skip_num: int = 1, t_deck_no: int = 0,
                t_character_ids: list[int] | None = None, t_memory_ids: list[int] | None = None,
                battle_type: int = 1, rng: random.Random | None = None) -> dict:
    _require(_number(skip_num, 1) <= 100, "Invalid skip count")
    _require(not ctx.save.get_active_battle_session(conn), "Active battle session exists")
    stage = _stage(ctx, m_stage_id)
    if ctx.config.battle.mode == "authentic":
        old = ctx.save.get_clear_stage(conn, m_stage_id, stage["rank"])
        _require(stage["skip_flg"] == 1 and old and old["clear_flg"] == 1, "Stage cannot be skipped")
    if ctx.config.battle.ap_cost == "authentic":
        _require(ctx.save.get_status(conn)["act"] >= stage["act"] * skip_num, "Insufficient AP")
    total = None
    for i in range(skip_num):
        start_battle(ctx, conn, delta, m_stage_id=m_stage_id, t_deck_no=t_deck_no,
                     t_character_ids=t_character_ids, t_memory_ids=t_memory_ids,
                     battle_type=battle_type, rng=rng)
        result = end_battle(ctx, conn, delta, result=2, skip_party_update_flg=i == 0)
        if total:
            for key in ("clear_m_area_id", "clear_m_episode_id"):
                result[key] = result[key] or total[key]
            result["player_exp"] += total["player_exp"]
            result["stage_mission_before"] = total["stage_mission_before"]
            result["learning_commands"] = total["learning_commands"] + result["learning_commands"]
            for key, previous in total["drop_result"].items():
                result["drop_result"][key] = previous + result["drop_result"][key]
        total = result
    total["skip_num"] = skip_num
    return total


def complete_story_stage(ctx, conn, delta, *, m_stage_id: int) -> dict:
    stage = _stage(ctx, m_stage_id)
    story_id = stage["m_story_id"]
    _require(story_id > 0 or (stage["act"] == stage["exp"] == 0 and
                              not ctx.master.get_stage_enemy_groups(m_stage_id)), "Not a story stage")
    rewards = []
    progress = _clear(ctx, conn, delta, stage, rewards)
    story = ctx.master.get_story(story_id) or {}
    mids = {mid for mid, rows in ctx.master.memory_stories.items()
            if story_id and any(r["m_story_id"] == story_id for r in rows)}
    if story.get("m_memory_id"):
        mids.add(story["m_memory_id"])
    for mid in sorted(mids):
        memory = ctx.save.get_memory(conn, mid) or {}
        ids = memory.get("read_m_story_ids", [])
        if story_id not in ids:
            ctx.save.upsert_memory(conn, delta, mid, read_m_story_ids=[*ids, story_id])
    return dict(m_stage_id=m_stage_id, m_story_id=story_id, rewards=rewards,
                after_t_memories=list(delta.rows.get("t_memory", {}).values()),
                **progress, **_after(ctx, conn, delta))
