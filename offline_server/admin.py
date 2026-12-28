"""Loopback dashboard and JSON endpoints."""
import html
import json
import random

from . import battle_engine
from .config import save_config
from .gacha_engine import execute_gacha, grant_character
from .rpc import ApiError, _reject_nonfinite

_ADMIN_ROUTES = {
    "/admin/status": {"GET"},
    "/admin/banners": {"GET"},
    "/admin/roster": {"GET"},
    "/admin/history": {"GET"},
    "/admin/stages": {"GET"},
    "/admin/decks": {"GET"},
    "/admin/unlock_stories": {"POST"},
    "/admin/summon": {"POST"},
    "/admin/grant": {"POST"},
    "/admin/config": {"POST"},
    "/admin/reset": {"POST"},
}


def _banner(master, g):
    lots = [dict(rarity=master.gacha_groups[lot["m_gacha_group_id"]]["rarity"],
                 rate=lot["rate"], selection=bool(lot["selection_flg"]))
            for lot in master.gacha_lots.get(g["id"], ())]
    return dict(id=g["id"], name=g["name"], gacha_nums=g["_gacha_nums"], prices=g["_prices"],
                price_type=g["price_type"], selectable_count=g["selectable_count"],
                has_fixed_slot=bool(g["_fix_group_ids"]), lots=lots)


def _named(master, row):
    char = master.characters.get(row.get("m_character_id", row.get("item_id")), {})
    return dict(row, name=char.get("name", ""), base_rare=char.get("base_rare"))


def _number(body, key, default=0):
    value = body.get(key, default)
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise ValueError("Invalid " + key)
    return value


def _api(ctx, method, path, query, data):
    allowed = _ADMIN_ROUTES.get(path)
    if allowed is None:
        raise ApiError(404, 404, "Unknown admin route")
    if method not in allowed:
        raise ApiError(405, 405, "Method not allowed")
    save, master = ctx.save, ctx.master
    if method == "POST" and path == "/admin/config":
        audio = data.get("audio")
        if isinstance(audio, dict) and {"ffmpeg_path", "streaming_assets", "decoder"}.intersection(audio):
            raise ValueError("Audio paths and decoder require local configuration")
        cfg = ctx.config.apply_patch(data)
        if ctx.config_path:
            save_config(cfg, ctx.config_path)
        if cfg.gacha.seed != ctx.config.gacha.seed:
            ctx.rng = random.Random(cfg.gacha.seed)
        ctx.config = save.config = cfg
        return {"config": cfg.to_dict()}
    if method == "POST" and path == "/admin/reset":
        return {"profile": save.reset_save(master)}

    def param(key, default):
        value = query.get(key, default)
        return value[0] if isinstance(value, list) else value

    limit = max(1, min(5000, int(param("limit", {"/admin/banners": 50,
                                                "/admin/stages": 50,
                                                "/admin/roster": 200}.get(path, 100)))))
    offset = max(0, int(param("offset", 0)))
    if method == "GET" and path == "/admin/stages":
        total, stages = master.list_stages(param("q", "").strip(), limit, offset)
        return {"total": total, "stages": stages}
    if method == "GET" and path == "/admin/banners":
        q = param("q", "").strip().casefold()
        matches = [g for g in master.gachas.values() if q in str(g["id"]) or q in g["name"].casefold()]
        return dict(total=len(matches), banners=[_banner(master, g)
                    for g in matches[offset:offset + limit]])

    with save.tx() as (conn, delta):
        profile = save.ensure_seeded(conn, delta, master)
        if method == "GET" and path == "/admin/decks":
            return dict(decks=save.get_decks(conn), weapons=save.get_weapons(conn),
                        equipments=save.get_equipments(conn), innocents=save.get_innocents(conn),
                        active_battle=save.get_active_battle_session(conn),
                        cleared_stages=len(save.get_clear_stages(conn)),
                        memories=len(save.get_memories(conn)))
        if method == "POST" and path == "/admin/unlock_stories":
            return save.unlock_all_stories(conn, delta, master)
        if method == "GET" and path == "/admin/status":
            counts = {key: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                      for key, table in (("characters", "t_character"), ("history", "gacha_history"),
                                         ("presents", "t_present"), ("request_logs", "request_log"))}
            counts["banners"] = len(master.gachas)
            return dict(profile=profile, status=save.get_status(conn), stones=save.get_stones(conn),
                        hl=save.get_item(conn, 101)["num"], config=ctx.config.to_dict(), counts=counts)
        if method == "GET" and path == "/admin/roster":
            total = conn.execute("SELECT count(*) FROM t_character").fetchone()[0]
            rows = conn.execute("SELECT * FROM t_character ORDER BY id DESC LIMIT ? OFFSET ?",
                                (limit, offset))
            roster = []
            for row in rows:
                char = _named(master, dict(row))
                char["m_character_retrofit_ids"] = json.loads(char["m_character_retrofit_ids"])
                roster.append(char)
            return dict(total=total, roster=roster)
        if method == "GET" and path == "/admin/history":
            gid = param("m_gacha_id", "")
            history = save.get_gacha_history(conn, limit, int(gid) if gid else None)
            return {"history": [dict(_named(master, r),
                    banner_name=master.gachas.get(r["m_gacha_id"], {}).get("name", ""))
                    for r in history]}
        if method == "POST" and path == "/admin/summon":
            free = data.get("is_gacha_free", False)
            if type(free) is not bool:
                raise ValueError("Expected boolean is_gacha_free")
            result = execute_gacha(ctx, conn, delta, m_gacha_id=_number(data, "m_gacha_id"),
                                   num=_number(data, "num", -1), is_gacha_free=free,
                                   item_id=_number(data, "item_id"))
            result["gacha_result"] = [_named(master, r) for r in result["gacha_result"]]
            return result
        if method == "POST" and path == "/admin/grant":
            for kind, key in enumerate(("free_stones", "paid_stones")):
                if amount := _number(data, key):
                    save.add_stones(conn, delta, kind, amount)
            if hl := _number(data, "hl"):
                save.add_item(conn, delta, 101, hl)
            if item := _number(data, "item_id"):
                if item not in master.items:
                    raise ValueError("Unknown item")
                save.add_item(conn, delta, item, _number(data, "item_num", 1))
            if char := _number(data, "m_character_id"):
                grant_character(ctx, conn, delta, char, level=_number(data, "level", 1),
                                rarity=_number(data, "rarity") or None)
            for key, grant in (("m_weapon_id", battle_engine.grant_weapon),
                               ("m_equipment_id", battle_engine.grant_equipment),
                               ("m_innocent_id", battle_engine.grant_innocent)):
                if key in data:
                    grant(ctx, conn, delta, _number(data, key))
            if "m_memory_id" in data:
                memory = _number(data, "m_memory_id")
                if not memory or memory not in master.memories:
                    raise ValueError("Unknown memory")
                existing = save.get_memory(conn, memory)
                save.upsert_memory(conn, delta, memory,
                                   piece_num=(existing["piece_num"] if existing else 0) + 1)
            return {"after_t_data": delta.to_update_player_data()}
    raise ApiError(404, 404, "Unknown admin route")


