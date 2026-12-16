// Stage 1 frontend regression suite: P0 #4, P1 #9-#19, Enhancements #20-#22.
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");

const WORKFLOW_HTML = path.join(__dirname, "../../backend/templates/workflow.html");
const TIME_CORE_JS = path.join(__dirname, "../../backend/static/js/timeline_time_core.js");
const TIMELINE_JS = path.join(__dirname, "../../backend/static/js/timeline.js");

const htmlSource = fs.readFileSync(WORKFLOW_HTML, "utf8");
const timeCore = require(TIME_CORE_JS);
const timeCoreSource = fs.readFileSync(TIME_CORE_JS, "utf8");
const timelineSource = fs.readFileSync(TIMELINE_JS, "utf8");

function extractInlineScripts(html) {
  const re = /<script(?:\s+[^>]*)?>([\s\S]*?)<\/script>/gi;
  const blocks = [];
  let m;
  while ((m = re.exec(html)) !== null) {
    if (m[1] && m[1].trim()) blocks.push(m[1]);
  }
  return blocks;
}

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...names) { names.forEach((n) => n && set.add(n)); },
    remove(...names) { names.forEach((n) => set.delete(n)); },
    toggle(name, force) {
      if (typeof force === "boolean") {
        if (force) set.add(name); else set.delete(name);
        return force;
      }
      if (set.has(name)) { set.delete(name); return false; }
      set.add(name);
      return true;
    },
    contains(name) { return set.has(name); },
  };
}

function makeElement(id, opts = {}) {
  const listeners = {};
  const children = [];
  const attrs = new Map();
  let _innerHTML = "";
  let _volume = opts.volume !== undefined ? opts.volume : 1;
  let _muted = Boolean(opts.muted);
  const el = {
    id: id || "",
    tagName: (opts.tagName || "DIV").toUpperCase(),
    value: opts.value !== undefined ? opts.value : "",
    checked: Boolean(opts.checked),
    disabled: Boolean(opts.disabled),
    innerText: opts.innerText || "",
    textContent: opts.textContent || opts.innerText || "",
    get innerHTML() { return _innerHTML; },
    set innerHTML(v) { _innerHTML = String(v || ""); if (!_innerHTML) children.length = 0; },
    title: "",
    src: "",
    currentTime: 0,
    duration: opts.duration !== undefined ? opts.duration : 20,
    readyState: opts.readyState !== undefined ? opts.readyState : 1,
    currentSrc: opts.currentSrc || "/stream/fixture.mp4",
    paused: opts.paused !== undefined ? opts.paused : true,
    get muted() { return _muted; },
    set muted(v) {
      const next = Boolean(v);
      const changed = _muted !== next;
      _muted = next;
      if (changed && opts.fireVolumeChange) el.dispatch("volumechange");
    },
    get volume() { return _volume; },
    set volume(v) {
      const next = Number(v);
      const changed = Math.abs(_volume - next) > 1e-6;
      _volume = next;
      if (changed && opts.fireVolumeChange) el.dispatch("volumechange");
    },
    playbackRate: 1,
    defaultPlaybackRate: 1,
    offsetWidth: 320,
    clientWidth: opts.clientWidth !== undefined ? opts.clientWidth : 600,
    clientHeight: opts.clientHeight !== undefined ? opts.clientHeight : 240,
    scrollHeight: 240,
    offsetLeft: opts.offsetLeft || 0,
    buffered: { length: 0, end() { return 0; } },
    dataset: Object.assign({}, opts.dataset || {}),
    style: Object.assign({ display: opts.display || "" }, opts.style || {}),
    classList: makeClassList(opts.classes || []),
    children,
    parentElement: null,
    listeners,
    addEventListener(ev, fn) {
      listeners[ev] = listeners[ev] || [];
      listeners[ev].push(fn);
    },
    dispatch(ev, payload = {}) {
      (listeners[ev] || []).forEach((fn) => fn(payload));
    },
    appendChild(child) { if (child) child.parentElement = el; children.push(child); return child; },
    prepend(child) { if (child) child.parentElement = el; children.unshift(child); return child; },
    remove() {},
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k) || null; },
    removeAttribute(k) { attrs.delete(k); if (k === "src") el.src = ""; },
    closest() { return null; },
    focus() {},
    blur() {},
    load() {},
    getContext() {
      return { clearRect() {}, fillRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {}, setTransform() {} };
    },
    play() { el.paused = false; el.dispatch("play"); return Promise.resolve(); },
    pause() { el.paused = true; el.dispatch("pause"); },
    getBoundingClientRect() {
      return { left: opts.rectLeft || 0, top: 0, width: el.clientWidth || 600, height: el.clientHeight || 240 };
    },
    querySelector(sel) {
      if (sel === "[data-tl-del-text]" || sel === "[data-tl-del-music]" || sel === "[data-tl-split-music]") {
        return makeElement("miniBtn", { tagName: "BUTTON" });
      }
      return null;
    },
    querySelectorAll() { return []; },
  };
  return el;
}

const plain = (v) => JSON.parse(JSON.stringify(v));

