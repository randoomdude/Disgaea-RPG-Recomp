'use strict';
(() => {
/* ================= helpers ================= */
const $ = (s, r = document) => r.querySelector(s);
const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ESC[c]);
const fmt = (n) => (Number(n) || 0).toLocaleString();
const num = (v, d = 0) => { const n = Number(v); return Number.isFinite(n) ? n : d; };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };

/* h(): DOM builder. Text is always added through text nodes (XSS safe). */
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k === 'on') for (const [ev, fn] of Object.entries(v)) el.addEventListener(ev, fn);
    else if (k === 'style') for (const [sk, sv] of Object.entries(v)) el.style.setProperty(sk, sv);
    else if (k === 'value' || k === 'checked' || k === 'disabled' || k === 'selected') el[k] = v;
    else el.setAttribute(k, v === true ? '' : String(v));
  }
  const add = (k) => {
    if (k == null || k === false) return;
    if (Array.isArray(k)) k.forEach(add);
    else el.appendChild(k instanceof Node ? k : document.createTextNode(String(k)));
  };
  kids.forEach(add);
  return el;
}
const clear = (el) => { el.replaceChildren(); return el; };

/* Images: only same-origin /assets/<kind>/<numeric id>.png are ever used. */
const KINDS = { illust: 'chara/illust', face: 'chara/face', command: 'chara/command', gacha: 'gacha', bg: 'bg', equipment: 'equipment', item: 'item' };
const PH = 'data:image/svg+xml,' + encodeURIComponent(
  '<svg xmlns="' + 'http' + '://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" fill="#1b1d33"/>' +
  '<path d="M32 12l20 20-20 20-20-20z" fill="none" stroke="#9b7bff" stroke-width="2"/><circle cx="32" cy="32" r="4" fill="#ff5b7a"/></svg>');
function assetPath(kind, id) {
  const sid = String(id == null ? '' : id);
  if (!KINDS[kind] || !/^\d{1,12}$/.test(sid)) return null;
  return '/assets/' + KINDS[kind] + '/' + sid + '.png';
}
function img(kind, id, cls = '', alt = '', fallbackId) {
  const el = document.createElement('img');
  el.className = 'pic ' + cls;
  el.alt = alt;
  el.loading = 'lazy';
  el.draggable = false;
  let tried = false;
  el.addEventListener('error', () => {
    if (!tried && fallbackId != null) {
      tried = true;
      const fp = assetPath(kind, fallbackId);
      if (fp) { el.src = fp; return; }
    }
    el.classList.add('fallback');
    el.src = PH;
  });
  el.src = assetPath(kind, id) || PH;
  if (el.src === PH) el.classList.add('fallback');
  return el;
}
const bgUrl = (id) => assetPath('bg', id) || assetPath('bg', 1002);

/* ================= state & network ================= */
const S = {
  boot: null, status: {}, record: {}, chars: [], cmds: [], stones: [], items: [], profile: {}, cfg: null,
  tab: 'home', tok: 0, cleanup: null, netDown: false,
  weapons: [], equips: [], decks: [],
  presentsCount: 0, innocents: [], townSubtab: 'presents', customizeCache: null,
};
let pending = 0, rid = 0;
const busy = (d) => { pending = Math.max(0, pending + d); $('#loadbar').classList.toggle('on', pending > 0); };
const errMsg = (e) => {
  if (e == null) return 'Unknown error';
  if (typeof e === 'string') return e;
  if (e.message) return String(e.message) + (e.code != null ? ' (' + e.code + ')' : '');
  try { return JSON.stringify(e).slice(0, 240); } catch (_) { return 'Unknown error'; }
};
function setNet(down, msg) {
  S.netDown = down;
  const b = $('#error-banner');
  clear(b);
  b.hidden = !down;
  if (down) b.append(h('span', { text: 'Connection problem: ' + msg }), h('button', { class: 'btn small', text: 'Dismiss', on: { click: () => { b.hidden = true; } } }));
}
async function netFetch(url, opts) {
  busy(1);
  try {
    const r = await fetch(url, opts);
    let j = null;
    try { j = await r.json(); } catch (_) { /* non-json */ }
    if (S.netDown) setNet(false);
    if (r.status === 409) throw Object.assign(new Error(errMsg(j?.error || 'Session conflict')), { status: 409 });
    if (!r.ok && !(j && (j.error || j.api_error))) throw new Error('HTTP ' + r.status);
    return j;
  } catch (e) {
    if (e instanceof TypeError) setNet(true, 'server unreachable');
    throw e;
  } finally { busy(-1); }
}
async function rpc(method, params = {}) {
  const j = await netFetch('/api/v1', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ jsonrpc: '2.0', id: ++rid, method, params }) });
  if (!j) throw new Error('Empty response from ' + method);
  if (j.error || j.api_error) throw Object.assign(new Error(errMsg(j.error || j.api_error)), {
    status: num(j.api_error?.status ?? j.api_error?.code ?? j.error?.code),
  });
  return j.result;
}
async function getJSON(url) {
  const j = await netFetch(url);
  if (j && j.error) throw new Error(errMsg(j.error));
  return j;
}
async function adminPost(path, body) {
  const j = await netFetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
  if (j && j.error) throw new Error(errMsg(j.error));
  return j;
}
const qs = (o) => Object.entries(o).map(([k, v]) => encodeURIComponent(k) + '=' + encodeURIComponent(v)).join('&');

/* toast / guard */
function toast(msg, kind = '') {
  const t = h('div', { class: 'toast ' + kind, text: msg });
  $('#toasts').append(t);
  setTimeout(() => t.remove(), kind === 'err' ? 7000 : 3500);
}
const fail = (e) => toast(errMsg(e), 'err');
function guard(fn, btn) {
  return async (...a) => {
    if (btn) btn.disabled = true;
    try { return await fn(...a); } catch (e) { fail(e); } finally { if (btn) btn.disabled = false; }
  };
}
function actBtn(label, cls, fn) {
  const b = h('button', { class: 'btn ' + cls, text: label });
  b.addEventListener('click', async () => {
    b.disabled = true;
    try { await fn(b); } catch (e) { fail(e); } finally { b.disabled = false; }
  });
  return b;
}

/* modal */
const modalStack = [];
function openModal({ title, body, buttons = [], wide = false, onClose }) {
  const bg = h('div', { class: 'modal-bg' });
  const close = (v) => {
    const i = modalStack.indexOf(api); if (i >= 0) modalStack.splice(i, 1);
    bg.remove(); if (onClose) onClose(v);
  };
  const foot = h('footer');
  const api = { close, el: bg };
  buttons.forEach((b) => foot.append(h('button', {
    class: 'btn ' + (b.cls || ''), text: b.label,
    on: { click: async () => { if (b.action) { let keep; try { keep = await b.action(api); } catch (e) { fail(e); keep = false; } if (keep === false) return; } close(b.value); } },
  })));
  bg.append(h('div', { class: 'modal' + (wide ? ' wide' : ''), role: 'dialog', 'aria-modal': 'true' }, h('header', { text: title }), h('div', { class: 'mbody' }, body), foot));
  bg.addEventListener('mousedown', (e) => { if (e.target === bg) close(null); });
  $('#modal-root').append(bg);
  modalStack.push(api);
  const f = bg.querySelector('input,select,button'); if (f) f.focus();
  return api;
}
document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && modalStack.length) modalStack[modalStack.length - 1].close(null); });
const confirmModal = (title, msg, okLabel = 'Confirm', danger = false) => new Promise((res) => openModal({
  title, body: h('p', { text: msg }), onClose: (v) => res(v === true),
  buttons: [{ label: 'Cancel', value: false }, { label: okLabel, cls: danger ? 'danger' : 'primary', value: true }],
}));
const promptModal = (title, label, initial = '') => new Promise((res) => {
  const inp = h('input', { type: 'text', value: initial, maxlength: '40' });
  openModal({
    title, body: [h('label', { text: label }), inp], onClose: (v) => res(v === 'ok' ? inp.value : null),
    buttons: [{ label: 'Cancel', value: 'no' }, { label: 'OK', cls: 'primary', value: 'ok' }],
  });
  inp.addEventListener('keydown', (e) => { if (e.key === 'Enter') { const b = [...document.querySelectorAll('.modal footer .btn.primary')].pop(); if (b) b.click(); } });
});

/* ================= master/lookup helpers ================= */
const B = () => S.boot || {};
const cm = (id) => (B().characters || {})[id] || null;
const charName = (id) => { const c = cm(id); return c ? c.name : 'Character #' + id; };
const nameOf = (tbl, id) => { const r = (B()[tbl] || {})[id]; return r ? r.name : '#' + id; };
const nameFromEntry = (e) => {
  if (e == null) return '?';
  if (typeof e !== 'object') return '#' + e;
  const cnt = e.num != null ? ' ×' + e.num : '';
  if (e.m_character_id) return charName(e.m_character_id) + cnt;
  if (e.m_weapon_id) return nameOf('weapons', e.m_weapon_id) + cnt;
  if (e.m_equipment_id) return nameOf('equipments', e.m_equipment_id) + cnt;
  if (e.m_item_id || e.item_id) return nameOf('items', e.m_item_id || e.item_id) + cnt;
  if (e.m_command_id || e.command_id) return nameOf('commands', e.m_command_id || e.command_id);
  if (e.type != null && e.id != null) {
    const t = num(e.type);
    if (t === 1) return nameOf('items', e.id) + cnt;
    if (t === 2) return charName(e.id) + cnt;
    if (t === 3) return nameOf('weapons', e.id) + cnt;
    if (t === 4) return nameOf('equipments', e.id) + cnt;
    if (t === 8) return nameOf('innocents', e.id) + cnt;
    return '#' + e.id + cnt;
  }
  return JSON.stringify(e).slice(0, 60);
};
const stoneNum = (t) => { const r = S.stones.find((x) => num(x.stone_type) === t); return r ? num(r.num) : 0; };
const hlNum = () => { const r = S.items.find((x) => num(x.m_item_id != null ? x.m_item_id : x.item_id) === 101); return r ? num(r.num) : 0; };
const playerName = () => (S.profile && S.profile.name) || 'Player';
const ownedIds = () => new Set(S.chars.map((c) => num(c.m_character_id)));
const isFav = (c) => num(S.status.favorite_char_id) === num(c.id);
const rarityOf = (c) => num(c.rarity, (cm(c.m_character_id) || {}).base_rare || 1);

async function loadPlayer() {
  const r = await rpc('player/index');
  S.status = r.after_t_status || {};
  S.record = r.after_t_record || {};
  S.chars = r.after_t_characters || [];
  S.cmds = r.after_t_character_commands || [];
  S.stones = r.after_stone_sum || [];
  S.items = r.after_t_items || [];
  S.presentsCount = num(r.after_present_count);
  renderHud();
  return r;
}
async function loadProfile() {
  const r = await rpc('player/profile');
  S.profile = (Array.isArray(r) ? r[0] : r) || {};
}
async function loadCfg() {
  try {
    const j = await getJSON('/admin/status');
    const c = j && j.config;
    if (c && (c.gacha || c.battle)) { S.cfg = c; return c; }
  } catch (_) { /* optional endpoint */ }
  return S.cfg;
}
async function loadGear() {
  const [w, e, d, inn] = await Promise.all([
    rpc('player/weapons'), rpc('player/equipments'), rpc('player/decks'), rpc('player/innocents'),
  ]);
  S.weapons = Array.isArray(w) ? w : [];
  S.equips = Array.isArray(e) ? e : [];
  S.decks = Array.isArray(d) ? d : [];
  S.innocents = Array.isArray(inn) ? inn : [];
}

const silent = () => {};
const silentAudio = {
  init: silent, unlock: silent, playBgm: silent, stopBgm: silent, playSe: silent, playVoice: silent,
  setVolume: silent, setMuted: silent, setPitchWithSpeed: silent, setSpeed: silent, onEvent: silent,
  state: () => ({ unlocked: false, volumes: { master: 100, bgm: 60, se: 80, voice: 80 }, muted: {}, pitchWithSpeed: false, speed: 1 }),
};
let AUDIO = window.AudioEngine || silentAudio;
let audioInitialized = false;
function initAudio() {
  if (audioInitialized) return;
  audioInitialized = true;
  try { AUDIO.init({ base: '/assets/audio', onStateChange: renderHud }); }
  catch (_) { AUDIO = silentAudio; }
}
function soundChip() {
  const st = AUDIO.state();
  const label = !st.unlocked ? 'Enable Sound' : st.muted.master ? 'Unmute sound' : 'Mute sound';
  return h('button', { class: 'btn small hud-sound', disabled: AUDIO === silentAudio,
    text: !st.unlocked ? '🔇 Enable Sound' : st.muted.master ? '🔇' : '🔊',
    title: label, 'aria-label': label, on: { click: guard(async () => {
      if (!st.unlocked) await AUDIO.unlock();
      else AUDIO.setMuted('master', !st.muted.master);
      renderHud();
    }) } });
}

