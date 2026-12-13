const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');
const assert = require('node:assert/strict');

const TITLE_JS = path.join(__dirname, '../../backend/static/js/studio_title_frames.js');
const titleSource = fs.readFileSync(TITLE_JS, 'utf8');
const timelineSource = fs.readFileSync(path.join(__dirname, '../../backend/static/js/timeline.js'), 'utf8');
const timeCore = require('../../backend/static/js/timeline_time_core.js');
const plain = value => JSON.parse(JSON.stringify(value));
const reply = (data, ok = true) => ({ ok, json: async () => data });
const voiceResult = { duration: 2.5, data_url: 'data:audio/wav;base64,UklGRg==' };
function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
async function until(predicate) {
  for (let i = 0; i < 40; i++) {
    if (predicate()) return;
    await new Promise(setImmediate);
  }
  assert.fail('Expected asynchronous stage was not reached');
}

function harness({ fetch = async () => reply(voiceResult), loaded = true, duration = 20, at = 3 } = {}) {
  const textTrack = { type: 'text', clips: [] };
  const musicTrack = { type: 'audio', clips: [] };
  const calls = { requests: [], history: [], toast: [], panels: [], flush: 0, dirty: 0, audioSync: 0 };
  const elements = new Map([
    ['studioTitleQuick', {}],
    ['titleFrameSpeak', { disabled: false, innerText: 'Lồng tiếng title' }],
    ['toolbarVoiceSelect', { value: 'vieneu-trucly', innerHTML: '<option>voice</option>' }],
  ]);
  const context = {
    console, AbortController, URL,
    document: {
      readyState: 'loading', activeElement: null,
      getElementById(id) { return elements.get(id) || null; },
      addEventListener() {}, querySelectorAll() { return []; },
    },
    location: { href: 'http://studio.test/workflow', origin: 'http://studio.test' },
    currentVideo: { stem: 'title-source' }, currentVideoVersion: 'raw', _selectVideoSeq: 11,
    currentSubtitles: [{ index: 1, start: 0, end: 20, text: 'Subtitle must stay independent' }],
    currentVideoData: { vietnamese_subtitles: [{ text: 'Stored subtitle must stay independent' }] },
    selectedTextClipId: null, _activeTtsAction: null, _activeManualAction: null,
    videoClipsState: [{ id: 'video', start: 0, end: duration, at: 0 }],
    mainPlayer: { duration: 100 },
    clipDurOf(clip) { return clip.end - clip.start; },
    hasLoadedStudioMedia() { return loaded; },
    getEditedTimelineTime() { return at; },
    getTextTrack() { return textTrack; }, getMusicTrack() { return musicTrack; },
    newTextClip() { return { id: 'title-' + (textTrack.clips.length + 1) }; },
    pushTimelineHistory(label) { calls.history.push({ label, text: plain(textTrack), audio: plain(musicTrack) }); },
    markTimelineProjectDirty() { calls.dirty++; },
    showToast(message) { calls.toast.push(message); },
    StudioCoreActions: { openPanel(kind) { calls.panels.push(kind); return true; } },
    renderTextOverlayTrack() {}, renderTextOverlayPreview() {}, renderMusicTrack() {}, updateSubtitlesOverlay() {},
    syncMusicTrackPreview() { calls.audioSync++; },
    flushPendingSubtitleSave() { calls.flush++; throw new Error('Title must not depend on pending subtitle save'); },
    studioJsonHeaders() { return { 'Content-Type': 'application/json', 'X-Control-Token': 'test-token' }; },
    async fetch(url, options) { calls.requests.push({ url, options }); return fetch(url, options); },
    FileReader: class {
      readAsDataURL(blob) { this.result = blob.dataURL; queueMicrotask(() => this.onload()); }
    },
  };
  context.window = context;
  vm.createContext(context);
  vm.runInContext(titleSource, context, { filename: TITLE_JS });
  return { context, api: context.StudioTitleFrames, textTrack, musicTrack, calls, elements,
    setLoaded(value) { loaded = value; }, setAt(value) { at = value; } };
}
function titled(h, text = '  Title riêng  ') {
  const clip = h.api.create('black');
  h.api.update('text', text);
  return clip;
}
function unrelatedAudio() {
  return [{ id: 'music', src: 'data:audio/wav;base64,bXVzaWM=', at: 0, dur: 20 },
    { id: 'other-title-voice', titleClipId: 'another-title', src: 'data:audio/wav;base64,b3RoZXI=', at: 8, dur: 2 }];
}

