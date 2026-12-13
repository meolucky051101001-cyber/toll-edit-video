const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");

const CORE_JS = path.join(__dirname, "../../backend/static/js/studio_core_actions.js");
const coreSource = fs.readFileSync(CORE_JS, "utf8");

function classList(initial = []) {
  const values = new Set(initial);
  return {
    add(...names) { names.filter(Boolean).forEach(name => values.add(name)); },
    remove(...names) { names.filter(Boolean).forEach(name => values.delete(name)); },
    contains(name) { return values.has(name); },
    toggle(name, force) {
      if (typeof force === "boolean") {
        if (force) values.add(name); else values.delete(name);
        return force;
      }
      if (values.has(name)) { values.delete(name); return false; }
      values.add(name); return true;
    },
  };
}

function createHarness({ loaded = false, advanced = false } = {}) {
  const elements = new Map();
  const coreButtons = [];
  const panelButtons = [];
  const commandButtons = [];
  let documentRef;
  const calls = { switchTabs: [], toast: [], command: [], buttonClicks: [], export: 0, capture: 0, voiceChanges: [], vocalChanges: [] };

  function makeElement(id, opts = {}) {
    const elementListeners = {};
    const attrs = new Map();
    const element = {
      id,
      dataset: { ...(opts.dataset || {}) },
      disabled: Boolean(opts.disabled),
      hidden: Boolean(opts.hidden),
      value: opts.value ?? "",
      innerHTML: opts.innerHTML ?? "",
      textContent: opts.textContent ?? "",
      innerText: opts.innerText ?? opts.textContent ?? "",
      title: opts.title || "",
      children: [],
      classList: classList(opts.classes || []),
      addEventListener(type, fn) { (elementListeners[type] ||= []).push(fn); },
      dispatch(type, payload = {}) { for (const fn of elementListeners[type] || []) fn(payload); },
      click() { if (!element.disabled) element.dispatch("click", { target: element, preventDefault() {} }); },
      focus() { if (documentRef) documentRef.activeElement = element; },
      blur() { if (documentRef && documentRef.activeElement === element) documentRef.activeElement = null; },
      setAttribute(name, value) { attrs.set(name, String(value)); element[name === "aria-expanded" ? "ariaExpanded" : name] = String(value); },
      getAttribute(name) { return attrs.get(name) ?? null; },
      removeAttribute(name) { attrs.delete(name); delete element[name]; },
      querySelectorAll() { return []; },
      appendChild(child) { element.children.push(child); return child; },
    };
    elements.set(id, element);
    return element;
  }

  const body = { dataset: {}, classList: classList(advanced ? ["studio-advanced-visible"] : []) };
  const document = {
    body,
    activeElement: null,
    getElementById(id) { return elements.get(id) || null; },
    querySelectorAll(selector) {
      if (selector === "[data-studio-core]") return coreButtons;
      if (selector === "[data-studio-panel]") return panelButtons;
      if (selector === "[data-studio-command]") return commandButtons;
      return [];
    },
  };
  documentRef = document;

  function registerCore(kind) {
    const button = makeElement("core-" + kind, { dataset: { studioCore: kind } });
    coreButtons.push(button); return button;
  }
  ["edit", "subtitles", "voice", "thumbnail", "all"].forEach(registerCore);
  function registerPanel(kind) {
    const button = makeElement("panel-" + kind, { dataset: { studioPanel: kind } });
    panelButtons.push(button); return button;
  }
  ["edit", "subtitles", "voice", "thumbnail", "text", "audio", "canvas", "watermark", "autovoice", "batch"].forEach(registerPanel);
  function registerCommand(command) {
    const button = makeElement("command-" + command, { dataset: { studioCommand: command } });
    commandButtons.push(button); return button;
  }
  ["copy", "paste", "duplicate", "split", "delete", "hook", "silence", "capture", "export", "advanced"].forEach(registerCommand);

  const panel = makeElement("studioContextPanel");
  const close = makeElement("studioContextClose");
  const title = makeElement("studioContextTitle");
  const subtitlesQuick = makeElement("studioSubtitlesQuick", { hidden: true });
  const voiceQuick = makeElement("studioVoiceQuick", { hidden: true });
  const audioQuick = makeElement("studioAudioQuick", { hidden: true });
  const featureCatalog = makeElement("studioFeatureCatalog", { hidden: true });
  const subtitlesRun = makeElement("studioSubtitlesRun");
  const voiceGenerate = makeElement("studioVoiceGenerate");
  const voiceCue = makeElement("studioVoiceCue");
  const voiceHint = makeElement("studioVoiceHint");
  const voiceReload = makeElement("studioVoiceReload", { hidden: true });
  const voicePreview = makeElement("studioVoicePreview");
  const quickVoice = makeElement("studioQuickVoiceSelect");
  const toolbarVoice = makeElement("toolbarVoiceSelect", { value: "voice-a", innerHTML: '<option value="voice-a">A</option><option value="voice-b">B</option>' });
  const quickVocal = makeElement("studioQuickVocalMode");
  const toolbarVocal = makeElement("toolbarVocalModeSelect", { value: "full", innerHTML: '<option value="full">Full</option><option value="no_vocals">No vocals</option>' });
  const originalTts = makeElement("btnManualTts");
  const cueButton = makeElement("btnVoiceoverCueToTrack");
  const cnButton = makeElement("btnManualCn");
  const translateButton = makeElement("btnManualTranslate");
  const duplicateButton = makeElement("btnTimelineDuplicate");
  const advancedToggle = makeElement("studioAdvancedToggle");
  const player = makeElement("mainPlayer");
  [panel, close, title, subtitlesQuick, voiceQuick, audioQuick, featureCatalog, subtitlesRun,
    voiceGenerate, voiceCue, voiceHint, voiceReload, voicePreview, quickVoice, toolbarVoice, quickVocal, toolbarVocal,
    originalTts, cueButton, cnButton, translateButton, duplicateButton, advancedToggle, player]
    .forEach(el => elements.set(el.id, el));

  let mediaLoaded = loaded;
  const context = {
    console, document, window: null, setInterval() { return 0; }, clearInterval() {},
    currentVideo: loaded ? { stem: "demo" } : null,
    currentVideoData: loaded ? { stem: "demo", chinese_subtitles: [], vietnamese_subtitles: [] } : null,
    currentSubtitles: [], _selectVideoSeq: 1, _activeManualAction: null, _activeTtsAction: null,
    videoClipsState: loaded ? [{ id: "clip-1" }] : [],
    hasLoadedStudioMedia() { return mediaLoaded; },
    showToast(message) { calls.toast.push(String(message)); },
    switchTab(tab) { calls.switchTabs.push(tab); },
    openExportModal() { calls.export += 1; },
    captureThumbnailFromVideo: async () => { calls.capture += 1; },
    onToolbarVoiceChange(value) { calls.voiceChanges.push(value); },
    onToolbarVocalModeChange(value) { calls.vocalChanges.push(value); },
  };
  context.window = context;

  originalTts.addEventListener("click", () => calls.buttonClicks.push("btnManualTts"));
  cueButton.addEventListener("click", () => calls.buttonClicks.push("btnVoiceoverCueToTrack"));
  advancedToggle.addEventListener("click", () => { calls.buttonClicks.push("advanced"); body.classList.add("studio-advanced-visible"); });
  for (const name of ["copySelectedClip", "pasteCopiedClip", "duplicateSelectedClip", "splitCurrentClip", "deleteSelectedClip", "moveSelectedClipToHook", "autoCutTimelineSilences"]) {
    context[name] = () => calls.command.push(name);
  }
  vm.runInNewContext(coreSource, context, { filename: CORE_JS });
  return {
    context, document, body, elements, coreButtons, panelButtons, commandButtons, calls,
    close, title, subtitlesQuick, voiceQuick, audioQuick, featureCatalog, subtitlesRun,
    voiceGenerate, voiceCue, voiceHint, voiceReload, voicePreview, quickVoice, toolbarVoice, quickVocal, toolbarVocal,
    originalTts, cueButton, duplicateButton, advancedToggle,
    setLoaded(value) { mediaLoaded = Boolean(value); },
  };
}