function createFullStudio(opts = {}) {
  const scripts = extractInlineScripts(htmlSource);
  const elements = new Map();
  const reg = (id, elOpts) => {
    const el = makeElement(id, elOpts);
    elements.set(id, el);
    return el;
  };

  reg("mainPlayer", { tagName: "VIDEO", duration: opts.duration || 20, paused: true, fireVolumeChange: true });
  reg("bgBlurVideo", { tagName: "VIDEO", duration: opts.duration || 20, paused: true });
  reg("bgMotionVideo", { tagName: "VIDEO", duration: opts.duration || 20, paused: true });
  reg("vocalIsolationPlayer", { tagName: "AUDIO", duration: opts.duration || 20, paused: true });
  reg("manualTtsPlayer", { tagName: "AUDIO", duration: opts.duration || 20, paused: true });
  reg("voicePreviewAudio", { tagName: "AUDIO", duration: 5, paused: true });
  reg("volumeSlider", { tagName: "INPUT", value: "1" });
  reg("videoClipsTrackContent", { clientWidth: opts.trackWidth || 240, offsetLeft: 220, rectLeft: 0 });
  reg("videoClipsContainer");
  elements.get("videoClipsTrackContent").appendChild(elements.get("videoClipsContainer"));
  reg("textOverlayTrackContent", { clientWidth: opts.trackWidth || 240 });
  reg("textOverlayTrack");
  elements.get("textOverlayTrackContent").appendChild(elements.get("textOverlayTrack"));
  reg("musicTrackContent", { clientWidth: opts.trackWidth || 240 });
  reg("musicTrack");
  elements.get("musicTrackContent").appendChild(elements.get("musicTrack"));
  reg("timelineTracks", { clientWidth: 700, clientHeight: 240 });
  reg("timelineRuler", { offsetLeft: 0 });
  reg("rulerMarksContainer", { clientWidth: opts.trackWidth || 240, offsetLeft: 220 });
  reg("playhead");
  reg("exportModal", { display: "none" });
  reg("exportVocalMode", { tagName: "SELECT", value: "full" });
  reg("chkTtsMix", { tagName: "INPUT", checked: false });
  reg("chkExportSrt", { tagName: "INPUT", checked: false });
  reg("chkExportAntiReup", { tagName: "INPUT", checked: false });
  reg("chkExportPrependThumb", { tagName: "INPUT", checked: false });
  reg("exportOutputFolder", { tagName: "INPUT", value: "C:\\tool v1\\output" });
  reg("btnStartExport", { tagName: "BUTTON", innerText: "🚀 Bắt Đầu Xuất Video" });
  reg("btnApplyTimelineEdits", { tagName: "BUTTON", innerText: "✓ Áp dụng cắt ghép" });

  // Register every DOM id in workflow.html
  const pureMarkup = htmlSource
    .replace(/<script[\s\S]*?<\/script>/gi, "")
    .replace(/<style[\s\S]*?<\/style>/gi, "")
    .replace(/<!--[\s\S]*?-->/g, "");
  let im;
  const idMatchRe = /\bid="([^"]+)"/g;
  while ((im = idMatchRe.exec(pureMarkup)) !== null) {
    if (!elements.has(im[1])) reg(im[1]);
  }
  const sampleRow = makeElement("trackRowVideo", { offsetLeft: 0 });
  const winListeners = {};
  const audioInstances = [];
  const timers = [];
  const fetchCalls = [];

  class MockAudio {
    constructor() {
      this.src = "";
      this.volume = 1;
      this.playbackRate = 1;
      this.currentTime = 0;
      this.paused = true;
      audioInstances.push(this);
    }
    play() { this.paused = false; return Promise.resolve(); }
    pause() { this.paused = true; }
    load() {}
    addEventListener() {}
  }

  const sandbox = {
    console: { log() {}, warn() {}, error() {}, info() {}, debug() {} },
    localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    navigator: { userAgent: "node" },
    Audio: MockAudio,
    AbortController,
    performance: { now() { return Date.now(); } },
    AUTO_DUB_PATHS: { output: "C:\\tool v1\\output" },
    document: {
      visibilityState: "visible",
      activeElement: null,
      getElementById(id) { return elements.get(id) || null; },
      querySelector(sel) {
        if (sel === ".track-content") return elements.get("videoClipsTrackContent");
        if (sel === ".track-row") return sampleRow;
        if (sel === 'input[name="exportSrtType"]:checked') return { value: "translated" };
        return null;
      },
      querySelectorAll(sel) {
        if (sel === ".timeline-tracks .track-content") return [elements.get("videoClipsTrackContent")];
        if (sel === ".timeline-tracks .track-row") return [sampleRow];
        return [];
      },
      createElement(tag) { return makeElement("dyn_" + tag, { tagName: tag }); },
      addEventListener() {},
      body: makeElement("body"),
      documentElement: makeElement("html"),
    },
    addEventListener(ev, fn) {
      winListeners[ev] = winListeners[ev] || [];
      winListeners[ev].push(fn);
    },
    removeEventListener() {},
    requestAnimationFrame(fn) { fn(); return 1; },
    cancelAnimationFrame() {},
    setTimeout(fn, ms) {
      if (opts.immediateTimers && ms >= 500 && ms <= 1200) {
        setImmediate(fn);
        return 1;
      }
      timers.push({ fn, ms, cancelled: false });
      return timers.length;
    },
    clearTimeout(id) { if (timers[id - 1]) timers[id - 1].cancelled = true; },
    setInterval() { return 1; },
    clearInterval() {},
    fetch: async (url, init) => {
      fetchCalls.push({ url: String(url), init });
      if (opts.fetch) return opts.fetch(String(url), init, fetchCalls);
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    },
  };
  if (opts.confirm) sandbox.confirm = opts.confirm;

  vm.createContext(sandbox);
  vm.runInContext("globalThis.window = globalThis;", sandbox);
  vm.runInContext(scripts[0], sandbox);
  vm.runInContext(timeCoreSource, sandbox);
  vm.runInContext(scripts[1], sandbox);
  vm.runInContext(timelineSource, sandbox);
  vm.runInContext(scripts[2], sandbox);

  vm.runInContext(`
    globalThis.__s = {
      setVideo(v, data, ver = 'raw') {
        currentVideo = v;
        currentVideoData = data || v;
        currentVideoVersion = ver;
      },
      setClips(c) { videoClipsState = c; selectedClipId = c[0]?.id || null; selectedClipIds = selectedClipId ? [selectedClipId] : []; },
      clips() { return JSON.parse(JSON.stringify(videoClipsState)); },
      getSelectedClipId() { return selectedClipId; },
      setSelectedTextClipId(id) { selectedTextClipId = id; },
      getSelectedTextClipId() { return selectedTextClipId; },
      setSubs(s) { currentSubtitles = s; },
      getSubs() { return currentSubtitles; },
      setManualTts(st) { manualTtsState = st; },
      setVocalTracks(tr) { currentVocalTracks = Object.assign(currentVocalTracks, tr); },
      setSeparating(v) { isSeparatingVocals = v; },
      getVersion() { return currentVideoVersion; },
      getTextTrack, getOverlayTrack, getMusicTrack,
      renderTextOverlayTrack, renderMusicTrack, deleteTextClipById,
      selectClip, deleteClipsByIds, updateClipPropsPanel, applyClipVisualPreview,
      initClipPropsPanel, reflowFollowingClipsAfterDurChange,
      handleSmartTimelinePlayback, syncMusicTrackPreview, splitMusicClipAtCurrent,
      setVolume, syncVocalPlayer, updateVocalUI,
      updatePlayhead, seekTimeline, seekTimelineToRatio,
      buildTimelineRenderPayload, handleApplyEditsSuccess, applyTimelineEditsToServer,
      executeCustomExport, manualGenerateTts, undoTimelineEdit, redoTimelineEdit,
      pushTimelineHistory, setTimelineAudioFilter, getTimelineAudioFilters, resetTimelineAudioFilters,
      previewTimelineSilences, applyPendingSilenceCut, autoCutTimelineSilences,
      setTimelinePxPerSec(v) { timelinePxPerSec = v; },
      getMasterVolume() { return masterVolume; },
      setTitleFramesApi(api) { window.StudioTitleFrames = api; },
      dispatchKey(key, extra = {}) {
        const ev = { key, code: extra.code || key, ctrlKey: false, metaKey: false, altKey: false, shiftKey: !!extra.shiftKey, target: { tagName: 'BODY', isContentEditable: false }, preventDefault() {} };
        (winListeners['keydown'] || []).forEach(fn => fn(ev));
      }
    };
  `.replace("winListeners", "globalThis.__winListeners"), sandbox);
  sandbox.__winListeners = winListeners;

  return { sandbox, elements, s: sandbox.__s, audioInstances, timers, fetchCalls };
}

