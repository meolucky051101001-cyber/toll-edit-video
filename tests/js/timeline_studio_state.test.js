const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");
const timeCore = require("../../backend/static/js/timeline_time_core.js");
const SOURCE = fs.readFileSync(path.join(__dirname, "../../backend/static/js/timeline.js"), "utf8");

function makeSandbox(fetchImpl = async () => ({ ok: true, json: async () => ({}) })) {
  const storage = new Map();
  const requests = [];
  const timers = [];
  const listeners = {};
  const sandbox = {
    console: { log() {}, warn() {}, error() {}, info() {}, debug() {} },
    localStorage: { getItem(k) { return storage.get(k) || null; }, setItem(k, v) { storage.set(k, String(v)); }, removeItem(k) { storage.delete(k); } },
    document: { visibilityState: "visible", getElementById() { return null; }, querySelector() { return null; }, querySelectorAll() { return []; }, addEventListener(n, f) { listeners[n] = f; }, createElement() { return { style: {}, dataset: {}, classList: { add() {}, remove() {}, toggle() {} }, appendChild() {}, addEventListener() {}, setAttribute() {}, removeAttribute() {} }; }, body: { appendChild() {}, classList: { add() {}, remove() {}, toggle() {} } }, documentElement: { style: {} } },
    fetch: async (url, init) => { requests.push({ url: String(url), init }); return fetchImpl(String(url), init, requests); },
    setTimeout(fn, ms) { timers.push({ fn, ms, cancelled: false }); return timers.length; },
    clearTimeout(id) { if (timers[id - 1]) timers[id - 1].cancelled = true; },
    setInterval() { return 1; }, clearInterval() {}, requestAnimationFrame(fn) { fn(); return 1; }, cancelAnimationFrame() {},
    ...timeCore,
    navigator: { userAgent: "node" }, currentVideo: null, currentVideoData: null, currentVideoVersion: "final",
    mainPlayer: { duration: 10, src: "/input.mp4", paused: true, currentTime: 0, playbackRate: 1, load() {}, addEventListener(n, f) { (this.listeners ||= {})[n] = f; }, play() { this.paused = false; if(this.listeners?.play) this.listeners.play(); return Promise.resolve(); }, pause() { this.paused = true; if(this.listeners?.pause) this.listeners.pause(); } },
    canvasSettings: { aspect_ratio: "9:16" }, showToast() {}, renderMediaList() {}, loadAudioWaveform() {}, maybeSwitchToProxy() {},
  };
  vm.createContext(sandbox);
  vm.runInContext("globalThis.window = globalThis;", sandbox);
  const hooks = "\n;globalThis.__tl = { saveNow:(s,k)=>saveTimelineProjectNow(s,k), markDirty:()=>markTimelineProjectDirty(), setClips:c=>{videoClipsState=c;}, clips:()=>JSON.parse(JSON.stringify(videoClipsState)), init:(f,o)=>initVideoClipsForCurrentVideo(f,o), prepare:(s,v)=>prepareTimelineVideoSwitch(s,v), applySuccess:(d,s)=>handleApplyEditsSuccess(d,s), apply:o=>applyTimelineEditsToServer(o), autoCut:()=>autoCutTimelineSilences(), payload:o=>buildTimelineRenderPayload(o), frame:o=>timelineCanvasExportFrame(o), outcome:()=>_timelineApplyOutcome, freeze:c=>holdTimelineFreezeFrame(c), restore:s=>maybeRestoreTimelineProject(s), getProject:()=>getTimelineProjectSnapshot() };";
  vm.runInContext(SOURCE + hooks, sandbox, { filename: "timeline.js" });
  return { sandbox, requests, timers, listeners, storage, hooks: sandbox.__tl };
}
const flush = () => new Promise(resolve => setImmediate(resolve));

test("autosave serializes delayed POSTs and newest snapshot wins", async () => {
  const pending = [];
  const { sandbox, requests, hooks } = makeSandbox(() => new Promise(resolve => pending.push(resolve)));
  sandbox.currentVideo = { stem: "ordered" }; sandbox.currentVideoVersion = "raw";
  hooks.setClips([{ id: "old", start: 0, end: 4, at: 0 }]); hooks.markDirty();
  const first = hooks.saveNow(true); await flush(); assert.equal(requests.length, 1);
  hooks.setClips([{ id: "new", start: 0, end: 2, at: 0 }]); hooks.markDirty();
  const second = hooks.saveNow(true); await flush(); assert.equal(requests.length, 1, "second POST waits for first");
  pending.shift()({ ok: true, json: async () => ({revision: "saved-1"}) }); await first; await flush();
  assert.equal(JSON.parse(requests[1].init.body).expected_revision, "saved-1");
  assert.equal(requests.length, 2); assert.equal(JSON.parse(requests[1].init.body).project.tracks[0].clips[0].id, "new");
  pending.shift()({ ok: true, json: async () => ({}) }); assert.equal(await second, true);
});