test("openPanel routes core kinds, gates media, and never enables advanced mode", () => {
  const h = createHarness({ loaded: false });
  const trigger = h.coreButtons.find(button => button.dataset.studioCore === "edit");
  assert.equal(h.context.StudioCoreActions.openPanel("edit", trigger), false);
  assert.equal(h.body.classList.contains("studio-context-open"), false);
  assert.equal(h.calls.toast.length, 1);

  h.setLoaded(true);
  assert.equal(h.context.StudioCoreActions.openPanel("edit", trigger), true);
  assert.equal(h.body.classList.contains("studio-context-open"), true);
  assert.equal(h.body.dataset.studioContext, "edit");
  assert.equal(h.title.textContent, "Cắt & chỉnh đoạn");
  assert.deepEqual(h.calls.switchTabs, ["clip-props"]);
  assert.equal(h.body.classList.contains("studio-advanced-visible"), false);
  assert.equal(h.document.activeElement, h.close);
  assert.equal(trigger.getAttribute("aria-expanded"), "true");

  h.context.StudioCoreActions.closePanel();
  assert.equal(h.body.classList.contains("studio-context-open"), false);
  assert.equal(h.body.dataset.studioContext, undefined);
  assert.equal(h.document.activeElement, trigger);
  assert.equal(trigger.getAttribute("aria-expanded"), "false");
});

