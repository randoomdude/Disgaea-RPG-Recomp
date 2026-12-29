import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import ProgressionUI from '../../client/progression_ui.js';

const source = readFileSync(new URL('../../client/progression_ui.js', import.meta.url), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.listeners = {};
    this.disabled = this.checked = false;
    this.className = this.text = '';
  }
  appendChild(child) { this.children.push(child); }
  replaceChildren(...kids) { this.children = kids; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  emit(name) { return this.listeners[name]?.({ target: this }); }
  click() {
    if (this.disabled) return;
    if (this.type === 'checkbox') {
      this.checked = !this.checked;
      this.emit('change');
    }
    return this.emit('click');
  }
  get textContent() {
    return [this.text, ...this.children.map(child => child.textContent ?? child)].join(' ').trim();
  }
}

function h(tag, props, ...kids) {
  const el = new Element(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (key === 'on') {
      for (const [event, listener] of Object.entries(value)) el.addEventListener(event, listener);
    } else el[key === 'class' ? 'className' : key] = value;
  }
  for (const kid of kids.flat(Infinity)) if (kid != null && kid !== false) el.appendChild(kid);
  if (tag === 'select') el.value = (el.children.find(opt => opt.selected) || el.children[0]).value;
  return el;
}

function all(el, selector) {
  if (!(el instanceof Element)) return [];
  const match = selector.startsWith('.') ? el.className.split(' ').includes(selector.slice(1)) : el.tag === selector;
  return [...(match ? [el] : []), ...el.children.flatMap(child => all(child, selector))];
}
function button(root, label) {
  const el = all(root, 'button').find(b => b.text === label);
  assert.ok(el, 'Missing button ' + label);
  return el;
}
function rank(root, name) {
  const el = all(root, '.prog-row').find(r => all(r, 'strong')[0]?.text === name);
  assert.ok(el, 'Missing rank ' + name);
  return el;
}

const authentic = { gacha: { mode: 'authentic' } };
function fixture(character = {}) {
  return {
    character: {
      id: 42, lv: 37, exp: 901, rebirth_num: 2, mana: 120, mana_used: 40, mana_reset_count: 1,
      rarity: 2, lock_flg: 0, mana_rank_atk: 2, mana_rank_spd: 1, weapon_mastery_rank_1: 3,
      m_command_id_1: 71, m_command_id_2: 0, m_command_id_3: 72, m_command_id_4: 0, ...character
    },
    lv_cap: 300, base_rare: 2, character_type: 1,
    retrofits: Array.from({ length: 20 }, (_, i) => ({
      id: 400 + i, order_no: i + 1, retrofit_type: i < 2 ? i + 1 : 3, retrofit_value: 5,
      unlocked: i < 2, label: ['Command', 'Sub-evility'][i] || 'All stats except SPD',
      command_name: i === 0 ? 'Spin' : '', evility_name: i === 1 ? 'Guard' : ''
    })),
    evilities: Array.from({ length: 4 }, (_, slot) => ({
      slot, id: 80 + slot, unlocked: slot < 2, name: 'Trait ' + slot, description: 'Effect ' + slot
    })),
    mana_ranks: Array.from({ length: 30 }, (_, i) => ({
      mana_rank: i + 1, need_mana: (i + 1) * 10, up_param: (i + 1) * 2, up_spd: 0,
      need_super_mana_potion: i >= 20 ? 1 : 0
    })),
    wm_ranks: Array.from({ length: 50 }, (_, i) => ({
      rank: i + 1, character_type: 1, max_lv: i + 1, need_mana: (i + 1) * 20
    })),
    learned_commands: [
      { m_command_id: 71, name: 'Spin', lv: 46, description: '<strong>Hit</strong>' },
      { m_command_id: 72, name: 'Slash', lv: 50, description: 'Cut' }
    ]
  };
}

function setup({ root = h('div'), data = fixture(), deps = {}, ...opts } = {}) {
  const log = { paths: [], calls: [], toasts: [], prompts: [], updates: 0 };
  const api = ProgressionUI.mount(root, {
    char: data.character, ...opts,
    deps: {
      h,
      getJSON: async path => { log.paths.push(path); return data; },
      rpc: async (method, params) => { log.calls.push([method, params]); return {}; },
      onUpdated: () => { log.updates++; },
      toast: (...args) => log.toasts.push(args),
      confirmModal: async (...args) => { log.prompts.push(args); return true; },
      ...deps
    }
  });
  return { root, api, log, data, click: label => button(root, label).click() };
}

