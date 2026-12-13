const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");
const timeCore = require("../../backend/static/js/timeline_time_core.js");
const SOURCE = fs.readFileSync(path.join(__dirname, "../../backend/static/js/timeline.js"), "utf8");
const HOOKS = `
;globalThis.__copyTest = {
  setClips(clips, selectedId) {
    videoClipsState = clips;
    selectedClipId = selectedId || (clips[0] && clips[0].id) || null;
    selectedClipIds = selectedClipId ? [selectedClipId] : [];
  },
  copy() { copySelectedClip(); },
  paste() { pasteCopiedClip(); },
  duplicate(id) { duplicateClipById(id); },
  split() { splitCurrentClip(); },
  setPlayhead(time) { mainPlayer.currentTime = time; },
  setSource(stem, version) { currentVideo = { stem }; currentVideoVersion = version; },
  clips() { return JSON.parse(JSON.stringify(videoClipsState)); },
  clipRef(id) { return videoClipsState.find(clip => clip.id === id); },
  clipboard() { return JSON.parse(JSON.stringify(copiedClipBuffer)); },
  undo() { undoTimelineEdit(); },
  redo() { redoTimelineEdit(); },
  undoCount() { return timelineUndoStack.length; },
  dirty() { return timelineProjectDirty; },
  duration(clip) { return clipDurOf(clip); }
};
`;

function makeHarness() {
  const storage = new Map();
  const sandbox = {
    console: { log() {}, warn() {}, error() {}, info() {}, debug() {} },
    localStorage: {
      getItem(key) { return storage.get(key) || null; },
      setItem(key, value) { storage.set(key, String(value)); },
      removeItem(key) { storage.delete(key); }
    },
    document: {
      visibilityState: "visible",
      getElementById() { return null; },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      addEventListener() {},
      createElement() {
        return { style: {}, dataset: {}, classList: { add() {}, remove() {}, toggle() {} }, appendChild() {}, addEventListener() {}, setAttribute() {}, removeAttribute() {} };
      },
      body: { appendChild() {}, classList: { add() {}, remove() {}, toggle() {} } },
      documentElement: { style: {} }
    },
    addEventListener() {},
    fetch: async () => ({ ok: true, json: async () => ({}) }),
    setTimeout() { return 1; }, clearTimeout() {},
    setInterval() { return 1; }, clearInterval() {},
    requestAnimationFrame(fn) { fn(); return 1; }, cancelAnimationFrame() {},
    navigator: { userAgent: "node" },
    currentVideo: { stem: "copy-fidelity" }, currentVideoData: null, currentVideoVersion: "raw",
    mainPlayer: {
      duration: 20, src: "/input.mp4", paused: true, currentTime: 4, playbackRate: 1,
      load() {}, addEventListener() {}, play() { this.paused = false; return Promise.resolve(); }, pause() { this.paused = true; }
    },
    canvasSettings: { aspect_ratio: "9:16" }, showToast() {}, formatTime(value) { return String(value); }, renderMediaList() {}, loadAudioWaveform() {}, maybeSwitchToProxy() {},
    ...timeCore
  };
  vm.createContext(sandbox);
  vm.runInContext("globalThis.window = globalThis;", sandbox);
  vm.runInContext(SOURCE + HOOKS, sandbox, { filename: "timeline.js" });
  return { sandbox, hooks: sandbox.__copyTest };
}

const hostValue = value => JSON.parse(JSON.stringify(value));

function richClip(id = "source") {
  return {
    id, start: 2, end: 8, at: 0, duration: 6,
    speed: 2, freeze: 1, volume: 0.42, muted: true, keepPitch: false,
    fadeIn: 0.25, fadeOut: 0.4, crop: { x: 0.1, y: 0.2, w: 0.7, h: 0.6, anchor: { x: 0.3 } },
    rotate: 90, flipH: true, flipV: false, reverse: true, detachAudio: true,
    fx: { brightness: 0.2, contrast: 1.3, saturation: 0.8, blur: 2, vignette: true, extra: { tone: "warm" } },
    vocal_mode: "vocals", trans: { type: "fade", dur: 0.4 }, custom: { markers: [{ name: "keep-me" }] }
  };
}

