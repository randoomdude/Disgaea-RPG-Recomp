"""Read-only data views for the loopback client."""
import json
import re
from threading import Lock
from weakref import WeakKeyDictionary

from . import __version__
from .assets import AssetBridge
from .battle_payload import build_battle_payload
from .rpc import AppContext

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


def handle_client_api(ctx: AppContext, assets: AssetBridge, method: str, path: str,
                      query: dict, audio=None) -> tuple[int, str, bytes]:
    route = path.removeprefix("/client/api/")
    if not path.startswith("/client/api/") or (
            route not in ("bootstrap", "banners", "stories", "stages", "battle/payload")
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
