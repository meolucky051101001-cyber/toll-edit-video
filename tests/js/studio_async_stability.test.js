const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');
const assert = require('node:assert/strict');

// Reuse the existing DOM/runtime harness without running its separate test suite.
const harnessSource = fs.readFileSync(path.join(__dirname, 'workflow_studio_capcut_ux.test.js'), 'utf8').split(/\ntest\(/)[0];
const harnessModule = { require, __dirname, console, AbortController, queueMicrotask, setImmediate };
vm.runInNewContext(harnessSource + '\nglobalThis.createHarness = createStudioHarness;', harnessModule);
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };
const reply = (data, ok = true) => ({ ok, status: ok ? 200 : 503, json: async () => data });
async function until(predicate) {
  for (let i = 0; i < 80; i++) { if (predicate()) return; await new Promise(setImmediate); }
  assert.fail('Expected async operation did not finish');
}
function fixture(fetch) {
  const h = harnessModule.createHarness({ fetch, immediatePoll: true });
  h.sandbox.FormData = class { constructor() { this.entries = []; } append(...args) { this.entries.push(args); } };
  vm.runInContext(
    "globalThis.toasts = []; showToast = text => toasts.push(text); renderSubtitlesTimeline = () => {}; updateSubtitlesOverlay = () => {}; renderMediaList = () => {}; renderStepsStatus = () => {}; updateThumbnailTabUI = () => {}; updateManualTtsUI = () => {}; syncVocalPlayer = () => {};" +
    "currentVideo = { stem: 'a', filename: 'a.mp4' }; currentVideoData = { stem: 'a', chinese_subtitles: [{ start: 0, end: 2, text: 'CN' }], vietnamese_subtitles: [] }; currentVideoVersion = 'raw'; currentSubtitles = [{ index: 1, start: 0, end: 2, text: 'VI' }];" +
    "globalThis.asyncTest = { flushPendingSubtitleSave, saveUpdatedSubtitlesToServer, runManualJob, voiceoverActiveCueToTrack, manualGenerateTts, captureThumbnailFromVideo, handleThumbnailFileUpload, saveEditedThumbnailWithText, active: () => _activeTtsAction, getSubs: () => currentSubtitles, getData: () => currentVideoData, getVideo: () => currentVideo, getTrack: () => manualTtsState };", h.sandbox);
  return { ...h, api: h.sandbox.asyncTest, run: code => vm.runInContext(code, h.sandbox) };
}

test('subtitle save failure keeps switch blocked once, then retries without another edit', async () => {
  let saves = 0;
  const h = fixture(async url => { assert.equal(url, '/api/workflow/save-subtitles'); return reply({}, ++saves > 1); });
  assert.equal(await h.api.saveUpdatedSubtitlesToServer(), false);
  assert.equal(await h.api.flushPendingSubtitleSave(), true);
  assert.equal(saves, 2);
});

for (const kind of ['cn', 'translate']) {
  test(kind + ' completion preserves Vietnamese edits made while job runs', async () => {
    const status = deferred(); let polled = false;
    const h = fixture(async url => {
      if (url.includes('job-status')) { polled = true; return status.promise; }
      if (url.includes('video-data')) return reply({ stem: 'a', chinese_subtitles: [{ text: 'generated CN' }], vietnamese_subtitles: [{ text: 'stale VI' }] });
      return reply({ job_id: 'job' });
    });
    const running = h.api.runManualJob(kind, null);
    await until(() => polled);
    h.run("currentSubtitles[0].text = 'new VI'; currentVideoData.vietnamese_subtitles = currentSubtitles;");
    status.resolve(reply({ status: 'done', result: { subtitles: [{ text: 'AI old' }] } }));
    await running;
    assert.equal(h.api.getSubs()[0].text, 'new VI');
    assert.equal(h.api.getData().vietnamese_subtitles[0].text, 'new VI');
    assert.ok(h.sandbox.toasts.some(t => t.includes('thay đổi')));
  });
}

test('CN completion preserves source subtitle edits made while recognition runs', async () => {
  const status = deferred(); let polled = false;
  const h = fixture(async url => {
    if (url.includes('job-status')) { polled = true; return status.promise; }
    if (url.includes('video-data')) return reply({ stem: 'a', chinese_subtitles: [{ text: 'generated CN' }] });
    return reply({ job_id: 'job' });
  });
  const running = h.api.runManualJob('cn', null); await until(() => polled);
  h.run("currentVideoData.chinese_subtitles[0].text = 'edited CN';");
  status.resolve(reply({ status: 'done', result: { subtitles: [{ text: 'AI old' }] } })); await running;
  assert.equal(h.api.getData().chinese_subtitles[0].text, 'edited CN');
});

test('cue synthesis discards response after subtitle edit', async () => {
  const response = deferred(); let sent = false, inserted = 0;
  const h = fixture(async url => { if (url.includes('synthesize-cue')) { sent = true; return response.promise; } return reply({}); });
  h.sandbox.upsertVoiceoverClipOnMusicTrack = () => { inserted++; };
  h.elements.get('subTextInputPanel').value = '';
  const running = h.api.voiceoverActiveCueToTrack(); await until(() => sent);
  h.run("currentSubtitles[0].text = 'edited later';");
  response.resolve(reply({ audio_url: '/old.wav', duration: 2 })); await running;
  assert.equal(inserted, 0);
  assert.equal(h.api.active(), null);
});

