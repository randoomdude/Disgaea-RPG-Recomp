import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import BattleSim from '../../client/battle_sim.js';
import BattleEffects from '../../client/battle_effects.js';
import BattleAi from '../../client/battle_ai.js';

const source = readFileSync(new URL('../../client/battle_sim.js', import.meta.url), 'utf8');
const fixture = JSON.parse(readFileSync(new URL('./fixtures/sim_fixtures.json', import.meta.url)));
const payload = () => ({...structuredClone(fixture),rules_version:'p3.5'});
const create = (p = payload(), rules = {}) => BattleSim.create(p, {rules});
const attack = (actor = 'p1',target = 'e1-1') => ({actor,type:'attack',target});
const guard = (actor = 'p1') => ({actor,type:'guard'});
const lift = (target = 'p2',actor = 'p1') => ({actor,type:'lift',target});
const unlift = (actor = 'p1') => ({actor,type:'unlift'});
const tower = (actor = 'p1',target = 'e1-1') => ({actor,type:'tower',target});
const threePlayers = () => {
  const p = payload();
  p.party.push({...structuredClone(p.party[1]),uid:'p3',t_character_id:9,atk:80});
  return p;
};
const skill = (commandId = 3300091,target) => ({actor:'p1',type:'skill',commandId,target});
const command = (p,types,values,targets,extra = {}) => {
  p.commands[3] = {types, v_min:values, targets, sp:[0], ...extra};
  p.party[0].commands.push({id:3,lv:1});
  return p;
};
const passive = (timing, effect, value, target = 9, extra = {}) =>
  ({timing,effect,value,target,ts:0,effect_params:[2],turns:[0],...extra});

test('pure UMD browser export and canonical UTF-8 FNV-1a', () => {
  assert.doesNotMatch(source,/https?:\/\/|\b(?:document|window|fetch|Date)\b|Math\.random/);
  const sandbox = {self:{},TextEncoder};
  vm.runInNewContext(source,sandbox);
  const browser = sandbox.self.BattleSim;
  assert.equal(browser.hash(browser.create(payload()).state),BattleSim.hash(create().state));
  assert.equal(BattleSim.hash({}), '5465b825');
  assert.equal(BattleSim.hash({a:2,b:['火',1]}),BattleSim.hash({b:['火',1],a:2}));
  assert.notEqual(BattleSim.hash([1,2]), BattleSim.hash([2,1]));
});

test('p3.5 defaults and opt-in Guard', () => {
  const sim = create();
  assert.deepEqual(BattleSim.DEFAULT_RULES,{
    rulesVersion:'p3.5',damageModel:'jp_hatena_rational',gaugeMode:'disgaea_rpg',waveResetPlayerGauge:true,
    buffCap:500,debuffCap:80,initSp:20,maxSp:100,turnStartSp:10,enemyUsesSp:false,wmBonusPerLv:2,
    enableGuard:false,enableTower:true,maxLiftsPerTurn:10,enableTeamAttack:true,teamSpPerMember:1,
    maxActions:999,varianceMin:0.95,varianceRange:0.10,poisonPct:25,poisonCanKo:false,guardFactor:0.5,
    guardSp:10,guardPos:300,teamBonusPct:10,partnerGaugeCost:300,selfDamageCanKo:true
  });
  assert.equal(sim.state.v,'p3.5');
  assert.deepEqual(sim.pending().options.map(o => o.type),['attack','skill','skill','team','lift','retreat']);
  assert.throws(() => sim.act(guard()),BattleSim.InvalidAction);
  const enabled = create(payload(),{enableGuard:true});
  assert.ok(enabled.pending().options.some(o => o.type === 'guard' && o.usable));
  enabled.act(guard());
  assert.equal(enabled.unit('p1').guard,true);
});

test('base damage at observed ATK/DEF pairs, power scaling and zero-hit floor', () => {
  const sim = create(), [src,,dst] = sim.state.units;
  assert.equal(sim.baseDamage,BattleSim.baseDamage);
  const models = ['jp_hatena_rational','jp_wiki_expr','legacy_p3_1'];
  for (const [a,d,...expected] of [
    [24,30,16.192,14.85,576/54],
    [102,30,215.9136,207.9,10404/132],
    [31,752,0,0,961/783],
    [0,30,0,0,0]
  ]) {
    src.stats.atk = a;
    dst.stats.def = d;
    assert.ok(Math.abs(sim.baseDamage(a,d) - expected[0]) < 1e-9);
    models.forEach((damageModel,i) => {
      assert.ok(Math.abs(BattleSim.baseDamage(a,d,100,damageModel) - expected[i]) < 1e-9);
      assert.equal(sim.calcDamage(src,dst,{expected:true,damageModel}).total,Math.floor(expected[i]));
      assert.equal(sim.baseDamage(a,d,0,damageModel),0);
    });
  }
  assert.equal(sim.baseDamage(100,100,200,'jp_wiki_expr'),100);
  src.stats.atk = 31;
  dst.stats.def = 752;
  const zero = sim.calcDamage(src,dst,{variance:[1,0,2],random:() => 0});
  assert.deepEqual([zero.hits,zero.total],[[0,0,0],0]);
});

test('buff and debuff caps apply to the sum of active modifiers', () => {
  const sim = create(), u = sim.unit('p1');
  for (const value of [300,250]) sim.addBuff(u,2,value,2);
  for (const value of [-40,-50]) sim.addBuff(u,3,value,2);
  assert.equal(sim.buffSum(u,2),500);
  assert.equal(sim.getStat(u,2),600);
  assert.equal(sim.buffSum(u,3),-80);
  assert.ok(Math.abs(sim.getStat(u,3) - 16) < 1e-9);
});

test('poison deals 25% max HP, stops at one, and optionally kills', () => {
  for (const [hp,lethal,amount,remaining] of [
    [500,false,125,375],[60,false,59,1],[1,false,0,1],[60,true,125,0]
  ]) {
    const sim = create(payload(),lethal ? {poisonCanKo:true} : {});
    const u = sim.unit('p2');
    u.hp = hp;
    sim.applyAilment(u,'poison',100,2);
    const events = sim.act(attack());
    assert.deepEqual(events.filter(e => e.poison).map(e => e.amount),amount ? [amount] : []);
    assert.deepEqual([u.hp,u.alive],[remaining,!lethal]);
    assert.equal(events.some(e => e.t === 'ko' && e.uid === 'p2'),lethal);
  }
});

test('initial gauge clamps SPD, respects timeline overrides and ticks at (SPD + 50) / 8', () => {
  const p = threePlayers();
  p.party[0].first_strike = true;
  p.party[1].spd = 30;
  p.party[2].spd = 100;
  p.enemies[101].spd = 20;
  p.enemies[102] = {...p.enemies[101],timeline_position:123.4567899};
  p.waves[0].enemies.push({slot:2,m_enemy_id:102});
  assert.deepEqual(create(p).state.units.map(u => u.pos),[1000,50,950,0,123.45679]);
  p.party.pop();
  p.party[0].first_strike = false;
  p.waves[0].enemies.pop();
  // SPD 60 starts at 500 and needs 500 / 13.75 ticks to reach the command prompt.
  assert.deepEqual(create(p).state.units.map(u => u.pos),[1000,413.636364,318.181818]);
});

