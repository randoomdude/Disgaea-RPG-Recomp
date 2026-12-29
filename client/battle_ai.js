/* Disgaea RPG Offline — Enemy AI & Auto Policy (Phase 3 Wave 1, Track T2)
 *
 * Pure deterministic UMD module. Zero DOM, network, clock, or unseeded PRNG usage.
 * Exports: { install, enemyTurn, autoAction }
 *
 * Grounding: .local/dmm/reports/phase3_audio_and_combat_design.md
 *   - §1.11 Enemy AI pipeline (angry, fixed/regular turns, ai overrides, weighted bands, fallback)
 *   - §2.8 Auto policy (NEVER mutates RNG state!)
 *   - §4.2 registerAi({ enemyTurn, autoAction }) contract
 */
(function (root, factory) {
  var fx = null;
  if (typeof module === 'object' && module.exports) {
    try { fx = require('./battle_effects.js'); } catch (e) { fx = null; }
  } else if (root && root.BattleEffects) {
    fx = root.BattleEffects;
  }
  var mod = factory(fx);
  if (typeof module === 'object' && module.exports) {
    module.exports = mod;
  } else {
    root.BattleAi = mod;
    if (root.BattleSim && typeof root.BattleSim.registerAi === 'function') {
      mod.install(root.BattleSim);
    }
  }
})(typeof self !== 'undefined' ? self : this, function (BattleEffects) {
  'use strict';

  var DEFAULT_BUFF_CAP = 500;
  var DEFAULT_DEBUFF_CAP = 80;
  var DEFAULT_RULES = {
    buffCap: DEFAULT_BUFF_CAP,
    debuffCap: DEFAULT_DEBUFF_CAP,
    damageModel: 'jp_hatena_rational',
    guardFactor: 0.5,
  };

  function baseDamage(A, D, power, model) {
    var pw = power == null ? 100 : power;
    if (!(A > 0) || !(pw > 0)) return 0;
    var m = model || DEFAULT_RULES.damageModel;
    if (m === 'legacy_p3_1') {
      return (A * A / Math.max(1, A + D)) * (pw / 100);
    }
    var r = A / Math.max(1, D);
    if (m === 'jp_wiki_expr') {
      var p = pw / 100;
      var k = p / 4;
      return Math.max(0, 0.5 * A * (r * r + (1 - k) * r - k) / r) * p;
    }
    return Math.max(0, 0.6 * A * (0.8 * r * r + r - 0.3) / (r + 0.1)) * (pw / 100);
  }

  var AILMENT_BY_TP = {
    1: 'poison',
    2: 'paralyze',
    3: 'sleep',
    4: 'forget',
  };

  var REL_TO_PARAM = {
    0: 'atk',
    1: 'hp',
    2: 'atk',
    3: 'def',
    4: 'inte',
    5: 'res',
    6: 'spd',
    11: 'weak_def_or_res',
  };

  var DEF_FOR_PARAM = {
    atk: 'def',
    inte: 'res',
    def: 'def',
    res: 'res',
    hp: 'def',
    spd: 'def',
    weak_def_or_res: 'weak_def_or_res',
  };

  function rotl(x, k) {
    return ((x << k) | (x >>> (32 - k))) >>> 0;
  }

  function xoshiroNext(s) {
    var result = Math.imul(rotl(Math.imul(s[1], 5) >>> 0, 7), 9) >>> 0;
    var t = (s[1] << 9) >>> 0;
    s[2] = (s[2] ^ s[0]) >>> 0;
    s[3] = (s[3] ^ s[1]) >>> 0;
    s[1] = (s[1] ^ s[2]) >>> 0;
    s[0] = (s[0] ^ s[3]) >>> 0;
    s[2] = (s[2] ^ t) >>> 0;
    s[3] = rotl(s[3], 11);
    return result / 4294967296;
  }

  // Used ONLY by enemyTurn. NEVER called from autoAction!
  function aiRand(state, sim) {
    if (sim && typeof sim.rand === 'function') return sim.rand();
    if (sim && typeof sim.rng === 'function') return sim.rng();
    if (sim && typeof sim.nextFloat === 'function') return sim.nextFloat();
    if (state && Array.isArray(state.rng) && state.rng.length === 4) {
      return xoshiroNext(state.rng);
    }
    return 0;
  }

  function isAlive(u) {
    if (!u) return false;
    if (u.alive === false) return false;
    if (u.hp != null && u.hp <= 0) return false;
    return true;
  }

  function isActive(u) {
    return isAlive(u) && !u.carried && !u.carriedBy;
  }

  function hpPct(u) {
    if (!u || !u.maxHp || u.maxHp <= 0) return 0;
    return (Number(u.hp) / Number(u.maxHp)) * 100;
  }

  function bySlot(a, b) {
    var sa = a && a.slot != null ? Number(a.slot) : 0;
    var sb = b && b.slot != null ? Number(b.slot) : 0;
    if (sa !== sb) return sa - sb;
    var ua = a && a.uid != null ? String(a.uid) : '';
    var ub = b && b.uid != null ? String(b.uid) : '';
    return ua < ub ? -1 : ua > ub ? 1 : 0;
  }

  function getAliveSide(state, side) {
    var out = [];
    var units = (state && Array.isArray(state.units)) ? state.units : [];
    for (var i = 0; i < units.length; i++) {
      var u = units[i];
      if (u && u.side === side && isActive(u)) out.push(u);
    }
    out.sort(bySlot);
    return out;
  }

  function oppSide(side) {
    return side === 'P' ? 'E' : 'P';
  }

  function getEnemyDef(state, actor, sim) {
    if (actor && actor.enemyDef) return actor.enemyDef;
    if (sim && sim.payload && sim.payload.enemies && actor && actor.ref != null) {
      if (sim.payload.enemies[actor.ref]) return sim.payload.enemies[actor.ref];
    }
    if (state && state.enemies && actor && actor.ref != null) {
      if (state.enemies[actor.ref]) return state.enemies[actor.ref];
    }
    return {};
  }

  function getCommand(state, sim, cmdId) {
    if (cmdId == null || Number(cmdId) <= 0) return null;
    if (sim && typeof sim.getCommand === 'function') {
      var c = sim.getCommand(cmdId);
      if (c) return c;
    }
    if (sim && sim.payload && sim.payload.commands && sim.payload.commands[cmdId]) {
      return sim.payload.commands[cmdId];
    }
    if (state && state.commands && state.commands[cmdId]) {
      return state.commands[cmdId];
    }
    return null;
  }

  function isExec(cmd, sim) {
    if (!cmd) return false;
    if (sim && typeof sim.isExecutableCommand === 'function') {
      return Boolean(sim.isExecutableCommand(cmd));
    }
    if (BattleEffects && typeof BattleEffects.isExecutableCommand === 'function') {
      return Boolean(BattleEffects.isExecutableCommand(cmd));
    }
    var types = cmd.types || cmd.command_types;
    return Array.isArray(types) && types.length > 0;
  }

  function hasAilment(u, kind) {
    if (!u || !Array.isArray(u.ailments)) return false;
    for (var i = 0; i < u.ailments.length; i++) {
      var a = u.ailments[i];
      if (!a) continue;
      if (!kind || a.kind === kind) return true;
    }
    return false;
  }

  function hasBuffDir(u, dir) {
    if (!u || !Array.isArray(u.buffs)) return false;
    for (var i = 0; i < u.buffs.length; i++) {
      var b = u.buffs[i];
      if (!b) continue;
      if (dir > 0 && b.value > 0) return true;
      if (dir < 0 && b.value < 0) return true;
    }
    return false;
  }

  function getRules(sim) {
    var r = (sim && sim.rules) || null;
    if (!r) return DEFAULT_RULES;
    return {
      buffCap: r.buffCap != null ? r.buffCap : DEFAULT_BUFF_CAP,
      debuffCap: r.debuffCap != null ? r.debuffCap : DEFAULT_DEBUFF_CAP,
      damageModel: r.damageModel != null ? r.damageModel : DEFAULT_RULES.damageModel,
      guardFactor: r.guardFactor != null ? r.guardFactor : DEFAULT_RULES.guardFactor,
      enemyUsesSp: Boolean(r.enemyUsesSp),
    };
  }

  function normParam(p) {
    if (p === 'int') return 'inte';
    if (p === 'critRate') return 'crt';
    if (p === 'critDmg') return 'crd';
    return p;
  }

  function getBuffPct(u, param, rules) {
    if (!u || !Array.isArray(u.buffs)) return 0;
    var p = normParam(param);
    var sum = 0;
    for (var i = 0; i < u.buffs.length; i++) {
      var b = u.buffs[i];
      if (b && normParam(b.param) === p) sum += Number(b.value) || 0;
    }
    var lo = -(rules && rules.debuffCap != null ? rules.debuffCap : DEFAULT_DEBUFF_CAP);
    var hi = (rules && rules.buffCap != null ? rules.buffCap : DEFAULT_BUFF_CAP);
    if (sum < lo) return lo;
    if (sum > hi) return hi;
    return sum;
  }

  function getEffStat(u, param, rules) {
    if (!u) return 0;
    if (param === 'hp') return Math.max(0, Number(u.maxHp != null ? u.maxHp : u.hp) || 0);
    var s = u.stats || u;
    var base = param === 'inte' ? Number(s.inte != null ? s.inte : s.int) || 0 : Number(s[param]) || 0;
    return Math.max(0, base * (1 + getBuffPct(u, param, rules) / 100));
  }

  function getAttrResist(u, attr, rules) {
    if (!u || !attr || attr < 1 || attr > 4) return 0;
    var base = Array.isArray(u.attr) && u.attr.length >= attr ? (Number(u.attr[attr - 1]) || 0) : 0;
    var bonus = 0;
    if (Array.isArray(u.buffs)) {
      var key = 'attr_' + attr;
      for (var i = 0; i < u.buffs.length; i++) {
        var b = u.buffs[i];
        if (b && b.param === key) bonus += Number(b.value) || 0;
      }
    }
    var lo = -(rules && rules.debuffCap != null ? rules.debuffCap : DEFAULT_DEBUFF_CAP);
    var hi = (rules && rules.buffCap != null ? rules.buffCap : DEFAULT_BUFF_CAP);
    if (bonus < lo) bonus = lo;
    if (bonus > hi) bonus = hi;
    return base + bonus;
  }

  // R-C1 piecewise linear interpolation across level anchors [1, 30, 40, 50]
  function interpAnchors(v1, v30, v40, v50, lv) {
    var L = Number(lv) || 1;
    if (L <= 1) return Math.round(v1);
    if (L >= 50) return Math.round(v50);
    var a, x, b, y;
    if (L <= 30) { a = 1; x = v1; b = 30; y = v30; }
    else if (L <= 40) { a = 30; x = v30; b = 40; y = v40; }
    else { a = 40; x = v40; b = 50; y = v50; }
    return Math.round(x + (y - x) * (L - a) / (b - a));
  }

  function getCmdSpCost(cmd, lv) {
    if (!cmd) return 0;
    var sp = cmd.sp;
    if (Array.isArray(sp) && sp.length >= 4) {
      return Math.max(0, interpAnchors(sp[0], sp[1], sp[2], sp[3], lv));
    }
    if (cmd.sp_min != null) {
      return Math.max(0, interpAnchors(
        cmd.sp_min,
        cmd.sp_max_30 != null ? cmd.sp_max_30 : cmd.sp_min,
        cmd.sp_max_40 != null ? cmd.sp_max_40 : cmd.sp_min,
        cmd.sp_max_50 != null ? cmd.sp_max_50 : cmd.sp_min,
        lv
      ));
    }
    if (typeof sp === 'number') return Math.max(0, sp);
    return 0;
  }

  function getCmdEffectValue(cmd, idx, lv) {
    if (!cmd) return 0;
    var vmin = cmd.v_min || cmd.effect_values_min;
    if (!Array.isArray(vmin) || idx >= vmin.length) return 0;
    var v1 = Number(vmin[idx]) || 0;
    var vmax = cmd.v_max;
    if (vmax && typeof vmax === 'object') {
      var v30 = Array.isArray(vmax['30']) && vmax['30'][idx] != null ? Number(vmax['30'][idx]) : v1;
      var v40 = Array.isArray(vmax['40']) && vmax['40'][idx] != null ? Number(vmax['40'][idx]) : v30;
      var v50 = Array.isArray(vmax['50']) && vmax['50'][idx] != null ? Number(vmax['50'][idx]) : v40;
      return interpAnchors(v1, v30, v40, v50, lv);
    }
    var m30 = cmd.effect_values_max_30;
    var m40 = cmd.effect_values_max_40;
    var m50 = cmd.effect_values_max_50;
    if (Array.isArray(m30)) {
      return interpAnchors(
        v1,
        m30[idx] != null ? Number(m30[idx]) : v1,
        Array.isArray(m40) && m40[idx] != null ? Number(m40[idx]) : v1,
        Array.isArray(m50) && m50[idx] != null ? Number(m50[idx]) : v1,
        lv
      );
    }
    return v1;
  }

  function getCmdPrimaryTarget(cmd) {
    var tgts = cmd && (cmd.targets || cmd.effect_targets);
    if (Array.isArray(tgts) && tgts.length > 0) return Number(tgts[0]) || 1;
    return 1;
  }

  function isHealCommand(cmd) {
    if (!cmd) return false;
    var types = cmd.types || cmd.command_types || [];
    for (var i = 0; i < types.length; i++) {
      var t = Number(types[i]);
      if (t === 2 || t === 123) return true;
    }
    return false;
  }

  function resolveSlotOrCmd(enemyDef, val) {
    var num = Number(val) || 0;
    if (num <= 0) return null;
    // m_enemy fixed_turn_command / regularly_turn_command store 1-based slot indices (1..4)
    // Resolve against the original positional array, including null and zero slots.
    if (num <= 4) return getEnemySlot(enemyDef, num);
    return { id: num, lv: 1 };
  }

  function getEnemySlot(enemyDef, slotIdx1) {
    var slots = enemyDef.commands || [];
    var entry = slots[slotIdx1 - 1];
    if (!entry) return null;
    if (Array.isArray(entry)) {
      var cid = Number(entry[0]) || 0;
      var clv = Number(entry[1]) || 1;
      return cid > 0 ? { id: cid, lv: clv } : null;
    }
    if (typeof entry === 'object' && entry.id != null) {
      return Number(entry.id) > 0 ? { id: Number(entry.id), lv: Number(entry.lv) || 1 } : null;
    }
    if (typeof entry === 'number' && entry > 0) {
      return { id: entry, lv: 1 };
    }
    return null;
  }

  function getTriggerPool(state, actor, tt) {
    var allies = getAliveSide(state, actor.side);
    var enemies = getAliveSide(state, oppSide(actor.side));
    if (tt === 1) return [actor];
    if (tt === 2 || tt === 4) return allies;
    if (tt === 3 || tt === 5) return enemies;
    return [];
  }

  function evalTrigger(state, actor, row) {
    var tt = Number(row.tt != null ? row.tt : row.trigger_target) || 0;
    var ts = Number(row.ts != null ? row.ts : row.trigger_status) || 0;
    var tp = Number(row.tp != null ? row.tp : row.trigger_param) || 0;

    if (ts === 0) return true; // NONE
    if (ts === 8) return Boolean(actor.hitSinceTurn); // COUNTER_ATTACK
    if (ts === 9 || ts === 10) return false; // WEAKNESS_LEVEL / PARTICULAR_PARAMETER (v1 unsupported)

    var pool = getTriggerPool(state, actor, tt);
    if (ts === 4) return pool.length >= tp; // NUM_OVER
    if (ts === 5) return pool.length <= tp; // NUM_UNDER

    for (var i = 0; i < pool.length; i++) {
      var u = pool[i];
      if (ts === 1 && hasBuffDir(u, 1)) return true; // BUFF
      if (ts === 2 && hasBuffDir(u, -1)) return true; // DEBUFF
      if (ts === 3) { // AILMENT
        var kind = AILMENT_BY_TP[tp] || null;
        if (hasAilment(u, kind)) return true;
      }
      if (ts === 6 && hpPct(u) > tp) return true; // HP_OVER
      if (ts === 7 && hpPct(u) < tp) return true; // HP_UNDER
    }
    return false;
  }

  function getTargetParamValue(u, xp, rules) {
    if (xp === 1) return Number(u.hp) || 0;
    if (xp === 2) return getEffStat(u, 'atk', rules);
    if (xp === 3) return getEffStat(u, 'def', rules);
    if (xp === 4) return getEffStat(u, 'inte', rules);
    if (xp === 5) return getEffStat(u, 'res', rules);
    if (xp === 6) return getEffStat(u, 'spd', rules);
    if (xp === 7) return (Number(u.critRate) || 0) + getBuffPct(u, 'crt', rules);
    if (xp === 8) return (Number(u.critDmg) || 125) + getBuffPct(u, 'crd', rules);
    if (xp === 11) return Math.min(getEffStat(u, 'def', rules), getEffStat(u, 'res', rules));
    if (xp === 12) return Math.max(getEffStat(u, 'atk', rules), getEffStat(u, 'inte', rules));
    return Number(u.hp) || 0;
  }

  function getCommandCandidatePool(state, actor, cmd) {
    var tgtKind = getCmdPrimaryTarget(cmd);
    if (tgtKind === 5) return [actor];
    if (tgtKind === 3 || tgtKind === 4) return getAliveSide(state, actor.side);
    return getAliveSide(state, oppSide(actor.side));
  }

  function pickTarget(state, actor, cmd, xs, xp, sim) {
    var pool = getCommandCandidatePool(state, actor, cmd);
    if (xs === 7) return actor.uid; // MINE
    if (pool.length === 0) return null;

    var tgtKind = getCmdPrimaryTarget(cmd);
    if (tgtKind === 5) return actor.uid;

    if (xs === 5 || xs === 6) {
      var rules = getRules(sim);
      var best = pool[0];
      var bestVal = getTargetParamValue(best, xp, rules);
      for (var i = 1; i < pool.length; i++) {
        var val = getTargetParamValue(pool[i], xp, rules);
        if ((xs === 5 && val > bestVal) || (xs === 6 && val < bestVal)) {
          best = pool[i];
          bestVal = val;
        }
      }
      return best.uid;
    }

    if (xs === 12 || xs === 13) {
      var chosen = pool[0];
      var chosenPos = Number(chosen.pos) || 0;
      for (var j = 1; j < pool.length; j++) {
        var p = Number(pool[j].pos) || 0;
        if ((xs === 12 && p > chosenPos) || (xs === 13 && p < chosenPos)) {
          chosen = pool[j];
          chosenPos = p;
        }
      }
      return chosen.uid;
    }

    if (xs === 0 && (tgtKind === 3 || tgtKind === 4) && isHealCommand(cmd)) {
      var lowest = pool[0];
      var lowestPct = hpPct(lowest);
      for (var k = 1; k < pool.length; k++) {
        var pct = hpPct(pool[k]);
        if (pct < lowestPct) {
          lowest = pool[k];
          lowestPct = pct;
        }
      }
      return lowest.uid;
    }

    // 0 NONE (default enemy target), 1 RANDOM, or unsupported selector -> random from pool
    if (pool.length === 1) return pool[0].uid;
    var idx = Math.floor(aiRand(state, sim) * pool.length);
    if (idx >= pool.length) idx = pool.length - 1;
    return pool[idx].uid;
  }

  function makeNormalAttackAction(state, actor, sim) {
    var enemies = getAliveSide(state, oppSide(actor.side));
    if (enemies.length === 0) {
      return { type: 'attack', actor: actor.uid, target: null };
    }
    var idx = enemies.length === 1 ? 0 : Math.floor(aiRand(state, sim) * enemies.length);
    if (idx >= enemies.length) idx = enemies.length - 1;
    return { type: 'attack', actor: actor.uid, target: enemies[idx].uid };
  }

  function enemyTurn(state, actor, sim) {
    if (!actor) return { type: 'attack', actor: null, target: null };
    var enemyDef = getEnemyDef(state, actor, sim);
    var forgotten = hasAilment(actor, 'forget');

    // Forget disables skills — fall through directly to normal attack
    if (forgotten) {
      return makeNormalAttackAction(state, actor, sim);
    }

    // 1. Angry HP-threshold first-crossing overrides
    var angry = enemyDef.angry || {};
    var angryParams = angry.params || enemyDef.angry_params || [];
    var angryCmds = angry.commands || enemyDef.angry_commands || [];
    if (!Array.isArray(actor.angryFired)) actor.angryFired = [];
    var curHpPct = hpPct(actor);
    for (var ai = 0; ai < angryParams.length; ai++) {
      var threshold = Number(angryParams[ai]) || 0;
      if (threshold <= 0 || actor.angryFired[ai]) continue;
      if (curHpPct < threshold) {
        var angryRef = resolveSlotOrCmd(enemyDef, angryCmds[ai]);
        var angryCmd = angryRef ? getCommand(state, sim, angryRef.id) : null;
        if (angryCmd && isExec(angryCmd, sim)) {
          actor.angryFired[ai] = true;
          return {
            type: 'skill',
            actor: actor.uid,
            commandId: angryRef.id,
            commandLv: angryRef.lv,
            target: pickTarget(state, actor, angryCmd, 0, 0, sim),
            reason: 'angry',
          };
        }
      }
    }

    // 2. Scripted turns (fixed_turn & regular_turn)
    var turnNum = actor.turnNumber != null ? Number(actor.turnNumber) : ((Number(actor.turns) || 0) + 1);
    var fixed = enemyDef.fixed_turn || {
      cmd: enemyDef.fixed_turn_command || [],
      turn: enemyDef.fixed_turn_command_turn || [],
    };
    var fixedCmds = fixed.cmd || [];
    var fixedTurns = fixed.turn || [];
    for (var fi = 0; fi < fixedTurns.length; fi++) {
      var ft = Number(fixedTurns[fi]) || 0;
      if (ft > 0 && ft === turnNum) {
        var fRef = resolveSlotOrCmd(enemyDef, fixedCmds[fi]);
        var fCmd = fRef ? getCommand(state, sim, fRef.id) : null;
        if (fCmd && isExec(fCmd, sim)) {
          return {
            type: 'skill',
            actor: actor.uid,
            commandId: fRef.id,
            commandLv: fRef.lv,
            target: pickTarget(state, actor, fCmd, 0, 0, sim),
            reason: 'fixed_turn',
          };
        }
      }
    }

    var regular = enemyDef.regular_turn || [
      enemyDef.regularly_turn_command || 0,
      enemyDef.regularly_turn_command_turn || 0,
    ];
    var regRefVal = Number(regular[0]) || 0;
    var regInterval = Number(regular[1]) || 0;
    if (regRefVal > 0 && regInterval > 0 && turnNum % regInterval === 0) {
      var rRef = resolveSlotOrCmd(enemyDef, regRefVal);
      var rCmd = rRef ? getCommand(state, sim, rRef.id) : null;
      if (rCmd && isExec(rCmd, sim)) {
        return {
          type: 'skill',
          actor: actor.uid,
          commandId: rRef.id,
          commandLv: rRef.lv,
          target: pickTarget(state, actor, rCmd, 0, 0, sim),
          reason: 'regular_turn',
        };
      }
    }

    // 3. AI override rows sorted by (priority ASC, id ASC)
    var aiRows = Array.isArray(enemyDef.ai) ? enemyDef.ai.slice() : [];
    aiRows.sort(function (a, b) {
      var pa = Number(a.priority) || 0;
      var pb = Number(b.priority) || 0;
      if (pa !== pb) return pa - pb;
      return (Number(a.id) || 0) - (Number(b.id) || 0);
    });
    if (!actor.aiUses || typeof actor.aiUses !== 'object') actor.aiUses = {};

    for (var i = 0; i < aiRows.length; i++) {
      var row = aiRows[i];
      if (!row) continue;
      var useKey = row.id != null ? String(row.id) : String(i);
      var maxUses = Number(row.uses != null ? row.uses : row.use_count) || 0;
      if (maxUses > 0 && (Number(actor.aiUses[useKey]) || 0) >= maxUses) continue;
      if (!evalTrigger(state, actor, row)) continue;

      var cmdId = Number(row.cmd != null ? row.cmd : row.m_command_id) || 0;
      var cmdLv = Number(row.lv != null ? row.lv : row.command_lv) || 1;
      var cmd = getCommand(state, sim, cmdId);
      if (!cmd || !isExec(cmd, sim)) continue;

      var rate = row.rate != null ? Number(row.rate) : 100;
      if (rate <= 0) continue;
      if (rate < 100 && aiRand(state, sim) * 100 >= rate) continue;

      actor.aiUses[useKey] = (Number(actor.aiUses[useKey]) || 0) + 1;
      var xs = Number(row.xs != null ? row.xs : row.target_status) || 0;
      var xp = Number(row.xp != null ? row.xp : row.target_param) || 0;
      return {
        type: 'skill',
        actor: actor.uid,
        commandId: cmdId,
        commandLv: cmdLv,
        target: pickTarget(state, actor, cmd, xs, xp, sim),
        reason: 'ai',
        aiRowId: row.id,
      };
    }

    // 4. Weighted bands: fine (>66%), medium (>33%), desperate (<=33%)
    var band = curHpPct > 66 ? 'fine' : curHpPct > 33 ? 'medium' : 'desperate';
    var rates = enemyDef.rates || {};
    var weights = rates[band] || enemyDef['command_rate_' + band] || [100, 0, 0, 0, 0];
    var eligible = [];
    var totalWeight = 0;

    var wNormal = Number(weights[0]) || 0;
    if (wNormal > 0) {
      eligible.push({ kind: 'attack', weight: wNormal });
      totalWeight += wNormal;
    }
    for (var s = 1; s <= 4; s++) {
      var ws = Number(weights[s]) || 0;
      if (ws <= 0) continue;
      var slotRef = getEnemySlot(enemyDef, s);
      if (!slotRef) continue;
      var slotCmd = getCommand(state, sim, slotRef.id);
      if (!slotCmd || !isExec(slotCmd, sim)) continue;
      eligible.push({ kind: 'skill', ref: slotRef, cmd: slotCmd, weight: ws });
      totalWeight += ws;
    }

    if (eligible.length > 0 && totalWeight > 0) {
      var roll = aiRand(state, sim) * totalWeight;
      var acc = 0;
      var picked = eligible[eligible.length - 1];
      for (var ei = 0; ei < eligible.length; ei++) {
        acc += eligible[ei].weight;
        if (roll < acc) {
          picked = eligible[ei];
          break;
        }
      }
      if (picked.kind === 'skill') {
        return {
          type: 'skill',
          actor: actor.uid,
          commandId: picked.ref.id,
          commandLv: picked.ref.lv,
          target: pickTarget(state, actor, picked.cmd, 0, 0, sim),
          reason: 'band_' + band,
        };
      }
      return makeNormalAttackAction(state, actor, sim);
    }

    // 5. Fallback normal attack on random alive player
    return makeNormalAttackAction(state, actor, sim);
  }

  function expectedDamageOnTarget(src, dst, cmd, lv, rules, targetCount, sim) {
    var relCode = cmd && cmd.rel != null ? Number(cmd.rel) : (cmd && cmd.relational_param != null ? Number(cmd.relational_param) : 2);
    var atkParam = REL_TO_PARAM[relCode] || 'atk';
    var A = getEffStat(src, atkParam === 'weak_def_or_res' ? 'atk' : atkParam, rules);
    var defParam = DEF_FOR_PARAM[atkParam] || 'def';
    var D = defParam === 'weak_def_or_res'
      ? Math.min(getEffStat(dst, 'def', rules), getEffStat(dst, 'res', rules))
      : getEffStat(dst, defParam, rules);
    var model = rules && rules.damageModel ? rules.damageModel : DEFAULT_RULES.damageModel;
    var attr = cmd && cmd.attr != null ? Number(cmd.attr) : 0;
    var elem = attr ? Math.max(0, 1 - getAttrResist(dst, attr, rules) / 100) : 1.0;

    var lo = -(rules && rules.debuffCap != null ? rules.debuffCap : DEFAULT_DEBUFF_CAP);
    var hi = (rules && rules.buffCap != null ? rules.buffCap : DEFAULT_BUFF_CAP);
    var dmgUp = 0;
    if (Array.isArray(src.buffs)) {
      for (var i = 0; i < src.buffs.length; i++) {
        var b = src.buffs[i];
        if (!b || b.param !== 'damage_up') continue;
        var k = b.kind || 'all';
        if (k === 'all' || (k === 'command' && cmd && (!b.category || b.category === cmd.category)) || (k === 'attack' && !cmd) ||
            (k === 'single' && targetCount === 1) || (k === 'target_all' && targetCount > 1) ||
            (k === 'attr' && (b.attr || 0) === attr)) {
          dmgUp += Number(b.value) || 0;
        }
      }
    }
    if (dmgUp < lo) dmgUp = lo;
    if (dmgUp > hi) dmgUp = hi;
    var dmgDown = 0;
    if (Array.isArray(dst.buffs)) {
      for (var j = 0; j < dst.buffs.length; j++) {
        var d = dst.buffs[j];
        if (!d || d.param !== 'damage_down') continue;
        var dk = d.kind || 'all';
        if (dk === 'all' || (dk === 'command' && cmd && (!d.category || d.category === cmd.category)) || (dk === 'attack' && !cmd) ||
            (dk === 'single' && targetCount === 1) || (dk === 'target_all' && targetCount > 1) ||
            (dk === 'attr' && (d.attr || 0) === attr)) {
          dmgDown += Number(d.value) || 0;
        }
      }
    }
    if (dmgDown < lo) dmgDown = lo;
    if (dmgDown > hi) dmgDown = hi;
    var bonus = Math.max(0, 1 + dmgUp / 100) * Math.max(0, 1 - dmgDown / 100);
    var guard = dst.guard ? (rules && rules.guardFactor != null ? rules.guardFactor : DEFAULT_RULES.guardFactor) : 1;

    function calcBase(powerPct) {
      if (sim && typeof sim.baseDamage === 'function') {
        return sim.baseDamage(A, D, powerPct, model);
      }
      return baseDamage(A, D, powerPct, model);
    }

    var total = 0;
    if (!cmd) {
      // Normal attack: power 100%, attr None
      return calcBase(100) * elem * bonus * guard;
    }

    var types = cmd.types || cmd.command_types || [];
    var contRates = cmd.continuous || cmd.continuous_attack_rates || [];
    var contMult = 1;
    for (var ti = 0; ti < types.length; ti++) {
      var t = Number(types[ti]);
      if (t === 132 && Array.isArray(contRates) && contRates.length > 1) {
        var sum = 0;
        for (var k = 1; k < contRates.length; k++) sum += Math.max(0, Number(contRates[k]) || 0) / 100;
        contMult += sum;
      }
    }
    for (var idx = 0; idx < types.length; idx++) {
      var typeCode = Number(types[idx]);
      if (typeCode === 1) {
        var pwrPct = getCmdEffectValue(cmd, idx, lv);
        total += calcBase(pwrPct) * elem * bonus * guard * contMult;
      } else if (typeCode === 44) {
        var pct = getCmdEffectValue(cmd, idx, lv) / 100;
        total += Math.max(0, Number(dst.hp) || 0) * pct;
      }
    }
    return total;
  }

  function normalizeActorCommands(actor) {
    var list = (actor && Array.isArray(actor.commands)) ? actor.commands : [];
    var out = [];
    for (var i = 0; i < list.length; i++) {
      var entry = list[i];
      if (!entry) continue;
      if (typeof entry === 'number') {
        if (entry > 0) out.push({ id: entry, lv: 1 });
      } else if (Array.isArray(entry)) {
        if (Number(entry[0]) > 0) out.push({ id: Number(entry[0]), lv: Number(entry[1]) || 1 });
      } else if (typeof entry === 'object' && Number(entry.id) > 0) {
        out.push({ id: Number(entry.id), lv: Number(entry.lv) || 1 });
      }
    }
    return out;
  }

  // §2.8 deterministic Auto policy — MUST NEVER touch state.rng!
  function autoAction(state, actor, sim) {
    if (!actor) return { type: 'attack', actor: null, target: null };
    var rules = getRules(sim);
    var allies = getAliveSide(state, actor.side);
    var enemies = getAliveSide(state, oppSide(actor.side));

    function pickLowestHpEnemy() {
      var atkTarget = enemies[0];
      var bestAtkDmg = expectedDamageOnTarget(actor, atkTarget, null, 1, rules, 1, sim);
      for (var fi = 1; fi < enemies.length; fi++) {
        var cand = enemies[fi];
        var dmg = expectedDamageOnTarget(actor, cand, null, 1, rules, 1, sim);
        // Prefer lowest HP, breaking ties by highest normal-attack expected damage then slot
        if (cand.hp < atkTarget.hp || (cand.hp === atkTarget.hp && dmg > bestAtkDmg)) {
          atkTarget = cand;
          bestAtkDmg = dmg;
        }
      }
      return atkTarget;
    }

    // Carrying units must perform a Tower attack instead of an illegal attack or skill
    if (actor.carrying && actor.carrying.length > 0 && enemies.length > 0) {
      return {
        type: 'tower',
        actor: actor.uid,
        target: pickLowestHpEnemy().uid,
      };
    }

    var forgotten = hasAilment(actor, 'forget');
    var usesSp = actor.side === 'P' || Boolean(rules.enemyUsesSp);
    var curSp = Number(actor.sp) || 0;

    var affordable = [];
    var options = sim?.pending?.()?.options;
    var rawCmds = normalizeActorCommands(actor);
    if (Array.isArray(options)) {
      var kinds = { enemy_one: 1, enemy_all: 2, party_one: 3, party_all: 4, self: 5 };
      for (var opt of options) {
        if (opt.type !== 'skill' || !opt.usable) continue;
        var skill = getCommand(state, sim, opt.commandId);
        if (!skill) continue;
        var level = opt.commandLv ?? rawCmds.find(slot => slot.id === opt.commandId)?.lv ?? 1;
        affordable.push({ id: opt.commandId, lv: level, cmd: skill, cost: opt.sp ?? 0,
          targetKind: kinds[opt.targetKind] ?? opt.targetKind ?? getCmdPrimaryTarget(skill) });
      }
    } else if (!forgotten) {
      for (var i = 0; i < rawCmds.length; i++) {
        var ref = rawCmds[i];
        var cmd = getCommand(state, sim, ref.id);
        if (!cmd || !isExec(cmd, sim)) continue;
        var cost = getCmdSpCost(cmd, ref.lv);
        if (usesSp && curSp < cost) continue;
        affordable.push({ id: ref.id, lv: ref.lv, cmd: cmd, cost: cost, targetKind: getCmdPrimaryTarget(cmd) });
      }
    }

    // 1. Heal lowest-HP% alive ally if < 40% HP and an affordable heal is available
    if (allies.length > 0 && affordable.length > 0) {
      var lowestAlly = allies[0];
      var lowestPct = hpPct(lowestAlly);
      var lowCount = lowestPct < 40 ? 1 : 0;
      for (var a = 1; a < allies.length; a++) {
        var p = hpPct(allies[a]);
        if (p < 40) lowCount += 1;
        if (p < lowestPct) {
          lowestAlly = allies[a];
          lowestPct = p;
        }
      }
      if (lowestPct < 40) {
        var bestHeal = null;
        var bestHealScore = -1;
        for (var hi = 0; hi < affordable.length; hi++) {
          var hc = affordable[hi];
          var types = hc.cmd.types || hc.cmd.command_types || [];
          var healIdx = -1;
          for (var ht = 0; ht < types.length; ht++) {
            var code = Number(types[ht]);
            if (code === 2 || code === 123) { healIdx = ht; break; }
          }
          if (healIdx < 0) continue;
          var tgtKind = hc.targetKind;
          if (tgtKind !== 3 && tgtKind !== 4 && tgtKind !== 5) continue;
          if (tgtKind === 5 && lowestAlly.uid !== actor.uid) continue; // SELF heal cannot heal another ally
          var healPower = getCmdEffectValue(hc.cmd, healIdx, hc.lv);
          var score = healPower * (tgtKind === 4 && lowCount > 1 ? lowCount : 1);
          if (score > bestHealScore || (score === bestHealScore && bestHeal && hc.cost < bestHeal.cost)) {
            bestHealScore = score;
            bestHeal = hc;
          }
        }
        if (bestHeal) {
          return {
            type: 'skill',
            actor: actor.uid,
            commandId: bestHeal.id,
            commandLv: bestHeal.lv,
            target: lowestAlly.uid,
          };
        }
      }
    }

    if (enemies.length === 0) {
      return { type: 'attack', actor: actor.uid, target: null };
    }

    // 2. Highest expected damage affordable executable damaging command (no crit, no variance)
    var bestSkill = null;
    var bestDmg = 0;
    var bestTarget = null;
    for (var ci = 0; ci < affordable.length; ci++) {
      var entry = affordable[ci];
      var c = entry.cmd;
      var cTypes = c.types || c.command_types || [];
      var hasDmg = false;
      for (var dti = 0; dti < cTypes.length; dti++) {
        var dt = Number(cTypes[dti]);
        if (dt === 1 || dt === 44) { hasDmg = true; break; }
      }
      if (!hasDmg) continue;

      var targetKind = entry.targetKind;
      var expDmg = 0;
      var chosenTarget = enemies[0].uid;

      if (targetKind === 2) {
        for (var ei = 0; ei < enemies.length; ei++) {
          expDmg += expectedDamageOnTarget(actor, enemies[ei], c, entry.lv, rules, enemies.length, sim);
        }
        chosenTarget = enemies[0].uid;
      } else if (targetKind === 1) {
        var bestOne = -1;
        var chosenEnemy = enemies[0];
        for (var si = 0; si < enemies.length; si++) {
          var one = expectedDamageOnTarget(actor, enemies[si], c, entry.lv, rules, 1, sim);
          if (one > bestOne || (one === bestOne && enemies[si].hp < chosenEnemy.hp)) {
            bestOne = one;
            chosenEnemy = enemies[si];
            chosenTarget = enemies[si].uid;
          }
        }
        expDmg = bestOne;
      } else {
        continue;
      }

      var better = false;
      if (expDmg > bestDmg) better = true;
      else if (expDmg === bestDmg && bestSkill) {
        if (entry.cost < bestSkill.cost) better = true;
        else if (entry.cost === bestSkill.cost && entry.id < bestSkill.id) better = true;
      }
      if (better && expDmg > 0) {
        bestDmg = expDmg;
        bestSkill = entry;
        bestTarget = chosenTarget;
      }
    }

    if (bestSkill) {
      return {
        type: 'skill',
        actor: actor.uid,
        commandId: bestSkill.id,
        commandLv: bestSkill.lv,
        target: bestTarget,
      };
    }

    // 3. Fallback normal attack on most-weak / lowest-HP alive enemy (deterministic)
    return {
      type: 'attack',
      actor: actor.uid,
      target: pickLowestHpEnemy().uid,
    };
  }

  function install(BattleSim) {
    if (!BattleSim || typeof BattleSim.registerAi !== 'function') return false;
    BattleSim.registerAi({ enemyTurn: enemyTurn, autoAction: autoAction });
    return true;
  }

  return {
    install: install,
    enemyTurn: enemyTurn,
    autoAction: autoAction,
    baseDamage: baseDamage,
  };
});