for (const cue of [0, 1]) {
  test('full/cue TTS retains stale edit rejection: cue=' + cue, async () => {
    const status = deferred(); let polled = false;
    const h = fixture(async url => { if (url.includes('job-status')) { polled = true; return status.promise; } return reply({ job_id: 'job' }); });
    h.api.manualGenerateTts(cue); await until(() => polled);
    h.run("currentSubtitles[0].text = 'edited later';");
    status.resolve(reply({ status: 'done', result: { track_url: '/old.wav', cue_audio_url: '/cue.wav' } }));
    await until(() => !h.api.active());
    assert.equal(h.api.getTrack().has_track, false);
  });
}

test('thumbnail capture/upload/save cannot write concurrently and unlock after failure', async () => {
  const response = deferred(); let calls = 0;
  const h = fixture(async () => { calls++; return calls === 1 ? response.promise : reply({ status: 'ok', thumbnail_url: '/new.jpg' }); });
  const captureButton = { disabled: false }, saveButton = { disabled: true }, uploadInput = { disabled: false };
  h.elements.set('btnThumbnailCapture', captureButton); h.elements.set('btnThumbnailSave', saveButton); h.elements.set('inputThumbUploadFile', uploadInput);
  const first = h.api.captureThumbnailFromVideo();
  assert.equal(captureButton.disabled, true); assert.equal(uploadInput.disabled, true);
  await h.api.captureThumbnailFromVideo();
  await h.api.handleThumbnailFileUpload({ files: [{ name: 'thumb.jpg' }], value: 'selected' });
  await h.api.saveEditedThumbnailWithText();
  const during = calls;
  response.resolve(reply({}, false)); await first;
  assert.equal(captureButton.disabled, false); assert.equal(uploadInput.disabled, false); assert.equal(saveButton.disabled, true);
  await h.api.captureThumbnailFromVideo();
  assert.equal(during, 1);
  assert.equal(calls, 2);
  assert.equal(h.api.getVideo().thumbnail_url, '/new.jpg');
});

test('pending save failure blocks the current switch, next flush retries the same payload', async () => {
  const response = deferred(); let saves = 0;
  const h = fixture(async () => { saves++; return saves === 1 ? response.promise : reply({}); });
  const saving = h.api.saveUpdatedSubtitlesToServer();
  await until(() => saves === 1);
  const switching = h.api.flushPendingSubtitleSave();
  response.resolve(reply({}, false));
  assert.equal(await saving, false);
  assert.equal(await switching, false);
  assert.equal(saves, 1);
  assert.equal(await h.api.flushPendingSubtitleSave(), true);
  assert.equal(saves, 2);
});

test('cue synthesis ignores a switch while response JSON is still arriving', async () => {
  const json = deferred(); let reading = false, inserted = 0;
  const h = fixture(async () => ({ ok: true, json: () => { reading = true; return json.promise; } }));
  h.sandbox.upsertVoiceoverClipOnMusicTrack = () => { inserted++; };
  const running = h.api.voiceoverActiveCueToTrack(); await until(() => reading);
  h.run("_selectVideoSeq++; stopStudioActionPollingForSelection(); currentVideo = { stem: 'b' };");
  json.resolve({ audio_url: '/old.wav' }); await running;
  assert.equal(inserted, 0);
  assert.equal(h.api.active(), null);
});

test('thumbnail save freezes source image and style while background loading is delayed', async () => {
  const h = fixture(async () => reply({ status: 'ok', thumbnail_url: '/saved.jpg' }));
  const images = [], drawn = [], text = [];
  const ctx = new Proxy({
    drawImage(img) { drawn.push(img.src); }, fillText(value) { text.push(value); },
    measureText(value) { return { width: value.length * 10 }; },
    createLinearGradient() { return { addColorStop() {} }; }
  }, { get(target, key) { return key in target ? target[key] : (() => {}); } });
  const originalCreate = h.sandbox.document.createElement;
  h.sandbox.document.createElement = tag => tag === 'canvas' ? { getContext: () => ctx, toBlob: cb => cb({}) } : originalCreate(tag);
  const preview = { src: '/original.jpg', complete: true, naturalWidth: 100, naturalHeight: 200 };
  h.elements.set('thumbMainPreviewImg', preview);
  h.sandbox.Image = class { constructor() { images.push(this); } };
  h.run("thumbEditState.text = 'original title'; thumbEditState.bg_image_url = '/bg.jpg'; thumbEditState.framing_mode = 'cover'; thumbEditState.banner_style = 'none';");
  const running = h.api.saveEditedThumbnailWithText();
  await until(() => images.length > 0);
  preview.src = '/changed.jpg';
  h.run("thumbEditState.text = 'changed title';");
  for (let i = 0; i < 5; i++) {
    for (const image of images) if (!image.complete) { image.complete = true; image.naturalWidth = 100; image.naturalHeight = 200; image.onload(); }
    await new Promise(setImmediate);
  }
  await running;
  assert.ok(drawn.includes('/original.jpg'));
  assert.ok(!drawn.includes('/changed.jpg'));
  assert.deepEqual(text, ['original title']);
});

for (const mode of ['upload', 'save']) {
  test('thumbnail ' + mode + ' unlocks capture after processing failure', async () => {
    let captures = 0;
    const h = fixture(async url => { if (url.includes('capture')) { captures++; return reply({ status: 'ok' }); } throw new Error('offline'); });
    if (mode === 'upload') await h.api.handleThumbnailFileUpload({ files: [{ name: 'thumb.jpg' }], value: '' });
    else {
      h.elements.set('thumbMainPreviewImg', { src: '' });
      h.run("thumbEditState.framing_mode = 'bg_only';");
      h.sandbox.document.createElement = () => ({ getContext: () => ({ fillRect() {} }), toBlob: cb => cb(null) });
      await h.api.saveEditedThumbnailWithText();
    }
    await h.api.captureThumbnailFromVideo();
    assert.equal(captures, 1);
  });
}