def handle_admin(ctx, method: str, path: str, query: dict, body: bytes) -> tuple[int, str, bytes]:
    path = path.rstrip("/")
    if method == "GET" and path == "/admin":
        page = _PAGE.replace("@title@", html.escape("Offline Summons"))
        return 200, "text/html; charset=utf-8", page.encode()
    try:
        data = json.loads(body or b"{}", parse_constant=_reject_nonfinite)
        if not isinstance(data, dict):
            raise ValueError("Expected an object")
        result = _api(ctx, method, path, query, data)
        status = 200
    except ApiError as exc:
        status, result = exc.status, {"error": exc.message}
    except (ValueError, TypeError, OverflowError) as exc:
        status, result = 400, {"error": str(exc)}
    return status, "application/json; charset=utf-8", json.dumps(result, ensure_ascii=False).encode()


_PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>@title@</title>
<style>
*{box-sizing:border-box}body{margin:auto;padding:24px;max-width:1160px;background:#10111a;color:#f3f3fa;font:15px/1.5 system-ui}
header,.row{display:flex;flex-wrap:wrap;align-items:center;gap:10px}header{justify-content:space-between}
h1,h2,p{margin:0 0 12px}h2{font-size:18px}small,label,#rates{color:#bcbdd3}
section,details{margin:16px 0;padding:18px;background:#1b1d2c;border:1px solid #313448;border-radius:14px}
button,input,select{padding:10px;border:1px solid #434661;border-radius:7px;background:#121420;color:inherit;font:inherit;max-width:100%}
button,summary{cursor:pointer;font-weight:650}button{background:#353953}button:hover{border-color:#b8adff}
.primary{background:#bba5ff;color:#17142c}button:disabled{opacity:.35;cursor:default}
input[type=number]{width:115px}label{display:grid;gap:4px}#search,#banner{width:100%;margin-bottom:10px}
#results,.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(170px,100%),1fr));gap:9px}
article{background:#282b41;padding:12px;border-radius:9px;overflow-wrap:anywhere}b{color:#ffda89}
#notice{position:sticky;top:0;background:#10111a;color:#93e5d2;padding:6px 0;z-index:1}
#reset{color:#ffabb8}summary{color:#cfc4ff}form{margin-top:14px}.scroll{max-height:435px;overflow:auto}
</style>
<header><h1>@title@</h1><button id="refresh">Refresh save</button></header>
<div id="balance"></div><div id="notice" role="status"></div>
<section><h2>Summon</h2><input id="search" placeholder="Search by banner name or ID" aria-label="Banner search">
<select id="banner" aria-label="Banner"></select><p id="rates"></p>
<div class="row"><button class="primary" id="one">Summon 1x</button><button class="primary" id="ten">Summon 10x</button>
<label>Ticket ID<input id="ticket" type="number" min="0"></label></div><div id="results"></div></section>
<details><summary>Rules and probabilities</summary><form id="rules" class="row">
<label>Mode<select id="mode"><option>unlimited</option><option>authentic</option></select></label>
<label>Weights<select id="source"><option>master</option><option>override</option></select></label>
<div id="weights" class="row"></div>
<label>Pickup multiplier<input id="boost" type="number" min="0" step="any" required></label>
<label>Pity<select id="pity"><option>authentic</option><option>hard</option><option>soft</option></select></label>
<div id="pityFields" class="row"></div><button>Save rules</button></form>
<small>Authentic applies prices, dates and limits. Unlimited ignores them. Fixed slots use their own pool.</small></details>
<details><summary>Grant resources and characters</summary><form id="grant" class="row"></form></details>
<section><h2>Phase 2 · Decks and stories</h2>
<div id="deckSummary"></div><small id="battleSummary"></small>
<form class="row" id="gearGrant">
<label>Weapon ID<input id="m_weapon_id" type="number" min="1"></label>
<label>Equipment ID<input id="m_equipment_id" type="number" min="1"></label>
<label>Innocent ID<input id="m_innocent_id" type="number" min="1"></label>
<label>Memory ID<input id="m_memory_id" type="number" min="1"></label>
<button>Grant IDs</button><button type="button" id="unlock">Unlock all stories</button></form>
<form class="row" id="stageSearch"><input id="stageQuery" placeholder="Stage name or ID" aria-label="Stage search">
<button>Search stages</button><small id="stageCount"></small></form>
<div class="grid scroll" id="stageResults"></div></section>
<section><div class="row"><h2>Roster</h2><button id="prev">Previous</button><span id="page"></span><button id="next">Next</button></div>
<div class="grid scroll" id="roster"></div></section>
<section><h2>Recent draws</h2><div class="scroll" id="history"></div></section>
<button id="reset">Reset save</button>
<script>
const $=id=>document.getElementById(id);
function esc(v){return String(v).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
const fields=(keys)=>keys.map(k=>`<label>${esc(k.replaceAll('_',' '))}<input type="number" min="0" id="${esc(k)}"></label>`).join('');
const resources=['free_stones','paid_stones','hl','item_id','item_num','m_character_id','rarity','level'];
const pityKeys=['hard_r4_every','soft_start','soft_step_permille'];
$('grant').innerHTML=fields(resources)+'<button>Grant</button>';
$('pityFields').innerHTML=fields(pityKeys);
$('weights').innerHTML=fields(['star_2','star_3','star_4']);
let banners=[],offset=0;
async function api(path,data){
 const res=await fetch('/admin/'+path,data?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)}:{});
 const result=await res.json(); if(!res.ok)throw Error(result.error);return result
}
function action(fn){return async e=>{e?.preventDefault();$('notice').textContent='';try{await fn()}catch(err){$('notice').textContent=err.message}}}
function select(){
 const b=banners.find(b=>b.id===+$('banner').value);
 $('one').disabled=!b||!b.gacha_nums.some(n=>n===1||n===0);$('ten').disabled=!b||!b.gacha_nums.includes(10);
 $('rates').textContent=b?'Master rates  '+b.lots.map(l=>'★'+l.rarity+' '+l.rate/10+'%').join(' / ')+
 (b.has_fixed_slot?'  ·  Fixed final slot':'')+'  ·  '+(b.price_type===4?'Tickets':(b.price_type===3?'Paid stones ':'Stones ')+b.prices.join(' / ')):'No matches';
}
function filter(){
 const q=$('search').value.toLowerCase(),old=$('banner').value||'100001';
 $('banner').innerHTML=banners.filter(b=>(b.id+' '+b.name).toLowerCase().includes(q)).map(b=>
 `<option value="${b.id}" ${b.id==old?'selected':''}>${b.id} · ${esc(b.name)}</option>`).join('');select()
}
function cards(rows){return rows.map(r=>`<article><b>★${r.rarity}</b> ${esc(r.name)}<br><small>#${r.id} · Lv ${r.lv||r.level||1} · Master ${r.item_id||r.m_character_id}</small></article>`).join('')}
async function refreshDecks(){
 const d=await api('decks'),b=d.active_battle;
 const decks=d.decks.map(row=>'#'+row.deck_no+' '+row.name).join(', ');
 $('deckSummary').textContent=['Decks ('+d.decks.length+') '+decks,d.weapons.length+' weapons',
  d.equipments.length+' equipment',d.innocents.length+' innocents',d.cleared_stages+' stages cleared',
  d.memories+' memories'].join(' · ');
 $('battleSummary').textContent='Active battle '+(b?'#'+b.id+' · Stage '+b.m_stage_id+' · Deck '+b.t_deck_no:'— none');
}
async function refresh(init=false){
 const s=await api('status'),g=s.config.gacha;
 $('balance').textContent=[g.mode,...s.stones.map(r=>(r.stone_type?'Paid ':'Free ')+r.num.toLocaleString()),s.hl.toLocaleString()+' HL',s.counts.characters+' owned',s.counts.history+' draws'].join('   ·   ');
 if(init){
 $('mode').value=g.mode;$('source').value=g.rates.source;$('boost').value=g.rates.pickup_boost;$('pity').value=g.pity.mode;
 pityKeys.forEach(k=>$(k).value=g.pity[k]);[2,3,4].forEach(k=>$('star_'+k).value=g.rates.override_lot_weights[k]??[800,170,30][k-2])
 }
 await refreshDecks();
 const r=await api('roster?limit=60&offset='+offset);
 $('roster').innerHTML=cards(r.roster)||'No characters yet.';$('prev').disabled=!offset;$('next').disabled=offset+60>=r.total;
 $('page').textContent=r.total?(offset+1)+'-'+Math.min(offset+60,r.total)+' of '+r.total:'';
 $('history').innerHTML=(await api('history')).history.map(h=>`<p><small>${esc(h.drawn_at)} · ${esc(h.source)}</small> <b>★${h.rarity}</b> ${esc(h.name)} · ${esc(h.banner_name)}</p>`).join('')||'No draws yet.'
}
const values=keys=>Object.fromEntries(keys.filter(k=>$(k).value!=='').map(k=>[k,+$(k).value]));
$('gearGrant').onsubmit=action(async()=>{
 const ids=values(['m_weapon_id','m_equipment_id','m_innocent_id','m_memory_id']);
 if(!Object.keys(ids).length)throw Error('Enter at least one ID.');
 await api('grant',ids);$('gearGrant').reset();await refreshDecks();$('notice').textContent='Grant saved.'
});
$('unlock').onclick=action(async()=>{
 if(!confirm('Mark all story stages cleared and memory stories read?'))return;
 const r=await api('unlock_stories',{});await refreshDecks();
 $('notice').textContent='Unlocked '+r.stages+' stages and '+r.memory_stories+' memory stories.'
});
$('stageSearch').onsubmit=action(async()=>{
 const r=await api('stages?q='+encodeURIComponent($('stageQuery').value));
 $('stageCount').textContent='Showing '+r.stages.length+' of '+r.total;
 $('stageResults').innerHTML=r.stages.map(s=>`<article><b>#${esc(s.id)}</b> ${esc(s.name)}</article>`).join('')
});
$('rules').onsubmit=action(async()=>{
 const u=$('mode').value==='unlimited';
 await api('config',{gacha:{mode:$('mode').value,price_multiplier:u?0:1,ignore_open_close:u,ignore_limits:u,ignore_series_limits:u,all_gachas_available:u,
 rates:{source:$('source').value,pickup_boost:+$('boost').value,override_lot_weights:Object.fromEntries([2,3,4].map(k=>[k,+$('star_'+k).value]))},
 pity:{mode:$('pity').value,...values(pityKeys)}}});await refresh(true);$('notice').textContent='Rules saved.'
});
$('grant').onsubmit=action(async()=>{await api('grant',values(resources));offset=0;await refresh();$('notice').textContent='Grant saved.'});
for(const [id,num] of [['one',1],['ten',10]])$(id).onclick=action(async()=>{
 const r=await api('summon',{num,m_gacha_id:+$('banner').value,item_id:+$('ticket').value});
 $('results').innerHTML=cards(r.gacha_result);offset=0;await refresh()
});
$('prev').onclick=action(()=>{offset=Math.max(0,offset-60);return refresh()});
$('next').onclick=action(()=>{offset+=60;return refresh()});
$('refresh').onclick=action(()=>refresh(true));
$('reset').onclick=action(async()=>{if(confirm('Delete your roster, resources and draw history?')){await api('reset',{});offset=0;$('results').replaceChildren();await refresh(true)}});
$('search').oninput=filter;$('banner').onchange=select;
action(async()=>{banners=(await api('banners?limit=5000')).banners;filter();await refresh(true)})();
</script></html>"""