test("all feature catalog exposes every existing panel route, including no-media tools", () => {
  const h = createHarness({ loaded: false });
  assert.equal(h.context.StudioCoreActions.openPanel("all", h.coreButtons.at(-1)), true);
  assert.equal(h.body.dataset.studioContext, "all");
  assert.equal(h.featureCatalog.hidden, false);
  assert.equal(h.title.textContent, "Tất cả công cụ");
  assert.equal(h.body.classList.contains("studio-advanced-visible"), false);

  h.setLoaded(true);
  const expected = new Map([
    ["edit", "clip-props"], ["subtitles", "subtitle-style"], ["voice", "subtitle-style"],
    ["thumbnail", "thumbnail"], ["text", "text-props"], ["audio", "text-props"],
    ["canvas", "framing"], ["watermark", "watermark"], ["autovoice", "voice-picker"],
    ["batch", "batch-folder"],
  ]);
  for (const button of h.panelButtons) {
    h.context.StudioCoreActions.openPanel("all", null);
    button.click();
    assert.equal(h.body.dataset.studioContext, button.dataset.studioPanel);
  }
  assert.deepEqual(h.calls.switchTabs.slice(-expected.size), [...expected.values()]);
  assert.equal(h.audioQuick.hidden, true);
  h.context.StudioCoreActions.openPanel("audio");
  assert.equal(h.audioQuick.hidden, false);
  assert.equal(h.body.dataset.studioContext, "audio");
});

test("sync reflects media readiness, subtitles, translated cues, busy actions, and select mirrors", () => {
  const h = createHarness({ loaded: false });
  h.context.StudioCoreActions.sync();
  for (const kind of ["edit", "subtitles", "voice", "thumbnail"]) {
    assert.equal(h.coreButtons.find(b => b.dataset.studioCore === kind).disabled, true);
  }
  assert.equal(h.coreButtons.find(b => b.dataset.studioCore === "all").disabled, false);
  assert.equal(h.subtitlesRun.disabled, true);
  assert.equal(h.voiceGenerate.disabled, true);
  assert.equal(h.voiceCue.disabled, true);
  assert.equal(h.quickVoice.disabled, true);
  assert.equal(h.quickVocal.disabled, true);

  h.setLoaded(true);
  h.context.StudioCoreActions.sync();
  assert.equal(h.subtitlesRun.disabled, false);
  assert.equal(h.subtitlesRun.textContent, "Tạo & dịch phụ đề");
  assert.equal(h.voiceGenerate.disabled, true);
  assert.equal(h.voiceHint.textContent.includes("Tạo hoặc thêm"), true);

  h.context.currentSubtitles = [{ index: 1, text: "Xin chào" }];
  h.context.StudioCoreActions.sync();
  assert.equal(h.voiceGenerate.disabled, false);
  assert.equal(h.voiceCue.disabled, false);
  assert.equal(h.voiceHint.textContent.includes("Chọn giọng"), true);
  assert.equal(h.quickVoice.innerHTML, h.toolbarVoice.innerHTML);
  assert.equal(h.quickVocal.innerHTML, h.toolbarVocal.innerHTML);

  h.context._activeManualAction = { stem: "demo" };
  h.context.StudioCoreActions.sync();
  assert.equal(h.subtitlesRun.disabled, true);
  assert.equal(h.voiceGenerate.disabled, true);
  assert.equal(h.voiceCue.disabled, true);
  assert.equal(h.quickVoice.disabled, true);
  assert.equal(h.quickVocal.disabled, true);
  h.context._activeManualAction = null;

  h.originalTts.disabled = true;
  h.context.StudioCoreActions.sync();
  assert.equal(h.voiceGenerate.disabled, true);
  h.originalTts.disabled = false;
});

test("empty voice catalog shows explicit fallback and blocks voice actions", async () => {
  const h = createHarness({ loaded: true });
  h.toolbarVoice.value = "";
  h.toolbarVoice.innerHTML = "";
  h.context.currentSubtitles = [{ index: 1, text: "Xin chào" }];
  h.context.StudioCoreActions.sync();
  assert.equal(h.quickVoice.innerHTML, '<option value="">Chưa tải được giọng đọc</option>');
  assert.equal(h.voiceReload.hidden, false);
  assert.equal(h.voicePreview.disabled, true);
  assert.equal(h.voiceGenerate.disabled, true);
  assert.equal(h.voiceCue.disabled, true);
  assert.equal(await h.context.StudioCoreActions.run("voice"), false);
  assert.equal(h.body.dataset.studioContext, "voice");
  assert.equal(h.calls.buttonClicks.length, 0);
});

