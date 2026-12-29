import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const BattleEffects = require('../../client/battle_effects.js');
const BattleAi = require('../../client/battle_ai.js');

const fixturesPath = path.resolve(import.meta.dirname, 'fixtures/fx_fixtures.json');
const fixtures = JSON.parse(fs.readFileSync(fixturesPath, 'utf8'));

function makeRng(seq) {
  let i = 0;
  return () => {
    const val = seq[i % seq.length];
    i += 1;
    return val;
  };
}

function makeUnit(overrides = {}) {
  return {
    uid: overrides.uid || 'u1',
    side: overrides.side || 'P',
    slot: overrides.slot ?? 1,
    ref: overrides.ref ?? 1,
    maxHp: overrides.maxHp ?? 1000,
    hp: overrides.hp ?? 1000,
    sp: overrides.sp ?? 50,
    stats: {
      atk: 200,
      def: 100,
      inte: 150,
      res: 120,
      spd: 50,
      ...(overrides.stats || {}),
    },
    critRate: overrides.critRate ?? 10,
    critDmg: overrides.critDmg ?? 150,
    attr: overrides.attr ? [...overrides.attr] : [0, 0, 0, 0],
    resist: overrides.resist ? [...overrides.resist] : [0, 0, 0, 0],
    pos: overrides.pos ?? 500,
    buffs: overrides.buffs ? overrides.buffs.map((b) => ({ ...b })) : [],
    ailments: overrides.ailments ? overrides.ailments.map((a) => ({ ...a })) : [],
    guard: Boolean(overrides.guard),
    alive: overrides.alive !== undefined ? overrides.alive : true,
    turns: overrides.turns ?? 0,
    aiUses: overrides.aiUses ? { ...overrides.aiUses } : {},
    angryFired: overrides.angryFired ? [...overrides.angryFired] : [],
    hitSinceTurn: Boolean(overrides.hitSinceTurn),
    commands: overrides.commands ? [...overrides.commands] : [],
    ...Object.fromEntries(
      Object.entries(overrides).filter(([k]) => !['stats', 'attr', 'resist', 'buffs', 'ailments', 'aiUses', 'angryFired', 'commands'].includes(k))
    ),
  };
}

function makeMockSim(payload = {}) {
  const registeredEffects = new Map();
  let registeredAi = null;
  const sim = {
    payload: { enemies: {}, commands: {}, ...payload },
    rules: { buffCap: 500, debuffCap: 80, damageModel: 'jp_hatena_rational', maxSp: 100, enemyUsesSp: false, ...(payload.rules || {}) },
    registerEffect(type, fn) {
      registeredEffects.set(Number(type), fn);
    },
    registerAi(ai) {
      registeredAi = ai;
    },
    getCommand(id) {
      return sim.payload.commands[id] || null;
    },
    isExecutableCommand(cmd) {
      return BattleEffects.isExecutableCommand(cmd);
    },
    execEffect(type, ctx, sub) {
      const fn = registeredEffects.get(Number(type));
      if (!fn) return [{ t: 'effect_skipped', type: Number(type) }];
      return fn(ctx, sub);
    },
    get registeredEffects() {
      return registeredEffects;
    },
    get registeredAi() {
      return registeredAi;
    },
  };
  BattleEffects.install(sim);
  BattleAi.install(sim);
  return sim;
}