/* ================= HUD / nav ================= */
const TABS = [['home', 'Home'], ['summon', 'Summon'], ['roster', 'Roster & Party'], ['town', 'Town'], ['story', 'Story'], ['battle', 'Battle'], ['settings', 'Settings']];
let townUi = null;
function openTown(subtab) {
  S.townSubtab = subtab || 'presents';
  if (S.tab === 'town' && townUi && townUi.setSubtab) {
    townUi.setSubtab(S.townSubtab);
    return;
  }
  show('town');
}
function presentsChip() {
  const count = num(S.presentsCount);
  return h('button', {
    type: 'button',
    class: 'btn small hud-presents' + (count > 0 ? ' has-presents' : ''),
    text: '🎁 ' + fmt(count),
    title: 'Presents (' + fmt(count) + ' waiting)',
    'aria-label': 'Open Presents (' + fmt(count) + ')',
    on: { click: () => openTown('presents') },
  });
}
function renderHud() {
  const master = $('#audio-mute-master');
  if (master) master.checked = AUDIO.state().muted.master;
  const box = clear($('#hud-cells'));
  const st = S.status || {};
  const mode = S.cfg && S.cfg.gacha && S.cfg.gacha.mode ? String(S.cfg.gacha.mode).toUpperCase() : 'SANDBOX';
  const assets = !!(S.boot && S.boot.assets_available);
  const cell = (label, val, cls = '') => h('div', { class: 'cell ' + cls }, h('small', { text: label }), h('b', {}, val));
  box.append(
    cell('Rank', num(st.rank, 1)), cell('Player', playerName()),
    cell('AP', num(st.act) + (st.act_max ? ' / ' + num(st.act_max) : '')),
    cell('Free Quartz', fmt(stoneNum(0)), 'purple'), cell('Paid Quartz', fmt(stoneNum(1)), 'pink'),
    cell('HL', fmt(hlNum()), 'gold'),
    cell('Mode', h('span', { class: 'badge gold', text: mode })),
    presentsChip(),
    soundChip(),
    cell('Assets', [h('span', { class: 'dot ' + (assets ? 'ok' : 'bad') }), assets ? 'Ready' : 'SVG fallback']),
  );
}
function renderNav() {
  const nav = clear($('#nav'));
  TABS.forEach(([id, label]) => nav.append(h('button', { class: S.tab === id ? 'active' : '', text: label, on: { click: () => show(id) } })));
}
function show(tab) {
  if (S.tok && tab !== S.tab) AUDIO.playSe('se_tab');
  if (S.cleanup) { try { S.cleanup(); } catch (_) { /* ignore */ } S.cleanup = null; }
  S.tab = tab; const tok = ++S.tok;
  renderNav();
  const v = clear($('#view'));
  v.append(h('div', { class: 'spinner' }));
  const fn = SCREENS[tab];
  Promise.resolve().then(() => fn(v, tok)).catch((e) => {
    if (tok !== S.tok) return;
    clear(v).append(h('div', { class: 'empty' }, h('p', { text: 'Could not load this screen: ' + errMsg(e) }), h('button', { class: 'btn', text: 'Retry', on: { click: () => show(tab) } })));
  });
}
const alive = (tok) => tok === S.tok;
const empty = (msg) => h('div', { class: 'empty', text: msg });
const spinner = () => h('div', { class: 'spinner' });

/* ================= HOME ================= */
async function homeScreen(v, tok) {
  await loadPlayer(); await loadProfile(); renderHud();
  if (!alive(tok)) return;
  let bgId = 1002;
  let bgmName = 'bgm_home_custom';
  const wantBg = num(S.profile.home_bg_image_id);
  const wantBgm = num(S.profile.home_bg_music_id);
  if (wantBg > 0 || wantBgm > 0) {
    try {
      if (!S.customizeCache) S.customizeCache = await getJSON('/client/api/town/customize');
    } catch (_) { /* fall back cleanly to defaults */ }
    if (!alive(tok)) return;
    const cache = S.customizeCache || {};
    if (wantBg > 0 && Array.isArray(cache.backgrounds)) {
      const hit = cache.backgrounds.find((b) => num(b.id) === wantBg);
      if (hit && hit.unlocked && hit.file_name) bgId = hit.file_name;
    }
    if (wantBgm > 0 && Array.isArray(cache.bgms)) {
      const hit = cache.bgms.find((m) => num(m.id) === wantBgm);
      if (hit && hit.unlocked && hit.file_name) bgmName = hit.file_name;
    }
  }
  AUDIO.playBgm(bgmName, { fallback: bgmName === 'bgm_home_custom' ? 'bgm_memorial' : 'bgm_home_custom' });
  let hist = [];
  try { const j = await getJSON('/admin/history?limit=12'); hist = (j && j.history) || []; } catch (_) { /* optional */ }
  if (!alive(tok)) return;
  const favId = num(S.status.favorite_m_char_id) || (S.chars[0] ? num(S.chars[0].m_character_id) : 1) || 1;
  const homeBg = bgUrl(bgId);
  const hero = h('div', { class: 'hero', style: { 'background-image': 'url(' + homeBg + ')' } });
  const nameIn = h('input', { type: 'text', value: playerName(), maxlength: '24', 'aria-label': 'Player name' });
  const saveName = actBtn('Rename', 'small', async () => {
    const n = nameIn.value.trim(); if (!n) return toast('Name cannot be empty', 'err');
    await rpc('player/update_name', { name: n }); await loadProfile(); renderHud(); toast('Name updated', 'ok');
  });
  const feed = h('div', { class: 'feed' });
  if (!hist.length) feed.append(h('span', { class: 'dim', text: 'No summons yet — try one!' }));
  hist.forEach((it) => {
    const cid = num(it.m_character_id) || (num(it.item_type) === 2 ? num(it.item_id) : 0);
    const nm = cid ? charName(cid) : (it.name || (it.item_id ? nameOf('items', it.item_id) : 'Pull'));
    feed.append(h('div', { class: 'pill', title: nm }, cid ? img('face', cid, '', nm) : null, h('span', { text: (it.rarity ? '★' + it.rarity + ' ' : '') + nm })));
  });
  const stat = (l, val) => h('div', { class: 'stat' }, h('small', { text: l }), h('b', { text: val }));
  hero.append(
    img('illust', favId, 'art', 'Favorite character', 1),
    h('div', { class: 'content' },
      h('h1', { text: 'Welcome, ' + playerName() }),
      h('div', { class: 'row' }, nameIn, saveName),
      h('div', { class: 'stats' }, stat('Rank', num(S.status.rank, 1)), stat('AP', num(S.status.act) + '/' + num(S.status.act_max)),
        stat('Free Quartz', fmt(stoneNum(0))), stat('Paid Quartz', fmt(stoneNum(1))), stat('HL', fmt(hlNum())), stat('Units', S.chars.length)),
      h('div', { class: 'row' },
        h('button', { class: 'btn primary', text: 'Summon', on: { click: () => show('summon') } }),
        h('button', { class: 'btn', text: 'Roster', on: { click: () => show('roster') } }),
        h('button', { class: 'btn', text: 'Town', on: { click: () => openTown('presents') } }),
        h('button', { class: 'btn', text: 'Story', on: { click: () => show('story') } }),
        h('button', { class: 'btn danger', text: 'Battle', on: { click: () => show('battle') } })),
      h('div', {}, h('h3', { text: 'Recent pulls' }), feed)));
  // swap in home backdrop; fall back to default 1002 or silently to the gradient if missing
  const defaultBg = bgUrl(1002);
  const probe = new Image();
  probe.onerror = () => {
    if (homeBg !== defaultBg) {
      const fb = new Image();
      fb.onerror = () => { hero.style.removeProperty('background-image'); };
      fb.onload = () => { hero.style.setProperty('background-image', 'url(' + defaultBg + ')'); };
      fb.src = defaultBg;
    } else {
      hero.style.removeProperty('background-image');
    }
  };
  probe.src = homeBg;
  clear(v).append(hero);
}

/* ================= SUMMON ================= */
const SM = { q: '', has_art: false, sel: false, offset: 0, limit: 24, total: 0, picked: {} };
function ratePills(b) {
  const lots = b.lots || []; const sum = lots.reduce((a, l) => a + num(l.rate), 0) || 1;
  const by = {};
  lots.forEach((l) => { by[l.rarity] = (by[l.rarity] || 0) + num(l.rate) / sum * 100; });
  const keys = Object.keys(by).sort((a, c) => c - a);
  if (!keys.length) return h('span', { class: 'dim', text: 'No rate data' });
  return h('div', { class: 'rates' }, keys.map((k) => h('span', { class: 'rate r' + k, text: '★' + k + ' ' + (Math.round(by[k] * 10) / 10) + '%' })));
}
async function openPickup(b) {
  const max = num(b.selectable_count); const chosen = new Set(SM.picked[b.id] || []);
  const grid = h('div', { class: 'pickgrid' });
  const count = h('span', { class: 'dim' });
  const upd = () => { count.textContent = chosen.size + ' / ' + max + ' selected'; };
  (b.selection_chars || []).forEach((c) => {
    const el = h('div', { class: 'pick' + (chosen.has(c.id) ? ' sel' : ''), tabindex: '0', title: c.name },
      img('face', c.m_character_id, '', c.name), h('div', { text: '★' + c.rarity + ' ' + c.name }));
    const tgl = () => {
      if (chosen.has(c.id)) chosen.delete(c.id); else { if (chosen.size >= max) return toast('Maximum ' + max + ' picks', 'err'); chosen.add(c.id); }
      el.classList.toggle('sel', chosen.has(c.id)); upd();
    };
    el.addEventListener('click', tgl); el.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); tgl(); } });
    grid.append(el);
  });
  upd();
  openModal({
    title: 'Pick-Up: ' + b.name, wide: true,
    body: [h('p', { class: 'dim', text: 'Choose up to ' + max + ' featured characters.' }), grid, count],
    buttons: [{ label: 'Cancel' }, {
      label: 'Confirm', cls: 'primary', action: async () => {
        await rpc('gacha/select_item', { m_gacha_id: b.id, m_gacha_selection_character_ids: [...chosen] });
        SM.picked[b.id] = [...chosen]; toast('Pick-up saved', 'ok'); loadBannerList();
      },
    }],
  });
}
async function doSummon(b, n, itemId = 0) {
  const owned = ownedIds();
  const params = { m_gacha_id: b.id, num: n };
  if (num(itemId) > 0) params.item_id = num(itemId);
  const r = await rpc('gacha/do', params);
  await loadPlayer();
  showReveal(r.gacha_result || [], owned, b, n);
}
function bannerCard(b) {
  const nums = (b.gacha_nums && b.gacha_nums.length) ? b.gacha_nums : [1, 10];
  const prices = Array.isArray(b.prices) ? b.prices.join(' / ') : (b.prices != null ? String(b.prices) : '');
  const ticketIn = num(b.price_type) === 4
    ? h('input', { type: 'number', min: '0', placeholder: 'Ticket item ID', 'aria-label': 'Ticket item ID', style: { width: '130px' } })
    : null;
  const btns = nums.map((n) => actBtn(n === 0 ? 'Summon ×1' : 'Summon ×' + n, n >= 10 ? 'gold' : 'primary', () => doSummon(b, n, ticketIn ? num(ticketIn.value) : 0)));
  const chips = h('div', { class: 'chips' },
    h('span', { class: 'chip', text: 'ID ' + b.id }), prices ? h('span', { class: 'chip gold', text: 'Cost ' + prices }) : null,
    b.limit_num ? h('span', { class: 'chip', text: 'Limit ' + b.limit_num }) : null,
    b.has_fixed_slot ? h('span', { class: 'chip', text: 'Fixed slot' }) : null);
  const pick = num(b.selectable_count) > 0 ? h('button', { class: 'btn small', text: 'Pick-Up (' + (SM.picked[b.id] || []).length + '/' + b.selectable_count + ')', on: { click: () => openPickup(b) } }) : null;
  return h('div', { class: 'card banner' }, img('gacha', b.id, 'art', b.name),
    h('div', { class: 'info' }, h('h3', { text: b.name || ('Banner ' + b.id) }), ratePills(b), chips, h('div', { class: 'row' }, ticketIn, btns, pick)));
}
async function loadBannerList() {
  const box = $('#banner-list'); const pg = $('#banner-pager'); if (!box) return;
  clear(box).append(spinner());
  const tok = S.tok;
  try {
    const j = await getJSON('/client/api/banners?' + qs({ q: SM.q, limit: SM.limit, offset: SM.offset, has_art: SM.has_art ? 1 : 0, selectable_only: SM.sel ? 1 : 0 }));
    if (!alive(tok) || !$('#banner-list')) return;
    SM.total = num(j.total); clear(box);
    const list = j.banners || [];
    if (!list.length) box.append(empty('No banners match your filters.'));
    list.forEach((b) => box.append(bannerCard(b)));
    clear(pg).append(
      h('button', { class: 'btn', text: '‹ Prev', disabled: SM.offset <= 0, on: { click: () => { SM.offset = Math.max(0, SM.offset - SM.limit); loadBannerList(); } } }),
      h('span', { class: 'dim', text: (SM.total ? SM.offset + 1 : 0) + '–' + Math.min(SM.total, SM.offset + SM.limit) + ' of ' + fmt(SM.total) }),
      h('button', { class: 'btn', text: 'Next ›', disabled: SM.offset + SM.limit >= SM.total, on: { click: () => { SM.offset += SM.limit; loadBannerList(); } } }));
  } catch (e) { if ($('#banner-list')) clear(box).append(empty('Failed to load banners: ' + errMsg(e))); }
}
async function summonScreen(v, tok) {
  AUDIO.playBgm('bgm_gacha');
  await loadPlayer();
  try {
    const gs = await rpc('gacha/sums');
    (gs && Array.isArray(gs.gacha_sums) ? gs.gacha_sums : []).forEach((row) => {
      const ids = row && row.m_gacha_selection_character_ids;
      if (Array.isArray(ids) && ids.length) SM.picked[num(row.m_gacha_id)] = ids.slice();
    });
  } catch (_) { /* optional hydration */ }
  if (!alive(tok)) return;
  const search = h('input', { type: 'search', placeholder: 'Search banners by name or ID…', value: SM.q });
  search.addEventListener('input', debounce(() => { SM.q = search.value.trim(); SM.offset = 0; loadBannerList(); }, 300));
  const chk = (label, key) => { const c = h('input', { type: 'checkbox', checked: SM[key] }); c.addEventListener('change', () => { SM[key] = c.checked; SM.offset = 0; loadBannerList(); }); return h('label', { class: 'chk' }, c, label); };
  clear(v).append(h('h2', { text: 'Summon' }),
    h('div', { class: 'toolbar' }, search, chk('Has artwork', 'has_art'), chk('Pick-up only', 'sel')),
    h('div', { id: 'banner-list', class: 'grid banners' }), h('div', { id: 'banner-pager', class: 'pager' }));
  loadBannerList();
}