test('actual module creates independent black/white title presets without changing subtitles', () => {
  const h = harness();
  const subtitles = JSON.stringify([h.context.currentSubtitles, h.context.currentVideoData]);
  const black = h.api.create('black');
  const white = h.api.create('white');
  assert.notEqual(black.id, white.id);
  assert.deepEqual([black.kind, black.text, black.at, black.dur], ['title', '', 3, 4]);
  assert.deepEqual(plain(black.titleFrame), { background: '#000000', heightPct: 0.14, hideSubtitles: true });
  assert.equal(black.style.color, '#FFFFFF');
  assert.equal(white.titleFrame.background, '#FFFFFF');
  assert.equal(white.style.color, '#000000');
  assert.equal(black.style.outlineWidth, 0);
  assert.equal(white.style.bold, true);
  assert.equal(white.boxWidthLocked, true);
  h.api.update('text', 'Only the white frame');
  h.api.preset('black');
  assert.equal(white.text, 'Only the white frame');
  assert.equal(black.text, '');
  assert.equal(white.titleFrame.background, '#000000');
  assert.equal(JSON.stringify([h.context.currentSubtitles, h.context.currentVideoData]), subtitles);
  assert.deepEqual(h.calls.panels, ['title', 'title']);
});

test('creation uses edited timeline end rather than source duration and requires loaded media', () => {
  const h = harness({ duration: 6, at: 999 });
  const clip = h.api.create();
  assert.ok(Math.abs(clip.at - 5.9) < 1e-9);
  assert.ok(Math.abs(clip.at + clip.dur - 6) < 1e-9);
  h.setLoaded(false);
  assert.equal(h.api.create(), null);
  assert.equal(h.textTrack.clips.length, 1);
  assert.equal(harness({ duration: 0.05 }).api.create(), null);
});

test('timing and geometry updates stay within video and frame bounds; invalid numbers do nothing', () => {
  const h = harness({ duration: 10, at: 2 });
  const clip = titled(h);
  h.api.update('start', -4); assert.equal(clip.at, 0);
  h.api.update('duration', 999); assert.equal(clip.dur, 10);
  h.api.update('duration', -3); assert.equal(clip.dur, 0.1);
  h.api.update('start', 999); assert.equal(clip.at, 9.9);
  h.api.update('width', 1000); assert.equal(clip.boxWidthPct, 1); assert.equal(clip.pos.x, 0.5);
  h.api.update('width', -5); assert.equal(clip.boxWidthPct, 0.2);
  h.api.update('height', 1000); assert.equal(clip.titleFrame.heightPct, 0.6);
  h.api.update('x', -100); assert.equal(clip.pos.x, 0.1);
  h.api.update('y', -100); assert.equal(clip.pos.y, 0.3);
  h.api.update('x', 200); assert.equal(clip.pos.x, 0.9);
  h.api.update('y', 200); assert.equal(clip.pos.y, 0.7);
  h.api.update('height', -1); assert.equal(clip.titleFrame.heightPct, 0.04);
  h.api.update('font', 0); assert.equal(clip.style.fontSize, 20);
  h.api.update('font', 1000); assert.equal(clip.style.fontSize, 220);
  const before = JSON.stringify(clip), history = h.calls.history.length;
  for (const value of [NaN, Infinity, 'not a number']) assert.equal(h.api.update('start', value), false);
  assert.equal(JSON.stringify(clip), before);
  assert.equal(h.calls.history.length, history);
  h.api.update('text', 'x'.repeat(1200)); assert.equal(clip.text.length, 1000);
});

test('subtitle hiding uses enabled title intervals with an exclusive end', () => {
  const h = harness({ at: 3 });
  const clip = h.api.create();
  h.textTrack.clips.push({ id: 'generic', kind: 'text', at: 0, dur: 20, titleFrame: { hideSubtitles: true } });
  assert.equal(h.api.hidesSubtitlesAt(0), false);
  assert.equal(h.api.hidesSubtitlesAt(2.999), false);
  assert.equal(h.api.hidesSubtitlesAt(3), true);
  assert.equal(h.api.hidesSubtitlesAt(6.999), true);
  assert.equal(h.api.hidesSubtitlesAt(7), false);
  h.api.update('hide', false);
  assert.equal(h.api.hidesSubtitlesAt(4), false);
  assert.equal(clip.titleFrame.hideSubtitles, false);
});