test("a conflicting tab keeps the local draft and stops automatic overwrites", async () => {
  const { sandbox, requests, hooks, storage } = makeSandbox(async () => ({ ok: false, status: 409 }));
  sandbox.currentVideo = { stem: "conflict" };
  hooks.setClips([{ id: "unsaved", start: 0, end: 3, at: 0 }]);
  hooks.markDirty();
  assert.equal(await hooks.saveNow(true), false);
  assert.equal(await hooks.saveNow(true), false);
  assert.equal(requests.length, 1);
  assert.match([...storage.values()][0], /unsaved/);
});

test("same-stem raw/final switch saves and restores source-bound projects", async () => {
  const saved = {};
  const { sandbox, hooks, requests } = makeSandbox(async (url, init) => {
    if (init && init.method === "POST") { const body = JSON.parse(init.body); saved[body.source_version] = body; return { ok: true, json: async () => ({ ok: true }) }; }
    const raw = url.includes("source_version=raw");
    const version = raw ? "raw" : "final";
    const duration = raw ? 60 : 30;
    const project = saved[version]?.project || { tracks: [{ id: "v1", type: "video", clips: raw ? [{ id: "raw-a", start: 0, end: 20, at: 0 }, { id: "raw-b", start: 30, end: 60, at: 20 }] : [{ id: "final-a", start: 0, end: 10, at: 0 }, { id: "final-b", start: 10, end: 30, at: 10 }] }] };
    return { ok: true, json: async () => ({ exists: true, source_version: version, source_duration: duration, project }) };
  });
  sandbox.currentVideo = { stem: "same" }; sandbox.currentVideoVersion = "raw"; sandbox.mainPlayer.duration = 60;
  hooks.init(true, { restore: true }); await flush(); assert.equal(hooks.clips()[0].id, "raw-a");
  hooks.setClips([{ id: "raw-edit-a", start: 0, end: 15, at: 0 }, { id: "raw-edit-b", start: 35, end: 60, at: 15 }]); hooks.markDirty();
  assert.equal(await hooks.prepare("same", "final"), true);
  assert.equal(JSON.parse(requests.at(-1).init.body).source_version, "raw");
  sandbox.currentVideoVersion = "final"; sandbox.mainPlayer.duration = 30; hooks.init(true, { restore: true }); await flush();
  assert.equal(hooks.clips()[0].id, "final-a"); assert.equal(hooks.clips()[1].end, 30);
  assert.equal(await hooks.prepare("same", "raw"), true);
  sandbox.currentVideoVersion = "raw"; sandbox.mainPlayer.duration = 60; hooks.init(true, { restore: true }); await flush();
  assert.deepEqual(Array.from(hooks.clips(), c => c.id), ["raw-edit-a", "raw-edit-b"]);
});

test("newer offline draft beats an older server project", async () => {
  const { sandbox, hooks } = makeSandbox(async () => ({ ok: true, json: async () => ({ exists: true, source_version: "raw", source_duration: 10, saved_at: "2000-01-01T00:00:00Z", project: { tracks: [{ id: "v1", type: "video", clips: [{ id: "remote-old", start: 0, end: 4, at: 0 }] }] } }) }));
  sandbox.currentVideo = { stem: "offline" }; sandbox.currentVideoVersion = "raw"; sandbox.mainPlayer.duration = 10;
  hooks.setClips([{ id: "local-new", start: 0, end: 8, at: 0 }]); hooks.markDirty();
  hooks.init(true, { restore: true }); await flush();
  assert.equal(hooks.clips()[0].id, "local-new");
});

