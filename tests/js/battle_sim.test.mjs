import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import BattleSim from '../../client/battle_sim.js';

const source = readFileSync(new URL('../../client/battle_sim.js', import.meta.url), 'utf8');
const fixture = JSON.parse(readFileSync(new URL('./fixtures/sim_fixtures.json', import.meta.url)));
const payload = () => structuredClone(fixture);
const create = (p = payload(), rules = {}) => BattleSim.create(p, {rules});
const attack = (actor = 'p1',target = 'e1-1') => ({actor,type:'attack',target});
const guard = (actor = 'p1') => ({actor,type:'guard'});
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

test('100 seeded scripts replay deterministically, including repeated calls to Auto', () => {
  const p = payload(), initial = structuredClone(p);
  for (let seed = 0; seed < 100; seed++) {
    const sim = BattleSim.create(p,{seed}), actions = [];
    const rng = [seed+1,seed+2,seed+3,seed+4];
    while (!sim.state.result) {
      const {actor,options} = sim.pending();
      const choice = BattleSim.roll(rng);
      const action = choice < 0.2 ? guard(actor) :
        choice < 0.55 && options.some(o => o.commandId === 3300091 && o.usable) ? skill() : sim.autoAction();
      actions.push(action);
      sim.act(action);
    }
    const replay = BattleSim.replay(p,seed,actions);
    assert.equal(BattleSim.hash(sim.state),BattleSim.hash(replay.state),'seed ' + seed);
    assert.deepEqual(sim.state,JSON.parse(JSON.stringify(sim.state)));
  }
  assert.deepEqual(p,initial);
});

test('xoshiro128** vector, zero seed and mid-battle resume from serialized actions', () => {
  const rng = [1,2,3,4];
  assert.equal(BattleSim.roll(rng),11520 / 4294967296);
  assert.deepEqual(rng,[7,0,1026,12288]);
  const p = payload(), sim = BattleSim.create(p,{seed:0});
  assert.ok(sim.state.rng.some(Boolean));
  const actions = [skill(),attack('p2'),guard()];
  actions.forEach(a => sim.act(a));
  const replay = BattleSim.replay(p,0,JSON.parse(JSON.stringify(actions)));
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
  const sim = create(p);
  assert.deepEqual(sim.state.log.filter(e => e.t === 'turn_start').map(e => e.actor),['e1-1','p1']);
  assert.equal(sim.unit('p2').pos,500);
  assert.equal(sim.unit('e1-1').pos,166.666667);
  p.party[1].is_first_strike = true;
  assert.equal(create(p).pending().actor,'p2');
});

test('R-D1 fixed rolls, crit, elemental weakness/immunity, weights and guard', () => {
  const sim = create(), [src,,dst] = sim.state.units;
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
  const sim = create(p,{varianceMin:1,varianceRange:0});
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
    {sub_min:[0,0,2,2],attr:1}));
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
  const run = create(), [actor,ally,foe] = run.state.units;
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
  const sim = create(p), [a,b,e] = sim.state.units;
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
  const sim = create(payload(),{varianceMin:1,varianceRange:0});
  for (const u of sim.state.units) u.critRate = 0;
  const events = sim.act({...attack(),type:'team',partners:['p2']});
  assert.deepEqual(events.filter(e => e.t === 'damage' && e.src !== 'e1-1').map(e => e.amount),[55,72]);
  assert.ok(events.some(e => e.t === 'gauge' && e.uid === 'p2' && e.delta === -300));
  const s = create();
  s.act(guard());
  const [a,,e] = s.state.units;
  assert.deepEqual([a.guard,a.pos,a.sp],[true,300,40]);
  assert.equal(s.calcDamage(e,a,{expected:true}).total,27);
  s.act(attack('p2'));
  assert.equal(a.guard,false);
  const off = create(payload(),{enableGuard:false,enableTeamAttack:false});
  assert.ok(!off.pending().options.some(o => ['team','guard'].includes(o.type)));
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
      rules_version:'p3.1',seed:p.session.seed,actions:1,turns:1,finish_type:'win',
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
  const sim = create(p);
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
  const sim = create(p);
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
  const sim = engine.create(p,{rules:{varianceMin:1,varianceRange:0,guardFactor:0.25}});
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
  for (const corrupt of [{seed:0},{rules_version:'old'},{payload_hash:'bad'},{state_hash:'bad'},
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
