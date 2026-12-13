/* Direct core actions share the editor's existing commands and settings. */
(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const body = document.body;
  const panels = { edit: 'clip-props', subtitles: 'subtitle-style', voice: 'subtitle-style', thumbnail: 'thumbnail', text: 'text-props', audio: 'text-props', canvas: 'framing', watermark: 'watermark', autovoice: 'voice-picker', batch: 'batch-folder' };
  const titles = { edit: 'Cắt & chỉnh đoạn', subtitles: 'Dịch & sửa phụ đề', voice: 'Lồng tiếng', thumbnail: 'Tạo ảnh bìa', text: 'Chữ, logo & lớp phủ', audio: 'Nhạc & hiệu ứng âm thanh', canvas: 'Khung hình & nền', watermark: 'Watermark', autovoice: 'Giọng tự động', batch: 'Xử lý hàng loạt', title: 'Khung title & lồng tiếng', all: 'Tất cả công cụ' };
  const requiresMedia = new Set(['edit', 'subtitles', 'voice', 'thumbnail', 'text', 'audio', 'title']);
  let returnFocus = null;
  let subtitlePipeline = false;
  let voiceOptions = null;
  const hasVoice = () => Boolean(byId('toolbarVoiceSelect') && byId('toolbarVoiceSelect').value);
  const sourceData = () => typeof currentVideoData !== 'undefined' && currentVideoData ? currentVideoData : {};
  const sourceCues = () => sourceData().chinese_subtitles || [];
  const translatedCues = () => typeof currentSubtitles !== 'undefined' && Array.isArray(currentSubtitles) ? currentSubtitles : (sourceData().vietnamese_subtitles || []);
  const selectionKey = () => (typeof currentVideo !== 'undefined' && currentVideo ? currentVideo.stem : '') + '|' + (typeof _selectVideoSeq !== 'undefined' ? _selectVideoSeq : 0);
  const ready = () => typeof hasLoadedStudioMedia === 'function' && hasLoadedStudioMedia({ toast: false });
  const aiBusy = () => Boolean((typeof _activeManualAction !== 'undefined' && _activeManualAction) || (typeof _activeTtsAction !== 'undefined' && _activeTtsAction));
  const toast = message => { if (typeof showToast === 'function') showToast(message); };
  const visible = (id, show) => { const el = byId(id); if (el) el.hidden = !show; };

  function showContext(kind, trigger, selectTab = true) {
    if (!titles[kind]) return false;
    if (requiresMedia.has(kind) && !ready()) { toast('Chọn video và chờ tải xong để dùng công cụ này.'); return false; }
    if (!body.classList.contains('studio-context-open')) returnFocus = trigger || document.activeElement;
    body.classList.add('studio-context-open');
    body.dataset.studioContext = kind;
    const title = byId('studioContextTitle');
    if (title) title.textContent = titles[kind];
    visible('studioSubtitlesQuick', kind === 'subtitles');
    visible('studioVoiceQuick', kind === 'voice');
    visible('studioAudioQuick', kind === 'audio');
    visible('studioOverlayQuick', kind === 'text');
    visible('studioFeatureCatalog', kind === 'all');
    visible('studioTitleQuick', kind === 'title');
    if (kind === 'title' && window.StudioTitleFrames) window.StudioTitleFrames.sync();
    if (selectTab && panels[kind] && typeof switchTab === 'function') switchTab(panels[kind]);
    document.querySelectorAll('[data-studio-core]').forEach(button => button.setAttribute('aria-expanded', String(button.dataset.studioCore === kind)));
    sync();
    const close = byId('studioContextClose');
    if (close && selectTab) close.focus({ preventScroll: true });
    return true;
  }

  function closePanel() {
    body.classList.remove('studio-context-open');
    delete body.dataset.studioContext;
    ['studioSubtitlesQuick', 'studioVoiceQuick', 'studioAudioQuick', 'studioOverlayQuick', 'studioFeatureCatalog', 'studioTitleQuick'].forEach(id => visible(id, false));
    document.querySelectorAll('[data-studio-core]').forEach(button => button.setAttribute('aria-expanded', 'false'));
    if (returnFocus && typeof returnFocus.focus === 'function') returnFocus.focus({ preventScroll: true });
    returnFocus = null;
  }

  function syncVoice() {
    const original = byId('toolbarVoiceSelect');
    const quick = byId('studioQuickVoiceSelect');
    if (!original || !quick) return;
    if (original.innerHTML !== voiceOptions) {
      voiceOptions = original.innerHTML;
      quick.innerHTML = voiceOptions || '<option value="">Chưa tải được giọng đọc</option>';
    }
    if (document.activeElement !== quick) quick.value = original.value;
    quick.disabled = !ready() || aiBusy();
  }

  function sync() {
    const loaded = ready();
    const busy = aiBusy() || subtitlePipeline;
    document.querySelectorAll('[data-studio-core]').forEach(button => { button.disabled = requiresMedia.has(button.dataset.studioCore) && !loaded; });
    document.querySelectorAll('[data-studio-panel]').forEach(button => { button.disabled = requiresMedia.has(button.dataset.studioPanel) && !loaded; });
    const subtitleButton = byId('studioSubtitlesRun');
    if (subtitleButton) {
      subtitleButton.disabled = !loaded || busy;
      subtitleButton.textContent = subtitlePipeline ? 'Đang tạo / dịch phụ đề…' : sourceCues().length ? 'Dịch sang tiếng Việt' : 'Tạo & dịch phụ đề';
    }
    const voiceButton = byId('studioVoiceGenerate');
    if (voiceButton) {
      const original = byId('btnManualTts');
      voiceButton.disabled = !loaded || busy || !hasVoice() || !translatedCues().length || Boolean(original && original.disabled);
      voiceButton.textContent = aiBusy() && original && original.disabled ? original.innerText : 'Tạo lồng tiếng';
    }
    const cueButton = byId('studioVoiceCue');
    if (cueButton) cueButton.disabled = !loaded || busy || !hasVoice() || !translatedCues().length;
    const hint = byId('studioVoiceHint');
    if (hint) hint.textContent = translatedCues().length ? 'Chọn giọng, nghe thử rồi tạo lồng tiếng. Có thể đọc lại riêng từng câu.' : 'Tạo hoặc thêm phụ đề tiếng Việt trước khi lồng tiếng.';
    if (hint && !hasVoice()) hint.textContent = 'Chưa tải được giọng đọc. Bấm Tải lại giọng hoặc mở Thư viện giọng.';
    visible('studioVoiceReload', !hasVoice());
    const preview = byId('studioVoicePreview');
    if (preview) preview.disabled = !loaded || !hasVoice();
    syncVoice();
    const vocal = byId('toolbarVocalModeSelect');
    const quickVocal = byId('studioQuickVocalMode');
    if (vocal && quickVocal) {
      if (quickVocal.innerHTML !== vocal.innerHTML) quickVocal.innerHTML = vocal.innerHTML;
      if (document.activeElement !== quickVocal) quickVocal.value = vocal.value;
      quickVocal.disabled = !loaded || busy;
    }
    const duplicate = byId('btnTimelineDuplicate');
    if (duplicate) duplicate.disabled = !loaded || (typeof videoClipsState !== 'undefined' && !videoClipsState.length);
  }

  async function run(action) {
    if (action === 'advanced') {
      closePanel();
      const toggle = byId('studioAdvancedToggle');
      if (toggle && !body.classList.contains('studio-advanced-visible')) toggle.click();
      return true;
    }
    const commands = { hook: 'moveSelectedClipToHook', silence: 'autoCutTimelineSilences', split: 'splitCurrentClip', copy: 'copySelectedClip', paste: 'pasteCopiedClip', duplicate: 'duplicateSelectedClip', delete: 'deleteSelectedClip' };
    if (commands[action]) {
      if (!ready()) return false;
      if (typeof window[commands[action]] !== 'function') return false;
      await window[commands[action]]();
      return true;
    }
    if (!ready()) { toast('Chọn video và chờ tải xong trước khi tiếp tục.'); return false; }
    if (action === 'subtitles') {
      if (aiBusy() || subtitlePipeline || typeof runManualJob !== 'function') return false;
      const key = selectionKey();
      subtitlePipeline = true;
      sync();
      try {
        if (!sourceCues().length) await runManualJob('cn', byId('btnManualCn'));
        if (selectionKey() !== key || !sourceCues().length) return false;
        await runManualJob('translate', byId('btnManualTranslate'));
        return selectionKey() === key && translatedCues().length > 0;
      } finally { subtitlePipeline = false; sync(); }
    }
    if (action === 'export') { closePanel(); if (typeof openExportModal === 'function') openExportModal(); return true; }
    if (action === 'capture') { if (typeof captureThumbnailFromVideo === 'function') await captureThumbnailFromVideo(); return true; }
    if (aiBusy() || subtitlePipeline) return false;
    if (action === 'voice' || action === 'cue') {
      if (!hasVoice()) { showContext('voice'); return false; }
      if (!translatedCues().length) { showContext('subtitles'); return false; }
      const button = byId(action === 'voice' ? 'btnManualTts' : 'btnVoiceoverCueToTrack');
      if (!button || button.disabled) return false;
      button.click();
      sync();
      return true;
    }
    return false;
  }

  document.querySelectorAll('[data-studio-core]').forEach(button => button.addEventListener('click', () => showContext(button.dataset.studioCore, button)));
  document.querySelectorAll('[data-studio-panel]').forEach(button => button.addEventListener('click', () => showContext(button.dataset.studioPanel, button)));
  document.querySelectorAll('[data-studio-command]').forEach(button => button.addEventListener('click', () => { run(button.dataset.studioCommand).catch(error => toast('Không hoàn tất thao tác: ' + error.message)); }));
  const close = byId('studioContextClose');
  if (close) close.addEventListener('click', closePanel);
  const quickVoice = byId('studioQuickVoiceSelect');
  if (quickVoice) quickVoice.addEventListener('change', () => {
    const original = byId('toolbarVoiceSelect');
    if (original) original.value = quickVoice.value;
    if (typeof onToolbarVoiceChange === 'function') onToolbarVoiceChange(quickVoice.value);
  });
  const quickVocal = byId('studioQuickVocalMode');
  if (quickVocal) quickVocal.addEventListener('change', () => {
    const original = byId('toolbarVocalModeSelect');
    if (original) original.value = quickVocal.value;
    if (typeof onToolbarVocalModeChange === 'function') onToolbarVocalModeChange(quickVocal.value);
  });
  const panel = byId('studioContextPanel');
  if (panel) {
    panel.addEventListener('keydown', event => { if (event.key === 'Escape' && body.classList.contains('studio-context-open')) { event.preventDefault(); closePanel(); } });
    panel.querySelectorAll('.panel-tab, .utility-subtab').forEach(button => button.addEventListener('click', () => {
      if (!body.classList.contains('studio-context-open')) return;
      const tab = button.dataset.subtab || (button.dataset.tab === 'tools' ? window._lastUtilityTab : button.dataset.tab);
      const kind = Object.keys(panels).find(key => panels[key] === tab) || 'all';
      showContext(kind, null, false);
    }));
  }
  window.StudioCoreActions = { openPanel: showContext, closePanel, run, sync };
  const player = byId('mainPlayer');
  if (player) ['loadedmetadata', 'loadstart', 'emptied'].forEach(event => player.addEventListener(event, sync));
  sync();
  window.setInterval(sync, 500);
})();
