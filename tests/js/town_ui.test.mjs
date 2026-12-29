import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import TownUI from '../../client/town_ui.js';

const source = readFileSync(new URL('../../client/town_ui.js', import.meta.url), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

class Element {
  constructor(tag, props, ...children) {
    this.tag = tag;
    this.disabled = false;
    this.checked = false;
    Object.assign(this, props);
    this.replaceChildren(...children.flat(Infinity).filter(c => c != null && c !== false));
  }
  replaceChildren(...children) {
    for (const child of this.children || []) if (child instanceof Element) child.parent = null;
    this.children = children;
    for (const child of children) if (child instanceof Element) child.parent = this;
  }
  remove() {
    if (this.parent) this.parent.replaceChildren(...this.parent.children.filter(c => c !== this));
  }
  get text() {
    return this.children.map(c => c instanceof Element ? c.text : String(c)).join(' ');
  }
  all(match) {
    return [ ...(match(this) ? [this] : []),
      ...this.children.flatMap(c => c instanceof Element ? c.all(match) : []) ];
  }
  find(match) {
    const result = this.all(match)[0];
    assert.ok(result, 'No match for ' + match + ' in ' + this.text);
    return result;
  }
  button(label) { return this.find(e => e.tag === 'button' && e.text === label); }
  input(type) { return this.find(e => e.tag === 'input' && e.type === type); }
  row(text) { return this.find(e => /^town-(row|card)\b/.test(e.class) && e.text.includes(text)); }
  async click(label) {
    const btn = this.button(label);
    assert.ok(!btn.disabled, label + ' disabled');
    await btn.on.click();
    await tick();
  }
}
const h = (...args) => new Element(...args);
const boot = {
  items: { 1: { name: 'Potion' } }, characters: { 2: { name: 'Hero' } },
  weapons: { 3: { name: 'Blade' } }, equipments: { 4: { name: 'Shield' } },
  innocents: { 8: { name: 'Tutor' } }
};
const weapon = (id, extra) => ({ id, m_weapon_id: 3, lv: 1, lv_max: 10, atk: 40, ...extra });
const armor = (id, extra) => ({ id, m_equipment_id: 4, lv: 2, lv_max: 10, ...extra });
const innocent = (id, extra) => ({ id, m_innocent_id: 8, effect_rank: 2, effect_values: [12, 5],
  place: 0, place_id: 0, place_no: 0, ...extra });
const gift = type => ({ id: type + 10, present_type: type, present_id: type, present_num: 2,
  present_rarity: 1, message: 'Gift ' + type });
const shop = { shop_rank: 4, hl: 500,
  weapons: [{ id: 3, name: 'Blade', icon_no: 31, item_rank: 4, atk_min: 40, price: 100 }],
  equipments: [{ id: 4, name: 'Shield', icon_no: 41, item_rank: 2, price: 600 }],
  items: [{ id: 1, name: 'Potion', icon_no: 11, price: 10, description: 'Restores AP' }] };

function setup(initialSubtab, handlers = {}, opts = {}, overrides = {}) {
  const root = h('main', {}), calls = [], urls = [], notices = [], modals = [], updates = [];
  const deps = {
    h, img: (kind, id, cls, alt) => h('img', { kind, id, class: cls, alt }),
    rpc(method, params) {
      calls.push([method, params]);
      const result = handlers[method];
      return typeof result === 'function' ? result(params) : result ?? {};
    },
    getJSON(url) { urls.push(url); return handlers.get(url); },
    toast: (...args) => notices.push(args), openModal: modal => modals.push(modal),
    onUpdated: async () => { updates.push(true); },
    ...overrides
  };
  const ui = TownUI.mount(root, { boot, initialSubtab, ...opts, deps });
  const writes = () => calls.filter(([method]) => !method.endsWith('/index'));
  return { root, ui, calls, urls, notices, modals, updates, writes };
}

test('offline source and browser and Node exports', () => {
  assert.doesNotMatch(source, /https?:\/\/|innerHTML/i);
  const window = {};
  runInNewContext(source, { window });
  assert.equal(typeof window.TownUI.mount, 'function');
  assert.equal(typeof TownUI.mount, 'function');
});

test('out-of-order loads, detached actions and destroy cannot affect the current view', async () => {
  const slow = Promise.withResolvers(), late = Promise.withResolvers();
  const { root, ui, notices, writes } = setup('presents', {
    'present/index': slow.promise, 'shop/index': shop, 'hospital/index': late.promise
  });
  await root.click('Rosen Queen Shop');
  const stale = root.button('Buy');
  slow.resolve({ t_presents: [gift(1)] });
  await tick();
  assert.match(root.text, /Blade/);
  assert.doesNotMatch(root.text, /Gift 1/);
  const pending = ui.setSubtab('hospital');
  await stale.on.click();
  const loading = root.text;
  ui.destroy();
  ui.destroy();
  root.replaceChildren('New view');
  late.reject(new Error('old load'));
  await pending;
  await ui.setSubtab('shop');
  await ui.refresh({});
  assert.match(loading, /Loading/);
  assert.equal(root.text, 'New view');
  assert.deepEqual(notices, []);
  assert.deepEqual(writes(), []);
});

test('presents resolve names and exclude unsupported gifts from both claim paths', async () => {
  const { root, writes, updates, notices, ui } = setup('presents', {
    'present/index': { t_presents: [1, 2, 3, 4, 5, 6, 8, 9, 10, 99].map(gift) }
  });
  await tick();
  for (const name of ['Potion', 'Hero', 'Blade', 'Shield', 'Tutor']) assert.ok(root.text.includes(name));
  const unsupported = root.row('Gift 5');
  assert.match(unsupported.text, /Unsupported/);
  assert.equal(unsupported.button('Claim').disabled, true);
  await unsupported.button('Claim').on.click();
  await root.row('Hero').click('Claim');
  await root.click('Claim All');
  assert.deepEqual(writes(), [
    ['present/receive', { receive_ids: [12] }],
    ['present/receive', { receive_ids: [11, 12, 13, 14, 16, 18, 19, 20] }]
  ]);
  assert.equal(updates.length, 2);
  assert.deepEqual(notices.map(n => n[1]), ['ok', 'ok']);
  await ui.refresh({ boot: { items: { 1: { name: '<b>text</b>' } } } });
  assert.match(root.text, /<b>text<\/b>/);
  assert.equal(root.all(e => e.tag === 'b').length, 0);
});

test('writes are single-flight, await parent updates, and stop after destroy', async () => {
  const update = Promise.withResolvers(), saved = Promise.withResolvers();
  const { root, ui, writes, notices, calls } = setup('presents', {
    'present/index': { t_presents: [gift(1)] }, 'present/receive': () => saved.promise
  }, {}, { onUpdated: () => update.promise });
  await tick();
  const claim = root.button('Claim');
  const pending = claim.on.click();
  await claim.on.click();
  await root.button('Claim All').on.click();
  assert.equal(writes().length, 1);
  saved.resolve({});
  await tick();
  assert.equal(calls.length, 2);
  assert.deepEqual(notices, []);
  ui.destroy();
  update.resolve();
  await pending;
  assert.equal(root.text, '');
  assert.equal(calls.length, 2);
  assert.deepEqual(notices, []);
});

test('failed loads can retry and failed actions unlock without reporting success', async () => {
  let fail = true;
  const gifts = [gift(5)];
  const { root, notices, updates, ui } = setup('presents', {
    'present/index': () => {
      if (fail) throw new Error('Cannot load');
      return { t_presents: gifts };
    },
    'present/receive': () => Promise.reject(new Error('Cannot claim'))
  });
  fail = false;
  await root.click('Retry');
  assert.ok(root.button('Claim All').disabled);
  gifts.push(gift(1));
  await ui.refresh();
  await root.row('Potion').click('Claim');
  assert.equal(root.row('Potion').button('Claim').disabled, false);
  assert.deepEqual(notices, [['Cannot load', 'err'], ['Cannot claim', 'err']]);
  assert.equal(updates.length, 0);
});

test('a parent refresh after a write replaces the inventory without a duplicate request', async () => {
  const { root, ui, calls } = setup('shop', { 'shop/index': shop }, { weapons: [weapon(1)] }, {
    confirmModal: async () => true,
    onUpdated: async () => ui.refresh({ weapons: [] })
  });
  await root.click('Sell Gear');
  const before = calls.length;
  await root.click('Sell');
  assert.doesNotMatch(root.text, /Blade/);
  assert.match(root.text, /No matching gear/);
  assert.deepEqual(calls.slice(before), [
    ['shop/sell_gear', { kind: 'weapon', ids: [1] }], ['shop/index', { q: '', limit: 200 }]
  ]);
});

test('a delayed sale confirmation cannot sell gear after leaving the tab', async () => {
  const confirmation = Promise.withResolvers();
  const { root, writes } = setup('shop', { 'shop/index': shop }, { weapons: [weapon(1)] }, {
    confirmModal: () => confirmation.promise
  });
  await root.click('Sell Gear');
  const pending = root.button('Sell').on.click();
  await root.click('Gear & Innocents');
  confirmation.resolve(true);
  await pending;
  assert.deepEqual(writes(), []);
  assert.match(root.text, /Innocent Warehouse/);
});

test('a failed purchase preserves the current quantity and balance checks', async () => {
  const purchase = Promise.withResolvers();
  const { root, writes } = setup('shop', { 'shop/index': shop, 'shop/buy': purchase.promise });
  await tick();
  const pending = root.button('Buy').on.click();
  const qty = root.input('number');
  qty.value = '6';
  qty.on.input();
  purchase.reject(new Error('Sale ended'));
  await pending;
  assert.ok(root.button('Buy').disabled);
  await root.button('Buy').on.click();
  assert.equal(writes().length, 1);
  qty.value = '1';
  qty.on.input();
  assert.equal(root.button('Buy').disabled, false);
});

test('shop search keeps focus, ignores old results and enforces quantities and balance', async () => {
  const old = Promise.withResolvers();
  const { root, calls, writes } = setup('shop', {
    'shop/index': ({ q }) => q === 'B' ? old.promise : shop
  });
  await tick();
  const search = root.input('search');
  search.value = 'B';
  const pending = search.on.input();
  search.value = 'Bl';
  await search.on.input();
  old.resolve({ ...shop, weapons: [] });
  await pending;
  assert.equal(search, root.input('search'));
  assert.deepEqual(calls.at(-1), ['shop/index', { q: 'Bl', limit: 200 }]);
  assert.match(root.text, /Customer Rank 4.*HL 500.*Rank 4.*ATK 40/);
  assert.equal(root.find(e => e.tag === 'img').id, 31);
  const qty = root.input('number');
  assert.equal(qty.max, 10);
  for (const n of [0, 1.5, 6, 11]) {
    qty.value = String(n);
    qty.on.input();
    assert.ok(root.button('Buy').disabled);
  }
  qty.value = '5';
  qty.on.change();
  await root.click('Buy');
  await root.click('Armor');
  assert.ok(root.button('Buy').disabled);
  await root.click('Items');
  assert.equal(root.input('number').max, 50);
  assert.match(root.text, /Restores AP/);
  await root.click('Buy');
  assert.deepEqual(writes(), [
    ['shop/buy', { kind: 'weapon', id: 3, num: 5 }],
    ['shop/buy', { kind: 'item', id: 1, num: 1 }]
  ]);
});

test('sell gear respects locks, assignments and all socket codes without conflating gear IDs', async () => {
  const { root, writes } = setup('shop', { 'shop/index': shop }, {
    weapons: [weapon(1, { lock_flg: 1 }), weapon(2, { set_chara_id: 9 }), weapon(3), weapon(4), weapon(5)],
    equips: [armor(3), armor(5), armor(6)],
    innocents: [1, 3, 2, 4].map((place, n) => innocent(n, { place, place_id: n + 3, place_no: 1 }))
  });
  await root.click('Sell Gear');
  for (const [title, reason] of [['Blade #1', 'Locked'], ['Blade #2', 'Equipped'], ['Blade #3', 'Socketed'],
    ['Blade #4', 'Socketed'], ['Shield #5', 'Socketed'], ['Shield #6', 'Socketed']]) {
    assert.ok(root.row(title).text.includes(reason));
    assert.ok(root.row(title).button('Sell').disabled);
  }
  await root.row('Shield #3').click('Sell');
  await root.row('Blade #5').click('Sell');
  assert.deepEqual(writes(), [
    ['shop/sell_gear', { kind: 'equipment', ids: [3] }], ['shop/sell_gear', { kind: 'weapon', ids: [5] }]
  ]);
});

test('workshop upgrades and toggles use instance IDs and refresh preserves the tab', async () => {
  const { root, writes, ui } = setup('workshop', {}, {
    weapons: [weapon(15)], equips: [armor(9, { lv: 10, lock_flg: 1, innocent_auto_obey_flg: 1 })]
  });
  assert.match(root.text, /Lv 1 \/ 10.*ATK 40/);
  assert.ok(root.row('Shield').button('Level +10').disabled);
  await root.click('Level +1');
  await root.click('Level +10');
  await root.click('Lock');
  await root.click('Unlock');
  await root.row('Shield').click('Auto-Obey');
  assert.deepEqual(writes(), [
    ['equipment/level_up', { kind: 'weapon', id: 15, steps: 1 }],
    ['equipment/level_up', { kind: 'weapon', id: 15, steps: 10 }],
    ['player/update_equip_detail', { equip_type: 1, t_equip_id: 15, lock_flg: 1 }],
    ['player/update_equip_detail', { equip_type: 2, t_equip_id: 9, lock_flg: 0 }],
    ['player/update_equip_detail', { equip_type: 2, t_equip_id: 9, innocent_auto_obey_flg: 0 }]
  ]);
  await ui.refresh({ weapons: [weapon(15, { lv: 10 })], equips: [], initialSubtab: 'shop' });
  assert.ok(root.button('Level +1').disabled);
  assert.doesNotMatch(root.text, /Shield/);
});

test('warehouse picks the first free slot, guards locks and handles remove and sell', async () => {
  const { root, writes, ui } = setup('workshop', {}, {
    weapons: [weapon(7)], equips: [armor(7)], innocents: [
      innocent(1), innocent(2, { place: 1, place_id: 7, place_no: 1 }),
      innocent(3, { place: 3, place_id: 7, place_no: 3 }), innocent(4, { lock_flg: 1 })
    ]
  });
  assert.ok(root.row('Tutor #4').button('Sell').disabled);
  assert.ok(root.row('Tutor #4').button('Socket').disabled);
  await root.row('Tutor #1').click('Socket');
  const target = root.row('Tutor #1').find(e => e.tag === 'select');
  target.value = target.find(e => e.text.includes('Shield') && e.tag === 'option').value;
  target.on.change();
  await root.row('Tutor #1').click('Socket');
  await root.row('Tutor #2').click('Remove');
  await root.row('Tutor #1').click('Sell');
  assert.deepEqual(writes(), [
    ['innocent/replace', { change_innocent_list: [{ t_innocent_id: 1, place: 1, place_id: 7, place_no: 2 }] }],
    ['innocent/replace', { change_innocent_list: [{ t_innocent_id: 1, place: 2, place_id: 7, place_no: 1 }] }],
    ['innocent/remove', { t_innocent_ids: [2] }], ['innocent/sell', { t_innocent_ids: [1] }]
  ]);
  await ui.refresh({ equips: [], innocents: [innocent(1), ...Array.from({ length: 10 }, (_, n) =>
    innocent(n + 2, { place: 1, place_id: 7, place_no: n + 1 }))] });
  assert.ok(root.row('Tutor #1').button('Socket').disabled);
});

test('hospital renders counters and restricts claims to ready milestones', async () => {
  const data = { act: 6, act_max: 20, record: { damage_taken_total: 222, killed_character_total: 3, defeat_total: 1 },
    milestones: ['First', 'Second', 'Third'].map((title, i) => ({ title, id: i + 1, progress: 3,
      condition_num: i + 2, eligible: i < 2, claimed: i === 0, reward: gift(1) })) };
  const { root, writes, ui } = setup('hospital', { 'hospital/index': data });
  await tick();
  assert.match(root.text, /AP 6\/20.*Damage Taken 222.*Allies KO'd 3.*Defeats 1/);
  assert.match(root.row('Second').text, /3 \/ 3.*Potion.*Ready/);
  assert.ok(root.row('First').button('Claim').disabled);
  assert.ok(root.row('Third').button('Claim').disabled);
  await root.click('Heal AP');
  await root.row('Second').click('Claim');
  await root.click('Claim All Ready');
  assert.deepEqual(writes(), [
    ['hospital/heal_ap', undefined], ['hospital/claim', { m_hospital_id: 2 }], ['hospital/claim', { claim_all: true }]
  ]);
  data.milestones[1].claimed = true;
  await ui.refresh();
  assert.ok(root.button('Claim All Ready').disabled);
});

test('assembly recharge, repeatable and one-time bills, bribes and senator results', async () => {
  const votes = ['One', 'Two', 'Three', 'Four', 'Five'].map((name, i) => ({ name, vote: i < 3 ? 'aye' : 'nay' }));
  const { root, modals, writes } = setup('assembly', {
    'agenda/index': { agenda_point: 80, shop_rank: 2, act_max: 12,
      active_boosts: [{ boost_title: 'Extra EXP', close_at: '12:45' }],
      bills: [
        { title: 'Bigger shop', id: 1, point: 30, base_rate: 80, available: true, passed: true, agenda_type: 2 },
        { title: 'More AP', id: 2, point: 30, base_rate: 80, available: false, passed: false, agenda_type: 8 },
        { title: 'Boost', id: 3, point: 30, base_rate: 80, available: true, passed: false, agenda_type: 7 },
        { title: 'New BG', id: 4, point: 30, base_rate: 80, available: true, passed: false, unlocked: true, agenda_type: 4 }
      ] },
    'agenda/pass': ({ bribe }) => ({ passed: true, rate: bribe ? 100 : 80, effect: 'Boost active', votes })
  });
  await tick();
  assert.match(root.text, /Extra EXP.*12:45/);
  assert.ok(root.row('Bigger shop').button('Propose').disabled);
  assert.ok(root.row('More AP').button('Propose + Bribe').disabled);
  assert.ok(root.row('New BG').button('Propose').disabled);
  assert.ok(root.row('New BG').button('Propose + Bribe').disabled);
  assert.match(root.row('New BG').text, /Unlocked/);
  assert.ok(!root.button('Recharge Points').disabled);
  await root.click('Recharge Points');
  await root.row('Boost').click('Propose');
  await root.row('Boost').click('Propose + Bribe');
  assert.deepEqual(writes(), [
    ['agenda/recharge', undefined], ['agenda/pass', { m_agenda_id: 3, bribe: false }],
    ['agenda/pass', { m_agenda_id: 3, bribe: true }]
  ]);
  assert.equal(modals.length, 2);
  assert.match(modals[0].body.text, /Passed.*80%.*One Aye.*Two Aye.*Three Aye.*Four Nay.*Five Nay/);
  assert.match(root.text, /Passed.*100%.*Boost active/);
  const full = setup('assembly', {
    'agenda/index': { agenda_point: 100, shop_rank: 1, act_max: 10, active_boosts: [], bills: [] }
  });
  await tick();
  assert.ok(full.root.button('Recharge Points').disabled);
});

test('customize previews local music and applies only available inactive choices', async () => {
  const played = [];
  const { root, urls, writes } = setup('customize', {
    get: () => ({ home_bg_image_id: 1, home_bg_music_id: 5,
      backgrounds: [{ id: 1, name: 'Home', unlocked: true, file_name: '11' },
        { id: 2, name: 'Fort', unlocked: false }, { id: 3, name: 'Lake', unlocked: true, file_name: '33' }],
      bgms: [{ id: 4, name: 'Tune', unlocked: true, file_name: 'track01' },
        { id: 5, name: 'March', unlocked: true }, { id: 6, name: 'Theme', unlocked: false }] })
  }, {}, { audio: { playBgm: file => played.push(file) } });
  await tick();
  assert.equal(urls[0], '/client/api/town/customize');
  for (const name of ['Home', 'Fort', 'March', 'Theme']) assert.ok(root.row(name).button('Apply').disabled);
  assert.ok(root.row('Theme').button('Preview').disabled);
  assert.equal(root.row('Lake').find(e => e.tag === 'img').id, '33');
  await root.row('Tune').click('Preview');
  assert.deepEqual(played, ['track01']);
  await root.row('Tune').click('Apply');
  await root.row('Lake').click('Apply');
  assert.deepEqual(writes(), [
    ['player/update_home_customize', { home_bg_music_id: 4 }],
    ['player/update_home_customize', { home_bg_image_id: 3 }]
  ]);
});

test('codex uses plural kinds, encoded search, owned filter and bounded pages', async () => {
  const { root, urls } = setup('codex', { get: () => ({
    counts: { characters: { owned: 1, total: 2 }, weapons: { owned: 3, total: 4 }, equipments: { owned: 5, total: 6 } },
    total: 61, entries: [{ name: 'Hero', id: 2, owned: true }, { name: 'Mystery', id: 9, owned: false }]
  }) });
  await tick();
  assert.equal(urls[0], '/client/api/codex?kind=characters&q=&owned_only=0&limit=60&offset=0');
  assert.match(root.text, /Characters 1\/2.*Weapons 3\/4.*Equipment 5\/6/);
  assert.equal(root.row('Hero').find(e => e.tag === 'img').kind, 'face');
  assert.match(root.row('Mystery').class, /town-missing/);
  assert.ok(root.button('Prev').disabled);
  await root.click('Weapons');
  await root.click('Next');
  assert.match(urls.at(-1), /kind=weapons.*offset=60$/);
  assert.ok(root.button('Next').disabled);
  await root.click('Prev');
  assert.match(urls.at(-1), /offset=0$/);
  await root.click('Next');
  const checkbox = root.input('checkbox');
  checkbox.checked = true;
  await checkbox.on.change();
  assert.match(urls.at(-1), /owned_only=1.*offset=0$/);
  const search = root.input('search');
  search.value = 'A & B';
  await search.on.input();
  await root.click('Equipment');
  assert.equal(urls.at(-1), '/client/api/codex?kind=equipments&q=A%20%26%20B&owned_only=1&limit=60&offset=0');
});