test("voice and vocal quick controls mirror canonical controls without changing advanced mode", () => {
  const h = createHarness({ loaded: true });
  h.context.StudioCoreActions.openPanel("voice");
  h.quickVoice.value = "voice-b";
  h.quickVoice.dispatch("change");
  assert.equal(h.toolbarVoice.value, "voice-b");
  assert.deepEqual(h.calls.voiceChanges, ["voice-b"]);
  h.quickVocal.value = "no_vocals";
  h.quickVocal.dispatch("change");
  assert.equal(h.toolbarVocal.value, "no_vocals");
  assert.deepEqual(h.calls.vocalChanges, ["no_vocals"]);
  assert.equal(h.body.classList.contains("studio-advanced-visible"), false);
});

test("run routes copy/paste/duplicate/split/delete plus hook and silence only when media is ready", async () => {
  const h = createHarness({ loaded: false });
  assert.equal(await h.context.StudioCoreActions.run("copy"), false);
  assert.deepEqual(h.calls.command, []);

  h.setLoaded(true);
  for (const [action, globalName] of [["copy", "copySelectedClip"], ["paste", "pasteCopiedClip"], ["duplicate", "duplicateSelectedClip"], ["split", "splitCurrentClip"], ["delete", "deleteSelectedClip"], ["hook", "moveSelectedClipToHook"], ["silence", "autoCutTimelineSilences"]]) {
    assert.equal(await h.context.StudioCoreActions.run(action), true, action);
    assert.equal(h.calls.command.at(-1), globalName, action);
  }
});

test("run subtitles performs guarded CN then translation pipeline and rejects stale selection", async () => {
  const h = createHarness({ loaded: true });
  const runs = [];
  h.context.runManualJob = async kind => {
    runs.push(kind);
    if (kind === "cn") h.context.currentVideoData.chinese_subtitles = [{ index: 1, text: "原文" }];
    if (kind === "translate") h.context.currentSubtitles = [{ index: 1, text: "Bản dịch" }];
  };
  assert.equal(await h.context.StudioCoreActions.run("subtitles"), true);
  assert.deepEqual(runs, ["cn", "translate"]);
  assert.equal(h.subtitlesRun.disabled, false);
  assert.equal(h.subtitlesRun.textContent, "Dịch sang tiếng Việt");

  h.context.currentVideoData.chinese_subtitles = [];
  h.context.currentSubtitles = [];
  runs.length = 0;
  h.context.runManualJob = async kind => {
    runs.push(kind);
    if (kind === "cn") {
      h.context.currentVideoData.chinese_subtitles = [{ index: 1, text: "原文" }];
      h.context._selectVideoSeq += 1;
    }
  };
  assert.equal(await h.context.StudioCoreActions.run("subtitles"), false);
  assert.deepEqual(runs, ["cn"]);

  h.context._activeManualAction = { stem: "demo" };
  assert.equal(await h.context.StudioCoreActions.run("subtitles"), false);
  h.context._activeManualAction = null;
});

test("run voice, cue, capture, export, and advanced preserve panel/feature state", async () => {
  const h = createHarness({ loaded: true });
  h.context.currentSubtitles = [{ index: 1, text: "Xin chào" }];
  assert.equal(await h.context.StudioCoreActions.run("voice"), true);
  assert.deepEqual(h.calls.buttonClicks, ["btnManualTts"]);
  assert.equal(await h.context.StudioCoreActions.run("cue"), true);
  assert.deepEqual(h.calls.buttonClicks, ["btnManualTts", "btnVoiceoverCueToTrack"]);
  assert.equal(await h.context.StudioCoreActions.run("capture"), true);
  assert.equal(h.calls.capture, 1);

  h.context.StudioCoreActions.openPanel("voice");
  assert.equal(await h.context.StudioCoreActions.run("export"), true);
  assert.equal(h.calls.export, 1);
  assert.equal(h.body.classList.contains("studio-context-open"), false);

  assert.equal(await h.context.StudioCoreActions.run("advanced"), true);
  assert.equal(h.body.classList.contains("studio-advanced-visible"), true);
  assert.deepEqual(h.calls.buttonClicks, ["btnManualTts", "btnVoiceoverCueToTrack", "advanced"]);

  const h2 = createHarness({ loaded: true, advanced: true });
  assert.equal(await h2.context.StudioCoreActions.run("advanced"), true);
  assert.deepEqual(h2.calls.buttonClicks, []);
});

test("voice/cue without translated cues opens subtitle context instead of invoking originals", async () => {
  const h = createHarness({ loaded: true });
  assert.equal(await h.context.StudioCoreActions.run("voice"), false);
  assert.equal(h.body.dataset.studioContext, "subtitles");
  assert.equal(h.calls.buttonClicks.length, 0);
  h.context.StudioCoreActions.closePanel();
  assert.equal(await h.context.StudioCoreActions.run("cue"), false);
  assert.equal(h.body.dataset.studioContext, "subtitles");
});