test('evilities 17..20 rank allies and enemies by time to act with the selected gauge mode', () => {
  const p = payload();
  Object.assign(p.party[0],{first_strike:true,spd:50,evilities:[17,18,19,20]});
  p.party[1].spd = 10;
  Object.assign(p.enemies[101],{timeline_position:0,spd:50});
  p.enemies[102] = {...p.enemies[101],timeline_position:600,spd:10};
  p.waves[0].enemies.push({slot:2,m_enemy_id:102});
  for (const id of p.party[0].evilities) p.evilities[id] = passive(3,6,1,id);
  for (const [gaugeMode,order] of [
    ['disgaea_rpg',['p2','p1','e1-2','e1-1']],
    ['legacy_p3_1',['p1','p2','e1-1','e1-2']]
  ]) {
    const sim = create(p,{gaugeMode});
    sim.unit('p2').pos = 600;
    const events = sim.act(attack());
    assert.deepEqual(events.filter(e => e.t === 'sp' && e.delta === 1).map(e => e.uid),order);
  }
});

test('weapon mastery scales only gear for all six stats and supplies the passive base', () => {
  const p = payload();
  const gear = {hp:100,atk:30,def:25,inte:20,res:15,spd:10};
  Object.assign(p.party[0],{wm_lv:10,weapon_stats:gear});
  Object.assign(p.party[1],{wm_lv:10,weapon_type:0,weapon_stats:gear});
  Object.assign(p.enemies[101],{wm_lv:10,weapon_type:1,weapon_stats:gear});
  const stats = u => [u.hp,u.maxHp,u.stats.atk,u.stats.def,u.stats.inte,u.stats.res,u.stats.spd];
  const sim = create(p);
  assert.deepEqual(stats(sim.unit('p1')),[820,820,106,85,74,63,62]);
  assert.deepEqual(stats(sim.unit('p2')),[500,500,120,60,100,50,60]);
  assert.deepEqual(stats(sim.unit('e1-1')),[700,700,100,100,85,50,60]);
  p.party[0].evilities = [1];
  p.evilities[1] = passive(1,1,50,9,{effect_params:[1,2]});
  assert.deepEqual(stats(create(p).unit('p1')),[1230,1230,159,85,74,63,62]);
  p.party[0].evilities = [];
  p.party[0].weapon_stats = {};
  assert.deepEqual(stats(create(p).unit('p1')),[800,800,100,80,70,60,60]);
  delete p.party[0].weapon_stats;
  assert.deepEqual(stats(create(p).unit('p1')),[800,800,120,80,84,60,60]);
});

test('Team Attack grants the party-size bonus to each participant even on an early KO', () => {
  for (const partners of [['p2'],['p2','p3']]) {
    const p = threePlayers();
    p.enemies[101].hp = 1;
    const sim = create(p);
    sim.act({...attack(),type:'team',partners});
    assert.deepEqual(sim.state.units.slice(0,3).map(u => u.sp),partners.length === 1 ? [32,22,20] : [33,23,23]);
  }
});

test('100 seeded scripts replay deterministically, including repeated calls to Auto', () => {
  const p = payload(), initial = structuredClone(p);
  const rules = {enableGuard:true};
  for (let seed = 0; seed < 100; seed++) {
    const sim = BattleSim.create(p,{seed,rules}), actions = [];
    const rng = [seed+1,seed+2,seed+3,seed+4];
    while (!sim.state.result) {
      const {actor,options} = sim.pending();
      const choice = BattleSim.roll(rng);
      const action = choice < 0.2 ? guard(actor) :
        choice < 0.55 && options.some(o => o.commandId === 3300091 && o.usable) ? skill() : sim.autoAction();
      actions.push(action);
      sim.act(action);
    }
    const replay = BattleSim.replay(p,seed,actions,{rules});
    assert.equal(BattleSim.hash(sim.state),BattleSim.hash(replay.state),'seed ' + seed);
    assert.deepEqual(sim.state,JSON.parse(JSON.stringify(sim.state)));
  }
  assert.deepEqual(p,initial);
});

test('xoshiro128** vector, zero seed and mid-battle resume from serialized actions', () => {
  const rng = [1,2,3,4];
  assert.equal(BattleSim.roll(rng),11520 / 4294967296);
  assert.deepEqual(rng,[7,0,1026,12288]);
  const rules = {enableGuard:true};
  const p = payload(), sim = BattleSim.create(p,{seed:0,rules});
  assert.ok(sim.state.rng.some(Boolean));
  const actions = [skill(),attack('p2'),guard()];
  actions.forEach(a => sim.act(a));
  const replay = BattleSim.replay(p,0,JSON.parse(JSON.stringify(actions)),{rules});
  assert.equal(sim.pending().kind,'input');
  assert.equal(BattleSim.hash(replay.state),BattleSim.hash(sim.state));
  assert.deepEqual(sim.advance(),[]);
  assert.throws(() => sim.endParams(),BattleSim.InvalidAction);
});

test('R-C1 anchors, level clamps, piecewise rounding, current power rank and duration', () => {
  const cmd = payload().commands[3300091];
  for (const [lv,sp,power] of [[0,25,60],[1,25,60],[30,20,90],[35,20,91],[40,19,91],[50,18,92],[99,18,92]]) {
    const result = BattleSim.interpCommand(cmd,lv);
    assert.deepEqual([result.sp,result.power,result.values[0]],[sp,power,power]);
  }
  assert.equal(BattleSim.interpCommand({...cmd,sub_min:[1],sub_max:[5]},50).turns[0],5);
  assert.equal(create().pending().options[1].rank,3);
});

test('R-T1..7 ties, six-decimal rounding, clamping and pure preview', () => {
  const sim = create(), enemy = sim.unit('e1-1');
  const before = structuredClone(sim.state);
  assert.deepEqual(sim.orderPreview(),['p1','p2','e1-1','p1','p2','e1-1','p1','p2']);
  assert.deepEqual(sim.state,before);
  enemy.prio = 2;
  assert.deepEqual(sim.orderPreview(3),['e1-1','p1','p2']);
  sim.shiftGauge(enemy,-2000);
  assert.equal(enemy.pos,0);
  sim.shiftGauge(enemy,0.1234567);
  assert.equal(enemy.pos,0.123457);
  sim.shiftGauge(enemy,1500);
  assert.equal(enemy.pos,1000);
  sim.unit('p2').carriedBy = 'p1';
  assert.deepEqual(sim.orderPreview(3),['e1-1','p1','e1-1']);
});

test('R-T5 initial positions and first strike, enemy turns included on creation', () => {
  const p = payload();
  p.enemies[101].spd = 20;
  p.enemies[101].timeline_position = 1000;
  p.party[1].spd = 30;
  const sim = create(p,{gaugeMode:'legacy_p3_1'});
  assert.deepEqual(sim.state.log.filter(e => e.t === 'turn_start').map(e => e.actor),['e1-1','p1']);
  assert.equal(sim.unit('p2').pos,500);
  assert.equal(sim.unit('e1-1').pos,166.666667);
  p.party[1].is_first_strike = true;
  assert.equal(create(p).pending().actor,'p2');
});