/* Reveal overlay */
function showReveal(results, owned, b, n) {
  const root = clear($('#reveal-root'));
  const seen = new Set(owned); let newCount = 0; const tally = {};
  const cards = h('div', { class: 'cards' });
  const flippers = [];
  results.forEach((r) => {
    const isChar = r.item_type == null || num(r.item_type) === 2;
    const id = num(r.item_id != null ? r.item_id : r.m_character_id);
    const rar = num(r.rarity, isChar ? (cm(id) || {}).base_rare : 1) || 1;
    tally[rar] = (tally[rar] || 0) + 1;
    let isNew = false;
    if (isChar && !seen.has(id)) { isNew = true; seen.add(id); newCount++; }
    const nm = isChar ? charName(id) : nameOf('items', id);
    const front = h('div', { class: 'face front', text: '?' });
    const art = isChar ? img('illust', id, '', nm, id) : img('item', (B().items || {})[id] ? B().items[id].icon_no : id, '', nm);
    if (isChar) { art.addEventListener('error', () => { /* illust missing → try face */ const fp = assetPath('face', id); if (fp && art.dataset.f !== '1') { art.dataset.f = '1'; art.src = fp; } }); }
    const back = h('div', { class: 'face back' }, isNew ? h('span', { class: 'newb', text: 'NEW' }) : null, art,
      h('div', { class: 'cap' }, h('div', { class: 'stars', text: '★'.repeat(Math.min(rar, 6)) }), h('div', { text: nm })));
    const fl = h('div', { class: 'flipper r' + rar, tabindex: '0', role: 'button', 'aria-label': 'Reveal card' }, front, back);
    const flip = () => fl.classList.add('flipped');
    fl.addEventListener('click', flip); fl.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); flip(); } });
    flippers.push(fl); cards.append(fl);
  });
  const close = () => clear(root);
  const sum = Object.keys(tally).sort((a, c) => c - a).map((k) => '★' + k + ' ×' + tally[k]).join('   ');
  const overlay = h('div', { class: 'reveal' },
    h('h2', { class: 'gold', text: b.name || 'Summon' }),
    results.length ? cards : empty('No results returned.'),
    h('div', { class: 'summary' },
      h('div', {}, h('b', { text: sum || '—' }), newCount ? h('span', { class: 'badge red', text: newCount + ' NEW', style: { 'margin-left': '10px' } }) : null),
      h('div', { class: 'row' },
        h('button', { class: 'btn', text: 'Flip All', on: { click: () => flippers.forEach((f, i) => setTimeout(() => f.classList.add('flipped'), i * 90)) } }),
        actBtn('Summon Again', 'gold', async () => { close(); await doSummon(b, n); }),
        h('button', { class: 'btn primary', text: 'Close', on: { click: close } }))));
  root.append(overlay);
}

