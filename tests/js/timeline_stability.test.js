const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");
const timeCore = require("../../backend/static/js/timeline_time_core.js");
const SOURCE = fs.readFileSync(path.join(__dirname, "../../backend/static/js/timeline.js"), "utf8");

function harness(fetchImpl = async () => ({ ok: true, json: async () => ({}) })) {
  const storage = new Map();
  const sandbox = {
    console: { log() {}, warn() {}, error() {}, info() {}, debug() {} },
    localStorage: { getItem(k) { return storage.get(k) || null; }, setItem(k, v) { storage.set(k, String(v)); }, removeItem(k) { storage.delete(k); } },
    document: { visibilityState: "visible", getElementById() { return null; }, querySelector() { return null; }, querySelectorAll() { return []; }, addEventListener() {}, createElement() { return { style: {}, dataset: {}, classList: { add() {}, remove() {}, toggle() {} }, appendChild() {}, addEventListener() {}, setAttribute() {}, removeAttribute() {} }; }, body: { appendChild() {}, classList: { add() {}, remove() {}, toggle() {} } }, documentElement: { style: {} } },
    addEventListener() {}, fetch: fetchImpl,
    setTimeout() { return 1; }, clearTimeout() {}, setInterval() { return 1; }, clearInterval() {}, requestAnimationFrame(fn) { fn(); return 1; }, cancelAnimationFrame() {},
    navigator: { userAgent: "node" }, currentVideo: { stem: "stable" }, currentVideoData: null, currentVideoVersion: "raw",
    mainPlayer: { duration: 20, src: "/input.mp4", paused: true, currentTime: 0, playbackRate: 1, load() {}, addEventListener() {}, play() { this.paused = false; return Promise.resolve(); }, pause() { this.paused = true; } },
    canvasSettings: { aspect_ratio: "9:16" }, showToast() {}, formatTime(t) { return String(t); }, renderMediaList() {}, loadAudioWaveform() {}, maybeSwitchToProxy() {}, ...timeCore
  };
  vm.createContext(sandbox);
  vm.runInContext("globalThis.window = globalThis;", sandbox);
  const hooks = ";globalThis.h = { set(clips) { videoClipsState = clips; selectedClipId = clips[0].id; selectedClipIds = [selectedClipId]; }, clips() { return JSON.parse(JSON.stringify(videoClipsState)); }, split() { splitCurrentClip(); }, trim(mode) { trimSelectedClipToPlayhead(mode); }, copy() { copySelectedClip(); }, paste() { pasteCopiedClip(); }, remove() { deleteSelectedClip(); }, undo() { undoTimelineEdit(); }, redo() { redoTimelineEdit(); }, dirty() { markTimelineProjectDirty(); }, restore() { return maybeRestoreTimelineProject('stable'); }, freeze(clip) { return holdTimelineFreezeFrame(clip); } };";
  vm.runInContext(SOURCE + hooks, sandbox, { filename: "timeline.js" });
  return { sandbox, h: sandbox.h, storage };
}
const plain = value => JSON.parse(JSON.stringify(value));

for (const reverse of [false, true]) {
  test("split preserves playback source order, duration and boundaries with speed/freeze: reverse=" + reverse, () => {
    const { sandbox, h } = harness();
    const original = { id: "clip", start: 2, end: 10, at: 7, speed: 2, freeze: 1, reverse };
    h.set([original, { id: "tail", start: 12, end: 14, at: 12 }]);
    sandbox.mainPlayer.currentTime = 4;
    h.split();
    const [left, right, tail] = plain(h.clips());
    assert.deepEqual([left.start, left.end, right.start, right.end], reverse ? [4, 10, 2, 4] : [2, 4, 4, 10]);
    assert.equal(left.freeze, 1); assert.equal(right.freeze, 0);
    assert.equal(right.at, reverse ? 11 : 9);
    assert.equal(left.at + timeCore.clipDurOf(left), right.at);
    assert.equal(right.at + timeCore.clipDurOf(right), tail.at);
    assert.equal(timeCore.clipDurOf(left) + timeCore.clipDurOf(right), timeCore.clipDurOf(original));
    h.undo(); assert.equal(plain(h.clips())[0].end, 10);
    h.redo(); assert.deepEqual(plain(h.clips())[0], left);
  });
}

test("reverse freeze preview seeks just inside the source end", () => {
  const { sandbox, h } = harness();
  const clip = { id: "reverse-freeze", start: 2, end: 8, at: 0, reverse: true, freeze: 1 };
  sandbox.mainPlayer.currentTime = clip.start;
  assert.equal(h.freeze(clip), true);
  assert.equal(sandbox.mainPlayer.currentTime, 8 - 1 / 30);
});

test("split boundary is a no-op and forward trim keeps timeline edge at playhead", () => {
  const { sandbox, h } = harness();
  h.set([{ id: "clip", start: 2, end: 10, at: 7, speed: 2 }]);
  sandbox.mainPlayer.currentTime = 2; h.split(); assert.equal(h.clips().length, 1);
  sandbox.mainPlayer.currentTime = 4; h.trim("head");
  assert.deepEqual(plain(h.clips()).map(c => [c.start, c.end, c.at]), [[4, 10, 8]]);
});

test("copy/paste/delete uses output duration on a nonidentity timeline and undo restores", () => {
  const { sandbox, h } = harness();
  h.set([{ id: "clip", start: 2, end: 10, at: 7, speed: 2, freeze: 1, reverse: true }, { id: "tail", start: 12, end: 14, at: 12 }]);
  sandbox.mainPlayer.currentTime = 4;
  h.copy(); h.paste();
  assert.deepEqual(plain(h.clips()).map(c => c.at), [7, 12, 17]);
  h.remove(); assert.deepEqual(plain(h.clips()).map(c => c.at), [7, 12]);
  h.undo(); assert.deepEqual(plain(h.clips()).map(c => c.at), [7, 12, 17]);
});

for (const change of ["edit", "source"]) {
  test("delayed restore cannot overwrite a newer " + change, async () => {
    let finish;
    const { sandbox, h } = harness(() => new Promise(resolve => { finish = resolve; }));
    h.set([{ id: "initial", start: 0, end: 10, at: 0 }]);
    const pending = h.restore();
    if (change === "edit") { h.set([{ id: "manual", start: 1, end: 9, at: 0 }]); h.dirty(); }
    else sandbox.currentVideoVersion = "final";
    finish({ ok: true, json: async () => ({ exists: true, source_version: "raw", source_duration: 20, project: { tracks: [{ type: "video", clips: [{ id: "stale", start: 0, end: 5, at: 0 }] }] } }) });
    assert.equal(await pending, false);
    assert.equal(h.clips()[0].id, change === "edit" ? "manual" : "initial");
  });
}