test('R-D1 fixed rolls, crit, elemental weakness/immunity, weights and guard', () => {
  const sim = create(payload(),{damageModel:'legacy_p3_1'}), [src,,dst] = sim.state.units;
  const opts = {attr:1, power:200, variance:[1,0,2], random:() => 0.5};
  assert.deepEqual(sim.calcDamage(src,dst,opts),{hits:[100,0,200],total:300,crit:false,weak:true,attr:1});
  dst.guard = true;
  const rolls = [0,0.5];
  assert.deepEqual(sim.calcDamage(src,dst,{...opts,random:() => rolls.shift()}).hits,[70,0,140]);
  assert.deepEqual(sim.calcDamage(src,dst,{...opts,attr:2}).hits,[0,0,0]);
  assert.deepEqual(sim.calcDamage(src,dst,{...opts,power:0.01}).hits,[1,0,1]);
  assert.equal(sim.calcDamage(src,dst,{expected:true,rel:11}).total,33);
  src.stats.atk = 0;
  assert.equal(sim.calcDamage(src,dst,opts).total,0);
});

test('R-D2..4 heal, continuous attacks, ratio damage and unknown sub-effect logging', () => {
  const p = command(payload(),[1,132,999,44],[100,220,1,50],[1,1,5,1],{continuous:[100,80,50]});
  const sim = create(p,{damageModel:'legacy_p3_1',varianceMin:1,varianceRange:0});
  sim.unit('p1').critRate = 0;
  const events = sim.act(skill(3,'e1-1'));
  assert.deepEqual(events.filter(e => e.t === 'damage').map(e => e.amount),[50,40,25,292]);
  assert.ok(sim.state.log.some(e => e.t === 'effect_skipped' && e.type === 999));
  const other = create();
  other.unit('p2').hp -= 20;
  assert.equal(other.act(skill(2,'p2')).find(e => e.t === 'heal').amount,20);
  assert.equal(other.unit('p2').hp,500);
});

test('R-B1..5 stat caps, resets, owner ticks and filtered damage modifiers', () => {
  const sim = create(command(payload(),[22,49,107,143],[0,0,50,25],[5,5,5,1],
    {sub_min:[0,0,2,2],attr:1}),{damageModel:'legacy_p3_1',buffCap:1000,debuffCap:90});
  const [u,,enemy] = sim.state.units;
  sim.addBuff(u,2,1200,4);
  sim.addBuff(u,3,-100,4);
  assert.equal(sim.buffSum(u,2),1000);
  assert.equal(sim.buffSum(u,3),-90);
  sim.act(skill(3));
  assert.equal(sim.buffSum(u,2),0);
  assert.equal(sim.buffSum(u,3),0);
  assert.equal(u.buffs[0].turns,1);
  assert.equal(enemy.buffs[0].turns,2);
  assert.equal(sim.calcDamage(u,enemy,{expected:true,attr:1}).total,243);
  assert.equal(sim.calcDamage(u,enemy,{expected:true}).total,50);
});

test('R-A1..4 resist, poison, sleep, paralysis, wake on damage, Forget and immunity', () => {
  const sim = create(), [p1,,enemy] = sim.state.units;
  enemy.resist[0] = 100;
  assert.equal(sim.applyAilment(enemy,1,100,3).t,'resist');
  sim.applyAilment(p1,4,100,2);
  assert.equal(sim.pending().options[1].reason,'FORGET');
  assert.throws(() => sim.act(skill()),BattleSim.InvalidAction);
  const run = create(payload(),{enableGuard:true,poisonPct:10,poisonCanKo:true});
  const [actor,ally,foe] = run.state.units;
  run.applyAilment(ally,'poison',100,2);
  run.applyAilment(ally,'paralyze',100,1);
  run.applyAilment(foe,'sleep',100,2);
  const events = run.act(guard());
  assert.deepEqual(events.filter(e => e.t === 'skip').map(e => e.reason),['paralyze','sleep']);
  assert.equal(ally.hp,450);
  assert.deepEqual(ally.ailments,[{kind:'poison',turns:1}]);
  run.damage(actor,foe,1);
  assert.deepEqual(foe.ailments,[]);
  const p = payload();
  p.party[0].evilities = [1];
  p.evilities[1] = passive(1,14,0);
  const immune = create(p);
  assert.equal(immune.applyAilment('p1','sleep',100,3).t,'resist');
});

test('R-P1..5 skill cost, guard recovery, cap and enemy SP switch', () => {
  const p = payload();
  p.party[0].evilities = [1,2,3];
  p.evilities = {1:passive(1,6,5),2:passive(1,7,25),3:passive(2,22,2)};
  const sim = create(p);
  assert.equal(sim.unit('p1').sp,37);
  assert.equal(sim.pending().options[1].sp,15);
  sim.act(skill());
  assert.equal(sim.unit('p1').sp,22);
  sim.changeSp('p1',200);
  assert.equal(sim.unit('p1').sp,100);
  sim.spendSp('e1-1',30);
  assert.equal(sim.unit('e1-1').sp,20);
  const limited = create(p,{enemyUsesSp:true,initSp:0,turnStartSp:0});
  assert.equal(limited.pending().options[1].reason,'NO_SP');
  assert.throws(() => limited.spendSp('e1-1',1),BattleSim.InvalidAction);
});

test('evilities at battle/wave/command start and end, mastery, targets and safe skips', () => {
  const p = payload();
  p.party[0].wm_lv = 10;
  p.party[0].evilities = [1,2,3,4,5,6,7,8];
  p.evilities = {
    1:passive(1,1,20,1,{ts:21,tp:1,tp2:1}), 2:passive(5,23,10,2,{target_params:[2],turns:[2]}),
    3:passive(2,24,10,11,{turns:[2]}), 4:passive(3,17,200), 5:passive(77,1,10),
    6:passive(1,999,10), 7:passive(1,1,10,999), 8:passive(1,1,10,9,{ts:999})
  };
  const sim = create(p,{wmBonusPerLv:1}), [a,b,e] = sim.state.units;
  assert.equal(sim.getStat(a,2),132);
  assert.equal(sim.getStat(a,4),77);
  assert.equal(b.stats.atk,144); // Static +20% is applied before the temporary +10% buff.
  assert.equal(sim.getStat(b,2),158.4);
  assert.equal(sim.getStat(e,2),90);
  assert.deepEqual(sim.state.log.filter(e => e.t === 'evility_skipped').map(e => e.reason),
    ['timing','effect','target','trigger']);
  sim.act(attack());
  assert.equal(a.pos,200);
});

test('DAMAGED and KILLED fire for the affected owner', () => {
  const p = payload();
  p.enemies[101].evilities = [1,2];
  p.evilities = {1:passive(6,21,1),2:passive(4,18,100,11)};
  const sim = create(p);
  sim.damage(sim.unit('p1'),sim.unit('e1-1'),20);
  assert.equal(sim.unit('e1-1').hp,687);
  sim.damage(sim.unit('p1'),sim.unit('e1-1'),700);
  assert.equal(sim.unit('p2').pos,900);
});

test('Team Attack uses two 110% attacks and reduces partner position, Guard expires next turn', () => {
  const sim = create(payload(),{damageModel:'legacy_p3_1',varianceMin:1,varianceRange:0});
  for (const u of sim.state.units) u.critRate = 0;
  const events = sim.act({...attack(),type:'team',partners:['p2']});
  assert.deepEqual(events.filter(e => e.t === 'damage' && e.src !== 'e1-1').map(e => e.amount),[55,72]);
  assert.ok(events.some(e => e.t === 'gauge' && e.uid === 'p2' && e.delta === -300));
  const s = create(payload(),{enableGuard:true,damageModel:'legacy_p3_1'});
  s.act(guard());
  const [a,,e] = s.state.units;
  assert.deepEqual([a.guard,a.pos,a.sp],[true,300,40]);
  assert.equal(s.calcDamage(e,a,{expected:true}).total,27);
  s.act(attack('p2'));
  assert.equal(a.guard,false);
  const off = create(payload(),{enableGuard:false,enableTeamAttack:false});
  assert.ok(!off.pending().options.some(o => ['team','guard'].includes(o.type)));
});

