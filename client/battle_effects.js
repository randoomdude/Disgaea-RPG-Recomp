/* Disgaea RPG Offline — Command Effects Registry (Phase 3 Wave 1, Track T2)
 *
 * Pure deterministic UMD module. Zero DOM, network, clock, or unseeded PRNG usage.
 * Exports: { install, HANDLERS, UNHANDLED, isExecutableCommand }
 *
 * Grounding: .local/dmm/reports/phase3_audio_and_combat_design.md
 *   - §1.2-§1.3 m_command & CommandTypeEnum decoding
 *   - §1.6-§1.9 Damage, heal, buff/debuff, ailment, timeline, SP rules
 *   - §4.2 registerEffect(type, (ctx, sub) => Event[]) contract
 *
 * Note on unused CommandTypeEnum DAMAGE_UP/DOWN codes:
 *   The following 11 enum codes are NOT present in m_command (0 rows) and are
 *   therefore intentionally omitted from HANDLERS so that
 *   Object.keys(HANDLERS) ∪ Object.keys(UNHANDLED) equals the exact 128
 *   distinct command_types values used in m_command:
 *   102 DAMAGE_UP_ATTACK, 105 DAMAGE_UP_TARGET_ALL, 112 DAMAGE_DOWN_ATTACK,
 *   115 DAMAGE_DOWN_TARGET_ALL, 116 DAMAGE_DOWN_ATTR_NONE,
 *   117 DAMAGE_DOWN_ATTR_FIRE, 118 DAMAGE_DOWN_ATTR_WATER,
 *   119 DAMAGE_DOWN_ATTR_WIND, 120 DAMAGE_DOWN_ATTR_STAR,
 *   155 DAMAGE_UP_ATTR, 156 DAMAGE_DOWN_ATTR.
 */
