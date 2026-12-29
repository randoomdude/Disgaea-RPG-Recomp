import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const AudioEngine = require('../../client/audio.js');

const AUDIO_JS_PATH = path.resolve(import.meta.dirname, '../../client/audio.js');

function createFakeGainNode() {
  const ramps = [];
  const sets = [];
  const cancels = [];
  const node = {
    connectedTo: [],
    gain: {
      value: 1,
      setValueAtTime(v, t) {
        this.value = v;
        sets.push({ v, t });
      },
      linearRampToValueAtTime(v, t) {
        ramps.push({ v, t });
      },
      cancelScheduledValues(t) {
        cancels.push(t);
      }
    },
    connect(dest) {
      node.connectedTo.push(dest);
    },
    disconnect() {
      node.disconnected = true;
    },
    ramps,
    sets,
    cancels
  };
  return node;
}

function createFakeBufferSource() {
  const src = {
    buffer: null,
    loop: false,
    loopStart: 0,
    loopEnd: 0,
    playbackRate: { value: 1 },
    startedAt: null,
    stoppedAt: null,
    stopped: false,
    onended: null,
    connectedTo: [],
    connect(dest) {
      src.connectedTo.push(dest);
    },
    disconnect() {
      src.disconnected = true;
    },
    start(when = 0) {
      src.startedAt = when;
    },
    stop(when) {
      src.stopped = true;
      src.stoppedAt = when;
    }
  };
  return src;
}

function createFakeAudioContext({ initialState = 'suspended' } = {}) {
  const gains = [];
  const sources = [];
  const ctx = {
    state: initialState,
    currentTime: 0,
    destination: { kind: 'destination' },
    resumed: 0,
    suspended: 0,
    gains,
    sources,
    createGain() {
      const g = createFakeGainNode();
      gains.push(g);
      return g;
    },
    createBufferSource() {
      const s = createFakeBufferSource();
      sources.push(s);
      return s;
    },
    async resume() {
      ctx.resumed += 1;
      ctx.state = 'running';
    },
    async suspend() {
      ctx.suspended += 1;
      ctx.state = 'suspended';
    },
    async decodeAudioData(arrBuf) {
      const text = arrBuf && arrBuf.byteLength !== undefined
        ? Buffer.from(arrBuf).toString('utf8')
        : '';
      const duration = Number(text) || 10;
      return { duration, tag: text };
    }
  };
  return ctx;
}

function createFakeStorage() {
  const map = new Map();
  return {
    map,
    getItem(k) { return map.has(k) ? map.get(k) : null; },
    setItem(k, v) { map.set(k, String(v)); },
    removeItem(k) { map.delete(k); }
  };
}

function createFakeDocument() {
  const listeners = new Map();
  return {
    hidden: false,
    visibilityState: 'visible',
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      const set = listeners.get(type);
      if (set) set.delete(fn);
    },
    dispatch(type) {
      const set = listeners.get(type);
      if (!set) return;
      for (const fn of [...set]) fn({ type });
    }
  };
}

function makeResponse({ ok = true, status = 200, headers = {}, duration = 30 } = {}) {
  const buf = Buffer.from(String(duration), 'utf8');
  const ab = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
  const headerMap = new Map(
    Object.entries(headers).map(([k, v]) => [k.toLowerCase(), String(v)])
  );
  return {
    ok,
    status,
    headers: {
      get(name) {
        const key = String(name).toLowerCase();
        return headerMap.has(key) ? headerMap.get(key) : null;
      }
    },
    async arrayBuffer() {
      return ab;
    }
  };
}

async function flush() {
  for (let i = 0; i < 6; i++) {
    await Promise.resolve();
  }
}