test('editing text unlinks only that title voice while identical text preserves it', () => {
  const h = harness();
  const clip = titled(h, 'Original');
  const keep = unrelatedAudio();
  const linked = { id: 'own', titleClipId: clip.id, at: clip.at, dur: 2 };
  h.musicTrack.clips = [...keep, linked];
  clip.titleVoice = { text: clip.text, duration: 2 };
  h.api.update('text', 'Original');
  assert.ok(h.musicTrack.clips.includes(linked));
  h.api.update('text', 'Edited');
  assert.deepEqual(h.musicTrack.clips, keep);
  assert.equal(clip.titleVoice, undefined);
  assert.equal(h.calls.audioSync, 1);
});

test('title timing keeps its linked voice synchronized and cannot trim below its duration', () => {
  const h = harness();
  const clip = titled(h);
  const linked = { id: 'own', titleClipId: clip.id, at: clip.at, dur: 5 };
  const keep = unrelatedAudio();
  h.musicTrack.clips = [...keep, linked];
  h.api.update('duration', 0.1); assert.equal(clip.dur, 5);
  h.api.update('start', 100); assert.equal(clip.at, 15); assert.equal(linked.at, 15);
  clip.at = 7; h.api.sync(); assert.equal(linked.at, 7);
  assert.equal(keep[1].at, 8);
  assert.equal(h.calls.dirty > 0, true);
});

test('remove records a restorable project state and removes only selected title and its voice', () => {
  const h = harness();
  const first = titled(h, 'First');
  const second = h.api.create('white');
  const keep = unrelatedAudio();
  h.musicTrack.clips = [...keep, { id: 'own', titleClipId: second.id, at: 3, dur: 2 }];
  const before = plain({ text: h.textTrack, audio: h.musicTrack });
  assert.equal(h.api.remove(), true);
  assert.deepEqual(h.textTrack.clips, [first]);
  assert.deepEqual(h.musicTrack.clips, keep);
  assert.equal(h.context.selectedTextClipId, null);
  assert.equal(h.api.current(), null);
  const saved = h.calls.history.at(-1);
  assert.deepEqual({ text: saved.text, audio: saved.audio }, before);
  assert.equal(h.api.remove(), false);
});

test('speak sends title text and chosen voice, embeds audio, and replaces only its own voice', async () => {
  const h = harness();
  const clip = titled(h);
  const subtitles = JSON.stringify(h.context.currentSubtitles);
  const keep = unrelatedAudio();
  h.musicTrack.clips = [...keep, { id: 'old-own', titleClipId: clip.id, at: 3, dur: 1 }];
  assert.equal(await h.api.speak(), true);
  const [{ url, options }] = h.calls.requests;
  assert.equal(url, '/api/workflow/manual/synthesize-cue');
  assert.deepEqual(JSON.parse(options.body), { stem: 'title-source', voice_id: 'vieneu-trucly', text: 'Title riêng', target_duration: 4 });
  assert.equal(options.headers['X-Control-Token'], 'test-token');
  assert.ok(options.signal instanceof AbortSignal);
  assert.equal(h.calls.flush, 0);
  assert.equal(JSON.stringify(h.context.currentSubtitles), subtitles);
  assert.deepEqual(h.musicTrack.clips.slice(0, 2), keep);
  const voice = h.musicTrack.clips[2];
  assert.equal(voice.titleClipId, clip.id);
  assert.equal(voice.src, voiceResult.data_url);
  assert.deepEqual([voice.at, voice.dur, voice.volume, voice.muted, voice.duck], [3, 2.5, 1, false, false]);
  assert.equal(clip.titleVoice.text, clip.text);
  assert.equal(clip.titleVoice.voiceId, 'vieneu-trucly');
  assert.equal(h.context._activeTtsAction, null);
  assert.equal(h.elements.get('titleFrameSpeak').disabled, false);
});

test('same-origin stream audio is embedded before being attached', async () => {
  const h = harness({ fetch: async (url) => url === '/api/workflow/manual/synthesize-cue'
    ? reply({ duration: 5, audio_url: '/api/workflow/stream-file?path=title.wav' })
    : { ok: true, blob: async () => ({ size: 12, dataURL: voiceResult.data_url }) } });
  const clip = titled(h);
  assert.equal(await h.api.speak(), true);
  assert.equal(h.calls.requests.length, 2);
  assert.equal(new URL(h.calls.requests[1].url).pathname, '/api/workflow/stream-file');
  assert.equal(h.musicTrack.clips[0].src, voiceResult.data_url);
  assert.equal(clip.dur, 5);
});

