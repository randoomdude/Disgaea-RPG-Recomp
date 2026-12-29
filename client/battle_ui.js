(function () {
  'use strict';

  const saveKey = sid => 'dgr.battle.v1.' + sid;
  const speedKey = 'dgr.battle.speed';
  const commandLabels = {
    attack: 'Attack', tower: 'Tower Attack', team: 'Team Attack',
    lift: 'Lift', unlift: 'Put Down', guard: 'Guard'
  };
  const elements = ['🔥', '💧', '🍃', '⭐'];
  const signed = n => (n > 0 ? '+' : '') + n;
  const pretty = value => String(value).replaceAll('_', ' ');
  const compact = new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 1 });
  const number = n => n >= 1000000 ? compact.format(n) : String(n);
  const hitAmount = e => Number.isFinite(e.amount) ? Math.max(0, e.amount) : 0;

  function read(key) {
    try { return localStorage.getItem(key); } catch (_) { return null; }
  }
  function clearSavedSession(sid) {
    try { localStorage.removeItem(saveKey(sid)); } catch (_) { /* Storage denied. */ }
  }
  function hasSavedSession(sid) {
    return !!read(saveKey(sid));
  }

  // The simulator awards flags only on victory. Show progress against the
  // observed counters until then, without changing the simulator's state.
  function progress(mission, state, stage) {
    const t = mission.condition_type, goal = mission.condition_num;
    const s = state.stats, party = state.units.filter(u => u.side === 'P');
    const values = [null, s.kos.length, s.heals, s.spCommands, (stage.clear_num || 0) + 1,
      s.commands, ...s.suffered, ...s.inflicted, s.maxHit, s.taken];
    let count = values[t];
    if (t === 18 || t === 19) count = party.filter(u => u.character_type === t - 17).length;
    if (t === 20 || t === 21) count = party.filter(u => u.gender === t - 19).length;
    if (t === 22) count = party.filter(u => u.alive).length;
    if (count == null) return { label: 'Pending' };
    const limit = (t <= 10 && t !== 4) || t === 17;
    const met = limit ? count <= goal : count >= goal;
    return { met, label: count + (limit ? ' / maximum ' : ' / minimum ') + goal };
  }

  function mount(el, { session, payload, config, isResume = false, deps }) {
    const { h, img, charName, rpc, toast, audio, onComplete, onExit, onReset } = deps;
    const { BattleSim } = window;
    const { seed, battle_session_id: sid, m_stage_id: stageId } = payload.session;
    const stage = payload.stage;
    const hash = BattleSim.hash(payload);
    const version = payload.rules_version || BattleSim.DEFAULT_RULES.rulesVersion;
    const missions = [...(payload.missions || [])];
    if (missions.some(m => m.sort != null)) missions.sort((a,b) => a.sort - b.sort || a.id - b.id);
    const partyByUid = Object.create(null), roster = new Map(), waves = new Map();
    for (const [i, row] of payload.party.entries()) {
      if (!row?.hp) continue;
      const uid = row.uid || 'p' + (i + 1);
      const member = { ...row, uid, side: 'P', maxHp: row.hp };
      partyByUid[uid] = member;
      roster.set(uid, member);
    }
    for (const [i, wave] of payload.waves.entries()) {
      const n = wave.wave ?? i + 1, foes = [];
      for (const [j, entry] of wave.enemies.entries()) {
        const row = payload.enemies[entry.m_enemy_id];
        if (!(row?.hp > 0)) continue;
        const slot = entry.slot ?? j + 1, uid = entry.uid || 'e' + n + '-' + slot;
        const foe = { ...row, uid, side: 'E', slot, maxHp: row.hp };
        roster.set(uid, foe);
        foes.push(foe);
      }
      if (foes.length) waves.set(n, foes.sort((a,b) => a.slot - b.slot));
    }
    const name = uid => {
      const row = roster.get(uid);
      return row?.name || (row?.m_character_id && charName?.(row.m_character_id)) ||
        (row?.side === 'E' ? 'Enemy ' + row.slot : String(uid));
    };
    const skillName = id => payload.commands?.[id]?.name_battle || 'Skill #' + id;
    const matches = s => s && sid != null && stageId != null &&
      String(s.battle_session_id ?? s.id) === String(sid) && String(s.m_stage_id) === String(stageId);
    // The status row can use "id", but battle/end only checks battle_session_id.
    const matchesEnd = request => request?.battle_session_id != null && matches(request) &&
      (request.result === 1 || request.result === 2);

    let sim, pendingEnd, channel, timer, autoTimer;
    let dead = false, draining = false, submitting = false, finished = false;
    let auto = false, speed = read(speedKey) === '2' ? 2 : 1, bossWave = false;
    let actions = [], target, pick, partners = [], confirming = false;
    const tiles = new Map(), handlers = new WeakMap();
    const box = (cls, ...kids) => h('div', { class: 'bui-' + cls }, ...kids);
    const span = (cls, text, title) => h('span', { class: 'bui-' + cls, text, title });
    function button(text, fn, cls = '', title) {
      const node = h('button', { type: 'button', class: 'btn ' + cls, text, title });
      handlers.set(node, fn);
      return node;
    }
    function click(e) {
      const btn = e.target.closest('button');
      if (!dead && btn && !btn.disabled) handlers.get(btn)?.();
    }
    function adjust(e) {
      const slider = e.target;
      if (!slider.matches('.bui-volume')) return;
      audio?.setVolume?.(slider.name, Number(slider.value));
      slider.nextElementSibling.textContent = slider.value;
    }

    const warning = box('warning', 'Reload recovery unavailable');
    const duplicate = box('warning', 'This battle is open in another tab. Play in only one tab to avoid losing progress.');
    const banner = box('banner'), mixer = box('mixer'), log = box('log');
    warning.hidden = duplicate.hidden = banner.hidden = mixer.hidden = log.hidden = true;
    const waveText = span('wave'), actionText = span('count'), badges = box('missions');
    const timeline = box('timeline'), enemies = box('row bui-foes'), party = box('row bui-party');
    const prompt = h('div', { class: 'bui-prompt', role: 'status' });
    const commands = box('commands');
    const autoBtn = button('Auto', toggleAuto, 'small', 'Auto battle · Stage flag ' + (stage.auto_flg ?? '—'));
    const speedBtn = button(speed + '×', () => {
      speed = speed === 1 ? 2 : 1;
      speedBtn.textContent = speed + '×';
      try { localStorage.setItem(speedKey, String(speed)); } catch (_) { warning.hidden = false; }
      applySpeed();
    }, 'small', 'Change battle speed');
    const soundBtn = button('Audio', () => {
      if (mixer.hidden) buildMixer();
      toggle(mixer, soundBtn);
    }, 'small');
    soundBtn.disabled = !audio;
    const logBtn = button('Log', () => {
      toggle(log, logBtn);
      if (!log.hidden) log.scrollTop = log.scrollHeight;
    }, 'small');
    const retreatBtn = button('Retreat', () => confirmEnd(false), 'small bui-danger');
    const debugBtn = config?.battle?.mode === 'trust_client' ?
      button('Debug Claim Win', () => confirmEnd(true), 'small') : null;
    const top = box('top',
      box('stage', h('h3', { text: stage.name || 'Stage ' + stageId }), waveText, actionText, badges),
      box('tools', autoBtn, speedBtn, soundBtn, logBtn, retreatBtn, debugBtn), mixer);
    const arena = box('arena', timeline, enemies, party, box('panel', prompt, commands));
    const root = box('root', warning, duplicate, top, banner, log, arena);
    root.addEventListener('click', click);
    root.addEventListener('input', adjust);
    el.replaceChildren(root);
    arena.hidden = retreatBtn.hidden = logBtn.hidden = true;
    autoBtn.disabled = retreatBtn.disabled = true;
    if (debugBtn) debugBtn.disabled = true;

    function toggle(panel, btn) {
      panel.hidden = !panel.hidden;
      btn.setAttribute('aria-expanded', String(!panel.hidden));
      btn.classList.toggle('on', !panel.hidden);
    }
    function applySpeed() {
      root.style.setProperty('--bui-step', 600 / speed + 'ms');
      audio?.setSpeed?.(speed);
    }
    function buildMixer() {
      const settings = audio?.state?.() || {};
      mixer.replaceChildren();
      for (const [bus, label, fallback] of [['bgm','BGM',60], ['se','SE',80], ['voice','Voice',80]]) {
        const value = settings.volumes?.[bus] ?? fallback;
        let muted = !!settings.muted?.[bus];
        const mute = button('', () => {
          muted = !muted;
          audio?.setMuted?.(bus, muted);
          reflect();
        }, 'small', label + ' mute');
        function reflect() {
          mute.textContent = muted ? 'Unmute' : 'Mute';
          mute.setAttribute('aria-pressed', String(muted));
          mute.classList.toggle('on', muted);
        }
        reflect();
        mixer.append(box('bus', label, h('input', { type: 'range', class: 'bui-volume',
          name: bus, min: 0, max: 100, value, 'aria-label': label + ' volume' }), h('output', { text: value }), mute));
      }
    }
    function stageMusic() {
      audio?.playBgm?.(stage.bgm || 'bgm_battle01', { fallback: 'bgm_battle01' });
    }
    function bossMusic() {
      audio?.playBgm?.(stage.boss_bgm || 'bgm_boss01', { fallback: 'bgm_boss01' });
    }
    function sound(ev) {
      if (!audio) return;
      if (ev.t === 'wave_start') {
        if (bossWave && !ev.boss) stageMusic();
        bossWave = !!ev.boss;
        // AudioEngine handles the boss switch and jingle together on wave_start.
        if (bossWave && !audio.onEvent) bossMusic();
      }
      if (ev.t === 'command' && ev.kind === 'skill') {
        const skills = partyByUid[ev.actor]?.commands;
        ev = { ...ev, category: payload.commands?.[ev.commandId]?.category,
          slot: Array.isArray(skills) ? 1 + skills.findIndex(c => (c?.id ?? c?.[0] ?? c) === ev.commandId) : 0 };
      }
      audio.onEvent?.(ev, { stage, partyByUid, unitsByUid: partyByUid, bossWave, playResultBgm: false });
    }

    function portrait(uid) {
      const id = roster.get(uid)?.m_character_id;
      return id && img ? img('face', id, 'bui-face', '') : span('face bui-placeholder', name(uid).slice(0, 2));
    }
    function drawOrder(uids) {
      timeline.replaceChildren(span('eyebrow', 'Turn order'), ...uids.slice(0, 8).map((uid, i) => {
        const ally = !!partyByUid[uid];
        return h('span', { class: 'bui-turn ' + (ally ? 'bui-ally' : 'bui-foe'),
          title: (i + 1) + ' · ' + name(uid) }, portrait(uid), h('small', { text: i + 1 }));
      }));
    }
    function drawMissions() {
      const flags = sim.missionFlags();
      badges.replaceChildren(...[0,1,2].map(i => {
        const m = missions[i], title = m?.title || 'Mission ' + (i + 1);
        if (!m) return span('mission', '—', title + ' unavailable');
        const { met, label } = sim.state.result ?
          { met: !!flags[i], label: flags[i] ? 'Cleared' : 'Missed' } : progress(m, sim.state, stage);
        const hint = title + ' · ' + label;
        return h('span', { class: 'bui-mission' + (met ? ' bui-met' : ''), tabindex: 0,
          title: hint, 'aria-label': hint, text: (met ? '★ ' : '☆ ') + (i + 1) });
      }));
    }
    function meter(kind, max, initial) {
      const fill = h('i'), label = h('b'), node = span('meter bui-' + kind);
      node.append(fill, label);
      let current;
      function set(value) {
        current = Math.max(0, Math.min(value, max));
        fill.style.width = (max ? current / max * 100 : 0) + '%';
        label.textContent = kind + ' ' + number(current) + ' / ' + number(max);
        node.title = kind + ' ' + current + ' / ' + max;
      }
      set(initial);
      return { node, change: delta => set(current + delta) };
    }
    function makeTile(unit) {
      const uid = unit.uid, row = roster.get(uid), ally = unit.side === 'P';
      const btn = button('', () => select(uid), 'bui-unit ' + (ally ? 'bui-ally' : 'bui-foe'), name(uid));
      const hp = meter('HP', unit.maxHp, unit.hp);
      const sp = ally && meter('SP', sim.rules.maxSp, unit.sp ?? sim.rules.initSp);
      const chips = span('chips');
      const carrying = Array.isArray(unit.carrying) && unit.carrying.length > 0;
      const carried = !!(unit.carried || unit.carriedBy);
      btn.classList.toggle('bui-is-carrying', carrying);
      btn.classList.toggle('bui-is-carried', carried);
      if (carrying) chips.append(span('chip bui-tower', 'Tower ×' + (1 + unit.carrying.length)));
      if (carried) chips.append(span('chip bui-carried', 'Lifted'));
      if (unit.guard) chips.append(span('chip bui-good', 'Guard'));
      for (const b of unit.buffs || []) {
        const text = pretty(b.param).toUpperCase() + ' ' + signed(b.value) + '%';
        chips.append(span('chip ' + (b.value > 0 ? 'bui-good' : 'bui-bad'), text,
          text + (b.turns ? ' · ' + b.turns + ' turns' : '')));
      }
      if (Array.isArray(unit.ailments)) for (const a of unit.ailments) {
        if (a?.kind != null) chips.append(span('chip bui-bad', pretty(a.kind) + ' ' + (a.turns ?? '')));
      }
      if (!ally) elements.forEach((symbol, i) => {
        if (unit.attr?.[i] < 0) chips.append(span('weak', symbol, 'Resistance ' + unit.attr[i] + '%'));
      });
      btn.append(portrait(uid), span('name', name(uid)), hp.node);
      if (sp) btn.append(sp.node);
      if (row?.enemy_type === 2) btn.append(span('boss', 'Boss'));
      btn.append(chips);
      btn.classList.toggle('bui-ko', unit.alive === false);
      btn.disabled = true;
      tiles.set(uid, { btn, hp, sp, base: carrying ? uid : unit.carriedBy });
      return btn;
    }
    function drawWave(n, units) {
      for (const uid of tiles.keys()) if (!partyByUid[uid]) tiles.delete(uid);
      waveText.textContent = 'Wave ' + Math.max(1, Array.from(waves.keys()).indexOf(n) + 1) + ' / ' + waves.size;
      enemies.replaceChildren(...units.slice(0, 5).map(makeTile));
    }
    function syncArena() {
      const { units, wave, actionCount } = sim.state;
      tiles.clear();
      party.replaceChildren(...units.filter(u => u.side === 'P').slice(0, 5).map(makeTile));
      drawWave(wave, units.filter(u => u.side === 'E'));
      actionText.textContent = 'Actions ' + actionCount;
      drawOrder(sim.orderPreview(8));
      drawMissions();
    }
    function partnerEligible(u) {
      if (!u?.alive || u.side !== 'P' || u.uid === sim.state.actor || u.carried || u.carriedBy) return false;
      return !Array.isArray(u.ailments) || !u.ailments.some(a =>
        ['sleep','paralyze'].includes(a?.kind) || [2,3].includes(Number(a?.kind)));
    }
    function select(uid) {
      if (draining || auto || confirming || pendingEnd) return;
      if (!partyByUid[uid]) target = uid;
      else if (pick?.type === 'team') {
        if (partners.includes(uid)) partners = partners.filter(id => id !== uid);
        else if (partners.length < 2) partners.push(uid);
      } else if (pick?.type === 'lift') {
        if (partnerEligible(sim.unit(uid))) act({ type: 'lift', actor: sim.state.actor, target: uid });
        return;
      } else if (pick?.type === 'skill' && pick.targetKind === 3) {
        act({ type: 'skill', actor: sim.state.actor, commandId: pick.commandId, target: uid });
        return;
      }
      controls();
    }
    function choose(option) {
      if (option.type === 'team' || option.type === 'lift' || option.targetKind === 3) {
        pick = option;
        controls();
        return;
      }
      const action = { actor: sim.state.actor, type: option.type };
      if (option.commandId != null) action.commandId = option.commandId;
      if (option.targetKind === 1) action.target = target;
      act(action);
    }
    function resetPick() {
      pick = null;
      partners = [];
      confirming = false;
    }
    function commandButton(o) {
      const skill = o.type === 'skill';
      const count = o.type === 'tower' && Number.isInteger(o.stackSize) && o.stackSize > 1 ? ' ×' + o.stackSize : '';
      const label = skill ? skillName(o.commandId) : commandLabels[o.type] + count;
      const hint = [label, 'One enemy', 'All enemies', 'One ally', 'All allies', 'Self'][o.targetKind];
      const node = button('', () => choose(o), 'bui-command bui-' + o.type,
        o.reason ? pretty(o.reason).toLowerCase() : hint);
      node.append(h('b', { text: label }));
      if (skill) {
        node.append(span('cost', o.sp == null ? '— SP' : o.sp + ' SP'));
        if (o.rank != null) node.append(span('rank', 'R' + o.rank, 'Power rank ' + o.rank));
      }
      if (o.reason) node.append(span('reason', pretty(o.reason).toLowerCase()));
      node.disabled = !o.usable || auto;
      return node;
    }
    function controls() {
      const locked = draining || !!pendingEnd || confirming;
      autoBtn.disabled = !!pendingEnd || confirming;
      autoBtn.classList.toggle('on', auto);
      autoBtn.setAttribute('aria-pressed', String(auto));
      autoBtn.textContent = auto ? 'Pause Auto' : 'Auto';
      retreatBtn.disabled = locked;
      if (debugBtn) debugBtn.disabled = locked;
      for (const { btn } of tiles.values()) btn.disabled = true;
      if (locked) {
        for (const child of commands.children) child.disabled = true;
        return;
      }
      const { actor, options } = sim.pending();
      const team = pick?.type === 'team', lift = pick?.type === 'lift';
      const allySkill = pick?.type === 'skill' && pick.targetKind === 3;
      const allowEnemy = !lift && !allySkill;
      if (!sim.unit(target)?.alive) target = sim.state.units.find(u => u.side === 'E' && u.alive)?.uid;
      for (const [uid, { btn }] of tiles) {
        const unit = sim.unit(uid), ally = unit.side === 'P';
        const selected = ally ? partners.includes(uid) : uid === target && allowEnemy;
        const canPartner = lift || (team && (selected || partners.length < 2));
        const selectable = ally ? allySkill || (canPartner && partnerEligible(unit)) : allowEnemy;
        btn.disabled = auto || !unit.alive || !selectable;
        btn.classList.toggle('bui-active', actor === uid);
        btn.classList.toggle('bui-selected', selected);
        btn.classList.toggle('bui-pick', ally && !btn.disabled);
        btn.setAttribute('aria-pressed', String(selected));
      }
      const cancel = () => { resetPick(); controls(); };
      if (pick) {
        const cancelBtn = button('Cancel', cancel);
        commands.replaceChildren(cancelBtn);
        if (team) {
          prompt.textContent = 'Choose 1–2 partners · ' + partners.length + ' selected · Target ' + name(target);
          const execute = button('Execute', () => act({ actor, type: 'team', partners, target }), 'primary');
          execute.disabled = !partners.length;
          commands.prepend(execute);
        } else prompt.textContent = lift ? 'Choose an ally to lift' : skillName(pick.commandId) + ' · Choose an ally';
      } else {
        prompt.textContent = name(actor) + (auto ? ' · Auto battle' : ' · Target ' + name(target));
        commands.replaceChildren(...options.filter(o => o?.type === 'skill' || Object.hasOwn(commandLabels, o?.type))
          .map(commandButton));
      }
    }

    function describe(e) {
      switch (e.t) {
        case 'wave_start': return 'Wave ' + e.wave + (e.boss ? ' · Boss' : '');
        case 'turn_start': return name(e.actor) + ' takes the turn';
        case 'skip': return name(e.actor) + ' skips a turn · ' + pretty(e.reason);
        case 'command': return name(e.actor) + ' · ' + (e.commandId != null ? skillName(e.commandId) :
          (Object.hasOwn(commandLabels, e.kind) ? commandLabels[e.kind] : pretty(e.kind || 'Command')));
        case 'lift': return name(e.actor) + ' lifts ' + name(e.target) +
          (Array.isArray(e.stack) ? ' · Tower ×' + e.stack.length : '');
        case 'tower_dissolve': return name(e.base) + '’s tower disbands' +
          (e.reason === 'wave' ? ' · Wave cleared' : e.reason === 'base_ko' ? ' · Base knocked out' : '');
        case 'damage': {
          const amount = hitAmount(e);
          return name(e.src) + ' → ' + name(e.dst) + (amount ? ' −' + amount : ' 0') + ' HP' +
            (e.tower && e.hits > 1 && Number.isInteger(e.hit) ? ' · Tower hit ' + (e.hit + 1) + '/' + e.hits : '') +
            (e.crit ? ' · Critical' : '') + (e.weak ? ' · Weak' : '');
        }
        case 'heal': return name(e.dst) + ' recovered ' + e.amount + ' HP';
        case 'ko': return name(e.uid) + ' was knocked out';
        case 'sp': return name(e.uid) + ' ' + signed(e.delta) + ' SP';
        case 'gauge': return name(e.uid) + ' · Gauge ' + signed(Math.round(e.delta));
        case 'buff': return name(e.dst) + ' · ' + pretty(e.param) + ' ' + signed(e.value) + '%';
        case 'ailment': return name(e.dst) + ' · ' + pretty(e.kind) + ' for ' + e.turns + ' turns';
        case 'resist': return name(e.dst) + ' resisted ' + pretty(e.kind);
        case 'evility': return name(e.owner) + ' · Evility #' + e.id;
        case 'log': return e.message || e.text;
        case 'end': return e.result === 2 ? 'Victory' : sim.state.phase === 'Giveup' ? 'Retreated' : 'Defeat';
      }
    }
    function record(e) {
      const text = describe(e);
      if (!text) return;
      const follow = !log.hidden && log.scrollHeight - log.scrollTop - log.clientHeight < 12;
      log.append(h('div', { class: 'bui-entry bui-log-' + e.t, text }));
      if (follow) log.scrollTop = log.scrollHeight;
      return text;
    }
    function animate(e) {
      const text = record(e);
      sound(e);
      const tile = tiles.get(e.actor ?? e.dst ?? e.uid);
      switch (e.t) {
        case 'order': drawOrder(e.uids); return 0;
        case 'wave_start':
          drawWave(e.wave, waves.get(e.wave));
          prompt.textContent = text;
          return 600;
        case 'turn_start':
          for (const [uid, t] of tiles) t.btn.classList.toggle('bui-active', uid === e.actor);
          prompt.textContent = (partyByUid[e.actor] ? 'Party' : 'Enemy') + ' turn · ' + name(e.actor);
          return 180;
        case 'command':
          prompt.textContent = text;
          tile?.btn.classList.add('bui-atk');
          return 350;
        case 'lift':
          syncArena();
          prompt.textContent = text;
          tiles.get(e.target)?.btn.classList.add('bui-atk');
          return 350;
        case 'tower_dissolve':
          // The sim may already be on the next wave. Preserve outgoing HP and KO frames.
          for (const t of tiles.values()) {
            if (e.base == null || t.base !== e.base) continue;
            t.btn.classList.remove('bui-is-carrying', 'bui-is-carried');
            t.btn.querySelector('.bui-tower')?.remove();
            t.btn.querySelector('.bui-carried')?.remove();
            t.base = null;
          }
          prompt.textContent = text;
          return 350;
        case 'heal':
        case 'damage': {
          if (!tile) return 0;
          const heal = e.t === 'heal', amount = hitAmount(e);
          tile.hp.change(heal ? amount : -amount);
          if (!heal) tile.btn.classList.add('bui-hit');
          const prefix = !amount ? '' : heal ? '+' : (e.crit ? 'Crit! ' : '') + (e.weak ? 'Weak! ' : '') + '−';
          const more = e.hits > 1 && e.hit + 1 < e.hits;
          const popup = span('float' + (heal ? ' bui-good' : ''), prefix + number(amount));
          if (e.tower && more) popup.classList.add('bui-quick');
          tile.btn.append(popup);
          return more ? (e.tower ? 350 : 180) : 600;
        }
        case 'ko': tile?.btn.classList.add('bui-ko'); return 250;
        case 'sp': tile?.sp?.change(e.delta); return 0;
        case 'skip': case 'end': prompt.textContent = text; return 600;
        case 'buff': case 'ailment': case 'resist': prompt.textContent = text; return 180;
        default: return 0;
      }
    }
    function drain(events) {
      draining = true;
      controls();
      prompt.textContent = 'Resolving turn…';
      let index = 0;
      function next() {
        if (dead) return;
        for (const { btn } of tiles.values()) {
          btn.classList.remove('bui-atk', 'bui-hit');
          btn.querySelector('.bui-float')?.remove();
        }
        // Batch instant bookkeeping without adding a frame per passive or SP tick.
        while (index < events.length) {
          const delay = animate(events[index++]);
          if (delay) {
            timer = setTimeout(next, delay / speed);
            return;
          }
        }
        draining = false;
        syncArena();
        if (pendingEnd) submit(false);
        else {
          controls();
          scheduleAuto();
        }
      }
      next();
    }
    function scheduleAuto() {
      clearTimeout(autoTimer);
      if (dead || !auto || draining || pendingEnd || sim.pending().kind !== 'input') return;
      autoTimer = setTimeout(() => {
        if (!dead && auto && !draining && !pendingEnd) act();
      }, 300 / speed);
    }
    function toggleAuto() {
      auto = !auto;
      resetPick();
      controls();
      scheduleAuto();
    }
    function act(action) {
      if (dead || draining || pendingEnd) return;
      let events;
      try {
        action ??= sim.autoAction();
        events = sim.act(action);
      } catch (error) {
        auto = false;
        resetPick();
        controls();
        toast?.(pretty(error.message), 'err');
        return;
      }
      actions.push(action);
      resetPick();
      checkpoint();
      drain(events);
    }

    function message(text, ...buttons) {
      banner.hidden = false;
      banner.replaceChildren(h('span', { text }), ...buttons);
    }
    function confirmEnd(debug, recovery = false) {
      auto = false;
      clearTimeout(autoTimer);
      confirming = true;
      controls();
      message(debug ? 'Claim a debug victory and all three missions?' : 'Retreat and record a defeat?',
        button(debug ? 'Claim Win' : 'Confirm Retreat', () => {
          banner.hidden = true;
          if (!debug && !recovery) {
            act({ type: 'retreat', actor: sim.state.actor });
            return;
          }
          pendingEnd = { battle_session_id: sid, m_stage_id: stageId, result: debug ? 2 : 1,
            stage_mission: debug ? [1,1,1] : [] };
          checkpoint();
          submit(true);
        }, 'danger'),
        button('Cancel', () => {
          banner.hidden = true;
          resetPick();
          if (recovery) resumeOptions();
          else controls();
        }));
    }
    function checkpoint() {
      if (sim?.pending().kind === 'end' && !pendingEnd) pendingEnd = sim.endParams();
      if (pendingEnd) auto = false;
      const data = { rules_version: version, seed, payload_hash: hash, actions,
        state_hash: sim ? BattleSim.hash(sim.state) : null, saved_at: Date.now(), pending_end: pendingEnd };
      try { localStorage.setItem(saveKey(sid), JSON.stringify(data)); }
      catch (_) { warning.hidden = false; }
    }
    function retry(text) {
      message(text, button('Retry Submit', () => submit(true), 'primary'));
    }
    function changedSession() {
      const text = 'Battle outcome unconfirmed. The active session changed or ended.';
      message(text, button('Return to stages', () => onExit?.()));
      toast?.(text, 'err');
    }
    async function sameSession() {
      const status = await rpc('battle/status');
      return status?.active && matches(status.session);
    }
    async function submit(reconcile) {
      if (dead || submitting || finished || !pendingEnd) return;
      submitting = true;
      controls();
      prompt.textContent = 'Submitting result…';
      message(reconcile ? 'Checking active session…' : 'Submitting result…');
      let result;
      try {
        if (!matchesEnd(pendingEnd) || (reconcile && !await sameSession())) {
          if (!dead) changedSession();
          return;
        }
        if (dead) return;
        result = await rpc('battle/end', pendingEnd);
      } catch (_) {
        if (!dead) {
          prompt.textContent = 'Result pending';
          retry('Submission unconfirmed. Retry to check the session and submit the same result.');
        }
        return;
      } finally {
        submitting = false;
      }
      finished = true;
      clearSavedSession(sid);
      if (dead) return;
      message('Result submitted.');
      // Manual recovery retreats and debug claims may lack a terminal simulator state.
      const state = sim?.state.result ? sim.state : { result: pendingEnd.result };
      try { await onComplete?.(result, state); }
      catch (error) { toast?.(error.message, 'err'); }
    }
    async function abandon() {
      message('Checking active session…');
      try {
        const active = await sameSession();
        if (dead) return;
        if (!active) return changedSession();
        await onReset();
      } catch (error) {
        if (!dead) {
          toast?.(error.message, 'err');
          resumeOptions();
        }
      }
    }
    function resumeOptions() {
      message('No matching battle save could be verified. Restart with the same waves or leave this battle.',
        button('Restart Wave 1', start, 'primary'), button('Retreat', () => confirmEnd(false, true)),
        button('Abandon', abandon, 'danger'));
    }
    function start() {
      try { sim = BattleSim.create(payload, { seed }); }
      catch (error) {
        message(error.message, button('Return to stages', () => onExit?.()), button('Abandon', abandon));
        return;
      }
      arena.hidden = retreatBtn.hidden = logBtn.hidden = false;
      banner.hidden = true;
      checkpoint();
      // create() already advanced through any faster enemy turns. Start from
      // the wire HP/SP and retain outgoing tiles until their last hit plays.
      party.replaceChildren(...Object.values(partyByUid).slice(0, 5).map(makeTile));
      actionText.textContent = 'Actions 0';
      drawMissions();
      drain(sim.state.log);
    }
    function resume(saved) {
      if (!saved || saved.rules_version !== payload.rules_version || saved.payload_hash !== hash ||
          saved.seed !== seed || !Array.isArray(saved.actions)) return resumeOptions();
      let replayed;
      try { replayed = BattleSim.replay(payload, seed, saved.actions); }
      catch (_) { return resumeOptions(); }
      if (BattleSim.hash(replayed.state) !== saved.state_hash ||
          (saved.pending_end != null && replayed.pending().kind !== 'end')) return resumeOptions();
      sim = replayed;
      actions = saved.actions;
      if (replayed.pending().kind === 'end') {
        pendingEnd = replayed.endParams();
        checkpoint();
        retry('Battle finished. Verify the session to submit the result.');
        return;
      }
      arena.hidden = retreatBtn.hidden = logBtn.hidden = false;
      syncArena();
      sim.state.log.forEach(record);
      bossWave = sim.state.bgm === 'boss';
      if (bossWave) bossMusic();
      controls();
    }
    function watchTabs() {
      try {
        channel = new BroadcastChannel('dgr.battle');
        channel.onmessage = ({ data }) => {
          if (dead || finished || data?.sid !== sid) return;
          duplicate.hidden = false;
          if (data.type === 'open') channel.postMessage({ type: 'active', sid });
        };
        channel.postMessage({ type: 'open', sid });
      } catch (_) { /* Cross-tab notifications are optional. */ }
    }
    function destroy() {
      if (dead) return;
      dead = true;
      audio?.setSpeed?.(1);
      auto = false;
      clearTimeout(timer);
      clearTimeout(autoTimer);
      if (channel) {
        channel.onmessage = null;
        channel.close();
      }
      root.removeEventListener('click', click);
      root.removeEventListener('input', adjust);
      root.remove();
      audio?.stopBgm?.(0.5);
    }

    if (session && !matches(session)) {
      changedSession();
      return { destroy };
    }
    applySpeed();
    stageMusic();
    watchTabs();
    let saved;
    try { saved = JSON.parse(read(saveKey(sid))); } catch (_) { /* Unreadable save. */ }
    // A stored result is only a hint to replay, never a submission request.
    if (isResume || saved?.pending_end != null) resume(saved);
    else start();
    return { destroy };
  }

  window.BattleUI = { mount, clearSavedSession, hasSavedSession };
})();