function setupHarness(overrides = {}) {
  let ctxCreated = 0;
  let ctx = null;
  let now = 1000;
  let rngVal = 0.1;
  const fetches = [];
  const logs = [];
  const storage = overrides.storage || createFakeStorage();
  const documentRef = overrides.documentRef || createFakeDocument();

  const fetchImpl = overrides.fetchFn || (async (url) => {
    fetches.push(url);
    return makeResponse({ duration: 60 });
  });

  AudioEngine.init({
    base: '/assets/audio',
    onStateChange: overrides.onStateChange,
    contextFactory: () => {
      ctxCreated += 1;
      ctx = overrides.context || createFakeAudioContext(overrides.ctxOpts);
      return ctx;
    },
    fetchFn: async (url) => {
      if (overrides.fetchFn) fetches.push(url);
      return fetchImpl(url);
    },
    storage,
    rng: () => rngVal,
    nowFn: () => now,
    documentRef,
    logFn: (...args) => logs.push(args.join(' '))
  });

  return {
    get ctx() { return ctx; },
    get ctxCreated() { return ctxCreated; },
    get now() { return now; },
    set now(v) { now = v; },
    set rng(v) { rngVal = v; },
    fetches,
    logs,
    storage,
    documentRef,
    state: () => AudioEngine.state()
  };
}

