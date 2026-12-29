"""Endgame encounters and settlement. The calling RPC owns the save transaction."""
from collections import defaultdict
from threading import Lock
from weakref import WeakKeyDictionary

from . import battle_engine as battle, battle_payload as payload
from .battle_engine import _number, _require
from .progression import STATS
from .save import _one, now_str


_TOWER = 700_000_000
_BOSSES = {3: "Item General", 4: "Item King", 5: "Item God"}
_ELEMENTS = ("attr_fire", "attr_water", "attr_wind", "attr_star")
_RESISTS = ("resist_poison", "resist_paralyze", "resist_sleep", "resist_forget")
_PRESENT = ("present_type", "present_id", "present_rarity", "present_num")
_CACHE = WeakKeyDictionary()
_LOCK = Lock()


class _Tables:
    def __init__(self, master):
        self.tower = {r["no"]: r for r in master._query("SELECT * FROM m_tower ORDER BY no")}
        self.enemies = defaultdict(list)
        for row in master._query("SELECT * FROM m_towerenemy ORDER BY floor_no, id"):
            self.enemies[row["floor_no"]].append(row)
        self.world = {r["no"]: r for r in master._query("SELECT * FROM m_itemworld")}
        self.gates = {r["m_area_id"]: r for r in master._query("SELECT * FROM m_gate")}
        # Simple, executable damage skills learned by the chosen character.
        self.fighters = master._query(
            "SELECT c.id, cc.m_command_id FROM m_character c "
            "JOIN m_charactercommand cc ON cc.m_character_id=c.id "
            "JOIN m_command m ON m.id=cc.m_command_id "
            "WHERE c.unique_flg=0 AND c.base_rare BETWEEN 1 AND 3 "
            "AND m.command_types='[1]' AND m.effect_targets IN ('[1]', '[2]') "
            "AND m.sp_min<=25 ORDER BY c.id, cc.id")
        # Special event innocents may only have values for ranks above 3.
        self.residents = [i["id"] for i in master._query(
            "SELECT i.id FROM m_innocent i JOIN m_innocenteffectvalue v "
            "ON v.effect_type=i.effect_type WHERE v.rank BETWEEN 1 AND 3 "
            "GROUP BY i.id HAVING count(DISTINCT v.rank)=3 ORDER BY i.id")]
        self.chests = defaultdict(list)
        for kind, gear in (("weapon", master.weapons), ("equipment", master.equipments)):
            for mid, base in sorted(gear.items()):
                if base["price"] > 0 and not base["legend_only"]:
                    self.chests[base["item_rank"]].append((kind, mid))


def tables(master):
    with _LOCK:
        if master not in _CACHE:
            _CACHE[master] = _Tables(master)
        return _CACHE[master]


def _current(conn):
    row = _one(conn, "t_tower", t_player_id=1)
    return row["current_m_tower_no"] if row else 0


def _claimed(conn):
    return {row[0] - _TOWER for row in conn.execute(
        "SELECT id FROM t_mission WHERE id>=? AND id<? AND status=1", (_TOWER, _TOWER + 10_000))}


def _floor(ctx, no, current, claimed):
    data = tables(ctx.master)
    row = data.tower.get(no)
    _require(row and 1 <= no <= 140, "Unknown tower floor")
    fields = ("no", "floor_type", "name", "proper_level", "bg_id", "bgm", "boss_bgm")
    preview = ("name", "lv", "hp", "enemy_type", *_ELEMENTS)
    return dict({key: row[key] for key in fields}, cleared=no in claimed,
                unlocked=no <= current + 1 or ctx.config.gacha.mode == "unlimited",
                reward={key: row[key] for key in _PRESENT},
                enemies=[{key: e[key] for key in preview} for e in data.enemies[no]])


def tower_index(ctx, conn):
    current, claimed = _current(conn), _claimed(conn)
    floors = [_floor(ctx, no, current, claimed) for no in tables(ctx.master).tower]
    return dict(current_floor=current, max_floor=len(floors), floors=floors)


def _party(ctx, conn, params):
    _require(not ctx.save.get_active_battle_session(conn), "Active battle session exists")
    deck = _number(params.get("t_deck_no", 0))
    ids, memories = battle._party(ctx.save, ctx.master, conn, deck, params.get("t_character_ids"),
                                  params.get("t_memory_ids"))
    _require(ids, "Empty battle party")
    return dict(t_character_ids=ids, t_deck_no=deck), memories


