"""Read-only data views for the loopback client."""
import json
import re
from threading import Lock
from weakref import WeakKeyDictionary

from . import __version__
from .assets import AssetBridge
from .battle_payload import build_battle_payload
from .progression import level_cap_for_character
from .rpc import AppContext
from .save import _many

_CACHE = WeakKeyDictionary()
_LOCK = Lock()
_STATS = " hp_min atk_min def_min inte_min res_min spd_min"
_FIELDS = {
    "characters": "id name base_rare best_weapon_type attr_fire attr_water attr_wind attr_star class_name_1",
    "commands": "id name icon_type attr sp_min command_category resource_id description",
    "weapons": "id name icon_no item_rank weapon_type" + _STATS,
    "equipments": "id name icon_no item_rank equipment_type" + _STATS,
    "items": "id name item_type icon_no description",
    "innocents": "id name innocent_type effect_type",
}


def _json(status, data):
    return status, "application/json; charset=utf-8", json.dumps(
        data, ensure_ascii=False, separators=(",", ":")).encode()


def _pick(row, fields):
    return {k: row[k] for k in fields.split()}


def _lookups(master):
    with _LOCK:
        if master not in _CACHE:
            tables = {}
            for name, fields in _FIELDS.items():
                if name == "commands":
                    rows = master._query("SELECT " + fields.replace(" ", ",") + " FROM m_command")
                else:
                    rows = getattr(master, name).values()
                tables[name] = {str(r["id"]): _pick(r, fields) for r in rows}
            cast = {r["id"]: r for r in master._query("SELECT id,name,img_base FROM m_storycharacter")}
            enemies = {r["m_stage_id"] for r in master._query(
                "SELECT DISTINCT m_stage_id FROM m_stageenemygroup")}
            _CACHE[master] = tables, cast, enemies
        return _CACHE[master]


def _banner(master, g, art):
    gid = g["id"]
    result = _pick(g, "id name resource_name gacha_type price_type limit_type limit_num "
                      "selectable_count keep_gacha_count")
    lots = [dict(rarity=master.gacha_groups[lot["m_gacha_group_id"]]["rarity"],
                 rate=lot["rate"], selection=bool(lot["selection_flg"]))
            for lot in master.gacha_lots.get(gid, ())]
    choices = [dict(_pick(r, "id m_character_id rarity"),
                    name=master.characters.get(r["m_character_id"], {}).get("name", ""))
               for r in master.gacha_selection_chars.get(gid, ())]
    return dict(result, prices=g["_prices"], gacha_nums=g["_gacha_nums"],
                has_fixed_slot=bool(g["_fix_group_ids"]), has_art=art,
                lots=lots, selection_chars=choices)


def _story(master, number):
    if not re.fullmatch(r"[0-9]{1,12}", number):
        return _json(400, {"error": "Invalid story ID"})
    sid = int(number)
    story = master.get_story(sid)
    if not story:
        return _json(404, {"error": "Unknown story"})
    cast = _lookups(master)[1]
    talks = []
    for row in master.get_story_talks(sid):
        talk = _pick(row, "no bg_id talk_chara_no window_type talk_text "
                          "bgm se voice_character_id voice_name")
        for key in ("chara1", "chara2", "chara3"):
            char = cast.get(row[key + "_m_story_character_id"])
            name = row[key + "_name"]
            talk[key] = (dict(name=name or char["name"], img_base=char["img_base"] if char else 0,
                              disabled=bool(row[key + "_disabled"])) if char or name else None)
        talks.append(talk)
    return _json(200, dict(m_story_id=sid, title=story["title"], talks=talks))