describe('AudioEngine', () => {
  it('exposes a frozen public API with zero external http/https URLs', () => {
    assert.equal(Object.isFrozen(AudioEngine), true);
    for (const fn of [
      'init', 'unlock', 'playBgm', 'stopBgm', 'playSe', 'playVoice',
      'setVolume', 'setMuted', 'setPitchWithSpeed', 'setSpeed', 'onEvent', 'state'
    ]) {
      assert.equal(typeof AudioEngine[fn], 'function', `missing ${fn}`);
    }
    const source = fs.readFileSync(AUDIO_JS_PATH, 'utf8');
    assert.equal(/https?:\/\//i.test(source), false, 'found external http/https URL in client/audio.js');
  });

  it('does not create AudioContext before unlock, queues latest BGM, drops pre-unlock SE/voice', async () => {
    const h = setupHarness();
    assert.equal(h.ctxCreated, 0);
    assert.equal(h.state().unlocked, false);

    await AudioEngine.playBgm('bgm_battle01');
    await AudioEngine.playBgm('bgm_battle02', { fade: 0.75 });
    await AudioEngine.playSe('se_tab');
    await AudioEngine.playVoice('battle', '1', 'voice_attack');

    assert.equal(h.ctxCreated, 0);
    assert.equal(h.fetches.length, 0);

    await AudioEngine.unlock();
    await flush();

    assert.equal(h.ctxCreated, 1);
    assert.equal(h.ctx.resumed, 1);
    assert.equal(h.state().unlocked, true);
    assert.equal(h.state().bgm, 'bgm_battle02');
    assert.deepEqual(h.fetches, ['/assets/audio/bgm/bgm_battle02.ogg']);
    assert.equal(h.state().seActive, 0);
    assert.equal(h.state().voiceActive, false);
  });

  it('unlocks on first pointerdown/keydown gesture and handles visibilitychange suspend/resume', async () => {
    const h = setupHarness();
    h.documentRef.dispatch('pointerdown');
    await flush();

    assert.equal(h.ctxCreated, 1);
    assert.equal(h.ctx.state, 'running');

    h.documentRef.hidden = true;
    h.documentRef.visibilityState = 'hidden';
    h.documentRef.dispatch('visibilitychange');
    await flush();
    assert.equal(h.ctx.suspended, 1);
    assert.equal(h.state().suspended, true);

    h.documentRef.hidden = false;
    h.documentRef.visibilityState = 'visible';
    h.documentRef.dispatch('visibilitychange');
    await flush();
    assert.equal(h.ctx.resumed, 2);
    assert.equal(h.state().suspended, false);
  });

  it('skips duplicate same-BGM and fades out on empty or bgm_blank', async () => {
    const h = setupHarness();
    await AudioEngine.unlock();

    await AudioEngine.playBgm('bgm_battle01', { fade: 1.0 });
    await flush();
    assert.equal(h.ctx.sources.length, 1);
    assert.equal(h.fetches.length, 1);

    // Duplicate should be ignored
    await AudioEngine.playBgm('bgm_battle01', { fade: 1.0 });
    await flush();
    assert.equal(h.ctx.sources.length, 1);
    assert.equal(h.fetches.length, 1);

    const bgmSource = h.ctx.sources[0];
    const bgmGain = bgmSource.connectedTo[0];

    await AudioEngine.playBgm('bgm_blank', { fade: 0.5 });
    await flush();
    assert.equal(h.state().bgm, null);
    assert.equal(bgmSource.stopped, true);
    assert.equal(bgmGain.ramps.at(-1).v, 0);
    assert.equal(bgmGain.ramps.at(-1).t, 0.5);

    // Start again and fade out on empty string
    await AudioEngine.playBgm('bgm_battle02', { fade: 0.25 });
    await flush();
    assert.equal(h.state().bgm, 'bgm_battle02');
    await AudioEngine.playBgm('', { fade: 0.4 });
    await flush();
    assert.equal(h.state().bgm, null);
  });

  it('crossfades dual gains with linearRampToValueAtTime', async () => {
    const h = setupHarness();
    await AudioEngine.unlock();

    await AudioEngine.playBgm('bgm_battle01', { fade: 1.0 });
    await flush();
    const srcA = h.ctx.sources[0];
    const gainA = srcA.connectedTo[0];
    assert.deepEqual(gainA.sets[0], { v: 0, t: 0 });
    assert.deepEqual(gainA.ramps[0], { v: 1, t: 1.0 });

    h.ctx.currentTime = 2.0;
    await AudioEngine.playBgm('bgm_boss01', { fade: 1.5 });
    await flush();
    const srcB = h.ctx.sources[1];
    const gainB = srcB.connectedTo[0];

    assert.equal(srcA.stopped, true);
    assert.equal(srcA.stoppedAt, 3.5);
    assert.deepEqual(gainA.ramps.at(-1), { v: 0, t: 3.5 });

    assert.deepEqual(gainB.sets[0], { v: 0, t: 2.0 });
    assert.deepEqual(gainB.ramps[0], { v: 1, t: 3.5 });
  });

  it('applies valid X-Loop-Start/X-Loop-End headers and ignores invalid bounds', async () => {
    const responses = {
      '/assets/audio/bgm/bgm_valid.ogg': makeResponse({
        duration: 120,
        headers: { 'X-Loop-Start': '12.5', 'X-Loop-End': '98.25' }
      }),
      '/assets/audio/bgm/bgm_bad_order.ogg': makeResponse({
        duration: 120,
        headers: { 'X-Loop-Start': '50', 'X-Loop-End': '40' }
      }),
      '/assets/audio/bgm/bgm_over_dur.ogg': makeResponse({
        duration: 60,
        headers: { 'X-Loop-Start': '10', 'X-Loop-End': '90' }
      }),
      '/assets/audio/bgm/bgm_neg.ogg': makeResponse({
        duration: 60,
        headers: { 'X-Loop-Start': '-1', 'X-Loop-End': '30' }
      })
    };

    const h = setupHarness({ fetchFn: async (url) => responses[url] });
    await AudioEngine.unlock();

    await AudioEngine.playBgm('bgm_valid', { fade: 0 });
    await flush();
    assert.equal(h.ctx.sources[0].loop, true);
    assert.equal(h.ctx.sources[0].loopStart, 12.5);
    assert.equal(h.ctx.sources[0].loopEnd, 98.25);

    for (const [idx, name] of ['bgm_bad_order', 'bgm_over_dur', 'bgm_neg'].entries()) {
      await AudioEngine.playBgm(name, { fade: 0 });
      await flush();
      const s = h.ctx.sources[idx + 1];
      assert.equal(s.loop, true);
      assert.equal(s.loopStart, 0, `${name} should ignore invalid loopStart`);
      assert.equal(s.loopEnd, 0, `${name} should ignore invalid loopEnd`);
    }
  });

  it('evicts BGM LRU buffers when exceeding 2 entries', async () => {
    const h = setupHarness();
    await AudioEngine.unlock();

    await AudioEngine.playBgm('bgm_a', { fade: 0 });
    await flush();
    await AudioEngine.playBgm('bgm_b', { fade: 0 });
    await flush();
    // Touch bgm_a so bgm_b becomes LRU
    await AudioEngine.playBgm('bgm_a', { fade: 0 });
    await flush();
    assert.equal(h.fetches.length, 2);

    // Adding bgm_c should evict bgm_b (LRU)
    await AudioEngine.playBgm('bgm_c', { fade: 0 });
    await flush();
    assert.equal(h.fetches.length, 3);

    // bgm_a should still be cached
    await AudioEngine.playBgm('bgm_a', { fade: 0 });
    await flush();
    assert.equal(h.fetches.length, 3);

    // bgm_b should have been evicted and must be re-fetched
    await AudioEngine.playBgm('bgm_b', { fade: 0 });
    await flush();
    assert.equal(h.fetches.length, 4);
    assert.equal(h.fetches[3], '/assets/audio/bgm/bgm_b.ogg');
  });

  it('enforces SE concurrent cap of 8 (oldest stopped first) and 40ms same-cue dedup', async () => {
    const h = setupHarness();
    await AudioEngine.unlock();
    AudioEngine.setSpeed(2);

    // 40ms dedup
    await AudioEngine.playSe('se_click');
    await flush();
    h.now += 20;
    await AudioEngine.playSe('se_click');
    await flush();
    assert.equal(h.ctx.sources.length, 1);

    h.now += 25;
    await AudioEngine.playSe('se_click');
    await flush();
    assert.equal(h.ctx.sources.length, 2);

    // Fill up to 8, then play 9th -> oldest (index 0) stopped
    for (let i = 0; i < 7; i++) {
      h.now += 50;
      await AudioEngine.playSe(`se_fx_${i}`);
      await flush();
    }
    assert.equal(h.state().seActive, 8);
    assert.equal(h.ctx.sources[0].stopped, true);
    assert.equal(h.ctx.sources[1].stopped, false);
    // SE playbackRate stays 1.0 even at 2x speed
    for (const s of h.ctx.sources) {
      assert.equal(s.playbackRate.value, 1.0);
    }
  });

  it('enforces voice exclusivity, 1.5s throttle on voice_damage/voice_turn, and 30% chance on voice_turn', async () => {
    const h = setupHarness();
    await AudioEngine.unlock();

    await AudioEngine.playVoice('battle', '1', 'voice_attack');
    await flush();
    const first = h.ctx.sources[0];
    assert.equal(h.state().voiceActive, true);

    // New voice stops previous
    await AudioEngine.playVoice('battle', '1', 'voice_magic');
    await flush();
    assert.equal(first.stopped, true);
    assert.equal(h.ctx.sources.length, 2);

    // voice_damage throttle
    h.now = 5000;
    await AudioEngine.playVoice('battle', '1', 'voice_damage');
    await flush();
    assert.equal(h.ctx.sources.length, 3);

    h.now = 6000; // only 1s later -> throttled
    await AudioEngine.playVoice('battle', '1', 'voice_damage');
    await flush();
    assert.equal(h.ctx.sources.length, 3);

    h.now = 6500; // exactly 1.5s later -> allowed
    await AudioEngine.playVoice('battle', '1', 'voice_damage');
    await flush();
    assert.equal(h.ctx.sources.length, 4);

    // voice_turn 30% roll + throttle
    h.now = 10000;
    h.rng = 0.5; // >= 0.3 -> dropped
    await AudioEngine.playVoice('battle', '1', 'voice_turn');
    await flush();
    assert.equal(h.ctx.sources.length, 4);

    h.rng = 0.29; // < 0.3 -> plays
    await AudioEngine.playVoice('battle', '1', 'voice_turn');
    await flush();
    assert.equal(h.ctx.sources.length, 5);

    h.now = 11000; // within 1.5s -> throttled
    h.rng = 0.01;
    await AudioEngine.playVoice('battle', '1', 'voice_turn');
    await flush();
    assert.equal(h.ctx.sources.length, 5);

    h.now = 11500; // 1.5s later -> allowed
    h.rng = 0.01;
    await AudioEngine.playVoice('battle', '1', 'voice_turn');
    await flush();
    assert.equal(h.ctx.sources.length, 6);
  });

  it('respects pitchWithSpeed setting at 2x speed', async () => {
    const h = setupHarness();
    await AudioEngine.unlock();

    AudioEngine.setSpeed(2);
    assert.equal(h.state().pitchWithSpeed, false);

    await AudioEngine.playVoice('battle', '1', 'voice_attack');
    await flush();
    assert.equal(h.ctx.sources[0].playbackRate.value, 1.0);

    AudioEngine.setPitchWithSpeed(true);
    assert.equal(h.ctx.sources[0].playbackRate.value, 2.0);

    await AudioEngine.playVoice('battle', '1', 'voice_magic');
    await flush();
    assert.equal(h.ctx.sources[1].playbackRate.value, 2.0);

    AudioEngine.setPitchWithSpeed(false);
    assert.equal(h.ctx.sources[1].playbackRate.value, 1.0);
  });

  it('applies quadratic volumes, mute flags, defaults, and localStorage persistence', async () => {
    const storage = createFakeStorage();
    const h1 = setupHarness({ storage });
    assert.deepEqual(h1.state().volumes, { master: 100, bgm: 60, se: 80, voice: 80 });

    await AudioEngine.unlock();
    // gains order: master, bgm, se, voice
    const [masterG, bgmG, seG, voiceG] = h1.ctx.gains;
    assert.equal(masterG.gain.value, 1.0);
    assert.ok(Math.abs(bgmG.gain.value - 0.36) < 1e-9);
    assert.ok(Math.abs(seG.gain.value - 0.64) < 1e-9);
    assert.ok(Math.abs(voiceG.gain.value - 0.64) < 1e-9);

    AudioEngine.setVolume('bgm', 50);
    AudioEngine.setVolume('se', 150); // clamped to 100
    AudioEngine.setVolume('voice', -10); // clamped to 0
    AudioEngine.setMuted('bgm', true);
    AudioEngine.setPitchWithSpeed(true);

    assert.equal(bgmG.gain.value, 0);
    assert.equal(seG.gain.value, 1.0);
    assert.equal(voiceG.gain.value, 0);

    const saved = JSON.parse(storage.getItem('dgr.audio.v1'));
    assert.deepEqual(saved.volumes, { master: 100, bgm: 50, se: 100, voice: 0 });
    assert.deepEqual(saved.muted, { master: false, bgm: true, se: false, voice: false });
    assert.equal(saved.pitchWithSpeed, true);

    // Reload from same storage
    const h2 = setupHarness({ storage });
    assert.deepEqual(h2.state().volumes, { master: 100, bgm: 50, se: 100, voice: 0 });
    assert.deepEqual(h2.state().muted, { master: false, bgm: true, se: false, voice: false });
    assert.equal(h2.state().pitchWithSpeed, true);
  });

  it('uses fallback BGM on non-2xx and logs failures at most once per URL', async () => {
    const h = setupHarness({
      fetchFn: async (url) => {
        if (url.includes('bgm_missing')) return makeResponse({ ok: false, status: 404 });
        return makeResponse({ duration: 60 });
      }
    });
    await AudioEngine.unlock();

    await AudioEngine.playBgm('bgm_missing', { fade: 0, fallback: 'bgm_boss01' });
    await flush();
    assert.equal(h.state().bgm, 'bgm_boss01');
    assert.equal(h.logs.length, 1);

    // Calling failing URL again must not log a second time
    await AudioEngine.playBgm('bgm_missing', { fade: 0 });
    await flush();
    assert.equal(h.logs.length, 1);

    // SE 404 logs once per URL
    await AudioEngine.playSe('bgm_missing');
    await flush();
    assert.equal(h.logs.length, 2);
  });

  it('rejects invalid slugs and voice kinds without fetching', async () => {
    const h = setupHarness();
    await AudioEngine.unlock();

    await AudioEngine.playBgm('../etc/passwd');
    await AudioEngine.playBgm('bgm with spaces');
    await AudioEngine.playSe('se/../../bad');
    await AudioEngine.playVoice('invalid', '1', 'voice_attack');
    await AudioEngine.playVoice('battle', '../1', 'voice_attack');
    await AudioEngine.playVoice('battle', '1', 'bad-cue!');
    await flush();

    assert.equal(h.fetches.length, 0);
  });

  it('maps battle events in onEvent per §3.9', async () => {
    const h = setupHarness();
    await AudioEngine.unlock();
    h.rng = 0.05;

    const unitsByUid = {
      p1: { uid: 'p1', side: 'P', m_character_id: 1, maxHp: 1000 },
      p2: { uid: 'p2', side: 'P', voice_dir: '172_1', maxHp: 500 },
      e1: { uid: 'e1', side: 'E', m_character_id: 30009, maxHp: 2000 }
    };
    const ctx = {
      unitsByUid,
      party: [unitsByUid.p1, unitsByUid.p2],
      stage: { bgm: 'bgm_stage01', boss_bgm: 'bgm_boss02' }
    };

    AudioEngine.onEvent({ t: 'battle_start' }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/bgm/bgm_stage01.ogg'));

    // Non-first wave -> jingle_wave
    AudioEngine.onEvent({ t: 'wave_start', wave: 2, boss: false }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/se/jingle_wave.ogg'));

    // Boss wave -> jingle_boss + boss BGM
    AudioEngine.onEvent({ t: 'wave_start', wave: 3, boss: true }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/se/jingle_boss.ogg'));
    assert.ok(h.fetches.includes('/assets/audio/bgm/bgm_boss02.ogg'));

    // Normal attack -> voice_attack + se_a_0100
    AudioEngine.onEvent({ t: 'command', actor: 'p1', kind: 'attack', commandId: null }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/voice/battle/1/voice_attack.ogg'));
    assert.ok(h.fetches.includes('/assets/audio/se/se_a_0100.ogg'));

    // Magic -> voice_magic
    AudioEngine.onEvent({ t: 'command', actor: 'p1', kind: 'skill', commandId: 2001, category: 2 }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/voice/battle/1/voice_magic.ogg'));

    // Unique skill slot 2 -> voice_sp02
    AudioEngine.onEvent({ t: 'command', actor: 'p2', kind: 'skill', commandId: 3001, category: 3, slot: 2 }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/voice/battle/172_1/voice_sp02.ogg'));

    // Unique skill without slot 1..4 -> voice_h_attack
    AudioEngine.onEvent({ t: 'command', actor: 'p1', kind: 'skill', commandId: 3002, category: 3 }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/voice/battle/1/voice_h_attack.ogg'));

    // Heal -> voice_recover
    AudioEngine.onEvent({ t: 'heal', actor: 'p1', dst: 'p2', amount: 200 }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/voice/battle/1/voice_recover.ogg'));

    // Damage < 10% ignored, >= 10% triggers voice_damage
    AudioEngine.onEvent({ t: 'damage', dst: 'p1', amount: 50 }, ctx);
    await flush();
    assert.equal(h.fetches.includes('/assets/audio/voice/battle/1/voice_damage.ogg'), false);

    AudioEngine.onEvent({ t: 'damage', dst: 'p1', amount: 100 }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/voice/battle/1/voice_damage.ogg'));

    // KO -> voice_dead
    AudioEngine.onEvent({ t: 'ko', uid: 'p2' }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/voice/battle/172_1/voice_dead.ogg'));

    // Turn start -> voice_turn (rng is 0.05 < 0.3)
    AudioEngine.onEvent({ t: 'turn_start', actor: 'p1' }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/voice/battle/1/voice_turn.ogg'));

    // Victory pose -> voice_glad
    AudioEngine.onEvent({ t: 'victory_pose' }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/voice/battle/1/voice_glad.ogg'));

    // Result win + jingles
    AudioEngine.onEvent({ t: 'end', result: 2 }, { ...ctx, playResultBgm: true, levelUp: true, rankUp: true, missionClear: true });
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/se/jingle_win.ogg'));
    assert.ok(h.fetches.includes('/assets/audio/bgm/bgm_battle_result.ogg'));
    assert.ok(h.fetches.includes('/assets/audio/se/jingle_level_up.ogg'));
    assert.ok(h.fetches.includes('/assets/audio/se/jingle_rank_up.ogg'));
    assert.ok(h.fetches.includes('/assets/audio/se/jingle_mission.ogg'));

    // Result lose
    AudioEngine.onEvent({ t: 'end', result: 1 }, ctx);
    await flush();
    assert.ok(h.fetches.includes('/assets/audio/se/jingle_lose.ogg'));
  });
});

it('keeps gesture retries until resume resolves in running state and notifies once', async () => {
  const context = createFakeAudioContext(), changes = [];
  const h = setupHarness({context, onStateChange: st => changes.push(st.unlocked)});
  context.resume = async () => { throw new Error('blocked'); };
  assert.equal(await AudioEngine.unlock(), false);
  context.resume = async () => {};
  assert.equal(await AudioEngine.unlock(), false);
  assert.equal(h.state().unlocked, false);
  assert.deepEqual(changes, []);
  let finish;
  context.resume = () => new Promise(resolve => { finish = resolve; });
  h.documentRef.dispatch('keydown');
  context.state = 'running';
  assert.equal(h.state().unlocked, false);
  finish();
  await flush();
  assert.equal(h.state().unlocked, true);
  assert.deepEqual(changes, [true]);
});

it('requesting the active BGM cancels a different in-flight track', async () => {
  let finish;
  const h = setupHarness({fetchFn: url => url.endsWith('/bgm_b.ogg')
    ? new Promise(resolve => { finish = resolve; }) : makeResponse()});
  await AudioEngine.unlock();
  await AudioEngine.playBgm('bgm_a');
  const loading = AudioEngine.playBgm('bgm_b');
  await flush();
  await AudioEngine.playBgm('bgm_a');
  finish(makeResponse());
  assert.equal(await loading, false);
  assert.equal(h.state().bgm, 'bgm_a');
});

it('Guard dispatches neither attack voice nor attack sound', async () => {
  const h = setupHarness();
  await AudioEngine.unlock();
  AudioEngine.onEvent({t:'command', actor:'p1', kind:'guard', commandId:null},
    {unitsByUid:{p1:{uid:'p1',side:'P',voice_dir:'172_1'}}});
  await flush();
  assert.deepEqual(h.fetches, []);
});

it('Tower Attack plays the attack sound and the base player’s voice when available', async () => {
  const h = setupHarness();
  await AudioEngine.unlock();
  const ctx = {unitsByUid:{p1:{side:'P',voice_dir:'172_1'}, p2:{side:'P'}, e1:{side:'E',voice_dir:'9'}}};
  const tower = actor => AudioEngine.onEvent({t:'command', actor, kind:'tower', commandId:null}, ctx);
  tower('e1');
  await flush();
  assert.deepEqual(h.fetches, []);
  tower('p2');
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(h.fetches, ['/assets/audio/se/se_a_0100.ogg']);
  h.now += 100;
  tower('p1');
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(h.fetches, ['/assets/audio/se/se_a_0100.ogg', '/assets/audio/voice/battle/172_1/voice_attack.ogg']);
  assert.equal(h.ctx.sources.length, 3);
});

it('Lift, Put Down and automatic tower dissolution stay silent', async () => {
  const h = setupHarness();
  await AudioEngine.unlock();
  const ctx = {unitsByUid:{p1:{side:'P',voice_dir:'172_1'}}};
  for (const event of [
    {t:'command',actor:'p1',kind:'lift',commandId:null},
    {t:'lift',actor:'p1',target:'p2',stack:['p1','p2']},
    {t:'command',actor:'p1',kind:'unlift',commandId:null},
    ...['unlift','wave','base_ko'].map(reason => ({t:'tower_dissolve',base:'p1',reason}))
  ]) AudioEngine.onEvent(event, ctx);
  await flush();
  assert.deepEqual(h.fetches, []);
  assert.equal(h.ctx.sources.length, 0);
});
