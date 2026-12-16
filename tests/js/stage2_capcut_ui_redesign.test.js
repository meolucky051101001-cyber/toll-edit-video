// Stage 2 CapCut Desktop UI/UX Redesign regression & edge-case suite.
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");

const WORKFLOW_HTML = path.join(__dirname, "../../backend/templates/workflow.html");
const STUDIO_CSS = path.join(__dirname, "../../backend/static/css/studio_ui.css");
const WORKSPACE_JS = path.join(__dirname, "../../backend/static/js/studio_workspace.js");

const htmlSource = fs.readFileSync(WORKFLOW_HTML, "utf8");
const cssSource = fs.readFileSync(STUDIO_CSS, "utf8");
const workspaceSource = fs.readFileSync(WORKSPACE_JS, "utf8");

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

function makeEl(id, opts = {}) {
  const listeners = {};
  const attrs = new Map();
  const children = [];
  let _innerHTML = "";
  const el = {
    id: id || "",
    tagName: (opts.tagName || "DIV").toUpperCase(),
    textContent: opts.textContent || "",
    innerText: opts.innerText || opts.textContent || "",
    title: "",
    hidden: Boolean(opts.hidden),
    src: opts.src || "",
    currentSrc: opts.currentSrc || "",
    clientHeight: opts.clientHeight || 674,
    clientWidth: opts.clientWidth || 700,
    dataset: { ...(opts.dataset || {}) },
    style: { ...(opts.style || {}) },
    classList: makeClassList(opts.classes || []),
    children,
    get innerHTML() { return _innerHTML; },
    set innerHTML(v) { _innerHTML = String(v || ""); if (!_innerHTML) children.length = 0; },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    dispatch(ev, payload = {}) { (listeners[ev] || []).forEach((fn) => fn(payload)); },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k) ?? null; },
    appendChild(child) { children.push(child); return child; },
    getBoundingClientRect() { return { height: parseFloat(el.style.height) || 260, width: el.clientWidth, top: 0, left: 0 }; },
    focus() {},
  };
  return el;
}

test("Stage 2 Design System: Dark Graphite tokens, top-center toast, zero studio-guide bloat, zero duplicate IDs", () => {
  assert.ok(htmlSource.includes('/static/css/studio_ui.css?v=3'), "Loads external Dark Graphite CSS with cache-buster v=3");
  assert.ok(htmlSource.includes('/static/js/studio_workspace.js?v=4'), "Loads bumped studio_workspace.js?v=4");
  assert.ok(htmlSource.includes('rel="icon"'), "Includes inline SVG favicon to eliminate /favicon.ico 404");
  assert.ok(!htmlSource.includes('id="studioGuide"'), "Eliminated ~113px .studio-guide vertical bloat");
  assert.ok(!htmlSource.includes('id="studioCoreActions"'), "Eliminated ~49px .studio-core-actions vertical bloat");
  assert.ok(!htmlSource.includes('clamp(188px, 27vh, 228px)'), "Removed old max-height:800px rule crushing timeline");
  assert.ok(htmlSource.includes('id="canvasSafeZoneOverlay"'), "Includes real Safe Area guide overlay element");
  assert.ok(!htmlSource.includes('id="btnOpenTitleFrame" data-studio-panel="title" onclick='), "No duplicate onclick + data-studio-panel on #btnOpenTitleFrame");
  assert.ok(cssSource.includes('.search-input-wrap .search-input { padding-left: 28px; }'), "28px icon padding scoped only to wrapped search input");
  assert.ok(!cssSource.includes('border-left: 3px solid var(--accent)'), "Video track uses inset box-shadow instead of 3px border-left to keep exact 0px track alignment");

  // Dark Graphite palette + tabular-nums + top-center pointer-events:none toast
  for (const token of ["--bg-app: #0B0C0F", "--bg-panel: #13151A", "--bg-card: #1B1F27", "--bg-elevated: #222733", "--border: #282E3A", "--accent: #0EA5E9", "font-variant-numeric: tabular-nums"]) {
    assert.ok(cssSource.includes(token), `studio_ui.css missing token: ${token}`);
  }
  const toastBlock = cssSource.slice(cssSource.indexOf("#toastMsg {"), cssSource.indexOf("}", cssSource.indexOf("#toastMsg {")) + 1);
  assert.ok(toastBlock.includes("top: 54px"), "Toast positioned cleanly below 46px header");
  assert.ok(toastBlock.includes("pointer-events: none"), "Toast never blocks timeline/stage clicks");

  // Zero duplicate DOM IDs
  const markup = htmlSource
    .replace(/<script[\s\S]*?<\/script>/gi, "")
    .replace(/<style[\s\S]*?<\/style>/gi, "")
    .replace(/<!--[\s\S]*?-->/g, "");
  const counts = new Map();
  for (const hit of markup.matchAll(/\bid="([^"]+)"/g)) {
    counts.set(hit[1], (counts.get(hit[1]) || 0) + 1);
  }
  const dups = [...counts.entries()].filter(([, n]) => n > 1);
  assert.deepEqual(dups, [], `Duplicate DOM IDs found: ${JSON.stringify(dups)}`);
});