test('Lift and Unlift keep the turn, SP, timers and RNG while switching legal commands', () => {
  const sim = create(payload(),{enableGuard:true});
  const [base,ally] = sim.state.units;
  sim.addBuff(base,'atk',10,1);
  const before = structuredClone(sim.state.rng);
  const events = sim.act(lift());
  assert.deepEqual(events.at(-1),{t:'lift',actor:'p1',target:'p2',stack:['p1','p2']});
  assert.deepEqual([base.carrying,ally.carried,ally.carriedBy],[['p2'],true,'p1']);
  assert.deepEqual(sim.pending(),{kind:'input',actor:'p1',options:[
    {type:'tower',targetKind:1,usable:true,stackSize:2},
    {type:'lift',targetKind:3,usable:false,reason:'NO_ALLY'},
    {type:'unlift',targetKind:0,usable:true},
    {type:'retreat',targetKind:0,usable:true}
  ]});
  assert.ok(!sim.orderPreview().includes('p2'));
  assert.deepEqual(sim.act(unlift()).at(-1),{t:'tower_dissolve',base:'p1',reason:'unlift'});
  assert.deepEqual([base.carrying,ally.carried,ally.carriedBy],[[],false,null]);
  assert.deepEqual([sim.state.phase,sim.state.actor,sim.state.actionCount],['SelectCommand','p1',0]);
  assert.deepEqual([base.turns,base.pos,base.sp,ally.sp,base.buffs[0].turns],[0,1000,30,20,1]);
  assert.deepEqual(sim.state.rng,before);
  assert.deepEqual(sim.advance(),[]);
  assert.ok(sim.pending().options.some(o => o.type === 'attack'));
  assert.ok(sim.orderPreview().includes('p2'));
});

test('illegal lifts, unavailable commands and invalid Tower targets roll back without side effects', () => {
  function rejected(sim,actions) {
    const before = structuredClone(sim.state);
    for (const action of actions) {
      assert.throws(() => sim.act(action),BattleSim.InvalidAction);
      assert.deepEqual(sim.state,before);
    }
  }
  const off = create(payload(),{enableTower:false});
  assert.ok(!off.pending().options.some(o => o.type === 'lift'));
  rejected(off,[lift(),tower(),unlift()]);
  const sim = create(threePlayers(),{enableGuard:true});
  rejected(sim,[lift('p1'),lift('e1-1'),lift('missing'),lift('p1','p2'),tower(),unlift()]);
  for (const kind of ['sleep','paralyze']) {
    sim.unit('p2').ailments = [{kind,turns:1}];
    rejected(sim,[lift()]);
  }
  sim.unit('p2').ailments = [];
  sim.act(lift());
  rejected(sim,[lift(),tower('p1','p3'),tower('p1','missing'),{...unlift(),target:'p2'},
    attack(),skill(),guard(),{...attack(),type:'team',partners:['p3']}]);
  sim.damage(sim.unit('e1-1'),sim.unit('p3'),500);
  rejected(sim,[lift('p3')]);
  assert.equal(sim.pending().options.find(o => o.type === 'lift').reason,'NO_ALLY');
});

test('lift limit survives Unlift and resets only when the base starts a new turn', () => {
  const sim = create(payload(),{maxLiftsPerTurn:1});
  sim.act(lift());
  sim.act(unlift());
  assert.equal(sim.unit('p1').liftsThisTurn,1);
  assert.deepEqual(sim.pending().options.find(o => o.type === 'lift'),
    {type:'lift',targetKind:3,usable:false,reason:'LIFT_LIMIT'});
  assert.throws(() => sim.act(lift()),/LIFT_LIMIT/);
  sim.act(attack());
  sim.act(attack('p2'));
  assert.equal(sim.unit('p1').liftsThisTurn,0);
  sim.act(lift());
  assert.equal(sim.unit('p1').liftsThisTurn,1);
});

test('two-person Tower uses only base damage bonuses, resolves shields and triggers each surviving hit', () => {
  const p = threePlayers();
  p.party[0].evilities = [1];
  p.enemies[101].evilities = [2];
  p.evilities = {1:passive(1,3,100,9,{effect_params:[1]}),2:passive(6,21,1)};
  const sim = create(p,{varianceMin:1,varianceRange:0});
  const [base,ally,,dst] = sim.state.units;
  base.critRate = ally.critRate = 0;
  sim.addBuff(ally,'damage_up',500,1);
  dst.hpOver = 100;
  dst.ailments.push({kind:'sleep',turns:1});
  sim.addBuff(base,{param:'damage_up',kind:'attack',value:500,turns:1});
  sim.act(lift());
  const events = sim.act(tower());
  // Individual +100%-boosted totals floor to 163 and 227 (sum 390), split into 195 + 195.
  // Base kind:'attack' damage_up (+500%) does not apply to kind:'tower'.
  assert.deepEqual(events.filter(e => e.t === 'damage'),[0,1].map(hit => ({
    t:'damage',src:'p1',dst:'e1-1',amount:195,hit,hits:2,crit:false,attr:0,weak:false,tower:true
  })));
  assert.equal(events.filter(e => e.t === 'evility' && e.id === 2).length,2);
  assert.deepEqual([dst.hpOver,dst.hp,dst.hitSinceTurn,dst.ailments],[0,424,true,[]]);
  assert.equal(sim.state.stats.maxHit,195);
  assert.deepEqual([base.turns,base.sp,ally.turns,ally.sp,ally.buffs[0].turns],[1,30,0,20,1]);
  assert.equal(sim.pending().actor,'p3');
});

test('three-person Tower splits the remainder first, propagates crit and resolves KO after all popups', () => {
  const p = threePlayers();
  p.enemies[101].hp = 1;
  p.enemies[101].evilities = [1];
  p.evilities[1] = passive(4,6,1,11);
  const sim = create(p,{varianceMin:1,varianceRange:0});
  for (const u of sim.state.units) u.critRate = u.uid === 'p2' ? 100 : 0;
  sim.act(lift());
  sim.act(lift('p3'));
  assert.equal(sim.pending().options[0].stackSize,3);
  const events = sim.act(tower());
  assert.deepEqual(events.filter(e => ['damage','ko','evility'].includes(e.t)).map(e => e.t),
    ['damage','damage','damage','ko','evility']);
  assert.deepEqual(events.filter(e => e.t === 'damage'),[113,113,112].map((amount,hit) => ({
    t:'damage',src:'p1',dst:'e1-1',amount,hit,hits:3,crit:true,attr:0,weak:false,tower:true
  })));
  assert.equal(sim.state.stats.maxHit,113);
  assert.deepEqual([sim.state.actionCount,sim.state.stats.actions,sim.state.phase],[1,3,'Win']);
});