test("copy/paste deep-copies clip settings, preserves timing and supports undo/redo", () => {
  const { sandbox, hooks } = makeHarness();
  const source = richClip();
  hooks.setClips([source], source.id);

  hooks.copy();
  assert.equal(hooks.dirty(), false, "copy alone is not a project edit");
  const clipboard = hostValue(hooks.clipboard());
  assert.deepEqual(clipboard.clip.trans, source.trans, "clipboard snapshot includes source data");
  assert.equal(clipboard.timelineDuration, 4, "clipboard UI duration reflects speed and freeze time");
  assert.equal(Object.hasOwn(clipboard.clip, "id"), false);
  assert.equal(Object.hasOwn(clipboard.clip, "at"), false);

  const liveSource = hooks.clipRef("source");
  liveSource.crop.x = 0.95;
  liveSource.fx.extra.tone = "cool";
  liveSource.custom.markers[0].name = "edited-after-copy";
  hooks.paste();

  let clips = hostValue(hooks.clips());
  assert.equal(clips.length, 2);
  const pasted = clips.find(clip => clip.id !== "source");
  assert.ok(pasted.id && pasted.id !== "source", "paste assigns a fresh clip ID");
  assert.equal(pasted.start, 2);
  assert.equal(pasted.end, 8);
  assert.equal(pasted.duration, 6, "stored source duration matches the copied trim range");
  assert.equal(pasted.at, 4, "inserted after the source using timeline duration (speed + freeze)");
  assert.equal(hooks.duration(pasted), 4);
  assert.equal(pasted.speed, 2);
  assert.equal(pasted.freeze, 1);
  assert.equal(pasted.volume, 0.42);
  assert.equal(pasted.muted, true);
  assert.equal(pasted.keepPitch, false);
  assert.equal(pasted.fadeIn, 0.25);
  assert.equal(pasted.fadeOut, 0.4);
  assert.deepEqual(pasted.crop, { x: 0.1, y: 0.2, w: 0.7, h: 0.6, anchor: { x: 0.3 } });
  assert.equal(pasted.rotate, 90);
  assert.equal(pasted.flipH, true);
  assert.equal(pasted.flipV, false);
  assert.equal(pasted.reverse, true);
  assert.equal(pasted.detachAudio, true);
  assert.deepEqual(pasted.fx, { brightness: 0.2, contrast: 1.3, saturation: 0.8, blur: 2, vignette: true, extra: { tone: "warm" } });
  assert.equal(pasted.vocal_mode, "vocals");
  assert.deepEqual(pasted.custom, { markers: [{ name: "keep-me" }] });
  assert.equal(Object.hasOwn(pasted, "trans"), false, "outgoing transition is not duplicated onto a new boundary");

  hooks.clipRef(pasted.id).crop.x = 0.77;
  hooks.clipRef(pasted.id).fx.extra.tone = "pasted-only";
  assert.equal(hooks.clipRef("source").crop.x, 0.95, "nested crop data is not shared with the source");
  assert.equal(hooks.clipRef("source").fx.extra.tone, "cool", "nested effects are not shared with the source");
  assert.equal(hooks.clipboard().clip.crop.x, 0.1, "clipboard remains a snapshot independent of both clips");
  assert.equal(hooks.clipboard().clip.custom.markers[0].name, "keep-me");

  assert.equal(hooks.undoCount(), 1);
  assert.equal(hooks.dirty(), true);
  hooks.undo();
  assert.deepEqual(hostValue(hooks.clips()).map(clip => clip.id), ["source"]);
  hooks.redo();
  clips = hostValue(hooks.clips());
  assert.equal(clips.length, 2);
  assert.equal(hooks.dirty(), true);
  assert.equal(sandbox.mainPlayer.duration, 20);
});

test("paste rejects and clears clipboard from another stem or source version", () => {
  for (const change of [{ stem: "other-video", version: "raw" }, { stem: "copy-fidelity", version: "final" }]) {
    const { hooks } = makeHarness();
    const source = richClip("source");
    hooks.setClips([source], source.id);
    hooks.copy();
    assert.ok(hooks.clipboard());
    hooks.setSource(change.stem, change.version);
    hooks.paste();
    assert.equal(hostValue(hooks.clips()).length, 1, "stale source clip is not inserted");
    assert.equal(hooks.clipboard(), null, "stale clipboard is cleared");
    assert.equal(hooks.undoCount(), 0, "blocked paste does not create an edit");
    assert.equal(hooks.dirty(), false);
  }
});