test('exports the browser and CommonJS API and uses only offline, text-safe helpers', () => {
  assert.doesNotMatch(source, /https?:\/\/|innerHTML/i);
  const browser = {};
  vm.runInNewContext(source, browser);
  assert.equal(typeof browser.ProgressionUI.mount, 'function');
  assert.equal(typeof ProgressionUI.mount, 'function');
});

test('a remount owns the container even when the previous request finishes last', async () => {
  const pending = deferred();
  const paths = [];
  const old = setup({ char: { id: 'a/b ?' }, deps: { getJSON(path) { paths.push(path); return pending.promise; } } });
  assert.deepEqual(paths, ['/client/api/progression/a%2Fb%20%3F']);
  const next = setup({ root: old.root, data: fixture({ id: 93, lv: 77 }) });
  await tick();
  assert.deepEqual(next.log.paths, ['/client/api/progression/93']);
  const rendered = next.root.children[0];
  pending.resolve(fixture());
  await tick();
  old.api.destroy();
  old.api.setSubtab('skills');
  assert.equal(next.root.children[0], rendered);
  assert.match(next.root.textContent, /Lv 77 \/ Cap 300/);
});

test('destroy suppresses a pending load error and disables old handlers', async () => {
  const pending = deferred();
  const { root, api, log } = setup({ deps: { getJSON: () => pending.promise } });
  const nav = button(root, 'Skills');
  api.destroy();
  nav.click();
  pending.reject(new Error('Late failure'));
  await tick();
  assert.deepEqual(root.children, []);
  assert.deepEqual(log.toasts, []);
});

test('loading failure can be retried and the chosen tab survives the request', async () => {
  let attempt = 0;
  const root = h('div');
  root.replaceChildren = undefined;
  const { api, log, click } = setup({ root, deps: { getJSON: async () => {
    if (++attempt === 1) throw new Error('Unavailable');
    return fixture();
  } } });
  api.setSubtab('skills');
  await tick();
  assert.match(log.toasts[0][0], /Unavailable/);
  await click('Retry');
  assert.equal(all(root, 'select').length, 4);
  assert.equal(root.children.length, 1);
  api.destroy();
  assert.equal(root.children.length, 0);
});

test('train shows progression and sends level increments or an absolute cap, then refreshes', async () => {
  const { root, log, click, data } = setup();
  await tick();
  for (const text of ['Lv 37 / Cap 300', 'EXP 901', 'Rebirths 2', 'Mana 120', 'clean-room']) {
    assert.ok(root.textContent.includes(text));
  }
  await click('+1 Lv');
  await click('+10 Lv');
  data.character.lv = 300;
  await click('To Cap');
  assert.deepEqual(log.calls, [
    ['character/status_up', { t_character_id: 42, add_lv: 1 }],
    ['character/status_up', { t_character_id: 42, add_lv: 10 }],
    ['character/status_up', { t_character_id: 42, lv: 300 }]
  ]);
  for (const label of ['+1 Lv', '+10 Lv', 'To Cap']) assert.equal(button(root, label).disabled, true);
  assert.equal(log.updates, 3);
  assert.deepEqual(log.paths, Array(4).fill('/client/api/progression/42'));
  assert.deepEqual(log.toasts.map(t => t[1]), ['ok', 'ok', 'ok']);
});

test('rebirth explains the reset and Mana gain, honors cancellation, and blocks double clicks', async () => {
  const pending = deferred();
  const prompts = [];
  const { click, log } = setup({ deps: { confirmModal: (...args) => {
    prompts.push(args);
    return prompts.length === 1 ? pending.promise : true;
  } } });
  await tick();
  const first = click('Rebirth');
  await click('Rebirth');
  assert.equal(prompts.length, 1);
  assert.match(prompts[0][1], /resets to 1/);
  assert.match(prompts[0][1], /130 Mana/);
  pending.resolve(false);
  await first;
  assert.equal(log.calls.length, 0);
  await click('Rebirth');
  assert.deepEqual(log.calls, [['character/rebirth', { t_character_id: 42 }]]);
});

test('Mana Potion uses the target and disables at zero even with a snapshot of inventory', async () => {
  const { root, click, log } = setup({ items: [{ m_item_id: 101, num: 5 }, { m_item_id: 2301, num: 1 }] });
  await tick();
  assert.match(root.textContent, /owned 1/);
  await click('Use Mana Potion');
  assert.deepEqual(log.calls, [['item/use', { t_character_id: 42, m_item_id: 2301, num: 1 }]]);
  assert.match(root.textContent, /owned 0/);
  assert.equal(button(root, 'Use Mana Potion').disabled, true);
});