test('lifting a Tower transfers the entire stack, only its new base takes turns or gains SP', () => {
  const sim = create(threePlayers());
  sim.act(lift());
  sim.act(tower());
  const events = sim.act(lift('p1','p3'));
  assert.deepEqual(events.at(-1),{t:'lift',actor:'p3',target:'p1',stack:['p3','p1','p2']});
  for (const id of ['p1','p2']) {
    const u = sim.unit(id);
    assert.deepEqual([u.carried,u.carriedBy,u.carrying],[true,'p3',[]]);
  }
  assert.deepEqual(sim.orderPreview(4),['p3','e1-1','p3','e1-1']);
  sim.act(tower('p3'));
  assert.deepEqual(sim.state.units.slice(0,3).map(u => [u.turns,u.sp]),[[1,30],[0,20],[1,40]]);
  assert.deepEqual(sim.unit('p3').carrying,['p1','p2']);
  sim.act(unlift('p3'));
  assert.ok(sim.state.units.every(u => !u.carried && u.carriedBy === null && !u.carrying.length));
});

test('wave changes dissolve a Tower before spawning and reset or carry player gauges by mode', () => {
  const p = payload();
  p.enemies[101].hp = 1;
  p.waves.push({wave:2,enemies:[{slot:1,m_enemy_id:101}]});
  for (const [rules,next,positions] of [
    [{},'p1',[1000,1000]],
    [{waveResetPlayerGauge:false},'p2',[0,1000]],
    [{gaugeMode:'legacy_p3_1'},'p2',[0,1000]]
  ]) {
    const sim = create(p,rules);
    sim.act(lift());
    const events = sim.act(tower());
    assert.deepEqual(events.filter(e => e.t === 'tower_dissolve' || e.t === 'wave_start'),[
      {t:'tower_dissolve',base:'p1',reason:'wave'},{t:'wave_start',wave:2,boss:false}
    ]);
    assert.deepEqual(sim.state.units.slice(0,2).map(u => u.pos),positions);
    assert.equal(sim.pending().actor,next);
    assert.ok(sim.state.units.every(u => !u.carried && u.carriedBy === null && !u.carrying.length));
  }
});

test('base KO releases both allies immediately and battle continues with the next survivor', () => {
  const p = threePlayers();
  p.party[0].hp = 1;
  const sim = create(p);
  sim.act(lift());
  sim.act(lift('p3'));
  const events = sim.act(tower());
  assert.deepEqual(events.filter(e => e.t === 'ko' || e.t === 'tower_dissolve'),[
    {t:'ko',uid:'p1'},{t:'tower_dissolve',base:'p1',reason:'base_ko'}
  ]);
  assert.equal(sim.pending().actor,'p2');
  assert.deepEqual(sim.state.stats.kos,['p1']);
  assert.equal(sim.state.stats.taken,events.find(e => e.t === 'damage' && e.dst === 'p1').amount);
  assert.ok(sim.state.units.every(u => !u.carried && u.carriedBy === null && !u.carrying.length));
});

test('Auto targets the weakest enemy with Tower and repeated free actions replay identically', () => {
  const p = threePlayers();
  p.enemies[102] = {...p.enemies[101],hp:5};
  p.waves[0].enemies.push({slot:2,uid:'e1-2',m_enemy_id:102});
  const sim = create(p);
  const actions = [lift(),unlift(),lift('p3'),lift()];
  actions.forEach(a => sim.act(a));
  const before = structuredClone(sim.state);
  assert.deepEqual(sim.autoAction(),tower('p1','e1-2'));
  assert.deepEqual(sim.state,before);
  while (!sim.state.result) {
    const action = sim.autoAction();
    assert.equal(action.type,'tower');
    actions.push(action);
    sim.act(action);
  }
  const replay = BattleSim.replay(p,p.session.seed,JSON.parse(JSON.stringify(actions)));
  assert.deepEqual(replay.state,sim.state);
  assert.deepEqual(replay.endParams(),sim.endParams());
});

test('all 24 mission predicates at the boundary, opposite boundary and defeat', () => {
  // Actual mission values for the synthetic history below. Sign indicates >= or <=.
  const cases = [[1,-1],[2,-1],[3,-1],[4,1],[5,-1],[10,-1],[1,-1],[2,-1],[3,-1],[4,-1],
    [26,1],[5,1],[6,1],[7,1],[8,1],[200,1],[300,-1],[1,1],[1,1],[1,1],[1,1],[1,1],[0,0],[0,0]];
  for (const [index,[n,sign]] of cases.entries()) {
    const p = payload(), type = index+1;
    p.missions = [n,n+sign,n-sign].map((value,i) => ({id:i,condition_type:type,condition_num:value}));
    const sim = create(p);
    Object.assign(sim.state.stats,{kos:['p2'],heals:2,spCommands:3,commands:5,
      suffered:[10,1,2,3,4],inflicted:[26,5,6,7,8],maxHit:200,taken:300});
    sim.unit('p2').alive = false;
    sim.state.result = 1;
    assert.deepEqual(sim.missionFlags(),[0,0,0]);
    sim.state.result = 2;
    assert.deepEqual(sim.missionFlags(),sign ? [1,0,1] : [0,0,0],'type ' + type);
  }
});

test('stage 100101 one distinct KO victory and exact battle/end request', () => {
  const p = payload();
  p.missions.reverse();
  p.party[0].atk = 3000;
  const sim = create(p);
  sim.damage(sim.unit('e1-1'),sim.unit('p2'),500);
  const events = sim.act(attack());
  assert.deepEqual(events.at(-1),{t:'end',result:2});
  assert.deepEqual(sim.advance(),[]);
  assert.deepEqual(sim.pending(),{kind:'end',result:2});
  assert.deepEqual(sim.endParams(),{
    result:2,m_stage_id:100101,battle_session_id:12,battle_type:1,stage_mission:[1,1,0],
    skip_party_update_flg:false,common_battle_result:{stage_mission:[1,1,0],sim:{
      rules_version:'p3.5',seed:p.session.seed,actions:1,turns:1,finish_type:'win',
      state_hash:BattleSim.hash(sim.state)
    }}
  });
});

test('simultaneous wipe is Lose, even when last enemy fell first', () => {
  const p = command(payload(),[44,47],[100,100],[1,5]);
  p.party.pop();
  const sim = create(p);
  const events = sim.act(skill(3,'e1-1'));
  assert.deepEqual(events.filter(e => e.t === 'ko').map(e => e.uid),['e1-1','p1']);
  assert.equal(sim.state.phase,'Lose');
  assert.equal(sim.state.result,1);
  assert.deepEqual(sim.endParams().stage_mission,[]);
});

test('999th turn counts even when skipped', () => {
  const p = payload();
  p.party.pop();
  const sim = create(p,{enableGuard:true});
  for (const u of sim.state.units) sim.applyAilment(u,2,100,1000);
  sim.act(guard());
  assert.equal(sim.state.actionCount,999);
  assert.equal(sim.state.result,1);
  assert.equal(sim.state.log.at(-2).t,'skip');
  assert.equal(sim.state.log.filter(e => e.t === 'end').length,1);
});

