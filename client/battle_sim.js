(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.BattleSim = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const DEFAULT_RULES = {
    rulesVersion: 'p3.5', damageModel: 'jp_hatena_rational',
    gaugeMode: 'disgaea_rpg', waveResetPlayerGauge: true,
    buffCap: 500, debuffCap: 80, initSp: 20, maxSp: 100, turnStartSp: 10,
    enemyUsesSp: false, wmBonusPerLv: 2, enableGuard: false,
    enableTower: true, maxLiftsPerTurn: 10, enableTeamAttack: true, teamSpPerMember: 1,
    maxActions: 999, varianceMin: 0.95, varianceRange: 0.10,
    poisonPct: 25, poisonCanKo: false, guardFactor: 0.5,
    guardSp: 10, guardPos: 300, teamBonusPct: 10, partnerGaugeCost: 300, selfDamageCanKo: true
  };
  class InvalidAction extends Error {
    constructor(reason) {
      super(reason);
      this.name = 'InvalidAction';
    }
  }
  const effects = new Map();
  let ai = {}, advanced = {};
  const clamp = (x, lo, hi) => Math.max(lo, Math.min(hi, x));
  const clone = obj => JSON.parse(JSON.stringify(obj));
  const list = value => Array.isArray(value) ? value : [value ?? 0];
  const statNames = ['', 'hp', 'atk', 'def', 'inte', 'res', 'spd', 'crt', 'crd'];
  const conditions = ['', 'poison', 'paralyze', 'sleep', 'forget'];
  const critBase = [[4,125], [10,140], [4,180], [8,150], [20,125],
                    [20,125], [4,180], [10,140], [4,180], [10,140]];
  const paramName = p => statNames[p] || (p === 'int' ? 'inte' : p);
  const ailmentId = k => +k || conditions.indexOf(k);
  const has = (u, k) => u.ailments.some(a => ailmentId(a.kind) === k);
  const disabled = u => has(u, 2) || has(u, 3);
  const active = u => u.alive && !u.carried && !u.carriedBy;

  // SplitMix32 expands even a zero seed into four words for xoshiro128**.
  function expand(seed) {
    return Array.from({length: 4}, () => {
      seed = (seed + 0x9e3779b9) >>> 0;
      let z = Math.imul(seed ^ seed >>> 16, 0x21f0aaad);
      z = Math.imul(z ^ z >>> 15, 0x735a2d97);
      return (z ^ z >>> 15) >>> 0;
    });
  }
  const rotl = (x, n) => (x << n | x >>> (32 - n)) >>> 0;
  function roll(rng) {
    const [a,b,c,d] = rng;
    const value = Math.imul(rotl(Math.imul(b, 5), 7), 9) >>> 0;
    rng[0] = (a ^ d ^ b) >>> 0;
    rng[1] = (b ^ c ^ a) >>> 0;
    rng[2] = (c ^ a ^ (b << 9)) >>> 0;
    rng[3] = rotl(d ^ b, 11);
    return value / 4294967296;
  }

  // Canonical JSON sorts object keys, retaining array order. Hash UTF-8 bytes.
  function hash(state) {
    const json = JSON.stringify(state, (_, value) => {
      if (!value || typeof value !== 'object' || Array.isArray(value)) return value;
      return Object.fromEntries(Object.keys(value).sort().map(k => [k, value[k]]));
    });
    let h = 0x811c9dc5;
    for (const byte of new TextEncoder().encode(json)) h = Math.imul(h ^ byte, 0x01000193);
    return (h >>> 0).toString(16).padStart(8, '0');
  }

  function interpCommand(cmd, lv = 1) {
    lv = clamp(Number(lv) || 1, 1, 50);
    function interpolate(a, b = a, c = b, d = c) {
      const [x, y, start, end] = lv <= 30 ? [a,b,1,30] : lv <= 40 ? [b,c,30,40] : [c,d,40,50];
      return Math.round(x + (y - x) * (lv - start) / (end - start));
    }
    const types = cmd.types || [];
    const values = types.map((_, i) => interpolate(cmd.v_min?.[i] ?? 0,
      cmd.v_max?.[30]?.[i], cmd.v_max?.[40]?.[i], cmd.v_max?.[50]?.[i]));
    const turns = types.map((_, i) => {
      const lo = cmd.sub_min?.[i] ?? 0, hi = cmd.sub_max;
      if (Array.isArray(hi)) return Math.round(lo + ((hi[i] ?? lo) - lo) * (lv - 1) / 49);
      return interpolate(lo, hi?.[30]?.[i], hi?.[40]?.[i], hi?.[50]?.[i]);
    });
    const power = values[types.indexOf(1)] ?? 0;
    const rank = 1 + [60,80,100,120,140,160,180,200,220,240,270,300,340,380,430,480,540]
      .filter(n => power >= n).length;
    return {...cmd, lv, sp: interpolate(...list(cmd.sp)), values, turns, power, rank};
  }

  function buffSum(u, param, rules, match = () => true) {
    const key = paramName(param);
    const sum = (u.buffs || []).reduce((s,b) =>
      paramName(b.param) === key && match(b) ? s + b.value : s, 0);
    return clamp(sum, -rules.debuffCap, rules.buffCap);
  }
  function stat(u, param, rules) {
    const name = paramName(param);
    if (name === 'hp') return u.maxHp;
    const value = name === 'crt' ? u.critRate : name === 'crd' ? u.critDmg : u.stats[name];
    const pct = buffSum(u, name, rules);
    return Math.max(0, name === 'crt' || name === 'crd' ? value + pct : value * (1 + pct / 100));
  }
  function damageFilter(b, opts) {
    const kind = opts.kind ?? 'attack', count = opts.targetCount ?? 1;
    switch (b.kind) {
      case 'attack': return kind === 'attack';
      case 'command': return kind === 'skill' && (!b.category || b.category === opts.category);
      case 'single': return count === 1;
      case 'target_all': return count > 1;
      case 'attr': return b.attr === (opts.attr || 0);
      default: return true;
    }
  }
  function baseDamage(A, D, power = 100, model = 'jp_hatena_rational') {
    if (!(A > 0) || !(power > 0)) return 0;
    const p = power / 100;
    if (model === 'legacy_p3_1') return A * A / Math.max(1, A + D) * p;
    const r = A / Math.max(1, D);
    if (model === 'jp_wiki_expr') {
      const k = p / 4;
      return Math.max(0, 0.5 * A * (r * r + (1 - k) * r - k) / r) * p;
    }
    return Math.max(0, 0.6 * A * (0.8 * r * r + r - 0.3) / (r + 0.1)) * p;
  }
  function calcDamage(src, dst, opts = {}) {
    const rules = {...DEFAULT_RULES,...opts.rules};
    const random = opts.random || (typeof opts.rng === 'function' ? opts.rng : () => roll(opts.rng));
    const expected = opts.expected ?? (!opts.random && !opts.rng);
    const rel = opts.rel || 2, attr = opts.attr || 0;
    const A = stat(src, rel === 11 ? 2 : rel, rules);
    const D = rel === 11 ? Math.min(stat(dst, 3, rules), stat(dst, 5, rules))
      : stat(dst, rel === 4 || rel === 5 ? 5 : 3, rules);
    const resist = attr ? (dst.attr[attr - 1] || 0) + buffSum(dst, 'attr_' + attr, rules) : 0;
    const crit = !expected && random() < stat(src, 7, rules) / 100;
    const variance = expected ? 1 : rules.varianceMin + rules.varianceRange * random();
    const match = b => damageFilter(b, opts);
    const bonus = Math.max(0, 1 + buffSum(opts.damageUpSource ?? src, 'damage_up', rules, match) / 100) *
      Math.max(0, 1 - buffSum(dst, 'damage_down', rules, match) / 100);
    const total = baseDamage(A, D, opts.power ?? 100, opts.damageModel || rules.damageModel) *
      Math.max(0, 1 - resist / 100) * (crit ? stat(src, 8, rules) / 100 : 1) *
      variance * bonus * (dst.guard ? rules.guardFactor : 1);
    const distribution = opts.variance || opts.variance_rates;
    const weights = distribution?.length ? distribution : [100];
    const sum = weights.reduce((s,x) => s + Math.max(0,x), 0);
    const hits = weights.map(w => total > 0 && w > 0 ? Math.max(1, Math.floor(total * w / sum)) : 0);
    return {hits, total: hits.reduce((a,b) => a+b, 0), crit, attr, weak: resist < 0};
  }

  const gauge = value => clamp(Math.round(value * 1e6) / 1e6, 0, 1000);
  const priority = (a,b) => b.prio - a.prio || (a.side === b.side ? a.slot - b.slot : a.side === 'P' ? -1 : 1);
  const speed = (u,rules) => Math.max(1, stat(u, 6, rules));
  const tickRate = (u,rules) => rules.gaugeMode === 'disgaea_rpg'
    ? (Math.max(0, stat(u, 6, rules)) + 50) / 8 : speed(u, rules);
  function nextActor(units, rules) {
    const racers = units.filter(active).map(u => ({u, rate: tickRate(u, rules)}));
    if (!racers.length) return null;
    let first, time = Infinity;
    for (const {u, rate} of racers) {
      const t = (1000 - u.pos) / rate;
      if (t < time || (t === time && priority(u, first) < 0)) {
        first = u;
        time = t;
      }
    }
    for (const {u, rate} of racers) u.pos = u === first ? 1000 : gauge(u.pos + rate * time);
    return first;
  }

  function baseStat(row, key, side, rules) {
    const base = row[key] || 0;
    if (side !== 'P' || !row.weapon_type) return base;
    const weapon = row.weapon_stats ? row.weapon_stats[key] || 0 :
      (key === 'atk' || key === 'inte' ? base : 0);
    return base + weapon * (row.wm_lv || 0) * rules.wmBonusPerLv / 100;
  }
  function buildUnit(row, side, slot, uid, payload, rules) {
    // The wire format already includes gear and the resolved resist/weapon rows.
    const weapon = row.weapon_type ?? (side === 'E' ? row.best_weapon_type : 0) ?? 0;
    const [critRate, critDmg] = payload.crit?.[weapon] || critBase[weapon] || critBase[0];
    const stats = {};
    const maxHp = baseStat(row,'hp',side,rules);
    for (const name of statNames.slice(2,7)) stats[name] = baseStat(row,name,side,rules);
    return {
      uid, side, slot, ref: (side === 'P' ? row.t_character_id : row.m_enemy_id) ?? slot,
      character_type: row.character_type || 0, gender: row.gender || 0,
      weapon_type: weapon, best_weapon_type: row.best_weapon_type ?? weapon,
      maxHp, hp: maxHp, sp: clamp(rules.initSp, 0, rules.maxSp),
      stats, critRate, critDmg, attr: row.attr || [0,0,0,0], resist: row.resist || [0,0,0,0],
      pos: 0, prio: row.prio || 0, buffs: [], ailments: [], guard: false,
      carrying: [], carried: false, carriedBy: null, liftsThisTurn: 0,
      commands: (row.commands || []).filter(Boolean).map(c => Array.isArray(c) ?
        {id:c[0], lv:c[1]} : typeof c === 'number' ? {id:c, lv:1} : c).filter(c => c.id),
      alive: maxHp > 0, turns: 0, aiUses: {}, angryFired: [], hitSinceTurn: false
    };
  }

  function missionFlags(state, payload) {
    const party = state.units.filter(u => u.side === 'P');
    const s = state.stats;
    function pass(m) {
      if (!m || state.result !== 2) return false;
      const type = m.condition_type, n = m.condition_num;
      switch (type) {
        case 1: return s.kos.length <= n;
        case 2: return s.heals <= n;
        case 3: return s.spCommands <= n;
        case 4: return (payload.stage?.clear_num || 0) + 1 >= n;
        case 5: return s.commands <= n;
        case 6: case 7: case 8: case 9: case 10: return s.suffered[type - 6] <= n;
        case 11: case 12: case 13: case 14: case 15: return s.inflicted[type - 11] >= n;
        case 16: return s.maxHit >= n;
        case 17: return s.taken <= n;
        case 18: case 19: return party.filter(u => u.character_type === type - 17).length >= n;
        case 20: case 21: return party.filter(u => u.gender === type - 19).length >= n;
        case 22: return party.filter(u => u.alive).length >= n;
        case 23: case 24: return false; // Event boost roster is outside this payload.
        default: return false;
      }
    }
    const rows = [...(payload.missions || [])];
    // Unnumbered rows arrive in server sort order.
    if (rows.some(m => m.sort != null)) rows.sort((a,b) => a.sort - b.sort || a.id - b.id);
    return [0,1,2].map(i => Number(pass(rows[i])));
  }

  function create(input, options = {}) {
    const payload = clone(input || {});
    const rules = {...DEFAULT_RULES, ...options.rules};
    const seed = (options.seed ?? payload.session?.seed ?? 0) >>> 0;
    const waves = [];
    for (const [i,w] of (Array.isArray(payload.waves) ? payload.waves : []).entries()) {
      if (!Array.isArray(w?.enemies)) continue;
      const enemies = w.enemies.filter(e => {
        const row = payload.enemies?.[e?.m_enemy_id];
        return row && Number.isFinite(row.hp) && row.hp > 0;
      }).sort((a,b) => a.slot - b.slot);
      if (enemies.length) waves.push({wave: w.wave ?? i + 1, enemies});
    }
    if (!waves.length) throw new Error('No usable enemy waves');
    const party = (payload.party || []).filter(p => p && p.hp > 0).map((p,i) =>
      buildUnit(p, 'P', p.slot ?? i+1, p.uid || 'p' + (i+1), payload, rules)).sort((a,b) => a.slot - b.slot);
    const state = {
      v: rules.rulesVersion, rng: expand(seed), phase: 'Setup', wave: 0, units: party, actor: null,
      actionCount: 0, log: [], result: 0, bgm: 'stage',
      stats: {kos: [], commands: 0, spCommands: 0, heals: 0, taken: 0, maxHit: 0,
        suffered: [0,0,0,0,0], inflicted: [0,0,0,0,0], actions: 0}
    };
    const sim = engine(payload, seed, rules, waves, state);
    sim.advance();
    return sim;
  }

  function engine(payload, seed, rules, waves, state) {
    const stats = state.stats;
    const unit = id => typeof id === 'string' ? state.units.find(u => u.uid === id) : id;
    const alive = side => state.units.filter(u => u.side === side && u.alive);
    const enemies = u => alive(u.side === 'P' ? 'E' : 'P').filter(active);
    const info = u => u.side === 'E' ? payload.enemies[u.ref] :
      payload.party.find(p => p?.uid === u.uid || p?.t_character_id === u.ref) || payload.party[u.slot - 1];
    const getStat = (u, p) => stat(u, p, rules);
    const sum = (u, p) => buffSum(u, p, rules);
    const random = (rng = state.rng) => roll(rng);
    const calculate = (src, dst, opts) => calcDamage(src, dst, {rng: state.rng, rules, ...opts});

    // Core and external handlers share one accounting path, including events
    // emitted directly through the extension API.
    function emit(ev) {
      state.log.push(ev);
      advanced.onEvent?.(ev, sim);
      if (ev.t === 'damage') {
        const dst = unit(ev.dst);
        if (dst.side === 'P') stats.taken += ev.amount;
        else if (unit(ev.src)?.side === 'P') stats.maxHit = Math.max(stats.maxHit,ev.amount);
        if (ev.amount && dst.alive) evilities(6,dst);
      } else if (ev.t === 'ko') {
        const dst = unit(ev.uid);
        if (dst.side === 'P' && !stats.kos.includes(dst.uid)) stats.kos.push(dst.uid);
        dissolveTower(dst,'base_ko');
        evilities(4,dst);
      } else if (ev.t === 'ailment') {
        const counts = unit(ev.dst).side === 'P' ? stats.suffered : stats.inflicted;
        counts[0]++;
        counts[ailmentId(ev.kind)]++;
      }
      return ev;
    }
    function eventsSince(index) {
      return state.log.slice(index).filter(ev => !ev.t.endsWith('_skipped'));
    }
    function orderPreview(n = 8) {
      const order = [];
      if (state.result) return order;
      const units = state.units.map(u => ({...u}));
      while (order.length < n) {
        const actor = nextActor(units, rules);
        if (!actor) break;
        order.push(actor.uid);
        actor.pos = 0;
      }
      return order;
    }
    function shiftGauge(target, delta) {
      const u = unit(target), old = u.pos;
      if (delta < 0) delta *= Math.max(0, 1 - sum(u, 'timelineResist') / 100);
      u.pos = gauge(old + delta);
      return emit({t:'gauge', uid:u.uid, delta:Math.round((u.pos - old) * 1e6) / 1e6});
    }
    function changeSp(target, delta) {
      const u = unit(target), old = u.sp;
      u.sp = clamp(old + delta, 0, rules.maxSp);
      return emit({t:'sp', uid:u.uid, delta:u.sp - old});
    }
    function spendSp(target, cost) {
      const u = unit(target);
      if (u.side === 'E' && !rules.enemyUsesSp) return;
      if (u.sp < cost) throw new InvalidAction('NO_SP');
      return changeSp(u, -cost);
    }
    function addBuff(target, param, value, turns, extra = {}) {
      const u = unit(target);
      const buff = typeof param === 'object' ? {...param} : {param, value, turns, ...extra};
      buff.param = paramName(buff.param);
      buff.turns ??= 0; // Zero is a permanent passive, distinct from an expired entry.
      u.buffs.push(buff);
      return emit({t:'buff', dst:u.uid, param:buff.param, value:buff.value, turns:buff.turns});
    }
    function applyAilment(target, kind, value, turns) {
      const u = unit(target);
      const id = ailmentId(kind);
      kind = conditions[id];
      const resist = clamp((u.resist[id-1] || 0) + sum(u, 'resist_' + kind), 0, 100);
      if (sum(u, 'immune') > 0 || resist === 100 || random() >= value / 100 * (1 - resist / 100)) {
        return emit({t:'resist', dst:u.uid, kind});
      }
      turns = Math.max(turns || 1, u.ailments.find(a => a.kind === kind)?.turns || 0);
      u.ailments = u.ailments.filter(a => ailmentId(a.kind) !== id);
      u.ailments.push({kind, turns});
      return emit({t:'ailment', dst:u.uid, kind, turns});
    }
    function heal(target, amount) {
      const u = unit(target);
      if (!u.alive) return;
      amount = clamp(Math.floor(amount), 0, u.maxHp - u.hp);
      u.hp += amount;
      return emit({t:'heal', dst:u.uid, amount});
    }
    function dissolveTower(base, reason) {
      if (!base.carrying?.length) return;
      for (const id of base.carrying) {
        const u = unit(id);
        u.carried = false;
        u.carriedBy = null;
      }
      base.carrying = [];
      emit({t:'tower_dissolve', base:base.uid, reason});
    }
    function applyHit(src, dst, amount, detail) {
      amount = Math.max(0, Math.floor(amount));
      // HEAL_OVER shields absorb incoming damage before ordinary HP.
      const absorbed = Math.min(dst.hpOver || 0, amount);
      if (absorbed) dst.hpOver -= absorbed;
      dst.hp = Math.max(0, dst.hp - (amount - absorbed));
      dst.alive = dst.hp > 0;
      if (amount > 0) {
        dst.hitSinceTurn = true;
        dst.ailments = dst.ailments.filter(a => ailmentId(a.kind) !== 3);
      }
      emit({t:'damage', src:src.uid, dst:dst.uid, amount, hit:0, hits:1,
        crit:false, attr:0, weak:false, ...detail});
    }
    function damage(src, dst, amount, detail = {}) {
      if (!dst.alive) return;
      applyHit(src,dst,amount,detail);
      if (!dst.alive) emit({t:'ko', uid:dst.uid});
    }
    function attack(src, dst, opts = {}, detail = {}) {
      const result = calculate(src, dst, opts);
      const {hits, crit, attr, weak} = result;
      hits.forEach((amount,i) => damage(src, dst, amount, {hit:i, hits:hits.length, crit, attr, weak, ...detail}));
      return result;
    }

    function trigger(owner, ev) {
      const group = ev.tt === 11 ? enemies(owner) : alive(owner.side);
      const n = ev.tp || 0, n2 = ev.tp2 || 0;
      const hp = u => 100 * u.hp / u.maxHp;
      const count = key => group.filter(u => u[key] === n).length;
      switch (ev.ts || 0) {
        case 0: return true;
        case 5: return group.length >= n;
        case 6: return group.length <= n;
        case 8: case 9: return owner.buffs.some(b => (ev.ts === 8 ? b.value > 0 : b.value < 0) &&
          (!n || paramName(b.param) === paramName(n)));
        case 15: return hp(owner) >= n;
        case 16: return hp(owner) <= n;
        case 17: return group.some(u => hp(u) >= n);
        case 18: return group.some(u => hp(u) <= n);
        case 19: return count('gender') >= n2;
        case 20: return count('gender') <= n2;
        case 21: return count('character_type') >= n2;
        case 22: return count('character_type') <= n2;
        default: return null;
      }
    }
    function evilityTargets(owner, ev) {
      const t = ev.target, params = list(ev.target_params);
      const group = [11,12,13,14,19,20,25,30,31].includes(t) ? enemies(owner) : alive(owner.side).filter(active);
      switch (t) {
        case 1: case 11: return group;
        case 9: return owner.alive ? [owner] : [];
        case 2: case 12: return group.filter(u => params.includes(u.gender));
        case 3: case 13: return group.filter(u => params.includes(u.character_type));
        case 4: case 14: return group.filter(u => params.includes(u.weapon_type));
        case 24: case 25: return group.filter(u => params.includes(u.best_weapon_type));
        case 17: case 18: case 19: case 20: {
          const time = u => (1000 - u.pos) / tickRate(u, rules);
          const dir = t === 17 || t === 19 ? 1 : -1;
          return group.filter(active).sort((a,b) => dir * (time(a)-time(b)) || priority(a,b)).slice(0,1);
        }
        case 28: case 29: case 30: case 31: {
          const val = u => getStat(u, params[0] || 2);
          const dir = t === 28 || t === 30 ? -1 : 1;
          return group.sort((a,b) => dir * (val(a)-val(b)) || priority(a,b)).slice(0,1);
        }
        default: return null;
      }
    }
    function applyEvility(u, ev) {
      const params = list(ev.effect_params), turns = list(ev.turns), value = ev.value || 0;
      const add = (p,v,extra) => addBuff(u,p,v,turns[0],extra);
      switch (ev.effect) {
        case 1: case 2: case 23: case 24: {
          const sign = ev.effect === 1 || ev.effect === 23 ? 1 : -1;
          params.forEach((p,i) => {
            if (p < 1 || p > 8) return;
            const duration = turns[i] ?? turns[0] ?? 0;
            const pct = value * sign;
            if (p === 1) {
              const hpDelta = Math.max(1 - u.maxHp, Math.round(baseStat(info(u),'hp',u.side,rules) * pct / 100));
              u.maxHp += hpDelta;
              u.hp = clamp(u.hp + hpDelta, 1, u.maxHp);
              if (duration) addBuff(u,p,pct,duration,{hpDelta});
            } else if (ev.effect <= 2 && ev.timing === 1 && !duration) {
              // Permanent status modifiers are applied to the same base for
              // every source. They do not count as a removable command buff.
              if (p === 7) u.critRate += pct;
              else if (p === 8) u.critDmg += pct;
              else {
                const key = paramName(p);
                u.stats[key] += baseStat(info(u),key,u.side,rules) * pct / 100;
              }
            } else addBuff(u,p,pct,duration);
          });
          break;
        }
        case 3: case 4: case 49: {
          const p = params[0];
          const kind = p === 2 ? 'attack' : p >= 3 && p <= 6 ? 'command' : 'all';
          add(ev.effect === 4 ? 'damage_down' : 'damage_up',value,{kind, category:p >= 4 && p <= 6 ? p-3 : 0});
          break;
        }
        case 6: case 22: case 80: changeSp(u,value); break;
        case 7: case 51: add('spDiscount',value,{once:ev.effect === 51}); break;
        case 14: add('immune',1); u.ailmentImmune = true; break;
        case 17: shiftGauge(u,value); break;
        case 18: case 20: shiftGauge(u,-value); break;
        case 21: heal(u,u.maxHp * value / 100); break;
        case 27: add('timelineResist',value); u.timelineDownResist = true; break;
      }
    }
    function evilities(timing, actor) {
      for (const owner of actor ? [actor] : state.units) {
        if (!owner.alive && timing !== 4) continue;
        for (const id of info(owner).evilities || []) {
          if (!id) continue;
          const ev = payload.evilities?.[id];
          const skip = reason => state.log.push({t:'evility_skipped', owner:owner.uid, id, reason});
          if (!ev || ![1,2,3,4,5,6].includes(ev.timing)) {
            if (timing === 1) skip(ev ? 'timing' : 'missing');
            continue;
          }
          if (ev.timing !== timing) continue;
          if (![1,2,3,4,6,7,14,17,18,20,21,22,23,24,27,49,51,80].includes(ev.effect)) {
            skip('effect');
            continue;
          }
          const match = trigger(owner, ev);
          if (match === null) skip('trigger');
          if (!match) continue;
          const targets = evilityTargets(owner, ev);
          if (!targets) { skip('target'); continue; }
          if (!targets.length) continue;
          emit({t:'evility', owner:owner.uid, id});
          for (const u of targets) applyEvility(u, ev);
        }
      }
    }

    function targetsFor(actor, kind, selected) {
      const choices = kind === 5 ? [actor] : kind === 3 || kind === 4 ? alive(actor.side).filter(active) : enemies(actor);
      if (kind === 2 || kind === 4 || kind === 5) return choices;
      const chosen = choices.find(u => u.uid === selected) || (kind === 3 ? actor : choices[0]);
      return chosen ? [chosen] : [];
    }
    function skill(actor, id, lv) {
      const cmd = payload.commands?.[id];
      if (!cmd) return null;
      const data = interpCommand(cmd, lv);
      data.id = id;
      data.sp = Math.max(0, Math.round(data.sp * (1 - sum(actor, 'spDiscount') / 100)));
      return data;
    }
    function skillOption(actor, slot) {
      const cmd = skill(actor, slot.id, slot.lv);
      const reason = !cmd ? 'DATA_MISSING' : !isExecutable(cmd) ? 'UNSUPPORTED' :
        has(actor,4) ? 'FORGET' : actor.cooldowns?.[slot.id] > 0 ? 'COOL_DOWN_TIME' :
        actor.sp < cmd.sp ? 'NO_SP' : null;
      return {type:'skill', commandId:slot.id, targetKind:cmd?.targets?.[0] || 1,
        usable:!reason, ...(reason && {reason}), ...(cmd && {sp:cmd.sp, rank:cmd.rank})};
    }
    function liftable(actor) {
      return alive(actor.side).filter(u => u !== actor && active(u) && !disabled(u));
    }
    function pending() {
      if (state.result) return {kind:'end', result:state.result};
      const actor = unit(state.actor);
      const options = [];
      const carrying = !advanced.execute && actor.carrying.length > 0;
      if (carrying) {
        options.push({type:'tower', targetKind:1, usable:true, stackSize:1 + actor.carrying.length});
      } else {
        options.push({type:'attack', targetKind:1, usable:true},
          ...actor.commands.map(slot => skillOption(actor, slot)));
        if (rules.enableTeamAttack) {
          const usable = liftable(actor).length > 0;
          options.push({type:'team', targetKind:1, usable, ...(!usable && {reason:'NO_PARTNER'})});
        }
      }
      if (!advanced.execute && rules.enableTower && actor.side === 'P') {
        const reason = actor.liftsThisTurn >= rules.maxLiftsPerTurn ? 'LIFT_LIMIT' :
          liftable(actor).length ? null : 'NO_ALLY';
        options.push({type:'lift', targetKind:3, usable:!reason, ...(reason && {reason})});
      }
      if (carrying) options.push({type:'unlift', targetKind:0, usable:true});
      else if (rules.enableGuard) options.push({type:'guard', targetKind:0, usable:true});
      if (advanced.execute && advanced.options) options.push(...advanced.options(state, actor, sim));
      options.push({type:'retreat', targetKind:0, usable:true});
      return {kind:'input', actor:actor.uid, options};
    }
    function validate(action) {
      if (state.phase !== 'SelectCommand' || action?.actor !== state.actor) throw new InvalidAction('WRONG_ACTOR');
      const actor = unit(state.actor);
      const opt = pending().options.find(o => o.type === action.type &&
        (o.type !== 'skill' || o.commandId === action.commandId));
      if (!opt?.usable) throw new InvalidAction(opt?.reason || 'INVALID_COMMAND');
      if (advanced.execute && ['lift','tower','throw'].includes(action.type)) {
        if (advanced.validate?.(state, actor, action, sim) === false)
          throw new InvalidAction('INVALID_ADVANCED_ACTION');
        return;
      }
      if (action.type === 'lift') {
        if (!liftable(actor).some(u => u.uid === action.target)) throw new InvalidAction('INVALID_TARGET');
        return;
      }
      if (action.type === 'team') {
        const ids = action.partners, legal = liftable(actor).map(u => u.uid);
        if (!Array.isArray(ids) || ids.length < 1 || ids.length > 2 || new Set(ids).size !== ids.length ||
            ids.some(id => !legal.includes(id))) throw new InvalidAction('INVALID_PARTNERS');
      }
      const kind = opt.targetKind;
      if (kind === 1 || kind === 3 || action.target != null) {
        if (!kind || !targetsFor(actor,kind,action.target).some(u => u.uid === action.target))
          throw new InvalidAction('INVALID_TARGET');
      }
    }

    // External effects mutate their targets and return events. Account for these
    // mutations once, without re-applying HP loss or re-rolling ailments.
    function acceptEvents(events, start) {
      if (!Array.isArray(events)) return;
      for (const event of events) {
        if (state.log.includes(event, start) || event.t === 'ailment_end') continue;
        const ev = event.t === 'buff_reset' ? {...event,t:'buff',value:0,turns:0} : event;
        emit(Object.fromEntries(Object.entries(ev).filter(([,v]) => v !== undefined)));
      }
    }
    function commandEffects(actor, cmd, selected) {
      let crit = false, killed = false;
      for (const [i,type] of cmd.types.entries()) {
        const trigger = cmd.trigger?.types?.[i] || 0;
        if (trigger && !(trigger === 1 && sum(actor,2) > 0 || trigger === 5 && crit || trigger === 12 && killed)) {
          state.log.push({t:'effect_skipped', type, reason:'trigger'});
          continue;
        }
        const handler = effects.get(type);
        if (!handler) {
          state.log.push({t:'effect_skipped', type, reason:'unsupported'});
          continue;
        }
        const targetKind = cmd.targets?.[i] || cmd.targets?.[0] || 1;
        const targets = type === 47 ? [actor] : targetsFor(actor,targetKind,selected).filter(u => u.alive);
        const sub = {type, index:i, targetKind, targets, value:type === 132 ? cmd.power : cmd.values[i],
          turns:cmd.turns[i], attr:cmd.attr || 0, sub2:cmd.sub2?.[i] || 0};
        const ctx = {state, rules, sim, actor, src:actor, cmd, rng:random, emit, ...sub};
        const before = state.log.length;
        acceptEvents(handler(ctx, sub),before);
        for (const ev of state.log.slice(before)) {
          if (ev.t === 'damage' && ev.crit) crit = true;
          if (ev.t === 'ko') killed = true;
        }
      }
    }
    function lift(actor, target) {
      const stack = [target.uid,...target.carrying];
      target.carrying = [];
      actor.carrying.push(...stack);
      for (const id of stack) {
        const u = unit(id);
        u.carried = true;
        u.carriedBy = actor.uid;
      }
      actor.liftsThisTurn++;
      emit({t:'lift', actor:actor.uid, target:target.uid, stack:[actor.uid,...actor.carrying]});
    }
    function towerAttack(actor, dst) {
      const members = [actor,...actor.carrying.map(unit)];
      // Tower Attack uses kind:'tower' (like kind:'team'), so base all/single/attr buffs apply while normal-attack-only ('attack') and skill-only ('command') buffs do not.
      const results = members.map(m => calculate(m,dst,{kind:'tower',damageUpSource:actor}));
      const total = results.reduce((sum,r) => sum + r.total,0);
      const crit = results.some(r => r.crit);
      const hits = members.length, base = Math.floor(total / hits), rem = total % hits;
      // Resolve every popup, even after lethal damage, before dispatching the single KO.
      for (let hit = 0; hit < hits; hit++) {
        applyHit(actor,dst,base + (hit < rem ? 1 : 0),{hit,hits,crit,tower:true});
      }
      if (!dst.alive) emit({t:'ko',uid:dst.uid});
    }
    function execute(actor, action) {
      state.phase = 'ExecCommand';
      const type = action.type;
      emit({t:'command', actor:actor.uid, commandId:action.commandId ?? null, kind:type});
      if (!advanced.execute && (type === 'lift' || type === 'unlift')) {
        if (type === 'lift') lift(actor,unit(action.target));
        else dissolveTower(actor,'unlift');
        state.phase = 'SelectCommand';
        return;
      }
      if (!advanced.execute && type === 'tower') return towerAttack(actor,unit(action.target));
      switch (type) {
        case 'skill': {
          const slot = actor.commands.find(c => c.id === action.commandId);
          const cmd = skill(actor, action.commandId, actor.side === 'P' ? slot.lv : action.commandLv ?? slot?.lv);
          spendSp(actor,cmd.sp);
          actor.buffs = actor.buffs.filter(b => !(b.param === 'spDiscount' && b.once));
          if (actor.side === 'P') {
            stats.commands++;
            if (cmd.sp > 0) stats.spCommands++;
            if (cmd.types.some(t => t === 2 || t === 123)) stats.heals++;
          }
          commandEffects(actor,cmd,action.target);
          break;
        }
        case 'attack': attack(actor,unit(action.target)); break;
        case 'guard':
          actor.guard = true;
          changeSp(actor,rules.guardSp);
          break;
        case 'team': {
          const members = [actor,...action.partners.map(unit)], dst = unit(action.target);
          for (const member of members) {
            if (dst.alive) attack(member,dst,{kind:'team', power:100 + rules.teamBonusPct * (members.length - 1)});
            if (member !== actor) shiftGauge(member,-rules.partnerGaugeCost);
            if (rules.teamSpPerMember) changeSp(member,members.length * rules.teamSpPerMember);
          }
          break;
        }
        default: {
          const start = state.log.length;
          acceptEvents(advanced.execute(state,actor,action,sim),start);
        }
      }
    }
    function enemyAction(actor) {
      const chosen = advanced.beforeEnemyTurn?.(state,actor,sim) ?? ai.enemyTurn?.(state,actor,sim);
      const foes = enemies(actor);
      if (chosen?.type === 'skill' && !has(actor,4)) {
        const cmd = skill(actor,chosen.commandId,chosen.commandLv ?? actor.commands.find(c => c.id === chosen.commandId)?.lv);
        const kind = cmd?.targets?.[0] || 1;
        const legal = kind === 1 ? foes : kind === 3 ? alive(actor.side).filter(active) : null;
        if (isExecutable(cmd) && (!rules.enemyUsesSp || actor.sp >= cmd.sp) &&
            (!legal || legal.some(u => u.uid === chosen.target))) return chosen;
      }
      if (chosen?.type === 'attack' && foes.some(u => u.uid === chosen.target)) return chosen;
      return {type:'attack',actor:actor.uid,target:foes[Math.floor(random() * foes.length)].uid};
    }
    function autoAction() {
      if (state.phase !== 'SelectCommand') return null;
      const actor = unit(state.actor);
      const carrying = !advanced.execute && actor.carrying.length > 0;
      if (!carrying && ai.autoAction) {
        const copy = clone({...state,log:[]});
        copy.log = state.log.slice();
        const view = engine(payload,seed,rules,waves,copy);
        const chosen = ai.autoAction(copy,view.unit(copy.actor),view);
        if (chosen) return chosen;
      }
      return {type:carrying ? 'tower' : 'attack',actor:actor.uid,
        target:enemies(actor).sort((a,b) => a.hp - b.hp)[0].uid};
    }

    function spawn(index) {
      if (index > 0) {
        for (const u of state.units) if (u.carrying?.length) dissolveTower(u,'wave');
      }
      const wave = waves[index];
      state.wave = wave.wave;
      state.units = state.units.filter(u => u.side === 'P');
      for (const [i,e] of wave.enemies.entries()) {
        const slot = e.slot ?? i + 1;
        const row = {...payload.enemies[e.m_enemy_id],m_enemy_id:e.m_enemy_id};
        state.units.push(buildUnit(row,'E',slot,e.uid || 'e' + state.wave + '-' + slot,payload,rules));
      }
      const calibrated = rules.gaugeMode === 'disgaea_rpg';
      const maxSpeed = calibrated ? 0 : Math.max(...state.units.filter(active).map(u => speed(u,rules)));
      for (const u of state.units) {
        if (index > 0 && u.side === 'P' && (!calibrated || rules.waveResetPlayerGauge === false)) continue;
        const row = info(u);
        u.pos = row.first_strike || row.is_first_strike ? 1000 :
          u.side === 'E' && row.timeline_position >= 0 ? gauge(row.timeline_position) :
          calibrated ? clamp(Math.max(0,getStat(u,6)) * 15 - 400,0,950) :
          Math.round(500 * speed(u,rules) / maxSpeed);
      }
      const boss = alive('E').some(u => info(u).enemy_type === 2);
      state.bgm = boss ? 'boss' : 'stage';
      emit({t:'wave_start',wave:state.wave,boss});
      if (index === 0) evilities(1);
      else for (const enemy of alive('E')) evilities(1,enemy);
      evilities(5);
    }
    function end(phase) {
      state.phase = phase;
      state.result = phase === 'Win' ? 2 : 1;
      state.actor = null;
      emit({t:'end',result:state.result});
    }
    function finish(actor) {
      state.phase = 'FinishCommand';
      actor.pos = actor.guard ? rules.guardPos : 0;
      actor.turns++;
      actor.hitSinceTurn = false;
      if (actor.alive) evilities(3,actor);
      const keep = entry => {
        if (!entry.turns || --entry.turns > 0) return true;
        if (entry.hpDelta) {
          actor.maxHp = Math.max(1,actor.maxHp - entry.hpDelta);
          actor.hp = Math.min(actor.hp,actor.maxHp);
        }
        return false;
      };
      actor.buffs = actor.buffs.filter(keep);
      actor.ailments = actor.ailments.filter(keep);
      if (actor.ailmentImmune && !sum(actor,'immune')) actor.ailmentImmune = false;
      if (actor.timelineDownResist && !sum(actor,'timelineResist')) actor.timelineDownResist = false;
      state.actor = null;
      state.actionCount++;
      const next = waves.findIndex(w => w.wave === state.wave) + 1;
      const clear = !alive('E').length;
      if (!alive('P').length) end('Lose');
      else if (clear && next === waves.length) end('Win');
      else if (state.actionCount >= rules.maxActions) end('Lose');
      else if (clear) {
        state.phase = 'UpdateWave';
        spawn(next);
      }
    }
    function advance() {
      const before = state.log.length;
      if (state.phase === 'Setup') {
        state.phase = 'Start';
        if (!alive('P').length) end('Lose');
        else spawn(0);
      }
      while (!state.result && state.phase !== 'SelectCommand') {
        state.phase = 'SpeedIconMove';
        const actor = nextActor(state.units,rules);
        if (!actor) { end('Lose'); break; }
        state.actor = actor.uid;
        emit({t:'order',uids:orderPreview()});
        state.phase = 'TurnStart';
        actor.guard = false;
        actor.liftsThisTurn = 0;
        emit({t:'turn_start',actor:actor.uid});
        if (actor.side === 'P' || rules.enemyUsesSp) changeSp(actor,rules.turnStartSp);
        if (has(actor,1)) {
          const rawPoison = Math.floor(actor.maxHp * rules.poisonPct / 100);
          const poisonDmg = rules.poisonCanKo ? rawPoison : Math.min(Math.max(0,actor.hp - 1),rawPoison);
          if (poisonDmg > 0) damage(actor,actor,poisonDmg,{poison:true});
        }
        if (actor.alive) evilities(2,actor);
        if (!actor.alive || disabled(actor)) {
          const reason = !actor.alive ? 'ko' : has(actor,2) ? 'paralyze' : 'sleep';
          emit({t:'skip',actor:actor.uid,reason});
        } else if (actor.side === 'P') {
          state.phase = 'SelectCommand';
          break;
        } else execute(actor,enemyAction(actor));
        finish(actor);
      }
      return eventsSince(before);
    }
    function act(action) {
      const before = state.log.length;
      // Registered extensions may reject an action after using a helper. Save
      // the live fields only, since the event journal is append-only.
      const saved = clone({...state,log:[]});
      try {
        validate(action);
        stats.actions++;
        if (action.type === 'retreat') end('Giveup');
        else {
          const actor = unit(state.actor);
          execute(actor,action);
          if (state.phase !== 'SelectCommand') {
            finish(actor);
            advance();
          }
        }
        return eventsSince(before);
      } catch (error) {
        if (error instanceof InvalidAction) {
          state.log.length = before;
          Object.assign(stats,saved.stats);
          Object.assign(state,saved,{stats,log:state.log});
        }
        throw error;
      }
    }
    function endParams() {
      if (!state.result) throw new InvalidAction('BATTLE_ACTIVE');
      const stage_mission = state.result === 2 ? missionFlags(state,payload) : [];
      return {
        result:state.result, m_stage_id:payload.session.m_stage_id, battle_session_id:payload.session.battle_session_id,
        battle_type:1, stage_mission, skip_party_update_flg:false,
        common_battle_result:{stage_mission,sim:{
          rules_version:state.v, seed, actions:stats.actions, turns:state.actionCount,
          finish_type:state.phase.toLowerCase(), state_hash:hash(state)
        }}
      };
    }
    const sim = {
      state, rules, payload, pending, act, advance, autoAction, orderPreview, endParams,
      missionFlags:() => missionFlags(state,payload), unit, info, getStat, buffSum:sum,
      interpCommand, baseDamage, calcDamage:calculate, roll:random, rand:random, emit, addBuff,
      applyAilment, shiftGauge, spendSp, changeSp, heal, damage, attack,
      isExecutable, isExecutableCommand:isExecutable, getCommand:id => payload.commands?.[id]
    };
    return sim;
  }

  // Standalone effects use the same extension interface as registered handlers.
  function builtin(ctx, sub) {
    const {sim,src,cmd,targets,rules,rng} = ctx;
    const {type,value,turns,attr,sub2} = sub;
    const opts = {kind:'skill',rel:cmd.rel,attr,category:cmd.category,variance:cmd.variance,targetCount:targets.length};
    for (const dst of targets) {
      const add = (p,v,extra) => sim.addBuff(dst,p,v,turns || 1,extra);
      if (type === 1) sim.attack(src,dst,{...opts,power:value});
      else if (type === 2) {
        const variance = rules.varianceMin + rules.varianceRange * rng();
        sim.heal(dst,sim.getStat(src,cmd.rel || 5) * value / 100 * variance);
      } else if (type === 132) {
        for (const rate of (cmd.continuous || []).slice(1)) {
          if (dst.alive) sim.attack(src,dst,{...opts,power:value * rate / 100});
        }
      } else if (type === 44) sim.damage(src,dst,dst.hp * value / 100);
      else if (type === 47) sim.damage(src,src,Math.min(src.maxHp * value / 100,src.hp - (rules.selfDamageCanKo ? 0 : 1)));
      else if (type >= 4 && type <= 7) sim.applyAilment(dst,type-3,value,turns || 1);
      else if (type >= 8 && type <= 17) add(2 + (type-8) % 5,type < 13 ? value : -value);
      else if (type >= 63 && type <= 66) add(type < 65 ? 7 : 8,type % 2 ? value : -value);
      else if (type >= 34 && type <= 37) add('resist_' + conditions[type-33],value);
      else if (type === 20 || type === 21) sim.shiftGauge(dst,type === 20 ? value : -value);
      else if (type === 32 || type === 33) sim.changeSp(dst,type === 32 ? value : -value);
      else if (type === 142 || type === 143) {
        for (const element of sub2 || attr ? [sub2 || attr] : [1,2,3,4]) add('attr_' + element,type === 142 ? value : -value);
      } else if (type >= 101 && type <= 120 || type === 155 || type === 156) {
        const idx = type >= 155 ? 5 : (type-101) % 10;
        const kind = ['all','attack','command','single','target_all'][idx] || 'attr';
        add(type <= 110 || type === 155 ? 'damage_up' : 'damage_down',value,
          {kind,attr:type >= 155 ? sub2 || attr : idx-5});
      } else {
        const up = type < 48 || type === 125 || type === 126;
        const p = type >= 125 ? 7 + (type-125)%2 : type - (up ? 20 : 46);
        const valid = dst.buffs.filter(b => !b.passive && (type === 53 ? b.value > 0 :
          paramName(b.param) === paramName(p) && (up ? b.value > 0 : b.value < 0)));
        if (type === 53 && valid.length) valid.splice(0,valid.length,valid[Math.floor(rng()*valid.length)]);
        dst.buffs = dst.buffs.filter(b => !valid.includes(b));
        for (const b of valid) sim.emit({t:'buff',dst:dst.uid,param:b.param,value:0,turns:0});
      }
    }
  }
  for (const [start,end] of [[1,2],[4,17],[20,26],[32,37],[44,44],[47,53],[63,66],
    [101,120],[125,128],[132,132],[142,143],[155,156]]) {
    for (let type = start; type <= end; type++) effects.set(type,builtin);
  }
  function isExecutable(cmd) {
    return !!cmd?.types?.some(type => effects.has(type));
  }
  function replay(payload, seed, actions, opts = {}) {
    const sim = create(payload,{...opts,seed});
    for (const action of actions) sim.act(action);
    return sim;
  }
  return {
    DEFAULT_RULES, InvalidAction, create, replay, hash, interpCommand, baseDamage, calcDamage, roll, isExecutable,
    registerEffect(type, handler) { effects.set(Number(type),handler); },
    registerAi(handlers) { ai = handlers || {}; },
    registerAdvanced(hooks) { advanced = hooks || {}; }
  };
});