def _stage_page(ctx, stories, combat, q, page):
    master = ctx.master
    if stories:
        rows = master._query(
            "SELECT s.id AS m_stage_id,s.m_story_id,s.name AS stage_name,t.title,s.m_area_id,s.rank "
            "FROM m_stage s LEFT JOIN m_story t ON t.id=s.m_story_id WHERE s.m_story_id>0 ORDER BY s.id")
        if q:
            rows = [r for r in rows if q in str(r["m_stage_id"]) or q in str(r["m_story_id"])
                    or q in r["stage_name"].casefold() or q in (r["title"] or "").casefold()]
        else:
            rows = sorted(rows, key=lambda r: r["m_stage_id"] != 101101)
    else:
        rows = master._query("SELECT id,name,m_area_id,rank,proper_level,act,exp,skip_flg,bg_id,"
                             "m_story_id FROM m_stage ORDER BY id")
        if combat:
            enemies = _lookups(master)[2]
            rows = [r for r in rows if not r["m_story_id"] and r["id"] in enemies]
        if q:
            rows = [r for r in rows if q in str(r["id"]) or q in r["name"].casefold()]
        else:
            priority = {100101: 0, 5010101: 1}
            rows = sorted(rows, key=lambda r: priority.get(r["id"], 2))
    with ctx.lock, ctx.save.tx() as (conn, _):
        clears = {(r["m_stage_id"], r["rank"]): r for r in ctx.save.get_clear_stages(conn)}
    results = []
    for row in rows[page]:
        sid = row["m_stage_id" if stories else "id"]
        clear = clears.get((sid, row["rank"]), {})
        entry = dict(row, cleared=bool(clear.get("clear_flg")))
        if not stories:
            entry["clear_num"] = clear.get("clear_num", 0)
        results.append(entry)
    return {"total": len(rows), "stories" if stories else "stages": results}


_EXTRA = WeakKeyDictionary()
_COLLECTIONS = {"characters": "character", "weapons": "weapon", "equipments": "equipment"}
_RETROFIT_LABELS = {
    1: "Command", 2: "Sub-evility", 3: "All stats except SPD", 4: "Character skill SP",
    5: "HP", 6: "ATK", 7: "DEF", 8: "INT", 9: "RES", 10: "Fire resistance",
    11: "Water resistance", 12: "Wind resistance", 13: "Star resistance", 14: "Durability",
}


def _master_rows(master, sql, *, group=None):
    """Only cache master rows. Player annotations are built afresh on every request."""
    with _LOCK:
        cache = _EXTRA.setdefault(master, {})
        if sql not in cache:
            rows = master._query(sql)
            if group:
                groups = {}
                for row in rows:
                    groups.setdefault(row[group], []).append(row)
                cache[sql] = groups
            else:
                cache[sql] = {row["id"]: row for row in rows}
        return cache[sql]


def _integer(value, minimum=1, maximum=2**63 - 1):
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if not isinstance(value, str) or not re.fullmatch("[0-9]{1,19}", value):
        raise ValueError
    n = int(value)
    if not minimum <= n <= maximum:
        raise ValueError
    return n


def _character_stories(master):
    return _master_rows(master, "SELECT id,m_character_id,lv,number,title,present_type,present_id,"
                                "present_rarity,present_num,del_flg FROM m_characterstory "
                                "WHERE del_flg=0 ORDER BY id")


def _story_info(row):
    return dict(m_character_story_id=row["id"], m_character_id=row["m_character_id"],
                number=row["number"], title=row["title"],
                reward=_pick(row, "present_type present_id present_rarity present_num"))


def _character_story(master, sid):
    row = _character_stories(master).get(sid)
    if not row:
        return _json(404, {"error": "Unknown character story"})
    mid = row["m_character_id"]
    speaker = dict(name=master.characters.get(mid, {}).get("name", ""), img_base=mid, disabled=False)
    rows = _master_rows(master, "SELECT m_character_story_id,no,bg_id,window_type,talk_text,bgm "
                        "FROM m_characterstorytalk ORDER BY m_character_story_id,no,id",
                        group="m_character_story_id")
    talks = [dict(_pick(t, "no bg_id window_type talk_text bgm"), talk_chara_no=1, se="",
                  voice_character_id=0, voice_name="", chara1=speaker, chara2=None, chara3=None)
             for t in rows.get(sid, ())]
    return _json(200, dict(_story_info(row), talks=talks))