test("successful render changes active identity to final before repeated apply", () => {
  const { sandbox, hooks } = makeSandbox(); sandbox.currentVideo = { stem: "repeat", has_final: false }; sandbox.currentVideoVersion = "raw";
  hooks.setClips([{ id: "cut", start: 0, end: 3, at: 0 }]); hooks.applySuccess({ video_url: "/final.mp4" }, "repeat");
  assert.equal(sandbox.currentVideoVersion, "final"); assert.equal(hooks.payload().target_version, "final");
});

test("render frame honors original, 4:5, and preserveSourceFrame", () => {
  const { sandbox, hooks } = makeSandbox(); sandbox.canvasSettings.aspect_ratio = "original"; assert.equal(hooks.frame(), null);
  sandbox.canvasSettings.aspect_ratio = "4:5"; const frame = hooks.frame(); assert.equal(frame.w, 1080); assert.equal(frame.h, 1350);
  assert.equal(hooks.frame({ preserveSourceFrame: true }), null);
});

test("async apply reports true only after done status", async () => {
  const { sandbox, hooks, timers } = makeSandbox(async url => {
    if (url.includes("apply-edits-async")) return { ok: true, status: 200, json: async () => ({ job_id: "job-1" }) };
    if (url.includes("render-status")) return { ok: true, json: async () => ({ status: "done", result: { video_url: "/done.mp4" } }) };
    return { ok: true, json: async () => ({}) };
  });
  sandbox.currentVideo = { stem: "apply" }; hooks.setClips([{ id: "c1", start: 0, end: 3, at: 0 }]);
  const result = hooks.apply({ preserveSourceFrame: true }); await flush();
  const poll = timers.find(t => t.ms === 800 && !t.cancelled); assert.ok(poll); poll.fn();
  assert.equal(await result, true); assert.equal(hooks.outcome(), "success");
});

test("freeze hold resumes once and explicit seek/play/source changes cancel it", () => {
  {
    const { sandbox, hooks, timers } = makeSandbox(); const player = sandbox.mainPlayer; player.paused = false;
    const clip = { id: "freeze", start: 0, freeze: 2 }; hooks.freeze(clip);
    const hold = timers.find(t => t.ms === 2000); assert.ok(hold); assert.equal(player.paused, true);
    hold.fn(); assert.equal(player.paused, false); assert.equal(hooks.freeze(clip), false, "completed hold is not restarted");
  }
  {
    const { sandbox, hooks, timers } = makeSandbox(); const player = sandbox.mainPlayer; player.paused = false;
    hooks.freeze({ id: "play-cancel", start: 0, freeze: 2 }); const hold = timers.find(t => t.ms === 2000);
    player.play(); assert.equal(hold.cancelled, true); hold.fn(); assert.equal(player.paused, false, "explicit play is not overridden");
  }
  {
    const { sandbox, hooks, timers } = makeSandbox(); const player = sandbox.mainPlayer; player.paused = false;
    hooks.freeze({ id: "seek-cancel", start: 0, freeze: 2 }); const hold = timers.find(t => t.ms === 2000);
    player.currentTime = 1; if (player.listeners?.seeking) player.listeners.seeking(); hold.fn(); assert.equal(player.paused, true, "seek cancels resume");
  }
  {
    const { sandbox, hooks, timers } = makeSandbox(); const player = sandbox.mainPlayer; player.paused = false;
    hooks.freeze({ id: "source-cancel", start: 0, freeze: 2 }); const hold = timers.find(t => t.ms === 2000);
    player.src = "/new-source.mp4"; if (player.listeners?.loadedmetadata) player.listeners.loadedmetadata(); hold.fn(); assert.equal(player.paused, true, "source load cancels resume");
  }
});

test("delayed silence analysis cannot overwrite a newer manual edit", async () => {
  let finish;
  const { sandbox, hooks } = makeSandbox(async (url) => {
    if (url.includes("detect-silences")) return new Promise(resolve => { finish = resolve; });
    return { ok: true, json: async () => ({}) };
  });
  sandbox.currentVideo = { stem: "video" }; sandbox.currentVideoVersion = "raw";
  hooks.setClips([{ id: "manual", start: 0, end: 10, at: 0 }]);
  const pending = hooks.autoCut();
  hooks.setClips([{ id: "newer-manual", start: 1, end: 9, at: 0 }]); hooks.markDirty();
  finish({ ok: true, json: async () => ({ silence_count: 1, active_clips: [{ id: "old-auto", start: 2, end: 8, at: 0 }], removed_seconds: 4 }) });
  await pending;
  assert.equal(hooks.clips()[0].id, "newer-manual");
});