/* ================= ROSTER ================= */
const RO = { q: '', rar: 0, sort: 'rarity', sel: null, deckNo: 1, draft: null, progTab: 'train' };
const PROG_TAB_KEYS = { Train: 'train', 'NE & Awaken': 'retrofit', 'Mana & WM': 'mana', Skills: 'skills' };
let progUi = null;
let progCharId = null;
let progContainer = null;
function destroyProgUi() {
  const ui = progUi;
  progUi = null;
  progCharId = null;
  progContainer = null;
  if (ui) { try { ui.destroy(); } catch (_) { /* ignore */ } }
}
const selChar = () => S.chars.find((c) => c.id === RO.sel) || null;
function sortedChars() {
  const q = RO.q.toLowerCase();
  let l = S.chars.filter((c) => (!RO.rar || rarityOf(c) === RO.rar) &&
    (!q || charName(c.m_character_id).toLowerCase().includes(q) || String(c.nickname || '').toLowerCase().includes(q) || String(c.m_character_id) === q));
  const k = { rarity: (c) => rarityOf(c) * 1e6 + num(c.lv), level: (c) => num(c.lv), newest: (c) => num(c.id), atk: (c) => num(c.atk) }[RO.sort];
  l = l.slice().sort((a, b) => k(b) - k(a));
  return l;
}
function renderRosterGrid() {
  const box = $('#ro-grid'); if (!box) return; clear(box);
  const l = sortedChars();
  if (!l.length) return box.append(empty(S.chars.length ? 'No characters match your filters.' : 'You own no characters yet — visit Summon!'));
  l.forEach((c) => {
    const r = rarityOf(c);
    const b = h('button', { class: 'faceicon r' + r + (c.id === RO.sel ? ' sel' : ''), title: charName(c.m_character_id), on: { click: () => { RO.sel = c.id; renderRosterGrid(); renderInspector(); } } },
      img('face', c.m_character_id, '', charName(c.m_character_id)), h('span', { class: 'rr', text: '★' + r }),
      h('span', { class: 'lv', text: 'Lv' + num(c.lv) }),
      h('span', { class: 'fl', text: (num(c.lock_flg) ? '🔒' : '') + (isFav(c) ? '❤' : '') }));
    box.append(b);
  });
}
const afterChar = async () => { await loadPlayer(); renderRosterGrid(); renderInspector(); renderDeck(); };
function gearFor(c) {
  const w = S.weapons.filter((x) => num(x.set_chara_id) === c.id);
  const e = [1, 2, 3].map((slot) => S.equips.find((x) => num(x.set_chara_id) === c.id && num(x.set_no) === slot) || null);
  return { w: w[0] || null, e };
}
function gearSelect(list, current, mkey, tbl) {
  const sel = h('select', {}, h('option', { value: '0', text: '— empty —' }));
  list.forEach((x) => sel.append(h('option', { value: String(x.id), text: nameOf(tbl, x[mkey]) + '  Lv' + num(x.lv) + '  #' + x.id, selected: current && current.id === x.id })));
  const icon = h('div', {});
  const setIcon = () => {
    const it = list.find((x) => String(x.id) === sel.value); const m = it ? (B()[tbl] || {})[it[mkey]] : null;
    clear(icon).append(img('equipment', m ? m.icon_no : 0, '', m ? m.name : 'empty'));
  };
  sel.addEventListener('change', setIcon); setIcon();
  return { sel, row: h('div', { class: 'gear' }, icon, sel) };
}
function renderInspector({ preserveProg = false } = {}) {
  const box = $('#ro-insp'); if (!box) return;
  const c = selChar();
  if (!c) {
    destroyProgUi();
    clear(box).append(empty('Select a character to inspect.'));
    return;
  }
  const m = cm(c.m_character_id) || {};
  const locked = !!num(c.lock_flg), fav = isFav(c);
  const stats = h('div', { class: 'statgrid' }, [['HP', 'hp'], ['ATK', 'atk'], ['DEF', 'def'], ['INT', 'inte'], ['RES', 'res'], ['SPD', 'spd']].map(([l, k]) => h('div', {}, l, h('b', { text: fmt(c[k]) }))));
  const mine = S.cmds.filter((x) => num(x.t_character_id) === c.id);
  const skills = h('div', { class: 'skills' });
  if (!mine.length) skills.append(h('span', { class: 'dim', text: 'No skills learned' }));
  mine.forEach((x) => { const cmd = (B().commands || {})[x.m_command_id]; skills.append(h('span', { class: 'skill', title: cmd ? cmd.description || '' : '' }, img('command', cmd ? cmd.resource_id : 0, '', ''), (cmd ? cmd.name : '#' + x.m_command_id) + ' Lv' + num(x.lv, 1))); });
  const gear = gearFor(c);
  const mine_w = S.weapons.filter((x) => num(x.set_chara_id) === c.id || !num(x.set_chara_id));
  const mine_e = S.equips.filter((x) => num(x.set_chara_id) === c.id || !num(x.set_chara_id));
  const gw = gearSelect(mine_w, gear.w, 'm_weapon_id', 'weapons');
  const ge = [0, 1, 2].map((i) => gearSelect(mine_e, gear.e[i], 'm_equipment_id', 'equipments'));
  const saveGear = actBtn('Save Gear', 'primary', async () => {
    const eq = ge.map((g) => num(g.sel.value)); const ids = eq.filter(Boolean);
    if (new Set(ids).size !== ids.length) return toast('Same armor chosen twice', 'err');
    await rpc('player/change_chara_equipment', { t_character_id: c.id, set_weapon_id_list: [num(gw.sel.value)], set_equipment_id_list: eq });
    await loadGear(); toast('Gear saved', 'ok'); renderInspector({ preserveProg: true });
  });
  const starter = actBtn('Grant Starter Gear', 'small', async () => {
    await adminPost('/admin/grant', { m_weapon_id: 10001 }); await adminPost('/admin/grant', { m_equipment_id: 10001 });
    await loadGear(); toast('Starter gear granted', 'ok'); renderInspector({ preserveProg: true });
  });
  const summary = h('div', { class: 'card col' },
    img('illust', c.m_character_id, 'illust', charName(c.m_character_id), 1),
    h('div', { class: 'row sp' }, h('h3', { text: charName(c.m_character_id) + (c.nickname ? ' “' + c.nickname + '”' : '') }), h('span', { class: 'badge gold', text: '★' + rarityOf(c) + '  Lv ' + num(c.lv) })),
    h('div', { class: 'chips' }, h('span', { class: 'chip', text: m.class_name_1 || 'Class —' }), num(c.rebirth_num) ? h('span', { class: 'chip', text: 'Rebirth ' + c.rebirth_num }) : null, h('span', { class: 'chip', text: 'ID ' + c.m_character_id })),
    stats, h('h4', { text: 'Skills' }), skills,
    h('div', { class: 'row' },
      actBtn(locked ? '🔒 Unlock' : 'Lock', 'small' + (locked ? ' on' : ''), async () => { await rpc('player/update_chara_detail', { t_character_id: c.id, lock_flg: locked ? 0 : 1 }); await afterChar(); }),
      actBtn(fav ? '❤ Unfavorite' : '♡ Favorite', 'small' + (fav ? ' on' : ''), async () => { await rpc('player/update_chara_detail', { t_character_id: c.id, favorite_flg: fav ? 0 : 1 }); await afterChar(); }),
      actBtn('Rename', 'small', async () => { const n = await promptModal('Rename character', 'Nickname', c.nickname || ''); if (n == null) return; await rpc('player/update_chara_detail', { t_character_id: c.id, nickname: n.trim() }); await afterChar(); }),
      (() => { const b = actBtn('Sell', 'small danger', async () => { if (!(await confirmModal('Sell character', 'Sell ' + charName(c.m_character_id) + '? This cannot be undone.', 'Sell', true))) return; await rpc('character/sells', { t_character_ids: [c.id] }); RO.sel = null; toast('Sold', 'ok'); await afterChar(); }); if (locked) { b.disabled = true; b.title = 'Unlock first'; b.dataset.locked = '1'; } return b; })()),
    h('h4', { text: 'Gear' }), h('div', { class: 'col' }, h('label', { class: 'dim', text: 'Weapon' }), gw.row,
      h('label', { class: 'dim', text: 'Armor 1–3' }), ge.map((g) => g.row)),
    h('div', { class: 'row' }, saveGear, starter));

  let summaryBox = $('#ro-summary', box);
  let progCard = $('#ro-prog-card', box);
  let progBox = $('#ro-prog', box);
  if (!summaryBox || !progBox || !progCard) {
    destroyProgUi();
    summaryBox = h('div', { id: 'ro-summary' });
    progBox = h('div', { id: 'ro-prog' });
    progBox.addEventListener('click', (e) => {
      const btn = e.target && e.target.closest ? e.target.closest('.prog-tab') : null;
      if (!btn) return;
      const key = PROG_TAB_KEYS[btn.textContent.trim()];
      if (key) RO.progTab = key;
    });
    progCard = h('div', { id: 'ro-prog-card', class: 'card col' }, h('h4', { text: 'Progression' }), progBox);
    clear(box).append(summaryBox, progCard);
  }
  clear(summaryBox).append(summary);

  const canKeep = preserveProg && progUi && progCharId === c.id && progContainer === progBox && progBox.isConnected;
  if (canKeep) return;
  destroyProgUi();
  if (!window.ProgressionUI || !window.ProgressionUI.mount) {
    clear(progBox).append(h('span', { class: 'dim', text: 'Progression UI module is unavailable.' }));
    return;
  }
  const onProgUpdated = async () => {
    await Promise.all([loadPlayer(), loadGear()]);
    renderRosterGrid();
    renderDeck();
    renderInspector({ preserveProg: true });
  };
  progCharId = c.id;
  progContainer = progBox;
  progUi = window.ProgressionUI.mount(progBox, {
    char: c, chars: S.chars, decks: S.decks, config: S.cfg, boot: S.boot, items: S.items, cmds: S.cmds,
    initialSubtab: RO.progTab || 'train',
    deps: { h, img, getJSON, rpc, toast, confirmModal, onUpdated: onProgUpdated },
  });
}
function loadDraft() {
  const d = S.decks.find((x) => num(x.deck_no) === RO.deckNo);
  RO.draft = { name: d ? d.name || '' : '', slots: [1, 2, 3, 4, 5].map((i) => (d ? num(d['pos' + i]) : 0)), leader: d ? num(d.leader_t_character_id) : 0 };
}
function pickChar(title) {
  return new Promise((res) => {
    const grid = h('div', { class: 'pickgrid' }); const q = h('input', { type: 'search', placeholder: 'Search…' });
    let api;
    const draw = () => {
      clear(grid); const t = q.value.toLowerCase();
      S.chars.slice().sort((a, b) => rarityOf(b) - rarityOf(a) || num(b.lv) - num(a.lv)).filter((c) => !t || charName(c.m_character_id).toLowerCase().includes(t)).slice(0, 300)
        .forEach((c) => grid.append(h('div', { class: 'pick', title: charName(c.m_character_id), on: { click: () => { res(c.id); api.close('picked'); } } }, img('face', c.m_character_id, '', ''), h('div', { text: '★' + rarityOf(c) + ' Lv' + num(c.lv) }))));
      if (!grid.children.length) grid.append(empty('No characters.'));
    };
    q.addEventListener('input', debounce(draw, 150)); draw();
    api = openModal({ title, wide: true, body: [q, grid], onClose: (v) => { if (v !== 'picked') res(null); }, buttons: [{ label: 'Cancel' }] });
  });
}
function renderDeck() {
  const box = $('#ro-deck'); if (!box) return; clear(box);
  const dr = RO.draft; if (!dr) return;
  const sel = h('select', {}, Array.from({ length: 10 }, (_, i) => h('option', { value: String(i + 1), text: 'Deck ' + (i + 1), selected: RO.deckNo === i + 1 })));
  sel.addEventListener('change', () => { RO.deckNo = num(sel.value, 1); loadDraft(); renderDeck(); });
  const nameIn = h('input', { type: 'text', value: dr.name, maxlength: '24', placeholder: 'Deck name' });
  nameIn.addEventListener('input', () => { dr.name = nameIn.value; });
  const slots = h('div', { class: 'slots' });
  dr.slots.forEach((tid, i) => {
    const c = S.chars.find((x) => x.id === tid);
    const slot = h('button', { class: 'slot' + (c && dr.leader === tid ? ' leader' : ''), title: c ? charName(c.m_character_id) : 'Assign slot ' + (i + 1),
      on: { click: async () => { const id = await pickChar('Slot ' + (i + 1)); if (id == null) return; const o = dr.slots.indexOf(id); if (o >= 0) dr.slots[o] = 0; dr.slots[i] = id; if (!dr.leader) dr.leader = id; renderDeck(); } } },
      c ? img('face', c.m_character_id, '', charName(c.m_character_id)) : '+');
    slots.append(h('div', { class: 'slot-col' }, slot,
      h('button', { class: 'btn small' + (c && dr.leader === tid ? ' on' : ''), text: dr.leader === tid && c ? '★ Leader' : 'Leader', disabled: !c, on: { click: () => { dr.leader = tid; renderDeck(); } } }),
      h('button', { class: 'btn small', text: 'Clear', disabled: !c, on: { click: () => { dr.slots[i] = 0; if (dr.leader === tid) dr.leader = dr.slots.find(Boolean) || 0; renderDeck(); } } })));
  });
  const save = actBtn('Save Deck', 'primary', async () => {
    const ids = dr.slots.filter(Boolean); if (!ids.length) return toast('Add at least one character', 'err');
    const leader = ids.includes(dr.leader) ? dr.leader : ids[0];
    await rpc('player/update_deck', { selectDeckNo: RO.deckNo, deck_data: [{ deck_no: RO.deckNo, name: dr.name, t_character_ids: dr.slots.slice(), leader_t_character_id: leader }] });
    await loadGear(); loadDraft(); renderDeck(); toast('Deck saved', 'ok');
  });
  box.append(h('div', { class: 'card col' }, h('h3', { text: 'Deck Builder' }), h('div', { class: 'row' }, sel, nameIn, save), slots));
}
async function rosterScreen(v, tok) {
  await loadPlayer(); await loadGear();
  if (!alive(tok)) return;
  S.cleanup = destroyProgUi;
  if (!selChar()) { const list = sortedChars(); RO.sel = list.length ? list[0].id : null; }
  loadDraft();
  const search = h('input', { type: 'search', placeholder: 'Search roster…', value: RO.q });
  search.addEventListener('input', debounce(() => { RO.q = search.value.trim(); renderRosterGrid(); }, 150));
  const rar = h('select', {}, [[0, 'All rarities'], [4, '★4'], [3, '★3'], [2, '★2'], [1, '★1']].map(([k, t]) => h('option', { value: String(k), text: t, selected: RO.rar === k })));
  rar.addEventListener('change', () => { RO.rar = num(rar.value); renderRosterGrid(); });
  const sort = h('select', {}, [['rarity', 'Sort: Rarity'], ['level', 'Sort: Level'], ['newest', 'Sort: Newest'], ['atk', 'Sort: ATK']].map(([k, t]) => h('option', { value: k, text: t, selected: RO.sort === k })));
  sort.addEventListener('change', () => { RO.sort = sort.value; renderRosterGrid(); });
  clear(v).append(h('h2', { text: 'Roster & Party' }), h('div', { class: 'toolbar' }, search, rar, sort, h('span', { class: 'dim', text: S.chars.length + ' owned' })),
    h('div', { class: 'split' }, h('div', { id: 'ro-grid', class: 'grid faces' }), h('div', { id: 'ro-insp', class: 'inspector' })),
    h('div', { id: 'ro-deck', style: { 'margin-top': '14px' } }));
  renderRosterGrid(); renderInspector(); renderDeck();
}

/* ================= TOWN ================= */
async function townScreen(v, tok) {
  await Promise.all([loadPlayer(), loadProfile(), loadGear()]);
  if (!alive(tok)) return;
  const box = h('div', { id: 'town-root' });
  clear(v).append(h('h2', { text: 'Town' }), box);
  if (!window.TownUI || !window.TownUI.mount) {
    box.append(empty('Town UI module is unavailable.'));
    return;
  }
  const getOpts = () => ({
    boot: S.boot, status: S.status, record: S.record, profile: S.profile,
    items: S.items, weapons: S.weapons, equips: S.equips, innocents: S.innocents,
  });
  const ui = window.TownUI.mount(box, {
    ...getOpts(),
    initialSubtab: S.townSubtab || 'presents',
    deps: {
      h, img, getJSON, rpc, toast, confirmModal, openModal, audio: AUDIO,
      onUpdated: async () => {
        await Promise.all([loadPlayer(), loadProfile(), loadGear()]);
        S.customizeCache = null;
        if (alive(tok) && townUi === ui) ui.refresh(getOpts());
      },
    },
  });
  townUi = ui;
  S.cleanup = () => {
    if (townUi === ui) townUi = null;
    ui.destroy();
  };
}