const staleChanges = {
  text(h, clip) { h.api.update('text', clip.text + ' changed'); },
  start(h) { h.api.update('start', 5); },
  duration(h) { h.api.update('duration', 6); },
  deleted(h) { h.api.remove(); },
  stem(h) { h.context.currentVideo = { stem: 'other' }; },
  version(h) { h.context.currentVideoVersion = 'final'; },
  selection(h) { h.context._selectVideoSeq++; },
};
for (const [change, mutate] of Object.entries(staleChanges)) {
  test('synthesis JSON arriving after ' + change + ' changed is ignored', async () => {
    const json = deferred(); let reading = false;
    const h = harness({ fetch: async () => ({ ok: true, json() { reading = true; return json.promise; } }) });
    const clip = titled(h);
    const keep = unrelatedAudio(); h.musicTrack.clips = [...keep];
    const running = h.api.speak(); await until(() => reading);
    mutate(h, clip);
    json.resolve(voiceResult);
    assert.equal(await running, false);
    assert.deepEqual(h.musicTrack.clips, keep);
    assert.equal(clip.titleVoice, undefined);
    assert.equal(h.context._activeTtsAction, null);
  });
}
for (const change of ['text', 'deleted', 'stem', 'version', 'selection']) {
  test('second audio fetch arriving after ' + change + ' changed is ignored', async () => {
    const audio = deferred(); let downloading = false;
    const h = harness({ fetch: async url => {
      if (url === '/api/workflow/manual/synthesize-cue') return reply({ duration: 2, audio_url: '/api/workflow/stream-file?path=old.wav' });
      downloading = true; return audio.promise;
    } });
    const clip = titled(h), keep = unrelatedAudio(); h.musicTrack.clips = [...keep];
    const running = h.api.speak(); await until(() => downloading);
    staleChanges[change](h, clip);
    audio.resolve({ ok: true, blob: async () => ({ size: 12, dataURL: voiceResult.data_url }) });
    assert.equal(await running, false);
    assert.deepEqual(h.musicTrack.clips, keep);
    assert.equal(clip.titleVoice, undefined);
    assert.equal(h.context._activeTtsAction, null);
  });
}

test('synthesis is single flight and an HTTP error unlocks a successful retry', async () => {
  const response = deferred(); let attempts = 0;
  const h = harness({ fetch: async () => ++attempts === 1 ? response.promise : reply(voiceResult) });
  titled(h);
  const running = h.api.speak();
  assert.equal(h.elements.get('titleFrameSpeak').disabled, true);
  assert.equal(await h.api.speak(), false);
  assert.equal(attempts, 1);
  response.resolve(reply({ detail: 'Provider failed' }, false));
  assert.equal(await running, false);
  assert.equal(h.context._activeTtsAction, null);
  assert.equal(h.elements.get('titleFrameSpeak').disabled, false);
  assert.equal(h.elements.get('titleFrameSpeak').innerText, 'Lồng tiếng title');
  assert.equal(await h.api.speak(), true);
  assert.equal(attempts, 2);
  assert.ok(h.calls.toast.some(message => message.includes('Provider failed')));
});

for (const data of [
  { duration: 0, data_url: voiceResult.data_url },
  { duration: 50, data_url: voiceResult.data_url },
  { duration: 2, audio_url: 'https://other.test/api/workflow/stream-file?path=x.wav' },
  { duration: 2, audio_url: '/unsafe/server-file.wav' },
]) {
  test('invalid synthesis result is rejected without replacing existing audio: ' + JSON.stringify(data), async () => {
    const h = harness({ fetch: async () => reply(data) });
    const clip = titled(h), keep = unrelatedAudio();
    h.musicTrack.clips = [...keep, { id: 'old', titleClipId: clip.id, at: 3, dur: 2 }];
    const before = JSON.stringify(h.musicTrack.clips);
    assert.equal(await h.api.speak(), false);
    assert.equal(JSON.stringify(h.musicTrack.clips), before);
    assert.equal(h.context._activeTtsAction, null);
    assert.equal(h.elements.get('titleFrameSpeak').disabled, false);
    assert.equal(h.calls.requests.length, 1);
  });
}