test('wave filtering, boss music and player carry-over', () => {
  const p = payload();
  p.enemies[101].hp = 10;
  p.enemies[102] = {...p.enemies[101],enemy_type:2};
  p.waves.push({wave:2,enemies:[]},{wave:3,enemies:[{slot:1,uid:'e3-1',m_enemy_id:102}]});
  const sim = create(p,{waveResetPlayerGauge:false});
  assert.equal(sim.state.bgm,'stage');
  sim.addBuff('p1',2,10,3);
  sim.unit('p1').hp = 400;
  const events = sim.act(skill());
  assert.deepEqual(events.find(e => e.t === 'wave_start'),{t:'wave_start',wave:3,boss:true});
  const u = sim.unit('p1');
  assert.deepEqual([u.hp,u.sp,u.pos,u.buffs[0].turns],[400,10,0,2]);
  assert.equal(sim.pending().actor,'p2');
  assert.equal(sim.state.bgm,'boss');
  sim.act(attack('p2','e3-1'));
  assert.equal(sim.state.result,2);
});

test('empty and unusable waves rejected, empty party loses, retreat is terminal', () => {
  for (const waves of [null,[],[null],[{enemies:[]}],[{enemies:[{m_enemy_id:9}]}]]) {
    assert.throws(() => create({...payload(),waves}),/usable enemy waves/);
  }
  assert.equal(create({...payload(),party:[]}).state.result,1);
  const sim = create();
  assert.deepEqual(sim.act({actor:'p1',type:'retreat'}),[{t:'end',result:1}]);
  assert.equal(sim.state.phase,'Giveup');
  assert.deepEqual(sim.endParams().common_battle_result.stage_mission,[]);
  assert.throws(() => sim.act(attack()),BattleSim.InvalidAction);
});

test('invalid actions, absent slots, unsupported effects and unavailable partners preserve hash and RNG', () => {
  const p = command(payload(),[999],[0],[1]);
  p.party[0].commands.push({id:4,lv:1});
  const sim = create(p);
  assert.deepEqual(sim.pending().options.slice(3,5).map(o => o.reason),['UNSUPPORTED','DATA_MISSING']);
  const original = structuredClone(sim.state);
  for (const action of [null,attack('p2'),attack('p1','p1'),{type:'attack',actor:'p1'},
    skill(2,'e1-1'),skill(999),skill(3,'e1-1'),skill(4),{actor:'p1',type:'lift'},
    ...[[],['p1'],['p2','p2'],['e1-1']].map(partners => ({...attack(),type:'team',partners}))]) {
    assert.throws(() => sim.act(action),BattleSim.InvalidAction);
    assert.deepEqual(sim.state,original);
    assert.equal(BattleSim.hash(sim.state),BattleSim.hash(original));
  }
});

test('extension hooks: Auto isolation, advanced validation, execution and enemy override', () => {
  const sim = create();
  const original = structuredClone(sim.state);
  BattleSim.registerAi({autoAction(state,actor,view) {
    view.roll();
    return attack(actor.uid);
  }});
  BattleSim.registerAdvanced({
    options:() => [{type:'lift',targetKind:3,usable:true}],
    validate:(state,actor,action) => action.target === 'p2',
    execute:(state,actor,action,view) => view.changeSp(actor,5),
    beforeEnemyTurn:() => attack('e1-1','p2')
  });
  try {
    assert.deepEqual(sim.autoAction(),attack());
    assert.deepEqual(sim.state,original);
    assert.throws(() => sim.act({actor:'p1',type:'lift'}),BattleSim.InvalidAction);
    assert.deepEqual(sim.state,original);
    sim.act({actor:'p1',type:'lift',target:'p2'});
    assert.equal(sim.unit('p1').sp,35);
    sim.act(attack('p2'));
    assert.ok(sim.unit('p2').hp < 500);
  } finally {
    BattleSim.registerAi(null);
    BattleSim.registerAdvanced(null);
  }
});

test('registered handler rolls back on InvalidAction and counts helper events once', () => {
  const sim = create(command(payload(),[777],[10],[1]));
  const original = structuredClone(sim.state);
  BattleSim.registerEffect(777,({sim,src}) => {
    sim.roll();
    sim.changeSp(src,-1);
    throw new BattleSim.InvalidAction('extension rejected');
  });
  assert.throws(() => sim.act(skill(3,'e1-1')),BattleSim.InvalidAction);
  assert.deepEqual(sim.state,original);
  BattleSim.registerEffect(777,({sim,targets},sub) => [sim.changeSp(targets[0],sub.value)]);
  const events = sim.act(skill(3,'e1-1'));
  assert.equal(events.filter(e => e.t === 'sp' && e.uid === 'e1-1').length,1);
});

test('registered effects update mission counters once and preserve serialized state', () => {
  const p = command(payload(),[778],[100],[1]);
  p.missions = [
    {condition_type:12,condition_num:1},
    {condition_type:11,condition_num:2},
    {condition_type:16,condition_num:700}
  ];
  BattleSim.registerEffect(778,({src,targets}) => {
    const [dst] = targets;
    dst.hp = 0;
    dst.alive = false;
    return [
      {t:'ailment',dst:dst.uid,kind:'poison',turns:2},
      {t:'damage',src:src.uid,dst:dst.uid,amount:700,hit:0,hits:1,crit:false,attr:0,weak:false},
      {t:'ko',uid:dst.uid}
    ];
  });
  const sim = create(p);
  sim.act(skill(3,'e1-1'));
  assert.deepEqual(sim.missionFlags(),[1,0,1]);
  assert.deepEqual(sim.state,JSON.parse(JSON.stringify(sim.state)));
});

test('permanent evility bonuses stack additively, temporary HP and ATK effects expire', () => {
  const p = payload();
  p.party[0].evilities = [1,2,3];
  p.evilities = {
    1:passive(1,1,10),2:passive(1,1,20),
    3:passive(5,23,50,9,{effect_params:[1,2],turns:[1]})
  };
  const sim = create(p), u = sim.unit('p1');
  assert.deepEqual([u.maxHp,u.stats.atk,sim.getStat(u,'atk')],[1200,130,195]);
  sim.act(attack());
  assert.deepEqual([u.maxHp,u.hp,sim.getStat(u,'atk')],[800,800,130]);
});

test('Auto targets the lowest current HP and leaves the state untouched', () => {
  const p = payload();
  p.enemies[102] = {...p.enemies[101],hp:5};
  p.waves[0].enemies.push({slot:2,uid:'e1-2',m_enemy_id:102});
  const sim = create(p), before = structuredClone(sim.state);
  assert.deepEqual(sim.autoAction(),attack('p1','e1-2'));
  assert.deepEqual(sim.state,before);
});

test('hpOver absorbs successive hits before base HP', () => {
  const sim = create(), dst = sim.unit('p1');
  dst.hpOver = 80;
  sim.damage(sim.unit('e1-1'),dst,50);
  assert.deepEqual([dst.hpOver,dst.hp],[30,800]);
  sim.damage(sim.unit('e1-1'),dst,40);
  assert.deepEqual([dst.hpOver,dst.hp],[0,790]);
});