// =========================================================================
// P0 #4: Export Modal preserves #exportVocalMode & #chkTtsMix, no autoplay
// =========================================================================

test("P0 #4: executeCustomExport forwards #exportVocalMode & #chkTtsMix to timeline render and does not autoplay behind modal", async () => {
  const applyPayloads = [];
  const exportPayloads = [];
  const { elements, s } = createFullStudio({
    immediateTimers: true,
    fetch: async (url, init) => {
      const body = init && init.body ? JSON.parse(init.body) : {};
      if (url.includes("/api/workflow/timeline/apply-edits-async")) {
        applyPayloads.push(body);
        return { ok: true, status: 200, json: async () => ({ job_id: "tl_job_1" }) };
      }
      if (url.includes("/api/workflow/timeline/render-status")) {
        return { ok: true, status: 200, json: async () => ({ status: "done", progress: 100, result: { status: "ok", video_url: "/stream/final_v.mp4", subtitles: [] } }) };
      }
      if (url.includes("/api/workflow/export-custom")) {
        exportPayloads.push(body);
        return { ok: true, status: 200, json: async () => ({ status: "ok", filename: "CapCut_demo.mp4", size_mb: 1.2, stream_url: "/stream/CapCut_demo.mp4" }) };
      }
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    },
  });

  const player = elements.get("mainPlayer");
  player.paused = true;
  s.setVideo({ stem: "demo", filename: "demo.mp4" }, { stem: "demo", raw_video_url: "/stream/raw.mp4" }, "raw");
  s.setClips([{ id: "c1", start: 0, end: 5, at: 0 }]);
  elements.get("exportModal").style.display = "flex";
  elements.get("exportVocalMode").value = "no_vocals";
  elements.get("chkTtsMix").checked = true;

  await s.executeCustomExport();

  assert.equal(applyPayloads.length, 1);
  assert.equal(applyPayloads[0].vocal_mode, "no_vocals", "Timeline apply must receive Export Modal #exportVocalMode");
  assert.equal(applyPayloads[0].tts_mix, true, "Timeline apply must receive Export Modal #chkTtsMix");
  assert.equal(exportPayloads.length, 1);
  assert.equal(exportPayloads[0].vocal_mode, "no_vocals");
  assert.equal(exportPayloads[0].tts_mix, true);
  assert.equal(player.paused, true, "mainPlayer must NOT auto-play behind open Export Modal");
});