test("Stage 2 4-Zone Layout: 6-section rail, Audio Suite in Drawer 2, 4 Inspector tabs, Splitter & Track order", () => {
  for (const section of ["library", "audio", "subtitles", "text", "framing", "tools"]) {
    assert.ok(htmlSource.includes(`data-drawer="${section}"`), `Missing rail item: ${section}`);
    assert.ok(htmlSource.includes(`data-drawer-panel="${section}"`), `Missing drawer panel: ${section}`);
  }
  assert.ok(htmlSource.includes('id="btnToggleLeftDrawer"'), "Collapsible drawer toggle present");
  assert.ok(htmlSource.includes('id="timelineSplitter"'), "Draggable timeline resize splitter present");

  // Stage 1 audio controls live inside #drawerPanelAudio (not hidden behind clip selection or advanced mode)
  const audioStart = htmlSource.indexOf('id="drawerPanelAudio"');
  const subsStart = htmlSource.indexOf('id="drawerPanelSubtitles"');
  assert.ok(audioStart > 0 && subsStart > audioStart);
  const audioDrawer = htmlSource.slice(audioStart, subsStart);
  for (const id of ["cpVocalIsolationSection", "cpAudioFilterSection", "cpSilenceSection", "btnCpSeparateAi", "afDenoise", "afHighpass", "afVoiceEnhance", "afLoudnorm", "silenceNoiseDb", "silenceMinSec", "btnPreviewSilenceCut", "btnApplySilenceCut", "drawerMusicList"]) {
    assert.ok(audioDrawer.includes(`id="${id}"`), `Audio drawer missing #${id}`);
  }

  // Strictly 4 short tabs in Right Inspector
  const tabBarStart = htmlSource.indexOf('<div class="panel-tabs">');
  const tabBarEnd = htmlSource.indexOf('</div>', tabBarStart);
  const tabBar = htmlSource.slice(tabBarStart, tabBarEnd);
  const tabMatches = [...tabBar.matchAll(/class="panel-tab(?:\s+[^"]*)?"/g)];
  assert.equal(tabMatches.length, 4, `Expected 4 compact Inspector tabs, got ${tabMatches.length}`);

  // Track visual order: Chữ & Title -> Phụ đề VI -> Phụ đề CN (collapsible) -> Video chính -> Âm thanh -> Nhạc & SFX
  const tracksStart = htmlSource.indexOf('id="timelineTracks"');
  const tracksEnd = htmlSource.indexOf('id="studioContextPanel"', tracksStart);
  const tracksHtml = htmlSource.slice(tracksStart, tracksEnd);
  const order = ["trackRowText", "aiTrackRow", "chineseTrackRow", "trackRowVideo", "trackRowAudio", "trackRowMusic"];
  const positions = order.map((id) => tracksHtml.indexOf(`id="${id}"`));
  for (let i = 0; i < positions.length; i++) {
    assert.ok(positions[i] >= 0, `Missing track #${order[i]}`);
    if (i > 0) assert.ok(positions[i] > positions[i - 1], `Track #${order[i]} must come after #${order[i - 1]}`);
  }
});

test("Stage 2 Readable Titles: cleans telegram_<32hex> hashes and prefers Vietnamese preview text", () => {
  const start = htmlSource.indexOf("    function cleanVideoFilename(raw) {");
  const end = htmlSource.indexOf("    function foldViSearch(str) {", start);
  assert.ok(start > 0 && end > start, "cleanVideoFilename/formatReadableVideoTitle helpers must exist");
  const ctx = vm.createContext({});
  vm.runInContext(htmlSource.slice(start, end), ctx);

  // Vietnamese preview wins over hash filename
  assert.equal(
    ctx.formatReadableVideoTitle({
      filename: "telegram_1409c851ce084a6fbfeaf22a5dc40654_飞机盒尺寸分享.mp4",
      preview_text: "Hộp giấy đóng hàng siêu cứng",
      preview_lang: "vi",
    }),
    "Hộp giấy đóng hàng siêu cứng"
  );
  // Without VI preview, strips telegram_<32hex>_ prefix and .mp4
  assert.equal(
    ctx.formatReadableVideoTitle({
      filename: "telegram_1409c851ce084a6fbfeaf22a5dc40654_飞机盒尺寸分享.mp4",
    }),
    "飞机盒尺寸分享"
  );
  // Strips Dubbed_ prefix cleanly
  assert.equal(ctx.cleanVideoFilename("Dubbed_My_Vlog_01.mp4"), "My Vlog 01");
  // Pure hash falls back to non-empty raw string
  assert.equal(ctx.cleanVideoFilename("telegram_1409c851ce084a6fbfeaf22a5dc40654.mp4"), "telegram_1409c851ce084a6fbfeaf22a5dc40654.mp4");
  // Null / empty input handled cleanly
  assert.equal(ctx.formatReadableVideoTitle(null), "Chưa chọn video...");
  assert.equal(ctx.cleanVideoFilename(""), "");
});