test('destroy while confirming or awaiting an RPC prevents late actions, refreshes, and toasts', async () => {
  for (const phase of ['confirmModal', 'rpc', 'onUpdated']) {
    const pending = deferred();
    const { api, log, click, root } = setup({ deps: { [phase]: () => pending.promise } });
    await tick();
    const action = click('Rebirth');
    await tick();
    api.destroy();
    const before = structuredClone(log);
    pending.resolve(true);
    await action;
    assert.deepEqual(log, before);
    assert.deepEqual(root.children, []);
  }
});

test('an RPC error is visible and leaves the panel usable without any false success', async () => {
  let tries = 0;
  const { click, log } = setup({ deps: { rpc: async () => {
    if (++tries === 1) throw new Error('Insufficient Mana');
  } } });
  await tick();
  await click('+1 Lv');
  assert.deepEqual(log.toasts, [['Insufficient Mana', 'err']]);
  assert.equal(log.updates, 0);
  await click('+1 Lv');
  assert.equal(log.updates, 1);
});

test('awakening explains locked and maximum rarity restrictions', async () => {
  for (const [fields, title] of [[{ lock_flg: 1 }, 'Unlock character first'], [{ rarity: 6 }, 'Max rarity']]) {
    const { root } = setup({ data: fixture(fields), initialSubtab: 'retrofit' });
    await tick();
    const awaken = button(root, 'Awaken ★+1');
    assert.equal(awaken.disabled, true);
    assert.equal(awaken.title, title);
  }
});

