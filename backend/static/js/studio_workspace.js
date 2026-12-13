/* Beginner-friendly workflow controls; observes the existing editor without wrapping its actions. */
(() => {
  'use strict';

  const byId = (id) => document.getElementById(id);
  const body = document.body;
  const steps = Array.from(document.querySelectorAll('[data-studio-step]'));
  const primary = byId('studioPrimaryAction');
  const status = byId('studioSaveStatus');
  const emptyState = byId('studioEmptyState');
  const player = byId('mainPlayer');
  let activeStep = 1;
  let videoKey = '';
  let wasDirty = false;
  let lastSavedAt = 0;
  let advanced = false;

  const hasVideo = () => {
    try {
      if (typeof currentVideo !== 'undefined' && currentVideo) return true;
    } catch (_) {}
    return Boolean(player && (player.currentSrc || player.getAttribute('src') || player.src));
  };

  const getVideoKey = () => {
    try {
      if (typeof currentVideo !== 'undefined' && currentVideo) {
        return String(currentVideo.stem || currentVideo.filename || currentVideo.name || 'selected-video');
      }
    } catch (_) {}
    return player ? String(player.currentSrc || player.getAttribute('src') || '') : '';
  };

  const timelineSaveState = () => {
    try {
      if (typeof window.getTimelineSaveState === 'function') {
        const state = window.getTimelineSaveState();
        if (state && typeof state === 'object') {
          return {
            dirty: Boolean(state.dirty),
            saving: Boolean(state.saving),
            stem: state.stem ? String(state.stem) : null,
            sourceVersion: state.sourceVersion === 'raw' || state.sourceVersion === 'final' ? state.sourceVersion : null
          };
        }
      }
    } catch (_) {}
    try {
      return {
        dirty: typeof timelineProjectDirty !== 'undefined' ? Boolean(timelineProjectDirty) : null,
        saving: false,
        stem: null,
        sourceVersion: null
      };
    } catch (_) {
      return { dirty: null, saving: false, stem: null, sourceVersion: null };
    }
  };

  const getCurrentStem = () => {
    try {
      return typeof currentVideo !== 'undefined' && currentVideo && currentVideo.stem ? String(currentVideo.stem) : null;
    } catch (_) {
      return null;
    }
  };

  const syncTimelineGapHelp = () => {
    const deleteButton = byId('btnTimelineDelete');
    if (deleteButton) deleteButton.title = 'Xóa đoạn đang chọn. Shift+Delete tạo khoảng trống trên timeline; các đoạn video được ghép liền khi xuất.';
    const modal = byId('shortcutModal');
    if (modal) {
      const helpRow = Array.from(modal.querySelectorAll('div')).find((row) =>
        row.childElementCount === 2 && row.querySelectorAll('kbd').length === 2 &&
        row.textContent && row.textContent.includes('Xóa để trống khoảng gap')
      );
      if (helpRow) helpRow.innerHTML = '<kbd>Shift</kbd>+<kbd>Del</kbd> — Tạo khoảng trống trên timeline; các đoạn video được ghép liền khi xuất.';
    }
  };

  const setAdvanced = (show) => {
    advanced = Boolean(show);
    body.classList.toggle('studio-advanced-visible', advanced);
    const button = byId('studioAdvancedToggle');
    if (button) {
      button.setAttribute('aria-pressed', String(advanced));
      button.textContent = advanced ? '⚙ Ẩn công cụ nâng cao' : '⚙ Hiện công cụ nâng cao';
    }
  };

  const setStep = (step, options = {}) => {
    const next = Math.max(1, Math.min(4, Number(step) || 1));
    if (next > 1 && !hasVideo()) {
      const picker = byId('localVideoPicker');
      if (picker) picker.click();
      return;
    }
    activeStep = next;
    body.dataset.studioStep = String(next);
    steps.forEach((button) => {
      const isCurrent = Number(button.dataset.studioStep) === next;
      button.setAttribute('aria-current', isCurrent ? 'step' : 'false');
      button.disabled = Number(button.dataset.studioStep) > 1 && !hasVideo();
    });
    if (next === 3 && options.revealAdvanced !== false && window.StudioCoreActions) window.StudioCoreActions.openPanel('subtitles');
    if (next === 4 && window.StudioCoreActions) window.StudioCoreActions.closePanel();
    updatePrimary();
    if (options.focusTarget) focusStepTarget(next);
  };

  function focusStepTarget(step) {
    let target = null;
    if (step === 1) target = byId('searchInput') || byId('localVideoPicker');
    if (step === 2) target = byId('timelineTracks') || byId('btnTimelineSplit');
    if (step === 3) target = byId('btnManualCn') || byId('btnManualTranslate') || byId('timelineTracks');
    if (step === 4) target = byId('btnApplyTimelineEdits');
    if (target && typeof target.scrollIntoView === 'function') {
      target.scrollIntoView({ behavior: 'smooth', block: 'nearest', inline: 'nearest' });
    }
    if (target && target.tabIndex >= 0 && typeof target.focus === 'function') target.focus({ preventScroll: true });
  }

  function updatePrimary() {
    if (!primary) return;
    const loaded = hasVideo();
    const labels = {
      1: loaded ? 'Tiếp theo · Cắt ghép' : '📁 Nhập video từ máy',
      2: 'Tiếp theo · Phụ đề & giọng',
      3: 'Tiếp theo · Xuất video',
      4: 'Mở cài đặt xuất video'
    };
    primary.textContent = labels[activeStep] || labels[1];
    primary.disabled = !loaded && activeStep > 1;
    primary.setAttribute('aria-label', primary.textContent);
  }

  function runPrimaryAction() {
    if (!hasVideo()) {
      const picker = byId('localVideoPicker');
      if (picker) picker.click();
      return;
    }
    if (activeStep < 4) {
      setStep(activeStep + 1, { focusTarget: true });
      return;
    }
    if (typeof openExportModal === 'function') {
      openExportModal();
      return;
    }
    const exportButton = document.querySelector('header .top-right .btn-primary');
    if (exportButton) exportButton.click();
  }

  function syncEmptyState(loaded) {
    if (!emptyState) return;
    emptyState.hidden = Boolean(loaded);
  }

  function syncSaveState(loaded) {
    if (!status) return;
    const saveState = loaded ? timelineSaveState() : null;
    const nextVideoKey = loaded ? getVideoKey() + '|' + ((saveState && saveState.sourceVersion) || '') : '';
    if (nextVideoKey !== videoKey) {
      videoKey = nextVideoKey;
      wasDirty = false;
      lastSavedAt = 0;
    }
    if (!loaded) {
      status.textContent = 'Chưa có video để lưu';
      status.dataset.state = 'empty';
      status.title = 'Chọn video để bắt đầu chỉnh sửa';
      return;
    }
    const stateMatchesCurrentVideo = !saveState || !saveState.stem || saveState.stem === getCurrentStem();
    const dirty = stateMatchesCurrentVideo && saveState ? saveState.dirty : false;
    const saving = stateMatchesCurrentVideo && saveState ? saveState.saving : false;
    const sourceLabel = saveState && saveState.sourceVersion === 'final' ? 'bản hoàn tất' : (saveState && saveState.sourceVersion === 'raw' ? 'video gốc' : 'video hiện tại');
    if (saving) {
      wasDirty = true;
      status.textContent = 'Đang lưu timeline…';
      status.dataset.state = 'dirty';
      status.title = 'Đang lưu project timeline của ' + sourceLabel + '.';
      return;
    }
    if (dirty === true) {
      wasDirty = true;
      status.textContent = 'Có thay đổi · đang chờ tự lưu';
      status.dataset.state = 'dirty';
      status.title = 'Studio tự lưu project timeline của ' + sourceLabel + '; hãy chờ trạng thái chuyển sang Đã lưu.';
      return;
    }
    if (dirty === false && wasDirty) {
      wasDirty = false;
      lastSavedAt = Date.now();
    }
    if (lastSavedAt) {
      const time = new Intl.DateTimeFormat('vi-VN', { hour: '2-digit', minute: '2-digit' }).format(lastSavedAt);
      status.textContent = 'Đã lưu lúc ' + time;
      status.dataset.state = 'saved';
      status.title = 'Project timeline của ' + sourceLabel + ' đã được lưu tự động lúc ' + time + '.';
    } else {
      status.textContent = 'Tự lưu timeline đang bật';
      status.dataset.state = 'saved';
      status.title = 'Các thay đổi timeline sẽ được lưu tự động.';
    }
  }

  function refresh() {
    const loaded = hasVideo();
    syncEmptyState(loaded);
    syncSaveState(loaded);
    steps.forEach((button) => { button.disabled = Number(button.dataset.studioStep) > 1 && !loaded; });
    updatePrimary();
  }

  steps.forEach((button) => {
    button.addEventListener('click', () => setStep(button.dataset.studioStep, { focusTarget: true }));
  });
  if (primary) primary.addEventListener('click', runPrimaryAction);
  const advancedToggle = byId('studioAdvancedToggle');
  if (advancedToggle) advancedToggle.addEventListener('click', () => setAdvanced(!advanced));

  const openPicker = () => {
    const picker = byId('localVideoPicker');
    if (picker) picker.click();
  };
  const chooseLibrary = () => {
    const list = byId('mediaList');
    if (list && typeof list.scrollIntoView === 'function') list.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    const search = byId('searchInput');
    if (search) search.focus({ preventScroll: true });
  };
  const localButton = byId('studioEmptyOpenButton');
  if (localButton) localButton.addEventListener('click', openPicker);
  const libraryButton = byId('studioEmptyLibraryButton');
  if (libraryButton) libraryButton.addEventListener('click', chooseLibrary);

  const helpButton = byId('studioKeyboardHelp');
  if (helpButton) helpButton.addEventListener('click', () => {
    const existingHelp = byId('btnShortcutHelp');
    if (existingHelp) existingHelp.click();
  });

  if (player) {
    ['loadstart', 'loadedmetadata', 'emptied', 'error'].forEach((eventName) => player.addEventListener(eventName, refresh));
    if (window.MutationObserver) {
      new MutationObserver(refresh).observe(player, { attributes: true, attributeFilter: ['src'] });
    }
  }
  const mediaList = byId('mediaList');
  if (mediaList && window.MutationObserver) {
    new MutationObserver(refresh).observe(mediaList, { childList: true, subtree: true });
  }

  syncTimelineGapHelp();
  setAdvanced(false);
  setStep(1);
  refresh();
  window.setInterval(refresh, 900);
})();