/* ================= STORY ================= */
const STORY_MODES = [['stages', 'Stage Stories'], ['charas', 'Character Stories'], ['memories', 'Memories']];
const ST = { mode: 'stages', audioKey: '', q: '', offset: 0, items: [], sel: null, talks: [], idx: 0, title: '', timer: null, req: 0, listReq: 0, pendingStory: null };
function stopAuto() { if (ST.timer) { clearInterval(ST.timer); ST.timer = null; } const b = $('#vn-auto'); if (b) b.classList.remove('on'); }
function openStageStory(stage) {
  ST.mode = 'stages';
  ST.q = '';
  ST.offset = 0;
  ST.pendingStory = {
    mode: 'stages',
    m_stage_id: num(stage.id),
    m_story_id: num(stage.m_story_id),
    title: stage.name || ('Story ' + stage.m_story_id),
    stage_name: stage.name || '',
    cleared: !!stage.cleared,
  };
  show('story');
}
async function storyScreen(v, tok) {
  const pending = ST.pendingStory;
  ST.pendingStory = null;
  S.cleanup = () => { stopAuto(); ST.audioKey = ''; ST.req++; ST.listReq++; ST.pendingStory = null; };
  await loadPlayer(); await loadProfile();
  if (!alive(tok)) return;
  const tabsBar = h('div', { class: 'story-tabs' });
  const renderTabs = () => {
    clear(tabsBar);
    STORY_MODES.forEach(([key, label]) => tabsBar.append(h('button', {
      type: 'button',
      class: 'btn small' + (ST.mode === key ? ' active' : ''),
      'aria-pressed': String(ST.mode === key),
      text: label,
      on: { click: () => {
        if (ST.mode === key) return;
        stopAuto();
        ST.mode = key; ST.offset = 0; ST.audioKey = ''; ST.sel = null; ST.talks = []; ST.idx = 0; ST.title = ''; ST.req++;
        renderTabs(); loadStoryList(); renderVN();
      } },
    })));
  };
  renderTabs();
  const search = h('input', { type: 'search', placeholder: 'Search stories…', value: ST.q });
  search.addEventListener('input', debounce(() => { ST.q = search.value.trim(); ST.offset = 0; loadStoryList(); }, 300));
  clear(v).append(h('h2', { text: 'Story Viewer' }), h('div', { class: 'toolbar' }, tabsBar, search),
    h('div', { class: 'story-wrap' }, h('div', { id: 'st-list', class: 'list' }), h('div', { id: 'st-vn' })));
  renderVN(); loadStoryList();
  if (pending) openStory(pending);
}
async function loadStoryList() {
  const box = $('#st-list'); if (!box) return; clear(box).append(spinner());
  const tok = S.tok;
  const mode = ST.mode;
  const lreq = ++ST.listReq;
  const limit = mode === 'stages' ? 50 : 200;
  const offset = Math.max(0, num(ST.offset));
  const addPager = (total) => {
    total = num(total);
    if (total <= limit) return;
    box.append(h('div', { class: 'pager' },
      h('button', { type: 'button', class: 'btn small', text: '‹ Prev', disabled: offset <= 0,
        on: { click: () => { ST.offset = Math.max(0, offset - limit); loadStoryList(); } } }),
      h('span', { class: 'dim', text: (offset + 1) + '–' + Math.min(total, offset + limit) + ' / ' + fmt(total) }),
      h('button', { type: 'button', class: 'btn small', text: 'Next ›', disabled: offset + limit >= total,
        on: { click: () => { ST.offset = offset + limit; loadStoryList(); } } })));
  };
  try {
    if (mode === 'charas') {
      const j = await getJSON('/client/api/character_stories?' + qs({ q: ST.q, limit, offset }));
      if (!alive(tok) || lreq !== ST.listReq || mode !== ST.mode || !$('#st-list')) return;
      const l = (j.stories || []).slice();
      ST.items = l; clear(box);
      if (!l.length) return box.append(empty('No character stories found.'));
      l.forEach((s) => {
        const isSel = ST.sel && ST.sel.mode === 'charas' && num(ST.sel.id) === num(s.id);
        box.append(h('button', {
          class: 'item' + (isSel ? ' sel' : ''),
          on: { click: () => openStory({ ...s, mode: 'charas' }) },
        },
        h('div', { text: (s.read ? '✓ ' : '') + (s.title || s.character_name || 'Character Story ' + s.id) }),
        h('small', { text: (s.character_name || charName(s.m_character_id)) + '  ·  Lv ' + num(s.lv) + '  ·  #' + s.id })));
      });
      addPager(j.total);
      return;
    }
    if (mode === 'memories') {
      const j = await getJSON('/client/api/memories?' + qs({ q: ST.q, limit, offset }));
      if (!alive(tok) || lreq !== ST.listReq || mode !== ST.mode || !$('#st-list')) return;
      const l = (j.memories || []).slice();
      ST.items = l; clear(box);
      if (!l.length) return box.append(empty('No memories found.'));
      l.forEach((mem) => {
        const readSet = new Set(Array.isArray(mem.read_m_story_ids) ? mem.read_m_story_ids.map((x) => num(x)) : []);
        const stories = Array.isArray(mem.stories) ? mem.stories : [];
        const btns = h('div', { class: 'memory-stories' }, stories.length
          ? stories.map((st) => {
            const sid = num(st.m_story_id);
            const isRead = readSet.has(sid);
            const isSel = ST.sel && ST.sel.mode === 'memories' && num(ST.sel.m_memory_id) === num(mem.m_memory_id) && num(ST.sel.m_story_id) === sid;
            return h('button', {
              type: 'button',
              class: 'btn small' + (isSel ? ' on' : ''),
              text: (isRead ? '✓ ' : '') + 'Lv ' + num(st.level, 1) + ' · #' + sid,
              on: { click: () => openStory({
                mode: 'memories',
                m_memory_id: mem.m_memory_id,
                t_memory_id: mem.t_memory_id,
                m_story_id: sid,
                title: (mem.name || 'Memory #' + mem.m_memory_id) + ' — Lv ' + num(st.level, 1),
                read: isRead,
              }) },
            });
          })
          : h('small', { class: 'dim', text: 'No story episodes.' }));
        box.append(h('div', { class: 'item memory-item' },
          h('div', { text: mem.name || ('Memory #' + mem.m_memory_id) }),
          h('small', { text: '#' + mem.m_memory_id + (mem.piece_num ? '  ·  Pieces ' + mem.piece_num : '') }),
          btns));
      });
      addPager(j.total);
      return;
    }
    const j = await getJSON('/client/api/stories?' + qs({ q: ST.q, limit, offset }));
    if (!alive(tok) || lreq !== ST.listReq || mode !== ST.mode || !$('#st-list')) return;
    let l = (j.stories || []).slice(); l.sort((a, b) => (num(b.m_stage_id) === 101101) - (num(a.m_stage_id) === 101101));
    ST.items = l; clear(box);
    if (!l.length) return box.append(empty('No stories found.'));
    l.forEach((s) => box.append(h('button', {
      class: 'item' + (ST.sel && (!ST.sel.mode || ST.sel.mode === 'stages') && ST.sel.m_story_id === s.m_story_id ? ' sel' : ''),
      on: { click: () => openStory({ ...s, mode: 'stages' }) },
    },
    h('div', { text: (s.cleared ? '✓ ' : '') + (s.title || s.stage_name || 'Story ' + s.m_story_id) }), h('small', { text: (s.stage_name || '') + '  ·  stage ' + s.m_stage_id }))));
    addPager(j.total);
  } catch (e) {
    if (alive(tok) && lreq === ST.listReq && $('#st-list')) clear(box).append(empty('Failed to load stories: ' + errMsg(e)));
  }
}
async function openStory(s) {
  stopAuto(); ST.audioKey = '';
  const req = ++ST.req;
  const tok = S.tok;
  const mode = s.mode || 'stages';
  ST.sel = { ...s, mode };
  ST.talks = []; ST.idx = 0; ST.title = s.title || '';
  const id = mode === 'charas' ? num(s.id != null ? s.id : s.m_character_story_id, -1) : num(s.m_story_id, -1);
  if (id < 0) return toast('Invalid story id', 'err');
  const url = mode === 'charas' ? '/client/api/character_story/' + id : '/client/api/story/' + id;
  try {
    const j = await getJSON(url);
    if (!alive(tok) || req !== ST.req) return;
    ST.talks = (j && j.talks) || []; ST.title = (j && j.title) || s.title || '';
  } catch (e) {
    if (!alive(tok) || req !== ST.req) return;
    fail(e);
  }
  if (!alive(tok) || req !== ST.req) return;
  loadStoryList(); renderVN();
}
function renderVN() {
  const box = $('#st-vn'); if (!box) return; clear(box);
  const stageObj = ST.sel;
  if (!stageObj) return box.append(empty('Pick a story from the list.'));
  if (!ST.talks.length) return box.append(empty('This story has no dialogue.'));
  const t = ST.talks[ST.idx]; const last = ST.talks.length - 1;
  const mode = stageObj.mode || 'stages';
  const req = ST.req;
  const tok = S.tok;
  const storyKey = mode === 'charas' ? (stageObj.id != null ? stageObj.id : stageObj.m_character_story_id) : stageObj.m_story_id;
  const key = mode + ':' + storyKey + ':' + ST.idx;
  if (ST.audioKey !== key) {
    ST.audioKey = key;
    if (t.bgm && t.bgm.trim()) AUDIO.playBgm(t.bgm);
    if (t.se && t.se.trim()) AUDIO.playSe(t.se);
    if (num(t.voice_character_id) > 0 && /^(story_voice\d+|voice_[a-z0-9_]+)$/i.test(t.voice_name)) {
      AUDIO.playVoice('story', String(t.voice_character_id), t.voice_name);
    }
  }
  const vn = h('div', { class: 'vn' });
  const bg = bgUrl(t.bg_id);
  vn.style.setProperty('background-image', 'url(' + bg + ')');
  const probe = new Image(); probe.onerror = () => vn.style.setProperty('background-image', 'url(' + assetPath('bg', 1002) + ')'); probe.src = bg;
  const stage = h('div', { class: 'stage' });
  let speaker = '';
  [1, 2, 3].forEach((n) => {
    const c = t['chara' + n]; if (!c) return;
    const active = num(t.talk_chara_no) === n; if (active) speaker = c.name || '';
    stage.append(img('illust', c.img_base, (active ? 'active ' : '') + (c.disabled ? 'dis' : ''), c.name || '', 1));
  });
  const text = String(t.talk_text == null ? '' : t.talk_text).split('#NAME#').join(playerName());
  const go = (d) => { ST.idx = Math.max(0, Math.min(last, ST.idx + d)); renderVN(); };
  const auto = h('button', { id: 'vn-auto', class: 'btn' + (ST.timer ? ' on' : ''), text: 'Auto-Play', on: { click: () => {
    if (ST.timer) { stopAuto(); return; }
    ST.timer = setInterval(() => { if (ST.idx >= last) { stopAuto(); return; } ST.idx++; renderVN(); }, 2800); auto.classList.add('on');
  } } });
  let actionLabel = stageObj.cleared ? 'Cleared ✓' : 'Mark Cleared';
  let onAction = async () => {
    await rpc('battle/story', { m_stage_id: num(stageObj.m_stage_id) });
    if (!alive(tok) || req !== ST.req) return;
    stageObj.cleared = true;
    toast('Story marked cleared', 'ok');
    await loadPlayer();
    if (!alive(tok) || req !== ST.req) return;
    loadStoryList(); renderVN();
  };
  if (mode === 'charas') {
    actionLabel = stageObj.read ? 'Read ✓' : 'Mark Read';
    onAction = async () => {
      await rpc('player/update_character_story', { m_character_story_id: num(stageObj.id != null ? stageObj.id : stageObj.m_character_story_id), no: stageObj.number });
      if (!alive(tok) || req !== ST.req) return;
      stageObj.read = true;
      toast('Character story marked read', 'ok');
      await loadPlayer();
      if (!alive(tok) || req !== ST.req) return;
      loadStoryList(); renderVN();
    };
  } else if (mode === 'memories') {
    actionLabel = stageObj.read ? 'Read ✓' : 'Mark Read';
    onAction = async () => {
      await rpc('memory/read_story', { id: num(stageObj.t_memory_id || stageObj.m_memory_id), m_story_id: num(stageObj.m_story_id) });
      if (!alive(tok) || req !== ST.req) return;
      stageObj.read = true;
      toast('Memory story marked read', 'ok');
      await loadPlayer();
      if (!alive(tok) || req !== ST.req) return;
      loadStoryList(); renderVN();
    };
  }
  vn.append(stage,
    h('div', { class: 'dlg' }, speaker ? h('div', { class: 'plate', text: speaker.split('#NAME#').join(playerName()) }) : null, h('p', { text })),
    h('div', { class: 'vnctl' },
      h('button', { class: 'btn', text: '‹ Prev', disabled: ST.idx === 0, on: { click: () => go(-1) } }),
      h('button', { class: 'btn primary', text: 'Next ›', disabled: ST.idx === last, on: { click: () => go(1) } }),
      auto, h('button', { class: 'btn', text: 'Skip »', on: { click: () => { stopAuto(); ST.idx = last; renderVN(); } } }),
      h('span', { class: 'dim', text: (ST.idx + 1) + ' / ' + ST.talks.length }),
      h('span', { style: { flex: '1' } }), h('span', { class: 'dim', text: ST.title }),
      actBtn(actionLabel, 'gold', onAction)));
  box.append(vn);
}