def _character_story_page(ctx, conn, q, page, character_id):
    collections = {c["m_character_id"]: c for c in _many(conn, "t_character_collection")}
    owned = {r[0] for r in conn.execute("SELECT DISTINCT m_character_id FROM t_character WHERE del_flg=0")}
    stories = []
    for row in _character_stories(ctx.master).values():
        mid = row["m_character_id"]
        if character_id is not None and mid != character_id:
            continue
        name = ctx.master.characters.get(mid, {}).get("name", "")
        if q and not any(q in s.casefold() for s in (name, row["title"], str(mid), str(row["id"]))):
            continue
        col = collections.get(mid, {})
        stories.append(dict(row, **_story_info(row), character_name=name, owned=mid in owned,
                            max_lv=col.get("max_lv", 0),
                            read=(row["number"] or row["id"]) in col.get("story_status", ())))
    return dict(total=len(stories), stories=stories[page])


def _memories(ctx, conn, q, page):
    owned = {r["m_memory_id"]: r for r in ctx.save.get_memories(conn)}
    rows = [r for r in ctx.master.memories.values() if q in str(r["id"]) or q in r["name"].casefold()]
    memories = []
    for row in rows[page]:
        mid = row["id"]
        saved = owned.get(mid, {})
        memories.append(dict(row, m_memory_id=mid, stories=ctx.master.memory_stories.get(mid, []),
                             t_memory_id=saved.get("id"), piece_num=saved.get("piece_num", 0),
                             read_m_story_ids=saved.get("read_m_story_ids", [])))
    return dict(total=len(rows), memories=memories)


def _customize(ctx, conn):
    profile = ctx.save.get_profile(conn) or {}
    unlocked = {r[0] for r in conn.execute("SELECT m_home_customize_id FROM t_home_customize")}
    rows = _master_rows(ctx.master, "SELECT id,name,custom_type,file_name,default_flg "
                        "FROM m_homecustomize ORDER BY id")

    def choices(kind):
        return [dict(row, unlocked=row["default_flg"] == 1 or row["id"] in unlocked)
                for row in rows.values() if row["custom_type"] == kind]

    return dict(backgrounds=choices(1), bgms=choices(2), home_bg_image_id=profile.get("home_bg_image_id", 0),
                home_bg_music_id=profile.get("home_bg_music_id", 0))


def _codex(ctx, conn, kind, q, page, owned_only):
    counts = {}
    entries = []
    for name, singular in _COLLECTIONS.items():
        table = getattr(ctx.master, name)
        collection = {row["m_" + singular + "_id"]: row
                      for row in _many(conn, "t_" + singular + "_collection")}
        counts[name] = dict(owned=len(collection.keys() & table.keys()), total=len(table))
        if name == kind:
            for mid, row in sorted(table.items()):
                if owned_only and mid not in collection:
                    continue
                if q in str(mid) or q in row["name"].casefold():
                    entries.append(dict(_pick(row, _FIELDS[name]), owned=mid in collection,
                                        collection=collection.get(mid)))
    return dict(counts=counts, kind=kind, total=len(entries), entries=entries[page])


