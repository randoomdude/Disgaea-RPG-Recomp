(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.ProgressionUI = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const mounts = new WeakMap();
  const tabs = { train: 'Train', retrofit: 'NE & Awaken', mana: 'Mana & WM', skills: 'Skills' };
  const stats = { hp: 'HP', atk: 'ATK', def: 'DEF', inte: 'INT', res: 'RES', spd: 'SPD' };
  const weapons = ['Sword', 'Fist', 'Spear', 'Bow', 'Gun', 'Axe', 'Staff', 'Monster Phys', 'Monster Mag'];
  const validTab = name => Object.prototype.hasOwnProperty.call(tabs, name);

  function clear(el) {
    if (el.replaceChildren) el.replaceChildren();
    else if (el.removeChild) while (el.firstChild) el.removeChild(el.firstChild);
    else if (Array.isArray(el.children)) el.children.length = 0;
    else el.textContent = '';
  }

  function mount(container, opts) {
    mounts.get(container)?.destroy();
    const { h, img, getJSON, rpc, confirmModal, onUpdated, toast } = opts.deps;
    const id = opts.char.id;
    const unlimited = (opts.config?.gacha?.mode ?? 'unlimited') === 'unlimited';
    const consumed = new Set();
    let potions = Number(opts.items?.find(item => item.m_item_id === 2301)?.num ?? 0);
    let tab = validTab(opts.initialSubtab) ? opts.initialSubtab : 'train';
    let destroyed = false, busy = false, request = 0, view = 0;
    let data, panel, failure;

    const box = (cls, ...kids) => h('div', { class: 'prog-' + cls }, ...kids);
    const row = (...kids) => box('row', ...kids.map(kid =>
      typeof kid === 'string' ? h('span', { text: kid }) : kid));
    const heading = text => h('h4', { class: 'prog-heading', text });
    const note = text => h('p', { class: 'prog-note', text });
    const badge = unlocked => h('span', { class: 'prog-badge', text: unlocked ? 'Unlocked' : 'Locked' });
    const commandName = cmd => cmd.name || opts.boot?.commands?.[cmd.m_command_id]?.name || '#' + cmd.m_command_id;
    const errorText = error => String(error?.message || error || 'Unknown error');

    function button(text, click, disabled = false, title) {
      const current = view;
      const el = h('button', {
        class: 'prog-btn', type: 'button', text, disabled, title,
        on: { click: () => {
          if (!destroyed && current === view && !busy && !el.disabled) return click();
        } }
      });
      return el;
    }

    async function load(known) {
      const token = ++request;
      failure = null;
      data = null;
      render();
      try {
        const result = await getJSON('/client/api/progression/' + encodeURIComponent(id));
        if (destroyed || token !== request) return;
        data = result;
        if (known) {
          const added = (data.learned_commands || []).filter(cmd => !known.has(cmd.m_command_id));
          if (added.length) toast?.('Learned ' + added.map(commandName).join(', '), 'ok');
        }
      } catch (error) {
        if (destroyed || token !== request) return;
        failure = 'Could not load progression. ' + errorText(error);
        toast?.(failure, 'err');
      }
      render();
    }

    async function act(method, params, success, prompt) {
      if (busy || destroyed || !data) return;
      busy = true;
      panel.disabled = true;
      try {
        if (prompt && confirmModal && !await confirmModal(...prompt)) return;
        if (destroyed) return;
        const known = new Set((data.learned_commands || []).map(cmd => cmd.m_command_id));
        const result = await rpc(method, { t_character_id: id, ...params });
        if (destroyed) return;
        if (method === 'item/use') {
          const balance = result?.after_t_data?.items?.find(item => item.m_item_id === 2301);
          potions = balance?.num ?? potions - 1;
        }
        for (const mid of params.material_t_character_ids || []) consumed.add(mid);

        // Some actions only report new commands in the player delta. A skill
        // level change can also appear there, so exclude previously known IDs.
        const learned = result?.learning_commands || result?.after_t_data?.character_commands || [];
        const added = learned.filter(cmd => !known.has(cmd.m_command_id));
        for (const cmd of added) known.add(cmd.m_command_id);
        toast?.(success + (added.length ? ' Learned ' + added.map(commandName).join(', ') : ''), 'ok');
        try {
          await onUpdated?.();
        } catch (error) {
          if (!destroyed) toast?.('Could not refresh roster. ' + errorText(error), 'err');
        }
        if (!destroyed) await load(known);
      } catch (error) {
        if (!destroyed) toast?.(errorText(error), 'err');
      } finally {
        busy = false;
        if (!destroyed) panel.disabled = false;
      }
    }

    function train(c) {
      const cap = data.lv_cap, capped = c.lv >= cap;
      const level = params => act('character/status_up', params, 'Level updated.');
      const gain = 100 + 10 * Math.floor(c.lv / 10);
      return box('train',
        heading('Lv ' + c.lv + ' / Cap ' + cap),
        row('EXP ' + c.exp, 'Rebirths ' + c.rebirth_num, 'Mana ' + c.mana),
        row(button('+1 Lv', () => level({ add_lv: 1 }), capped),
          button('+10 Lv', () => level({ add_lv: 10 }), capped),
          button('To Cap', () => level({ lv: cap }), capped),
          button('Rebirth', () => act('character/rebirth', {}, 'Reborn. Gained ' + gain + ' Mana.',
            ['Rebirth', 'Level resets to 1. You will gain ' + gain + ' Mana.', 'Rebirth']))),
        row('Mana Potions owned ' + potions,
          button('Use Mana Potion', () => act('item/use', { m_item_id: 2301, num: 1 }, 'Mana Potion used.'), potions <= 0)),
        note('Offline stats use a clean-room model based on the master tables.'));
    }

    function awakening(c) {
      const rarity = Number(c.rarity);
      const reason = Number(c.lock_flg) ? 'Unlock character first' : rarity >= 6 ? 'Max rarity' : '';
      const needed = unlimited ? 0 : Math.max(1, rarity);
      const picked = new Set();
      const awaken = button('Awaken ★+1', () => act('character/awakening',
        { material_t_character_ids: [...picked] }, 'Character awakened.'), !!reason || needed > 0, reason);
      const header = row('Rarity ' + '★'.repeat(rarity) + ' ' + rarity + ' / 6', awaken);
      if (!needed || reason) return header;

      const excluded = new Set([Number(id), ...consumed]);
      for (const deck of opts.decks || []) {
        for (let i = 1; i <= 5; i++) excluded.add(Number(deck['pos' + i]));
      }
      const eligible = (opts.chars || []).filter(m => !Number(m.lock_flg) && !excluded.has(Number(m.id)));
      const current = view;
      const inputs = eligible.map(m => {
        const mid = Number(m.id);
        const input = h('input', { type: 'checkbox', value: String(mid), on: { change: () => {
          if (destroyed || current !== view || busy) return;
          if (input.checked) picked.add(mid);
          else picked.delete(mid);
          awaken.disabled = picked.size !== needed;
          for (const el of inputs) el.disabled = !el.checked && picked.size >= needed;
        } } });
        return input;
      });
      return box('awaken', header, note('Select ' + needed + ' materials. Awakening consumes the selected characters.'),
        box('materials', eligible.map((m, index) => {
          const name = m.nickname || m.name || opts.boot?.characters?.[m.m_character_id]?.name || 'Character';
          return h('label', { class: 'prog-material' }, inputs[index],
            name + ' #' + m.id + ' ★' + m.rarity + ' Lv ' + m.lv);
        })), eligible.length < needed && note('Not enough unlocked characters outside your decks.'));
    }

    function retrofit(c) {
      const steps = data.retrofits || [];
      const count = steps.filter(step => step.unlocked).length;
      return box('retrofit', awakening(c), heading('Evilities'),
        box('grid', (data.evilities || []).map(slot => box('node' + (slot.unlocked ? ' unlocked' : ''),
          row(slot.slot ? 'Sub ' + slot.slot : 'Main', badge(slot.unlocked)),
          h('strong', { text: slot.name || '—' }), note(slot.description)))),
        heading('Nether Enhancement'),
        row('NE ' + count + ' / ' + steps.length, button('Enhance +1',
          () => act('character/retrofit', { steps: 1 }, 'Nether Enhancement increased.'), count === steps.length)),
        box('steps', steps.map(step => box('node' + (step.unlocked ? ' unlocked' : ''),
          row('#' + step.order_no, badge(step.unlocked), step.label,
            step.command_name || step.evility_name || '+' + step.retrofit_value + '%')))));
    }

    function mana(c) {
      const ranks = new Map((data.mana_ranks || []).map(r => [r.mana_rank, r]));
      const mastery = new Map((data.wm_ranks || []).map(r => [r.rank, r]));
      function rankRow(label, rank, limit, next, params, bonus) {
        const maxed = rank >= limit;
        const cost = maxed ? 'Max rank' : next ? 'Next ' + next.need_mana + ' Mana' : 'Rank unavailable';
        return row(h('strong', { text: label }), rank + ' / ' + limit, bonus, cost,
          !unlimited && next?.need_super_mana_potion > 0 && note('Requires Super Mana Potion ×' + next.need_super_mana_potion),
          button('+1', () => act('character/mana_allocate', { ...params, steps: 1 }, label + ' rank increased.'),
            maxed || !next || c.mana < next.need_mana, 'Raise ' + label + ' rank'));
      }
      return box('mana',
        row('Mana ' + c.mana, 'Used ' + c.mana_used, 'Resets ' + c.mana_reset_count,
          button('Reset Mana', () => act('character/mana_allocate', { action: 'reset' }, 'Stat Mana refunded.',
            ['Reset Mana', 'Refund Mana spent on stat ranks? Weapon mastery stays unchanged.', 'Reset Mana']))),
        heading('Stat Mana Ranks'),
        box('grid', Object.entries(stats).map(([stat, label]) => {
          const rank = c['mana_rank_' + stat] || 0;
          const current = ranks.get(rank);
          const spd = current?.up_spd || 0;
          const bonus = stat === 'spd' ? '+' + spd + ' SPD' + (spd ? '' : ' in master table')
            : '+' + (current?.up_param || 0) + '%';
          return rankRow(label, rank, 30, ranks.get(rank + 1), { stat }, bonus);
        })),
        heading('Weapon Mastery'),
        box('grid', weapons.map((label, i) => {
          const weapon = i + 1, rank = c['weapon_mastery_rank_' + weapon] || 0;
          return rankRow(label, rank, 50, mastery.get(rank + 1), { weapon_type: weapon });
        })));
    }

    function skills(c) {
      const commands = data.learned_commands || [];
      const slots = [1, 2, 3, 4].map(i => {
        const selected = c['m_command_id_' + i] || 0;
        return h('select', { class: 'prog-slot', 'aria-label': 'Skill slot ' + i },
          h('option', { value: '0', selected: !selected, text: '— empty —' }),
          commands.map(cmd => h('option', { value: String(cmd.m_command_id),
            selected: selected === cmd.m_command_id, text: commandName(cmd) })));
      });
      function save() {
        const ids = slots.map(slot => Number(slot.value));
        const equipped = ids.filter(Boolean);
        if (new Set(equipped).size !== equipped.length) {
          toast?.('Duplicate skill. Choose each skill only once.', 'err');
          return;
        }
        return act('character/update_commands', { command_ids: ids }, 'Loadout saved.');
      }
      return box('skills', heading('Active skills'), box('slots', slots), button('Save Loadout', save),
        heading('Learned skills'), !commands.length && note('No skills learned yet.'),
        commands.map(cmd => {
          const mid = cmd.m_command_id, name = commandName(cmd);
          const level = delta => button('+' + delta + ' Lv', () => act('character/level_command',
            { m_command_id: mid, lv: Math.min(50, cmd.lv + delta) }, name + ' leveled up.'), cmd.lv >= 50);
          return box('skill',
            row(img?.('command', opts.boot?.commands?.[mid]?.resource_id || mid, 'prog-icon'),
              h('strong', { text: name }), 'Lv ' + cmd.lv + ' / 50'),
            note(cmd.description), row(level(1), level(10)));
        }));
    }

    function render() {
      if (destroyed) return;
      view++;
      const nav = box('tabs', Object.entries(tabs).map(([key, text]) => h('button', {
        class: 'prog-tab' + (key === tab ? ' active' : ''), type: 'button', text,
        'aria-pressed': String(key === tab), on: { click: () => setSubtab(key) }
      })));
      const content = data ? ({ train, retrofit, mana, skills })[tab](data.character)
        : failure ? row(note(failure), button('Retry', () => load())) : note('Loading progression…');
      panel = h('fieldset', { class: 'prog-panel', disabled: busy }, content);
      const wrap = box('wrap', nav, panel);
      clear(container);
      if (container.appendChild) container.appendChild(wrap);
      else if (container.append) container.append(wrap);
      else container.replaceChildren(wrap);
    }

    function setSubtab(name) {
      if (destroyed || !validTab(name) || tab === name) return;
      tab = name;
      render();
    }

    function destroy() {
      if (destroyed) return;
      destroyed = true;
      request++;
      mounts.delete(container);
      clear(container);
    }

    const api = { destroy, setSubtab };
    mounts.set(container, api);
    load();
    return api;
  }

  return { mount };
});