def _start(ctx, conn, kind, party, request, waves, **details):
    fields, memories = party
    groups, enemies = [], []
    for number, wave in enumerate(waves, 1):
        ids = [enemy["id"] for enemy in wave]
        positions = [dict(position=i, m_enemy_id=eid) for i, eid in enumerate(ids, 1)]
        groups.append(dict(wave=number, m_enemy_group_id=number, positions=positions, m_enemy_ids=ids))
        enemies.extend(dict(e, m_enemy_id=e["id"]) for e in wave)
    fields = dict(fields, battle_type=kind, m_stage_id=request["floor_no"], rank=1)
    response = dict(fields, **details, wave_enemy_group=groups, m_enemies=enemies,
                    t_memory_ids=memories, created_at=now_str())
    session = ctx.save.create_battle_session(conn, **fields, act_spent=0,
                                             request_json=request, response_json=response)
    return dict(response, battle_session_id=session["id"])


def start_tower(ctx, conn, params):
    no = _number(params.get("floor_no"), 1)
    floor = _floor(ctx, no, _current(conn), _claimed(conn))
    _require(floor["unlocked"], "Tower floor locked")
    party = _party(ctx, conn, params)
    enemies = tables(ctx.master).enemies[no]
    _require(enemies, "Missing tower enemies")
    return _start(ctx, conn, 2, party, dict(mode="tower", floor_no=no), [enemies], floor=floor)


def _next_floor(row):
    if row["all_clear_flg"]:
        return None
    return max(1, min(row["lv_max"], row["stage"]))


def _gear(ctx, conn, kind, gid):
    _require(kind in ("weapon", "equipment"), "Invalid gear kind")
    lookup = ctx.save.get_weapon if kind == "weapon" else ctx.save.get_equipment
    row = lookup(conn, _number(gid, 1))
    _require(row and row["del_flg"] in (0, []), "Item not owned or deleted")
    return row


def _base(master, kind, row):
    gear = master.weapons if kind == "weapon" else master.equipments
    base = gear.get(row[f"m_{kind}_id"])
    _require(base, "Unknown gear")
    return base


def _world(master, no):
    return tables(master).world[min(100, max(1, no))]


def _gear_info(master, kind, row):
    base = _base(master, kind, row)
    no = _next_floor(row)
    boss = _world(master, no)["boss_type"] if no is not None else 0
    fields = ("id", "rarity_value", "lv", "lv_max", "stage", "all_clear_flg")
    return dict({k: row[k] for k in fields}, kind=kind, name=base["name"], icon_no=base["icon_no"],
                item_rank=base["item_rank"], next_floor=no, next_boss_type=boss,
                boss_label=_BOSSES.get(boss, ""), stats={s: row[s] for s in STATS})


def item_world_index(ctx, conn):
    def owned(kind, rows):
        return [_gear_info(ctx.master, kind, row) for row in rows if row["del_flg"] in (0, [])]

    return dict(weapons=owned("weapon", ctx.save.get_weapons(conn)),
                equipments=owned("equipment", ctx.save.get_equipments(conn)))


