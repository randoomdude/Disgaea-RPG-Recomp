(function (root) {
  'use strict';

  const tabs = {
    presents: 'Presents', shop: 'Rosen Queen Shop', workshop: 'Gear & Innocents',
    hospital: 'Hospital', assembly: 'Dark Assembly', customize: 'Home Customize', codex: 'Codex'
  };
  const stock = { weapons: 'Weapons', equipments: 'Armor', items: 'Items', sell: 'Sell Gear' };
  const collections = { characters: 'Characters', weapons: 'Weapons', equipments: 'Equipment' };
  const pageSize = 60;
  const rewards = {
    1: ['Item', 'items'], 2: ['Character', 'characters'], 3: ['Weapon', 'weapons'],
    4: ['Armor', 'equipments'], 6: ['Home customization'], 8: ['Innocent', 'innocents'],
    9: ['Memory'], 10: ['Award']
  };
  const errorText = error => error?.message || String(error);
  const stats = row => ['hp', 'atk', 'def', 'inte', 'res', 'spd']
    .map(key => key.toUpperCase() + ' ' + (row[key] ?? row[key + '_min'] ?? 0)).join(' · ');

  function mount(container, opts) {
    const { h, img, rpc, getJSON, toast, confirmModal, openModal, audio, onUpdated } = opts.deps;
    let destroyed = false, busy = false, generation = 0, tab, body;
    let shopMode = 'weapons', shopQuery = '', lastVote = null;
    let kind = 'characters', query = '', owned = false, offset = 0;
    const div = (cls, ...kids) => h('div', { class: 'town-' + cls }, ...kids);
    const bar = (...kids) => div('bar', ...kids);
    const badge = (text, state = '') => div('badge' + (state ? ' town-' + state : ''), text);
    const row = (...kids) => div('row', ...kids);
    const info = (title, ...details) => div('info', h('strong', {}, title), ...details);
    const list = (rows, empty = 'Nothing here yet.', cls = 'list') =>
      div(cls, rows.length ? rows : div('empty', empty));
    const current = token => !destroyed && token === generation;
    const name = (table, id, label) => opts.boot?.[table]?.[id]?.name || label + ' #' + id;
    const icon = (type, entry) => img(type, entry.icon_no ?? entry.id, 'town-icon', entry.name, entry.id);

    function button(label, click, disabled = false, attrs = {}) {
      const btn = h('button', {
        type: 'button', class: 'btn town-btn', disabled, ...attrs,
        on: { click: () => { if (!destroyed && !btn.disabled) return click(btn); } }
      }, label);
      return btn;
    }

    // A refresh from the parent can replace the current rows while a write is pending.
    function action(label, method, params, success, disabled = false, confirm, attrs) {
      const token = generation;
      // Quantity and socket selection can change while the request is in flight.
      const blocked = typeof disabled === 'function' ? disabled : () => disabled;
      return button(label, async btn => {
        if (busy || !current(token) || blocked()) return;
        busy = true;
        btn.disabled = true;
        try {
          if (confirm && confirmModal && !await confirmModal(label, confirm, label, true)) return;
          if (!current(token)) return;
          const payload = typeof params === 'function' ? params() : params;
          const result = await (payload === undefined ? rpc(method) : rpc(method, payload));
          if (destroyed) return;
          if (current(token) && method === 'agenda/pass') showVote(result);
          await onUpdated?.();
          if (destroyed) return;
          toast?.(success, 'ok');
          if (current(token)) load();
        } catch (error) {
          if (!destroyed) toast?.(errorText(error), 'err');
        } finally {
          busy = false;
          if (current(token)) btn.disabled = blocked();
        }
      }, blocked(), attrs);
    }

    function reward(p) {
      const [label, table] = rewards[p.present_type] || ['Reward'];
      const title = name(table, p.present_id, label);
      return title + ' × ' + p.present_num + (p.present_rarity ? ' · Rarity ' + p.present_rarity : '');
    }

    function presents({ t_presents: gifts }) {
      const supported = gifts.filter(p => rewards[p.present_type]).map(p => p.id);
      const claim = (label, ids) => action(label, 'present/receive', { receive_ids: ids },
        'Presents claimed', !ids.length);
      return [bar(claim('Claim All', supported)), list(gifts.map(p => {
        const ok = !!rewards[p.present_type];
        return row(info(reward(p), div('detail', p.message)), !ok && badge('Unsupported', 'locked'),
          claim('Claim', ok ? [p.id] : []));
      }), 'No presents waiting.')];
    }

    // Weapon and armor instance IDs overlap. Each has two possible placement codes.
    function inventory() {
      const sockets = new Map();
      for (const i of opts.innocents || []) {
        if (![1, 2, 3, 4].includes(i.place) || !i.place_id) continue;
        const key = (i.place % 2 ? 1 : 2) + ':' + i.place_id;
        if (!sockets.has(key)) sockets.set(key, new Set());
        sockets.get(key).add(i.place_no);
      }
      const gear = (items, kind, place, label) => (items || []).map(item => {
        const key = place + ':' + item.id;
        const title = name(kind + 's', item['m_' + kind + '_id'], label) + ' #' + item.id;
        const used = sockets.get(key);
        let slot = 1;
        while (used?.has(slot)) slot++;
        return { item, kind, place, key, title, socketed: !!used, slot: slot <= 10 ? slot : null };
      });
      return [...gear(opts.weapons, 'weapon', 1, 'Weapon'), ...gear(opts.equips, 'equipment', 2, 'Armor')];
    }

    function sellRow({ item, kind, title, socketed }) {
      const reasons = [];
      if (item.lock_flg) reasons.push('Locked');
      if (item.set_chara_id) reasons.push('Equipped');
      if (socketed) reasons.push('Socketed');
      return row(info(title, div('detail', 'Lv ' + item.lv)), reasons.map(r => badge(r, 'locked')),
        action('Sell', 'shop/sell_gear', { kind, ids: [item.id] }, 'Gear sold', !!reasons.length,
          'Sell ' + title + '?', { title: reasons.join(', ') }));
    }

    function buyRow(entry, hl) {
      const kind = shopMode.slice(0, -1);
      const item = kind === 'item', max = item ? 50 : 10;
      const quantity = h('input', {
        class: 'town-qty', type: 'number', value: 1, min: 1, max, step: 1,
        'aria-label': 'Quantity for ' + entry.name, on: { input: validate, change: validate }
      });
      const buy = action('Buy', 'shop/buy', () => ({ kind, id: entry.id, num: Number(quantity.value) }),
        'Purchase complete', invalid);
      function invalid() {
        const n = Number(quantity.value);
        return !Number.isInteger(n) || n < 1 || n > max || entry.price * n > hl;
      }
      function validate() { buy.disabled = invalid(); }
      return row(icon(item ? 'item' : 'equipment', entry),
        info(entry.name, div('detail', item ? entry.description : 'Rank ' + entry.item_rank + ' · ' + stats(entry))),
        badge(entry.price + ' HL'), quantity, buy);
    }

    function shop(data) {
      const q = shopQuery.trim().toLowerCase();
      const rows = shopMode === 'sell'
        ? inventory().filter(g => g.title.toLowerCase().includes(q)).map(sellRow)
        : data[shopMode].map(entry => buyRow(entry, data.hl));
      return [bar(badge('Customer Rank ' + data.shop_rank), badge('HL ' + data.hl)), list(rows, 'No matching gear or items.')];
    }

    function workshopRow({ item, kind, place, title }) {
      const level = steps => action('Level +' + steps, 'equipment/level_up', { kind, id: item.id, steps },
        'Gear leveled up', item.lv >= item.lv_max);
      const toggle = (label, flag, attrs) => action(label, 'player/update_equip_detail',
        { equip_type: place, t_equip_id: item.id, [flag]: item[flag] ? 0 : 1 }, 'Gear updated', false, null, attrs);
      const auto = !!item.innocent_auto_obey_flg;
      return row(info(title, div('detail', 'Lv ' + item.lv + ' / ' + item.lv_max), div('stats', stats(item))),
        level(1), level(10), toggle(item.lock_flg ? 'Unlock' : 'Lock', 'lock_flg'),
        toggle('Auto-Obey', 'innocent_auto_obey_flg', { 'aria-pressed': String(auto),
          class: 'btn town-btn' + (auto ? ' active' : '') }));
    }

    function innocentRow(i, gear) {
      const locked = !!i.lock_flg;
      const title = name('innocents', i.m_innocent_id, 'Innocent') + ' #' + i.id;
      const ids = { t_innocent_ids: [i.id] };
      const selected = () => gear.find(g => g.key === select.value);
      const unavailable = () => locked || !selected()?.slot;
      const select = h('select', {
        class: 'town-target', 'aria-label': 'Socket target for ' + title, disabled: locked || !gear.length,
        on: { change: () => { socket.disabled = unavailable(); } }
      }, gear.map(g => h('option', { value: g.key }, g.title + (g.slot ? '' : ' (Full)'))));
      select.value = gear.find(g => g.slot)?.key || gear[0]?.key || '';
      const socket = action('Socket', 'innocent/replace', () => {
        const g = selected();
        return { change_innocent_list: [{ t_innocent_id: i.id, place: g.place, place_id: g.item.id, place_no: g.slot }] };
      }, 'Innocent socketed', unavailable);
      const location = i.place_id > 0
        ? (i.place % 2 ? 'Weapon' : 'Armor') + ' #' + i.place_id + ' · Slot ' + i.place_no : 'Warehouse';
      return row(info(title, div('detail', 'Rank ' + i.effect_rank + ' · Effects ' + String(i.effect_values ?? '—')),
        div('detail', location)), locked && badge('Locked', 'locked'), select, socket,
        i.place_id > 0 && !locked && action('Remove', 'innocent/remove', ids, 'Innocent removed'),
        action('Sell', 'innocent/sell', ids, 'Innocent sold', locked, 'Sell ' + title + '?'));
    }

    function workshop() {
      const gear = inventory();
      return [h('h3', {}, 'Weapons & Armor'), list(gear.map(workshopRow), 'No gear owned.'),
        h('h3', {}, 'Innocent Warehouse'), list((opts.innocents || []).map(i => innocentRow(i, gear)), 'No innocents owned.')];
    }

    function hospital({ record, act, act_max, milestones }) {
      const ready = m => m.eligible && !m.claimed;
      return [bar(badge('AP ' + act + '/' + act_max), badge('Damage Taken ' + record.damage_taken_total),
        badge("Allies KO'd " + record.killed_character_total), badge('Defeats ' + record.defeat_total)),
      bar(action('Heal AP', 'hospital/heal_ap', undefined, 'AP restored'),
        action('Claim All Ready', 'hospital/claim', { claim_all: true }, 'Rewards claimed', !milestones.some(ready))),
      list(milestones.map(m => row(info(m.title, div('detail', m.progress + ' / ' + m.condition_num),
        div('reward', reward(m.reward))), m.claimed ? badge('Claimed', 'claimed') :
          ready(m) ? badge('Ready', 'ready') : badge('In Progress'),
        action('Claim', 'hospital/claim', { m_hospital_id: m.id }, 'Reward claimed', !ready(m)))))];
    }

    function showVote({ passed, rate, votes, effect }) {
      lastVote = [passed ? 'Passed' : 'Rejected', rate + '%', effect].filter(Boolean).join(' · ');
      openModal?.({ title: 'Assembly vote', body: div('votes', h('strong', {}, lastVote),
        votes.map(v => row(v.name, v.vote === 'aye' ? badge('Aye', 'aye') : badge('Nay', 'nay')))),
        buttons: [{ label: 'Close' }] });
    }

    function assembly({ agenda_point, shop_rank, act_max, active_boosts, bills }) {
      return [bar(badge('Agenda Points ' + agenda_point), badge('Shop Rank ' + shop_rank), badge('Max AP ' + act_max),
        action('Recharge Points', 'agenda/recharge', undefined, 'Points recharged', agenda_point >= 100)),
      bar(active_boosts.map(b => badge(b.boost_title + ' · ' + b.close_at, 'boost'))),
      lastVote && h('div', { class: 'town-result', role: 'status' }, lastVote),
      list(bills.map(b => {
        const passed = b.passed && b.agenda_type !== 7;
        const alreadyUnlocked = (b.agenda_type === 4 || b.agenda_type === 5) && !!b.unlocked;
        const propose = bribe => action(bribe ? 'Propose + Bribe' : 'Propose', 'agenda/pass',
          { m_agenda_id: b.id, bribe }, 'Vote complete', !b.available || passed || alreadyUnlocked);
        return row(info(b.title, div('detail', b.point + ' pts · ' + b.base_rate + '%')),
          !b.available && badge('Locked', 'locked'),
          passed ? badge('Passed', 'passed') : alreadyUnlocked && badge('Unlocked', 'passed'),
          propose(false), propose(true));
      }))];
    }

    function customize(data) {
      const choice = (entry, music) => {
        const field = music ? 'home_bg_music_id' : 'home_bg_image_id';
        const active = entry.id === data[field];
        const token = generation;
        const preview = async () => {
          if (!current(token)) return;
          try { await audio?.playBgm?.(entry.file_name); }
          catch (error) { if (current(token)) toast?.(errorText(error), 'err'); }
        };
        return div(music ? 'row' : 'card', !music && img('bg', entry.file_name, 'town-bg', entry.name),
          info(entry.name), active && badge('Active', 'active'), !entry.unlocked && badge('Locked', 'locked'),
          music && button('Preview', preview, !audio?.playBgm || !entry.unlocked),
          action('Apply', 'player/update_home_customize', { [field]: entry.id }, 'Home updated', active || !entry.unlocked));
      };
      return [h('h3', {}, 'Backgrounds'), list(data.backgrounds.map(b => choice(b, false)), 'No backgrounds.', 'grid'),
        h('h3', {}, 'BGM'), list(data.bgms.map(b => choice(b, true)), 'No music.')];
    }

    function codex({ counts, total, entries }) {
      const token = generation;
      function page(delta) {
        if (!current(token)) return;
        offset += delta;
        return load();
      }
      return [bar(Object.entries(collections).map(([key, title]) =>
        badge(title + ' ' + counts[key].owned + '/' + counts[key].total))),
      list(entries.map(e => div('card ' + (e.owned ? 'town-owned' : 'town-missing'),
        icon(kind === 'characters' ? 'face' : 'equipment', e), info(e.name),
        badge(e.owned ? 'Owned' : 'Unowned'))), 'No matching entries.', 'grid'),
      div('pager', button('Prev', () => page(-pageSize), !offset),
        (total ? offset + 1 : 0) + '–' + Math.min(total, offset + pageSize) + ' / ' + total,
        button('Next', () => page(pageSize), offset + pageSize >= total))];
    }

    const views = {
      presents: [() => rpc('present/index'), presents],
      shop: [() => rpc('shop/index', { q: shopQuery, limit: 200 }), shop],
      workshop: [null, workshop],
      hospital: [() => rpc('hospital/index'), hospital],
      assembly: [() => rpc('agenda/index'), assembly],
      customize: [() => getJSON('/client/api/town/customize'), customize],
      codex: [() => getJSON('/client/api/codex?kind=' + kind + '&q=' + encodeURIComponent(query) +
        '&owned_only=' + Number(owned) + '&limit=' + pageSize + '&offset=' + offset), codex]
    };

    async function load() {
      if (destroyed) return;
      const token = ++generation;
      const [request, render] = views[tab];
      try {
        if (request) body.replaceChildren(div('loading', 'Loading…'));
        const data = request ? await request() : null;
        if (current(token)) body.replaceChildren(...render(data).filter(Boolean));
      } catch (error) {
        if (!current(token)) return;
        body.replaceChildren(div('error', errorText(error), button('Retry', () => current(token) && load())));
        toast?.(errorText(error), 'err');
      }
    }

    function switches(labels, selected, choose, cls) {
      return div(cls, Object.entries(labels).map(([key, title]) => button(title, () => choose(key), false,
        { class: 'btn town-tab' + (selected === key ? ' active' : ''), 'aria-pressed': String(selected === key) })));
    }

    // Keep filters mounted across loads so typing does not lose focus.
    function filters() {
      const target = body;
      const store = tab === 'shop';
      const search = h('input', {
        class: 'town-search', type: 'search', placeholder: 'Search', 'aria-label': 'Search',
        value: store ? shopQuery : query,
        on: { input: () => {
          if (destroyed || target !== body) return;
          if (store) shopQuery = search.value;
          else { query = search.value; offset = 0; }
          return load();
        } }
      });
      const check = !store && h('input', { type: 'checkbox', checked: owned, on: { change: () => {
        if (destroyed || target !== body) return;
        owned = check.checked;
        offset = 0;
        return load();
      } } });
      return bar(switches(store ? stock : collections, store ? shopMode : kind, key => {
        if (target !== body) return;
        if (store) shopMode = key;
        else { kind = key; offset = 0; }
        return setSubtab(tab);
      }, 'modes'), search, !store && h('label', {}, check, 'Owned only'));
    }

    const wrap = div('wrap');
    container.replaceChildren(wrap);
    function setSubtab(next) {
      if (destroyed || !Object.hasOwn(tabs, next)) return;
      tab = next;
      body = div('body');
      const nav = switches(tabs, tab, setSubtab, 'tabs');
      if (tab === 'shop' || tab === 'codex') wrap.replaceChildren(nav, filters(), body);
      else wrap.replaceChildren(nav, body);
      return load();
    }

    function refresh(nextOpts) {
      if (destroyed) return;
      opts = { ...opts, ...nextOpts };
      return load();
    }

    function destroy() {
      if (destroyed) return;
      destroyed = true;
      generation++;
      wrap.remove();
    }

    setSubtab(Object.hasOwn(tabs, opts.initialSubtab) ? opts.initialSubtab : 'presents');
    return { destroy, setSubtab, refresh };
  }

  if (typeof module === 'object' && module.exports) module.exports = { mount };
  else root.TownUI = { mount };
})(typeof window === 'object' ? window : globalThis);