// =========================================================================
// P1 #9: Cancel button stays enabled while async timeline render runs
// =========================================================================

test("P1 #9: btnApplyTimelineEdits stays enabled during async render so user can cancel", async () => {
  let cancelledJobId = null;
  const { elements, s, timers } = createFullStudio({
    fetch: async (url, init) => {
      if (url.includes("/api/workflow/timeline/apply-edits-async")) {
        return { ok: true, status: 200, json: async () => ({ job_id: "render_99" }) };
      }
      if (url.includes("/api/workflow/timeline/render-cancel")) {
        cancelledJobId = JSON.parse(init.body).job_id;
        return { ok: true, status: 200, json: async () => ({ status: "ok", cancelled: true }) };
      }
      if (url.includes("/api/workflow/timeline/render-status")) {
        return { ok: true, status: 200, json: async () => ({ status: "cancelled" }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    },
  });

  s.setVideo({ stem: "cancel_vid" }, { stem: "cancel_vid" }, "raw");
  s.setClips([{ id: "c1", start: 0, end: 5, at: 0 }]);
  const btn = elements.get("btnApplyTimelineEdits");

  const pending = s.applyTimelineEditsToServer();
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.equal(btn.disabled, false, "Button must be re-enabled once job_id is set so cancel click works");
  assert.match(btn.innerText, /huỷ/i);

  // Second click triggers cancel
  const cancelRet = await s.applyTimelineEditsToServer();
  assert.equal(cancelRet, false);
  assert.equal(cancelledJobId, "render_99");

  // Unblock poll timer
  const poll = timers.find((t) => t.ms === 800 && !t.cancelled);
  if (poll) poll.fn();
  assert.equal(await pending, false);
  assert.equal(btn.disabled, false);
});

// =========================================================================
// P1 #10: Contrast & Saturation never show NaN%
// =========================================================================

test("P1 #10: Contrast & Saturation display 100% by default and handle 0% cleanly", () => {
  const { elements, s } = createFullStudio();
  s.setClips([{ id: "c1", start: 0, end: 5, at: 0 }]);
  s.updateClipPropsPanel();
  assert.equal(elements.get("cpFxContrastVal").innerText, "100%");
  assert.equal(elements.get("cpFxSaturationVal").innerText, "100%");
  assert.equal(String(elements.get("cpFxContrast").value), "100");
  assert.equal(String(elements.get("cpFxSaturation").value), "100");

  // Explicit 0% saturation (grayscale)
  s.setClips([{ id: "c1", start: 0, end: 5, at: 0, fx: { saturation: 0, contrast: 1.2 } }]);
  s.updateClipPropsPanel();
  s.applyClipVisualPreview();
  assert.equal(elements.get("cpFxSaturationVal").innerText, "0%");
  assert.ok(elements.get("mainPlayer").style.filter.includes("saturate(0.00)"));
});

// =========================================================================
// P1 #11: masterVolume separated from clipVol; muting Hook keeps TTS audible
// =========================================================================

test("P1 #11: setVolume does not snap back on volumechange, and muting Hook preserves manualTtsPlayer volume", () => {
  const { elements, s } = createFullStudio();
  const mainPlayer = elements.get("mainPlayer");
  const ttsPlayer = elements.get("manualTtsPlayer");
  mainPlayer.paused = false;

  s.setClips([{ id: "hook", start: 0, end: 3, at: 0, muted: false, volume: 1 }]);
  s.setVolume("0.4");
  assert.ok(Math.abs(s.getMasterVolume() - 0.4) < 1e-6);
  assert.ok(Math.abs(mainPlayer.volume - 0.4) < 0.02, "mainPlayer.volume must stay at masterVolume=0.4");

  // Now enable manual TTS and mute the Hook clip
  s.setManualTts({ has_track: true, active: true, track_url: "/stream/tts.wav" });
  s.setClips([{ id: "hook", start: 0, end: 3, at: 0, muted: true, volume: 1 }]);
  s.syncVocalPlayer();
  assert.equal(mainPlayer.muted, true, "Muted Hook clip silences original video");
  assert.ok(Math.abs(ttsPlayer.volume - 0.4) < 0.02, `TTS must keep masterVolume=0.4, not 0 (got ${ttsPlayer.volume})`);
  assert.equal(ttsPlayer.paused, false);
});

// =========================================================================
// P1 #12: updateVocalUI updates #btnCpSeparateAi across all states
// =========================================================================

test("P1 #12: updateVocalUI updates #btnCpSeparateAi state cleanly", () => {
  const { elements, s } = createFullStudio();
  const cpBtn = elements.get("btnCpSeparateAi");

  s.setVocalTracks({ has_separated: false, has_instrumental: false, status: "none", instrumental_url: "", vocals_url: "" });
  s.setSeparating(false);
  s.updateVocalUI();
  assert.equal(cpBtn.disabled, false);
  assert.match(cpBtn.innerText, /Tách âm thanh AI ngay/);

  s.setSeparating(true);
  s.setVocalTracks({ status: "running", progress: 45 });
  s.updateVocalUI();
  assert.equal(cpBtn.disabled, true);
  assert.match(cpBtn.innerText, /45%/);

  s.setSeparating(false);
  s.setVocalTracks({ has_separated: true, status: "completed", progress: 100 });
  s.updateVocalUI();
  assert.equal(cpBtn.disabled, true);
  assert.match(cpBtn.innerText, /Đã tách/);
});

// =========================================================================
// P1 #13 & P1 #17: No phantom music cards on textOverlayTrack; Delete deletes selected overlay/music
// =========================================================================

test("P1 #13 & P1 #17: music clips stay off textOverlayTrack, deleteTextClipById & Delete key remove selected music/text instead of video", () => {
  const { elements, s } = createFullStudio();
  s.setClips([{ id: "v1", start: 0, end: 5, at: 0 }, { id: "v2", start: 5, end: 10, at: 5 }]);
  s.getTextTrack().clips = [{ id: "txt_1", text: "Hello", at: 0, dur: 2 }];
  s.getMusicTrack().clips = [{ id: "mus_1", name: "bgm.mp3", src: "data:audio/mp3;base64,AA==", at: 1, dur: 4 }];

  s.renderTextOverlayTrack();
  assert.equal(elements.get("textOverlayTrack").children.length, 1, "Music clip must NOT appear as phantom card on textOverlayTrack");
  assert.equal(elements.get("badgeTextClipsCount").innerText, "1 clip");

  // Select music clip & press Delete -> deletes music clip, NOT video clip!
  s.setSelectedTextClipId("mus_1");
  s.dispatchKey("Delete");
  assert.equal(s.getMusicTrack().clips.length, 0, "Delete key must delete selected music clip");
  assert.equal(s.clips().length, 2, "Video clips must stay untouched when deleting music clip");

  // Select text clip & press Backspace -> deletes text clip, NOT video clip!
  s.setSelectedTextClipId("txt_1");
  s.dispatchKey("Backspace");
  assert.equal(s.getTextTrack().clips.length, 0);
  assert.equal(s.clips().length, 2);
});

// =========================================================================
// P1 #14: Speed / freeze change reflows following clips & preserves transitions
// =========================================================================

test("P1 #14: reflowFollowingClipsAfterDurChange prevents overlap and keeps transitions aligned", () => {
  const { s } = createFullStudio();
  // Clip 0: [0..4] (4s) with 0.5s transition -> Clip 1 starts at 3.5 (4s) -> Clip 2 starts at 7.5
  s.setClips([
    { id: "c0", start: 0, end: 4, at: 0, speed: 1, trans: { type: "fade", dur: 0.5 } },
    { id: "c1", start: 4, end: 8, at: 3.5, speed: 1 },
    { id: "c2", start: 8, end: 10, at: 7.5, speed: 1 },
  ]);
  const liveClips = s.clips();
  // Slow clip 0 to 0.5x (4s -> 8s): c1 must shift by +4s to 7.5, c2 to 11.5!
  const { sandbox } = createFullStudio();
  sandbox.__s.setClips(liveClips);
  const c0 = sandbox.videoClipsState[0];
  const oldDur = timeCore.clipDurOf(c0);
  c0.speed = 0.5;
  sandbox.__s.reflowFollowingClipsAfterDurChange(c0, oldDur);
  assert.deepEqual(plain(sandbox.videoClipsState.map((c) => c.at)), [0, 7.5, 11.5]);

  // Now speed up clip 0 to 4x (8s -> 1s) + freeze 0.5 (total 1.5s): still >= 0.5/0.9, c1 shifts to 1.0!
  const oldDur2 = timeCore.clipDurOf(c0);
  c0.speed = 4;
  c0.freeze = 0.5;
  sandbox.__s.reflowFollowingClipsAfterDurChange(c0, oldDur2);
  assert.deepEqual(plain(sandbox.videoClipsState.map((c) => c.at)), [0, 1.0, 5.0]);
});

// =========================================================================
// P1 #15: Multi-clip ripple delete computes exact `at` for 2+ deleted clips
// =========================================================================

test("P1 #15: deleteClipsByIds shifts remaining clips accurately when deleting 2+ clips simultaneously", () => {
  const { s } = createFullStudio();
  s.setClips([
    { id: "A", start: 0, end: 2, at: 0 },
    { id: "B", start: 2, end: 4, at: 2 },
    { id: "C", start: 4, end: 6, at: 4 },
  ]);
  s.deleteClipsByIds(["A", "B"], false);
  assert.deepEqual(plain(s.clips().map((c) => [c.id, c.at])), [["C", 0]]);

  // Non-contiguous multi-delete: delete A & C from [A, B, C, D]
  s.setClips([
    { id: "A", start: 0, end: 2, at: 0 },
    { id: "B", start: 2, end: 5, at: 2 },
    { id: "C", start: 5, end: 7, at: 5 },
    { id: "D", start: 7, end: 10, at: 7 },
  ]);
  s.deleteClipsByIds(["A", "C"], false);
  assert.deepEqual(plain(s.clips().map((c) => [c.id, c.at])), [["B", 0], ["D", 3]]);
});

// =========================================================================
// P1 #16 & Enhancement #22: Music preview playbackRate=1.0, srcStart seek & split
// =========================================================================

test("P1 #16 & Enhancement #22: music preview plays at 1.0x on 2x video, honors srcStart, and splits cleanly at playhead", () => {
  const { elements, s, audioInstances } = createFullStudio();
  const player = elements.get("mainPlayer");
  s.setVideo({ stem: "mus_test" }, { stem: "mus_test" }, "raw");
  s.setClips([{ id: "v1", start: 0, end: 10, at: 0, speed: 2 }]); // 5s timeline
  s.getMusicTrack().clips = [{
    id: "mus_1", name: "track.mp3", src: "data:audio/mp3;base64,AA==",
    at: 0, dur: 5, srcStart: 2.0, srcDuration: 10, volume: 0.8, muted: false,
  }];

  player.paused = false;
  player.playbackRate = 2.0;
  player.currentTime = 4.0; // timeline time = 4 / 2 = 2.0s
  s.syncMusicTrackPreview(true);
  assert.equal(audioInstances.length, 1);
  assert.equal(audioInstances[0].playbackRate, 1.0, "Music preview must stay 1.0x even when video plays at 2x");
  assert.ok(Math.abs(audioInstances[0].currentTime - 4.0) < 0.05, "Music preview currentTime = srcStart(2.0) + local(2.0) = 4.0s");

  // Split music clip at timeline time = 2.0s -> left [0..2, srcStart=2.0], right [2..5, srcStart=4.0]
  assert.equal(s.splitMusicClipAtCurrent("mus_1"), true);
  const mClips = s.getMusicTrack().clips;
  assert.equal(mClips.length, 2);
  assert.equal(mClips[0].at, 0);
  assert.equal(mClips[0].dur, 2);
  assert.equal(mClips[0].srcStart, 2);
  assert.equal(mClips[1].at, 2);
  assert.equal(mClips[1].dur, 3);
  assert.equal(mClips[1].srcStart, 4);

  const payload = s.buildTimelineRenderPayload();
  assert.equal(payload.audio_clips[0].srcStart, 2);
  assert.equal(payload.audio_clips[1].srcStart, 4);
});

// =========================================================================
// P1 #18: Timeline sync polish (all 7 sub-items)
// =========================================================================

test("P1 #18: reverse timeCore mapping, short-width playhead/seek, clipSpeed on same clip, empty subs clear, cut-final TTS stay, undo sync", async () => {
  // 1. timeline_time_core reverse mapping
  const revClip = { start: 2, end: 10, at: 5, speed: 2, freeze: 1, reverse: true };
  // At freeze end -> source=10 maps to tl=6; source=2 maps to tl=10; source=6 maps to tl=8
  assert.equal(timeCore.sourceToTimelineT(revClip, 10), 6);
  assert.equal(timeCore.sourceToTimelineT(revClip, 6), 8);
  assert.equal(timeCore.sourceToTimelineT(revClip, 2), 10);
  assert.equal(timeCore.timelineToSourceT(revClip, 5), 10); // during freeze
  assert.equal(timeCore.timelineToSourceT(revClip, 6), 10);
  assert.equal(timeCore.timelineToSourceT(revClip, 8), 6);
  assert.equal(timeCore.timelineToSourceT(revClip, 10), 2);

  // 2. Short clip (< 240px width): 2s at 60px/s = 120px while container clientWidth = 240px
  const { elements, s } = createFullStudio({ trackWidth: 240 });
  const player = elements.get("mainPlayer");
  s.setTimelinePxPerSec(60);
  s.setClips([{ id: "short", start: 0, end: 2, at: 0, speed: 1 }]);
  player.currentTime = 1.0;
  s.updatePlayhead();
  // offsetLeft (220) + 1.0 * 60 = 280px (NOT 220 + 0.5*240 = 340px!)
  assert.equal(elements.get("playhead").style.left, "280px");

  // Clicking at x=60px (center of 120px clip) seeks to 1.0s (NOT 0.5s!)
  s.seekTimeline({ clientX: 60, target: { closest() { return null; } } });
  assert.ok(Math.abs(player.currentTime - 1.0) < 1e-6);

  // 3. selectClip & handleSmartTimelinePlayback apply clipSpeed even when selectedClipId === activeClip.id
  s.setClips([{ id: "c1", start: 0, end: 6, at: 0, speed: 2 }, { id: "c2", start: 6, end: 12, at: 3, speed: 1 }]);
  player.playbackRate = 1;
  s.selectClip("c1");
  assert.equal(player.playbackRate, 2);
  player.playbackRate = 1;
  player.paused = false;
  player.currentTime = 1.0;
  s.handleSmartTimelinePlayback();
  assert.equal(player.playbackRate, 2);

  // 4. handleApplyEditsSuccess clears stale subtitles when data.subtitles is []
  s.setVideo({ stem: "clear_sub" }, { stem: "clear_sub" }, "raw");
  s.setSubs([{ index: 1, start: 0, end: 2, text: "Old sub" }]);
  s.handleApplyEditsSuccess({ video_url: "/stream/final.mp4", subtitles: [] }, "clear_sub", { skipAutoPlay: true });
  assert.deepEqual(plain(s.getSubs()), []);

  // 5. Undo/Redo calls StudioTitleFrames.sync()
  let titleSyncCalls = 0;
  s.setTitleFramesApi({ sync() { titleSyncCalls += 1; }, hidesSubtitlesAt() { return false; } });
  s.pushTimelineHistory("test");
  s.setClips([{ id: "c_mod", start: 0, end: 3, at: 0 }]);
  s.undoTimelineEdit();
  assert.ok(titleSyncCalls >= 1, "undoTimelineEdit must sync StudioTitleFrames");
  const afterUndo = titleSyncCalls;
  s.redoTimelineEdit();
  assert.ok(titleSyncCalls > afterUndo, "redoTimelineEdit must sync StudioTitleFrames");
});

test("P1 #18: manualGenerateTts stays on final when running on a cut final video", async () => {
  const { elements, s } = createFullStudio({
    immediateTimers: true,
    fetch: async (url) => {
      if (url.includes("/api/workflow/manual/generate-tts")) return { ok: true, status: 200, json: async () => ({ status: "ok", job_id: "tts_cut" }) };
      if (url.includes("job_id=tts_cut")) {
        return { ok: true, status: 200, json: async () => ({ status: "done", progress: 100, result: { track_url: "/stream/manual_tts_track.wav" } }) };
      }
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    },
  });
  s.setVideo(
    { stem: "cut_final", filename: "cut_final.mp4", has_final: true },
    { stem: "cut_final", has_final: true, has_timeline_render: true, raw_video_url: "/stream/raw.mp4", final_video_url: "/stream/final.mp4", steps: {} },
    "final"
  );
  s.setSubs([{ index: 1, start: 0, end: 2, text: "Xin chào" }]);
  elements.get("toolbarVoiceSelect").value = "capcut-BV562_streaming";
  s.manualGenerateTts();
  for (let i = 0; i < 40; i++) {
    await new Promise((r) => setImmediate(r));
  }
  assert.equal(s.getVersion(), "final", "Cut final video must NOT be forcibly switched back to uncut raw");
});

// =========================================================================
// Enhancements #20 & #21: Audio filters state/payload & Silence preview mode
// =========================================================================

test("Enhancement #20 & #21: Audio filter state round-trip & Auto-Cut Silence preview does not overwrite until confirmed", async () => {
  const silenceRequests = [];
  const { elements, s } = createFullStudio({
    fetch: async (url, init) => {
      if (url.includes("/api/workflow/timeline/detect-silences")) {
        silenceRequests.push(JSON.parse(init.body));
        return {
          ok: true, status: 200,
          json: async () => ({
            status: "ok", preview: true, silence_count: 2, removed_seconds: 3.4,
            active_clips: [{ id: "sp1", start: 0, end: 3, at: 0 }, { id: "sp2", start: 5, end: 8, at: 3 }],
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
    },
  });

  s.setVideo({ stem: "af_vid" }, { stem: "af_vid" }, "raw");
  s.setClips([{ id: "orig", start: 0, end: 10, at: 0 }]);

  // Audio Filters
  s.setTimelineAudioFilter("denoise", "strong");
  s.setTimelineAudioFilter("highpass", true);
  s.setTimelineAudioFilter("voice_enhance", true);
  s.setTimelineAudioFilter("loudnorm", true);
  assert.deepEqual(plain(s.getTimelineAudioFilters()), { denoise: "strong", highpass: true, voice_enhance: true, loudnorm: true });
  const payload = plain(s.buildTimelineRenderPayload());
  assert.deepEqual(payload.audio_filters, { denoise: "strong", highpass: true, voice_enhance: true, loudnorm: true });

  // Undo restores previous filter state
  s.undoTimelineEdit();
  assert.equal(s.getTimelineAudioFilters().loudnorm, false);
  s.resetTimelineAudioFilters();
  assert.equal(plain(s.buildTimelineRenderPayload()).audio_filters, undefined);

  // Silence Preview mode: custom params sent, timeline NOT overwritten until applyPendingSilenceCut()
  elements.get("silenceNoiseDb").value = "-28";
  elements.get("silenceMinSec").value = "0.9";
  const prevRes = await s.previewTimelineSilences();
  assert.equal(prevRes.silence_count, 2);
  assert.equal(silenceRequests[0].noise_db, -28);
  assert.equal(silenceRequests[0].min_silence_sec, 0.9);
  assert.equal(silenceRequests[0].preview, true);
  assert.deepEqual(plain(s.clips().map((c) => c.id)), ["orig"], "Preview mode must NOT overwrite timeline");

  assert.equal(s.applyPendingSilenceCut(), true);
  assert.deepEqual(plain(s.clips().map((c) => c.id)), ["sp1", "sp2"], "applyPendingSilenceCut commits previewed cuts");

  // Undo immediately after Auto-Cut Silence restores original clips
  s.undoTimelineEdit();
  assert.deepEqual(plain(s.clips().map((c) => c.id)), ["orig"], "Undo after Auto-Cut Silence must restore original timeline");
  s.redoTimelineEdit();
  assert.deepEqual(plain(s.clips().map((c) => c.id)), ["sp1", "sp2"], "Redo restores Auto-Cut Silence result");
});

test("Review round: async volumechange echo guard, clip.vocal_mode mute, and music srcDuration/fade bounds", () => {
  const { elements, s, sandbox } = createFullStudio();
  const mainPlayer = elements.get("mainPlayer");
  const ttsPlayer = elements.get("manualTtsPlayer");
  mainPlayer.paused = false;

  // 1. Per-clip vocal_mode === 'mute' silences mainPlayer while keeping TTS at masterVolume
  s.setVolume("0.55");
  s.setManualTts({ has_track: true, active: true, track_url: "/stream/tts.wav" });
  s.setClips([{ id: "c_vmute", start: 0, end: 4, at: 0, muted: false, vocal_mode: "mute", volume: 1 }]);
  s.syncVocalPlayer();
  assert.equal(mainPlayer.muted, true);
  assert.ok(Math.abs(ttsPlayer.volume - 0.55) < 0.02);

  // Simulated async Chromium volumechange echo matching last synced state must be a no-op
  let syncReentered = 0;
  const origSyncMusic = sandbox.syncMusicTrackPreview;
  sandbox.syncMusicTrackPreview = (...args) => { syncReentered += 1; return origSyncMusic(...args); };
  mainPlayer.dispatch("volumechange");
  assert.equal(syncReentered, 0, "Async volumechange matching programmatic state must not re-enter syncVocalPlayer");

  // 2. Music split clamps fadeIn/fadeOut & strips legacy offset; #tpMSrcStart/#tpDur clamp against srcDuration
  s.setVideo({ stem: "mus_bounds" }, { stem: "mus_bounds" }, "raw");
  s.setClips([{ id: "v1", start: 0, end: 10, at: 0 }]);
  s.getMusicTrack().clips = [{
    id: "mus_fade", name: "bgm.mp3", src: "data:audio/mp3;base64,AA==",
    at: 0, dur: 6, offset: 1.0, srcDuration: 8, fadeIn: 2.5, fadeOut: 2.5, volume: 1, muted: false,
  }];
  mainPlayer.currentTime = 1.0; // leftDur = 1.0 (< fadeIn 2.5), rightDur = 5.0
  assert.equal(s.splitMusicClipAtCurrent("mus_fade"), true);
  const splitClips = s.getMusicTrack().clips;
  assert.equal(splitClips[0].fadeIn, 1, "leftClip.fadeIn must clamp to leftDur");
  assert.equal(splitClips[0].offset, undefined, "Legacy offset must be cleaned after split");
  assert.equal(splitClips[1].srcStart, 2);
  assert.equal(splitClips[1].fadeOut, 2.5);
  assert.equal(splitClips[1].offset, undefined);

  // Wire text/music props panel & test clamping #tpMSrcStart and #tpDur against srcDuration
  sandbox.initTextTrackUI();
  sandbox.initMusicTrackUI();
  s.setSelectedTextClipId(splitClips[1].id);
  const srcStartInput = elements.get("tpMSrcStart");
  srcStartInput.value = "99";
  srcStartInput.dispatch("change", { target: srcStartInput });
  assert.ok(splitClips[1].srcStart <= 7.7 + 1e-6, `srcStart must clamp to srcDuration - 0.3, got ${splitClips[1].srcStart}`);
  assert.ok(splitClips[1].srcStart + splitClips[1].dur <= 8.0 + 1e-6, "srcStart + dur must stay <= srcDuration");
  const durInput = elements.get("tpDur");
  durInput.value = "50";
  durInput.dispatch("change", { target: durInput });
  assert.ok(splitClips[1].srcStart + splitClips[1].dur <= 8.0 + 1e-6, "tpDur must clamp so srcStart + dur <= srcDuration");
});

test("Review round (P1 #14): trimming clip shorter than adjacent transition clamps trans and shifts following clips", () => {
  const { elements, s, sandbox } = createFullStudio({ duration: 12 });
  const rightHandle = makeElement("h_right", { dataset: { clipId: "c1", handle: "right" } });
  const origQsa = sandbox.document.querySelectorAll;
  sandbox.document.querySelectorAll = (sel) => (sel === ".clip-trim-handle" ? [rightHandle] : origQsa(sel));

  s.setTimelinePxPerSec(100);
  s.setClips([
    { id: "c0", start: 0, end: 4, at: 0, speed: 1, trans: { type: "fade", dur: 0.5 } },
    { id: "c1", start: 4, end: 8, at: 3.5, speed: 1 },
    { id: "c2", start: 8, end: 10, at: 7.5, speed: 1 },
  ]);
  elements.get("mainPlayer").duration = 12;
  sandbox.initTrimHandleListeners();

  // Drag c1's right handle left by -3.6s (-360px at 100px/s) -> c1 becomes 0.4s (maxP = 0.9*0.4 = 0.36 < 0.5)
  rightHandle.onmousedown({ stopPropagation() {}, preventDefault() {}, clientX: 750 });
  const moveHandlers = sandbox.__winListeners.mousemove || [];
  const upHandlers = sandbox.__winListeners.mouseup || [];
  moveHandlers[moveHandlers.length - 1]({ clientX: 390 });
  upHandlers[upHandlers.length - 1]();

  const clipsAfter = s.clips();
  assert.ok(Math.abs((clipsAfter[1].end - clipsAfter[1].start) - 0.4) < 0.02);
  assert.ok(Math.abs(clipsAfter[0].trans.dur - 0.36) < 0.01, `Expected c0.trans.dur clamped to 0.36, got ${clipsAfter[0].trans.dur}`);
  // c1.at must shift right by (0.5 - 0.36) = +0.14 from 3.5 -> 3.64 so overlap matches clamped transition!
  assert.ok(Math.abs(clipsAfter[1].at - 3.64) < 0.02, `Expected c1.at shifted to 3.64, got ${clipsAfter[1].at}`);
  assert.ok(Math.abs(clipsAfter[2].at - 7.64) < 0.02, `Expected c2.at shifted to 7.64, got ${clipsAfter[2].at}`);
});