def _progression(ctx, conn, cid):
    char = ctx.save.get_character(conn, cid)
    if not char or char["del_flg"]:
        return _json(404, {"error": "Character not owned"})
    master = ctx.master
    mid = char["m_character_id"]
    base = master.characters.get(mid)
    if not base:
        return _json(404, {"error": "Unknown character"})
    commands = _master_rows(master, "SELECT id,name,icon_type,attr,max_lv,sp_min,description FROM m_command")
    skills = _master_rows(master, "SELECT id,name,description FROM m_leaderskill")
    learned = []
    for row in ctx.save.get_character_commands(conn, cid):
        info = commands.get(row["m_command_id"], {})
        learned.append(dict(row, name=info.get("name", ""), icon_type=info.get("icon_type", 0),
                            attr=info.get("attr", 0), max_lv=info.get("max_lv", 0),
                            sp_min=info.get("sp_min", 0), description=info.get("description", "")))
    evilities = []
    for slot in range(4):
        sid = char[f"m_leader_skill_id_sub_{slot}"] if slot else char["m_leader_skill_id"]
        skill = skills.get(sid, {})
        active = not slot or char[f"unlock_m_leader_skill_sub_{slot}"]
        evilities.append(dict(slot=slot, id=sid, unlocked=bool(sid and active),
                              name=skill.get("name", ""), description=skill.get("description", "")))
    rows = _master_rows(master, "SELECT * FROM m_characterretrofit ORDER BY order_no,id",
                        group="m_character_id")
    unlocked = set(char["m_character_retrofit_ids"])
    retrofits = []
    for row in rows.get(mid, ()):
        kind, value = row["retrofit_type"], row["retrofit_value"]
        command = commands.get(value, {}) if kind == 1 else {}
        evility = evilities[value] if kind == 2 and 1 <= value <= 3 else {}
        retrofits.append(dict(row, unlocked=row["id"] in unlocked, label=_RETROFIT_LABELS.get(kind, ""),
                              command_name=command.get("name", ""), evility_name=evility.get("name", "")))
    mana = _master_rows(master, "SELECT * FROM m_manarank ORDER BY mana_rank")
    wm = _master_rows(master, "SELECT * FROM m_weaponmasteryrank ORDER BY rank", group="character_type")
    cap = level_cap_for_character(char, unlimited=ctx.config.gacha.mode == "unlimited")
    return _json(200, dict(character=char, lv_cap=cap, base_rare=base["base_rare"],
                           character_type=base["character_type"], retrofits=retrofits,
                           mana_ranks=list(mana.values()), wm_ranks=wm.get(base["character_type"], []),
                           learned_commands=learned, evilities=evilities))


def _town_view(ctx, route, query, param):
    try:
        if route.startswith(("character_story/", "progression/")):
            number = _integer(route.split("/", 1)[1])
        elif route != "town/customize":
            limit = _integer(query.get("limit", "200"), maximum=200)
            offset = _integer(query.get("offset", "0"), minimum=0)
            page = slice(offset, offset + limit)
            q = param("q").strip().casefold()
            mid = (_integer(query["m_character_id"])
                   if route == "character_stories" and "m_character_id" in query else None)
    except ValueError:
        return _json(400, {"error": "Invalid ID or pagination"})

    if route.startswith("character_story/"):
        return _character_story(ctx.master, number)
    with ctx.lock, ctx.save.tx() as (conn, _):
        if route.startswith("progression/"):
            return _progression(ctx, conn, number)
        if route == "character_stories":
            data = _character_story_page(ctx, conn, q, page, mid)
        elif route == "memories":
            data = _memories(ctx, conn, q, page)
        elif route == "town/customize":
            data = _customize(ctx, conn)
        else:
            kind = param("kind", "characters")
            if kind not in _COLLECTIONS:
                return _json(400, {"error": "Invalid codex kind"})
            data = _codex(ctx, conn, kind, q, page, param("owned_only") == "1")
    return _json(200, data)


_EPISODE_LABELS = {
    1: "Main Story",
    2: "Disgaea History",
    3: "Dark Gates",
    4: "Events",
    5: "Memory Events",
    6: "Extra",
    7: "Abyss Gate",
    8: "Research",
    9: "Special",
}


def _campaign_tables(master):
    episodes = _master_rows(master, "SELECT id,episode_type,no,name FROM m_episode "
                                    "ORDER BY episode_type,no,id")
    areas_by_ep = _master_rows(master, "SELECT id,m_episode_id,name,heading,description,bg_id,sort "
                                       "FROM m_area ORDER BY m_episode_id,sort,id",
                               group="m_episode_id")
    stages_by_area = _master_rows(master, "SELECT id,m_area_id,name,rank,proper_level,act,exp,"
                                          "skip_flg,bg_id,m_story_id,no,sort FROM m_stage "
                                          "ORDER BY m_area_id,no,sort,id",
                                  group="m_area_id")
    enemies = _lookups(master)[2]
    return episodes, areas_by_ep, stages_by_area, enemies


def _stage_maps(conn):
    clears = {(r["m_stage_id"], r["rank"]): r for r in _many(conn, "t_clear_stage")}
    missions = {(r["m_stage_id"], r["rank"]): r for r in _many(conn, "t_stage_mission")}
    return clears, missions


