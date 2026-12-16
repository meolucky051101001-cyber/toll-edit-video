/* CapCut Desktop Studio workspace controller: Icon Rail, Collapsible Drawer,
   Resizable Timeline Splitter, Topbar Save Pill, Proxy Indicator & Live Drawer Lists. */
(() => {
  'use strict';

  const byId = (id) => document.getElementById(id);
  const body = document.body;
  const status = byId('studioSaveStatus');
  const emptyState = byId('studioEmptyState');
  const player = byId('mainPlayer');
  const timelineContainer = byId('timelineContainer');
  const timelineSplitter = byId('timelineSplitter');
  const centerStage = byId('centerStage');

  let videoKey = '';
  let wasDirty = false;
  let lastSavedAt = 0;
  let activeDrawer = 'library';
  let drawerCollapsed = false;
  let lastSubListSig = '';
  let lastTextListSig = '';
  let lastMusicListSig = '';

  const safeGetStorage = (k) => {
    try { return window.localStorage ? window.localStorage.getItem(k) : null; } catch (_) { return null; }
  };
  const safeSetStorage = (k, v) => {
    try { if (window.localStorage) window.localStorage.setItem(k, String(v)); } catch (_) {}
  };
  const safeRemoveStorage = (k) => {
    try { if (window.localStorage) window.localStorage.removeItem(k); } catch (_) {}
  };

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

  const getCurrentStem = () => {
    try {
      return typeof currentVideo !== 'undefined' && currentVideo && currentVideo.stem ? String(currentVideo.stem) : null;
    } catch (_) {
      return null;
    }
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

  const fmtTimeShort = (sec) => {
    const s = Math.max(0, Number(sec) || 0);
    const m = Math.floor(s / 60);
    const r = (s - m * 60).toFixed(1).padStart(4, '0');
    return String(m).padStart(2, '0') + ':' + r;
  };

  // =========================================================================
  // 1. LEFT ICON RAIL & COLLAPSIBLE DRAWER
  // =========================================================================
  function applyDrawerState() {
    body.classList.toggle('drawer-collapsed', drawerCollapsed);
    document.querySelectorAll('.rail-item[data-drawer]').forEach((btn) => {
      const isActive = btn.dataset.drawer === activeDrawer && !drawerCollapsed;
      btn.classList.toggle('active', isActive);
      btn.setAttribute('aria-pressed', String(isActive));
    });
    document.querySelectorAll('.drawer-panel[data-drawer-panel]').forEach((panel) => {
      panel.classList.toggle('active', panel.dataset.drawerPanel === activeDrawer);
    });
    const toggleBtn = byId('btnToggleLeftDrawer');
    if (toggleBtn) {
      toggleBtn.setAttribute('aria-expanded', String(!drawerCollapsed));
      toggleBtn.title = drawerCollapsed ? 'Mở bảng công cụ bên trái' : 'Thu gọn bảng công cụ bên trái';
    }
    window.setTimeout(() => {
      if (typeof syncOriginalPreviewSize === 'function') syncOriginalPreviewSize();
      if (typeof updatePlayhead === 'function') updatePlayhead();
    }, 180);
  }

  function openDrawer(name, opts = {}) {
    const valid = ['library', 'audio', 'subtitles', 'text', 'framing', 'tools'];
    if (!valid.includes(name)) return false;
    if (opts.toggleIfActive && !drawerCollapsed && activeDrawer === name) {
      return toggleDrawer(true);
    }
    activeDrawer = name;
    drawerCollapsed = false;
    safeSetStorage('studio_drawer_tab', activeDrawer);
    safeSetStorage('studio_drawer_collapsed', '0');
    applyDrawerState();

    // Contextually pair the Right Inspector when user intentionally navigates
    if (opts.syncInspector && typeof switchTab === 'function') {
      if (body.dataset.studioContext === 'title' && window.StudioCoreActions) {
        window.StudioCoreActions.closePanel();
      }
      if (name === 'framing') switchTab('framing');
      else if (name === 'subtitles') switchTab('subtitle-style');
      else if (name === 'text') switchTab('text-props');
      else if (name === 'tools') switchTab(window._lastUtilityTab || 'thumbnail');
    }
    syncDrawerLists(true);
    return true;
  }

  function toggleDrawer(forceCollapsed) {
    drawerCollapsed = typeof forceCollapsed === 'boolean' ? forceCollapsed : !drawerCollapsed;
    safeSetStorage('studio_drawer_collapsed', drawerCollapsed ? '1' : '0');
    applyDrawerState();
    return !drawerCollapsed;
  }

  // =========================================================================
  // 2. DRAGGABLE TIMELINE RESIZE SPLITTER
  // =========================================================================
  function clampTimelineHeight(px) {
    const stageH = centerStage ? centerStage.clientHeight : (window.innerHeight - 46);
    const maxH = Math.max(240, Math.floor(stageH * 0.65));
    return Math.max(185, Math.min(maxH, Math.round(px)));
  }

  function setTimelineHeight(px, persist = false) {
    if (!timelineContainer) return;
    const clamped = clampTimelineHeight(px);
    timelineContainer.style.height = clamped + 'px';
    if (persist) safeSetStorage('studio_timeline_height_px', String(clamped));
    if (typeof syncOriginalPreviewSize === 'function') syncOriginalPreviewSize();
    if (typeof updatePlayhead === 'function') updatePlayhead();
  }

  function resetTimelineHeight() {
    if (!timelineContainer) return;
    timelineContainer.style.height = '';
    safeRemoveStorage('studio_timeline_height_px');
    if (typeof syncOriginalPreviewSize === 'function') syncOriginalPreviewSize();
    if (typeof updatePlayhead === 'function') updatePlayhead();
  }

  function initTimelineSplitter() {
    if (!timelineSplitter || !timelineContainer) return;
    const saved = Number(safeGetStorage('studio_timeline_height_px'));
    if (Number.isFinite(saved) && saved >= 185) {
      setTimelineHeight(saved, false);
    }

    let dragging = false;
    let startY = 0;
    let startHeight = 0;

    const onMove = (e) => {
      if (!dragging) return;
      const clientY = e.touches ? e.touches[0].clientY : e.clientY;
      setTimelineHeight(startHeight + (startY - clientY), false);
    };
    const onUp = () => {
      if (!dragging) return;
      dragging = false;
      timelineSplitter.classList.remove('dragging');
      body.classList.remove('resizing-timeline');
      const finalH = timelineContainer.getBoundingClientRect().height;
      if (finalH >= 185) safeSetStorage('studio_timeline_height_px', String(Math.round(finalH)));
      window.removeEventListener('mousemove', onMove);
      window.removeEventListener('mouseup', onUp);
      window.removeEventListener('touchmove', onMove);
      window.removeEventListener('touchend', onUp);
    };

    const onStart = (e) => {
      dragging = true;
      startY = e.touches ? e.touches[0].clientY : e.clientY;
      startHeight = timelineContainer.getBoundingClientRect().height || 260;
      timelineSplitter.classList.add('dragging');
      body.classList.add('resizing-timeline');
      window.addEventListener('mousemove', onMove);
      window.addEventListener('mouseup', onUp);
      window.addEventListener('touchmove', onMove, { passive: true });
      window.addEventListener('touchend', onUp);
    };

    timelineSplitter.addEventListener('mousedown', onStart);
    timelineSplitter.addEventListener('touchstart', onStart, { passive: true });
    timelineSplitter.addEventListener('dblclick', resetTimelineHeight);

    let resizeRaf = 0;
    window.addEventListener('resize', () => {
      if (resizeRaf) return;
      const run = () => {
        resizeRaf = 0;
        if (timelineContainer && timelineContainer.style.height) {
          const cur = parseFloat(timelineContainer.style.height);
          if (Number.isFinite(cur) && cur > 0) {
            setTimelineHeight(cur, false);
          }
        } else {
          if (typeof syncOriginalPreviewSize === 'function') syncOriginalPreviewSize();
          if (typeof updatePlayhead === 'function') updatePlayhead();
        }
      };
      if (typeof window.requestAnimationFrame === 'function') {
        resizeRaf = window.requestAnimationFrame(run);
      } else {
        run();
      }
    });
  }

  // =========================================================================
  // 3. CHINESE SUBTITLE TRACK COLLAPSE / EXPAND TOGGLE
  // =========================================================================
  function toggleCnTrack(forceVisible) {
    const row = byId('chineseTrackRow');
    if (!row) return false;
    const nextVisible = typeof forceVisible === 'boolean' ? forceVisible : row.classList.contains('collapsed');
    row.classList.toggle('collapsed', !nextVisible);
    [byId('btnToggleCnRow'), byId('btnToggleCnTrack')].forEach((btn) => {
      if (!btn) return;
      btn.classList.toggle('active', nextVisible);
      btn.setAttribute('aria-pressed', String(nextVisible));
    });
    const drawerBtn = byId('btnToggleCnTrack');
    if (drawerBtn) drawerBtn.textContent = nextVisible ? 'Ẩn track Sub Trung' : 'Hiện track Sub Trung';
    if (typeof updatePlayhead === 'function') updatePlayhead();
    return nextVisible;
  }

  // =========================================================================
  // 4. LIVE DRAWER LISTS (SUBTITLES, TEXT/TITLE/LOGO, MUSIC/SFX)
  // =========================================================================
  function syncDrawerLists(force = false) {
    // A. Music & SFX list in Drawer 2
    const musicListEl = byId('drawerMusicList');
    if (musicListEl && typeof getMusicTrack === 'function') {
      const mClips = (getMusicTrack() && getMusicTrack().clips) || [];
      const selId = typeof selectedTextClipId !== 'undefined' ? selectedTextClipId : null;
      const sig = JSON.stringify(mClips.map((c) => [c.id, c.name, c.at, c.dur, c.volume, c.muted])) + '|' + selId;
      if (force || sig !== lastMusicListSig) {
        lastMusicListSig = sig;
        musicListEl.innerHTML = '';
        if (!mClips.length) {
          const hint = document.createElement('div');
          hint.className = 'drawer-empty-hint';
          hint.textContent = 'Chưa có nhạc hoặc SFX. Bấm nút trên hoặc kéo thả file âm thanh vào track Nhạc & SFX.';
          musicListEl.appendChild(hint);
        } else {
          mClips.forEach((clip) => {
            const row = document.createElement('div');
            row.className = 'drawer-list-row' + (selId === clip.id ? ' active' : '');
            const text = document.createElement('span');
            text.className = 'drawer-list-text';
            text.textContent = clip.name || 'Âm thanh';
            text.title = clip.name || 'Âm thanh';
            const meta = document.createElement('span');
            meta.className = 'drawer-list-meta';
            meta.textContent = `${fmtTimeShort(clip.at)} · ${Math.round((clip.volume ?? 1) * 100)}%`;
            const del = document.createElement('button');
            del.type = 'button';
            del.className = 'btn-clip-mini';
            del.textContent = '×';
            del.title = 'Xóa âm thanh này';
            del.addEventListener('click', (ev) => {
              ev.stopPropagation();
              if (typeof deleteTextClipById === 'function') deleteTextClipById(clip.id);
              syncDrawerLists(true);
            });
            row.addEventListener('click', () => {
              if (typeof selectTextClip === 'function') selectTextClip(clip.id);
              if (typeof switchTab === 'function') switchTab('text-props');
              syncDrawerLists(true);
            });
            row.appendChild(text);
            row.appendChild(meta);
            row.appendChild(del);
            musicListEl.appendChild(row);
          });
        }
      }
    }

    // B. Text / Title / Logo list in Drawer 4
    const textListEl = byId('drawerTextOverlayList');
    if (textListEl && typeof getTextTrack === 'function' && typeof getOverlayTrack === 'function') {
      const tClips = (getTextTrack() && getTextTrack().clips) || [];
      const oClips = (getOverlayTrack() && getOverlayTrack().clips) || [];
      const selId = typeof selectedTextClipId !== 'undefined' ? selectedTextClipId : null;
      const combined = [
        ...tClips.map((c) => ({ id: c.id, kind: c.kind === 'title' ? 'Title' : 'Chữ', label: c.text || (c.kind === 'title' ? 'Khung title trống' : 'Chữ mới'), at: c.at, dur: c.dur })),
        ...oClips.map((c) => ({ id: c.id, kind: 'Ảnh', label: c.name || 'Logo / Ảnh', at: c.at, dur: c.dur }))
      ];
      const sig = JSON.stringify(combined) + '|' + selId;
      if (force || sig !== lastTextListSig) {
        lastTextListSig = sig;
        textListEl.innerHTML = '';
        if (!combined.length) {
          const hint = document.createElement('div');
          hint.className = 'drawer-empty-hint';
          hint.textContent = 'Chưa có chữ, khung title hoặc logo nào trên timeline.';
          textListEl.appendChild(hint);
        } else {
          combined.forEach((item) => {
            const row = document.createElement('div');
            row.className = 'drawer-list-row' + (selId === item.id ? ' active' : '');
            const text = document.createElement('span');
            text.className = 'drawer-list-text';
            text.textContent = `[${item.kind}] ${item.label}`;
            text.title = item.label;
            const meta = document.createElement('span');
            meta.className = 'drawer-list-meta';
            meta.textContent = fmtTimeShort(item.at);
            const del = document.createElement('button');
            del.type = 'button';
            del.className = 'btn-clip-mini';
            del.textContent = '×';
            del.title = 'Xóa lớp này';
            del.addEventListener('click', (ev) => {
              ev.stopPropagation();
              if (typeof deleteTextClipById === 'function') deleteTextClipById(item.id);
              syncDrawerLists(true);
            });
            row.addEventListener('click', () => {
              if (typeof selectTextClip === 'function') selectTextClip(item.id);
              syncDrawerLists(true);
            });
            row.appendChild(text);
            row.appendChild(meta);
            row.appendChild(del);
            textListEl.appendChild(row);
          });
        }
      }
    }

    // C. Vietnamese Subtitle Cues list in Drawer 3
    const subListEl = byId('drawerSubtitleList');
    if (subListEl) {
      const subs = (typeof currentSubtitles !== 'undefined' && Array.isArray(currentSubtitles)) ? currentSubtitles : [];
      const sig = subs.length + '|' + subs.slice(0, 60).map((s) => `${s.start}:${s.text}`).join('|');
      if (force || sig !== lastSubListSig) {
        lastSubListSig = sig;
        subListEl.innerHTML = '';
        if (!subs.length) {
          const hint = document.createElement('div');
          hint.className = 'drawer-empty-hint';
          hint.textContent = 'Chưa có phụ đề tiếng Việt. Bấm "Sub Trung (ASR)" rồi "Dịch sang Việt" hoặc "+ Câu".';
          subListEl.appendChild(hint);
        } else {
          const cap = Math.min(subs.length, 120);
          for (let i = 0; i < cap; i++) {
            const s = subs[i];
            const row = document.createElement('div');
            row.className = 'drawer-list-row';
            const meta = document.createElement('span');
            meta.className = 'drawer-list-meta';
            meta.textContent = fmtTimeShort(s.start);
            const text = document.createElement('span');
            text.className = 'drawer-list-text';
            text.textContent = s.text || '(trống)';
            text.title = s.text || '';
            row.appendChild(meta);
            row.appendChild(text);
            if (typeof calcCueSpeechRateInfo === 'function') {
              const info = calcCueSpeechRateInfo(s.text, s.start, s.end);
              if (info && info.level !== 'ok') {
                const warn = document.createElement('span');
                warn.className = 'drawer-list-meta';
                warn.style.color = info.level === 'severe' ? '#FCA5A5' : '#FCD34D';
                warn.textContent = info.estRate + 'x';
                row.appendChild(warn);
              }
            }
            row.addEventListener('click', () => {
              if (player) {
                player.currentTime = (Number(s.start) || 0) + 0.04;
                player.pause();
              }
              if (typeof updateSubtitlesOverlay === 'function') updateSubtitlesOverlay();
              if (typeof updateTimecode === 'function') updateTimecode();
              if (typeof updatePlayhead === 'function') updatePlayhead();
              if (typeof updateScrubberUI === 'function') updateScrubberUI();
              if (typeof switchTab === 'function') switchTab('subtitle-style');
            });
            subListEl.appendChild(row);
          }
        }
      }
    }
  }

  // =========================================================================
  // 5. TOPBAR SAVE STATUS, PROXY BADGE, SAFE GUIDE SYNC & EMPTY STATE
  // =========================================================================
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
      status.textContent = 'Sẵn sàng';
      status.dataset.state = 'empty';
      status.title = 'Chọn video từ Thư viện hoặc nhập từ máy để bắt đầu';
      return;
    }
    const stateMatchesCurrentVideo = !saveState || !saveState.stem || saveState.stem === getCurrentStem();
    const dirty = stateMatchesCurrentVideo && saveState ? saveState.dirty : false;
    const saving = stateMatchesCurrentVideo && saveState ? saveState.saving : false;
    const sourceLabel = saveState && saveState.sourceVersion === 'final' ? 'bản hoàn tất' : (saveState && saveState.sourceVersion === 'raw' ? 'video gốc' : 'video hiện tại');
    if (saving) {
      wasDirty = true;
      status.textContent = 'Đang lưu…';
      status.dataset.state = 'dirty';
      status.title = 'Đang lưu project timeline của ' + sourceLabel + '.';
      return;
    }
    if (dirty === true) {
      wasDirty = true;
      status.textContent = 'Chưa lưu';
      status.dataset.state = 'dirty';
      status.title = 'Studio tự lưu project timeline của ' + sourceLabel + '.';
      return;
    }
    if (dirty === false && wasDirty) {
      wasDirty = false;
      lastSavedAt = Date.now();
    }
    if (lastSavedAt) {
      const time = new Intl.DateTimeFormat('vi-VN', { hour: '2-digit', minute: '2-digit' }).format(lastSavedAt);
      status.textContent = 'Đã lưu';
      status.dataset.state = 'saved';
      status.title = 'Project timeline của ' + sourceLabel + ' đã lưu lúc ' + time + '.';
    } else {
      status.textContent = 'Đã lưu';
      status.dataset.state = 'saved';
      status.title = 'Tự động lưu timeline đang bật.';
    }
  }

  function syncProxyAndGuides() {
    const proxyPill = byId('proxyStatusPill');
    if (proxyPill) {
      const src = player ? String(player.currentSrc || player.src || '') : '';
      const isProxy = src.includes('proxy_') || (typeof _proxyActiveStem !== 'undefined' && Boolean(_proxyActiveStem) && src.includes('proxy'));
      proxyPill.classList.toggle('visible', isProxy);
    }
    const safeBtn = byId('btnStageSafeGuide');
    if (safeBtn && typeof canvasSettings !== 'undefined') {
      const on = Boolean(canvasSettings.show_safe_guides);
      safeBtn.classList.toggle('active', on);
      safeBtn.setAttribute('aria-pressed', String(on));
    }
  }

  function syncTimelineGapHelp() {
    const deleteButton = byId('btnTimelineDelete');
    if (deleteButton) {
      deleteButton.title = 'Xóa đoạn đang chọn (Delete: dồn nhịp · Shift+Delete: giữ khoảng trống)';
    }
  }

  function refresh() {
    const loaded = hasVideo();
    syncEmptyState(loaded);
    syncSaveState(loaded);
    syncProxyAndGuides();
    syncDrawerLists(false);
  }

  // =========================================================================
  // 6. WIRE EVENTS
  // =========================================================================
  document.querySelectorAll('.rail-item[data-drawer]').forEach((btn) => {
    btn.addEventListener('click', () => {
      openDrawer(btn.dataset.drawer, { toggleIfActive: true, syncInspector: true });
    });
  });

  const toggleLeftBtn = byId('btnToggleLeftDrawer');
  if (toggleLeftBtn) toggleLeftBtn.addEventListener('click', () => toggleDrawer());

  const cnRowBtn = byId('btnToggleCnRow');
  if (cnRowBtn) cnRowBtn.addEventListener('click', (e) => { e.stopPropagation(); toggleCnTrack(); });

  const cnDrawerBtn = byId('btnToggleCnTrack');
  if (cnDrawerBtn) cnDrawerBtn.addEventListener('click', () => toggleCnTrack());

  const btnManualCn = byId('btnManualCn');
  if (btnManualCn) btnManualCn.addEventListener('click', () => toggleCnTrack(true));

  const safeGuideBtn = byId('btnStageSafeGuide');
  if (safeGuideBtn) {
    safeGuideBtn.addEventListener('click', () => {
      const chk = byId('chkShowSafeGuides');
      const next = !(typeof canvasSettings !== 'undefined' && canvasSettings.show_safe_guides);
      if (chk) chk.checked = next;
      if (typeof updateShowSafeGuides === 'function') updateShowSafeGuides(next);
      syncProxyAndGuides();
    });
  }

  const localButton = byId('studioEmptyOpenButton');
  if (localButton) {
    localButton.addEventListener('click', () => {
      const picker = byId('localVideoPicker');
      if (picker) picker.click();
    });
  }
  const libraryButton = byId('studioEmptyLibraryButton');
  if (libraryButton) {
    libraryButton.addEventListener('click', () => {
      openDrawer('library');
      const search = byId('searchInput');
      if (search) search.focus({ preventScroll: true });
    });
  }

  if (player) {
    ['loadstart', 'loadedmetadata', 'emptied', 'error'].forEach((ev) => player.addEventListener(ev, refresh));
    if (window.MutationObserver) {
      new MutationObserver(refresh).observe(player, { attributes: true, attributeFilter: ['src'] });
    }
  }
  const mediaList = byId('mediaList');
  if (mediaList && window.MutationObserver) {
    new MutationObserver(refresh).observe(mediaList, { childList: true, subtree: true });
  }

  // Restore saved drawer state
  const savedTab = safeGetStorage('studio_drawer_tab');
  if (savedTab && ['library', 'audio', 'subtitles', 'text', 'framing', 'tools'].includes(savedTab)) {
    activeDrawer = savedTab;
  }
  drawerCollapsed = safeGetStorage('studio_drawer_collapsed') === '1';

  window.StudioUI = {
    openDrawer,
    toggleDrawer,
    toggleCnTrack,
    setTimelineHeight,
    resetTimelineHeight,
    syncDrawerLists,
  };

  // Keep studio-advanced-visible enabled so legacy helper hooks never hide tools
  body.classList.add('studio-advanced-visible');
  syncTimelineGapHelp();
  applyDrawerState();
  initTimelineSplitter();
  refresh();
  window.setInterval(refresh, 900);
})();
