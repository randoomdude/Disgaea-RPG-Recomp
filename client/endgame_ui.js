(function (root) {
  'use strict';

  const pageSize = 60;
  const rewards = {
    1: ['Item', 'items'], 2: ['Character', 'characters'], 3: ['Weapon', 'weapons'],
    4: ['Armor', 'equipments'], 6: ['Home customization'], 8: ['Innocent', 'innocents'],
    9: ['Memory'], 10: ['Award']
  };
  const format = value => Number(value ?? 0).toLocaleString('en-US');
  const errorText = error => error?.message || String(error);
  const matches = (q, ...values) => values.some(value => String(value ?? '').toLowerCase().includes(q));

  function mount(container, opts) {
    const { h, img, rpc, getJSON, toast, onDeckChange, onUpdated, onStartStage, onSkipStage,
      onReadStory, onStartTower, onStartItemWorld } = opts.deps;
    const div = (cls, ...kids) => h('div', { class: 'eg-' + cls }, ...kids);
    const badge = (text, state) => div('badge' + (state ? ' eg-' + state : ''), text);
    const info = (title, ...kids) => div('info', h('strong', {}, title), ...kids);
    const empty = text => div('empty', text);
    const wrap = div('wrap');
    let mode, reload, deck, notice, search, generation = 0, destroyed = false, busy = false;
    let panels = [];

    function guard(fn) {
      const token = generation;
      return () => { if (!destroyed && token === generation) return fn(); };
    }

    function button(label, click, disabled = false, attrs = {}) {
      const btn = h('button', {
        type: 'button', class: 'btn eg-btn', disabled, ...attrs,
        on: { click: guard(() => { if (!btn.disabled) return click(); }) }
      }, label);
      return btn;
    }

    function setBusy(value) {
      busy = value;
      for (const panel of panels) for (const btn of panel.enabled) btn.disabled = value;
    }

    // Gates, search results and stage details can each be replaced independently.
    function panel(cls) {
      const node = div(cls), enabled = [];
      let revision = 0;
      const current = token => !destroyed && token === revision && panels.includes(region);
      function reset(...kids) {
        revision++;
        enabled.length = 0;
        node.replaceChildren(...kids);
      }
      function control(label, click, disabled) {
        const token = revision;
        return button(label, () => { if (current(token)) return click(); }, disabled);
      }
      function action(label, run, disabled = false) {
        const token = revision;
        const btn = control(label, async () => {
          if (busy) return;
          setBusy(true);
          try { await run(); }
          catch (error) {
            if (current(token)) toast?.(errorText(error), 'err');
          } finally {
            if (!destroyed) setBusy(false);
          }
        }, busy || disabled);
        if (!disabled) enabled.push(btn);
        return btn;
      }
      async function load(request, render) {
        reset(div('loading', 'Loading…'));
        const token = revision;
        try {
          const result = await request();
          if (current(token)) render(result);
        } catch (error) {
          if (!current(token)) return;
          reset();
          node.replaceChildren(div('error', errorText(error), control('Retry', () => load(request, render))));
          toast?.(errorText(error), 'err');
        }
      }
      const region = { node, enabled, reset, control, action, load };
      panels.push(region);
      return region;
    }

    function pill(label, selected, choose) {
      return button(label, choose, false, {
        class: 'btn small eg-pill' + (selected ? ' active on' : ''), 'aria-pressed': String(selected)
      });
    }

    function updateBar() {
      deck.replaceChildren(...Array.from({ length: 10 }, (_, i) => {
        const no = i + 1, name = opts.decks?.find(d => Number(d.deck_no) === no)?.name;
        return h('option', { value: String(no) }, 'Deck ' + no + (name ? ' – ' + name : ''));
      }));
      deck.value = String(opts.deckNo ?? 1);
      notice.replaceChildren(...(opts.hasSession ? [badge('Active battle session', 'locked')] : []));
    }

    function campaigns(bar) {
      const gates = panel('gates'), list = panel('list'), detail = panel('detail');
      const cats = div('cats'), pager = div('pager');
      let category = null, offset = 0, episodeId = null, gateId = null, gateRequest, gateLoadOk = false;
      const gateCards = new Map();
      const setCardClass = (el, cls) => {
        if (typeof el.setAttribute === 'function') el.setAttribute('class', cls);
        else el.class = cls;
      };
      const highlightGate = () => {
        for (const [id, el] of gateCards) setCardClass(el, 'eg-gate-card' + (gateId === id ? ' active' : ''));
      };
      wrap.replaceChildren(bar, gates.node, cats, div('split', div('browser', list.node, pager), detail.node));

      function stageRow(st) {
        const locked = !!opts.hasSession;
        const noSkip = opts.config?.battle?.mode === 'authentic' && !(st.skip_flg === 1 && st.cleared);
        return div('row',
          info(st.name,
            div('meta', 'Proper Lv ' + String(st.proper_level ?? '-') + ' · AP ' + st.act + ' · EXP ' + format(st.exp)),
            div('meta', 'Missions ' + st.missions_cleared + ' / 3')),
          st.cleared ? badge('Cleared', 'clear') : badge('Uncleared'),
          st.is_combat ? [
            detail.action('Fight', () => onStartStage(st), locked),
            ...[1, 3].map(n => detail.action('Skip ×' + n, () => onSkipStage(st, n), locked || noSkip))
          ] : st.m_story_id > 0 && detail.action('Read Story', () => onReadStory(st)));
      }

      function showGate(gate) {
        episodeId = null;
        gateId = gate.m_area_id;
        highlightGate();
        detail.reset();
        detail.node.replaceChildren(h('h3', {}, gate.name),
          ...(gate.stages.length ? gate.stages.map(stageRow) : [empty('No stages.')]));
      }

      function loadEpisode(id) {
        gateId = null;
        episodeId = id;
        highlightGate();
        return detail.load(() => getJSON('/client/api/episode/' + id), ({ episode, areas }) => {
          const rows = areas.map(area => div('area', h('h4', {}, area.name),
            area.heading && div('meta', area.heading), area.description && div('meta', area.description),
            area.stages.length ? area.stages.map(stageRow) : empty('No stages.')));
          detail.node.replaceChildren(h('h3', {}, episode.name), ...(rows.length ? rows : [empty('No areas.')]));
        });
      }

      const unlocked = guard(async () => {
        // The parent may already refresh this view while updating the inventory.
        const previous = gateRequest;
        await onUpdated?.();
        if (destroyed || !panels.includes(gates)) return;
        await (previous === gateRequest ? loadGates() : gateRequest);
        if (!destroyed && panels.includes(gates) && gateLoadOk) toast?.('Gate unlocked', 'ok');
      });
      async function unlock(gate) {
        await rpc('gate/unlock', { m_area_id: gate.m_area_id });
        return unlocked();
      }

      function loadGates() {
        gateLoadOk = false;
        gateRequest = gates.load(() => getJSON('/client/api/gates'), ({ gate_keys, gates: rows }) => {
          gateLoadOk = true;
          gateCards.clear();
          const isUnlimited = opts.config?.gacha?.mode === 'unlimited';
          const noKeys = !isUnlimited && gate_keys <= 0;
          const unlockLabel = isUnlimited ? 'Unlock (+1 Free)' : 'Unlock (-1 Key)';
          gates.node.replaceChildren(h('h3', { style: { 'grid-column': '1 / -1' } },
            'Dark Gates ', badge('Gate Keys: ' + gate_keys)),
            ...rows.map(gate => {
              const card = div('gate-card' + (gateId === gate.m_area_id ? ' active' : ''),
                info(gate.name, div('meta', 'Keys Used: ' + gate.use_item_num + ' / ' + gate.max_use_item)),
                gates.action(unlockLabel, () => unlock(gate), noKeys || gate.use_item_num >= gate.max_use_item),
                gates.control('View Stages', () => showGate(gate)));
              gateCards.set(gate.m_area_id, card);
              return card;
            }));
          if (gateId != null) {
            const gate = rows.find(g => g.m_area_id === gateId);
            if (gate) showGate(gate);
            else clearDetail();
          }
        });
        return gateRequest;
      }

      function clearDetail() {
        episodeId = gateId = null;
        highlightGate();
        detail.reset(empty('Select an episode or gate to view stages.'));
      }

      function browse(nextCategory, start) {
        category = nextCategory;
        offset = start;
        clearDetail();
        return loadList();
      }

      function loadList() {
        pager.replaceChildren();
        const q = search.value.trim();
        const url = '/client/api/campaigns?limit=' + pageSize + '&offset=' + offset +
          (category == null ? '' : '&episode_type=' + category) + (q ? '&q=' + encodeURIComponent(q) : '');
        return list.load(() => getJSON(url), ({ categories, total, episodes }) => {
          const count = categories.reduce((sum, c) => sum + c.count, 0);
          cats.replaceChildren(pill('All (' + count + ')', category == null, () => browse(null, 0)),
            ...categories.map(c => pill(c.label + ' (' + c.count + ')', category === c.episode_type,
              () => browse(c.episode_type, 0))));
          const rows = episodes.map(ep => div('row',
            info(list.control(ep.name, () => loadEpisode(ep.id)),
              div('meta', ep.area_count + ' areas · ' + ep.stage_count + ' stages · ' + ep.combat_stage_count + ' combat')),
            badge(ep.cleared_count + ' / ' + ep.stage_count + ' cleared', ep.cleared ? 'clear' : '')));
          list.node.replaceChildren(...(rows.length ? rows : [empty('No matching episodes.')]));
          pager.replaceChildren(list.control('Prev', () => browse(category, offset - pageSize), offset === 0),
            (total ? offset + 1 : 0) + '–' + Math.min(total, offset + pageSize) + ' / ' + total,
            list.control('Next', () => browse(category, offset + pageSize), offset + pageSize >= total));
        });
      }

      return {
        filter: () => browse(category, 0),
        load() {
          const requests = [loadGates(), loadList()];
          if (episodeId != null) requests.push(loadEpisode(episodeId));
          else if (gateId != null) detail.reset(empty('Select a gate to view stages.'));
          else clearDetail();
          return Promise.all(requests);
        }
      };
    }

    function reward(p) {
      if (!p?.present_type) return null;
      const [label, table] = rewards[p.present_type] || ['Reward'];
      const title = opts.boot?.[table]?.[p.present_id]?.name || label + ' #' + p.present_id;
      return div('reward', title + ' ×' + p.present_num + (p.present_rarity ? ' · Rarity ' + p.present_rarity : ''));
    }

    function enemy(e) {
      return div('enemy', e.name + ' · Lv ' + e.lv + ' · HP ' + format(e.hp),
        ['Fire', 'Water', 'Wind', 'Star'].map(label => {
          const val = e['attr_' + label.toLowerCase()];
          return val ? badge(label + ' ' + val + '%', val < 0 ? 'weak' : 'resist') : null;
        }));
    }

    function floorCard(floor, list) {
      return div('floor',
        info('Floor #' + floor.no + ' · ' + floor.name, div('meta', 'Proper Lv ' + String(floor.proper_level ?? '-'))),
        floor.floor_type >= 2 && badge('Boss / Milestone', 'boss'),
        floor.cleared && badge('Cleared', 'clear'), !floor.unlocked && badge('Locked', 'locked'),
        div('enemies', floor.enemies.map(enemy)), reward(floor.reward),
        list.action('Challenge Floor', () => onStartTower(floor), !!opts.hasSession || !floor.unlocked));
    }

    function gearCard(gear, list) {
      const rarity = gear.rarity_value < 40 ? 'Common' : gear.rarity_value < 70 ? 'Rare' : 'Legendary';
      const stats = ['hp', 'atk', 'def', 'inte', 'res', 'spd'].map(key =>
        (key === 'inte' ? 'INT' : key.toUpperCase()) + ' ' + format(gear.stats[key])).join(' · ');
      const done = !!gear.all_clear_flg, next = gear.next_floor;
      return div('gear', img('equipment', gear.icon_no || gear.id, 'eg-icon', gear.name),
        info(gear.name + ' #' + gear.id, div('stats', stats)),
        badge(gear.kind === 'weapon' ? 'Weapon' : 'Armor'), badge('Rank ' + gear.item_rank),
        badge('Rarity ' + gear.rarity_value + ' · ' + rarity), badge('Lv ' + gear.lv + '/' + gear.lv_max),
        done ? badge('All Clear', 'clear') : [
          next != null && badge('Next Floor ' + next), gear.boss_label && badge(gear.boss_label, 'boss')
        ],
        list.action('Dive Floor' + (next == null ? '' : ' ' + next), () => onStartItemWorld(gear),
          !!opts.hasSession || done || next == null));
    }

    // Tower and Item World return complete indexes. Apply the latest filters even during a reload.
    function index(bar, summary, filters, hide) {
      const tower = mode === 'tower';
      const list = panel('list');
      const choices = tower ? {
        All: () => true, Unlocked: f => f.unlocked, 'Boss & Milestone': f => f.floor_type >= 2,
        Uncleared: f => !f.cleared
      } : {
        All: () => true, Weapons: g => g.kind === 'weapon', Armor: g => g.kind === 'equipment',
        'Boss Ready': g => g.next_boss_type > 0
      };
      let selected = 'All', rows;
      wrap.replaceChildren(bar, list.node);
      function filter() {
        filters.replaceChildren(...Object.keys(choices).map(label =>
          pill(label, label === selected, () => { selected = label; filter(); })));
        if (!rows) return;
        const q = search.value.trim().toLowerCase();
        const results = rows.filter(choices[selected]).filter(row => tower
          ? matches(q, 'Floor #' + row.no, 'Floor ' + row.no, row.name, ...row.enemies.map(e => e.name))
          : !(hide.checked && row.all_clear_flg) && matches(q, row.name, '#' + row.id, 'Rank ' + row.item_rank));
        list.reset();
        const card = tower ? floorCard : gearCard;
        list.node.replaceChildren(...(results.length ? results.map(row => card(row, list)) :
          [empty(tower ? 'No matching floors.' : 'No matching gear.')]));
      }
      filter();
      return {
        filter,
        load() {
          rows = null;
          summary.replaceChildren();
          return list.load(() => rpc(tower ? 'tower/index' : 'item_world/index'), data => {
            if (tower) summary.replaceChildren('Highest Cleared: Floor ' + data.current_floor + ' / ' + data.max_floor);
            rows = tower ? data.floors : [...data.weapons, ...data.equipments];
            filter();
          });
        }
      };
    }

    function setMode(next) {
      if (destroyed || !['campaigns', 'tower', 'item_world'].includes(next)) return;
      if (mode === next) return refresh();
      generation++;
      panels = [];
      mode = next;
      const summary = h('strong', {}), filters = div('cats');
      const change = guard(() => view.filter());
      const hide = h('input', { type: 'checkbox', on: { change } });
      deck = h('select', { 'aria-label': 'Deck', on: { change: guard(() => {
        opts = { ...opts, deckNo: Number(deck.value) };
        return onDeckChange(opts.deckNo);
      }) } });
      notice = h('span', { role: 'status' });
      search = h('input', { class: 'eg-search', type: 'search', value: '', placeholder: 'Search',
        'aria-label': 'Search', on: { input: change } });
      const bar = div('bar', mode === 'tower' && summary, deck, notice, mode !== 'campaigns' && filters,
        mode === 'item_world' && h('label', {}, hide, 'Hide Cleared'), search);
      const view = mode === 'campaigns' ? campaigns(bar) : index(bar, summary, filters, hide);
      reload = view.load;
      return refresh();
    }

    function refresh(nextOpts) {
      if (destroyed) return;
      opts = { ...opts, ...nextOpts };
      if (nextOpts?.mode && nextOpts.mode !== mode) return setMode(nextOpts.mode);
      updateBar();
      return reload();
    }

    function destroy() {
      if (destroyed) return;
      destroyed = true;
      panels = [];
      wrap.remove();
    }

    container.replaceChildren(wrap);
    setMode(['tower', 'item_world'].includes(opts.mode) ? opts.mode : 'campaigns');
    return { destroy, setMode, refresh };
  }

  if (typeof module === 'object' && module.exports) module.exports = { mount };
  else root.EndgameUI = { mount };
})(typeof window === 'object' ? window : globalThis);