def _stage_entry(row, enemies, clears, missions):
    key = (row["id"], row["rank"])
    clear = clears.get(key, {})
    mission = missions.get(key, {})
    return dict(
        _pick(row, "id name rank proper_level act exp skip_flg bg_id m_story_id"),
        is_combat=bool(not row["m_story_id"] and row["id"] in enemies),
        cleared=bool(clear.get("clear_flg") and not clear.get("del_flg")),
        clear_num=clear.get("clear_num", 0),
        missions_cleared=sum(1 for k in ("clear_flg_1", "clear_flg_2", "clear_flg_3")
                             if mission.get(k)),
    )


def _campaigns_page(ctx, conn, episode_type, q, page):
    episodes, areas_by_ep, stages_by_area, enemies = _campaign_tables(ctx.master)
    clears, _ = _stage_maps(conn)
    cleared_episodes = set()
    for row in _many(conn, "t_clear_episodes"):
        cleared_episodes.update(row.get("m_episode_ids", ()))
    counts = {t: 0 for t in _EPISODE_LABELS}
    matched = []
    for ep in episodes.values():
        etype = ep["episode_type"]
        if etype in counts:
            counts[etype] += 1
        if episode_type is not None and etype != episode_type:
            continue
        if q and q not in str(ep["id"]) and q not in ep["name"].casefold():
            continue
        matched.append(ep)
    categories = [dict(episode_type=t, label=label, count=counts[t])
                  for t, label in _EPISODE_LABELS.items()]
    results = []
    for ep in matched[page]:
        areas = areas_by_ep.get(ep["id"], ())
        stage_count = 0
        combat_count = 0
        cleared_count = 0
        for area in areas:
            for st in stages_by_area.get(area["id"], ()):
                stage_count += 1
                if not st["m_story_id"] and st["id"] in enemies:
                    combat_count += 1
                clear = clears.get((st["id"], st["rank"]), {})
                if clear.get("clear_flg") and not clear.get("del_flg"):
                    cleared_count += 1
        results.append(dict(
            _pick(ep, "id episode_type no name"),
            area_count=len(areas),
            stage_count=stage_count,
            combat_stage_count=combat_count,
            cleared_count=cleared_count,
            cleared=ep["id"] in cleared_episodes,
        ))
    return dict(categories=categories, total=len(matched), episodes=results)


def _episode_detail(ctx, conn, episode_id):
    episodes, areas_by_ep, stages_by_area, enemies = _campaign_tables(ctx.master)
    ep = episodes.get(episode_id)
    if not ep:
        return _json(404, {"error": "Unknown episode"})
    clears, missions = _stage_maps(conn)
    areas = []
    for area in areas_by_ep.get(episode_id, ()):
        stages = [_stage_entry(st, enemies, clears, missions)
                  for st in stages_by_area.get(area["id"], ())]
        areas.append(dict(_pick(area, "id name heading description bg_id"), stages=stages))
    return _json(200, dict(episode=_pick(ep, "id episode_type no name"), areas=areas))


def _gates_view(ctx, conn):
    _, _, stages_by_area, enemies = _campaign_tables(ctx.master)
    gate_rows = _master_rows(
        ctx.master,
        "SELECT g.id,g.m_area_id,g.m_item_id,g.max_count,g.max_use_item,a.name "
        "FROM m_gate g JOIN m_area a ON a.id=g.m_area_id ORDER BY g.id",
    )
    clears, missions = _stage_maps(conn)
    saved_gates = {r["m_area_id"]: r for r in _many(conn, "t_gate")}
    key_item = ctx.save.get_item(conn, 1401) or {}
    gates = []
    for row in gate_rows.values():
        state = saved_gates.get(row["m_area_id"], {})
        stages = [_stage_entry(st, enemies, clears, missions)
                  for st in stages_by_area.get(row["m_area_id"], ())]
        gates.append(dict(
            _pick(row, "id m_area_id m_item_id name max_count max_use_item"),
            use_item_num=state.get("use_item_num", 0),
            use_item_at=state.get("use_item_at", ""),
            stages=stages,
        ))
    return dict(gate_keys=key_item.get("num", 0), gates=gates)


