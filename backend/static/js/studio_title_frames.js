/* Independent title frames: text track + its own voice, never subtitle data. */
(() => {
  'use strict';
  const el = id => document.getElementById(id);
  const clamp = (v, lo, hi, fallback = lo) => Math.max(lo, Math.min(hi, Number.isFinite(Number(v)) ? Number(v) : fallback));
  const toast = text => { if (typeof showToast === 'function') showToast(text); };
  const titles = () => typeof getTextTrack === 'function' ? (getTextTrack()?.clips || []).filter(c => c.kind === 'title' && c.titleFrame) : [];
  const audio = () => typeof getMusicTrack === 'function' ? getMusicTrack() : null;
  const key = () => (typeof currentVideo !== 'undefined' && currentVideo ? currentVideo.stem : '') + '|' + (typeof currentVideoVersion !== 'undefined' ? currentVideoVersion : '') + '|' + (typeof _selectVideoSeq !== 'undefined' ? _selectVideoSeq : 0);
  const ready = () => typeof hasLoadedStudioMedia === 'function' && hasLoadedStudioMedia({ toast: false, serverBacked: true });
  const busy = () => Boolean((typeof _activeTtsAction !== 'undefined' && _activeTtsAction) || (typeof _activeManualAction !== 'undefined' && _activeManualAction));
  let chosen = null, projectKey = null, lastField = '', lastEdit = 0, lastList = '', speaking = null;
  function current() {
    if (projectKey !== key()) { projectKey = key(); chosen = null; lastList = ''; }
    const selected = typeof selectedTextClipId !== 'undefined' ? titles().find(c => c.id === selectedTextClipId) : null;
    if (selected) chosen = selected.id;
    return titles().find(c => c.id === chosen) || null;
  }
  function totalDuration() {
    if (typeof videoClipsState !== 'undefined' && videoClipsState.length && typeof clipDurOf === 'function') return Math.max(...videoClipsState.map(c => Number(c.at || 0) + clipDurOf(c)));
    return typeof mainPlayer !== 'undefined' && mainPlayer ? Number(mainPlayer.duration) || 0 : 0;
  }
  function history(label, field = '') {
    const now = Date.now();
    if (!field || field !== lastField || now - lastEdit > 900) {
      if (typeof pushTimelineHistory === 'function') pushTimelineHistory(label);
    } else if (typeof markTimelineProjectDirty === 'function') markTimelineProjectDirty();
    lastField = field; lastEdit = now;
  }
  function refresh() {
    if (typeof renderTextOverlayTrack === 'function') renderTextOverlayTrack();
    if (typeof renderTextOverlayPreview === 'function') renderTextOverlayPreview();
    if (typeof renderMusicTrack === 'function') renderMusicTrack();
    if (typeof updateSubtitlesOverlay === 'function') updateSubtitlesOverlay();
    sync();
  }
  function open(id) {
    current();
    if (id && titles().some(c => c.id === id)) {
      chosen = id;
      if (typeof selectedTextClipId !== 'undefined') selectedTextClipId = id;
    }
    if (window.StudioCoreActions && !window.StudioCoreActions.openPanel('title')) return false;
    sync();
    return true;
  }
  function applyPreset(clip, preset) {
    clip.titleFrame.background = preset === 'white' ? '#FFFFFF' : '#000000';
    clip.style = { ...clip.style, color: preset === 'white' ? '#000000' : '#FFFFFF', outlineWidth: 0, bgOpacity: 0, bold: true };
  }
  function create(preset = 'black') {
    if (!ready() || totalDuration() < 0.1) { toast('Chọn video và chờ tải xong trước khi thêm khung title.'); return null; }
    const track = typeof getTextTrack === 'function' ? getTextTrack() : null;
    if (!track) return null;
    history('Thêm khung title');
    const at = clamp(typeof getEditedTimelineTime === 'function' ? getEditedTimelineTime() : 0, 0, Math.max(0, totalDuration() - 0.1));
    const clip = typeof newTextClip === 'function' ? newTextClip(at) : { id: 'txt_title_' + Date.now() + '_' + Math.random().toString(36).slice(2, 7) };
    Object.assign(clip, { kind: 'title', text: '', at, dur: Math.min(4, totalDuration() - at), pos: { x: 0.5, y: 0.18 }, boxWidthPct: 0.94, boxWidthLocked: true, style: { fontSize: 160 }, animIn: 'none', animOut: 'none', titleFrame: { background: '#000000', heightPct: 0.14, hideSubtitles: typeof currentVideoVersion === 'undefined' || currentVideoVersion !== 'final' } });
    applyPreset(clip, preset);
    track.clips.push(clip);
    chosen = clip.id; projectKey = key();
    if (typeof selectedTextClipId !== 'undefined') selectedTextClipId = clip.id;
    open(clip.id); refresh();
    if (el('titleFrameText')) el('titleFrameText').focus();
    return clip;
  }
  function preset(value) {
    const clip = current();
    if (!clip) return create(value);
    history('Đổi mẫu khung title'); applyPreset(clip, value); refresh(); return clip;
  }
  function unlinkVoice(clip) {
    const track = audio();
    if (track) track.clips = track.clips.filter(c => c.titleClipId !== clip.id);
    delete clip.titleVoice;
    if (typeof syncMusicTrackPreview === 'function') syncMusicTrackPreview(true);
  }
  function update(field, value) {
    const clip = current();
    if (!clip || !ready()) return false;
    if (field !== 'hide' && field !== 'text' && !Number.isFinite(Number(value))) return false;
    history('Sửa khung title', field);
    const linked = (audio()?.clips || []).find(c => c.titleClipId === clip.id);
    const minDur = linked ? Math.max(0.1, Number(linked.dur) || 0.1) : 0.1;
    if (field === 'text') {
      const text = String(value).slice(0, 1000);
      if (text !== clip.text && linked) { unlinkVoice(clip); toast('Title đã đổi. Bấm Lồng tiếng title để tạo lại đúng lời.'); }
      clip.text = text;
    } else if (field === 'start') {
      clip.at = clamp(value, 0, Math.max(0, totalDuration() - Math.max(minDur, clip.dur)));
    } else if (field === 'duration') {
      clip.dur = clamp(value, minDur, Math.max(minDur, totalDuration() - clip.at));
    } else if (field === 'width') clip.boxWidthPct = clamp(Number(value) / 100, 0.2, 1);
    else if (field === 'height') clip.titleFrame.heightPct = clamp(Number(value) / 100, 0.04, 0.6);
    else if (field === 'x') clip.pos.x = clamp(Number(value) / 100, 0, 1);
    else if (field === 'y') clip.pos.y = clamp(Number(value) / 100, 0, 1);
    else if (field === 'font') clip.style.fontSize = clamp(value, 20, 220);
    else if (field === 'hide') clip.titleFrame.hideSubtitles = Boolean(value);
    const width = clip.boxWidthPct, height = clip.titleFrame.heightPct;
    clip.pos.x = clamp(clip.pos.x, width / 2, 1 - width / 2, 0.5);
    clip.pos.y = clamp(clip.pos.y, height / 2, 1 - height / 2, 0.18);
    if (linked && linked.at !== clip.at) linked.at = clip.at;
    refresh(); return true;
  }
  function remove(id) {
    const clip = typeof id === 'string' ? titles().find(c => c.id === id) : current(); if (!clip) return false;
    history('Xóa khung title và giọng đi kèm');
    unlinkVoice(clip);
    getTextTrack().clips = getTextTrack().clips.filter(c => c.id !== clip.id);
    chosen = null;
    if (typeof selectedTextClipId !== 'undefined') selectedTextClipId = null;
    refresh(); return true;
  }
  function hidesSubtitlesAt(time) {
    return titles().some(c => c.titleFrame.hideSubtitles && time >= c.at && time < c.at + c.dur);
  }
  async function speak() {
    const clip = current(), voice = el('toolbarVoiceSelect')?.value;
    if (!clip || !ready() || !clip.text.trim() || !voice || busy() || speaking) return false;
    if (clip.dur < 0.5) { toast('Khung title cần hiện ít nhất 0,5 giây để lồng tiếng.'); return false; }
    const signature = JSON.stringify({ text: clip.text, at: clip.at, dur: clip.dur });
    const snapshotKey = key(), clipId = clip.id, btn = el('titleFrameSpeak');
    const action = { stem: currentVideo.stem, selectionSeq: _selectVideoSeq, controller: new AbortController(), cancelled: false, btn, label: btn ? btn.innerText : '' };
    speaking = action;
    if (typeof _activeTtsAction !== 'undefined') _activeTtsAction = action;
    if (btn) { btn.disabled = true; btn.innerText = 'Đang tạo giọng title…'; }
    try {
      const res = await fetch('/api/workflow/manual/synthesize-cue', { method: 'POST', headers: typeof studioJsonHeaders === 'function' ? studioJsonHeaders() : { 'Content-Type': 'application/json' }, body: JSON.stringify({ stem: action.stem, voice_id: voice, text: clip.text.trim(), target_duration: Math.min(60, clip.dur) }), signal: action.controller.signal });
      const data = await res.json().catch(() => ({}));
      const live = titles().find(c => c.id === clipId);
      if (action.cancelled || key() !== snapshotKey || !live || JSON.stringify({ text: live.text, at: live.at, dur: live.dur }) !== signature) { toast('Title hoặc video đã đổi; không gắn giọng cũ. Hãy tạo lại.'); return false; }
      if (!res.ok) throw new Error(data.detail || 'Không tạo được giọng title');
      const duration = Number(data.duration);
      if (!Number.isFinite(duration) || duration <= 0) throw new Error('Thời lượng giọng không hợp lệ');
      if (live.at + duration > totalDuration() + 0.03) throw new Error('Giọng dài hơn phần video còn lại. Hãy rút ngắn title hoặc chuyển khung về sớm hơn.');
      // Embed audio for durable project/render. A URL-only response is fetched,
      // never silently added as an unsupported server-path asset.
      let src = data.data_url;
      if (!new RegExp('^data:audio/[a-z0-9.+-]+;base64,', 'i').test(src || '')) {
        const url = new URL(data.audio_url || '', window.location.href);
        if (!data.audio_url || url.origin !== window.location.origin || url.pathname !== '/api/workflow/stream-file') throw new Error('Thiếu âm thanh title hợp lệ');
        const audioResponse = await fetch(url.href, { signal: action.controller.signal });
        if (!audioResponse.ok) throw new Error('Không tải được giọng title');
        const blob = await audioResponse.blob();
        if (blob.size > 8 * 1024 * 1024) throw new Error('Giọng title quá lớn; hãy rút ngắn nội dung');
        src = await new Promise((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(reader.result); reader.onerror = () => reject(new Error('Không đọc được âm thanh')); reader.readAsDataURL(blob); });
      }
      if (action.cancelled || key() !== snapshotKey || !titles().includes(live) || JSON.stringify({ text: live.text, at: live.at, dur: live.dur }) !== signature) return false;
      const track = audio(); if (!track) throw new Error('Không tìm thấy track âm thanh');
      history('Lồng tiếng title');
      unlinkVoice(live);
      live.dur = Math.max(live.dur, duration);
      live.titleVoice = { text: live.text, voiceId: voice, duration };
      track.clips.push({ id: 'mus_title_' + Date.now() + '_' + Math.random().toString(36).slice(2, 7), titleClipId: live.id, src, name: '🎙️ Title: ' + live.text.slice(0, 30), at: live.at, dur: duration, volume: 1, fadeIn: 0, fadeOut: 0, duck: false, muted: false });
      refresh();
      toast('Đã lồng tiếng title vào Nhạc & SFX, không thay đổi phụ đề.');
      return true;
    } catch (err) { if (!action.cancelled) toast('Không tạo được giọng title: ' + (err.message || err)); return false; }
    finally {
      if (typeof _activeTtsAction !== 'undefined' && _activeTtsAction === action) _activeTtsAction = null;
      if (speaking === action) speaking = null;
      if (btn) { btn.innerText = action.label; btn.disabled = false; }
      sync();
    }
  }
  function sync() {
    const clip = current();
    const card = el('studioTitleQuick'); if (!card) return;
    const options = JSON.stringify(titles().map(c => [c.id, c.text.slice(0, 28)]));
    const list = el('titleFrameList');
    if (list && options !== lastList) {
      list.replaceChildren();
      titles().forEach((c, i) => { const option = document.createElement('option'); option.value = c.id; option.textContent = (i + 1) + '. ' + (c.text || 'Khung trống').slice(0, 28); list.appendChild(option); });
      lastList = options;
    }
    if (list && clip) list.value = clip.id;
    if (el('titleFrameFields')) el('titleFrameFields').hidden = !clip;
    const values = clip ? { titleFrameText: clip.text, titleFrameStart: Number(clip.at.toFixed(3)), titleFrameDuration: Number(clip.dur.toFixed(3)), titleFrameWidth: Math.round(clip.boxWidthPct * 100), titleFrameHeight: Math.round(clip.titleFrame.heightPct * 100), titleFrameX: Math.round(clip.pos.x * 100), titleFrameY: Math.round(clip.pos.y * 100), titleFrameFont: clip.style.fontSize } : {};
    Object.entries(values).forEach(([id, value]) => { const input = el(id); if (input && document.activeElement !== input) input.value = value; });
    if (clip && el('titleFrameHideSubs')) el('titleFrameHideSubs').checked = clip.titleFrame.hideSubtitles;
    const canonical = el('toolbarVoiceSelect'), voice = el('titleFrameVoice');
    if (canonical && voice) { if (voice.innerHTML !== canonical.innerHTML) voice.innerHTML = canonical.innerHTML; if (document.activeElement !== voice) voice.value = canonical.value; }
    if (el('titleFrameSpeak')) el('titleFrameSpeak').disabled = !clip || !clip.text.trim() || !ready() || !canonical?.value || busy() || Boolean(speaking);
    if (el('titleFrameVoiceStatus')) el('titleFrameVoiceStatus').textContent = !canonical?.value ? 'Chưa tải được giọng. Mở Thư viện giọng hoặc Tải lại.' : clip?.titleVoice ? 'Đã có giọng title · ' + clip.titleVoice.duration.toFixed(1) + ' giây. Sửa chữ cần tạo lại giọng.' : 'Đọc riêng title này; không cần phụ đề.';
    if (el('titleFrameFinalNote')) el('titleFrameFinalNote').hidden = typeof currentVideoVersion === 'undefined' || currentVideoVersion !== 'final';
    // Existing title moves on the timeline keep their linked voice in sync.
    (audio()?.clips || []).forEach(a => { const owner = titles().find(c => c.id === a.titleClipId); if (owner && a.at !== owner.at) { a.at = owner.at; if (typeof markTimelineProjectDirty === 'function') markTimelineProjectDirty(); } });
  }
  function init() {
    document.querySelectorAll('[data-title-preset]').forEach(button => button.addEventListener('click', () => preset(button.dataset.titlePreset)));
    el('titleFrameNew')?.addEventListener('click', () => create('black'));
    el('titleFrameDelete')?.addEventListener('click', remove);
    el('titleFrameSpeak')?.addEventListener('click', speak);
    el('titleFrameList')?.addEventListener('change', event => open(event.target.value));
    el('titleFrameVoice')?.addEventListener('change', event => { const canonical = el('toolbarVoiceSelect'); if (canonical) { canonical.value = event.target.value; canonical.dispatchEvent(new Event('change', { bubbles: true })); } });
    const fields = { titleFrameText: 'text', titleFrameStart: 'start', titleFrameDuration: 'duration', titleFrameWidth: 'width', titleFrameHeight: 'height', titleFrameX: 'x', titleFrameY: 'y', titleFrameFont: 'font', titleFrameHideSubs: 'hide' };
    Object.entries(fields).forEach(([id, field]) => el(id)?.addEventListener('input', event => update(field, field === 'hide' ? event.target.checked : event.target.value)));
    setInterval(sync, 500); sync();
  }
  window.StudioTitleFrames = { open, create, preset, update, remove, speak, sync, hidesSubtitlesAt, current };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
})();