/* ================= BATTLE ================= */
const BATTLE_MODES = [
  ['stages', 'Stages'],
  ['campaigns', 'Campaign & Gates'],
  ['tower', "Overlord's Tower"],
  ['item_world', 'Item World'],
];
const BT = {
  ui: null, q: '', stages: [], sel: null, info: null, deckNo: 1, sid: null,
  running: false, finishing: false, timer: null, session: null, partyIds: null,
  waves: [], wave: 0, foes: [], allies: [],
  mode: 'stages', endgameUi: null,
};
function stopPreview() { if (BT.timer) { clearInterval(BT.timer); BT.timer = null; } }
function useInteractiveBattle() {
  return !!(window.BattleUI && cfgGet('battle.interactive', true) !== false);
}
function unmountBattleUi() {
  const ui = BT.ui;
  BT.ui = null;
  if (ui) ui.destroy();
}
function unmountEndgameUi() {
  const ui = BT.endgameUi;
  BT.endgameUi = null;
  if (ui && ui.destroy) { try { ui.destroy(); } catch (_) { /* ignore */ } }
}
function leaveBattle() {
  unmountBattleUi();
  stopPreview();
  BT.running = false; BT.finishing = false; BT.sid = null; BT.partyIds = null; BT.session = null;
}
function endgameOpts() {
  const tok = S.tok;
  return {
    mode: BT.mode,
    boot: S.boot,
    config: S.cfg,
    decks: S.decks,
    deckNo: BT.deckNo,
    hasSession: !!BT.session,
    deps: {
      h, img, getJSON, rpc, toast,
      onDeckChange: (n) => {
        BT.deckNo = num(n, 1);
        refreshEndgameUi();
      },
      onStartStage: (stage) => enterBattle(stage, false),
      onSkipStage: (stage, skipNum) => skipStage(stage, skipNum),
      onReadStory: (stage) => openStageStory(stage),
      onStartTower: (floor) => enterTowerBattle(floor),
      onStartItemWorld: (gear) => enterItemWorldBattle(gear),
      onUpdated: async () => {
        await Promise.all([loadPlayer(), loadGear()]);
        if (alive(tok) && !BT.running && BT.mode !== 'stages') refreshEndgameUi();
      },
    },
  };
}
function refreshEndgameUi() {
  if (BT.endgameUi && BT.endgameUi.refresh && !BT.running && BT.mode !== 'stages') {
    BT.endgameUi.refresh(endgameOpts());
  }
}
function renderBattleModes() {
  const bar = $('#bt-modes'); if (!bar) return; clear(bar);
  BATTLE_MODES.forEach(([key, label]) => {
    bar.append(h('button', {
      type: 'button',
      class: 'btn bt-mode' + (BT.mode === key ? ' active' : ''),
      'aria-pressed': String(BT.mode === key),
      disabled: !!BT.running,
      text: label,
      on: {
        click: () => {
          if (BT.running || BT.mode === key) return;
          BT.mode = key;
          renderBattleModes();
          renderBattleBody();
        },
      },
    }));
  });
}
function renderBattleBody() {
  const body = $('#bt-body'); if (!body) return;
  if (BT.running) {
    unmountEndgameUi();
    if (!$('#bt-main', body)) {
      clear(body).append(h('div', { id: 'bt-main', class: 'col', style: { overflow: 'auto' } }));
    }
    renderBattleMain();
    return;
  }
  if (BT.mode === 'stages') {
    unmountEndgameUi();
    const search = h('input', { type: 'search', placeholder: 'Search combat stages…', value: BT.q });
    search.addEventListener('input', debounce(() => { BT.q = search.value.trim(); loadStages(); }, 300));
    clear(body).append(
      h('div', { class: 'toolbar' }, search),
      h('div', { class: 'story-wrap' },
        h('div', { id: 'bt-list', class: 'list' }),
        h('div', { id: 'bt-main', class: 'col', style: { overflow: 'auto' } })),
    );
    renderBattleMain();
    loadStages();
    return;
  }
  if (!window.EndgameUI || !window.EndgameUI.mount) {
    unmountEndgameUi();
    clear(body).append(empty('Endgame module unavailable.'));
    return;
  }
  const opts = endgameOpts();
  if (BT.endgameUi && BT.endgameUi.setMode && body.firstChild) {
    BT.endgameUi.refresh(opts);
    return;
  }
  unmountEndgameUi();
  clear(body);
  BT.endgameUi = window.EndgameUI.mount(body, opts);
}
async function refreshBattleStatus() {
  const tok = S.tok;
  const r = await rpc('battle/status');
  if (!alive(tok) || BT.running) return;
  BT.session = r && r.active ? r.session : null;
  renderSession();
  refreshEndgameUi();
}
async function resetSession(sid) {
  const tok = S.tok;
  const id = num(sid);
  const current = () => alive(tok) && num(BT.sid ?? BT.session?.battle_session_id ?? BT.session?.id) === id;
  try {
    await rpc('battle/reset', id > 0 ? { battle_session_id: id } : {});
  } catch (error) {
    if (error.status !== 409) throw error;
    if (!current()) return;
    leaveBattle();
    toast('Active battle changed. Your local save was kept.', 'err');
    renderBattleModes(); renderBattleBody();
    await refreshBattleStatus();
    return;
  }
  if (id > 0) window.BattleUI?.clearSavedSession?.(sid);
  if (!current()) return;
  leaveBattle();
  toast('Session reset', 'ok');
  renderSession(); renderBattleModes(); renderBattleBody();
}
async function skipStage(stage, skipNum) {
  if (BT.running || BT.session) return toast('Finish or reset the active battle first', 'err');
  if (deckChars().length === 0) return toast('Build a non-empty deck in Roster first', 'err');
  const before = num(S.status.rank, 1);
  const count = num(skipNum, 1);
  const r = await rpc('battle/skip', { m_stage_id: num(stage.id), skip_num: count, t_deck_no: BT.deckNo });
  await loadPlayer();
  refreshEndgameUi();
  showResult('Skipped ×' + count, r, before);
}
async function mountActiveBattle(session, meta, isResume) {
  const tok = S.tok;
  BT.session = session;
  const sid = BT.sid = session.battle_session_id || session.id;
  const btype = num(session.battle_type, 1);
  BT.sel = meta || { id: num(session.m_stage_id), name: 'Stage ' + num(session.m_stage_id) };
  BT.deckNo = num(session.t_deck_no) || BT.deckNo;
  BT.partyIds = Array.isArray(session.t_character_ids) ? session.t_character_ids.slice() : null;
  buildWaves(session.response_json);
  if (!isResume) await loadPlayer().catch(fail);
  if (!alive(tok)) return;
  if (!useInteractiveBattle()) {
    if (btype === 1 && !BT.waves.length) await loadStageInfo();
    if (alive(tok) && BT.sid === sid) { renderBattleBody(); startPreview(); }
    return;
  }
  renderBattleBody();
  const expectedStageId = session.m_stage_id;
  const payload = await getJSON('/client/api/battle/payload?' + qs({ session: sid }));
  if (!alive(tok) || BT.sid !== sid) return;
  if (num(payload?.session?.battle_session_id) !== num(sid) ||
      num(payload?.session?.m_stage_id) !== num(expectedStageId)) {
    throw new Error('Battle payload does not match the active session or stage');
  }
  const current = () => alive(tok) && BT.sid === sid;
  const onComplete = async (endRes, simState) => {
    if (!current()) return;
    const rankBefore = num(S.status.rank, 1);
    leaveBattle();
    await Promise.all([loadPlayer(), loadGear()]).catch(fail);
    const victory = simState && simState.result === 2;
    if (victory && btype === 1 && meta) meta.cleared = true;
    if (!alive(tok)) return;
    renderSession(); renderBattleModes(); renderBattleBody();
    showResult(victory ? 'Victory' : 'Defeat', endRes, rankBefore);
  };
  const onExit = async () => {
    if (!current()) return;
    leaveBattle();
    renderBattleModes(); renderBattleBody();
    await refreshBattleStatus().catch(fail);
  };
  const onReset = () => current() && resetSession(sid);
  BT.ui = window.BattleUI.mount(clear($('#bt-arena')), {
    session, payload, config: S.cfg, isResume,
    deps: { h, img, charName, rpc, toast, audio: AUDIO, onComplete, onExit, onReset },
  });
}
async function startBattleMode(method, params, btypeDefault, makeMeta) {
  if (BT.running || BT.session) return toast('A battle is already running', 'err');
  if (deckChars().length === 0) return toast('Build a non-empty deck in Roster first', 'err');
  const tok = S.tok;
  BT.running = true;
  renderSession(); renderBattleModes(); renderBattleBody();
  const mainBox = $('#bt-main');
  if (mainBox) clear(mainBox).append(spinner());
  try {
    const r = await rpc(method, params);
    if (!alive(tok)) return;
    const session = {
      id: r.battle_session_id,
      battle_session_id: r.battle_session_id,
      battle_type: num(r.battle_type, btypeDefault),
      m_stage_id: num(r.m_stage_id, num(params.m_stage_id ?? params.floor_no)),
      t_deck_no: num(r.t_deck_no, BT.deckNo),
      t_character_ids: r.t_character_ids,
      response_json: r,
    };
    await mountActiveBattle(session, makeMeta(r, session), false);
  } catch (e) {
    if (!alive(tok)) return;
    // Preserve a successful start so a failed payload or mount can be retried.
    const session = BT.session;
    leaveBattle();
    BT.session = session;
    renderSession(); renderBattleModes(); renderBattleBody();
    await refreshBattleStatus().catch(fail);
    throw e;
  }
}
function enterBattle(s, isResume) {
  if (!isResume) {
    return startBattleMode('battle/start', { m_stage_id: num(s.id), t_deck_no: BT.deckNo }, 1, () => s);
  }
  if (BT.running) return toast('A battle is already running', 'err');
  if (!BT.session) return toast('No active battle session to resume', 'err');
  const tok = S.tok;
  BT.running = true;
  renderSession(); renderBattleModes(); renderBattleBody();
  const mainBox = $('#bt-main');
  if (mainBox) clear(mainBox).append(spinner());
  return mountActiveBattle(BT.session, s, true).catch(async (e) => {
    if (!alive(tok)) return;
    const session = BT.session;
    leaveBattle();
    BT.session = session;
    renderSession(); renderBattleModes(); renderBattleBody();
    await refreshBattleStatus().catch(fail);
    throw e;
  });
}
const enterTowerBattle = (floor) => startBattleMode(
  'tower/start',
  { floor_no: num(floor.no), t_deck_no: BT.deckNo },
  2,
  (r, session) => ({ id: num(session.m_stage_id), name: (r.floor && r.floor.name) || floor.name || ('Floor ' + num(floor.no)) }),
);
const enterItemWorldBattle = (gear) => startBattleMode(
  'item_world/start',
  { kind: gear.kind, id: num(gear.id), t_deck_no: BT.deckNo },
  3,
  (r, session) => ({ id: num(session.m_stage_id), name: (r.item_world && r.item_world.name) || gear.name || 'Gear' }),
);
async function battleScreen(v, tok) {
  await loadPlayer(); await loadGear();
  if (!alive(tok)) return;
  S.cleanup = () => { leaveBattle(); unmountEndgameUi(); };
  BT.deckNo = num(S.status.deck_no) || BT.deckNo || 1;
  clear(v).append(
    h('h2', { text: 'Battle Hub' }),
    h('div', { id: 'bt-session' }),
    h('div', { id: 'bt-modes', class: 'bt-modes' }),
    h('div', { id: 'bt-body' }),
  );
  await refreshBattleStatus().catch(fail);
  if (alive(tok)) { renderBattleModes(); renderBattleBody(); }
}
function renderSession() {
  const box = $('#bt-session'); if (!box) return; clear(box);
  if (!BT.session || BT.running) return;
  const sid = BT.session.battle_session_id || BT.session.id;
  const stageId = num(BT.session.m_stage_id);
  const btype = num(BT.session.battle_type, 1);
  const resp = BT.session.response_json || {};
  let badge = 'ACTIVE SESSION';
  let label = ' Stage ' + (stageId || '?');
  let meta = { id: stageId, name: 'Stage ' + stageId };
  if (btype === 2) {
    badge = 'TOWER';
    const fname = resp.floor && resp.floor.name ? ' · ' + resp.floor.name : '';
    label = ' Floor ' + (stageId || '?') + fname;
    meta = { id: stageId, name: (resp.floor && resp.floor.name) || ('Floor ' + stageId) };
  } else if (btype === 3) {
    badge = 'ITEM WORLD';
    const gname = (resp.item_world && resp.item_world.name) || 'Gear';
    label = ' ' + gname + ' Floor ' + (stageId || '?');
    meta = { id: stageId, name: gname };
  } else {
    const found = BT.stages.find((s) => num(s.id) === stageId);
    if (found) meta = found;
  }
  box.append(h('div', { class: 'card row sp', style: { 'margin-bottom': '10px', 'border-color': 'var(--crimson)' } },
    h('span', {}, h('span', { class: 'badge red', text: badge }), label + (sid ? ' · ' + String(sid).slice(0, 12) : '')),
    h('div', { class: 'row' },
      actBtn('Resume', 'primary small', () => enterBattle(meta, true)),
      actBtn('Reset', 'danger small', () => resetSession(sid)))));
}
async function loadStages() {
  const box = $('#bt-list'); if (!box) return; clear(box).append(spinner());
  const tok = S.tok;
  try {
    const j = await getJSON('/client/api/stages?' + qs({ q: BT.q, limit: 40, offset: 0, combat_only: 1 }));
    if (!alive(tok) || !$('#bt-list')) return;
    const pin = [100101, 5010101];
    const l = (j.stages || []).slice().sort((a, b) => (pin.indexOf(num(b.id)) + 1 > 0 ? 1 : 0) - (pin.indexOf(num(a.id)) + 1 > 0 ? 1 : 0));
    BT.stages = l; clear(box);
    if (!l.length) return box.append(empty('No stages found.'));
    l.forEach((s) => box.append(h('button', { class: 'item' + (BT.sel && num(BT.sel.id) === num(s.id) ? ' sel' : ''), on: { click: async () => {
      if (BT.running) return;
      unmountBattleUi(); stopPreview();
      BT.sel = s; BT.waves = []; loadStages(); renderBattleMain();
      await guard(loadStageInfo)();
      if (alive(tok) && BT.sel === s && !BT.running) renderBattleMain();
     } } },
      h('div', { text: (s.cleared ? '✓ ' : '') + (s.name || 'Stage ' + s.id) }),
      h('div', { class: 'chips' }, h('span', { class: 'chip', text: '#' + s.id }), h('span', { class: 'chip gold', text: 'AP ' + num(s.act) }), h('span', { class: 'chip', text: 'EXP ' + num(s.exp) }),
        h('span', { class: 'chip', text: 'Lv ' + String(s.proper_level ?? '-') }), num(s.skip_flg) ? h('span', { class: 'chip', text: 'Skip' }) : null, s.cleared ? h('span', { class: 'badge green', text: 'Cleared' }) : null))));
  } catch (e) { if ($('#bt-list')) clear(box).append(empty('Failed to load stages: ' + errMsg(e))); }
}
async function loadStageInfo() {
  BT.info = null; if (!BT.sel) return;
  const stage = BT.sel, tok = S.tok, sid = BT.sid;
  const info = await rpc('stage/info', { m_stage_id: num(stage.id) });
  if (!alive(tok) || stage !== BT.sel || sid !== BT.sid) return;
  BT.info = info;
  buildWaves(BT.info);
}
function buildWaves(info) {
  const rows = (info && info.wave_enemy_group) || []; const en = (info && info.m_enemies) || [];
  const byId = {}; (Array.isArray(en) ? en : Object.values(en)).forEach((e) => { byId[e.id != null ? e.id : e.m_enemy_id] = e; });
  const waves = {};
  rows.forEach((r) => {
    const w = num(r.wave != null ? r.wave : r.wave_no, 1);
    const bucket = (waves[w] = waves[w] || []);
    if (Array.isArray(r.m_enemy_ids) && r.m_enemy_ids.length) {
      r.m_enemy_ids.forEach((eid) => bucket.push({ id: eid, name: (byId[eid] || {}).name || 'Enemy #' + eid }));
    } else if (Array.isArray(r.positions) && r.positions.length) {
      r.positions.forEach((p) => {
        const eid = p && (p.m_enemy_id != null ? p.m_enemy_id : p.enemy_id);
        if (eid != null) bucket.push({ id: eid, name: (byId[eid] || {}).name || 'Enemy #' + eid });
      });
    } else {
      const eid = r.m_enemy_id != null ? r.m_enemy_id : (r.enemy_id != null ? r.enemy_id : r.id);
      bucket.push({ id: eid, name: (byId[eid] || {}).name || 'Enemy #' + eid });
    }
  });
  let list = Object.keys(waves).sort((a, b) => a - b).map((k) => waves[k]);
  if (!list.length && en.length) list = [(Array.isArray(en) ? en : Object.values(en)).slice(0, 5).map((e) => ({ id: e.id, name: e.name || 'Enemy #' + e.id }))];
  BT.waves = list;
}
function deckChars() {
  if (BT.running && Array.isArray(BT.partyIds) && BT.partyIds.length) {
    return BT.partyIds.map((id) => S.chars.find((c) => c.id === num(id))).filter(Boolean);
  }
  const d = S.decks.find((x) => num(x.deck_no) === BT.deckNo); if (!d) return [];
  return [1, 2, 3, 4, 5].map((i) => S.chars.find((c) => c.id === num(d['pos' + i]))).filter(Boolean);
}
function renderBattleMain() {
  const box = $('#bt-main'); if (!box) return; clear(box);
  if (BT.running && useInteractiveBattle()) return box.append(h('div', { id: 'bt-arena' }, spinner()));
  if (!BT.sel) return box.append(empty('Select a stage to preview its enemies.'));
  const s = BT.sel;
  const btype = BT.running ? num(BT.session && BT.session.battle_type, 1) : 1;
  const deckSel = h('select', { disabled: !!BT.running }, Array.from({ length: 10 }, (_, i) => { const d = S.decks.find((x) => num(x.deck_no) === i + 1); return h('option', { value: String(i + 1), text: 'Deck ' + (i + 1) + (d && d.name ? ' – ' + d.name : ''), selected: BT.deckNo === i + 1 }); }));
  deckSel.addEventListener('change', () => { BT.deckNo = num(deckSel.value, 1); renderBattleMain(); });
  const waves = h('div', { class: 'col' });
  if (!BT.waves.length) waves.append(h('span', { class: 'dim', text: 'No wave data available.' }));
  BT.waves.forEach((w, i) => waves.append(h('div', {}, h('b', { text: 'Wave ' + (i + 1) + ': ' }), w.map((e) => h('span', { class: 'chip', text: e.name })))));
  const actions = h('div', { class: 'row' });
  const actionBtns = [];
  const setActionLock = (locked) => actionBtns.forEach((b) => { b.disabled = locked || b.dataset.baseDisabled === '1'; });
  const lockedBtn = (label, cls, baseDisabled, fn) => {
    const b = h('button', { type: 'button', class: 'btn ' + cls, text: label });
    b.dataset.baseDisabled = baseDisabled ? '1' : '0';
    b.disabled = baseDisabled || BT.finishing;
    b.addEventListener('click', async () => {
      if (BT.finishing || b.disabled) return;
      BT.finishing = true;
      setActionLock(true);
      const tok = S.tok, sid = BT.sid;
      try { await fn(); }
      catch (e) { fail(e); }
      finally {
        BT.finishing = false;
        if (alive(tok) && (!sid || BT.sid === sid)) setActionLock(false);
      }
    });
    actionBtns.push(b);
    return b;
  };
  if (btype === 1) {
    actions.append(lockedBtn('Start Battle', 'danger', !!BT.running, () => enterBattle(s, false)));
  }
  const finish = async (result, label) => {
    if (!BT.running || !BT.sid) return;
    const tok = S.tok;
    const before = num(S.status.rank, 1);
    const stageId = num(BT.session ? BT.session.m_stage_id : s.id, num(s.id));
    const r = await rpc('battle/end', {
      result,
      m_stage_id: stageId,
      battle_session_id: BT.sid,
      stage_mission: (result === 2 && btype === 1) ? [1, 1, 1] : [],
    });
    if (!alive(tok)) return;
    leaveBattle();
    if (result === 2 && btype === 1) s.cleared = true;
    await Promise.all([loadPlayer().catch(fail), loadGear().catch(fail)]);
    if (!alive(tok)) return;
    renderSession(); renderBattleModes(); renderBattleBody();
    showResult(label, r, before);
  };
  if (!useInteractiveBattle()) {
    const canFinish = !(BT.running && BT.sid);
    actions.append(
      lockedBtn('Claim Win', 'gold', canFinish, () => finish(2, 'Victory')),
      lockedBtn('Retreat', '', canFinish, () => finish(1, 'Retreated')),
    );
    if (BT.running) actions.append(lockedBtn('Reset', 'danger small', false, () => resetSession(BT.sid)));
  }
  if (btype === 1) {
    actions.append(
      lockedBtn('Skip ×1', '', !!BT.running, () => skipStage(s, 1)),
      lockedBtn('Skip ×3', '', !!BT.running, () => skipStage(s, 3)),
    );
  }
  const chips = btype === 2
    ? [h('span', { class: 'badge gold', text: 'TOWER' }), h('span', { class: 'chip', text: 'Floor ' + num(BT.session && BT.session.m_stage_id, num(s.id)) })]
    : btype === 3
      ? [h('span', { class: 'badge gold', text: 'ITEM WORLD' }), h('span', { class: 'chip', text: 'Floor ' + num(BT.session && BT.session.m_stage_id, num(s.id)) })]
      : [h('span', { class: 'chip gold', text: 'AP ' + num(s.act) }), h('span', { class: 'chip', text: 'EXP ' + num(s.exp) }), h('span', { class: 'chip', text: 'Proper Lv ' + String(s.proper_level ?? '-') }), num(s.skip_flg) ? h('span', { class: 'chip', text: 'Skip OK' }) : h('span', { class: 'chip', text: 'No skip' })];
  box.append(h('div', { class: 'card col' },
    h('div', { class: 'row sp' }, h('h3', { text: s.name || 'Stage ' + s.id }), h('span', { class: 'badge', text: BT.running ? 'IN BATTLE' : 'READY' })),
    h('div', { class: 'chips' }, chips),
    h('div', { class: 'row' }, h('label', { text: 'Deck' }), deckSel), waves, actions),
    h('div', { id: 'bt-arena' }));
  if (BT.running && !useInteractiveBattle()) drawArena();
}
function drawArena() {
  const box = $('#bt-arena'); if (!box) return; clear(box);
  const allies = deckChars();
  BT.allies = allies.map((c) => ({ c, hp: 100 }));
  const wave = BT.waves[BT.wave] || [];
  BT.foes = wave.map((e) => ({ e, hp: 100 }));
  const side = (cls, items, mk) => h('div', { class: 'side ' + cls }, items.length ? items.map(mk) : h('span', { class: 'dim', text: cls === 'ally' ? 'Deck is empty — build one in Roster.' : 'No enemies' }));
  box.append(h('div', { class: 'arena' },
    side('ally', BT.allies, (a, i) => h('div', { class: 'unit', id: 'al' + i }, img('face', a.c.m_character_id, '', ''), h('div', { text: charName(a.c.m_character_id) }), h('div', { class: 'hp ally' }, h('i')))),
    side('foe', BT.foes, (f, i) => h('div', { class: 'unit', id: 'fo' + i }, h('div', { class: 'tile', text: String(f.e.name).slice(0, 2) }), h('div', { text: f.e.name }), h('div', { class: 'hp' }, h('i'))))),
    h('p', { id: 'bt-note', class: 'dim', text: 'Wave ' + (BT.wave + 1) + ' / ' + Math.max(1, BT.waves.length) }));
}
function startPreview() {
  stopPreview(); BT.wave = 0; drawArena();
  BT.timer = setInterval(() => {
    if (!$('#bt-arena')) return stopPreview();
    const af = BT.foes.filter((f) => f.hp > 0); const aa = BT.allies;
    if (!af.length) {
      if (BT.wave + 1 < BT.waves.length) { BT.wave++; drawArena(); return; }
      stopPreview(); const n = $('#bt-note'); if (n) n.textContent = 'All waves cleared — press Claim Win to collect rewards.'; return;
    }
    const pulse = (id, cls) => { const el = $('#' + id); if (el) { el.classList.add(cls); setTimeout(() => el.classList.remove(cls), 260); } };
    if (aa.length) {
      const ai = Math.floor(Math.random() * aa.length); const fi = BT.foes.indexOf(af[Math.floor(Math.random() * af.length)]);
      pulse('al' + ai, 'atk'); BT.foes[fi].hp = Math.max(0, BT.foes[fi].hp - (22 + Math.random() * 20));
      setTimeout(() => { pulse('fo' + fi, 'hit'); const u = $('#fo' + fi); if (u) { u.querySelector('.hp i').style.width = BT.foes[fi].hp + '%'; if (BT.foes[fi].hp <= 0) u.classList.add('dead'); } }, 150);
    }
    if (aa.length && Math.random() < 0.5) {
      const fi = BT.foes.indexOf(af[Math.floor(Math.random() * af.length)]); const ai = Math.floor(Math.random() * aa.length);
      pulse('fo' + fi, 'atk'); aa[ai].hp = Math.max(15, aa[ai].hp - (6 + Math.random() * 10));
      setTimeout(() => { pulse('al' + ai, 'hit'); const u = $('#al' + ai); if (u) u.querySelector('.hp i').style.width = aa[ai].hp + '%'; }, 150);
    }
  }, 750);
}
function showResult(label, r, rankBefore) {
  r = r || {}; const dr = r.drop_result || {};
  const rankNow = num((S.status || {}).rank, rankBefore);
  const list = (title, arr) => (Array.isArray(arr) && arr.length ? [h('h4', { text: title }), h('div', { class: 'chips' }, arr.map((e) => h('span', { class: 'chip', text: nameFromEntry(e) })))] : []);
  const learned = (r.learning_commands || []).map((e) => (typeof e === 'object' ? e : { m_command_id: e }));
  const extra = [];
  const buttons = [];
  if (r.tower_floor_cleared != null) {
    const fl = num(r.tower_floor_cleared);
    extra.push(h('div', { class: 'eg-result-card' },
      h('div', { class: 'row sp' },
        h('b', { text: "Overlord's Tower — Floor " + fl + ' Cleared' }),
        r.first_clear ? h('span', { class: 'eg-badge eg-clear', text: 'First Clear' }) : null)));
    if (fl < 140) {
      buttons.push({
        label: 'Next Floor (Fl. ' + (fl + 1) + ')',
        cls: 'gold',
        action: () => {
          if (S.tab === 'battle' && !BT.running && !BT.session) {
            enterTowerBattle({ no: fl + 1, name: 'Floor ' + (fl + 1) }).catch(fail);
          }
        },
      });
    }
  }
  if (r.item_world_result) {
    const iw = r.item_world_result;
    const g = iw.gear || {};
    const gearName = nameFromEntry(g);
    const statRow = [['HP', 'hp'], ['ATK', 'atk'], ['DEF', 'def'], ['INT', 'inte'], ['RES', 'res'], ['SPD', 'spd']]
      .map(([lbl, key]) => h('div', {}, lbl, h('b', { text: fmt(g[key]) })));
    const rewardChips = [];
    if (iw.subdued_innocent) {
      rewardChips.push(h('span', {
        class: 'chip gold',
        text: 'Innocent: ' + nameOf('innocents', iw.subdued_innocent.m_innocent_id) + ' · Rank ' + iw.subdued_innocent.effect_rank,
      }));
    }
    if (iw.chest_gear) {
      rewardChips.push(h('span', {
        class: 'chip gold',
        text: 'Boss Chest: ' + nameFromEntry(iw.chest_gear) + ' · Rank ' + iw.chest_gear.item_rank + ' · Rarity ' + iw.chest_gear.rarity_value,
      }));
    }
    extra.push(h('div', { class: 'eg-result-card' },
      h('div', { class: 'row sp' },
        h('b', { text: 'Item World Floor ' + iw.floor_no + ' Cleared' }),
        iw.all_clear ? h('span', { class: 'eg-badge eg-clear', text: 'All Clear!' }) : null),
      h('div', { class: 'row sp' },
        h('span', { text: gearName }),
        h('span', { class: 'dim', text: 'Lv ' + num(g.lv) + ' / ' + num(g.lv_max) })),
      h('div', { class: 'statgrid' }, statRow),
      rewardChips.length ? h('div', { class: 'chips' }, rewardChips) : null));
    if (!iw.all_clear && iw.next_floor != null) {
      buttons.push({
        label: 'Dive Floor ' + iw.next_floor,
        cls: 'gold',
        action: () => {
          if (S.tab === 'battle' && !BT.running && !BT.session) {
            enterItemWorldBattle({ kind: iw.kind, id: g.id, name: gearName }).catch(fail);
          }
        },
      });
    }
  }
  buttons.push({ label: 'OK', cls: 'primary' });
  openModal({
    title: 'Battle Result — ' + label,
    body: [
      h('div', { class: 'stats' },
        h('div', { class: 'stat' }, h('small', { text: 'EXP' }), h('b', { text: '+' + fmt(r.player_exp) })),
        h('div', { class: 'stat' }, h('small', { text: 'HL' }), h('b', { text: '+' + fmt(dr.hl) })),
        h('div', { class: 'stat' }, h('small', { text: 'Rank' }), h('b', { text: rankNow > rankBefore ? rankBefore + ' → ' + rankNow + ' ▲' : String(rankNow) }))),
      extra,
      list('Learned skills', learned), list('Characters', dr.drop_character), list('Weapons', dr.drop_weapon), list('Equipment', dr.drop_equipment), list('Items', dr.drop_list),
    ],
    buttons,
  });
  if (label === 'Victory' || label.startsWith('Skipped')) AUDIO.playBgm('bgm_battle_result');
  if (rankNow > rankBefore) AUDIO.playSe('jingle_rank_up');
  const before = r.stage_mission_before || [];
  if (Array.isArray(r.stage_mission_after) && r.stage_mission_after.some((v, i) => v === 1 && before[i] === 0)) {
    AUDIO.playSe('jingle_mission');
  }
}