def _campaign_view(ctx, route, query, param):
    try:
        if route.startswith("episode/"):
            episode_id = _integer(route.split("/", 1)[1])
        elif route == "campaigns":
            limit = _integer(query.get("limit", "60"), maximum=200)
            offset = _integer(query.get("offset", "0"), minimum=0)
            page = slice(offset, offset + limit)
            q = param("q").strip().casefold()
            episode_type = (_integer(query["episode_type"], minimum=1, maximum=9)
                            if "episode_type" in query else None)
    except ValueError:
        return _json(400, {"error": "Invalid ID, filter, or pagination"})

    with ctx.lock, ctx.save.tx() as (conn, _):
        if route.startswith("episode/"):
            return _episode_detail(ctx, conn, episode_id)
        if route == "gates":
            return _json(200, _gates_view(ctx, conn))
        return _json(200, _campaigns_page(ctx, conn, episode_type, q, page))


def handle_client_api(ctx: AppContext, assets: AssetBridge, method: str, path: str,
                      query: dict, audio=None) -> tuple[int, str, bytes]:
    route = path.removeprefix("/client/api/")
    town = route in ("character_stories", "memories", "town/customize", "codex") or route.startswith(
        ("character_story/", "progression/"))
    campaign = route in ("campaigns", "gates") or route.startswith("episode/")
    if not path.startswith("/client/api/") or (
            not town and not campaign
            and route not in ("bootstrap", "banners", "stories", "stages", "battle/payload")
            and not route.startswith("story/")):
        return _json(404, {"error": "Unknown route"})
    if method != "GET":
        return _json(405, {"error": "GET required"})
    master = ctx.master
    if route == "bootstrap":
        return _json(200, dict(version=__version__, assets_available=assets.available,
                               asset_root=str(assets.asset_root), config=ctx.config.to_dict(),
                               audio=dict(available=bool(audio and audio.available),
                                          ffmpeg=bool(audio and audio.ffmpeg_ready),
                                          format=audio.output_format if audio else ctx.config.audio.format),
                               **_lookups(master)[0]))
    if route == "battle/payload":
        values = query.get("session", [])
        raw = values[0] if isinstance(values, list) and len(values) == 1 else ""
        digits = raw.lstrip("0") if isinstance(raw, str) and re.fullmatch("[0-9]+", raw) else ""
        if not digits or len(digits) > 19 or int(digits) > 2**63 - 1:
            return _json(400, {"error": "Invalid battle session ID"})
        with ctx.lock, ctx.save.tx() as (conn, _):
            active = ctx.save.get_active_battle_session(conn)
            if active is None:
                return _json(404, {"error": "No active battle"})
            if active["id"] != int(digits):
                return _json(409, {"error": "Battle session mismatch"})
            return _json(200, build_battle_payload(ctx, conn, session=active))
    if route.startswith("story/"):
        return _story(master, route[6:])

    def param(name, default=""):
        value = query.get(name, default)
        return value[0] if isinstance(value, list) and value else value

    if town:
        return _town_view(ctx, route, query, param)
    if campaign:
        return _campaign_view(ctx, route, query, param)

    try:
        limit = max(1, min(200, int(param("limit", 50 if route == "stories" else 40))))
        offset = max(0, int(param("offset", 0)))
    except (ValueError, TypeError):
        return _json(400, {"error": "Invalid pagination"})
    page = slice(offset, offset + limit)
    q = param("q").strip().casefold()
    if route == "banners":
        art = assets.banner_ids if assets.master is master else {
            gid for gid in master.gachas if assets.has_banner_art(gid)}
        selectable = param("selectable_only") == "1"
        only_art = param("has_art") == "1"
        rows = [g for g in master.gachas.values()
                if (not selectable or g["selectable_count"] > 0)
                and (not only_art or g["id"] in art)
                and (q in str(g["id"]) or q in g["name"].casefold()
                     or q in (g["resource_name"] or "").casefold())]
        first = q or "100001"
        rows.sort(key=lambda g: (str(g["id"]) != first, g["id"] not in art, -g["id"]))
        return _json(200, dict(total=len(rows), banners=[
            _banner(master, g, g["id"] in art) for g in rows[page]]))
    return _json(200, _stage_page(ctx, route == "stories", param("combat_only", "1") == "1", q, page))