test('registered effects resolve wake and DAMAGED before a lethal hit and KILLED', async () => {
  const {default: fx} = await import('../../client/battle_effects.js');
  const sandbox = {self:{},TextEncoder};
  vm.runInNewContext(source,sandbox);
  const engine = sandbox.self.BattleSim;
  fx.install(engine);
  const p = command(payload(),[1,47],[1600,10],[1,1],{variance:[50,50],category:2});
  p.enemies[101].evilities = [1,2];
  p.evilities = {1:passive(6,21,1),2:passive(4,18,100,11)};
  const sim = engine.create(p,{rules:{damageModel:'legacy_p3_1',varianceMin:1,varianceRange:0,guardFactor:0.25}});
  const src = sim.unit('p1'), dst = sim.unit('e1-1');
  dst.ailments.push({kind:'sleep',turns:2});
  dst.guard = true;
  src.critRate = 0;
  sim.addBuff(src,'damage_up',300,1,{kind:'command',category:2});
  sim.addBuff(src,'damage_up',500,1,{kind:'command',category:1});
  sim.addBuff(dst,'timelineResist',25,1);
  dst.pos = 500;
  fx.HANDLERS[21]({sim, targets:[dst],value:200});
  assert.equal(dst.pos,350);
  const events = Array.from(sim.act(skill(3,dst.uid)));
  assert.deepEqual(events.filter(e => ['damage','evility','ko','heal'].includes(e.t))
    .map(e => e.id ?? e.amount ?? e.t),[400,1,7,400,'ko',2,80]);
  assert.equal(dst.ailments.length,0);
  assert.equal(src.hp,720);
});

test('BattleUI reconstructs terminal requests and rejects corrupt or nonterminal pending saves', async () => {
  const ui = readFileSync(new URL('../../client/battle_ui.js', import.meta.url),'utf8');
  const p = payload(), seed = p.session.seed, actions = [{actor:'p1',type:'retreat'}];
  const replay = BattleSim.replay(p,seed,actions);
  const saved = {seed,actions,rules_version:p.rules_version,payload_hash:BattleSim.hash(p),
    state_hash:BattleSim.hash(replay.state),pending_end:{...p.session,result:2,stage_mission:[1,1,1]}};
  function mount(overrides) {
    const buttons = [], requests = [], speeds = [];
    let click;
    const h = (tag,attrs) => {
      const node = {style:{setProperty(){}}, classList:{toggle(){}}, children:[],
        addEventListener(type,fn){ if (type === 'click') click = fn; },
        replaceChildren(){}, setAttribute(){}, removeEventListener(){}, remove(){}, closest(){return node;}};
      if (tag === 'button') buttons.push([attrs.text,node]);
      return node;
    };
    const window = {BattleSim};
    const localStorage = {getItem:key => key.endsWith('speed') ? '2' : JSON.stringify({...saved,...overrides}),
      setItem(){},removeItem(){}};
    vm.runInNewContext(ui,{window,localStorage,clearTimeout});
    const mounted = window.BattleUI.mount(h('div'),{payload:p,session:p.session,isResume:true,
      deps:{h,audio:{setSpeed:v => speeds.push(v)},rpc:async (method,params) => {
        if (method === 'battle/status') return {active:true,session:p.session};
        requests.push([method,params]);
      }}});
    return {buttons:new Map(buttons),requests,speeds,click,destroy:mounted.destroy};
  }
  for (const corrupt of [{seed:0},{rules_version:'old'},{rules_version:'p3.1'},{payload_hash:'bad'},{state_hash:'bad'},
    {actions:null},{actions:[{}]},{actions:[],state_hash:BattleSim.hash(create(p).state)}]) {
    const view = mount(corrupt);
    assert.ok(view.buttons.has('Restart Wave 1') && view.buttons.has('Abandon'));
    assert.equal(view.buttons.has('Retry Submit'),false);
    assert.deepEqual(view.requests,[]);
    view.destroy();
  }
  const view = mount({});
  view.click({target:view.buttons.get('Retry Submit')});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(view.requests,[['battle/end',replay.endParams()]]);
  view.destroy();
  assert.deepEqual(view.speeds,[2,1]);
});

test('carried units are excluded from ally skills, non-self evilities and enemy skill targeting', () => {
  const p = threePlayers();
  p.enemies[101].hp = 5000;
  p.commands[3] = {types:[8],v_min:[20],sub_min:[2],targets:[3],sp:[0]};
  p.commands[4] = {types:[8],v_min:[20],sub_min:[2],targets:[4],sp:[0]};
  p.commands[5] = {types:[1],v_min:[100],targets:[1],sp:[0]};
  p.party[0].evilities = [];
  p.party[2].commands.push({id:3,lv:1},{id:4,lv:1});
  p.party[2].evilities = [1];
  p.evilities = {1:passive(2,1,10,1)};
  p.enemies[101].commands = [{id:5,lv:1}];
  const sim = create(p);
  sim.act(lift('p2'));
  sim.act(tower());
  // p3's TurnStart evility buffs only active allies (p1, p3), skipping carried p2.
  assert.equal(sim.unit('p1').buffs.filter(b => b.param === 'atk' && b.value === 10).length,1);
  assert.equal(sim.unit('p3').buffs.filter(b => b.param === 'atk' && b.value === 10).length,1);
  assert.equal(sim.unit('p2').buffs.length,0);
  // Single-ally skill rejects carried ally; party-all skill buffs only active allies.
  assert.throws(() => sim.act({actor:'p3',type:'skill',commandId:3,target:'p2'}),BattleSim.InvalidAction);
  // Enemy single-target skill aimed at carried player must fall back to active foe, never hit carried unit.
  BattleSim.registerAdvanced({beforeEnemyTurn:() => ({actor:'e1-1',type:'skill',commandId:5,commandLv:1,target:'p2'})});
  try {
    sim.act({actor:'p3',type:'skill',commandId:4});
  } finally {
    BattleSim.registerAdvanced(null);
  }
  assert.equal(sim.unit('p1').buffs.filter(b => b.param === 'atk' && b.value === 20).length,1);
  assert.equal(sim.unit('p3').buffs.filter(b => b.param === 'atk' && b.value === 20).length,1);
  assert.equal(sim.unit('p2').buffs.length,0);
  assert.equal(sim.unit('p2').hp,500);
  assert.ok(sim.unit('p1').hp < 800 || sim.unit('p3').hp < 500);
});

test('cross-module parity: baseDamage defaults and browser-installed over-cap modifiers', () => {
  for (const model of ['jp_hatena_rational','jp_wiki_expr','legacy_p3_1']) {
    assert.equal(BattleSim.baseDamage(200,100),BattleEffects.baseDamage(200,100));
    assert.equal(BattleSim.baseDamage(200,100),BattleAi.baseDamage(200,100));
    assert.equal(BattleSim.baseDamage(200,100,undefined,model),BattleEffects.baseDamage(200,100,undefined,model));
    assert.equal(BattleSim.baseDamage(200,100,undefined,model),BattleAi.baseDamage(200,100,undefined,model));
  }
  const fxSrc = readFileSync(new URL('../../client/battle_effects.js', import.meta.url), 'utf8');
  const sandbox = {self:{},TextEncoder};
  vm.runInNewContext(source,sandbox);
  vm.runInNewContext(fxSrc,sandbox);
  const bSim = sandbox.self.BattleSim;
  const bFx = sandbox.self.BattleEffects;
  const p = command(payload(),[1],[100],[1],{attr:1});
  const live = bSim.create(p,{varianceMin:1,varianceRange:0});
  const [src,dst] = [live.unit('p1'),live.unit('e1-1')];
  src.critRate = 0;
  live.addBuff(src,'damage_up',600,2,{kind:'all'});
  live.addBuff(dst,'attr_1',600,2);
  const ev = live.act(skill(3,'e1-1')).find(e => e.t === 'damage');
  const standaloneDst = {uid:'e1-1',side:'E',maxHp:700,hp:700,stats:{def:100},attr:[-200,100,0,0],buffs:[{param:'attr_1',value:600,turns:2}]};
  const standaloneSrc = {uid:'p1',side:'P',stats:{atk:100},critRate:0,buffs:[{param:'damage_up',kind:'all',value:600,turns:2}]};
  const fxEv = bFx.HANDLERS[1]({src:standaloneSrc,targets:[standaloneDst],cmd:{id:3,rel:2,attr:1,variance:[100]},value:100,attr:1,noCrit:true,noVariance:true});
  assert.equal(ev.amount,fxEv[0].amount);
  assert.equal(ev.amount,live.calcDamage(src,dst,{kind:'skill',rel:2,attr:1,power:100,expected:true}).total);
  // Over-cap poison resist buff stays clamped to [0, 100] and immune buff blocks ailment.
  const target = {uid:'e2',side:'E',maxHp:500,hp:500,resist:[0,0,0,0],buffs:[{param:'resist_poison',value:-200,turns:2}]};
  assert.equal(bFx.HANDLERS[4]({src:standaloneSrc,targets:[target],value:100,turns:2,rng:() => 0})[0].t,'ailment');
  target.ailments = [];
  target.buffs = [{param:'immune',value:1,turns:2}];
  assert.equal(bFx.HANDLERS[4]({src:standaloneSrc,targets:[target],value:100,turns:2,rng:() => 0})[0].t,'resist');
});

