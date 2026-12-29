import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import EndgameUI from '../../client/endgame_ui.js';

const source = readFileSync(new URL('../../client/endgame_ui.js', import.meta.url), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

class Element {
  constructor(tag, props, ...kids) {
    this.tag = tag;
    this.disabled = this.checked = this.focused = false;
    Object.assign(this, props);
    this.replaceChildren(...kids.flat(Infinity).filter(k => k != null && k !== false));
  }
  replaceChildren(...kids) {
    for (const child of this.children || []) if (child instanceof Element) {
      for (const el of child.all(e => e.focused)) el.focused = false;
      child.parent = null;
    }
    this.children = kids;
    for (const child of kids) if (child instanceof Element) child.parent = this;
  }
  remove() {
    if (this.parent) this.parent.replaceChildren(...this.parent.children.filter(c => c !== this));
  }
  get text() {
    return this.children.map(c => c instanceof Element ? c.text : String(c)).join(' ');
  }
  all(match) {
    return [...(match(this) ? [this] : []),
      ...this.children.flatMap(c => c instanceof Element ? c.all(match) : [])];
  }
  find(match) {
    const result = this.all(match)[0];
    assert.ok(result, 'No match for ' + match + ' in ' + this.text);
    return result;
  }
  has(cls) { return this.class?.split(' ').includes('eg-' + cls); }
  cards(cls) { return this.all(e => e.has(cls)); }
  card(cls, text = '') { return this.find(e => e.has(cls) && e.text.includes(text)); }
  button(label) { return this.find(e => e.tag === 'button' && e.text === label); }
  input(type) { return this.find(e => e.tag === 'input' && e.type === type); }
  async click(label) {
    const btn = this.button(label);
    assert.ok(!btn.disabled, label + ' disabled');
    await btn.on.click();
    await tick();
  }
  typeQuery(value) {
    this.value = value;
    return this.on.input();
  }
}
const h = (...args) => new Element(...args);
const boot = {
  items: { 1: { name: 'Potion' } }, characters: { 2: { name: 'Hero' } },
  weapons: { 3: { name: 'Blade' } }, equipments: { 4: { name: 'Shield' } },
  innocents: { 8: { name: 'Tutor' } }
};
const authentic = { battle: { mode: 'authentic' }, gacha: { mode: 'authentic' } };
const unlimited = { battle: { mode: 'sandbox' }, gacha: { mode: 'unlimited' } };
const battle = { id: 1, name: 'Battle', proper_level: '-', act: 5, exp: 100, missions_cleared: 2,
  is_combat: true, cleared: true, skip_flg: 1, m_story_id: 0 };
const story = { ...battle, id: 2, name: 'Intro', is_combat: false, m_story_id: 42 };
const stages = [battle, story, { ...battle, id: 3, name: 'New', cleared: false },
  { ...battle, id: 4, name: 'No skip', skip_flg: 0 }, { ...story, id: 5, name: 'Empty', m_story_id: 0 }];
const episode = (id, name) => ({ id, name, area_count: 1, stage_count: 5, combat_stage_count: 3,
  cleared_count: 2, cleared: false });
const page = { total: 61, categories: [{ episode_type: 1, label: 'Main', count: 60 },
  { episode_type: 2, label: 'Events', count: 1 }], episodes: [episode(10, 'First'), episode(11, 'Second')] };
const detail = (name, entries = stages) => ({ episode: { name },
  areas: [{ name: 'Valley', heading: 'Chapter', description: 'A journey', stages: entries }] });
const gateData = (keys = 1, used = 0) => ({ gate_keys: keys, gates: [1, 2, 3, 4].map(id => ({
  id, name: 'Gate ' + id, m_area_id: 500 + id, max_use_item: 2, use_item_num: id === 4 ? 2 : used,
  stages: [{ ...battle, name: 'Trial ' + id }]
})) });
const floor = (no, name, type, reward = 0) => ({
  no, name, floor_type: type, proper_level: no >= 51 ? '修羅Lv.1' : '10', cleared: no < 51, unlocked: no <= 51,
  reward: { present_type: reward, present_id: reward, present_num: 2, present_rarity: 3 },
  enemies: [{ name: no === 51 ? 'Moth' : 'Slime', lv: 12, hp: 1234567,
    attr_fire: -25, attr_water: 0, attr_wind: 50, attr_star: -5 }]
});
const tower = { current_floor: 50, max_floor: 140,
  floors: [floor(50, 'Hill', 1), floor(51, 'Summit', 2, 1), floor(52, 'Peak', 3, 3)] };
const gear = (id, kind, name, rarity_value, extra) => ({
  id, kind, name, icon_no: 30, item_rank: 12, rarity_value, lv: 9, lv_max: 30, next_floor: 10,
  next_boss_type: 0, all_clear_flg: 0, boss_label: '',
  stats: { hp: 12000, atk: 50, def: 10, inte: 21, res: 3, spd: 7 }, ...extra
});
const world = {
  weapons: [gear(4, 'weapon', 'Sword', 39), gear(5, 'weapon', 'Spear', 40, { next_floor: null, all_clear_flg: 1 })],
  equipments: [gear(4, 'equipment', 'Vest', 70, { icon_no: 0, next_boss_type: 2, boss_label: 'General', item_rank: 33 }),
    gear(6, 'equipment', 'Ring', 69, { next_floor: null })]
};

function setup(mode, overrides = {}, options = {}) {
  const root = h('main', {}), calls = [], urls = [], actions = [], notices = [];
  const record = name => (...args) => actions.push([name, ...args]);
  const deps = {
    h, img: (kind, id, cls, alt) => h('img', { kind, id, class: cls, alt }),
    getJSON(url) {
      urls.push(url);
      if (url === '/client/api/gates') return overrides.gates?.() ?? gateData();
      if (url.startsWith('/client/api/campaigns?')) return overrides.page?.(url) ?? page;
      if (url.startsWith('/client/api/episode/')) return overrides.detail?.(url) ?? detail('Beginning');
      throw new Error('Unexpected request ' + url);
    },
    rpc(method, params) {
      calls.push([method, params]);
      if (method === 'tower/index') return overrides.tower?.() ?? tower;
      if (method === 'item_world/index') return overrides.world?.() ?? world;
      if (method === 'gate/unlock') return overrides.unlock?.(params) ?? {};
      throw new Error('Unexpected RPC ' + method);
    },
    toast: (...args) => notices.push(args), onDeckChange: record('deck'), onUpdated: record('updated'),
    onStartStage: record('fight'), onSkipStage: record('skip'), onReadStory: record('story'),
    onStartTower: record('challenge'), onStartItemWorld: record('dive'), ...overrides.deps
  };
  const ui = EndgameUI.mount(root, { mode, boot, config: authentic, ...options, deps });
  return { root, ui, calls, urls, actions, notices };
}

test('browser and CommonJS exports, offline source and default mode', async () => {
  assert.doesNotMatch(source, /https?:\/\/|innerHTML/i);
  const window = {};
  runInNewContext(source, { window });
  assert.equal(typeof window.EndgameUI.mount, 'function');
  assert.deepEqual(Object.keys(EndgameUI), ['mount']);
  const { root, ui, urls } = setup();
  await tick();
  assert.deepEqual(Object.keys(ui).sort(), ['destroy', 'refresh', 'setMode']);
  assert.equal(root.card('wrap').cards('split').length, 1);
  assert.deepEqual(urls.sort(), ['/client/api/campaigns?limit=60&offset=0', '/client/api/gates']);
});

test('deck selection and refresh preserve the focused search and update deck names and session state', async () => {
  const { root, ui, actions } = setup('campaigns', {}, { deckNo: 3, decks: [{ deck_no: 3, name: 'Team' }] });
  const deck = root.find(e => e.tag === 'select');
  assert.equal(deck.value, '3');
  assert.equal(deck.children.length, 10);
  assert.match(deck.text, /Deck 3 – Team.*Deck 10/);
  deck.value = '10';
  deck.on.change();
  assert.deepEqual(actions, [['deck', 10]]);
  const search = root.input('search');
  search.focused = true;
  await search.typeQuery('test');
  await ui.refresh({ deckNo: 2, decks: [{ deck_no: 2, name: 'New' }], hasSession: true });
  assert.equal(deck.value, '2');
  assert.match(root.card('bar').text, /Deck 2 – New.*Active battle session/);
  assert.doesNotMatch(deck.text, /Team/);
  assert.equal(root.input('search'), search);
  assert.ok(search.focused);
  assert.equal(search.value, 'test');
});

test('gate unlock spends the last key, refreshes stages and respects limits even in unlimited mode', async () => {
  let data = gateData();
  const { root, ui, calls, actions, notices, urls } = setup('campaigns', {
    gates: () => data, unlock: () => { data = gateData(0, 1); }
  });
  await tick();
  const unlockAuth = 'Unlock (-1 Key)';
  const unlockFree = 'Unlock (+1 Free)';
  assert.equal(root.cards('gate-card').length, 4);
  assert.match(root.text, /Gate Keys: 1.*Keys Used: 0 \/ 2/);
  assert.ok(root.card('gate-card', 'Gate 4').button(unlockAuth).disabled);
  await root.card('gate-card', 'Gate 2').click('View Stages');
  assert.ok(root.card('gate-card', 'Gate 2').class.includes('active'));
  assert.match(root.card('detail').text, /Trial 2/);
  await root.card('gate-card', 'Gate 2').click(unlockAuth);
  assert.deepEqual(calls, [['gate/unlock', { m_area_id: 502 }]]);
  assert.deepEqual(actions, [['updated']]);
  assert.deepEqual(notices, [['Gate unlocked', 'ok']]);
  assert.equal(urls.filter(u => u.endsWith('/gates')).length, 2);
  assert.ok(root.card('gate-card', 'Gate 2').class.includes('active'));
  assert.match(root.text, /Gate Keys: 0.*Keys Used: 1 \/ 2.*Trial 2/);
  for (const card of root.cards('gate-card')) assert.ok(card.button(unlockAuth).disabled);
  await ui.refresh({ config: unlimited });
  assert.equal(root.button(unlockFree).disabled, false);
  assert.ok(root.card('gate-card', 'Gate 4').button(unlockFree).disabled);
  await root.click('Fight');
  assert.equal(actions.at(-1)[1], data.gates[1].stages[0]);
  await root.click('First');
  assert.ok(!root.card('gate-card', 'Gate 2').class.includes('active'));
});

test('gate writes are single-flight, await parent and gate refresh before toasting', async () => {
  let gateCalls = 0;
  const saved = Promise.withResolvers(), parent = Promise.withResolvers(), refreshed = Promise.withResolvers();
  const { root, ui, calls, notices, urls } = setup('campaigns', {
    gates: () => (++gateCalls === 2 ? refreshed.promise : gateData()),
    unlock: () => saved.promise, deps: { onUpdated: async () => { await parent.promise; await ui.refresh(); } }
  });
  await tick();
  await root.click('First');
  const unlock = root.button('Unlock (-1 Key)');
  const pending = unlock.on.click();
  assert.ok(unlock.disabled && root.button('Fight').disabled);
  await unlock.on.click();
  await root.card('gate-card', 'Gate 2').button('Unlock (-1 Key)').on.click();
  assert.equal(calls.length, 1);
  saved.resolve({});
  await tick();
  assert.deepEqual(notices, []);
  assert.ok(root.button('Fight').disabled);
  parent.resolve();
  await tick();
  assert.deepEqual(notices, []);
  refreshed.resolve(gateData(0, 1));
  await pending;
  assert.deepEqual(notices, [['Gate unlocked', 'ok']]);
  assert.equal(urls.filter(u => u.endsWith('/gates')).length, 2);
  assert.equal(root.button('Fight').disabled, false);
  await unlock.on.click();
  assert.equal(calls.length, 1);
});

test('failed post-unlock gate refresh skips success toast', async () => {
  let gateCalls = 0;
  const { root, notices } = setup('campaigns', {
    gates: () => (++gateCalls === 2 ? Promise.reject(new Error('Refresh failed')) : gateData()),
    unlock: () => ({})
  });
  await tick();
  await root.click('Unlock (-1 Key)');
  assert.deepEqual(notices, [['Refresh failed', 'err']]);
});

test('campaign categories, bounded pages and encoded searches reset offset and preserve focus', async () => {
  const { root, urls } = setup('campaigns');
  await tick();
  assert.match(root.card('cats').text, /All \(61\).*Main \(60\).*Events \(1\)/);
  assert.ok(root.button('Prev').disabled);
  const search = root.input('search');
  search.focused = true;
  await root.click('Next');
  assert.match(urls.at(-1), /limit=60&offset=60$/);
  assert.ok(root.button('Next').disabled);
  assert.match(root.card('pager').text, /61–61 \/ 61/);
  await root.click('Prev');
  assert.match(urls.at(-1), /offset=0$/);
  await root.click('Next');
  await root.click('Events (1)');
  assert.match(urls.at(-1), /offset=0&episode_type=2$/);
  await root.click('Next');
  await search.typeQuery(' A & B ');
  assert.equal(urls.at(-1), '/client/api/campaigns?limit=60&offset=0&episode_type=2&q=A%20%26%20B');
  await root.click('All (61)');
  assert.match(urls.at(-1), /offset=0&q=A%20%26%20B$/);
  assert.equal(root.input('search'), search);
  assert.ok(search.focused);
});

test('stage detail preserves raw levels, combat and story routing, and authentic skip rules', async () => {
  const { root, ui, actions, urls } = setup('campaigns');
  await tick();
  await root.click('First');
  assert.equal(urls.at(-1), '/client/api/episode/10');
  assert.match(root.card('detail').text, /Valley.*Chapter.*A journey.*Proper Lv -.*AP 5.*EXP 100.*Missions 2 \/ 3.*Cleared/);
  for (const name of ['New', 'No skip']) {
    const row = root.card('row', name);
    assert.ok(row.button('Skip ×1').disabled && row.button('Skip ×3').disabled);
    await row.button('Skip ×3').on.click();
    assert.equal(row.button('Fight').disabled, false);
  }
  assert.equal(root.card('row', 'Empty').all(e => e.tag === 'button').length, 0);
  assert.equal(root.card('row', 'Intro').all(e => e.tag === 'button').length, 1);
  for (const label of ['Fight', 'Skip ×1', 'Skip ×3', 'Read Story']) await root.click(label);
  assert.deepEqual(actions, [['fight', battle], ['skip', battle, 1], ['skip', battle, 3], ['story', story]]);
  await ui.refresh({ config: unlimited });
  await root.card('row', 'New').click('Skip ×3');
  await root.card('row', 'No skip').click('Skip ×1');
  await ui.refresh({ hasSession: true });
  for (const label of ['Fight', 'Skip ×1', 'Skip ×3']) assert.ok(root.button(label).disabled);
  assert.equal(root.button('Read Story').disabled, false);
  assert.equal(root.button('Unlock (+1 Free)').disabled, false);
});

test('late campaign searches, episodes and detached stage buttons cannot overwrite newer selections', async () => {
  const slow = Promise.withResolvers(), old = Promise.withResolvers();
  const { root, actions, notices } = setup('campaigns', {
    page: url => url.endsWith('&q=a') ? slow.promise : page,
    detail: url => url.endsWith('/10') ? old.promise : detail('Latest')
  });
  const search = root.input('search');
  const pending = search.typeQuery('a');
  await search.typeQuery('ab');
  slow.resolve({ ...page, episodes: [] });
  await pending;
  const first = root.button('First').on.click();
  await root.click('Second');
  const fight = root.button('Fight');
  old.resolve(detail('Outdated'));
  await first;
  assert.match(root.card('detail').text, /Latest/);
  await root.click('View Stages');
  await fight.on.click();
  assert.deepEqual(actions, []);
  assert.match(root.card('detail').text, /Trial 1/);
  await root.click('Main (60)');
  assert.match(root.card('detail').text, /Select an episode/);
  assert.deepEqual(notices, []);
});

test('search and gate selections invalidate pending episode details and errors', async () => {
  const first = Promise.withResolvers(), second = Promise.withResolvers();
  const { root, notices } = setup('campaigns', { detail: url => url.endsWith('/10') ? first.promise : second.promise });
  await tick();
  const old = root.button('First').on.click();
  await root.input('search').typeQuery('find');
  first.reject(new Error('Stale error'));
  await old;
  assert.deepEqual(notices, []);
  const pending = root.button('Second').on.click();
  await root.click('View Stages');
  second.resolve(detail('Old episode'));
  await pending;
  assert.match(root.card('detail').text, /Trial 1/);
  assert.doesNotMatch(root.text, /Old episode/);
});

test('tower previews show raw levels, formatted HP, nonzero elements, locks and rewards', async () => {
  const { root, ui, actions, calls } = setup('tower');
  await tick();
  assert.deepEqual(calls, [['tower/index', undefined]]);
  assert.match(root.card('bar').text, /Highest Cleared: Floor 50 \/ 140/);
  const card = root.card('floor', 'Summit');
  assert.match(card.text, /Floor #51.*Proper Lv 修羅Lv.1.*Moth.*Lv 12.*HP 1,234,567.*Potion ×2.*Rarity 3/);
  assert.equal(card.cards('boss').length, 1);
  assert.deepEqual(card.cards('weak').map(e => e.text), ['Fire -25%', 'Star -5%']);
  assert.equal(card.card('resist').text, 'Wind 50%');
  assert.doesNotMatch(card.text, /Water/);
  assert.equal(root.card('floor', 'Hill').card('clear').text, 'Cleared');
  assert.equal(root.card('floor', 'Hill').cards('reward').length, 0);
  const locked = root.card('floor', 'Peak');
  assert.equal(locked.card('locked').text, 'Locked');
  assert.ok(locked.button('Challenge Floor').disabled);
  await locked.button('Challenge Floor').on.click();
  await card.click('Challenge Floor');
  assert.deepEqual(actions, [['challenge', tower.floors[1]]]);
  await ui.refresh({ hasSession: true, boot: { items: { 1: { name: 'Elixir' } } } });
  assert.match(root.text, /Elixir/);
  for (const row of root.cards('floor')) assert.ok(row.button('Challenge Floor').disabled);
});

test('tower resolves every supported reward type and uses descriptive fallbacks', async () => {
  const floors = [1, 2, 3, 4, 6, 8, 9, 10].map(id => floor(id, 'Test', 1, id));
  const { root } = setup('tower', { tower: () => ({ ...tower, floors }) });
  await tick();
  assert.deepEqual(root.cards('reward').map(row => row.text.split(' ×')[0]),
    ['Potion', 'Hero', 'Blade', 'Shield', 'Home customization #6', 'Tutor', 'Memory #9', 'Award #10']);
});

test('tower filters and floor number, name and enemy searches use the loaded index', async () => {
  const { root, ui, calls } = setup('tower');
  await tick();
  const search = root.input('search');
  search.focused = true;
  for (const [label, expected] of [['Unlocked', [50, 51]], ['Boss & Milestone', [51, 52]],
    ['Uncleared', [51, 52]], ['All', [50, 51, 52]]]) {
    await root.click(label);
    assert.deepEqual(root.cards('floor').map(e => Number(e.text.match(/#(\d+)/)[1])), expected);
  }
  for (const q of ['51', '#51', 'suMMit', 'MOTH']) {
    search.typeQuery(q);
    assert.equal(root.cards('floor').length, 1);
    assert.match(root.card('floor').text, /Summit/);
  }
  assert.equal(calls.length, 1);
  await ui.refresh();
  assert.equal(search, root.input('search'));
  assert.ok(search.focused);
  assert.equal(root.cards('floor').length, 1);
});

test('Item World displays rarity boundaries, icon fallback, stats, overlapping IDs and disabled dives', async () => {
  const { root, ui, actions, calls } = setup('item_world');
  await tick();
  assert.deepEqual(calls, [['item_world/index', undefined]]);
  const sword = root.card('gear', 'Sword');
  assert.match(sword.text, /Sword #4.*HP 12,000 · ATK 50 · DEF 10 · INT 21 · RES 3 · SPD 7.*Weapon.*Rank 12.*Rarity 39 · Common.*Lv 9\/30/);
  assert.equal(sword.card('icon').id, 30);
  const vest = root.card('gear', 'Vest');
  assert.match(vest.text, /Armor.*Rank 33.*Rarity 70 · Legendary.*Next Floor 10/);
  assert.equal(vest.card('boss').text, 'General');
  assert.equal(vest.card('icon').id, 4);
  assert.equal(vest.card('icon').kind, 'equipment');
  assert.equal(vest.card('icon').alt, 'Vest');
  for (const name of ['Spear', 'Ring']) {
    const row = root.card('gear', name);
    assert.match(row.text, /Rare/);
    assert.ok(row.button('Dive Floor').disabled);
    await row.button('Dive Floor').on.click();
  }
  assert.equal(root.card('gear', 'Spear').card('clear').text, 'All Clear');
  await vest.click('Dive Floor 10');
  assert.deepEqual(actions, [['dive', world.equipments[0]]]);
  await ui.refresh({ hasSession: true });
  assert.ok(root.button('Dive Floor 10').disabled);
});

test('Item World combines kind, boss, hide cleared, name, ID and rank filters across refresh', async () => {
  const { root, ui } = setup('item_world');
  await tick();
  const search = root.input('search'), hide = root.input('checkbox');
  search.focused = true;
  const names = () => root.cards('gear').map(row => row.card('icon').alt);
  await root.click('Weapons');
  assert.deepEqual(names(), ['Sword', 'Spear']);
  hide.checked = true;
  hide.on.change();
  assert.deepEqual(names(), ['Sword']);
  await root.click('Armor');
  assert.deepEqual(names(), ['Vest', 'Ring']);
  await root.click('Boss Ready');
  assert.deepEqual(names(), ['Vest']);
  await root.click('All');
  search.typeQuery('#4');
  assert.deepEqual(names(), ['Sword', 'Vest']);
  search.typeQuery('rank 33');
  assert.deepEqual(names(), ['Vest']);
  search.typeQuery('sPEar');
  assert.equal(root.cards('empty').length, 1);
  hide.checked = false;
  hide.on.change();
  await ui.refresh({ deckNo: 4 });
  assert.deepEqual(names(), ['Spear']);
  assert.equal(search, root.input('search'));
  assert.ok(search.focused);
});

test('pending index uses current filters and ignores older refresh and mode requests', async () => {
  const first = Promise.withResolvers(), second = Promise.withResolvers(), third = Promise.withResolvers();
  const loads = [first, second, third];
  const { root, ui, notices, calls } = setup('tower', { tower: () => loads.shift().promise });
  const oldSearch = root.input('search');
  const fresh = ui.refresh();
  oldSearch.typeQuery('moth');
  await root.click('Boss & Milestone');
  second.resolve(tower);
  await fresh;
  first.resolve({ ...tower, floors: [] });
  await tick();
  assert.equal(root.cards('floor').length, 1);
  assert.match(root.card('floor').text, /Summit/);
  const stale = root.button('Challenge Floor');
  const pending = ui.refresh();
  await ui.setMode('item_world');
  oldSearch.typeQuery('ring');
  await stale.on.click();
  third.reject(new Error('Old mode'));
  await pending;
  assert.equal(root.cards('gear').length, 4);
  assert.deepEqual(notices, []);
  assert.equal(calls.length, 4);
});

test('busy blocks reentry across local rendering, then failures release only eligible actions', async () => {
  const pending = Promise.withResolvers();
  let count = 0;
  const { root, notices } = setup('tower', { deps: { onStartTower: () => { count++; return pending.promise; } } });
  await tick();
  const challenge = root.button('Challenge Floor');
  const attempt = challenge.on.click();
  await challenge.on.click();
  await root.card('floor', 'Summit').button('Challenge Floor').on.click();
  assert.equal(count, 1);
  pending.reject(new Error('Cannot challenge'));
  await attempt;
  assert.deepEqual(notices, [['Cannot challenge', 'err']]);
  assert.equal(challenge.disabled, false);
  assert.ok(root.card('floor', 'Peak').button('Challenge Floor').disabled);
  const next = Promise.withResolvers();
  const other = setup('item_world', { deps: { onStartItemWorld: () => next.promise } });
  await tick();
  const dive = other.root.button('Dive Floor 10').on.click();
  await other.root.click('Armor');
  assert.ok(other.root.button('Dive Floor 10').disabled);
  next.resolve();
  await dive;
  assert.equal(other.root.button('Dive Floor 10').disabled, false);
  assert.ok(other.root.button('Dive Floor').disabled);
});

test('independent gate error supports retry and failed writes never report success', async () => {
  let fail = true;
  const { root, notices, actions } = setup('campaigns', {
    gates: () => { if (fail) throw new Error('Cannot load gates'); return gateData(); },
    unlock: () => Promise.reject(new Error('Key spent'))
  });
  await tick();
  assert.match(root.card('error').text, /Cannot load gates/);
  await root.click('First');
  fail = false;
  await root.click('Retry');
  assert.match(root.card('detail').text, /Beginning/);
  await root.click('Unlock (-1 Key)');
  assert.equal(root.button('Unlock (-1 Key)').disabled, false);
  assert.deepEqual(notices, [['Cannot load gates', 'err'], ['Key spent', 'err']]);
  assert.deepEqual(actions, []);
});

test('destroy drops pending reads, writes and detached events without touching the replacement screen', async () => {
  const read = Promise.withResolvers(), write = Promise.withResolvers();
  const { root, ui, actions, calls, urls, notices } = setup('campaigns', {
    detail: () => read.promise, unlock: () => write.promise
  });
  await tick();
  const search = root.input('search'), deck = root.find(e => e.tag === 'select');
  const pending = root.button('First').on.click();
  const save = root.button('Unlock (-1 Key)').on.click();
  ui.destroy();
  assert.equal(root.text, '');
  root.replaceChildren('Replacement');
  ui.destroy();
  await ui.refresh();
  await ui.setMode('tower');
  search.typeQuery('late');
  deck.on.change();
  read.reject(new Error('Gone'));
  write.resolve({});
  await Promise.all([pending, save]);
  assert.equal(root.text, 'Replacement');
  assert.deepEqual(notices, []);
  assert.deepEqual(actions, []);
  assert.equal(urls.length, 3);
  assert.equal(calls.length, 1);
});