test("Stage 2 StudioUI controller: collapsible drawer, splitter clamp/reset, CN track toggle, live lists & proxy pill", () => {
  const storage = new Map();
  const els = new Map();
  const reg = (id, opts) => { const e = makeEl(id, opts); els.set(id, e); return e; };

  const railBtns = ["library", "audio", "subtitles", "text", "framing", "tools"].map((name, i) =>
    makeEl(`rail_${name}`, { tagName: "BUTTON", dataset: { drawer: name }, classes: i === 0 ? ["rail-item", "active"] : ["rail-item"] })
  );
  const drawerPanels = ["library", "audio", "subtitles", "text", "framing", "tools"].map((name, i) =>
    makeEl(`panel_${name}`, { dataset: { drawerPanel: name }, classes: i === 0 ? ["drawer-panel", "active"] : ["drawer-panel"] })
  );

  const statusEl = reg("studioSaveStatus");
  const emptyEl = reg("studioEmptyState");
  const playerEl = reg("mainPlayer", { src: "" });
  const tlContainer = reg("timelineContainer");
  const tlSplitter = reg("timelineSplitter");
  const stageEl = reg("centerStage", { clientHeight: 674 });
  const toggleBtn = reg("btnToggleLeftDrawer");
  const cnRow = reg("chineseTrackRow", { classes: ["track-row", "track-row-cn", "collapsed"] });
  const cnRowBtn = reg("btnToggleCnRow");
  const cnDrawerBtn = reg("btnToggleCnTrack");
  const proxyPill = reg("proxyStatusPill");
  const musicList = reg("drawerMusicList");
  const textList = reg("drawerTextOverlayList");
  const subList = reg("drawerSubtitleList");

  const calls = { switchedTabs: [], playhead: 0, previewResize: 0, deleted: [], selectedText: [] };
  let saveState = { dirty: false, saving: false, stem: "vid1", sourceVersion: "raw" };
  const musicClips = [{ id: "m1", name: "bgm.mp3", at: 1.5, dur: 5, volume: 0.7 }];
  const textClips = [{ id: "t1", kind: "title", text: "Tiêu đề mở đầu", at: 0, dur: 3 }];
  const body = { dataset: {}, classList: makeClassList([]) };
  const winListeners = {};

  const ctx = {
    console,
    innerHeight: 720,
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    document: {
      body,
      getElementById: (id) => els.get(id) || null,
      querySelectorAll: (sel) => {
        if (sel === ".rail-item[data-drawer]") return railBtns;
        if (sel === ".drawer-panel[data-drawer-panel]") return drawerPanels;
        return [];
      },
      createElement: (tag) => makeEl("", { tagName: tag }),
    },
    setTimeout: (fn) => { fn(); return 1; },
    setInterval: () => 1,
    addEventListener(ev, fn) { (winListeners[ev] ||= []).push(fn); },
    removeEventListener() {},
    currentVideo: { stem: "vid1", filename: "vid1.mp4" },
    currentSubtitles: [{ index: 1, start: 0.5, end: 2.0, text: "Xin chào các bạn" }],
    canvasSettings: { show_safe_guides: false },
    getTimelineSaveState: () => saveState,
    getMusicTrack: () => ({ clips: musicClips }),
    getTextTrack: () => ({ clips: textClips }),
    getOverlayTrack: () => ({ clips: [] }),
    switchTab: (tab) => calls.switchedTabs.push(tab),
    updatePlayhead: () => { calls.playhead += 1; },
    syncOriginalPreviewSize: () => { calls.previewResize += 1; },
    selectTextClip: (id) => calls.selectedText.push(id),
    deleteTextClipById: (id) => calls.deleted.push(id),
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(workspaceSource, ctx, { filename: "studio_workspace.js" });

  // 1. Default unlocked mode + active library drawer + populated lists
  assert.equal(body.classList.contains("studio-advanced-visible"), true);
  assert.equal(emptyEl.hidden, true);
  assert.equal(statusEl.dataset.state, "saved");
  assert.equal(musicList.children.length, 1);
  assert.equal(textList.children.length, 1);
  assert.equal(subList.children.length, 1);

  // 2. Switching rail tab opens drawer & syncs inspector; clicking active rail item collapses drawer
  ctx.StudioUI.openDrawer("audio", { toggleIfActive: true, syncInspector: true });
  assert.equal(body.classList.contains("drawer-collapsed"), false);
  assert.equal(drawerPanels[1].classList.contains("active"), true);
  assert.equal(storage.get("studio_drawer_tab"), "audio");

  ctx.StudioUI.openDrawer("audio", { toggleIfActive: true, syncInspector: true });
  assert.equal(body.classList.contains("drawer-collapsed"), true);
  assert.equal(toggleBtn.getAttribute("aria-expanded"), "false");

  // Re-open framing syncs right inspector to 'framing'
  ctx.StudioUI.openDrawer("framing", { toggleIfActive: true, syncInspector: true });
  assert.equal(body.classList.contains("drawer-collapsed"), false);
  assert.equal(calls.switchedTabs.at(-1), "framing");

  // 3. Draggable splitter height clamping & double-click reset
  ctx.StudioUI.setTimelineHeight(50, true);
  assert.equal(tlContainer.style.height, "185px", "Must clamp minimum timeline height to 185px");
  ctx.StudioUI.setTimelineHeight(9999, true);
  assert.equal(tlContainer.style.height, `${Math.floor(stageEl.clientHeight * 0.65)}px`, "Must clamp max timeline height to 65% of stage");
  tlSplitter.dispatch("dblclick");
  assert.equal(tlContainer.style.height, "", "Double-click splitter resets to responsive CSS default");
  assert.equal(storage.has("studio_timeline_height_px"), false);

  // 4. Chinese subtitle track toggle expands & collapses cleanly
  assert.equal(cnRow.classList.contains("collapsed"), true);
  ctx.StudioUI.toggleCnTrack();
  assert.equal(cnRow.classList.contains("collapsed"), false);
  assert.equal(cnRowBtn.getAttribute("aria-pressed"), "true");
  assert.equal(cnDrawerBtn.textContent, "Ẩn track Sub Trung");
  ctx.StudioUI.toggleCnTrack(false);
  assert.equal(cnRow.classList.contains("collapsed"), true);

  // 5. Proxy indicator pill reacts to proxy source URL
  assert.equal(proxyPill.classList.contains("visible"), false);
  playerEl.src = "/api/workflow/stream-file?path=proxy_raw.mp4";
  playerEl.dispatch("loadedmetadata");
  assert.equal(proxyPill.classList.contains("visible"), true);

  // 6. Real window resize event re-clamps a tall custom splitter height when viewport shrinks
  assert.ok(Array.isArray(winListeners.resize) && winListeners.resize.length > 0, "Must register window resize listener");
  stageEl.clientHeight = 854; // 900p viewport
  ctx.StudioUI.setTimelineHeight(450, true);
  assert.equal(tlContainer.style.height, "450px");
  stageEl.clientHeight = 674; // shrink to 720p viewport
  winListeners.resize.forEach((fn) => fn());
  assert.equal(tlContainer.style.height, `${Math.floor(674 * 0.65)}px`, "Window resize must re-clamp saved tall timeline height to <=65% of smaller stage");
});

test("Stage 2 Review Regressions: compact version switcher, safe guide toggle, Title Frame exit & no-clip audio status", () => {
  assert.ok(!htmlSource.includes("✨ Bản Hoàn Tất"), "updateVersionButtonsState must not inject verbose emoji string into Top Bar");
  assert.match(htmlSource, /updateSafeZoneOverlay\(\);\s*return;/, "Safe area guides still update when anti_reup_enabled is off");
  assert.ok(htmlSource.includes("document.body.dataset.studioContext === 'title'"), "switchTab cleanly exits Title Frame inspector takeover");
  const tlSource = fs.readFileSync(path.join(__dirname, "../../backend/static/js/timeline.js"), "utf8");
  const idxUpdateAf = tlSource.indexOf("updateAudioFiltersUI();", tlSource.indexOf("function updateClipPropsPanel()"));
  const idxNoClip = tlSource.indexOf("if (!clip)", tlSource.indexOf("function updateClipPropsPanel()"));
  assert.ok(
    idxUpdateAf > 0 && idxNoClip > idxUpdateAf,
    "updateClipPropsPanel must refresh Drawer 2 audio filters & vocal status before early-returning when no clip is selected"
  );
  assert.ok(!tlSource.includes("Đã tách sẵn (BS-RoFormer)"), "cpVocalStatusBadge text stays compact so it never overflows card header");
});