test('BattleUI picks Lift allies, replays p3.5 towers and animates every hit before KO and wave changes', () => {
  const p = threePlayers(), window = {BattleSim}, storage = new Map(), frames = [];
  p.enemies[102] = {...p.enemies[101],def:10000};
  p.enemies[101].hp = 1;
  p.waves.push({wave:2,enemies:[{slot:1,uid:'e2-1',m_enemy_id:102}]});
  // Minimal DOM with delegated clicks and a manual clock to inspect individual popups.
  function h(tag, attrs = {}, ...kids) {
    const classes = new Set((attrs.class || '').split(' '));
    const node = {
      tag, classes, children:[], textContent:attrs.text, style:{setProperty(){}},
      classList:{
        add:c => classes.add(c), remove:(...cs) => cs.forEach(c => classes.delete(c)),
        toggle:(c,on) => on ? classes.add(c) : classes.delete(c)
      },
      addEventListener(type,fn){ this[type] = fn; }, removeEventListener(){}, setAttribute(){},
      closest(){ return tag === 'button' ? this : this.parent?.closest(); },
      append(...nodes){
        for (const item of nodes.filter(Boolean)) {
          const child = typeof item === 'string' ? h('#text',{text:item}) : item;
          child.parent = this;
          this.children.push(child);
        }
      },
      replaceChildren(...nodes){ this.children = []; this.append(...nodes); },
      remove(){ this.parent.children = this.parent.children.filter(n => n !== this); },
      querySelector(selector){
        for (const child of this.children) {
          if (child.classes.has(selector.slice(1))) return child;
          const match = child.querySelector(selector);
          if (match) return match;
        }
        return null;
      }
    };
    node.append(...kids);
    return node;
  }
  const localStorage = {getItem:k => storage.get(k),setItem:(k,v) => storage.set(k,v)};
  const ui = readFileSync(new URL('../../client/battle_ui.js',import.meta.url),'utf8');
  vm.runInNewContext(ui,{window,localStorage,setTimeout:fn => frames.push(fn),clearTimeout(){}});
  const host = h('div'), find = cls => host.querySelector('.bui-' + cls);
  const mount = isResume => window.BattleUI.mount(host,{payload:p,session:p.session,isResume,deps:{h}});
  const step = () => { assert.ok(frames.length,'expected another animation frame'); frames.shift()(); };
  const drain = () => { while (frames.length) step(); };
  const ally = i => find('party').children[i];
  const foe = () => find('foes').children[0];
  const labels = () => find('commands').children.map(btn => btn.children[0].textContent);
  const click = node => {
    assert.ok(node && !node.disabled,'expected an enabled button');
    find('root').click({target:node});
  };
  const saved = () => JSON.parse(storage.get('dgr.battle.v1.' + p.session.battle_session_id));
  const checkSave = actions => {
    const data = saved();
    assert.equal(data.rules_version,'p3.5');
    assert.deepEqual(data.actions,actions);
    assert.equal(data.state_hash,BattleSim.hash(BattleSim.replay(p,p.session.seed,actions).state));
  };
  const checkTower = () => {
    assert.equal(ally(0).querySelector('.bui-tower').textContent,'Tower ×2');
    assert.equal(ally(1).querySelector('.bui-carried').textContent,'Lifted');
    assert.equal(find('is-carrying'),ally(0));
    assert.equal(find('is-carried'),ally(1));
    assert.deepEqual(labels(),['Tower Attack ×2','Lift','Put Down']);
  };
  const checkNormal = () => {
    assert.equal(find('is-carrying'),null);
    assert.equal(find('is-carried'),null);
    assert.equal(find('carried'),null);
    assert.equal(find('tower'),null);
    assert.deepEqual(labels(),['Attack','Skill #3300091','Skill #2','Team Attack','Lift']);
  };
  let view = mount(false);
  drain();
  checkNormal();
  click(find('lift'));
  assert.equal(find('prompt').textContent,'Choose an ally to lift');
  assert.ok(ally(0).disabled && foe().disabled);
  click(ally(1));
  step();
  assert.equal(find('carried').textContent,'Lifted');
  drain();
  checkTower();
  checkSave([lift()]);
  view.destroy();
  view = mount(true);
  checkTower();
  click(find('unlift'));
  drain();
  checkNormal();
  click(find('lift'));
  click(ally(1));
  drain();
  checkTower();
  // The first hit is lethal. Its replacement must still render against the same tile.
  const attackTower = () => click(find('commands').querySelector('.bui-tower'));
  const firstFoe = foe();
  attackTower();
  step();
  const first = find('float');
  assert.match(first.textContent,/−[1-9]/);
  assert.equal(firstFoe.querySelector('.bui-HP').title,'HP 0 / 1');
  assert.equal(find('ko'),null);
  step();
  assert.notEqual(find('float'),first);
  assert.match(find('float').textContent,/−[1-9]/);
  assert.equal(find('ko'),null);
  step();
  assert.equal(find('float'),null);
  assert.equal(find('ko'),firstFoe);
  step();
  assert.equal(find('carried'),null);
  assert.equal(foe(),firstFoe);
  drain();
  checkNormal();
  checkSave([lift(),unlift(),lift(),tower()]);
  view.destroy();
  view = mount(true);
  assert.equal(find('wave').textContent,'Wave 2 / 2');
  checkNormal();
  click(find('lift'));
  click(ally(1));
  drain();
  attackTower();
  step();
  const zero = find('float');
  assert.equal(zero.textContent,'0');
  step();
  assert.equal(find('float').textContent,'0');
  assert.notEqual(find('float'),zero);
  drain();
  // p3 can lift the entire tower via its base, but cannot pick the carried ally.
  click(find('lift'));
  assert.ok(ally(1).disabled && ally(2).disabled);
  click(ally(0));
  drain();
  assert.equal(ally(2).querySelector('.bui-tower').textContent,'Tower ×3');
  assert.ok(find('lift').disabled);
  checkSave([lift(),unlift(),lift(),tower(),lift(),tower('p1','e2-1'),lift('p1','p3')]);
  view.destroy();
});