/* ================= SETTINGS / ADMIN ================= */
const cfgGet = (path, d) => path.split('.').reduce((o, k) => (o == null ? o : o[k]), S.cfg) ?? d;
async function patchCfg(p, msg) {
  const j = await adminPost('/admin/config', p);
  const c = j && (j.config || j); if (c && (c.gacha || c.battle)) S.cfg = c; else await loadCfg();
  renderHud(); toast(msg || 'Settings applied', 'ok');
}
function seg(options, current, onPick) {
  const el = h('div', { class: 'seg' });
  options.forEach(([val, label]) => el.append(h('button', { class: val === current ? 'on' : '', text: label, on: { click: async () => { try { await onPick(val); settingsRedraw(); } catch (e) { fail(e); } } } })));
  return el;
}
let settingsView = null;
const settingsRedraw = () => { if (settingsView && S.tab === 'settings') drawSettings(settingsView); };
function audioCard() {
  const backend = S.boot && S.boot.audio;
  const st = AUDIO.state();
  const disabled = AUDIO === silentAudio;
  const status = backend ? (backend.available ? 'Available' : 'Unavailable') +
    ' · FFmpeg ' + (backend.ffmpeg ? 'ready' : 'unavailable') + ' · Format ' + (backend.format || 'unknown') : 'Backend status unavailable';
  return h('div', { class: 'card col' }, h('h3', { text: 'Audio' }),
    h('span', { class: 'dim', text: status + (disabled ? ' · Audio engine unavailable' : '') }),
    ['Master', 'BGM', 'SE', 'Voice'].map((label) => {
      const bus = label.toLowerCase();
      const value = h('output', { text: st.volumes[bus] });
      return h('div', { class: 'row' },
        h('label', { for: 'audio-' + bus, text: label }),
        h('input', { id: 'audio-' + bus, type: 'range', min: '0', max: '100', value: st.volumes[bus], disabled,
          on: { input: (e) => { value.textContent = e.target.value; AUDIO.setVolume(bus, num(e.target.value)); } } }),
        value, h('label', {}, h('input', { id: 'audio-mute-' + bus, type: 'checkbox', checked: st.muted[bus], disabled,
          on: { change: (e) => { AUDIO.setMuted(bus, e.target.checked); if (bus === 'master') renderHud(); } } }), ' Mute'));
    }),
    h('label', {}, h('input', { type: 'checkbox', checked: st.pitchWithSpeed, disabled,
      on: { change: (e) => AUDIO.setPitchWithSpeed(e.target.checked) } }), ' Pitch voices with 2× speed'));
}
function drawSettings(v) {
  clear(v);
  const note = S.cfg ? null : h('p', { class: 'dim', text: 'Current configuration could not be read; changes will still be sent to the server.' });
  const pick = h('input', { type: 'number', min: '0', step: '0.1', value: String(cfgGet('gacha.rates.pickup_boost', 1.0)), style: { width: '100px' } });
  const pityMode = h('select', {}, [['authentic', 'authentic'], ['hard', 'hard'], ['soft', 'soft']].map(([val, t]) => h('option', { value: val, text: t, selected: cfgGet('gacha.pity.mode', 'authentic') === val })));
  const pityN = h('input', { type: 'number', min: '0', value: String(cfgGet('gacha.pity.hard_r4_every', '')), style: { width: '90px' } });
  const bMode = h('select', {}, [['trust_client', 'trust_client'], ['authentic', 'authentic']].map(([val, t]) => h('option', { value: val, text: t, selected: cfgGet('battle.mode', 'trust_client') === val })));
  const gidInputs = {};
  const gin = (key, label, def) => { gidInputs[key] = h('input', { type: 'number', min: '0', value: String(def) }); return [h('label', { text: label }), gidInputs[key]]; };
  const grant = (body, label) => actBtn(label, 'small', async () => { await adminPost('/admin/grant', body); await loadPlayer(); toast(label + ' ✓', 'ok'); });
  const charId = h('input', { type: 'number', min: '1', placeholder: 'm_character_id', style: { width: '140px' } });
  v.append(h('h2', { text: 'Settings / Admin' }), note,
    h('div', { class: 'grid', style: { 'grid-template-columns': 'repeat(auto-fit,minmax(380px,1fr))' } },
      h('div', { class: 'card col' }, h('h3', { text: 'Gacha' }),
        h('div', { class: 'row' }, h('span', { text: 'Mode' }), seg([['unlimited', 'Unlimited'], ['authentic', 'Authentic']], cfgGet('gacha.mode'), (m) => { const u = m === 'unlimited'; return patchCfg({ gacha: { mode: m, price_multiplier: u ? 0 : 1, ignore_open_close: u, ignore_limits: u, ignore_series_limits: u, all_gachas_available: u } }); })),
        h('div', { class: 'row' },
          actBtn('Force 100% ★4', 'gold', async () => { await patchCfg({ gacha: { rates: { source: 'override', override_lot_weights: { '4': 1000, '3': 0, '2': 0 } } } }, '★4 forced'); settingsRedraw(); }),
          actBtn('Restore Master Rates', '', async () => { await patchCfg({ gacha: { rates: { source: 'master' } } }, 'Master rates restored'); settingsRedraw(); })),
        h('div', { class: 'row' }, h('span', { text: 'Pick-up boost' }), pick, actBtn('Apply', 'small', () => patchCfg({ gacha: { rates: { pickup_boost: num(pick.value) } } }))),
        h('div', { class: 'row' }, h('span', { text: 'Pity' }), pityMode, h('span', { class: 'dim', text: 'hard ★4 every' }), pityN,
          actBtn('Apply', 'small', () => { const p = {}; if (pityMode.value) p.mode = pityMode.value; if (pityN.value !== '') p.hard_r4_every = num(pityN.value); return patchCfg({ gacha: { pity: p } }); }))),
      h('div', { class: 'card col' }, h('h3', { text: 'Battle' }),
        h('div', { class: 'row' }, h('span', { text: 'Battle UI' }),
          seg([[true, 'Interactive'], [false, 'Quick Preview']], cfgGet('battle.interactive', true),
            (interactive) => patchCfg({ battle: { interactive } }))),
        h('div', { class: 'row' }, h('span', { text: 'AP cost' }), seg([['free', 'Free'], ['authentic', 'Authentic']], cfgGet('battle.ap_cost'), (m) => patchCfg({ battle: { ap_cost: m } }))),
        h('div', { class: 'row' }, h('span', { text: 'Battle mode' }), bMode, actBtn('Apply', 'small', () => patchCfg({ battle: { mode: bMode.value } })))),
      audioCard(),
      h('div', { class: 'card col' }, h('h3', { text: 'Grants' }),
        h('div', { class: 'form' }, gin('q', 'Free Quartz', 3000), gin('hl', 'HL', 1000000)),
        h('div', { class: 'row' },
          actBtn('Grant Free Quartz', 'small', async () => { await adminPost('/admin/grant', { free_stones: num(gidInputs.q.value) }); await loadPlayer(); toast('Quartz granted', 'ok'); }),
          actBtn('Grant HL', 'small', async () => { await adminPost('/admin/grant', { hl: num(gidInputs.hl.value) }); await loadPlayer(); toast('HL granted', 'ok'); }),
          actBtn('Grant Starter Gear', 'small', async () => { await adminPost('/admin/grant', { m_weapon_id: 10001 }); await adminPost('/admin/grant', { m_equipment_id: 10001 }); toast('Starter gear granted', 'ok'); }),
          grant({ m_innocent_id: 1 }, 'Grant Innocent #1')),
        h('div', { class: 'row' }, charId, actBtn('Grant Character', 'small', async () => { const id = num(charId.value); if (id < 1) return toast('Enter a character id', 'err'); await adminPost('/admin/grant', { m_character_id: id }); await loadPlayer(); toast('Granted ' + charName(id), 'ok'); }))),
      h('div', { class: 'card col' }, h('h3', { text: 'Progress & Tools' }),
        h('div', { class: 'row' }, actBtn('Unlock All Stories', '', async () => { await adminPost('/admin/unlock_stories', {}); toast('Stories unlocked', 'ok'); }),
          h('a', { class: 'btn', href: '/admin', text: 'Open raw /admin panel' })),
        h('hr', { style: { width: '100%', border: '0', 'border-top': '1px solid var(--line)' } }),
        h('p', { class: 'dim', text: 'Danger zone — resets the entire save file.' }),
        h('div', { class: 'row' }, h('button', { class: 'btn danger', text: 'Reset Save…', on: { click: resetSave } })))));
}
function resetSave() {
  const inp = h('input', { type: 'text', placeholder: 'Type RESET to confirm', autocomplete: 'off' });
  openModal({
    title: 'Reset Save', body: [h('p', { text: 'This permanently deletes ALL progress, characters and currency and restores a fresh save.' }), inp],
    buttons: [{ label: 'Cancel' }, { label: 'Reset Everything', cls: 'danger', action: async () => {
      if (inp.value.trim() !== 'RESET') { toast('Type RESET to confirm', 'err'); return false; }
      await adminPost('/admin/reset', {});
      RO.sel = null; RO.draft = null; RO.progTab = 'train';
      BT.sel = null; BT.finishing = false; BT.mode = 'stages'; ST.sel = null; ST.mode = 'stages'; ST.offset = 0; ST.talks = []; ST.idx = 0; ST.title = ''; ST.pendingStory = null; SM.picked = {};
      S.presentsCount = 0; S.innocents = []; S.customizeCache = null; S.townSubtab = 'presents';
      await loadProfile(); await loadPlayer(); toast('Save reset', 'ok'); show('home');
    } }],
  });
}
async function settingsScreen(v, tok) {
  await Promise.all([loadCfg(), loadPlayer()]);
  if (!alive(tok)) return;
  renderHud(); settingsView = v; drawSettings(v);
}

/* ================= boot ================= */
const SCREENS = { home: homeScreen, summon: summonScreen, roster: rosterScreen, town: townScreen, story: storyScreen, battle: battleScreen, settings: settingsScreen };

async function main() {
  initAudio();
  renderNav(); renderHud();
  const v = $('#view'); clear(v).append(spinner());
  try {
    S.boot = await getJSON('/client/api/bootstrap');
    S.cfg = (S.boot && S.boot.config) || null;
  } catch (e) {
    clear(v).append(h('div', { class: 'empty' }, h('p', { text: 'Could not reach the offline server: ' + errMsg(e) }), h('button', { class: 'btn primary', text: 'Retry', on: { click: main } })));
    return;
  }
  loadCfg().then(renderHud);
  try { await loadProfile(); await loadPlayer(); } catch (e) { fail(e); }
  renderHud(); show('home');
}
window.addEventListener('unhandledrejection', (e) => { e.preventDefault(); fail(e.reason); });
window.addEventListener('error', (e) => { if (e && e.message) toast('Script error: ' + e.message, 'err'); });
void esc; void sleep;
main();
})();