test('unlimited awakening uses no materials, and NE lists all steps and Evility slots', async () => {
  const { root, click, data, log } = setup();
  await tick();
  await click('NE & Awaken');
  assert.equal(all(root, 'input').length, 0);
  assert.match(root.textContent, /★★ 2 \/ 6/);
  assert.match(root.textContent, /Main Unlocked Trait 0 Effect 0/);
  assert.match(root.textContent, /Sub 3 Locked Trait 3 Effect 3/);
  assert.match(root.textContent, /NE 2 \/ 20/);
  const steps = all(all(root, '.prog-steps')[0], '.prog-node');
  assert.equal(steps.length, 20);
  assert.match(steps[0].textContent, /#1 Unlocked Command Spin/);
  assert.match(steps[1].textContent, /Sub-evility Guard/);
  assert.match(steps[19].textContent, /#20 Locked All stats except SPD \+5%/);
  await click('Awaken ★+1');
  data.retrofits.forEach(step => { step.unlocked = true; });
  await click('Enhance +1');
  assert.deepEqual(log.calls, [
    ['character/awakening', { t_character_id: 42, material_t_character_ids: [] }],
    ['character/retrofit', { t_character_id: 42, steps: 1 }]
  ]);
  assert.equal(button(root, 'Enhance +1').disabled, true);
});

test('authentic awakening excludes target, locks, every deck slot and consumed characters', async () => {
  const chars = [42, 1, 2, 3, 4, 5, 6, 7, 8, 9].map(id => ({ id, lock_flg: id === 6, rarity: 1, lv: 5 }));
  const decks = [{ pos1: 1, pos2: 2, pos3: 3 }, { pos4: 4, pos5: '5' }];
  const { root, log, click } = setup({ chars, decks, config: authentic, initialSubtab: 'retrofit' });
  await tick();
  const inputs = all(root, 'input');
  assert.deepEqual(inputs.map(el => el.value), ['7', '8', '9']);
  const awaken = button(root, 'Awaken ★+1');
  assert.equal(awaken.disabled, true);
  inputs[0].click();
  assert.equal(awaken.disabled, true);
  inputs[1].click();
  assert.equal(inputs[2].disabled, true);
  inputs[1].click();
  assert.equal(awaken.disabled, true);
  inputs[2].click();
  assert.equal(awaken.disabled, false);
  await click('Awaken ★+1');
  assert.deepEqual(log.calls, [['character/awakening', { t_character_id: 42, material_t_character_ids: [7, 9] }]]);
  assert.deepEqual(all(root, 'input').map(el => el.value), ['8']);
});

test('Mana shows bonuses, next costs, authentic potions, and rank and balance limits', async () => {
  const data = fixture({ mana_rank_hp: 20, mana_rank_def: 30, weapon_mastery_rank_2: 50, weapon_mastery_rank_9: 6 });
  const { root, api, log } = setup({ data, config: authentic });
  await tick();
  api.setSubtab('mana');
  assert.equal(all(root, 'button').filter(b => b.text === '+1').length, 15);
  assert.match(root.textContent, /Mana 120 Used 40 Resets 1/);
  assert.match(rank(root, 'ATK').textContent, /2 \/ 30 \+4% Next 30 Mana/);
  assert.match(rank(root, 'SPD').textContent, /\+0 SPD in master table/);
  assert.match(rank(root, 'HP').textContent, /Super Mana Potion ×1/);
  assert.match(rank(root, 'Sword').textContent, /3 \/ 50 Next 80 Mana/);
  for (const name of ['HP', 'DEF', 'Fist', 'Monster Mag']) assert.equal(button(rank(root, name), '+1').disabled, true);
  await button(rank(root, 'INT'), '+1').click();
  assert.deepEqual(log.calls, [['character/mana_allocate', { t_character_id: 42, stat: 'inte', steps: 1 }]]);
});

test('weapon mastery reports newly learned commands by name and reset asks for confirmation', async () => {
  const calls = [];
  const { root, log, click } = setup({
    initialSubtab: 'mana', boot: { commands: { 99: { name: 'Blade' } } },
    deps: { rpc: async (method, params) => {
      calls.push([method, params]);
      if (params.weapon_type) return { learning_commands: [{ m_command_id: 99 }] };
    } }
  });
  await tick();
  await button(rank(root, 'Sword'), '+1').click();
  assert.match(log.toasts[0][0], /Learned Blade/);
  await click('Reset Mana');
  assert.equal(log.prompts[0][0], 'Reset Mana');
  assert.deepEqual(calls, [
    ['character/mana_allocate', { t_character_id: 42, weapon_type: 1, steps: 1 }],
    ['character/mana_allocate', { t_character_id: 42, action: 'reset' }]
  ]);
});

test('leveling reports player delta and refresh-only skills once, excluding existing commands', async () => {
  const data = fixture();
  const { log, click } = setup({ data, deps: {
    rpc: async () => ({ after_t_data: { character_commands: [{ m_command_id: 71 }, { m_command_id: 73, name: 'Zap' }] } }),
    onUpdated: () => data.learned_commands.push({ m_command_id: 73, name: 'Zap' }, { m_command_id: 74, name: 'Heal' })
  } });
  await tick();
  await click('+1 Lv');
  const messages = log.toasts.map(([message]) => message).join(' ');
  assert.equal(messages.match(/Zap/g)?.length, 1);
  assert.match(messages, /Heal/);
  assert.doesNotMatch(messages, /Spin/);
});

test('skills load selected slots, reject duplicates and preserve empty slots on save', async () => {
  const { root, log, click } = setup({ initialSubtab: 'skills' });
  await tick();
  const slots = all(root, 'select');
  assert.deepEqual(slots.map(s => s.value), ['71', '0', '72', '0']);
  assert.deepEqual(slots[0].children.map(opt => opt.text), ['— empty —', 'Spin', 'Slash']);
  slots[1].value = '71';
  await click('Save Loadout');
  assert.match(log.toasts[0][0], /Duplicate/);
  assert.equal(log.calls.length, 0);
  slots[0].value = '0';
  await click('Save Loadout');
  assert.deepEqual(log.calls, [['character/update_commands', { t_character_id: 42, command_ids: [0, 71, 72, 0] }]]);
});

test('skill levels use absolute targets clamped to 50 with safe description text and local icons', async () => {
  const { root, log, click } = setup({
    initialSubtab: 'skills', boot: { commands: { 71: { resource_id: 807 } } },
    deps: { img: (kind, id) => h('img', { kind, id }) }
  });
  await tick();
  const [first, max] = all(root, '.prog-skill');
  assert.match(first.textContent, /Spin Lv 46 \/ 50.*<strong>Hit<\/strong>/);
  assert.equal(all(first, 'strong').length, 1);
  assert.equal(all(first, 'img')[0].kind, 'command');
  assert.equal(all(first, 'img')[0].id, 807);
  for (const label of ['+1 Lv', '+10 Lv']) assert.equal(button(max, label).disabled, true);
  await click('+10 Lv');
  await click('+1 Lv');
  assert.deepEqual(log.calls, [
    ['character/level_command', { t_character_id: 42, m_command_id: 71, lv: 50 }],
    ['character/level_command', { t_character_id: 42, m_command_id: 71, lv: 47 }]
  ]);
});