(function (root, factory) {
  var mod = factory();
  if (typeof module === 'object' && module.exports) {
    module.exports = mod;
  } else {
    root.BattleEffects = mod;
    if (root.BattleSim && typeof root.BattleSim.registerEffect === 'function') {
      mod.install(root.BattleSim);
    }
  }
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var DEFAULT_RULES = {
    buffCap: 500,
    debuffCap: 80,
    damageModel: 'jp_hatena_rational',
    maxSp: 100,
    timelineMin: 0,
    timelineMax: 1000,
    varianceBase: 0.95,
    varianceSpan: 0.10,
    selfDamageCanKo: true,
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

  var AILMENT_BY_TYPE = {
    4: { kind: 'poison', resistIdx: 0, resistParam: 'resist_poison' },
    5: { kind: 'paralyze', resistIdx: 1, resistParam: 'resist_paralyze' },
    6: { kind: 'sleep', resistIdx: 2, resistParam: 'resist_sleep' },
    7: { kind: 'forget', resistIdx: 3, resistParam: 'resist_forget' },
  };

  var STAT_BUFF_BY_TYPE = {
    8:  { param: 'atk', sign: 1 },
    9:  { param: 'def', sign: 1 },
    10: { param: 'inte', sign: 1 },
    11: { param: 'res', sign: 1 },
    12: { param: 'spd', sign: 1 },
    13: { param: 'atk', sign: -1 },
    14: { param: 'def', sign: -1 },
    15: { param: 'inte', sign: -1 },
    16: { param: 'res', sign: -1 },
    17: { param: 'spd', sign: -1 },
    63: { param: 'crt', sign: 1 },
    64: { param: 'crt', sign: -1 },
    65: { param: 'crd', sign: 1 },
    66: { param: 'crd', sign: -1 },
  };

  var BUFF_RESET_BY_TYPE = {
    22:  { param: 'atk', dir: 1 },
    23:  { param: 'def', dir: 1 },
    24:  { param: 'inte', dir: 1 },
    25:  { param: 'res', dir: 1 },
    26:  { param: 'spd', dir: 1 },
    48:  { param: 'atk', dir: -1 },
    49:  { param: 'def', dir: -1 },
    50:  { param: 'inte', dir: -1 },
    51:  { param: 'res', dir: -1 },
    52:  { param: 'spd', dir: -1 },
    125: { param: 'crt', dir: 1 },
    126: { param: 'crd', dir: 1 },
    127: { param: 'crt', dir: -1 },
    128: { param: 'crd', dir: -1 },
  };

  var RESIST_BUFF_BY_TYPE = {
    34: 'resist_poison',
    35: 'resist_paralyze',
    36: 'resist_sleep',
    37: 'resist_forget',
  };

  // All 68 distinct m_command.command_types integers without v1 handlers.
  // Counts verified read-only against .local/database/disgaea.sqlite3 (5,715 rows, 34,332 occurrences).
  var UNHANDLED = {
    3:   { name: 'STATUS', count: 109, reason: 'Ailment cleanse deferred to Wave 3' },
    18:  { name: 'STEAL_HL', count: 10, reason: 'Out-of-combat HL currency gain' },
    19:  { name: 'RESURRECT_RANDOM', count: 2, reason: 'Revive mechanic deferred to Wave 3' },
    38:  { name: 'STEAL_HL_ANGEL', count: 2, reason: 'Out-of-combat HL currency gain' },
    39:  { name: 'COOL_DOWN_TIME', count: 286, reason: 'Skill cooldown tracking deferred to Wave 3' },
    40:  { name: 'DEFENCE_PARAM', count: 53, reason: 'Open semantics (U13)' },
    41:  { name: 'MABILITY_SEALED', count: 59, reason: 'Evility seal status deferred to Wave 3' },
    42:  { name: 'MABILITY_SEALED_HEAL', count: 20, reason: 'Evility seal cleanse deferred to Wave 3' },
    45:  { name: 'SP_OVERUSE', count: 15, reason: 'SP-scaled bonus power deferred to Wave 3' },
    46:  { name: 'RANDOM_STATUS_AILMENT', count: 91, reason: 'Random ailment pool deferred to Wave 3' },
    54:  { name: 'VALUE_UP_HP_HIGH', count: 16, reason: 'Conditional power modifier deferred to Wave 3' },
    55:  { name: 'VALUE_UP_HP_LOW', count: 10, reason: 'Conditional power modifier deferred to Wave 3' },
    56:  { name: 'SP_TRANSFER', count: 10, reason: 'SP transfer deferred to Wave 3 (§1.9)' },
    57:  { name: 'ATK_UP_KILL_NUM', count: 26, reason: 'On-kill scaling buff deferred to Wave 3' },
    58:  { name: 'DEF_UP_KILL_NUM', count: 12, reason: 'On-kill scaling buff deferred to Wave 3' },
    59:  { name: 'INT_UP_KILL_NUM', count: 12, reason: 'On-kill scaling buff deferred to Wave 3' },
    60:  { name: 'RES_UP_KILL_NUM', count: 10, reason: 'On-kill scaling buff deferred to Wave 3' },
    61:  { name: 'SPD_UP_KILL_NUM', count: 8, reason: 'On-kill scaling buff deferred to Wave 3' },
    62:  { name: 'RESURRECT_SELECT', count: 14, reason: 'Targeted revive deferred to Wave 3' },
    67:  { name: 'SHIELD_ATTRIBUTE_FIRE', count: 156, reason: 'Elemental shield mechanic deferred to Wave 3 (§1.6)' },
    68:  { name: 'SHIELD_ATTRIBUTE_WATER', count: 130, reason: 'Elemental shield mechanic deferred to Wave 3 (§1.6)' },
    69:  { name: 'SHIELD_ATTRIBUTE_WIND', count: 127, reason: 'Elemental shield mechanic deferred to Wave 3 (§1.6)' },
    70:  { name: 'SHIELD_ATTRIBUTE_STAR', count: 136, reason: 'Elemental shield mechanic deferred to Wave 3 (§1.6)' },
    80:  { name: 'SHIELD_DAMAGE', count: 42, reason: 'Shield break mechanic deferred to Wave 3 (§1.6)' },
    81:  { name: 'VALUE_PER_UP', count: 339, reason: 'Conditional power modifier deferred to Wave 3' },
    83:  { name: 'VALUE_UP_TARGET_MANY', count: 2, reason: 'Target-count power scaling deferred to Wave 3' },
    84:  { name: 'VALUE_UP_TARGET_FEW', count: 56, reason: 'Target-count power scaling deferred to Wave 3' },
    85:  { name: 'BUFF_PENETRATE', count: 148, reason: 'Buff-ignore calculation deferred to Wave 3' },
    86:  { name: 'COVER_ALL', count: 14, reason: 'Cover/intercept redirect deferred to Wave 3' },
    90:  { name: 'RELATIONAL_ADD_ATK', count: 4, reason: 'Cross-stat relational add deferred to Wave 3' },
    91:  { name: 'RELATIONAL_ADD_DEF', count: 57, reason: 'Cross-stat relational add deferred to Wave 3' },
    92:  { name: 'RELATIONAL_ADD_INT', count: 26, reason: 'Cross-stat relational add deferred to Wave 3' },
    93:  { name: 'RELATIONAL_ADD_RES', count: 39, reason: 'Cross-stat relational add deferred to Wave 3' },
    95:  { name: 'VALUE_UP_USE_MANY', count: 142, reason: 'Use-count scaling deferred to Wave 3' },
    96:  { name: 'VALUE_UP_USE_FEW', count: 4, reason: 'Use-count scaling deferred to Wave 3' },
    97:  { name: 'BUFF_TURN_UP', count: 57, reason: 'Buff duration extension deferred to Wave 3' },
    98:  { name: 'BUFF_TURN_DOWN', count: 40, reason: 'Buff duration reduction deferred to Wave 3' },
    99:  { name: 'DEBUFF_TURN_UP', count: 8, reason: 'Debuff duration extension deferred to Wave 3' },
    121: { name: 'SP_AUTO_UP', count: 216, reason: 'Per-turn SP regen buff deferred to Wave 3' },
    122: { name: 'INTERCEPTION', count: 34, reason: 'Counter-stance mechanic deferred to Wave 3' },
    124: { name: 'CRT_UP_INSTANT', count: 150, reason: 'Single-attack CRT modifier deferred to Wave 3' },
    131: { name: 'ACT_AGAIN', count: 30, reason: 'Extra-turn trigger deferred to Wave 3' },
    133: { name: 'SP_ABSORPTION', count: 108, reason: 'SP drain deferred to Wave 3 (§1.9)' },
    134: { name: 'THORN', count: 187, reason: 'Reflect/thorn damage deferred to Wave 3' },
    135: { name: 'BERSERK', count: 4, reason: 'Berserk state deferred to Wave 3' },
    136: { name: 'INTERCEPTION_FIRE', count: 23, reason: 'Elemental counter-stance deferred to Wave 3' },
    137: { name: 'INTERCEPTION_WATER', count: 22, reason: 'Elemental counter-stance deferred to Wave 3' },
    138: { name: 'INTERCEPTION_WIND', count: 8, reason: 'Elemental counter-stance deferred to Wave 3' },
    139: { name: 'INTERCEPTION_STAR', count: 36, reason: 'Elemental counter-stance deferred to Wave 3' },
    140: { name: 'LOCK_ON', count: 12, reason: 'Lock-on stack status deferred to Wave 3' },
    141: { name: 'TEMPORARILY_ADD_CRD', count: 284, reason: 'Single-attack CRD modifier deferred to Wave 3' },
    144: { name: 'DAMAGE_UP_DEBUFF_COUNT', count: 39, reason: 'Debuff-count bonus deferred to Wave 3' },
    145: { name: 'RESET_PARTICULAR_PARAMETER', count: 78, reason: 'Selective reset deferred to Wave 3' },
    146: { name: 'AUTO_RESURRECT', count: 36, reason: 'Auto-revive buff deferred to Wave 3' },
    147: { name: 'CHAIN_COMMAND_ACTION', count: 16, reason: 'Chain command trigger deferred to Wave 3' },
    148: { name: 'SYNCHRONIZE_DEBUFF', count: 2, reason: 'Debuff-sync status deferred to Wave 3' },
    149: { name: 'DEALT_DAMAGE_DOWN', count: 115, reason: 'Outgoing damage-down debuff deferred to Wave 3' },
    150: { name: 'TAKEN_DAMAGE_UP', count: 250, reason: 'Incoming damage-up debuff deferred to Wave 3' },
    152: { name: 'STACK', count: 6, reason: 'Stack counter mechanic deferred to Wave 3' },
    153: { name: 'BONDAGE', count: 59, reason: 'Bondage status deferred to Wave 3' },
    154: { name: 'RESET_DAMAGE_BONUS', count: 361, reason: 'Damage-bonus reset deferred to Wave 3' },
    157: { name: 'SP_OVER', count: 10, reason: 'SP overflow mechanic deferred to Wave 3' },
    158: { name: 'SP_BURDEN', count: 54, reason: 'SP cost penalty deferred to Wave 3' },
    159: { name: 'BUFF_ROBBERY', count: 24, reason: 'Buff steal deferred to Wave 3' },
    160: { name: 'AUTO_BUFF_ATK', count: 6, reason: 'Per-turn auto-buff deferred to Wave 3' },
    162: { name: 'AUTO_BUFF_INT', count: 4, reason: 'Per-turn auto-buff deferred to Wave 3' },
    165: { name: 'AUTO_BUFF_CRT', count: 4, reason: 'Per-turn auto-buff deferred to Wave 3' },
    166: { name: 'AUTO_BUFF_CRD', count: 6, reason: 'Per-turn auto-buff deferred to Wave 3' },
  };

  function clamp(v, lo, hi) {
    return v < lo ? lo : v > hi ? hi : v;
  }

  function round6(v) {
    return Math.round(v * 1e6) / 1e6;
  }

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

  function nextRand(ctx) {
    if (!ctx) return 0.5;
    if (typeof ctx.rng === 'function') return ctx.rng();
    var sim = ctx.sim;
    if (sim && typeof sim.rand === 'function') return sim.rand();
    if (sim && typeof sim.rng === 'function') return sim.rng();
    if (sim && typeof sim.nextFloat === 'function') return sim.nextFloat();
    var st = ctx.state || (sim && sim.state);
    if (st && Array.isArray(st.rng) && st.rng.length === 4) {
      return xoshiroNext(st.rng);
    }
    if (ctx.rng && Array.isArray(ctx.rng) && ctx.rng.length === 4) {
      return xoshiroNext(ctx.rng);
    }
    return 0.5;
  }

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

  function getRules(ctx) {
    var r = (ctx && ctx.rules) || (ctx && ctx.sim && ctx.sim.rules) || null;
    if (!r) return DEFAULT_RULES;
    return {
      buffCap: r.buffCap != null ? r.buffCap : DEFAULT_RULES.buffCap,
      debuffCap: r.debuffCap != null ? r.debuffCap : DEFAULT_RULES.debuffCap,
      damageModel: r.damageModel != null ? r.damageModel : DEFAULT_RULES.damageModel,
      maxSp: r.maxSp != null ? r.maxSp : DEFAULT_RULES.maxSp,
      timelineMin: r.timelineMin != null ? r.timelineMin : DEFAULT_RULES.timelineMin,
      timelineMax: r.timelineMax != null ? r.timelineMax : DEFAULT_RULES.timelineMax,
      guardFactor: r.guardFactor ?? 0.5,
      varianceBase: r.varianceMin ?? r.varianceBase ?? DEFAULT_RULES.varianceBase,
      varianceSpan: r.varianceRange ?? r.varianceSpan ?? DEFAULT_RULES.varianceSpan,
      selfDamageCanKo: r.selfDamageCanKo != null ? Boolean(r.selfDamageCanKo) : DEFAULT_RULES.selfDamageCanKo,
    };
  }

  function getCtx(ctx, sub) {
    var cmd = (ctx && ctx.cmd) || (sub && sub.cmd) || null;
    var targets = [];
    if (ctx && Array.isArray(ctx.targets)) targets = ctx.targets;
    else if (ctx && ctx.target) targets = [ctx.target];
    else if (sub && Array.isArray(sub.targets)) targets = sub.targets;
    var val = 0;
    if (ctx && ctx.value != null) val = Number(ctx.value);
    else if (sub && sub.value != null) val = Number(sub.value);
    var turns = 0;
    if (ctx && ctx.turns != null) turns = Number(ctx.turns);
    else if (sub && sub.turns != null) turns = Number(sub.turns);
    var attr = 0;
    if (ctx && ctx.attr != null) attr = Number(ctx.attr);
    else if (sub && sub.attr != null) attr = Number(sub.attr);
    else if (cmd && cmd.attr != null) attr = Number(cmd.attr);
    var sub2 = 0;
    if (ctx && ctx.sub2 != null) sub2 = Number(ctx.sub2);
    else if (sub && sub.sub2 != null) sub2 = Number(sub.sub2);
    return {
      src: (ctx && (ctx.src || ctx.actor)) || null,
      targets: targets,
      cmd: cmd,
      value: isNaN(val) ? 0 : val,
      turns: isNaN(turns) ? 0 : turns,
      attr: isNaN(attr) ? 0 : attr,
      sub2: isNaN(sub2) ? 0 : sub2,
      rules: getRules(ctx),
    };
  }

  function isAlive(u) {
    if (!u) return false;
    if (u.alive === false) return false;
    if (u.hp != null && u.hp <= 0) return false;
    return true;
  }

  function ensureBuffs(u) {
    if (!Array.isArray(u.buffs)) u.buffs = [];
    return u.buffs;
  }

  function ensureAilments(u) {
    if (!Array.isArray(u.ailments)) u.ailments = [];
    return u.ailments;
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
      if (!b) continue;
      if (normParam(b.param) === p) {
        sum += Number(b.value) || 0;
      }
    }
    var lo = -(rules ? rules.debuffCap : DEFAULT_RULES.debuffCap);
    var hi = rules ? rules.buffCap : DEFAULT_RULES.buffCap;
    return clamp(sum, lo, hi);
  }

  function getBaseStat(u, param) {
    if (!u) return 0;
    if (param === 'hp') return Number(u.maxHp != null ? u.maxHp : u.hp) || 0;
    var s = u.stats || u;
    if (param === 'inte') return Number(s.inte != null ? s.inte : s.int) || 0;
    return Number(s[param]) || 0;
  }

  function getEffectiveStat(u, param, rules) {
    var base = getBaseStat(u, param);
    if (param === 'hp') return Math.max(0, base);
    var pct = getBuffPct(u, param, rules);
    return Math.max(0, base * (1 + pct / 100));
  }

  function getAttrResist(u, attr, rules) {
    if (!u || !attr || attr < 1 || attr > 4) return 0;
    var base = 0;
    if (Array.isArray(u.attr) && u.attr.length >= attr) {
      base = Number(u.attr[attr - 1]) || 0;
    }
    var bonus = 0;
    if (Array.isArray(u.buffs)) {
      var key = 'attr_' + attr;
      for (var i = 0; i < u.buffs.length; i++) {
        var b = u.buffs[i];
        if (b && b.param === key) bonus += Number(b.value) || 0;
      }
    }
    var lo = -(rules ? rules.debuffCap : DEFAULT_RULES.debuffCap);
    var hi = rules ? rules.buffCap : DEFAULT_RULES.buffCap;
    return base + clamp(bonus, lo, hi);
  }

  function getDamageModPct(u, param, attr, cmd, targetCount, rules) {
    if (!u || !Array.isArray(u.buffs)) return 0;
    var isCommand = Boolean(cmd && cmd.id != null);
    var sum = 0;
    for (var i = 0; i < u.buffs.length; i++) {
      var b = u.buffs[i];
      if (!b || b.param !== param) continue;
      var k = b.kind || 'all';
      var match = false;
      if (k === 'all') match = true;
      else if (k === 'command') match = isCommand && (!b.category || b.category === cmd.category);
      else if (k === 'attack') match = !isCommand;
      else if (k === 'single') match = targetCount === 1;
      else if (k === 'target_all') match = targetCount > 1;
      else if (k === 'attr') match = (b.attr == null ? 0 : b.attr) === (attr || 0);
      if (match) sum += Number(b.value) || 0;
    }
    var lo = -(rules ? rules.debuffCap : DEFAULT_RULES.debuffCap);
    var hi = rules ? rules.buffCap : DEFAULT_RULES.buffCap;
    return clamp(sum, lo, hi);
  }

  function getAilmentResist(u, resistIdx, resistParam, rules) {
    var base = 0;
    if (Array.isArray(u.resist) && resistIdx >= 0 && resistIdx < u.resist.length) {
      base = Number(u.resist[resistIdx]) || 0;
    }
    var bonus = 0;
    if (Array.isArray(u.buffs)) {
      for (var i = 0; i < u.buffs.length; i++) {
        var b = u.buffs[i];
        if (b && b.param === resistParam) bonus += Number(b.value) || 0;
      }
    }
    var lo = -(rules ? rules.debuffCap : DEFAULT_RULES.debuffCap);
    var hi = rules ? rules.buffCap : DEFAULT_RULES.buffCap;
    return clamp(base + clamp(bonus, lo, hi), 0, 100);
  }

  function applyHpLoss(target, amount, events) {
    var dmg = Math.max(0, Math.floor(amount));
    var prevHp = Number(target.hp) || 0;
    var absorbed = Math.min(target.hpOver || 0, dmg);
    if (absorbed) target.hpOver -= absorbed;
    target.hp = Math.max(0, prevHp - (dmg - absorbed));
    if (dmg > 0) {
      target.hitSinceTurn = true;
      // R-A3: Sleep is cleared when damaged
      if (Array.isArray(target.ailments)) {
        for (var i = target.ailments.length - 1; i >= 0; i--) {
          if (target.ailments[i] && target.ailments[i].kind === 'sleep') {
            target.ailments.splice(i, 1);
            events.push({ t: 'ailment_end', dst: target.uid, kind: 'sleep', reason: 'damage' });
          }
        }
      }
    }
    if (target.hp <= 0) {
      target.hp = 0;
      target.alive = false;
      events.push({ t: 'ko', uid: target.uid });
    }
    return dmg;
  }

  function resolveVariance(cmd) {
    var v = (cmd && (cmd.variance || cmd.variance_rates)) || null;
    if (!Array.isArray(v) || v.length === 0) return [100];
    var clean = [];
    var sum = 0;
    for (var i = 0; i < v.length; i++) {
      var w = Number(v[i]);
      if (!isNaN(w) && w > 0) {
        clean.push(w);
        sum += w;
      } else {
        clean.push(0);
      }
    }
    if (sum <= 0) return [100];
    return clean;
  }

  function execDamageSub(rawCtx, sub, powerScale, continuousIdx) {
    var c = getCtx(rawCtx, sub);
    var src = c.src;
    var cmd = c.cmd;
    var rules = c.rules;
    var events = [];
    if (!src) return events;

    var relCode = cmd && cmd.rel != null ? Number(cmd.rel) : (cmd && cmd.relational_param != null ? Number(cmd.relational_param) : 2);
    // The simulator emits each hit immediately, including wake, DAMAGED and KO reactions.
    if (rawCtx.sim?.attack) {
      var live = c.targets.filter(isAlive);
      for (var target of live) {
        if (!isAlive(target)) continue;
        var attackOpts = {
          kind: 'skill', category: cmd?.category, rel: relCode, attr: c.attr,
          power: c.value * (powerScale ?? 1), variance: resolveVariance(cmd), targetCount: live.length,
        };
        if (rawCtx.damageUpSource) attackOpts.damageUpSource = rawCtx.damageUpSource;
        rawCtx.sim.attack(src, target, attackOpts, continuousIdx == null ? {} : { continuous: continuousIdx });
      }
      return events;
    }
    var atkParam = REL_TO_PARAM[relCode] || 'atk';
    var A = getEffectiveStat(src, atkParam === 'weak_def_or_res' ? 'atk' : atkParam, rules);
    var powerPct = c.value * (powerScale == null ? 1 : powerScale);
    var dmgUpSrc = (rawCtx && rawCtx.damageUpSource) || src;
    var varianceWeights = resolveVariance(cmd);
    var wSum = 0;
    for (var wi = 0; wi < varianceWeights.length; wi++) wSum += varianceWeights[wi];

    var critRate = Math.max(0, (Number(src.critRate) || 0) + getBuffPct(src, 'crt', rules));
    var critDmg = Math.max(100, (Number(src.critDmg) || 125) + getBuffPct(src, 'crd', rules));
    var aliveTargets = [];
    for (var ti = 0; ti < c.targets.length; ti++) {
      if (isAlive(c.targets[ti])) aliveTargets.push(c.targets[ti]);
    }
    var targetCount = aliveTargets.length;

    for (var i = 0; i < aliveTargets.length; i++) {
      var dst = aliveTargets[i];
      if (!isAlive(dst)) continue;

      var defParam = DEF_FOR_PARAM[atkParam] || 'def';
      var D;
      if (defParam === 'weak_def_or_res') {
        D = Math.min(getEffectiveStat(dst, 'def', rules), getEffectiveStat(dst, 'res', rules));
      } else {
        D = getEffectiveStat(dst, defParam, rules);
      }

      var base = (rawCtx && rawCtx.sim && typeof rawCtx.sim.baseDamage === 'function')
        ? rawCtx.sim.baseDamage(A, D, powerPct, rules.damageModel)
        : baseDamage(A, D, powerPct, rules.damageModel);
      var resistVal = getAttrResist(dst, c.attr, rules);
      var elem = c.attr ? Math.max(0, 1 - resistVal / 100) : 1.0;
      var weak = Boolean(c.attr && resistVal < 0);

      var noCrit = Boolean(rawCtx && rawCtx.noCrit);
      var noVar = Boolean(rawCtx && rawCtx.noVariance);
      var isCrit = !noCrit && nextRand(rawCtx) * 100 < critRate;
      var critMult = isCrit ? critDmg / 100 : 1;
      var varMult = noVar ? 1 : rules.varianceBase + rules.varianceSpan * nextRand(rawCtx);

      var dmgUp = getDamageModPct(dmgUpSrc, 'damage_up', c.attr, cmd, targetCount, rules);
      var dmgDown = getDamageModPct(dst, 'damage_down', c.attr, cmd, targetCount, rules);
      var bonus = Math.max(0, 1 + dmgUp / 100) * Math.max(0, 1 - dmgDown / 100);
      var guard = dst.guard ? (rules.guardFactor ?? 0.5) : 1;

      var total = base * elem * critMult * varMult * bonus * guard;
      var hits = varianceWeights.length;

      for (var h = 0; h < hits; h++) {
        if (!isAlive(dst)) break;
        var w = varianceWeights[h];
        var hitAmt = total > 0 && w > 0 ? Math.max(1, Math.floor(total * (w / wSum))) : 0;
        var ev = {
          t: 'damage',
          src: src.uid,
          dst: dst.uid,
          amount: hitAmt,
          hit: h,
          hits: hits,
          crit: isCrit,
          attr: c.attr,
          weak: weak,
        };
        if (continuousIdx != null) ev.continuous = continuousIdx;
        events.push(ev);
        applyHpLoss(dst, hitAmt, events);
      }
    }
    return events;
  }

  function makeHealHandler(allowOver) {
    return function (rawCtx, sub) {
      var c = getCtx(rawCtx, sub);
      var src = c.src;
      var cmd = c.cmd;
      var rules = c.rules;
      var events = [];
      if (!src) return events;

      var relCode = cmd && cmd.rel != null ? Number(cmd.rel) : (cmd && cmd.relational_param != null ? Number(cmd.relational_param) : 5);
      if (relCode === 0) relCode = 5; // heals default to RES (§1.6 R-D2)
      var param = REL_TO_PARAM[relCode] || 'res';
      var stat = getEffectiveStat(src, param === 'weak_def_or_res' ? 'res' : param, rules);
      var varMult = (rawCtx && rawCtx.noVariance) ? 1 : rules.varianceBase + rules.varianceSpan * nextRand(rawCtx);
      var rawAmt = c.value > 0 ? Math.floor(stat * (c.value / 100) * varMult) : 0;
      if (c.value > 0 && stat > 0 && rawAmt < 1) rawAmt = 1;

      for (var i = 0; i < c.targets.length; i++) {
        var dst = c.targets[i];
        if (!isAlive(dst)) continue;
        var maxHp = Number(dst.maxHp) || 0;
        var prevHp = Number(dst.hp) || 0;
        var space = Math.max(0, maxHp - prevHp);
        var healed = Math.min(rawAmt, space);
        dst.hp = prevHp + healed;
        var over = 0;
        if (allowOver && rawAmt > space) {
          over = rawAmt - space;
          dst.hpOver = (Number(dst.hpOver) || 0) + over;
        }
        var ev = { t: 'heal', src: src.uid, dst: dst.uid, amount: allowOver ? healed + over : healed };
        if (allowOver) {
          ev.overheal = true;
          ev.over = over;
        }
        events.push(ev);
      }
      return events;
    };
  }

  function makeAilmentHandler(typeCode) {
    var info = AILMENT_BY_TYPE[typeCode];
    return function (rawCtx, sub) {
      var c = getCtx(rawCtx, sub);
      var events = [];
      var turns = Math.max(1, c.turns || 1);

      for (var i = 0; i < c.targets.length; i++) {
        var dst = c.targets[i];
        if (!isAlive(dst)) continue;

        if (dst.statusTroubleBlock || dst.ailmentImmune || dst.immuneAilments || getBuffPct(dst, 'immune', c.rules) > 0) {
          events.push({ t: 'resist', dst: dst.uid, kind: info.kind, reason: 'immune' });
          continue;
        }
        var resist = getAilmentResist(dst, info.resistIdx, info.resistParam, c.rules);
        if (resist >= 100) {
          events.push({ t: 'resist', dst: dst.uid, kind: info.kind, reason: 'resist' });
          continue;
        }
        var chance = (c.value / 100) * Math.max(0, 1 - resist / 100);
        if (nextRand(rawCtx) < chance) {
          var list = ensureAilments(dst);
          var existing = null;
          for (var j = 0; j < list.length; j++) {
            if (list[j] && list[j].kind === info.kind) {
              existing = list[j];
              break;
            }
          }
          if (existing) {
            existing.turns = Math.max(existing.turns || 0, turns);
          } else {
            list.push({ kind: info.kind, turns: turns });
          }
          events.push({ t: 'ailment', dst: dst.uid, kind: info.kind, turns: turns });
        } else {
          events.push({ t: 'resist', dst: dst.uid, kind: info.kind, reason: 'roll' });
        }
      }
      return events;
    };
  }

  function makeStatBuffHandler(typeCode) {
    var spec = STAT_BUFF_BY_TYPE[typeCode];
    return function (rawCtx, sub) {
      var c = getCtx(rawCtx, sub);
      var events = [];
      var turns = Math.max(1, c.turns || 1);
      var signedVal = spec.sign * Math.abs(c.value);

      for (var i = 0; i < c.targets.length; i++) {
        var dst = c.targets[i];
        if (!isAlive(dst)) continue;
        ensureBuffs(dst).push({ param: spec.param, value: signedVal, turns: turns });
        events.push({ t: 'buff', dst: dst.uid, param: spec.param, value: signedVal, turns: turns });
      }
      return events;
    };
  }

  function makeBuffResetHandler(typeCode) {
    var spec = BUFF_RESET_BY_TYPE[typeCode];
    return function (rawCtx, sub) {
      var c = getCtx(rawCtx, sub);
      var events = [];

      for (var i = 0; i < c.targets.length; i++) {
        var dst = c.targets[i];
        if (!isAlive(dst)) continue;
        var list = ensureBuffs(dst);
        var removed = 0;
        for (var j = list.length - 1; j >= 0; j--) {
          var b = list[j];
          if (!b || normParam(b.param) !== spec.param) continue;
          if (spec.dir > 0 && b.value > 0) {
            list.splice(j, 1);
            removed += 1;
          } else if (spec.dir < 0 && b.value < 0) {
            list.splice(j, 1);
            removed += 1;
          }
        }
        events.push({
          t: 'buff_reset',
          dst: dst.uid,
          param: spec.param,
          dir: spec.dir > 0 ? 'buff' : 'debuff',
          removed: removed,
        });
      }
      return events;
    };
  }

  function handleRandomBuffReset(rawCtx, sub) {
    var c = getCtx(rawCtx, sub);
    var events = [];
    var maxRemove = Math.max(1, c.turns || 1);

    for (var i = 0; i < c.targets.length; i++) {
      var dst = c.targets[i];
      if (!isAlive(dst)) continue;
      var list = ensureBuffs(dst);
      var removed = [];
      for (var r = 0; r < maxRemove; r++) {
        var indices = [];
        for (var j = 0; j < list.length; j++) {
          if (list[j] && list[j].value > 0) indices.push(j);
        }
        if (indices.length === 0) break;
        var pick = indices[Math.floor(nextRand(rawCtx) * indices.length)];
        var entry = list.splice(pick, 1)[0];
        removed.push(entry.param);
      }
      events.push({
        t: 'buff_reset',
        dst: dst.uid,
        param: 'random',
        dir: 'buff',
        removed: removed.length,
        params: removed,
      });
    }
    return events;
  }

  function makeTimelineHandler(sign) {
    return function (rawCtx, sub) {
      var c = getCtx(rawCtx, sub);
      var rules = c.rules;
      var events = [];
      var mag = Math.abs(c.value);

      for (var i = 0; i < c.targets.length; i++) {
        var dst = c.targets[i];
        if (!isAlive(dst)) continue;
        if (rawCtx.sim?.shiftGauge) {
          rawCtx.sim.shiftGauge(dst, sign * mag);
          continue;
        }
        var resist = getBuffPct(dst, 'timelineResist', rules);
        if (!resist && dst.timelineDownResist) {
          resist = dst.timelineDownResist === true ? 100 : Number(dst.timelineDownResist);
        }
        if (sign < 0 && resist >= 100) {
          events.push({ t: 'resist', dst: dst.uid, kind: 'timeline_down', reason: 'evility' });
          continue;
        }
        var oldPos = Number(dst.pos) || 0;
        var newPos = round6(clamp(oldPos + sign * mag * (sign < 0 ? 1 - resist / 100 : 1), rules.timelineMin, rules.timelineMax));
        dst.pos = newPos;
        events.push({ t: 'gauge', uid: dst.uid, delta: round6(newPos - oldPos) });
      }
      return events;
    };
  }

  function makeSpHandler(sign) {
    return function (rawCtx, sub) {
      var c = getCtx(rawCtx, sub);
      var rules = c.rules;
      var events = [];
      var mag = Math.abs(c.value);

      for (var i = 0; i < c.targets.length; i++) {
        var dst = c.targets[i];
        if (!isAlive(dst)) continue;
        var oldSp = Number(dst.sp) || 0;
        var newSp = clamp(oldSp + sign * mag, 0, rules.maxSp);
        dst.sp = newSp;
        events.push({ t: 'sp', uid: dst.uid, delta: newSp - oldSp });
      }
      return events;
    };
  }

  function makeResistBuffHandler(typeCode) {
    var param = RESIST_BUFF_BY_TYPE[typeCode];
    return function (rawCtx, sub) {
      var c = getCtx(rawCtx, sub);
      var events = [];
      var turns = Math.max(1, c.turns || 1);
      var val = Math.abs(c.value);

      for (var i = 0; i < c.targets.length; i++) {
        var dst = c.targets[i];
        if (!isAlive(dst)) continue;
        ensureBuffs(dst).push({ param: param, value: val, turns: turns });
        events.push({ t: 'buff', dst: dst.uid, param: param, value: val, turns: turns });
      }
      return events;
    };
  }

  function handleDamageHpRatio(rawCtx, sub) {
    var c = getCtx(rawCtx, sub);
    var src = c.src;
    var events = [];
    var ratio = Math.max(0, c.value) / 100;

    for (var i = 0; i < c.targets.length; i++) {
      var dst = c.targets[i];
      if (!isAlive(dst)) continue;
      var amount = Math.floor(Math.max(0, Number(dst.hp) || 0) * ratio);
      if (ratio > 0 && dst.hp > 0 && amount < 1) amount = 1;
      if (rawCtx.sim?.damage) {
        rawCtx.sim.damage(src, dst, amount, { attr: c.attr, ratio: true });
        continue;
      }
      events.push({
        t: 'damage',
        src: src ? src.uid : null,
        dst: dst.uid,
        amount: amount,
        hit: 0,
        hits: 1,
        crit: false,
        attr: c.attr,
        weak: false,
        ratio: true,
      });
      applyHpLoss(dst, amount, events);
    }
    return events;
  }

  function handleSelfDamage(rawCtx, sub) {
    var c = getCtx(rawCtx, sub);
    var rules = c.rules;
    var events = [];
    var ratio = Math.max(0, c.value) / 100;
    var targets = c.src ? [c.src] : [];

    for (var i = 0; i < targets.length; i++) {
      var dst = targets[i];
      if (!isAlive(dst)) continue;
      var maxHp = Math.max(0, Number(dst.maxHp) || Number(dst.hp) || 0);
      var rawAmt = Math.floor(maxHp * ratio);
      var amount = rules.selfDamageCanKo ? rawAmt : Math.min(rawAmt, Math.max(0, (Number(dst.hp) || 0) - 1));
      if (rawCtx.sim?.damage) {
        rawCtx.sim.damage(c.src, dst, amount, { self: true });
        continue;
      }
      events.push({
        t: 'damage',
        src: c.src ? c.src.uid : dst.uid,
        dst: dst.uid,
        amount: amount,
        hit: 0,
        hits: 1,
        crit: false,
        attr: 0,
        weak: false,
        self: true,
      });
      applyHpLoss(dst, amount, events);
    }
    return events;
  }

  function makeDamageModHandler(param, kind, fixedAttr) {
    return function (rawCtx, sub) {
      var c = getCtx(rawCtx, sub);
      var events = [];
      var turns = Math.max(1, c.turns || 1);
      var val = Math.abs(c.value);

      for (var i = 0; i < c.targets.length; i++) {
        var dst = c.targets[i];
        if (!isAlive(dst)) continue;
        var entry = { param: param, kind: kind, value: val, turns: turns };
        if (fixedAttr != null) entry.attr = fixedAttr;
        ensureBuffs(dst).push(entry);
        events.push({
          t: 'buff',
          dst: dst.uid,
          param: param,
          kind: kind,
          attr: fixedAttr != null ? fixedAttr : undefined,
          value: val,
          turns: turns,
        });
      }
      return events;
    };
  }

  function handleContinuousAttack(rawCtx, sub) {
    var c = getCtx(rawCtx, sub);
    var cmd = c.cmd;
    var rates = (cmd && (cmd.continuous || cmd.continuous_attack_rates)) || [];
    if (!Array.isArray(rates) || rates.length <= 1) {
      return [{ t: 'effect_skipped', type: 132, reason: 'no_continuous_rates' }];
    }
    var events = [];
    // R-D3: perform len(rates) - 1 follow-up DAMAGE executions at rates[k]/100
    for (var k = 1; k < rates.length; k++) {
      var rate = Number(rates[k]);
      if (isNaN(rate) || rate <= 0) continue;
      var followEvents = execDamageSub(rawCtx, sub, rate / 100, k);
      for (var i = 0; i < followEvents.length; i++) events.push(followEvents[i]);
    }
    return events;
  }

  function makeAttrResistHandler(sign) {
    return function (rawCtx, sub) {
      var c = getCtx(rawCtx, sub);
      var events = [];
      var turns = Math.max(1, c.turns || 1);
      var signedVal = sign * Math.abs(c.value);
      // In m_command, sub2 carries the target element (1=Fire,2=Water,3=Wind,4=Star)
      var elem = (c.sub2 >= 1 && c.sub2 <= 4) ? c.sub2 : ((c.attr >= 1 && c.attr <= 4) ? c.attr : 0);
      var elems = elem >= 1 && elem <= 4 ? [elem] : [1, 2, 3, 4];

      for (var i = 0; i < c.targets.length; i++) {
        var dst = c.targets[i];
        if (!isAlive(dst)) continue;
        var list = ensureBuffs(dst);
        for (var e = 0; e < elems.length; e++) {
          var param = 'attr_' + elems[e];
          list.push({ param: param, attr: elems[e], value: signedVal, turns: turns });
          events.push({ t: 'buff', dst: dst.uid, param: param, attr: elems[e], value: signedVal, turns: turns });
        }
      }
      return events;
    };
  }

  // Exact 60 handlers covering DB-used command_types (60 + 68 UNHANDLED = 128).
  var HANDLERS = {
    1:   function (ctx, sub) { return execDamageSub(ctx, sub, 1, null); },
    2:   makeHealHandler(false),
    4:   makeAilmentHandler(4),
    5:   makeAilmentHandler(5),
    6:   makeAilmentHandler(6),
    7:   makeAilmentHandler(7),
    8:   makeStatBuffHandler(8),
    9:   makeStatBuffHandler(9),
    10:  makeStatBuffHandler(10),
    11:  makeStatBuffHandler(11),
    12:  makeStatBuffHandler(12),
    13:  makeStatBuffHandler(13),
    14:  makeStatBuffHandler(14),
    15:  makeStatBuffHandler(15),
    16:  makeStatBuffHandler(16),
    17:  makeStatBuffHandler(17),
    20:  makeTimelineHandler(1),
    21:  makeTimelineHandler(-1),
    22:  makeBuffResetHandler(22),
    23:  makeBuffResetHandler(23),
    24:  makeBuffResetHandler(24),
    25:  makeBuffResetHandler(25),
    26:  makeBuffResetHandler(26),
    32:  makeSpHandler(1),
    33:  makeSpHandler(-1),
    34:  makeResistBuffHandler(34),
    35:  makeResistBuffHandler(35),
    36:  makeResistBuffHandler(36),
    37:  makeResistBuffHandler(37),
    44:  handleDamageHpRatio,
    47:  handleSelfDamage,
    48:  makeBuffResetHandler(48),
    49:  makeBuffResetHandler(49),
    50:  makeBuffResetHandler(50),
    51:  makeBuffResetHandler(51),
    52:  makeBuffResetHandler(52),
    53:  handleRandomBuffReset,
    63:  makeStatBuffHandler(63),
    64:  makeStatBuffHandler(64),
    65:  makeStatBuffHandler(65),
    66:  makeStatBuffHandler(66),
    101: makeDamageModHandler('damage_up', 'all', null),
    103: makeDamageModHandler('damage_up', 'command', null),
    104: makeDamageModHandler('damage_up', 'single', null),
    106: makeDamageModHandler('damage_up', 'attr', 0),
    107: makeDamageModHandler('damage_up', 'attr', 1),
    108: makeDamageModHandler('damage_up', 'attr', 2),
    109: makeDamageModHandler('damage_up', 'attr', 3),
    110: makeDamageModHandler('damage_up', 'attr', 4),
    111: makeDamageModHandler('damage_down', 'all', null),
    113: makeDamageModHandler('damage_down', 'command', null),
    114: makeDamageModHandler('damage_down', 'single', null),
    123: makeHealHandler(true),
    125: makeBuffResetHandler(125),
    126: makeBuffResetHandler(126),
    127: makeBuffResetHandler(127),
    128: makeBuffResetHandler(128),
    132: handleContinuousAttack,
    142: makeAttrResistHandler(1),
    143: makeAttrResistHandler(-1),
  };

  function isExecutableCommand(cmd) {
    if (!cmd) return false;
    var types = cmd.types || cmd.command_types;
    if (!Array.isArray(types) || types.length === 0) return false;
    for (var i = 0; i < types.length; i++) {
      var t = Number(types[i]);
      if (Object.prototype.hasOwnProperty.call(HANDLERS, t)) return true;
    }
    return false;
  }

  function install(BattleSim) {
    if (!BattleSim || typeof BattleSim.registerEffect !== 'function') return false;
    var keys = Object.keys(HANDLERS);
    for (var i = 0; i < keys.length; i++) {
      var code = Number(keys[i]);
      BattleSim.registerEffect(code, HANDLERS[code]);
    }
    return true;
  }

  return {
    install: install,
    HANDLERS: HANDLERS,
    UNHANDLED: UNHANDLED,
    isExecutableCommand: isExecutableCommand,
    baseDamage: baseDamage,
  };
});
