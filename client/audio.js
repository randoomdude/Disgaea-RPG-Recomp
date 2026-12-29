(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.AudioEngine = factory();
  }
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var STORAGE_KEY = 'dgr.audio.v1';
  var SLUG_RE = /^[a-z0-9_]{1,64}$/i;
  var VALID_BUSES = ['master', 'bgm', 'se', 'voice'];
  var VALID_VOICE_KINDS = ['battle', 'story', 'common', 'preview'];
  var BGM_LRU_MAX = 2;
  var SE_LRU_MAX = 64;
  var VOICE_LRU_MAX = 32;
  var SE_MAX_CONCURRENT = 8;
  var SE_DEDUP_MS = 40;
  var VOICE_THROTTLE_MS = 1500;
  var TURN_VOICE_CHANCE = 0.3;

  var DEFAULT_VOLUMES = {
    master: 100,
    bgm: 60,
    se: 80,
    voice: 80
  };

  var DEFAULT_MUTED = {
    master: false,
    bgm: false,
    se: false,
    voice: false
  };

  // Module state
  var baseUrl = '/assets/audio';
  var contextFactory = defaultContextFactory;
  var fetchFn = defaultFetchFn;
  var storageRef = null;
  var rngFn = Math.random;
  var nowFn = function () { return Date.now(); };
  var documentRef = null;
  var logFn = defaultLogFn;

  var audioCtx = null;
  var buses = null;
  var unlocked = false;
  var onStateChange = null;
  var autoSuspended = false;

  var volumes = cloneObj(DEFAULT_VOLUMES);
  var muted = cloneObj(DEFAULT_MUTED);
  var speed = 1;
  var pitchWithSpeed = false;

  var pendingBgm = null;
  var activeBgm = null;
  var currentBgmName = null;
  var bgmRequestId = 0;

  var seVoices = [];
  var lastSeTime = new Map();

  var activeVoice = null;
  var voiceRequestId = 0;
  var lastVoiceThrottle = new Map();

  var bgmCache = new Map();
  var seCache = new Map();
  var voiceCache = new Map();
  var loggedUrls = new Set();

  var gestureCleanup = null;
  var visibilityCleanup = null;

  function cloneObj(src) {
    var out = {};
    var keys = Object.keys(src);
    for (var i = 0; i < keys.length; i++) {
      out[keys[i]] = src[keys[i]];
    }
    return out;
  }

  function defaultContextFactory() {
    var g = typeof globalThis !== 'undefined' ? globalThis : (typeof window !== 'undefined' ? window : null);
    if (!g) return null;
    var Ctor = g.AudioContext || g.webkitAudioContext;
    if (typeof Ctor !== 'function') return null;
    return new Ctor();
  }

  function defaultFetchFn() {
    if (typeof fetch === 'function') {
      return fetch.apply(globalThis, arguments);
    }
    return Promise.reject(new Error('fetch unavailable'));
  }

  function defaultStorage() {
    try {
      if (typeof localStorage !== 'undefined' && localStorage) {
        return localStorage;
      }
    } catch (_) {
      // Storage may throw SecurityError in restricted contexts
    }
    return null;
  }

  function defaultLogFn() {
    if (typeof console !== 'undefined' && typeof console.debug === 'function') {
      console.debug.apply(console, arguments);
    }
  }

  function isValidSlug(value) {
    return typeof value === 'string' && SLUG_RE.test(value);
  }

  function clamp(value, min, max) {
    if (!Number.isFinite(value)) return min;
    if (value < min) return min;
    if (value > max) return max;
    return value;
  }

  function toGain(vol, isMuted) {
    if (isMuted) return 0;
    var ratio = clamp(vol, 0, 100) / 100;
    return ratio * ratio;
  }

  function logOnce(url, reason) {
    if (loggedUrls.has(url)) return;
    loggedUrls.add(url);
    try {
      logFn('[AudioEngine] ' + reason + ': ' + url);
    } catch (_) {
      // Never throw from logging
    }
  }

  function lruGet(cache, key) {
    if (!cache.has(key)) return undefined;
    var val = cache.get(key);
    cache.delete(key);
    cache.set(key, val);
    return val;
  }

  function lruSet(cache, key, value, maxSize) {
    if (cache.has(key)) {
      cache.delete(key);
    } else if (cache.size >= maxSize) {
      var oldest = cache.keys().next().value;
      cache.delete(oldest);
    }
    cache.set(key, value);
  }

  function readHeader(headers, name) {
    if (!headers) return null;
    if (typeof headers.get === 'function') {
      return headers.get(name);
    }
    var lower = name.toLowerCase();
    var keys = Object.keys(headers);
    for (var i = 0; i < keys.length; i++) {
      if (keys[i].toLowerCase() === lower) {
        return headers[keys[i]];
      }
    }
    return null;
  }

  function parseLoopHeaders(headers, duration) {
    var rawStart = readHeader(headers, 'X-Loop-Start');
    var rawEnd = readHeader(headers, 'X-Loop-End');
    if (rawStart === null || rawEnd === null || rawStart === '' || rawEnd === '') {
      return null;
    }
    var start = Number(rawStart);
    var end = Number(rawEnd);
    if (!Number.isFinite(start) || !Number.isFinite(end) || !Number.isFinite(duration)) {
      return null;
    }
    if (start >= 0 && start < end && end <= duration) {
      return { start: start, end: end };
    }
    return null;
  }

  function loadSettings() {
    volumes = cloneObj(DEFAULT_VOLUMES);
    muted = cloneObj(DEFAULT_MUTED);
    pitchWithSpeed = false;
    if (!storageRef || typeof storageRef.getItem !== 'function') return;
    try {
      var raw = storageRef.getItem(STORAGE_KEY);
      if (!raw) return;
      var data = JSON.parse(raw);
      if (!data || typeof data !== 'object') return;
      if (data.volumes && typeof data.volumes === 'object') {
        for (var i = 0; i < VALID_BUSES.length; i++) {
          var vb = VALID_BUSES[i];
          if (typeof data.volumes[vb] === 'number' && Number.isFinite(data.volumes[vb])) {
            volumes[vb] = clamp(data.volumes[vb], 0, 100);
          }
        }
      }
      if (data.muted && typeof data.muted === 'object') {
        for (var j = 0; j < VALID_BUSES.length; j++) {
          var mb = VALID_BUSES[j];
          if (typeof data.muted[mb] === 'boolean') {
            muted[mb] = data.muted[mb];
          }
        }
      }
      if (typeof data.pitchWithSpeed === 'boolean') {
        pitchWithSpeed = data.pitchWithSpeed;
      }
    } catch (_) {
      // Ignore corrupt storage data
    }
  }

  function saveSettings() {
    if (!storageRef || typeof storageRef.setItem !== 'function') return;
    try {
      storageRef.setItem(STORAGE_KEY, JSON.stringify({
        volumes: cloneObj(volumes),
        muted: cloneObj(muted),
        pitchWithSpeed: pitchWithSpeed
      }));
    } catch (_) {
      // Ignore quota / security errors
    }
  }

  function applyBusGain(bus) {
    if (!buses || !buses[bus] || !buses[bus].gain) return;
    var g = toGain(volumes[bus], muted[bus]);
    if (audioCtx && typeof buses[bus].gain.setValueAtTime === 'function') {
      buses[bus].gain.setValueAtTime(g, audioCtx.currentTime);
    } else {
      buses[bus].gain.value = g;
    }
  }

  function detachListeners() {
    if (gestureCleanup) {
      gestureCleanup();
      gestureCleanup = null;
    }
    if (visibilityCleanup) {
      visibilityCleanup();
      visibilityCleanup = null;
    }
  }

  function attachListeners() {
    if (!documentRef || typeof documentRef.addEventListener !== 'function') return;

    var onGesture = function () {
      unlock();
    };
    documentRef.addEventListener('pointerdown', onGesture, true);
    documentRef.addEventListener('keydown', onGesture, true);
    gestureCleanup = function () {
      if (typeof documentRef.removeEventListener === 'function') {
        documentRef.removeEventListener('pointerdown', onGesture, true);
        documentRef.removeEventListener('keydown', onGesture, true);
      }
    };

    var onVisibility = function () {
      if (!audioCtx || !unlocked) return;
      var hidden = Boolean(documentRef.hidden || documentRef.visibilityState === 'hidden');
      if (hidden) {
        if (audioCtx.state === 'running' && typeof audioCtx.suspend === 'function') {
          autoSuspended = true;
          try {
            var sp = audioCtx.suspend();
            if (sp && typeof sp.catch === 'function') sp.catch(function () {});
          } catch (_) {}
        }
      } else if (autoSuspended) {
        autoSuspended = false;
        if (audioCtx.state === 'suspended' && typeof audioCtx.resume === 'function') {
          try {
            var rp = audioCtx.resume();
            if (rp && typeof rp.catch === 'function') rp.catch(function () {});
          } catch (_) {}
        }
      }
    };
    documentRef.addEventListener('visibilitychange', onVisibility);
    visibilityCleanup = function () {
      if (typeof documentRef.removeEventListener === 'function') {
        documentRef.removeEventListener('visibilitychange', onVisibility);
      }
    };
  }

  function stopSourceSafely(source, when) {
    if (!source) return;
    try {
      if (typeof source.stop === 'function') {
        if (typeof when === 'number') {
          source.stop(when);
        } else {
          source.stop();
        }
      }
    } catch (_) {
      // Source may already be stopped
    }
  }

  function disconnectSafely(node) {
    if (!node) return;
    try {
      if (typeof node.disconnect === 'function') {
        node.disconnect();
      }
    } catch (_) {}
  }

  function fadeOutAndStopBgm(entry, fadeSec) {
    if (!entry) return;
    var now = audioCtx ? audioCtx.currentTime : 0;
    var d = Math.max(0, Number.isFinite(fadeSec) ? fadeSec : 0.5);
    var gainParam = entry.gain && entry.gain.gain;
    if (gainParam) {
      var cur = typeof gainParam.value === 'number' ? gainParam.value : 1;
      if (typeof gainParam.cancelScheduledValues === 'function') {
        gainParam.cancelScheduledValues(now);
      }
      if (typeof gainParam.setValueAtTime === 'function') {
        gainParam.setValueAtTime(cur, now);
      }
      if (typeof gainParam.linearRampToValueAtTime === 'function') {
        gainParam.linearRampToValueAtTime(0, now + d);
      } else {
        gainParam.value = 0;
      }
    }
    stopSourceSafely(entry.source, d > 0 ? now + d : now);
    if (entry.source && typeof entry.source.onended !== 'undefined') {
      entry.source.onended = function () {
        disconnectSafely(entry.source);
        disconnectSafely(entry.gain);
      };
    }
  }

  function init(opts) {
    var options = opts || {};
    detachListeners();
    onStateChange = typeof options.onStateChange === 'function' ? options.onStateChange : null;

    if (activeBgm) {
      stopSourceSafely(activeBgm.source);
      disconnectSafely(activeBgm.source);
      disconnectSafely(activeBgm.gain);
      activeBgm = null;
    }
    for (var i = 0; i < seVoices.length; i++) {
      stopSourceSafely(seVoices[i].source);
      disconnectSafely(seVoices[i].source);
    }
    seVoices = [];
    if (activeVoice) {
      stopSourceSafely(activeVoice.source);
      disconnectSafely(activeVoice.source);
      activeVoice = null;
    }

    audioCtx = null;
    buses = null;
    unlocked = false;
    autoSuspended = false;
    pendingBgm = null;
    currentBgmName = null;
    bgmRequestId += 1;
    voiceRequestId += 1;
    lastSeTime.clear();
    lastVoiceThrottle.clear();
    bgmCache.clear();
    seCache.clear();
    voiceCache.clear();
    loggedUrls.clear();
    speed = 1;

    baseUrl = typeof options.base === 'string' && options.base.length > 0
      ? options.base.replace(/\/+$/, '')
      : '/assets/audio';
    contextFactory = typeof options.contextFactory === 'function'
      ? options.contextFactory
      : defaultContextFactory;
    fetchFn = typeof options.fetchFn === 'function'
      ? options.fetchFn
      : defaultFetchFn;
    storageRef = options.storage !== undefined ? options.storage : defaultStorage();
    rngFn = typeof options.rng === 'function' ? options.rng : Math.random;
    nowFn = typeof options.nowFn === 'function' ? options.nowFn : function () { return Date.now(); };
    documentRef = options.documentRef !== undefined
      ? options.documentRef
      : (typeof document !== 'undefined' ? document : null);
    logFn = typeof options.logFn === 'function' ? options.logFn : defaultLogFn;

    loadSettings();
    attachListeners();
  }

  function ensureGraph() {
    if (!audioCtx) {
      try {
        audioCtx = contextFactory();
      } catch (_) {
        audioCtx = null;
      }
      if (!audioCtx) return false;
      buses = {
        master: audioCtx.createGain(),
        bgm: audioCtx.createGain(),
        se: audioCtx.createGain(),
        voice: audioCtx.createGain()
      };
      buses.bgm.connect(buses.master);
      buses.se.connect(buses.master);
      buses.voice.connect(buses.master);
      buses.master.connect(audioCtx.destination);
      for (var i = 0; i < VALID_BUSES.length; i++) {
        applyBusGain(VALID_BUSES[i]);
      }
    }
    return true;
  }

  async function unlock() {
    if (!ensureGraph()) return false;
    var ctx = audioCtx;
    try {
      if (ctx.state !== 'running') await ctx.resume();
    } catch (_) {
      return false;
    }
    if (ctx !== audioCtx || ctx.state !== 'running') return false;
    if (unlocked) return true;
    unlocked = true;
    autoSuspended = false;
    if (gestureCleanup) {
      gestureCleanup();
      gestureCleanup = null;
    }
    if (onStateChange) onStateChange(state());
    if (pendingBgm) {
      var queued = pendingBgm;
      pendingBgm = null;
      await playBgm(queued.name, queued.opts);
    }
    return true;
  }

  function fetchAndDecode(url, cache, cacheKey, maxCacheSize, captureLoop) {
    var cached = lruGet(cache, cacheKey);
    if (cached) {
      return Promise.resolve({ ok: true, buffer: cached.buffer, loop: cached.loop });
    }
    return Promise.resolve()
      .then(function () { return fetchFn(url); })
      .then(function (resp) {
        if (!resp || !resp.ok) {
          var status = resp && typeof resp.status === 'number' ? resp.status : 'error';
          logOnce(url, 'HTTP ' + status);
          return { ok: false };
        }
        var headers = resp.headers || null;
        return Promise.resolve(resp.arrayBuffer()).then(function (arrBuf) {
          if (!audioCtx) return { ok: false };
          return Promise.resolve(audioCtx.decodeAudioData(arrBuf)).then(function (audioBuf) {
            var loop = captureLoop ? parseLoopHeaders(headers, audioBuf.duration) : null;
            lruSet(cache, cacheKey, { buffer: audioBuf, loop: loop }, maxCacheSize);
            return { ok: true, buffer: audioBuf, loop: loop };
          });
        });
      })
      .catch(function (err) {
        logOnce(url, err && err.message ? err.message : 'decode/fetch error');
        return { ok: false };
      });
  }

  function playBgm(name, opts) {
    var options = opts || {};
    var fade = typeof options.fade === 'number' && Number.isFinite(options.fade)
      ? Math.max(0, options.fade)
      : 1.0;
    var fallback = options.fallback;

    var trimmed = typeof name === 'string' ? name.trim() : '';
    if (trimmed === '' || trimmed === 'bgm_blank') {
      if (!unlocked || !audioCtx) {
        pendingBgm = null;
        currentBgmName = null;
        return Promise.resolve(false);
      }
      return stopBgm(fade);
    }

    if (!isValidSlug(trimmed)) {
      return Promise.resolve(false);
    }

    var reqId = ++bgmRequestId;
    if (unlocked && audioCtx && trimmed === currentBgmName && activeBgm !== null) {
      return Promise.resolve(false);
    }

    if (!unlocked || !audioCtx) {
      pendingBgm = { name: trimmed, opts: { fade: fade, fallback: fallback } };
      return Promise.resolve(false);
    }

    var primaryUrl = baseUrl + '/bgm/' + trimmed + '.ogg';

    return fetchAndDecode(primaryUrl, bgmCache, trimmed, BGM_LRU_MAX, true).then(function (res) {
      if (reqId !== bgmRequestId) return false;
      if (!res.ok) {
        if (fallback && isValidSlug(fallback) && fallback !== trimmed && fallback !== 'bgm_blank') {
          var fbUrl = baseUrl + '/bgm/' + fallback + '.ogg';
          return fetchAndDecode(fbUrl, bgmCache, fallback, BGM_LRU_MAX, true).then(function (fbRes) {
            if (reqId !== bgmRequestId || !fbRes.ok) return false;
            return startBgmBuffer(fallback, fbRes.buffer, fbRes.loop, fade);
          });
        }
        return false;
      }
      return startBgmBuffer(trimmed, res.buffer, res.loop, fade);
    });
  }

  function startBgmBuffer(name, buffer, loop, fade) {
    if (!audioCtx || !buses) return false;
    var now = audioCtx.currentTime;
    var d = Math.max(0, Number.isFinite(fade) ? fade : 1.0);

    var prev = activeBgm;
    if (prev) {
      fadeOutAndStopBgm(prev, d);
    }

    var source = audioCtx.createBufferSource();
    source.buffer = buffer;
    source.loop = true;
    if (loop) {
      source.loopStart = loop.start;
      source.loopEnd = loop.end;
    }

    var gainNode = audioCtx.createGain();
    var gainParam = gainNode.gain;
    if (d > 0) {
      if (typeof gainParam.setValueAtTime === 'function') {
        gainParam.setValueAtTime(0, now);
      } else {
        gainParam.value = 0;
      }
      if (typeof gainParam.linearRampToValueAtTime === 'function') {
        gainParam.linearRampToValueAtTime(1, now + d);
      } else {
        gainParam.value = 1;
      }
    } else {
      if (typeof gainParam.setValueAtTime === 'function') {
        gainParam.setValueAtTime(1, now);
      } else {
        gainParam.value = 1;
      }
    }

    source.connect(gainNode);
    gainNode.connect(buses.bgm);
    source.start(now);

    activeBgm = {
      name: name,
      source: source,
      gain: gainNode
    };
    currentBgmName = name;
    return true;
  }

  function stopBgm(fade) {
    var d = typeof fade === 'number' && Number.isFinite(fade) ? Math.max(0, fade) : 0.5;
    bgmRequestId += 1;
    pendingBgm = null;
    if (activeBgm) {
      var old = activeBgm;
      activeBgm = null;
      currentBgmName = null;
      fadeOutAndStopBgm(old, d);
    } else {
      currentBgmName = null;
    }
    return Promise.resolve(true);
  }

  function playSe(cue) {
    if (!unlocked || !audioCtx || !buses) return Promise.resolve(false);
    if (!isValidSlug(cue)) return Promise.resolve(false);

    var nowMs = nowFn();
    var last = lastSeTime.get(cue);
    if (typeof last === 'number' && (nowMs - last) < SE_DEDUP_MS) {
      return Promise.resolve(false);
    }
    lastSeTime.set(cue, nowMs);

    var url = baseUrl + '/se/' + cue + '.ogg';
    return fetchAndDecode(url, seCache, cue, SE_LRU_MAX, false).then(function (res) {
      if (!res.ok || !audioCtx || !buses) return false;

      while (seVoices.length >= SE_MAX_CONCURRENT) {
        var oldest = seVoices.shift();
        stopSourceSafely(oldest.source);
        disconnectSafely(oldest.source);
      }

      var source = audioCtx.createBufferSource();
      source.buffer = res.buffer;
      if (source.playbackRate) {
        source.playbackRate.value = 1.0;
      }
      source.connect(buses.se);

      var voiceEntry = { cue: cue, source: source };
      seVoices.push(voiceEntry);

      source.onended = function () {
        var idx = seVoices.indexOf(voiceEntry);
        if (idx !== -1) seVoices.splice(idx, 1);
        disconnectSafely(source);
      };

      source.start(audioCtx.currentTime);
      return true;
    });
  }

  function playVoice(kind, dir, cue) {
    if (!unlocked || !audioCtx || !buses) return Promise.resolve(false);
    if (VALID_VOICE_KINDS.indexOf(kind) === -1) return Promise.resolve(false);
    if (!isValidSlug(cue)) return Promise.resolve(false);

    var dirStr = dir === null || dir === undefined ? '' : String(dir);
    if (kind !== 'common' && !isValidSlug(dirStr)) {
      return Promise.resolve(false);
    }

    var nowMs = nowFn();
    if (cue === 'voice_damage') {
      var lastDmg = lastVoiceThrottle.get('voice_damage');
      if (typeof lastDmg === 'number' && (nowMs - lastDmg) < VOICE_THROTTLE_MS) {
        return Promise.resolve(false);
      }
      lastVoiceThrottle.set('voice_damage', nowMs);
    } else if (cue === 'voice_turn') {
      var lastTurn = lastVoiceThrottle.get('voice_turn');
      if (typeof lastTurn === 'number' && (nowMs - lastTurn) < VOICE_THROTTLE_MS) {
        return Promise.resolve(false);
      }
      if (rngFn() >= TURN_VOICE_CHANCE) {
        return Promise.resolve(false);
      }
      lastVoiceThrottle.set('voice_turn', nowMs);
    }

    var url = kind === 'common'
      ? baseUrl + '/voice/common/' + cue + '.ogg'
      : baseUrl + '/voice/' + kind + '/' + dirStr + '/' + cue + '.ogg';
    var cacheKey = kind + ':' + dirStr + ':' + cue;

    var reqId = ++voiceRequestId;
    return fetchAndDecode(url, voiceCache, cacheKey, VOICE_LRU_MAX, false).then(function (res) {
      if (reqId !== voiceRequestId || !res.ok || !audioCtx || !buses) return false;

      if (activeVoice) {
        stopSourceSafely(activeVoice.source);
        disconnectSafely(activeVoice.source);
        activeVoice = null;
      }

      var source = audioCtx.createBufferSource();
      source.buffer = res.buffer;
      if (source.playbackRate) {
        source.playbackRate.value = pitchWithSpeed ? speed : 1.0;
      }
      source.connect(buses.voice);

      var entry = { kind: kind, dir: dirStr, cue: cue, source: source };
      activeVoice = entry;

      source.onended = function () {
        if (activeVoice === entry) {
          activeVoice = null;
        }
        disconnectSafely(source);
      };

      source.start(audioCtx.currentTime);
      return true;
    });
  }

  function setVolume(bus, v) {
    if (VALID_BUSES.indexOf(bus) === -1) return;
    if (typeof v !== 'number' || !Number.isFinite(v)) return;
    volumes[bus] = clamp(v, 0, 100);
    applyBusGain(bus);
    saveSettings();
  }

  function setMuted(bus, bool) {
    if (VALID_BUSES.indexOf(bus) === -1) return;
    muted[bus] = Boolean(bool);
    applyBusGain(bus);
    saveSettings();
  }

  function setPitchWithSpeed(bool) {
    pitchWithSpeed = Boolean(bool);
    if (activeVoice && activeVoice.source && activeVoice.source.playbackRate) {
      activeVoice.source.playbackRate.value = pitchWithSpeed ? speed : 1.0;
    }
    saveSettings();
  }

  function setSpeed(x) {
    if (typeof x !== 'number' || !Number.isFinite(x) || x <= 0) return;
    speed = clamp(x, 0.25, 8);
    if (pitchWithSpeed && activeVoice && activeVoice.source && activeVoice.source.playbackRate) {
      activeVoice.source.playbackRate.value = speed;
    }
  }

  function resolveUnit(uid, ctx) {
    if (!uid || !ctx) return null;
    if (ctx.unitsByUid) {
      if (typeof ctx.unitsByUid.get === 'function') {
        var found = ctx.unitsByUid.get(uid);
        if (found) return found;
      } else if (ctx.unitsByUid[uid]) {
        return ctx.unitsByUid[uid];
      }
    }
    if (Array.isArray(ctx.party)) {
      for (var i = 0; i < ctx.party.length; i++) {
        if (ctx.party[i] && ctx.party[i].uid === uid) return ctx.party[i];
      }
    }
    if (Array.isArray(ctx.units)) {
      for (var j = 0; j < ctx.units.length; j++) {
        if (ctx.units[j] && ctx.units[j].uid === uid) return ctx.units[j];
      }
    }
    return null;
  }

  function resolveVoiceDir(unit, ctx) {
    if (unit) {
      if (unit.voice_dir !== undefined && unit.voice_dir !== null && unit.voice_dir !== '') return String(unit.voice_dir);
      if (unit.voiceDir !== undefined && unit.voiceDir !== null && unit.voiceDir !== '') return String(unit.voiceDir);
      if (unit.m_character_id !== undefined && unit.m_character_id !== null) return String(unit.m_character_id);
    }
    if (ctx && ctx.voiceDir !== undefined && ctx.voiceDir !== null && ctx.voiceDir !== '') {
      return String(ctx.voiceDir);
    }
    return null;
  }

  function isPlayerUnit(unit, uid, ctx) {
    if (unit && unit.side !== undefined) return unit.side === 'P';
    if (ctx && typeof ctx.isPlayer === 'boolean') return ctx.isPlayer;
    if (typeof uid === 'string' && uid.charAt(0) === 'p') return true;
    return false;
  }

  function onEvent(battleEvent, ctx) {
    if (!battleEvent || typeof battleEvent !== 'object') return;
    var c = ctx || {};
    var type = battleEvent.t || battleEvent.type;
    var stage = c.stage || {};

    switch (type) {
      case 'battle_start':
      case 'start':
        playBgm(stage.bgm || 'bgm_battle01');
        break;

      case 'wave_start':
        if (battleEvent.boss) {
          playSe('jingle_boss');
          playBgm(stage.boss_bgm || 'bgm_boss01', { fallback: 'bgm_boss01' });
        } else if (battleEvent.wave > 1) {
          playSe('jingle_wave');
        }
        break;

      case 'end':
        if (battleEvent.result === 2) {
          stopBgm(0.5);
          playSe('jingle_win');
          if (c.playResultBgm) {
            playBgm('bgm_battle_result');
          }
          if (c.levelUp) playSe('jingle_level_up');
          if (c.rankUp) playSe('jingle_rank_up');
          if (c.missionClear) playSe('jingle_mission');
        } else if (battleEvent.result === 1) {
          playSe('jingle_lose');
        }
        break;

      case 'result_jingle':
        if (battleEvent.kind === 'level_up') playSe('jingle_level_up');
        else if (battleEvent.kind === 'rank_up') playSe('jingle_rank_up');
        else if (battleEvent.kind === 'mission' || battleEvent.kind === 'mission_clear') playSe('jingle_mission');
        else if (battleEvent.kind === 'win') playSe('jingle_win');
        else if (battleEvent.kind === 'lose') playSe('jingle_lose');
        break;

      case 'lift':
      case 'unlift':
      case 'tower_dissolve':
        break;

      case 'command': {
        if (['guard', 'lift', 'unlift', 'tower_dissolve'].includes(battleEvent.kind)) break;
        var cmdUnit = resolveUnit(battleEvent.actor, c);
        if (!isPlayerUnit(cmdUnit, battleEvent.actor, c)) break;
        var cmdDir = resolveVoiceDir(cmdUnit, c);

        var isNormal = battleEvent.kind === 'attack'
          || battleEvent.kind === 'tower'
          || battleEvent.kind === 'normal'
          || (battleEvent.commandId === null || battleEvent.commandId === undefined)
            && battleEvent.kind !== 'skill'
            && battleEvent.kind !== 'magic';

        if (isNormal) {
          if (cmdDir) playVoice('battle', cmdDir, 'voice_attack');
          playSe('se_a_0100');
        } else if (!cmdDir) {
          break;
        } else if (battleEvent.category === 2 || battleEvent.commandCategory === 2 || battleEvent.kind === 'magic') {
          playVoice('battle', cmdDir, 'voice_magic');
        } else if (typeof battleEvent.slot === 'number' && battleEvent.slot >= 1 && battleEvent.slot <= 4) {
          playVoice('battle', cmdDir, 'voice_sp0' + battleEvent.slot);
        } else {
          playVoice('battle', cmdDir, 'voice_h_attack');
        }
        break;
      }

      case 'heal': {
        var healerUid = battleEvent.actor || battleEvent.src || battleEvent.dst;
        var healUnit = resolveUnit(healerUid, c);
        if (!isPlayerUnit(healUnit, healerUid, c)) break;
        var healDir = resolveVoiceDir(healUnit, c);
        if (healDir) {
          playVoice('battle', healDir, 'voice_recover');
        }
        break;
      }

      case 'damage': {
        var dstUnit = resolveUnit(battleEvent.dst, c);
        if (!isPlayerUnit(dstUnit, battleEvent.dst, c)) break;
        var maxHp = dstUnit && typeof dstUnit.maxHp === 'number'
          ? dstUnit.maxHp
          : (typeof battleEvent.maxHp === 'number' ? battleEvent.maxHp : 0);
        var amount = typeof battleEvent.amount === 'number' ? battleEvent.amount : 0;
        if (maxHp > 0 && amount >= maxHp * 0.1) {
          var dmgDir = resolveVoiceDir(dstUnit, c);
          if (dmgDir) {
            playVoice('battle', dmgDir, 'voice_damage');
          }
        }
        break;
      }

      case 'ko': {
        var koUnit = resolveUnit(battleEvent.uid, c);
        if (!isPlayerUnit(koUnit, battleEvent.uid, c)) break;
        var koDir = resolveVoiceDir(koUnit, c);
        if (koDir) {
          playVoice('battle', koDir, 'voice_dead');
        }
        break;
      }

      case 'turn_start': {
        var turnUnit = resolveUnit(battleEvent.actor, c);
        if (!isPlayerUnit(turnUnit, battleEvent.actor, c)) break;
        var turnDir = resolveVoiceDir(turnUnit, c);
        if (turnDir) {
          playVoice('battle', turnDir, 'voice_turn');
        }
        break;
      }

      case 'victory_pose':
      case 'glad': {
        var candidates = Array.isArray(c.party) && c.party.length > 0 ? c.party : null;
        if (candidates) {
          var idx = Math.floor(rngFn() * candidates.length);
          if (idx >= candidates.length) idx = candidates.length - 1;
          if (idx < 0) idx = 0;
          var gladDir = resolveVoiceDir(candidates[idx], c);
          if (gladDir) {
            playVoice('battle', gladDir, 'voice_glad');
          }
        } else {
          var fallbackDir = resolveVoiceDir(resolveUnit(battleEvent.actor || battleEvent.uid, c), c);
          if (fallbackDir) {
            playVoice('battle', fallbackDir, 'voice_glad');
          }
        }
        break;
      }

      default:
        break;
    }
  }

  function state() {
    return {
      unlocked: unlocked,
      suspended: audioCtx ? audioCtx.state === 'suspended' : false,
      bgm: currentBgmName,
      volumes: cloneObj(volumes),
      muted: cloneObj(muted),
      speed: speed,
      pitchWithSpeed: pitchWithSpeed,
      seActive: seVoices.length,
      voiceActive: activeVoice !== null
    };
  }

  return Object.freeze({
    init: init,
    unlock: unlock,
    playBgm: playBgm,
    stopBgm: stopBgm,
    playSe: playSe,
    playVoice: playVoice,
    setVolume: setVolume,
    setMuted: setMuted,
    setPitchWithSpeed: setPitchWithSpeed,
    setSpeed: setSpeed,
    onEvent: onEvent,
    state: state
  });
});