test('another active TTS/manual action blocks synthesis and blank/short titles cannot speak', async () => {
  const h = harness();
  const clip = h.api.create();
  assert.equal(await h.api.speak(), false);
  h.api.update('text', 'Read me');
  for (const field of ['_activeTtsAction', '_activeManualAction']) {
    const other = { id: 'other-action' }; h.context[field] = other;
    assert.equal(await h.api.speak(), false);
    assert.equal(h.context[field], other); h.context[field] = null;
  }
  h.api.update('duration', 0.1);
  assert.equal(clip.dur, 0.1);
  assert.equal(await h.api.speak(), false);
  assert.equal(h.calls.requests.length, 0);
});


test('final-source titles keep subtitle hiding opt-in while raw-source titles hide by default', () => {
  const h = harness();
  h.context.currentVideoVersion = 'final';
  const finalTitle = h.api.create('white');
  assert.equal(finalTitle.titleFrame.hideSubtitles, false);
  assert.equal(h.api.hidesSubtitlesAt(finalTitle.at), false);
  h.api.update('hide', true);
  assert.equal(h.api.hidesSubtitlesAt(finalTitle.at), true);
  h.context.currentVideoVersion = 'raw';
  assert.equal(h.api.create().titleFrame.hideSubtitles, true);
});

test('remove(id) deletes the requested title and its voice even when a different title is selected', () => {
  const h = harness();
  const first = titled(h, 'First'), second = h.api.create('white');
  h.musicTrack.clips = [{ id: 'first-voice', titleClipId: first.id }, { id: 'second-voice', titleClipId: second.id }];
  assert.equal(h.api.remove(first.id), true);
  assert.deepEqual(h.textTrack.clips.map(clip => clip.id), [second.id]);
  assert.deepEqual(h.musicTrack.clips.map(clip => clip.id), ['second-voice']);
  assert.equal(h.api.remove('missing'), false);
});

test('title speech works with no subtitle cues and does not flush a pending subtitle save', async () => {
  const h = harness();
  titled(h, 'No subtitles needed');
  h.context.currentSubtitles = [];
  h.context.currentVideoData.vietnamese_subtitles = [];
  assert.equal(await h.api.speak(), true);
  assert.equal(h.calls.flush, 0);
  assert.equal(h.context.currentSubtitles.length, 0);
  assert.equal(JSON.parse(h.calls.requests[0].options.body).text, 'No subtitles needed');
});

for (const failure of ['network', 'json']) {
  test(failure + ' failure releases synthesis state for retry', async () => {
    let attempts = 0;
    const h = harness({ fetch: async () => {
      if (++attempts > 1) return reply(voiceResult);
      if (failure === 'network') throw new Error('Offline');
      return { ok: true, json: async () => { throw new Error('Invalid JSON'); } };
    } });
    titled(h);
    assert.equal(await h.api.speak(), false);
    assert.equal(h.context._activeTtsAction, null);
    assert.equal(h.elements.get('titleFrameSpeak').disabled, false);
    assert.equal(await h.api.speak(), true);
    assert.equal(h.musicTrack.clips.length, 1);
  });
}

test('cancelled delayed speech cannot attach audio or clear a newer action', async () => {
  const json = deferred(); let reading = false;
  const h = harness({ fetch: async () => ({ ok: true, json() { reading = true; return json.promise; } }) });
  titled(h);
  const running = h.api.speak(); await until(() => reading);
  const action = h.context._activeTtsAction;
  action.cancelled = true; action.controller.abort();
  const newer = { stem: 'new-source' }; h.context._activeTtsAction = newer;
  json.resolve(voiceResult);
  assert.equal(await running, false);
  assert.equal(h.musicTrack.clips.length, 0);
  assert.equal(h.context._activeTtsAction, newer);
  assert.equal(h.elements.get('titleFrameSpeak').disabled, true);
});

test('oversized downloaded audio preserves existing voice and unlocks controls', async () => {
  const h = harness({ fetch: async url => url === '/api/workflow/manual/synthesize-cue'
    ? reply({ duration: 2, audio_url: '/api/workflow/stream-file?path=large.wav' })
    : { ok: true, blob: async () => ({ size: 8 * 1024 * 1024 + 1 }) } });
  const clip = titled(h);
  h.musicTrack.clips = [{ id: 'old', titleClipId: clip.id, src: voiceResult.data_url }];
  assert.equal(await h.api.speak(), false);
  assert.equal(h.musicTrack.clips[0].id, 'old');
  assert.equal(h.context._activeTtsAction, null);
  assert.equal(h.elements.get('titleFrameSpeak').disabled, false);
});