# Item World encounter scaling is a clean-room model grounded in m_itemworld,
# m_innocent, m_weapon and m_equipment, not proven original native code
# (0 / 82,515 original native method bodies verified).
def _encounter(ctx, no, rank, boss):
    data, rng = tables(ctx.master), ctx.rng
    level = max(1, (rank - 1) * 15 + no * 3 + {3: 15, 4: 35, 5: 80}.get(boss, 0))
    resident = effect_rank = 0
    if no % 5 == 0 or rng.random() < 0.35:
        resident = rng.choice(data.residents)
        quality = min(50, rank + no // 5)
        effect_rank = rng.choices((1, 2, 3), weights=(100 - quality, quality + 10, quality // 2 + 1))[0]

    def enemy(eid):
        fighter = rng.choice(data.fighters)
        char = ctx.master.characters[fighter["id"]]
        stats = {s: max(1, char[s + "_min"] + char[s + "_per_lv"] * (level - 1)) for s in STATS}
        return dict(stats, id=eid, name=char["name"], lv=level, enemy_type=1,
                    m_character_id=char["id"], m_command_id_1=fighter["m_command_id"], command_lv_1=1,
                    **{k: char[k] for k in (*_ELEMENTS, *_RESISTS)})

    # IDs identify slots within the saved encounter, even when a fighter repeats.
    waves = [[enemy(3 * w + slot) for slot in range(1, 4)] for w in range(3)]
    if resident:
        waves[1][1].update(name="Resident Innocent", m_innocent_id=resident, effect_rank=effect_rank)
    if boss in _BOSSES:
        leader = waves[2][0]
        leader.update(name=_BOSSES[boss], enemy_type=2)
        leader["hp"] *= boss
        for stat in ("atk", "def", "inte", "res"):
            leader[stat] = leader[stat] * 3 // 2
    return waves, level, resident, effect_rank


def start_item_world(ctx, conn, params):
    kind = params.get("kind")
    row = _gear(ctx, conn, kind, params.get("id"))
    info = _gear_info(ctx.master, kind, row)
    no, rank, boss = info["next_floor"], info["item_rank"], info["next_boss_type"]
    _require(no is not None, "Item World already cleared")
    party = _party(ctx, conn, params)
    waves, level, resident, effect_rank = _encounter(ctx, no, rank, boss)
    request = dict(mode="item_world", gear_kind=kind, gear_id=row["id"], floor_no=no,
                   item_rank=rank, boss_type=boss, innocent_id=resident, innocent_rank=effect_rank)
    iw = _world(ctx.master, no)
    world = dict(info, **request, enemy_lv=level, bg_id=iw["bg_id"], bgm=iw["bgm"], boss_bgm=iw["boss_bgm"])
    return _start(ctx, conn, 3, party, request, waves, item_world=world)


def _finish(ctx, conn, delta, session, result, common, *, level=0, rewards=(), **extra):
    save = ctx.save
    _require(save.end_battle_session(conn, session["id"]), "No active battle session")
    battle._fold_record_delta(ctx, conn, delta, common, lost=result == 1)
    exp = hl = 0
    learned = []
    if result == 2:
        boosts = battle._active_boosts(conn)
        exp = int(max(10, level * 10) * ctx.config.battle.exp_multiplier) * boosts[1] // 100
        hl = max(500, level * 25) * boosts[2] // 100
        learned, _ = battle._give_exp(ctx, conn, delta, exp, dict.fromkeys(session["t_character_ids"], exp))
        save.add_item(conn, delta, 101, hl)
        record = save.get_record(conn)
        max_lv = max(r["lv"] for r in delta.rows["t_character"].values())
        kills = sum(len(w["positions"]) for w in session["response_json"]["wave_enemy_group"])
        save.update_record(conn, delta, character_lv_max=max(record["character_lv_max"], max_lv),
                           kill_enemy_total=record["kill_enemy_total"] + kills)
    return dict(player_exp=exp, learning_commands=learned,
                drop_result=battle._drop_result(hl, list(rewards), 1, delta),
                stage_mission_before=[], stage_mission_after=[], clear_m_area_id=0,
                clear_m_episode_id=0, clear_stage_rank=1, clear_stages=[],
                clear_areas=save.get_clear_areas(conn, 1), clear_episodes=save.get_clear_episodes(conn, 1),
                after_t_stage_current=None, **battle._after(ctx, conn, delta), **extra)


def end_tower_battle(ctx, conn, delta, session, result, common):
    if result == 1:
        return _finish(ctx, conn, delta, session, result, common)
    no = session["m_stage_id"]
    current = max(_current(conn), no)
    ctx.save._merge_row(conn, delta, "t_tower", dict(t_player_id=1), dict(current_m_tower_no=current))
    ctx.save.update_record(conn, delta, current_m_tower_no=current)
    floor = session["response_json"]["floor"]
    first = no not in _claimed(conn)
    rewards = []
    if first:
        ctx.save._put(conn, delta, "t_mission", dict(id=_TOWER + no, status=1, now_num=1))
        # Unsupported presents (including type 0) return granted=False without a drop.
        reward = battle.grant_present_reward(ctx, conn, delta, **floor["reward"])
        if reward["granted"]:
            rewards.append(reward)
    # Floors 51+ have display labels like "修羅Lv.1" and level 9999 enemies.
    proper = floor["proper_level"]
    level = int(proper) if str(proper).isdecimal() else max(e["lv"] for e in floor["enemies"])
    return _finish(ctx, conn, delta, session, result, common, level=level, rewards=rewards,
                   tower_floor_cleared=no, first_clear=first)


def _chest(ctx, conn, delta, rank, boss, rewards):
    target = min(40, rank + (2 if boss == 5 else 1))
    kind, mid = ctx.rng.choice(tables(ctx.master).chests[target])
    rarity = ctx.rng.randrange({3: 0, 4: 40, 5: 70}[boss], 100)
    reward = battle.grant_present_reward(ctx, conn, delta, present_type=3 if kind == "weapon" else 4,
                                         present_id=mid, present_rarity=rarity)
    rewards.append(reward)
    return dict(reward["rows"][0], kind=kind, item_rank=target)


def end_item_world_battle(ctx, conn, delta, session, result, common):
    if result == 1:
        return _finish(ctx, conn, delta, session, result, common)
    request = session["request_json"]
    kind, no, boss = request["gear_kind"], request["floor_no"], request["boss_type"]
    row = _gear(ctx, conn, kind, request["gear_id"])
    _require(_next_floor(row) == no, "Item World floor changed")
    base = _base(ctx.master, kind, row)
    cleared = no >= row["lv_max"]
    next_stage = row["lv_max"] if cleared else no + 1
    level = min(row["lv_max"], row["lv"] + 1)
    stats = {s: base[s + "_min"] + base[s + "_per_stage"] * (level - 1) for s in STATS}
    update = ctx.save.update_weapon if kind == "weapon" else ctx.save.update_equipment
    gear = update(conn, delta, row["id"], stage=next_stage, lv=level, all_clear_flg=int(cleared), **stats)
    rewards = []
    innocent = chest = None
    if request["innocent_id"]:
        reward = battle.grant_present_reward(ctx, conn, delta, present_type=8,
                                             present_id=request["innocent_id"],
                                             present_rarity=request["innocent_rank"])
        rewards.append(reward)
        innocent = reward["rows"][0]
    if boss in _BOSSES:
        chest = _chest(ctx, conn, delta, request["item_rank"], boss, rewards)
    progress = dict(gear=gear, kind=kind, floor_no=no, next_floor=_next_floor(gear), boss_type=boss,
                    all_clear=cleared, subdued_innocent=innocent, chest_gear=chest)
    return _finish(ctx, conn, delta, session, result, common, rewards=rewards,
                   level=session["response_json"]["item_world"]["enemy_lv"], item_world_result=progress)


def _enemy(master, row, commands, warnings):
    char = master.characters[row["m_character_id"]]
    weapon = master.weapons.get(row.get("m_weapon_id"), {})
    attrs = row if row.get("overwrite_attr", True) else char
    slots = [None] * 4
    for i in range(1, 5):
        cid = row.get(f"m_command_id_{i}")
        if cid in commands:
            slots[i - 1] = [cid, row.get(f"command_lv_{i}") or 1]
        elif cid:
            warnings.append(f"missing m_command {cid} for enemy {row['id']}")
    fields = ("m_enemy_id", "m_character_id", "name", "lv", "enemy_type", *STATS)
    entry = {key: row[key] for key in fields}
    if "m_innocent_id" in row:
        entry.update(m_innocent_id=row["m_innocent_id"], effect_rank=row["effect_rank"])
    return dict(entry, attr=[attrs[k] for k in _ELEMENTS], resist=[row[k] for k in _RESISTS],
                weapon_type=weapon.get("weapon_type", char["best_weapon_type"]),
                best_weapon_type=char["best_weapon_type"], timeline_position=-1, commands=slots,
                evilities=[], ai=[], angry=dict(params=[], commands=[]), fixed_turn=dict(cmd=[], turn=[]),
                regular_turn=[0, 0], rates={k: [100, 0, 0, 0, 0] for k in ("fine", "medium", "desperate")})


def build_endgame_payload(ctx, conn, session):
    """Use the persisted roster and waves, never a story stage with the same number."""
    master, response = ctx.master, session["response_json"]
    cache = payload._get_cache(master)
    warnings = []
    party, cmd_ids, skill_ids = payload._resolve_party_raw(ctx, conn, session["t_character_ids"], warnings)
    for row in response["m_enemies"]:
        cmd_ids.update(row[f"m_command_id_{i}"] for i in range(1, 5) if row.get(f"m_command_id_{i}"))
    commands = payload._fetch_commands(master, cache, cmd_ids, warnings)
    evilities = payload._fetch_evilities(master, cache, skill_ids, warnings)
    for member in party:
        member["commands"] = [dict(id=cid, lv=lv, max_lv=50) for cid, lv in member.pop("_raw_cmds")
                              if cid in commands]
        member["evilities"] = [sid for sid in member.pop("_raw_evilities") if sid in evilities]
    enemies = {str(row["id"]): _enemy(master, row, commands, warnings) for row in response["m_enemies"]}
    waves = []
    for group in response["wave_enemy_group"]:
        number = group["wave"]
        slots = [dict(slot=p["position"], m_enemy_id=p["m_enemy_id"], uid=f"e{number}-{p['position']}")
                 for p in group["positions"]]
        waves.append(dict(wave=number, enemies=slots))

    sid, no = session["id"], session["m_stage_id"]
    stamp = response["created_at"]
    tower = session["battle_type"] == 2
    info = response["floor" if tower else "item_world"]
    name = info["name"] if tower else f"{info['name']} - Item World {no}"
    return dict(rules_version=payload.RULES_VERSION,
                session=dict(battle_session_id=sid, m_stage_id=no, created_at=stamp,
                             seed=payload.fnv1a32(f"{sid}|{stamp}")),
                stage=dict(id=no, name=name, bgm=info["bgm"], boss_bgm=info["boss_bgm"],
                           bg_id=info["bg_id"], clear_num=int(info.get("cleared", False)),
                           auto_flg=1, skip_flg=0),
                party=party, waves=waves, enemies=enemies, missions=[],
                commands={str(k): v for k, v in commands.items()},
                evilities={str(k): v for k, v in evilities.items()},
                crit=payload._load_crit(master, cache), warnings=list(dict.fromkeys(warnings)))