test("split preserves every clip setting on independent halves and supports undo/redo", () => {
  const { hooks } = makeHarness();
  const source = richClip("split-source");
  source.at = 7;
  hooks.setClips([source], source.id);
  hooks.setPlayhead(5);

  hooks.split();
  let clips = hostValue(hooks.clips());
  assert.equal(clips.length, 2);
  const [left, right] = clips;
  assert.notEqual(left.id, source.id);
  assert.notEqual(right.id, source.id);
  assert.notEqual(left.id, right.id);
  assert.deepEqual([left.start, left.end, left.at, left.duration], [5, 8, 7, 3]);
  assert.deepEqual([right.start, right.end, right.at, right.duration], [2, 5, 9.5, 3]);
  assert.equal(left.freeze, 1, "freeze hold stays at the beginning of the split source");
  assert.equal(right.freeze, 0);
  assert.equal(hooks.duration(left), 2.5);
  assert.equal(hooks.duration(right), 1.5);
  assert.equal(left.speed, 2);
  assert.equal(right.speed, 2);
  assert.equal(left.volume, 0.42);
  assert.equal(right.volume, 0.42);
  assert.equal(left.muted, true);
  assert.equal(right.keepPitch, false);
  assert.equal(left.detachAudio, true);
  assert.deepEqual(left.fx, source.fx);
  assert.deepEqual(right.fx, source.fx);
  assert.deepEqual(left.custom, source.custom);
  assert.deepEqual(right.custom, source.custom);
  assert.equal(Object.hasOwn(left, "trans"), false, "no outgoing transition is attached to the new internal cut");
  assert.deepEqual(right.trans, source.trans, "original outgoing transition stays on the right half");

  hooks.clipRef(left.id).crop.anchor.x = 0.88;
  hooks.clipRef(right.id).fx.extra.tone = "right-only";
  assert.equal(hooks.clipRef(left.id).crop.anchor.x, 0.88);
  assert.equal(hooks.clipRef(right.id).crop.anchor.x, 0.3);
  assert.equal(source.crop.anchor.x, 0.3, "neither half shares nested crop state with the removed source object");
  assert.equal(hooks.clipRef(left.id).fx.extra.tone, "warm");
  assert.equal(source.fx.extra.tone, "warm");
  assert.equal(hooks.undoCount(), 1);
  assert.equal(hooks.dirty(), true);

  hooks.undo();
  clips = hostValue(hooks.clips());
  assert.equal(clips.length, 1);
  assert.equal(clips[0].id, source.id);
  assert.deepEqual(clips[0].trans, source.trans);
  assert.deepEqual(clips[0].crop, source.crop);
  hooks.redo();
  clips = hostValue(hooks.clips());
  assert.equal(clips.length, 2);
  assert.equal(hooks.dirty(), true);
});

test("duplicate keeps all clip settings with a distinct ID and independent nested data", () => {
  const { hooks } = makeHarness();
  const source = richClip("duplicate-source");
  hooks.setClips([source], source.id);

  hooks.duplicate(source.id);
  const clips = hostValue(hooks.clips());
  assert.equal(clips.length, 2);
  const duplicate = clips.find(clip => clip.id !== source.id);
  assert.ok(duplicate.id && duplicate.id !== source.id);
  assert.equal(duplicate.at, 4);
  assert.equal(duplicate.duration, 6);
  assert.equal(hooks.duration(duplicate), 4);
  assert.equal(duplicate.speed, source.speed);
  assert.equal(duplicate.freeze, source.freeze);
  assert.deepEqual(duplicate.crop, source.crop);
  assert.deepEqual(duplicate.fx, source.fx);
  assert.deepEqual(duplicate.custom, source.custom);
  assert.equal(Object.hasOwn(duplicate, "trans"), false);
  assert.equal(hooks.clipboard().clip.trans.dur, 0.4);

  hooks.clipRef(source.id).crop.anchor.x = 0.99;
  hooks.clipRef(source.id).fx.extra.tone = "source-only";
  assert.equal(hooks.clipRef(duplicate.id).crop.anchor.x, 0.3);
  assert.equal(hooks.clipRef(duplicate.id).fx.extra.tone, "warm");
  assert.equal(hooks.undoCount(), 1);
  assert.equal(hooks.dirty(), true);
  hooks.undo();
  assert.deepEqual(hostValue(hooks.clips()).map(clip => clip.id), [source.id]);
});