// Load the real timeline as well for project/export and actual undo/redo integration.
function integratedHarness() {
  const h = harness();
  const storage = new Map();
  Object.assign(h.context, {
    localStorage: { getItem(k) { return storage.get(k) || null; }, setItem(k, v) { storage.set(k, v); }, removeItem(k) { storage.delete(k); } },
    addEventListener() {}, setTimeout() { return 1; }, clearTimeout() {}, setInterval() { return 1; }, clearInterval() {},
    requestAnimationFrame(fn) { fn(); return 1; }, cancelAnimationFrame() {},
    navigator: { userAgent: 'node' }, canvasSettings: { aspect_ratio: '9:16' },
    mainPlayer: { duration: 20, currentTime: 3, paused: true, playbackRate: 1, src: '/input.mp4', addEventListener() {}, load() {}, play() { return Promise.resolve(); }, pause() {} },
    ...timeCore,
  });
  Object.assign(h.context.document, {
    visibilityState: 'visible', querySelector() { return null; },
    createElement() { return { style: {}, dataset: {}, classList: { add() {}, remove() {}, toggle() {} }, appendChild() {}, addEventListener() {}, setAttribute() {}, removeAttribute() {} }; },
    body: { appendChild() {}, classList: { add() {}, remove() {}, toggle() {} } }, documentElement: { style: {} },
  });
  // Selected IDs belong to the real timeline's lexical state in this fixture.
  delete h.context.selectedTextClipId;
  vm.runInContext(timelineSource, h.context, { filename: 'timeline.js' });
  vm.runInContext(
    "videoClipsState = [{ id: 'video', start: 0, end: 20, at: 0 }];" +
    "renderTextOverlayTrack = () => {}; renderTextOverlayPreview = () => {}; renderMusicTrack = () => {}; syncMusicTrackPreview = () => {};" +
    "globalThis.integration = { snapshot: getTimelineProjectSnapshot, payload: buildTimelineRenderPayload, undo: undoTimelineEdit, redo: redoTimelineEdit, text: getTextTrack, audio: getMusicTrack };",
    h.context);
  // Reload so the module resolves the real timeline bindings.
  vm.runInContext(titleSource, h.context, { filename: TITLE_JS });
  return { ...h, api: h.context.StudioTitleFrames, integration: h.context.integration };
}

test('successful title voice survives actual project snapshot and export payload serialization', async () => {
  const h = integratedHarness();
  const clip = titled(h, 'Export this title');
  assert.equal(await h.api.speak(), true);
  const project = plain(h.integration.snapshot());
  const storedTitle = project.tracks.find(track => track.type === 'text').clips[0];
  const storedVoice = project.tracks.find(track => track.type === 'audio').clips[0];
  assert.equal(storedTitle.id, clip.id);
  assert.equal(storedTitle.titleFrame.background, '#000000');
  assert.equal(storedTitle.titleVoice.text, 'Export this title');
  assert.equal(storedVoice.titleClipId, clip.id);
  assert.equal(storedVoice.src, voiceResult.data_url);
  const exported = plain(h.integration.payload());
  assert.equal(exported.audio_clips[0].src, voiceResult.data_url);
  assert.equal(exported.audio_clips[0].dur, 2.5);
  assert.equal(exported.text_clips[0].text, 'Export this title');
  assert.equal(exported.target_version, 'raw');
  storedTitle.text = 'Snapshot mutation';
  assert.equal(clip.text, 'Export this title');
});

test('actual timeline undo and redo restore title removal together with its linked voice', async () => {
  const h = integratedHarness();
  const clip = titled(h, 'Undo this title');
  assert.equal(await h.api.speak(), true);
  h.integration.audio().clips.push(unrelatedAudio()[0]);
  const before = plain(h.integration.snapshot());
  assert.equal(h.api.remove(), true);
  assert.equal(h.integration.text().clips.length, 0);
  assert.equal(h.integration.audio().clips.length, 1);
  h.integration.undo();
  assert.deepEqual(plain(h.integration.snapshot()).tracks, before.tracks);
  assert.equal(h.integration.audio().clips.find(audio => audio.titleClipId === clip.id).src, voiceResult.data_url);
  h.integration.redo();
  assert.equal(h.integration.text().clips.length, 0);
  assert.equal(h.integration.audio().clips.length, 1);
});