describe('DB command_types coverage & module safety', () => {
  it('union of HANDLERS and UNHANDLED exactly matches DB-used m_command.command_types', () => {
    const handlerKeys = Object.keys(BattleEffects.HANDLERS).map(Number);
    const unhandledKeys = Object.keys(BattleEffects.UNHANDLED).map(Number);
    const handlerSet = new Set(handlerKeys);
    const unhandledSet = new Set(unhandledKeys);

    // Strictly disjoint
    for (const k of handlerSet) {
      assert.equal(unhandledSet.has(k), false, `Type ${k} is in both HANDLERS and UNHANDLED`);
    }

    const union = [...new Set([...handlerKeys, ...unhandledKeys])].sort((a, b) => a - b);
    const expected = [...fixtures.allTypes].sort((a, b) => a - b);

    assert.equal(expected.length, 128, 'Expected 128 distinct DB command_types');
    assert.deepEqual(union, expected);
  });

  it('UNHANDLED counts match exact DB counts from fx_fixtures.json', () => {
    for (const [k, info] of Object.entries(BattleEffects.UNHANDLED)) {
      assert.equal(typeof info.name, 'string');
      assert.equal(typeof info.reason, 'string');
      assert.ok(info.reason.length > 0);
      assert.equal(info.count, fixtures.typeCounts[k], `Count mismatch for UNHANDLED type ${k}`);
    }
  });

  it('contains zero http://, https://, fetch, Date, or Math.random in pure modules', () => {
    for (const rel of ['../../client/battle_effects.js', '../../client/battle_ai.js']) {
      const src = fs.readFileSync(path.resolve(import.meta.dirname, rel), 'utf8');
      assert.equal(src.includes('http://'), false, `${rel} contains http://`);
      assert.equal(src.includes('https://'), false, `${rel} contains https://`);
      assert.equal(/\bMath\.random\b/.test(src), false, `${rel} uses Math.random`);
      assert.equal(/\bfetch\s*\(/.test(src), false, `${rel} uses fetch()`);
      assert.equal(/\bnew\s+Date\b|\bDate\.now\b/.test(src), false, `${rel} uses Date`);
    }
  });

  it('isExecutableCommand returns true iff at least one command type is handled', () => {
    assert.equal(BattleEffects.isExecutableCommand(fixtures.sampleCommands['3300091']), true);
    assert.equal(BattleEffects.isExecutableCommand({ types: [3, 1] }), true);
    assert.equal(BattleEffects.isExecutableCommand({ types: [3, 40, 150] }), false);
    assert.equal(BattleEffects.isExecutableCommand({ types: [] }), false);
    assert.equal(BattleEffects.isExecutableCommand(null), false);
  });

  it('install() registers all handlers and unknown effects emit effect_skipped', () => {
    const sim = makeMockSim();
    assert.equal(sim.registeredEffects.size, Object.keys(BattleEffects.HANDLERS).length);
    assert.equal(typeof sim.registeredAi.enemyTurn, 'function');
    assert.equal(typeof sim.registeredAi.autoAction, 'function');
    const ev = sim.execEffect(40, { src: makeUnit(), targets: [] });
    assert.deepEqual(ev, [{ t: 'effect_skipped', type: 40 }]);
  });
});

describe('battle_effects.js handlers', () => {
  it('1 DAMAGE: formula, element weakness, crit, variance split, guard, sleep clear, KO', () => {
    const src = makeUnit({ uid: 'p1', side: 'P', stats: { atk: 300, def: 100, inte: 100, res: 100, spd: 50 }, critRate: 100, critDmg: 150 });
    const dst = makeUnit({ uid: 'e1', side: 'E', maxHp: 1200, hp: 1200, stats: { atk: 100, def: 100, inte: 100, res: 100, spd: 50 }, attr: [-100, 0, 0, 0], ailments: [{ kind: 'sleep', turns: 2 }] });
    const cmd = { id: 1001, attr: 1, rel: 2, variance: [50, 50] };
    // rng: 0.0 -> crit succeeds (<100); 0.5 -> var = 1.0
    const ev = BattleEffects.HANDLERS[1]({ src, targets: [dst], cmd, value: 100, attr: 1, rng: makeRng([0.0, 0.5]) });

    // A=300, D=100, r=3 => jp_hatena_rational base = 0.6*300*(9.9/3.1) = 1782/3.1
    // elem = 2.0; crit = 1.5; var = 1.0 => total = 5346/3.1 => floor(/2) = 862 each
    const dmgEvents = ev.filter((e) => e.t === 'damage');
    assert.equal(dmgEvents.length, 2);
    assert.equal(dmgEvents[0].amount, 862);
    assert.equal(dmgEvents[1].amount, 862); // raw hit is 862 before HP clamp
    assert.equal(dmgEvents[0].crit, true);
    assert.equal(dmgEvents[0].weak, true);
    assert.equal(dst.hp, 0);
    assert.equal(dst.alive, false);
    assert.equal(dst.hitSinceTurn, true);
    assert.equal(dst.ailments.length, 0, 'Sleep should be cleared on damage');
    assert.ok(ev.some((e) => e.t === 'ko' && e.uid === 'e1'));
  });

  it('1 DAMAGE: WEAK_DEF_OR_RES (11) picks lower of DEF/RES and guard halves damage', () => {
    const src = makeUnit({ uid: 'p1', stats: { atk: 200 }, critRate: 0 });
    const dst = makeUnit({ uid: 'e1', side: 'E', maxHp: 1000, hp: 1000, stats: { def: 400, res: 50 }, guard: true });
    const cmd = { id: 1002, attr: 0, rel: 11, variance: [100] };
    const ev = BattleEffects.HANDLERS[1]({ src, targets: [dst], cmd, value: 100, attr: 0, rng: makeRng([0.99, 0.5]) });
    // A=200, D=min(400,50)=50, r=4 => base=0.6*200*(16.5/4.1)=1980/4.1; guard=0.5 => floor=241
    assert.equal(ev[0].amount, 241);
  });

  it('1 DAMAGE: emits 0 damage when DEF >> ATK under jp_hatena_rational without waking sleep', () => {
    const src = makeUnit({ uid: 'p1', stats: { atk: 100 }, critRate: 0 });
    const dst = makeUnit({ uid: 'e1', side: 'E', maxHp: 500, hp: 500, stats: { def: 10000 }, ailments: [{ kind: 'sleep', turns: 2 }] });
    const cmd = { id: 1003, attr: 0, rel: 2, variance: [100] };
    const ev = BattleEffects.HANDLERS[1]({ src, targets: [dst], cmd, value: 100, attr: 0, noCrit: true, noVariance: true });
    assert.equal(ev[0].amount, 0);
    assert.equal(dst.hp, 500);
    assert.equal(dst.hitSinceTurn, false);
    assert.equal(dst.ailments.length, 1, 'Sleep must not clear on 0 damage');
  });

  it('1 DAMAGE: supports jp_wiki_expr & legacy_p3_1 overrides and sim.baseDamage delegation', () => {
    const src = makeUnit({ uid: 'p1', stats: { atk: 200 }, critRate: 0 });
    const dst = makeUnit({ uid: 'e1', side: 'E', maxHp: 5000, hp: 5000, stats: { def: 100 } });
    const cmd = { id: 1004, attr: 0, rel: 2, variance: [100] };

    // legacy_p3_1: (200^2 / 300) * 1.5 = 200
    const evLegacy = BattleEffects.HANDLERS[1]({
      src, targets: [dst], cmd, value: 150, attr: 0, noCrit: true, noVariance: true,
      rules: { damageModel: 'legacy_p3_1' },
    });
    assert.equal(evLegacy[0].amount, 200);

    // jp_wiki_expr: r=2, p=1.5, k=0.375 => 0.5*200*(4 + 0.625*2 - 0.375)/2 * 1.5 = 50*4.875*1.5 = 365.625 => floor 365
    dst.hp = 5000;
    const evWiki = BattleEffects.HANDLERS[1]({
      src, targets: [dst], cmd, value: 150, attr: 0, noCrit: true, noVariance: true,
      rules: { damageModel: 'jp_wiki_expr' },
    });
    assert.equal(evWiki[0].amount, 365);

    // Exact match between BattleEffects.baseDamage and BattleAi.baseDamage across all models
    for (const model of ['jp_hatena_rational', 'jp_wiki_expr', 'legacy_p3_1']) {
      assert.equal(BattleEffects.baseDamage(200, 100, 160, model), BattleAi.baseDamage(200, 100, 160, model));
    }
    assert.equal(BattleEffects.baseDamage(0, 100, 100, 'jp_hatena_rational'), 0);
    assert.equal(BattleEffects.baseDamage(200, 100, 0, 'jp_hatena_rational'), 0);

    // Delegates to sim.baseDamage when provided
    const calls = [];
    const customSim = {
      rules: { damageModel: 'jp_wiki_expr' },
      baseDamage(A, D, power, model) {
        calls.push({ A, D, power, model });
        return 777;
      },
    };
    dst.hp = 5000;
    const evDelegated = BattleEffects.HANDLERS[1]({
      sim: customSim, src, targets: [dst], cmd, value: 160, attr: 0, noCrit: true, noVariance: true,
    });
    assert.equal(evDelegated[0].amount, 777);
    assert.deepEqual(calls, [{ A: 200, D: 100, power: 160, model: 'jp_wiki_expr' }]);
  });

  it('1 DAMAGE: respects damageUpSource override in standalone mode and sim.attack forwarding', () => {
    const src = makeUnit({ uid: 'p1', stats: { atk: 200 }, critRate: 0, buffs: [{ param: 'damage_up', kind: 'all', value: 100 }] });
    const helper = makeUnit({ uid: 'p2', buffs: [{ param: 'damage_up', kind: 'all', value: 50 }] });
    const dst = makeUnit({ uid: 'e1', side: 'E', maxHp: 5000, hp: 5000, stats: { def: 200 } });
    const cmd = { id: 1005, attr: 0, rel: 2, variance: [100] };

    // Uses helper's +50% instead of src's +100%: (180/1.1) * 1.5 = 245.4545 => 245
    const ev = BattleEffects.HANDLERS[1]({
      src, damageUpSource: helper, targets: [dst], cmd, value: 100, attr: 0, noCrit: true, noVariance: true,
    });
    assert.equal(ev[0].amount, 245);

    // Forwards damageUpSource to sim.attack when present
    let capturedOpts = null;
    const simWithAttack = {
      attack(_s, _t, opts) { capturedOpts = opts; },
    };
    BattleEffects.HANDLERS[1]({
      sim: simWithAttack, src, damageUpSource: helper, targets: [dst], cmd, value: 100, attr: 0,
    });
    assert.equal(capturedOpts.damageUpSource, helper);
  });

  it('2 HEAL and 123 HEAL_OVER cap and overflow to hpOver', () => {
    const healer = makeUnit({ uid: 'p1', stats: { res: 200 } });
    const ally = makeUnit({ uid: 'p2', maxHp: 500, hp: 450 });
    const evHeal = BattleEffects.HANDLERS[2]({ src: healer, targets: [ally], cmd: { rel: 5 }, value: 100, rng: makeRng([0.5]) });
    assert.equal(ally.hp, 500);
    assert.equal(evHeal[0].amount, 50);

    const evOver = BattleEffects.HANDLERS[123]({ src: healer, targets: [ally], cmd: { rel: 5 }, value: 100, rng: makeRng([0.5]) });
    assert.equal(ally.hp, 500);
    assert.equal(ally.hpOver, 200);
    assert.equal(evOver[0].overheal, true);
    assert.equal(evOver[0].over, 200);
  });

  it('4..7 Ailments, 34..37 resist buffs, and immunity', () => {
    const src = makeUnit({ uid: 'p1' });
    const dst1 = makeUnit({ uid: 'e1', side: 'E', resist: [0, 0, 0, 0] });
    const ev1 = BattleEffects.HANDLERS[4]({ src, targets: [dst1], value: 100, turns: 3, rng: makeRng([0.1]) });
    assert.deepEqual(ev1, [{ t: 'ailment', dst: 'e1', kind: 'poison', turns: 3 }]);
    assert.equal(dst1.ailments[0].kind, 'poison');

    // Apply resist buff (35 PARALYZE_RESIST +100) then paralyze (5)
    BattleEffects.HANDLERS[35]({ src, targets: [dst1], value: 100, turns: 2 });
    const ev2 = BattleEffects.HANDLERS[5]({ src, targets: [dst1], value: 100, turns: 2, rng: makeRng([0.0]) });
    assert.equal(ev2[0].t, 'resist');
    assert.equal(ev2[0].reason, 'resist');

    // Full immunity flag
    const immune = makeUnit({ uid: 'e2', side: 'E', statusTroubleBlock: true });
    const ev3 = BattleEffects.HANDLERS[7]({ src, targets: [immune], value: 100, turns: 3, rng: makeRng([0.0]) });
    assert.deepEqual(ev3, [{ t: 'resist', dst: 'e2', kind: 'forget', reason: 'immune' }]);
  });

  it('8..17, 63..66 stat buffs/debuffs stack and cap at [-80, +500], and resets clear cleanly', () => {
    const src = makeUnit({ uid: 'p1', stats: { atk: 100 }, critRate: 0 });
    const dst = makeUnit({ uid: 'e1', side: 'E', stats: { def: 100 }, maxHp: 50000, hp: 50000 });

    // Stack ATK up +600 twice => capped at +500% (effective ATK = 600)
    BattleEffects.HANDLERS[8]({ src, targets: [src], value: 600, turns: 3 });
    BattleEffects.HANDLERS[8]({ src, targets: [src], value: 600, turns: 3 });
    // Debuff DEF -60 twice => capped at -80% (effective DEF = 20)
    BattleEffects.HANDLERS[14]({ src, targets: [dst], value: 60, turns: 3 });
    BattleEffects.HANDLERS[14]({ src, targets: [dst], value: 60, turns: 3 });
    const evDmg = BattleEffects.HANDLERS[1]({ src, targets: [dst], cmd: { rel: 2, variance: [100] }, value: 100, rng: makeRng([0.99, 0.5]) });
    // A=600, D=20, r=30 => base = 0.6*600*(749.7/30.1) = 8966.5116... -> floor = 8966
    assert.equal(evDmg[0].amount, 8966);

    // Add CRT/CRD up/down then reset specific buffs/debuffs
    BattleEffects.HANDLERS[63]({ src, targets: [src], value: 20, turns: 2 });
    BattleEffects.HANDLERS[64]({ src, targets: [src], value: 10, turns: 2 });
    BattleEffects.HANDLERS[65]({ src, targets: [src], value: 30, turns: 2 });
    BattleEffects.HANDLERS[66]({ src, targets: [src], value: 15, turns: 2 });

    const r1 = BattleEffects.HANDLERS[22]({ src, targets: [src] }); // ATK_UP_RESET
    assert.equal(r1[0].removed, 2);
    const r2 = BattleEffects.HANDLERS[49]({ src, targets: [dst] }); // DEF_DOWN_RESET
    assert.equal(r2[0].removed, 2);
    const r3 = BattleEffects.HANDLERS[125]({ src, targets: [src] }); // CRT_UP_RESET
    assert.equal(r3[0].removed, 1);
    const r4 = BattleEffects.HANDLERS[128]({ src, targets: [src] }); // CRD_DOWN_RESET
    assert.equal(r4[0].removed, 1);

    // 53 RANDOM_BUFF_RESET removes one positive buff (CRD_UP left)
    const r5 = BattleEffects.HANDLERS[53]({ src, targets: [src], turns: 1, rng: makeRng([0.0]) });
    assert.equal(r5[0].removed, 1);
    assert.deepEqual(r5[0].params, ['crd']);
  });

  it('20/21 TIMELINE_UP/DOWN clamp to [0, 1000] and respect timelineDownResist', () => {
    const u = makeUnit({ uid: 'p1', pos: 850 });
    const evUp = BattleEffects.HANDLERS[20]({ targets: [u], value: 300 });
    assert.equal(u.pos, 1000);
    assert.equal(evUp[0].delta, 150);

    const evDown = BattleEffects.HANDLERS[21]({ targets: [u], value: 1200 });
    assert.equal(u.pos, 0);
    assert.equal(evDown[0].delta, -1000);

    const shielded = makeUnit({ uid: 'e1', pos: 500, timelineDownResist: true });
    const evRes = BattleEffects.HANDLERS[21]({ targets: [shielded], value: 200 });
    assert.equal(shielded.pos, 500);
    assert.equal(evRes[0].t, 'resist');
  });

  it('32/33 SP_UP/DOWN clamp to [0, maxSp]', () => {
    const u = makeUnit({ uid: 'p1', sp: 90 });
    const evUp = BattleEffects.HANDLERS[32]({ targets: [u], value: 30 });
    assert.equal(u.sp, 100);
    assert.equal(evUp[0].delta, 10);

    const evDown = BattleEffects.HANDLERS[33]({ targets: [u], value: 150 });
    assert.equal(u.sp, 0);
    assert.equal(evDown[0].delta, -100);
  });

  it('44 DAMAGE_HP_RATIO and 47 SELF_DAMAGE', () => {
    const src = makeUnit({ uid: 'p1', maxHp: 1000, hp: 600 });
    const dst = makeUnit({ uid: 'e1', side: 'E', maxHp: 1000, hp: 800 });

    const evRatio = BattleEffects.HANDLERS[44]({ src, targets: [dst], value: 25 });
    assert.equal(evRatio[0].amount, 200);
    assert.equal(dst.hp, 600);

    const evSelf = BattleEffects.HANDLERS[47]({ src, targets: [src], value: 50 });
    assert.equal(evSelf[0].amount, 500);
    assert.equal(src.hp, 100);
  });

  it('101..114 DAMAGE_UP/DOWN and 142/143 ATTR_UP/DOWN affect subsequent DAMAGE', () => {
    const src = makeUnit({ uid: 'p1', stats: { atk: 200 }, critRate: 0 });
    const dst = makeUnit({ uid: 'e1', side: 'E', maxHp: 5000, hp: 5000, stats: { def: 200 }, attr: [0, 0, 0, 0] });
    const cmd = { id: 500, attr: 1, rel: 2, variance: [100] };

    // Baseline damage: A=200, D=200 => 100
    BattleEffects.HANDLERS[101]({ src, targets: [src], value: 50, turns: 2 }); // damage_up all +50%
    BattleEffects.HANDLERS[107]({ src, targets: [src], value: 50, turns: 2 }); // damage_up fire +50%
    BattleEffects.HANDLERS[111]({ src: dst, targets: [dst], value: 20, turns: 2 }); // damage_down all -20%
    BattleEffects.HANDLERS[143]({ src, targets: [dst], value: 50, turns: 2, sub2: 1 }); // fire resist -50

    const ev = BattleEffects.HANDLERS[1]({ src, targets: [dst], cmd, value: 100, attr: 1, rng: makeRng([0.99, 0.5]) });
    // base=(180/1.1) * elem(1.5) * dmgUp(2.0) * dmgDown(0.8) = 432/1.1 = 392.727... => floor 392
    assert.equal(ev[0].amount, 392);

    // ATTR_UP +50 fire neutralizes -50
    BattleEffects.HANDLERS[142]({ src: dst, targets: [dst], value: 50, turns: 2, sub2: 1 });
    const ev2 = BattleEffects.HANDLERS[1]({ src, targets: [dst], cmd, value: 100, attr: 1, rng: makeRng([0.99, 0.5]) });
    // base=(180/1.1) * elem(1.0) * dmgUp(2.0) * dmgDown(0.8) = 288/1.1 = 261.818... => floor 261
    assert.equal(ev2[0].amount, 261);
  });

  it('132 CONTINUOUS_ATTACK runs len(rates)-1 follow-up hits', () => {
    const src = makeUnit({ uid: 'p1', stats: { atk: 200 }, critRate: 0 });
    const dst = makeUnit({ uid: 'e1', side: 'E', maxHp: 5000, hp: 5000, stats: { def: 200 } });
    const cmd = fixtures.sampleCommands['3000122']; // continuous: [100, 90, 80, 75]
    const ev = BattleEffects.HANDLERS[132]({ src, targets: [dst], cmd, value: 100, attr: 3, rng: makeRng([0.99, 0.5]) });
    assert.equal(ev.length, 3);
    // base=(180/1.1) * [0.9, 0.8, 0.75] => [147, 130, 122]
    assert.deepEqual(ev.map((e) => e.amount), [147, 130, 122]);
    assert.deepEqual(ev.map((e) => e.continuous), [1, 2, 3]);
  });
});

describe('battle_ai.js enemyTurn pipeline', () => {
  it('1. angry threshold fires once on first crossing and marks angryFired', () => {
    const sim = makeMockSim({
      commands: {
        9001: { id: 9001, types: [1], targets: [2] },
      },
      enemies: {
        10: {
          angry: { params: [75, 50], commands: [9001, 9001] },
          commands: [],
          rates: { fine: [100, 0, 0, 0, 0], medium: [100, 0, 0, 0, 0], desperate: [100, 0, 0, 0, 0] },
        },
      },
    });
    const enemy = makeUnit({ uid: 'e1', side: 'E', ref: 10, maxHp: 1000, hp: 600 });
    const player = makeUnit({ uid: 'p1', side: 'P', slot: 1 });
    const state = { units: [player, enemy], rng: [1, 2, 3, 4] };

    const a1 = BattleAi.enemyTurn(state, enemy, sim);
    assert.equal(a1.reason, 'angry');
    assert.equal(a1.commandId, 9001);
    assert.equal(enemy.angryFired[0], true);

    // Next turn at same HP (60%) skips already-fired 75% and does not fire 50%
    const a2 = BattleAi.enemyTurn(state, enemy, sim);
    assert.equal(a2.type, 'attack');
  });

  it('2. fixed_turn and regular_turn execute on scheduled turns', () => {
    const sim = makeMockSim({
      commands: {
        101: { id: 101, types: [1], targets: [1] },
        102: { id: 102, types: [1], targets: [2] },
      },
      enemies: {
        20: {
          commands: [[101, 1], [102, 2]],
          fixed_turn: { cmd: [1], turn: [2] },
          regular_turn: [2, 3],
          rates: { fine: [100, 0, 0, 0, 0], medium: [100, 0, 0, 0, 0], desperate: [100, 0, 0, 0, 0] },
        },
      },
    });
    const enemy = makeUnit({ uid: 'e1', side: 'E', ref: 20, turns: 1 }); // turn 2
    const state = { units: [makeUnit({ uid: 'p1', side: 'P' }), enemy], rng: [1, 2, 3, 4] };

    assert.equal(BattleAi.enemyTurn(state, enemy, sim).commandId, 101);
    enemy.turns = 2; // turn 3
    assert.equal(BattleAi.enemyTurn(state, enemy, sim).commandId, 102);
  });

  it('3. ai overrides respect priority, use_count, triggers, target selectors, and skip unhandled', () => {
    const sim = makeMockSim({
      commands: {
        200: { id: 200, types: [40], targets: [1] }, // UNHANDLED -> must be skipped
        201: { id: 201, types: [1], targets: [1] },
        202: { id: 202, types: [2], targets: [3] },
        203: { id: 203, types: [1], targets: [1] },
      },
      enemies: {
        30: {
          commands: [],
          ai: [
            { id: 1, priority: 1, cmd: 200, lv: 1, tt: 0, ts: 0, tp: 0, uses: 0, rate: 100, xs: 0, xp: 0 }, // unhandled
            { id: 2, priority: 2, cmd: 201, lv: 1, tt: 1, ts: 8, tp: 0, uses: 1, rate: 100, xs: 5, xp: 2 }, // COUNTER_ATTACK -> highest ATK
            { id: 3, priority: 3, cmd: 202, lv: 1, tt: 1, ts: 7, tp: 50, uses: 0, rate: 100, xs: 7, xp: 0 }, // HP_UNDER 50 -> MINE
            { id: 4, priority: 4, cmd: 203, lv: 1, tt: 3, ts: 1, tp: 0, uses: 0, rate: 100, xs: 12, xp: 0 }, // Enemy BUFF -> TIMELINE_FIRST
          ],
          rates: { fine: [100, 0, 0, 0, 0], medium: [100, 0, 0, 0, 0], desperate: [100, 0, 0, 0, 0] },
        },
      },
    });
    const p1 = makeUnit({ uid: 'p1', side: 'P', slot: 1, stats: { atk: 100 }, pos: 900, buffs: [{ param: 'atk', value: 20, turns: 2 }] });
    const p2 = makeUnit({ uid: 'p2', side: 'P', slot: 2, stats: { atk: 500 }, pos: 200 });
    const e1 = makeUnit({ uid: 'e1', side: 'E', ref: 30, maxHp: 1000, hp: 400, hitSinceTurn: true });
    const state = { units: [p1, p2, e1], rng: [1, 2, 3, 4] };

    // First: priority 2 COUNTER_ATTACK picks p2 (highest ATK), consumes use_count=1
    const a1 = BattleAi.enemyTurn(state, e1, sim);
    assert.equal(a1.commandId, 201);
    assert.equal(a1.target, 'p2');
    assert.equal(e1.aiUses['2'], 1);

    // Second: priority 2 exhausted, priority 3 HP_UNDER 50 picks MINE (e1)
    const a2 = BattleAi.enemyTurn(state, e1, sim);
    assert.equal(a2.commandId, 202);
    assert.equal(a2.target, 'e1');

    // Third: HP raised above 50 -> priority 4 ENEMY has BUFF -> TIMELINE_FIRST (p1)
    e1.hp = 900;
    const a3 = BattleAi.enemyTurn(state, e1, sim);
    assert.equal(a3.commandId, 203);
    assert.equal(a3.target, 'p1');
  });

  it('3b. ai triggers HP_OVER, DEBUFF, AILMENT, NUM_OVER, NUM_UNDER and target STATUS_LOW / TIMELINE_LAST', () => {
    const sim = makeMockSim({
      commands: {
        210: { id: 210, types: [1], targets: [1] },
      },
      enemies: {
        31: {
          commands: [],
          ai: [
            { id: 1, priority: 1, cmd: 210, lv: 1, tt: 3, ts: 3, tp: 1, uses: 1, rate: 100, xs: 6, xp: 1 }, // enemy poisoned -> lowest HP
            { id: 2, priority: 2, cmd: 210, lv: 1, tt: 3, ts: 2, tp: 0, uses: 1, rate: 100, xs: 13, xp: 0 }, // enemy debuffed -> TIMELINE_LAST
            { id: 3, priority: 3, cmd: 210, lv: 1, tt: 3, ts: 4, tp: 2, uses: 1, rate: 100, xs: 0, xp: 0 }, // enemy count >= 2
            { id: 4, priority: 4, cmd: 210, lv: 1, tt: 3, ts: 5, tp: 1, uses: 1, rate: 100, xs: 0, xp: 0 }, // enemy count <= 1
            { id: 5, priority: 5, cmd: 210, lv: 1, tt: 1, ts: 6, tp: 80, uses: 1, rate: 100, xs: 0, xp: 0 }, // self HP > 80%
          ],
          rates: { fine: [100, 0, 0, 0, 0], medium: [100, 0, 0, 0, 0], desperate: [100, 0, 0, 0, 0] },
        },
      },
    });
    const p1 = makeUnit({ uid: 'p1', side: 'P', slot: 1, maxHp: 1000, hp: 900, pos: 800, ailments: [{ kind: 'poison', turns: 2 }] });
    const p2 = makeUnit({ uid: 'p2', side: 'P', slot: 2, maxHp: 1000, hp: 200, pos: 100, buffs: [{ param: 'atk', value: -20, turns: 2 }] });
    const e1 = makeUnit({ uid: 'e1', side: 'E', ref: 31, maxHp: 1000, hp: 950 });
    const state = { units: [p1, p2, e1], rng: [7, 8, 9, 10] };

    // 1: AILMENT poison -> STATUS_LOW HP picks p2
    const a1 = BattleAi.enemyTurn(state, e1, sim);
    assert.equal(a1.aiRowId, 1);
    assert.equal(a1.target, 'p2');

    // 2: DEBUFF -> TIMELINE_LAST picks p2 (pos 100)
    const a2 = BattleAi.enemyTurn(state, e1, sim);
    assert.equal(a2.aiRowId, 2);
    assert.equal(a2.target, 'p2');

    // 3: NUM_OVER 2
    const a3 = BattleAi.enemyTurn(state, e1, sim);
    assert.equal(a3.aiRowId, 3);

    // Kill p2 -> only 1 enemy left -> 4: NUM_UNDER 1
    p2.alive = false;
    p2.hp = 0;
    const a4 = BattleAi.enemyTurn(state, e1, sim);
    assert.equal(a4.aiRowId, 4);
    assert.equal(a4.target, 'p1');

    // 5: HP_OVER 80%
    const a5 = BattleAi.enemyTurn(state, e1, sim);
    assert.equal(a5.aiRowId, 5);
  });

  it('4 & 5. weighted bands drop zero/non-executable slots and fall back to normal attack', () => {
    const sim = makeMockSim({
      commands: {
        301: { id: 301, types: [1], targets: [1] },
        302: { id: 302, types: [40], targets: [1] }, // unhandled
      },
      enemies: {
        40: {
          commands: [[301, 1], [302, 1], [0, 1], [0, 1]],
          rates: {
            fine: [0, 100, 0, 0, 0],      // only slot 1
            medium: [0, 0, 100, 0, 0],    // only unhandled slot 2 -> fallback attack
            desperate: [100, 0, 0, 0, 0], // normal attack
          },
        },
      },
    });
    const p1 = makeUnit({ uid: 'p1', side: 'P' });
    const e1 = makeUnit({ uid: 'e1', side: 'E', ref: 40, maxHp: 100, hp: 90 });
    const state = { units: [p1, e1], rng: [11, 22, 33, 44] };

    assert.equal(BattleAi.enemyTurn(state, e1, sim).commandId, 301);
    e1.hp = 50; // medium -> unhandled dropped -> fallback attack
    assert.equal(BattleAi.enemyTurn(state, e1, sim).type, 'attack');
    e1.hp = 20; // desperate -> attack
    assert.equal(BattleAi.enemyTurn(state, e1, sim).type, 'attack');
  });
});

describe('battle_ai.js autoAction policy', () => {
  it('heals lowest-HP% alive ally under 40% without mutating RNG', () => {
    const sim = makeMockSim({
      commands: {
        501: { id: 501, types: [2], targets: [3], sp: [10, 10, 10, 10], v_min: [100], rel: 5 },
        502: { id: 502, types: [1], targets: [1], sp: [10, 10, 10, 10], v_min: [200], rel: 2 },
      },
    });
    const p1 = makeUnit({ uid: 'p1', side: 'P', sp: 50, maxHp: 1000, hp: 900, commands: [{ id: 501, lv: 1 }, { id: 502, lv: 1 }] });
    const p2 = makeUnit({ uid: 'p2', side: 'P', sp: 0, maxHp: 1000, hp: 300 }); // 30% HP
    const e1 = makeUnit({ uid: 'e1', side: 'E', maxHp: 1000, hp: 1000 });
    const state = { units: [p1, p2, e1], rng: [123, 456, 789, 1011] };
    const rngBefore = [...state.rng];

    const act = BattleAi.autoAction(state, p1, sim);
    assert.deepEqual(act, { type: 'skill', actor: 'p1', commandId: 501, commandLv: 1, target: 'p2' });
    assert.deepEqual(state.rng, rngBefore, 'autoAction MUST never mutate state.rng');
  });

  it('picks highest expected damage affordable skill and skips Forgotten/unaffordable/unhandled', () => {
    const sim = makeMockSim({
      commands: {
        601: { id: 601, types: [1], targets: [1], sp: [10, 10, 10, 10], v_min: [150], attr: 0, rel: 2 },
        602: { id: 602, types: [1], targets: [1], sp: [20, 20, 20, 20], v_min: [120], attr: 1, rel: 2 }, // hits fire weakness -200 => x3
        603: { id: 603, types: [1], targets: [1], sp: [99, 99, 99, 99], v_min: [999], attr: 0, rel: 2 }, // unaffordable
        604: { id: 604, types: [40], targets: [1], sp: [0, 0, 0, 0], v_min: [999] }, // unhandled
      },
    });
    const p1 = makeUnit({
      uid: 'p1', side: 'P', sp: 30, stats: { atk: 200 },
      commands: [{ id: 601, lv: 1 }, { id: 602, lv: 1 }, { id: 603, lv: 1 }, { id: 604, lv: 1 }],
    });
    const e1 = makeUnit({ uid: 'e1', side: 'E', slot: 1, maxHp: 1000, hp: 1000, attr: [0, 0, 0, 0] });
    const e2 = makeUnit({ uid: 'e2', side: 'E', slot: 2, maxHp: 1000, hp: 800, attr: [-200, 0, 0, 0] });
    const state = { units: [p1, e1, e2], rng: [42, 43, 44, 45] };
    const rngBefore = [...state.rng];

    const act = BattleAi.autoAction(state, p1, sim);
    assert.equal(act.type, 'skill');
    assert.equal(act.commandId, 602);
    assert.equal(act.target, 'e2');
    assert.deepEqual(state.rng, rngBefore);

    // Forgotten -> must fall back to normal attack on lowest HP enemy (e2)
    p1.ailments = [{ kind: 'forget', turns: 2 }];
    const actForget = BattleAi.autoAction(state, p1, sim);
    assert.deepEqual(actForget, { type: 'attack', actor: 'p1', target: 'e2' });
    assert.deepEqual(state.rng, rngBefore);
  });

  it('picks tower attack on lowest-HP enemy when carrying without mutating RNG', () => {
    const sim = makeMockSim({
      commands: {
        701: { id: 701, types: [2], targets: [3], sp: [0, 0, 0, 0], v_min: [100], rel: 5 },
        702: { id: 702, types: [1], targets: [1], sp: [0, 0, 0, 0], v_min: [200], rel: 2 },
      },
    });
    const p1 = makeUnit({ uid: 'p1', side: 'P', sp: 50, carrying: ['p2'], commands: [{ id: 701, lv: 1 }, { id: 702, lv: 1 }] });
    const p2 = makeUnit({ uid: 'p2', side: 'P', maxHp: 1000, hp: 100 }); // < 40% HP
    const e1 = makeUnit({ uid: 'e1', side: 'E', slot: 1, maxHp: 1000, hp: 900 });
    const e2 = makeUnit({ uid: 'e2', side: 'E', slot: 2, maxHp: 1000, hp: 250 });
    const state = { units: [p1, p2, e1, e2], rng: [9, 8, 7, 6] };
    const rngBefore = [...state.rng];

    const act = BattleAi.autoAction(state, p1, sim);
    assert.deepEqual(act, { type: 'tower', actor: 'p1', target: 'e2' });
    assert.deepEqual(state.rng, rngBefore, 'tower autoAction MUST never mutate state.rng');
  });

  it('delegates to sim.baseDamage and passes percent power without double scaling', () => {
    const calls = [];
    const sim = makeMockSim({
      commands: {
        801: { id: 801, types: [1], targets: [1], sp: [10, 10, 10, 10], v_min: [120], attr: 0, rel: 2 },
        802: { id: 802, types: [1], targets: [1], sp: [10, 10, 10, 10], v_min: [160], attr: 0, rel: 2 },
      },
    });
    sim.rules.damageModel = 'jp_wiki_expr';
    sim.baseDamage = (A, D, power, model) => {
      calls.push({ A, D, power, model });
      return power === 160 ? 500 : 100;
    };
    const p1 = makeUnit({ uid: 'p1', side: 'P', sp: 50, stats: { atk: 200 }, commands: [{ id: 801, lv: 1 }, { id: 802, lv: 1 }] });
    const e1 = makeUnit({ uid: 'e1', side: 'E', slot: 1, stats: { def: 100 }, maxHp: 1000, hp: 1000 });
    const state = { units: [p1, e1], rng: [1, 2, 3, 4] };

    const act = BattleAi.autoAction(state, p1, sim);
    assert.equal(act.type, 'skill');
    assert.equal(act.commandId, 802);
    assert.deepEqual(calls, [
      { A: 200, D: 100, power: 120, model: 'jp_wiki_expr' },
      { A: 200, D: 100, power: 160, model: 'jp_wiki_expr' },
    ]);
  });
});

it('SELF_DAMAGE always hits the caster once and HEAL_OVER absorbs damage first', () => {
  const src = makeUnit({uid:'p1'}), enemy = makeUnit({uid:'e1', side:'E'});
  BattleEffects.HANDLERS[123]({src, targets:[src], value:100, noVariance:true});
  assert.equal(src.hpOver, 120);
  const events = BattleEffects.HANDLERS[47]({src, targets:[enemy, src], value:20, cmd:{targets:[1]}});
  assert.equal(events.length, 1);
  assert.equal(events[0].dst, 'p1');
  assert.equal(src.hpOver, 0);
  assert.equal(src.hp, 920);
  assert.equal(enemy.hp, 1000);
});

it('standalone timeline reduction scales with partial resistance', () => {
  const dst = makeUnit({timelineDownResist:true, buffs:[{param:'timelineResist',value:25}]});
  BattleEffects.HANDLERS[21]({targets:[dst], value:200});
  assert.equal(dst.pos, 350);
});

it('Auto uses discounted usable options and follows primary targeting for mixed skills', () => {
  const actor = makeUnit({uid:'p1', sp:1, commands:[10,11]});
  const ally = makeUnit({uid:'p2', hp:100}), enemy = makeUnit({uid:'e1', side:'E'});
  const state = {units:[actor, ally, enemy]};
  const sim = makeMockSim({commands:{
    10:{types:[1], v_min:[999], targets:[1]},
    11:{types:[1,2], v_min:[100,100], targets:[1,3], sp:[90,90,90,90]},
  }});
  const option = {type:'skill',commandId:11,usable:true,sp:1};
  sim.pending = () => ({options:[{type:'skill',commandId:10,usable:false},option]});
  for (const targetKind of [1,2,'enemy_one','enemy_all',3,4,'party_one','party_all','self',5]) {
    option.targetKind = targetKind;
    const self = [5,'self'].includes(targetKind);
    actor.hp = self ? 50 : 1000;
    const action = BattleAi.autoAction(state,actor,sim);
    assert.equal(action.commandId,11);
    assert.equal(action.target,self ? 'p1' : [3,4,'party_one','party_all'].includes(targetKind) ? 'p2' : 'e1');
  }
  option.usable = false;
  assert.equal(BattleAi.autoAction(state,actor,sim).type,'attack');
});

it('fixed and regular turn references preserve null and zero enemy slots', () => {
  const actor = makeUnit({uid:'e1',side:'E',enemyDef:{
    commands:[null,[10,3],[0,0],[11,7]], fixed_turn:{cmd:[1,2],turn:[1,1]}, regular_turn:[4,2],
  }});
  const state = {units:[actor,makeUnit()]};
  const sim = makeMockSim({commands:{10:{types:[1]},11:{types:[1]}}});
  for (const [turns,id,lv] of [[0,10,3],[1,11,7]]) {
    actor.turns = turns;
    const action = BattleAi.enemyTurn(state,actor,sim);
    assert.deepEqual([action.commandId,action.commandLv],[id,lv]);
  }
});

it('BattleEffects clamps over-cap damage, attr resist, ailment resist, checks immune buff, and matches selfDamageCanKo default', () => {
  const src = makeUnit({ uid: 'p1', stats: { atk: 200 }, critRate: 0, buffs: [{ param: 'damage_up', kind: 'all', value: 600 }] });
  const dst = makeUnit({ uid: 'e1', side: 'E', maxHp: 5000, hp: 5000, stats: { def: 200 }, attr: [0, 0, 0, 0], buffs: [{ param: 'attr_1', value: -200 }] });
  const cmd = { id: 901, attr: 1, rel: 2, variance: [100] };
  // damage_up capped at +500% (x6), attr_1 bonus capped at -80% (elem x1.8), A=D=200 => base=180/1.1
  const ev = BattleEffects.HANDLERS[1]({ src, targets: [dst], cmd, value: 100, attr: 1, noCrit: true, noVariance: true });
  assert.equal(ev[0].amount, Math.floor((180 / 1.1) * 6 * 1.8));

  // Negative damage_up capped at -80% (x0.2), NOT 0
  const negSrc = makeUnit({ uid: 'p2', stats: { atk: 200 }, critRate: 0, buffs: [{ param: 'damage_up', kind: 'all', value: -100 }] });
  dst.hp = 5000;
  dst.buffs = [];
  const evNeg = BattleEffects.HANDLERS[1]({ src: negSrc, targets: [dst], cmd: { id: 902, attr: 0, rel: 2, variance: [100] }, value: 100, attr: 0, noCrit: true, noVariance: true });
  assert.equal(evNeg[0].amount, Math.floor((180 / 1.1) * 0.2));

  // Over-cap resist_poison buff (-200 clamped to -80 -> base 100 + (-80) = 20% resist, so roll 0.5 succeeds under 0.8)
  const poisDst = makeUnit({ uid: 'e2', side: 'E', resist: [100, 0, 0, 0], buffs: [{ param: 'resist_poison', value: -200 }] });
  const evPois = BattleEffects.HANDLERS[4]({ src, targets: [poisDst], value: 100, turns: 2, rng: makeRng([0.5]) });
  assert.equal(evPois[0].t, 'ailment');

  // immune buff blocks ailments just like sim
  const immDst = makeUnit({ uid: 'e3', side: 'E', resist: [0, 0, 0, 0], buffs: [{ param: 'immune', value: 1 }] });
  const evImm = BattleEffects.HANDLERS[4]({ src, targets: [immDst], value: 100, turns: 2, rng: makeRng([0.0]) });
  assert.deepEqual(evImm, [{ t: 'resist', dst: 'e3', kind: 'poison', reason: 'immune' }]);

  // baseDamage defaults omitted power to 100 identically in BattleEffects and BattleAi
  assert.equal(BattleEffects.baseDamage(200, 100), BattleEffects.baseDamage(200, 100, 100));
  assert.equal(BattleAi.baseDamage(200, 100), BattleAi.baseDamage(200, 100, 100));

  // SELF_DAMAGE defaults selfDamageCanKo: true, respects explicit false
  const caster = makeUnit({ uid: 'p3', maxHp: 100, hp: 50 });
  const evKo = BattleEffects.HANDLERS[47]({ src: caster, targets: [caster], value: 60 });
  assert.equal(caster.hp, 0);
  assert.equal(caster.alive, false);
  assert.equal(evKo.some((e) => e.t === 'ko'), true);

  const casterSafe = makeUnit({ uid: 'p4', maxHp: 100, hp: 50 });
  BattleEffects.HANDLERS[47]({ src: casterSafe, targets: [casterSafe], value: 60, rules: { selfDamageCanKo: false } });
  assert.equal(casterSafe.hp, 1);
  assert.equal(casterSafe.alive, true);
});

it('BattleAi clamps modifiers, enforces command.category, uses guardFactor, reads maxHp, and excludes carried units', () => {
  // 1. Over-capped damage_down (-100% -> -80%), command.category mismatch, custom guardFactor, and attr_N clamp
  const sim = makeMockSim({
    rules: { guardFactor: 0.25 },
    commands: {
      910: { id: 910, category: 1, types: [1], targets: [1], sp: [0, 0, 0, 0], v_min: [100], attr: 1, rel: 2 },
      911: { id: 911, category: 2, types: [1], targets: [1], sp: [0, 0, 0, 0], v_min: [100], attr: 0, rel: 2 },
    },
  });
  const actor = makeUnit({
    uid: 'p1', side: 'P', sp: 50, stats: { atk: 200 },
    buffs: [{ param: 'damage_up', kind: 'command', category: 2, value: 300 }],
    commands: [{ id: 910, lv: 1 }, { id: 911, lv: 1 }],
  });
  const e1 = makeUnit({
    uid: 'e1', side: 'E', slot: 1, stats: { def: 200 }, maxHp: 5000, hp: 5000,
    attr: [0, 0, 0, 0], guard: true,
    buffs: [{ param: 'damage_down', kind: 'all', value: -100 }, { param: 'attr_1', value: -200 }],
  });
  // Category-2 command gets +300% vs mismatched category-1 command (only attr_1 -80% => x1.8).
  const actCat = BattleAi.autoAction({ units: [actor, e1] }, actor, sim);
  assert.equal(actCat.commandId, 911);

  // Negative damage_up (-100% clamped to -80% -> x0.2, not 0) still picks damaging skill 912 over attack fallback.
  const simNeg = makeMockSim({
    commands: {
      912: { id: 912, category: 1, types: [1], targets: [1], sp: [0, 0, 0, 0], v_min: [150], attr: 0, rel: 2 },
    },
  });
  const actorD = makeUnit({ uid: 'p1', side: 'P', sp: 50, stats: { atk: 200 }, buffs: [{ param: 'damage_up', kind: 'all', value: -100 }], commands: [{ id: 912, lv: 1 }] });
  const eNeg = makeUnit({ uid: 'e1', side: 'E', slot: 1, stats: { def: 200 }, maxHp: 5000, hp: 5000 });
  const actNeg = BattleAi.autoAction({ units: [actorD, eNeg] }, actorD, simNeg);
  assert.equal(actNeg.type, 'skill');
  assert.equal(actNeg.commandId, 912);

  // Custom rules.guardFactor: 1.0 picks scaled skill 912 (~245 > 50); 0.1 switches to HP-ratio skill 917 (~24.5 < 50).
  const guardCmds = {
    912: { id: 912, category: 1, types: [1], targets: [1], sp: [0, 0, 0, 0], v_min: [150], attr: 0, rel: 2 },
    917: { id: 917, category: 1, types: [44], targets: [1], sp: [0, 0, 0, 0], v_min: [10], attr: 0, rel: 2 },
  };
  const actorG = makeUnit({ uid: 'p1', side: 'P', sp: 50, stats: { atk: 200 }, commands: [{ id: 912, lv: 1 }, { id: 917, lv: 1 }] });
  const eG = makeUnit({ uid: 'e1', side: 'E', slot: 1, stats: { def: 200 }, maxHp: 500, hp: 500, guard: true });
  assert.equal(BattleAi.autoAction({ units: [actorG, eG] }, actorG, makeMockSim({ rules: { guardFactor: 1.0 }, commands: guardCmds })).commandId, 912);
  assert.equal(BattleAi.autoAction({ units: [actorG, eG] }, actorG, makeMockSim({ rules: { guardFactor: 0.1 }, commands: guardCmds })).commandId, 917);

  // 2. rel: 1 uses maxHp instead of current hp
  const simHp = makeMockSim({
    commands: {
      913: { id: 913, types: [1], targets: [1], sp: [0, 0, 0, 0], v_min: [100], attr: 0, rel: 1 },
      914: { id: 914, types: [1], targets: [1], sp: [0, 0, 0, 0], v_min: [100], attr: 0, rel: 2 },
    },
  });
  const bruiser = makeUnit({ uid: 'p1', side: 'P', sp: 50, maxHp: 1000, hp: 50, stats: { atk: 200 }, commands: [{ id: 913, lv: 1 }, { id: 914, lv: 1 }] });
  const dummy = makeUnit({ uid: 'e1', side: 'E', slot: 1, stats: { def: 200 }, maxHp: 5000, hp: 5000 });
  assert.equal(BattleAi.autoAction({ units: [bruiser, dummy] }, bruiser, simHp).commandId, 913);

  // 3. Carried units excluded from enemyTurn targets/STATUS_LOW and autoAction heal selection
  const enemy = makeUnit({
    uid: 'e1', side: 'E', slot: 1,
    enemyDef: {
      commands: [],
      ai: [{ id: 1, priority: 1, tt: 3, ts: 0, cmd: 915, lv: 1, xs: 6, xp: 1 }],
      rates: { fine: [100, 0, 0, 0, 0], medium: [100, 0, 0, 0, 0], desperate: [100, 0, 0, 0, 0] },
    },
  });
  const simCarried = makeMockSim({
    commands: {
      915: { id: 915, types: [1], targets: [1], sp: [0, 0, 0, 0], v_min: [100], rel: 2 },
      916: { id: 916, types: [2], targets: [3], sp: [0, 0, 0, 0], v_min: [100], rel: 5 },
    },
  });
  const pBase = makeUnit({ uid: 'p1', side: 'P', slot: 1, maxHp: 1000, hp: 900, carrying: ['p2'], commands: [{ id: 916, lv: 1 }] });
  const pCarried = makeUnit({ uid: 'p2', side: 'P', slot: 2, maxHp: 1000, hp: 10, carried: true, carriedBy: 'p1' });
  const pOther = makeUnit({ uid: 'p3', side: 'P', slot: 3, maxHp: 1000, hp: 500, commands: [{ id: 916, lv: 1 }] });
  const enemyAct = BattleAi.enemyTurn({ units: [pBase, pCarried, pOther, enemy], rng: [1, 2, 3, 4] }, enemy, simCarried);
  assert.equal(enemyAct.target, 'p3');
  const autoHealAct = BattleAi.autoAction({ units: [pBase, pCarried, pOther, enemy] }, pOther, simCarried);
  assert.notEqual(autoHealAct.target, 'p2');
});
