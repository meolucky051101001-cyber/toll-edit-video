    let _activeDraggingClipId = null;
    function _escTlHtml(val) {
      return String(val == null ? '' : val)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }
    // ========================================================
    // CAPCUT-STYLE INTERACTIVE TIMELINE — PROJECT JSON MULTI-TRACK CORE (P1)
    // videoClipsState giờ là ALIAS SỐNG tới track video đầu tiên của project JSON,
    // nên toàn bộ code cũ đọc/ghi mảng clip phẳng vẫn hoạt động (tương thích ngược).
    // Mỗi clip có thêm `at` = vị trí giây trên timeline (cho phép gap).
    // ========================================================
    function defaultTimelineAudioFilters() {
      return { denoise: 'off', highpass: false, voice_enhance: false, loudnorm: false };
    }

    function normalizeTimelineAudioFilters(raw) {
      const base = defaultTimelineAudioFilters();
      if (!raw || typeof raw !== 'object') return base;
      const dn = String(raw.denoise || 'off').trim().toLowerCase();
      base.denoise = (dn === 'light' || dn === 'medium' || dn === 'strong') ? dn : 'off';
      base.highpass = Boolean(raw.highpass);
      base.voice_enhance = Boolean(raw.voice_enhance ?? raw.voiceEnhance);
      base.loudnorm = Boolean(raw.loudnorm);
      return base;
    }

    function getTimelineAudioFilters() {
      timelineProject.audioFilters = normalizeTimelineAudioFilters(timelineProject.audioFilters);
      return { ...timelineProject.audioFilters };
    }

    function hasActiveTimelineAudioFilters(af = null) {
      const f = normalizeTimelineAudioFilters(af || timelineProject.audioFilters);
      return f.denoise !== 'off' || f.highpass || f.voice_enhance || f.loudnorm;
    }

    function updateAudioFiltersUI() {
      const f = getTimelineAudioFilters();
      const dn = document.getElementById('afDenoise');
      if (dn) dn.value = f.denoise;
      const hp = document.getElementById('afHighpass');
      if (hp) hp.checked = f.highpass;
      const ve = document.getElementById('afVoiceEnhance');
      if (ve) ve.checked = f.voice_enhance;
      const ln = document.getElementById('afLoudnorm');
      if (ln) ln.checked = f.loudnorm;
      const badge = document.getElementById('afStatusBadge');
      if (badge) {
        const activeCount = (f.denoise !== 'off' ? 1 : 0) + (f.highpass ? 1 : 0) + (f.voice_enhance ? 1 : 0) + (f.loudnorm ? 1 : 0);
        badge.innerText = activeCount > 0 ? `Bật ${activeCount} lọc` : 'Tắt';
        if (badge.dataset) badge.dataset.state = activeCount > 0 ? 'done' : 'idle';
      }
    }

    function setTimelineAudioFilter(key, value) {
      pushTimelineHistory('Chỉnh bộ lọc âm FFmpeg');
      const cur = getTimelineAudioFilters();
      if (key === 'denoise') {
        const v = String(value || 'off').trim().toLowerCase();
        cur.denoise = (v === 'light' || v === 'medium' || v === 'strong') ? v : 'off';
      } else if (key === 'highpass') {
        cur.highpass = Boolean(value);
      } else if (key === 'voice_enhance' || key === 'voiceEnhance') {
        cur.voice_enhance = Boolean(value);
      } else if (key === 'loudnorm') {
        cur.loudnorm = Boolean(value);
      }
      timelineProject.audioFilters = cur;
      markTimelineProjectDirty();
      updateAudioFiltersUI();
      return { ...cur };
    }

    function resetTimelineAudioFilters() {
      pushTimelineHistory('Đặt lại bộ lọc âm FFmpeg');
      timelineProject.audioFilters = defaultTimelineAudioFilters();
      markTimelineProjectDirty();
      updateAudioFiltersUI();
      showToast('↺ Đã đặt lại bộ lọc âm thanh FFmpeg');
    }

    let timelineProject = {
      version: 1,
      fps: 30,
      canvas: { w: 1080, h: 1920 },
      audioFilters: defaultTimelineAudioFilters(),
      tracks: [
        { id: 'v1', type: 'video', name: 'Video chính', clips: [] },
        { id: 't1', type: 'text', name: 'Chữ', clips: [] },
        { id: 'o1', type: 'overlay', name: 'Logo/Sticker', clips: [] },
        { id: 'a1', type: 'audio', name: 'Nhạc & SFX', clips: [] }
      ]
    };
    if (typeof window !== 'undefined') {
      window.getTimelineAudioFilters = getTimelineAudioFilters;
      window.setTimelineAudioFilter = setTimelineAudioFilter;
      window.resetTimelineAudioFilters = resetTimelineAudioFilters;
      window.updateAudioFiltersUI = updateAudioFiltersUI;
    }
    let selectedClipId = null;
    let isHandlingSmartPlay = false;
    let timelineUndoStack = [];
    let timelineRedoStack = [];
    let copiedClipBuffer = null;
    let selectedClipIds = [];        // multi-select (Ctrl/Shift click, rubber band)
    let lastMultiSelectAnchorId = null;
    let justRubberBanded = false;

    // Zoom: số pixel trên mỗi giây (100% = 60px/s; dải 10% = 6px/s → 800% = 480px/s)
    const TIMELINE_ZOOM_BASE = 60;
    const TIMELINE_ZOOM_MIN = 6;
    const TIMELINE_ZOOM_MAX = 480;
    let timelinePxPerSec = parseFloat(localStorage.getItem('v1_timeline_pxpersec') || '') || TIMELINE_ZOOM_BASE;
    let timelineSnapEnabled = localStorage.getItem('v1_timeline_snap') !== '0';

    // Migrate mảng clip kiểu cũ (không có `at`) → bố cục liền kề tương đương
    function migrateClipsToAt(clips) {
      const arr = Array.isArray(clips) ? clips : [];
      if (arr.some(c => typeof c.at !== 'number')) {
        let acc = 0;
        arr.forEach((c, i) => {
          c.id = c.id || ('clip_legacy_' + Date.now() + '_' + i);
          c.at = acc;
          acc += Math.max(0.01, c.end - c.start);
        });
      }
      arr.forEach((c, i) => {
        c.id = c.id || ('clip_' + Date.now() + '_' + i);
        c.duration = c.end - c.start;
      });
      return arr;
    }

    Object.defineProperty(window, 'videoClipsState', {
      configurable: true,
      get() { return timelineProject.tracks[0].clips; },
      set(v) { timelineProject.tracks[0].clips = migrateClipsToAt(Array.isArray(v) ? v : []); }
    });

    // Project JSON đầy đủ (dùng cho autosave P6.1 + render ở P6.3 — hiện xuất ra console khi cần debug)
    function getTimelineProjectSnapshot() {
      return JSON.parse(JSON.stringify(timelineProject));
    }

    // ===== P6.1: AUTOSAVE + KHÔI PHỤC PROJECT TIMELINE =====
    let timelineProjectDirty = false;
    let _projectSaveTimer = null;
    // Save/restore are asynchronous; sequence + revision prevent an old response
    // from clearing a newer draft after the user switches videos.
    let _timelineSaveSeq = 0;
    let _timelineSaveInFlight = 0;
    let _timelineSaveQueue = Promise.resolve();
    let _timelineProjectRevision = 0;
    let _timelineRestoreSeq = 0;
    let _timelineLoadedStem = null;
    let _timelineLoadedVersion = null;
    let _timelineInitialized = false;
    let _timelineLastRestoredStem = null;
    let _timelinePendingSourceSwitch = null;
    const _timelineServerRevisions = new Map();
    const _timelineConflicts = new Set();
    const TIMELINE_DRAFT_PREFIX = 'v1.timeline.draft:';

    function timelineDraftKey(stem, sourceVersion) {
      return TIMELINE_DRAFT_PREFIX + encodeURIComponent(String(stem || '')) + ':' + encodeURIComponent(String(sourceVersion || 'final'));
    }

    function saveTimelineDraftOffline(stem, sourceVersion, project, sourceDuration = null) {
      if (!stem || !project || typeof localStorage === 'undefined') return false;
      try {
        const duration = Number(sourceDuration);
        localStorage.setItem(timelineDraftKey(stem, sourceVersion), JSON.stringify({
          version: 1, stem: String(stem), source_version: String(sourceVersion || 'final'),
          expected_revision: _timelineServerRevisions.get(timelineDraftKey(stem, sourceVersion)) ?? '',
          source_duration: Number.isFinite(duration) && duration > 0 ? Number(duration.toFixed(3)) : null,
          project, saved_at: new Date().toISOString()
        }));
        return true;
      } catch (err) {
        // Quota/private-mode failures must never break editing or autosave.
        return false;
      }
    }

    function readTimelineDraftOffline(stem, sourceVersion) {
      if (!stem || typeof localStorage === 'undefined') return null;
      try {
        const raw = localStorage.getItem(timelineDraftKey(stem, sourceVersion));
        const data = raw ? JSON.parse(raw) : null;
        return data && data.project ? data : null;
      } catch (err) {
        return null;
      }
    }

    function clearTimelineDraftOffline(stem, sourceVersion) {
      if (!stem || typeof localStorage === 'undefined') return;
      try { localStorage.removeItem(timelineDraftKey(stem, sourceVersion)); } catch (err) { /* best effort */ }
    }

    function canonicalTimelineSourceVersion(value) {
      const version = String(value || 'final').toLowerCase();
      return (version === 'raw' || version === 'input') ? 'raw' : 'final';
    }

    function timelineSourceVersion() {
      const version = (typeof currentVideoVersion !== 'undefined' && currentVideoVersion) ? currentVideoVersion : 'final';
      return canonicalTimelineSourceVersion(version);
    }

    function copiedClipMatchesCurrentSource() {
      const stem = (typeof currentVideo !== 'undefined' && currentVideo && currentVideo.stem) ? String(currentVideo.stem) : '';
      return Boolean(copiedClipBuffer && copiedClipBuffer.sourceStem === stem && copiedClipBuffer.sourceVersion === timelineSourceVersion());
    }

    function timelineSourceDuration() {
      const duration = (typeof mainPlayer !== 'undefined' && mainPlayer && Number.isFinite(mainPlayer.duration)) ? mainPlayer.duration : 0;
      return duration > 0 ? Number(duration.toFixed(3)) : null;
    }

    function markTimelineProjectDirty() {
      timelineProjectDirty = true;
      _timelineProjectRevision += 1;
      // Keep a browser-local copy before the network request. This is the
      // recovery path when the tab goes offline or the project API is down.
      try {
        if (currentVideo && currentVideo.stem && videoClipsState && videoClipsState.length) {
          saveTimelineDraftOffline(currentVideo.stem, timelineSourceVersion(), getTimelineProjectSnapshot(), timelineSourceDuration());
        }
      } catch (err) { /* snapshot/localStorage must never block editing */ }
    }

    async function saveTimelineProjectNow(silent = true, useKeepalive = false) {
      if (!currentVideo || !currentVideo.stem || !videoClipsState || !videoClipsState.length) return false;
      const stem = String(currentVideo.stem);
      const sourceVersion = timelineSourceVersion();
      const sourceDuration = timelineSourceDuration();
      const revision = _timelineProjectRevision;
      const seq = ++_timelineSaveSeq;
      const project = getTimelineProjectSnapshot();
      // Write the browser copy before queueing network I/O so an unload cannot
      // lose the latest edit while an earlier keepalive request is pending.
      saveTimelineDraftOffline(stem, sourceVersion, project, sourceDuration);
      const payload = { stem, source_version: sourceVersion, source_duration: sourceDuration, project };
      const key = timelineDraftKey(stem, sourceVersion);
      _timelineSaveInFlight += 1;
      const run = async () => {
        try {
          if (_timelineConflicts.has(key)) return false;
          // Read at dispatch, not enqueue: the previous queued save may have advanced it.
          payload.expected_revision = _timelineServerRevisions.get(key) ?? '';
          const res = await fetch('/api/workflow/timeline/project', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Local-Control-Token': (typeof CONTROL_PLANE_TOKEN !== 'undefined' ? CONTROL_PLANE_TOKEN : '__REPLACE_TOKEN__'),
              'X-Dashboard-Input': '1'
            },
            body: JSON.stringify(payload),
            keepalive: useKeepalive
          });
          if (res.status === 409) {
            _timelineConflicts.add(key);
            showToast('Project đã thay đổi ở tab khác. Đã giữ bản nháp, chưa ghi đè lên máy chủ.');
            return false;
          }
          if (!res.ok) return false;
          const receipt = typeof res.json === 'function' ? await res.json() : null;
          if (receipt && receipt.revision) _timelineServerRevisions.set(key, receipt.revision);
          // Do not let a response for an old video/version or old snapshot
          // mark the current, newer draft as clean.
          const stillCurrent = seq === _timelineSaveSeq
            && revision === _timelineProjectRevision
            && currentVideo && String(currentVideo.stem) === stem
            && timelineSourceVersion() === sourceVersion;
          if (stillCurrent) {
            timelineProjectDirty = false;
            clearTimelineDraftOffline(stem, sourceVersion);
            if (!silent) showToast('💾 Đã lưu project timeline!');
          }
          return true;
        } catch (err) {
          console.warn('Lưu project timeline lỗi:', err);
          return false;
        } finally {
          _timelineSaveInFlight = Math.max(0, _timelineSaveInFlight - 1);
        }
      };
      // Chaining (rather than a counter) guarantees POST A starts and settles
      // before POST B starts; the newest queued snapshot is always the last write.
      const queued = _timelineSaveQueue.then(run, run);
      _timelineSaveQueue = queued.catch(() => false);
      return queued;
    }

    function startTimelineAutosave() {
      if (_projectSaveTimer) return;
      _projectSaveTimer = setInterval(() => {
        if (timelineProjectDirty) saveTimelineProjectNow(true);
      }, 10000);
      // Rời tab / tắt trang: cố gắng lưu nốt những thay đổi chưa ghi (best-effort)
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'hidden' && timelineProjectDirty) saveTimelineProjectNow(true, true);
      });
    }

    // Bridge for media-flow: call before changing currentVideo/currentVideoVersion.
    // It is idempotent for same-stem switches and flushes the current source draft.
    async function prepareTimelineVideoSwitch(nextStem, nextVersion) {
      const currentStem = currentVideo && currentVideo.stem ? String(currentVideo.stem) : '';
      const currentVersion = timelineSourceVersion();
      const targetStem = nextStem ? String(nextStem) : '';
      const targetVersion = canonicalTimelineSourceVersion(nextVersion || currentVersion);
      const changesSource = !!targetStem && (targetStem !== currentStem || targetVersion !== currentVersion);
      if (timelineProjectDirty || _timelineSaveInFlight) {
        const saved = await saveTimelineProjectNow(true);
        if (!saved) {
          // The current snapshot is still recoverable locally; allow the switch
          // only if that copy was written successfully.
          const draft = readTimelineDraftOffline(currentStem, currentVersion);
          if (!draft) return false;
        }
      } else if (_timelineSaveQueue) {
        try { await _timelineSaveQueue; } catch (err) { /* queue recovers on next save */ }
      }
      if (changesSource) {
        _timelinePendingSourceSwitch = { stem: targetStem, sourceVersion: targetVersion, fromStem: currentStem, fromVersion: currentVersion };
        if (typeof cancelTimelineFreezePreview === 'function') cancelTimelineFreezePreview();
      }
      return true;
    }

    if (typeof window !== 'undefined') {
      window.prepareTimelineVideoSwitch = prepareTimelineVideoSwitch;
      window.getTimelineSaveState = () => ({
        dirty: !!timelineProjectDirty,
        saving: _timelineSaveInFlight > 0,
        stem: currentVideo && currentVideo.stem ? String(currentVideo.stem) : null,
        sourceVersion: timelineSourceVersion()
      });
    }

    async function maybeRestoreTimelineProject(stem) {
      const sourceVersion = timelineSourceVersion();
      const restoreKey = String(stem || '') + '|' + sourceVersion;
      const restoreSeq = ++_timelineRestoreSeq;
      const restoreRevision = _timelineProjectRevision;
      try {
        if (!stem || !currentVideo || String(currentVideo.stem) !== String(stem)) return false;
        // A loadedmetadata event can fire more than once for the same source.
        if (_timelineLastRestoredStem === restoreKey && _timelineInitialized) return false;
        if (timelineProjectDirty && _timelineLoadedStem === String(stem)) return false;
        const sourceDuration = timelineSourceDuration();
        let data = null;
        try {
          const qs = 'stem=' + encodeURIComponent(stem) + '&source_version=' + encodeURIComponent(sourceVersion) + (sourceDuration ? '&source_duration=' + encodeURIComponent(sourceDuration) : '');
          const res = await fetch('/api/workflow/timeline/project?' + qs);
          if (res.ok) data = await res.json();
        } catch (err) {
          // Offline restore continues with the browser-local draft below.
        }
        if (restoreSeq !== _timelineRestoreSeq || restoreRevision !== _timelineProjectRevision
          || !currentVideo || String(currentVideo.stem) !== String(stem)
          || timelineSourceVersion() !== sourceVersion || window._pendingSaveFreshAfterApply) return false;

        const localDraft = readTimelineDraftOffline(stem, sourceVersion);
        const remoteProject = data && data.exists ? data.project : null;
        const remoteVersion = data && (data.source_version || data.sourceVersion || (data.project && data.project.source_version));
        // Legacy stem-only projects are safe only for the default/final source;
        // never reuse them for raw/input after a render changed duration.
        const remoteVersionMatches = remoteProject && (!remoteVersion ? sourceVersion === 'final' : canonicalTimelineSourceVersion(remoteVersion) === sourceVersion);
        const remoteDuration = data && Number(data.source_duration || data.sourceDuration || (data.project && data.project.source_duration));
        const remoteDurationMatches = !remoteDuration || !sourceDuration || Math.abs(remoteDuration - sourceDuration) <= 0.75;
        const remoteUsable = remoteVersionMatches && remoteDurationMatches ? remoteProject : null;
        const localVersionMatches = !localDraft || !localDraft.source_version || canonicalTimelineSourceVersion(localDraft.source_version) === sourceVersion;
        const localDuration = localDraft && Number(localDraft.source_duration);
        const localDurationMatches = !localDuration || !sourceDuration || Math.abs(localDuration - sourceDuration) <= 0.75;
        const localUsable = localDraft && localVersionMatches && localDurationMatches ? localDraft.project : null;
        const localSavedMs = localDraft && Date.parse(localDraft.saved_at || '');
        const remoteSavedMs = data && Date.parse(data.saved_at || '');
        // A local draft survives only while it is newer/unsynced; prefer it over
        // a server response that predates the last completed/queued autosave.
        const preferLocalDraft = !!localUsable && (!remoteUsable || !Number.isFinite(remoteSavedMs)
          || (Number.isFinite(localSavedMs) && localSavedMs > remoteSavedMs));
        const draftKey = timelineDraftKey(stem, sourceVersion);
        if (data || localUsable) {
          const base = preferLocalDraft ? localDraft.expected_revision : data?.revision;
          _timelineServerRevisions.set(draftKey, base ?? '');
          _timelineConflicts.delete(draftKey);
        }
        const proj = preferLocalDraft ? localUsable : remoteUsable;
        if (!proj || !Array.isArray(proj.tracks)) return false;
        const tracks = proj.tracks.filter(t => t && typeof t === 'object');
        const videoTrack = tracks.find(t => t.type === 'video');
        const clips = videoTrack && Array.isArray(videoTrack.clips) ? videoTrack.clips : [];
        if (!clips.length) return false;

        const pdur = sourceDuration || 0;
        const maxSrcEnd = clips.reduce((m, c) => Math.max(m, +c.end || 0), 0);
        if (pdur > 0 && maxSrcEnd > pdur + 0.75) {
          console.warn('Bỏ khôi phục project: video nguồn đã khác khi lưu', { maxSrcEnd, pdur, sourceVersion });
          return false;
        }

        // Chỉ migrate `at` cho track VIDEO (text/overlay đã dùng at/dur riêng).
        tracks.forEach(t => { if (t.type === 'video' && Array.isArray(t.clips)) migrateClipsToAt(t.clips); });
        // Preserve every existing track; older projects get missing standard tracks.
        const mergedTracks = [videoTrack, ...tracks.filter(t => t !== videoTrack)];
        if (!mergedTracks.some(t => t.type === 'text')) mergedTracks.push({ id: 't1', type: 'text', name: 'Chữ', clips: [] });
        if (!mergedTracks.some(t => t.type === 'overlay')) mergedTracks.push({ id: 'o1', type: 'overlay', name: 'Logo/Sticker', clips: [] });
        if (!mergedTracks.some(t => t.type === 'audio')) mergedTracks.push({ id: 'a1', type: 'audio', name: 'Nhạc & SFX', clips: [] });
        timelineProject = {
          version: proj.version || 1,
          fps: proj.fps || 30,
          canvas: proj.canvas || { w: 1080, h: 1920 },
          audioFilters: normalizeTimelineAudioFilters(proj.audioFilters || proj.audio_filters),
          tracks: mergedTracks
        };
        selectedClipId = clips[0].id;
        selectedClipIds = [selectedClipId];
        timelineUndoStack = [];
        timelineRedoStack = [];
        timelineProjectDirty = false;
        _timelineLastRestoredStem = restoreKey;
        renderVideoClipsTrack();
        updateAudioFiltersUI();
        updateTimelineToolbarStates();
        const nSeg = clips.length;
        const savedAt = (preferLocalDraft && localDraft && localDraft.saved_at) || (remoteUsable && data && data.saved_at) || (localUsable && localDraft && localDraft.saved_at) || 'không rõ';
        showToast(`🔄 Đã khôi phục project timeline đã lưu (${nSeg} đoạn, lưu lúc ${savedAt})!`);
        return true;
      } catch (err) {
        console.warn('Khôi phục project timeline lỗi:', err);
        return false;
      }
    }

    function sortClipsByAt(arr) { return arr.sort((a, b) => (a.at || 0) - (b.at || 0)); }

    function setSingleSelection(clipId) {
      selectedClipId = clipId;
      selectedClipIds = [clipId];
      lastMultiSelectAnchorId = clipId;
    }

    function clearMultiSelect() {
      selectedClipIds = [];
      lastMultiSelectAnchorId = null;
    }

    function selectAllTimelineClips() {
      if (!videoClipsState.length) return;
      selectedClipIds = videoClipsState.map(c => c.id);
      selectedClipId = selectedClipIds[selectedClipIds.length - 1];
      renderVideoClipsTrack();
      showToast(`🔖 Đã chọn tất cả ${selectedClipIds.length} đoạn (Ctrl+A)`);
    }

    function toggleMultiSelect(clipId, rangeMode) {
      const anchorIdx = videoClipsState.findIndex(c => c.id === lastMultiSelectAnchorId);
      const targetIdx = videoClipsState.findIndex(c => c.id === clipId);
      if (rangeMode && anchorIdx > -1 && targetIdx > -1) {
        const a = Math.min(anchorIdx, targetIdx);
        const b = Math.max(anchorIdx, targetIdx);
        selectedClipIds = videoClipsState.slice(a, b + 1).map(c => c.id);
        selectedClipId = clipId;
        renderVideoClipsTrack();
        return;
      }
      const i = selectedClipIds.indexOf(clipId);
      if (i > -1) selectedClipIds.splice(i, 1);
      else selectedClipIds.push(clipId);
      lastMultiSelectAnchorId = clipId;
      if (selectedClipIds.length) selectedClipId = selectedClipIds[selectedClipIds.length - 1];
      renderVideoClipsTrack();
    }

    // Xóa clip khỏi mảng và rip-nhịp: mọi đoạn bên phải được kéo về trái lấp chỗ trống
    function rippleRemoveClipIdx(clips, idx) {
      const c = clips[idx];
      if (!c) return null;
      clips.splice(idx, 1);
      const d = clipDurOf(c);
      clips.forEach(k => { if ((k.at || 0) > (c.at || 0) + 1e-6) k.at = (k.at || 0) - d; });
      return c;
    }

    // Chèn clip tại vị trí timeline atTime, đẩy các đoạn chồng lấn sang phải
    function rippleInsertClip(clips, atTime, clip) {
      clip.at = Math.max(0, atTime);
      const d = clipDurOf(clip);
      clips.forEach(k => { if ((k.at || 0) >= clip.at - 1e-6) k.at = (k.at || 0) + d; });
      clips.push(clip);
      sortClipsByAt(clips);
    }

    function pushTimelineHistory(actionLabel = '') {
      if (!videoClipsState || !videoClipsState.length) return;
      markTimelineProjectDirty(); // P6.1: mọi thao tác sửa timeline đều đánh dấu chờ autosave
      // History is captured before the mutation; refresh the offline copy after
      // the current synchronous edit has completed.
      Promise.resolve().then(() => {
        try {
          if (timelineProjectDirty && currentVideo && currentVideo.stem && videoClipsState && videoClipsState.length) {
            saveTimelineDraftOffline(currentVideo.stem, timelineSourceVersion(), getTimelineProjectSnapshot(), timelineSourceDuration());
          }
        } catch (err) { /* best effort */ }
      });
      timelineUndoStack.push({
        project: JSON.parse(JSON.stringify(timelineProject)),
        selectedClipId: selectedClipId,
        selectedClipIds: [...selectedClipIds],
        selectedTextClipId: selectedTextClipId,
        actionLabel: actionLabel
      });
      if (timelineUndoStack.length > 40) {
        timelineUndoStack.shift();
      }
      timelineRedoStack = [];
      updateTimelineToolbarStates();
    }

    function updateTimelineToolbarStates() {
      if (copiedClipBuffer && !copiedClipMatchesCurrentSource()) copiedClipBuffer = null;
      const undoBtn = document.getElementById('btnTimelineUndo');
      if (undoBtn) {
        undoBtn.style.opacity = timelineUndoStack.length > 0 ? '1' : '0.45';
        undoBtn.title = timelineUndoStack.length > 0
          ? `Hoàn tác thao tác vừa làm (${timelineUndoStack.length} bước lưu - Phím tắt: Ctrl+Z)`
          : 'Chưa có thao tác nào để hoàn tác (Phím tắt: Ctrl+Z)';
      }
      const redoBtn = document.getElementById('btnTimelineRedo');
      if (redoBtn) {
        redoBtn.style.opacity = timelineRedoStack.length > 0 ? '1' : '0.45';
        redoBtn.title = timelineRedoStack.length > 0
          ? `Làm lại thao tác (${timelineRedoStack.length} bước - Phím tắt: Ctrl+Y)`
          : 'Chưa có thao tác nào để làm lại (Phím tắt: Ctrl+Y)';
      }
      const pasteBtn = document.getElementById('btnTimelinePaste');
      if (pasteBtn) {
        pasteBtn.style.opacity = copiedClipBuffer ? '1' : '0.65';
        if (copiedClipBuffer) {
          const clipDur = Math.max(0.1, Number(copiedClipBuffer.timelineDuration) || clipDurOf(copiedClipBuffer.clip || copiedClipBuffer)).toFixed(1);
          pasteBtn.title = `Dán đoạn đã copy (${formatTime(copiedClipBuffer.start)} - ${formatTime(copiedClipBuffer.end)}, ${clipDur}s) - Phím tắt: Ctrl+V`;
        }
      }
      const delBtn = document.getElementById('btnTimelineDelete');
      if (delBtn) {
        const n = selectedClipIds.length;
        delBtn.title = n > 1
          ? `Xóa ${n} đoạn đang chọn (Del: rip-nhịp dồn về trái, Shift+Del: xóa để trống)`
          : 'Xóa đoạn đang chọn (Del: rip-nhịp dồn về trái, Shift+Del: xóa để trống)';
      }
      updateSnapToggleUi();
    }

    function restoreTimelineSnapshot(prevState) {
      timelineProject = JSON.parse(JSON.stringify(prevState.project));
      timelineProject.audioFilters = normalizeTimelineAudioFilters(timelineProject.audioFilters || timelineProject.audio_filters);
      const validIds = new Set(videoClipsState.map(c => c.id));
      selectedClipId = validIds.has(prevState.selectedClipId) ? prevState.selectedClipId : null;
      selectedClipIds = Array.isArray(prevState.selectedClipIds)
        ? prevState.selectedClipIds.filter(id => validIds.has(id))
        : [];
      if (!selectedClipId && videoClipsState.length) selectedClipId = videoClipsState[0].id;
      if (selectedClipId && !selectedClipIds.includes(selectedClipId)) selectedClipIds.push(selectedClipId);
      const validTextIds = new Set(getAllTextClips().map(c => c.id));
      selectedTextClipId = (prevState.selectedTextClipId && validTextIds.has(prevState.selectedTextClipId))
        ? prevState.selectedTextClipId
        : null;
      renderVideoClipsTrack();
      updateTimelineToolbarStates();
      updateTextPropsPanel();
      updateAudioFiltersUI();
      syncMusicTrackPreview(true);
      if (typeof window !== 'undefined' && window.StudioTitleFrames && typeof window.StudioTitleFrames.sync === 'function') {
        window.StudioTitleFrames.sync();
      }
      if (typeof updateSubtitlesOverlay === 'function') updateSubtitlesOverlay();
    }

    function undoTimelineEdit() {
      if (!timelineUndoStack.length) {
        showToast('ℹ️ Không còn thao tác nào trước đó để hoàn tác (Ctrl+Z)!');
        return;
      }
      const prevState = timelineUndoStack.pop();
      timelineRedoStack.push({
        project: JSON.parse(JSON.stringify(timelineProject)),
        selectedClipId: selectedClipId,
        selectedClipIds: [...selectedClipIds],
        selectedTextClipId: selectedTextClipId,
        actionLabel: prevState.actionLabel
      });
      restoreTimelineSnapshot(prevState);
      markTimelineProjectDirty();
      showToast(`↩️ Đã hoàn tác (Ctrl+Z)! Còn ${videoClipsState.length} đoạn video.`);
    }

    function redoTimelineEdit() {
      if (!timelineRedoStack.length) {
        showToast('ℹ️ Không có thao tác nào để làm lại (Ctrl+Y)!');
        return;
      }
      const nextState = timelineRedoStack.pop();
      timelineUndoStack.push({
        project: JSON.parse(JSON.stringify(timelineProject)),
        selectedClipId: selectedClipId,
        selectedClipIds: [...selectedClipIds],
        selectedTextClipId: selectedTextClipId,
        actionLabel: nextState.actionLabel
      });
      restoreTimelineSnapshot(nextState);
      markTimelineProjectDirty();
      showToast(`↪️ Đã làm lại thao tác (Ctrl+Y)! Hiện có ${videoClipsState.length} đoạn video.`);
    }

    // ===== ZOOM ENGINE =====
    function applyZoomLayout() {
      const span = getTimelineSpan();
      const widthPx = span > 0 ? Math.max(240, Math.round(span * timelinePxPerSec)) : 0;
      document.querySelectorAll('.timeline-tracks .track-content').forEach(el => {
        el.style.width = widthPx ? widthPx + 'px' : '';
      });
      document.querySelectorAll('.timeline-tracks .track-row').forEach(el => {
        el.style.minWidth = widthPx ? (widthPx + 228) + 'px' : '';
      });
      const rulerEl = document.getElementById('timelineRuler');
      if (rulerEl) rulerEl.style.minWidth = widthPx ? (widthPx + 228) + 'px' : '';
      const clipsContainer = document.getElementById('videoClipsContainer');
      if (clipsContainer) clipsContainer.style.width = widthPx ? widthPx + 'px' : '';
      const textTrackContainer = document.getElementById('textOverlayTrack');
      if (textTrackContainer) textTrackContainer.style.width = widthPx ? widthPx + 'px' : '';
      const musicTrackContainer = document.getElementById('musicTrack');
      if (musicTrackContainer) musicTrackContainer.style.width = widthPx ? widthPx + 'px' : '';
      drawAudioWaveform(); // P5: vẽ lại waveform theo zoom mới
      const audioStrip = document.getElementById('audioStripLabel');
      if (audioStrip) audioStrip.style.width = widthPx ? (widthPx - 8) + 'px' : '';
      const slider = document.getElementById('timelineZoomSlider');
      if (slider) slider.value = String(Math.round(timelinePxPerSec));
      const pct = document.getElementById('timelineZoomPct');
      if (pct) pct.innerText = Math.round((timelinePxPerSec / TIMELINE_ZOOM_BASE) * 100) + '%';
      localStorage.setItem('v1_timeline_pxpersec', String(Math.round(timelinePxPerSec * 100) / 100));
    }

    let _zoomRafPending = null;
    function zoomTimelineTo(newPx, anchorClientX = null) {
      newPx = Math.max(TIMELINE_ZOOM_MIN, Math.min(TIMELINE_ZOOM_MAX, newPx));
      if (Math.abs(newPx - timelinePxPerSec) < 0.01) return;
      const scrollEl = document.getElementById('timelineTracks');
      const content = document.getElementById('videoClipsTrackContent');
      let anchorT = null;
      if (scrollEl && content && anchorClientX != null) {
        const rect = content.getBoundingClientRect();
        if (rect.width > 0) anchorT = (anchorClientX - rect.left) / timelinePxPerSec;
      }
      timelinePxPerSec = newPx;
      // P8-opt: gộp các event zoom liên tiếp (Ctrl+lăn/slider) thành 1 lần render mỗi khung hình
      if (_zoomRafPending) cancelAnimationFrame(_zoomRafPending);
      _zoomRafPending = requestAnimationFrame(() => {
        _zoomRafPending = null;
        renderVideoClipsTrack();
        if (anchorT != null && scrollEl && content) {
          const rect2 = content.getBoundingClientRect();
          const desiredLeft = anchorClientX - anchorT * timelinePxPerSec;
          scrollEl.scrollLeft += (rect2.left - desiredLeft);
        }
      });
    }

    function zoomFitTimeline() {
      const scrollEl = document.getElementById('timelineTracks');
      const span = getTimelineSpan();
      if (!scrollEl || span <= 0) return;
      const avail = Math.max(120, scrollEl.clientWidth - 244);
      zoomTimelineTo(avail / span);
    }

    // ===== SNAP ENGINE (ngưỡng 8px, bật/tắt phím N) =====
    function getSnapTargets(excludeClipId) {
      const targets = [0];
      videoClipsState.forEach(c => {
        if (c.id === excludeClipId) return;
        targets.push(c.at || 0);
        targets.push((c.at || 0) + clipDurOf(c));
      });
      targets.push(getEditedTimelineTime()); // playhead
      (currentSubtitles || []).forEach(s => {
        if (typeof s.start === 'number') targets.push(s.start);
        if (typeof s.end === 'number') targets.push(s.end);
      });
      return targets;
    }

    function showSnapGuide(tlT) {
      const g = document.getElementById('snapGuide');
      if (!g) return;
      const content = document.querySelector('.track-content');
      const row = document.querySelector('.track-row');
      if (!content || !row) return;
      g.style.display = 'block';
      g.style.left = (row.offsetLeft + content.offsetLeft + tlT * timelinePxPerSec) + 'px';
    }

    function hideSnapGuide() {
      const g = document.getElementById('snapGuide');
      if (g) g.style.display = 'none';
    }

    function snapTimelineTime(t, excludeClipId = null) {
      hideSnapGuide();
      if (!timelineSnapEnabled) return t;
      const threshold = 8 / timelinePxPerSec;
      let best = null;
      let bestD = threshold;
      getSnapTargets(excludeClipId).forEach(tt => {
        const d = Math.abs(tt - t);
        if (d < bestD) { bestD = d; best = tt; }
      });
      if (best != null) {
        showSnapGuide(best);
        return best;
      }
      return t;
    }

    function setSnapEnabled(v) {
      timelineSnapEnabled = !!v;
      localStorage.setItem('v1_timeline_snap', v ? '1' : '0');
      updateSnapToggleUi();
      showToast(v
        ? '🧲 Đã BẬT snap (N): mép kéo dính vào playhead / mép clip / mép phụ đề'
        : '🧲 Đã TẮT snap (N): mép kéo di chuyển tự do');
    }

    function updateSnapToggleUi() {
      const b = document.getElementById('btnSnapToggle');
      if (b) {
        b.classList.toggle('active-snap', timelineSnapEnabled);
        b.style.opacity = timelineSnapEnabled ? '1' : '0.5';
      }
    }

    // ===== Tiện ích phát / trim bằng phím =====
    function cyclePlayRate() {
      if (!mainPlayer) return;
      const rates = [1, 1.5, 2, 3];
      const cur = mainPlayer.playbackRate || 1;
      const idx = rates.findIndex(r => Math.abs(r - cur) < 0.05);
      const next = rates[(idx + 1) % rates.length];
      if (typeof setSpeed === 'function') {
        setSpeed(next);
      } else {
        mainPlayer.playbackRate = next;
        showToast(`⏩ Tốc độ phát: ${next}x (phím L để xoay vòng)`);
      }
      if (mainPlayer.paused) mainPlayer.play().catch(() => {});
    }

    function trimSelectedClipToPlayhead(mode) {
      if (!mainPlayer || !videoClipsState.length) return;
      const clip = videoClipsState.find(c => c.id === selectedClipId) || videoClipsState[0];
      const t = mainPlayer.currentTime;
      if (t < clip.start + 0.12 || t > clip.end - 0.12) {
        showToast('⚠️ Đặt playhead BÊN TRONG đoạn cần trim (cách mép ≥ 0.12s) rồi bấm Q (đầu) / W (cuối)!');
        return;
      }
      pushTimelineHistory(mode === 'head' ? 'Trim đầu tới playhead (Q)' : 'Trim cuối tới playhead (W)');
      if (mode === 'head') {
        const deltaTl = (t - clip.start) / clipSpeedOf(clip);
        clip.start = t;
        clip.at = (clip.at || 0) + deltaTl;
      } else {
        clip.end = t;
      }
      clip.duration = clip.end - clip.start;
      renderVideoClipsTrack();
      showToast(mode === 'head'
        ? `✂️ Đã trim ĐẦU đoạn tới ${formatTime(t)} (Q) — mép trái dính playhead`
        : `✂️ Đã trim CUỐI đoạn tới ${formatTime(t)} (W) — mép phải dính playhead`);
    }

    // ========================================================
    // P2: PANEL THUỘC TÍNH CLIP + CROP EDITOR TRÊN PREVIEW
    // ========================================================
    let cropOverlayEl = null;
    let cropEditorActive = false;
    let cropEditorClipId = null;
    const _cpEditPushed = {};

    function ensurePropHistory(key, label) {
      if (!_cpEditPushed[key]) { pushTimelineHistory(label); _cpEditPushed[key] = true; }
    }

    function commitPropEdit(key) { _cpEditPushed[key] = false; }

    function getSelectedClip() {
      return videoClipsState.find(c => c.id === selectedClipId) || null;
    }

    function getActiveTimelineClip() {
      if (!videoClipsState || !videoClipsState.length) return null;
      const t = mainPlayer ? (mainPlayer.currentTime || 0) : 0;
      return videoClipsState.find(c => c.id === selectedClipId && t >= c.start - 0.05 && t <= c.end + 0.05)
        || videoClipsState.find(c => t >= c.start - 0.05 && t <= c.end + 0.05)
        || getSelectedClip()
        || videoClipsState[0];
    }

    function toggleClipMuteById(clipId) {
      const clip = videoClipsState.find(c => c.id === clipId);
      if (!clip) return;
      pushTimelineHistory(clip.muted ? 'Bật tiếng đoạn' : 'Tắt tiếng đoạn');
      clip.muted = !clip.muted;
      renderVideoClipsTrack();
      updateClipPropsPanel();
      if (getActiveTimelineClip()?.id === clip.id || selectedClipId === clip.id) {
        previewClipAudio(clip);
      }
      showToast(clip.muted ? '🔇 Đã tắt tiếng đoạn này (giọng lồng AI mới thêm vẫn giữ nguyên!)' : '🔊 Đã bật lại tiếng đoạn này');
    }

    function previewClipAudio(clip) {
      if (!mainPlayer || !clip) return;
      if (typeof syncVocalPlayer === 'function') {
        syncVocalPlayer();
        return;
      }
      const masterVol = (typeof masterVolume === 'number' && Number.isFinite(masterVolume)) ? Math.max(0, Math.min(1, masterVolume)) : 1;
      const vol = clip.muted ? 0 : Math.max(0, Math.min(1, ((typeof clip.volume === 'number') ? clip.volume : 1) * masterVol));
      const wantMuted = !!clip.muted || vol <= 0.001;
      if (Math.abs((mainPlayer.volume ?? 1) - vol) > 0.01) mainPlayer.volume = vol;
      if (mainPlayer.muted !== wantMuted) mainPlayer.muted = wantMuted;
    }

    function updateVocalStatusBadgeUI() {
      const clip = getSelectedClip();
      const vm = (clip && clip.vocal_mode) || (typeof currentVocalIsolationMode !== 'undefined' ? currentVocalIsolationMode : 'full');
      document.querySelectorAll('.cp-vocal-mode-btn').forEach(btn => {
        btn.classList.toggle('active', btn.getAttribute('data-mode') === vm);
      });
      const badgeVocal = document.getElementById('cpVocalStatusBadge');
      if (badgeVocal && typeof currentVocalTracks !== 'undefined') {
        badgeVocal.style.color = '';
        badgeVocal.style.background = '';
        if (currentVocalTracks.has_separated) {
          badgeVocal.innerText = 'Đã tách';
          badgeVocal.title = 'Đã tách sẵn giọng nói & nhạc nền (BS-RoFormer)';
          if (badgeVocal.dataset) badgeVocal.dataset.state = 'done';
        } else if ((typeof isSeparatingVocals !== 'undefined' && isSeparatingVocals) || currentVocalTracks.status === 'running') {
          const pct = currentVocalTracks.progress || 0;
          badgeVocal.innerText = `Đang tách ${pct}%`;
          badgeVocal.title = `Đang tách âm thanh AI BS-RoFormer (${pct}%)`;
          if (badgeVocal.dataset) badgeVocal.dataset.state = 'running';
        } else if (currentVocalTracks.has_instrumental || Boolean(currentVocalTracks.instrumental_url)) {
          badgeVocal.innerText = 'Có nhạc';
          badgeVocal.title = 'Đã có nhạc nền không lời';
          if (badgeVocal.dataset) badgeVocal.dataset.state = 'partial';
        } else {
          badgeVocal.innerText = 'Chưa tách';
          badgeVocal.title = 'Chưa chạy tách giọng BS-RoFormer';
          if (badgeVocal.dataset) badgeVocal.dataset.state = 'idle';
        }
      }
    }
    if (typeof window !== 'undefined') window.updateVocalStatusBadgeUI = updateVocalStatusBadgeUI;

    function updateClipPropsPanel() {
      // Audio Filters & Vocal Isolation live in Drawer 2 and must stay fresh even when no clip is selected
      updateAudioFiltersUI();
      updateVocalStatusBadgeUI();
      const emptyMsg = document.getElementById('cpEmptyMsg');
      const body = document.getElementById('cpBody');
      if (!emptyMsg || !body) return;
      const clip = getSelectedClip();
      if (cropEditorActive && (!clip || clip.id !== cropEditorClipId)) removeCropOverlay();
      if (!clip) {
        emptyMsg.style.display = 'block';
        body.style.display = 'none';
        return;
      }
      emptyMsg.style.display = 'none';
      body.style.display = 'flex';

      const idx = videoClipsState.indexOf(clip) + 1;
      document.getElementById('cpClipName').innerText = `Đoạn ${idx}`;
      document.getElementById('cpClipInfo').innerText =
        `${formatTime(clip.start)}-${formatTime(clip.end)} nguồn → ${clipDurOf(clip).toFixed(2)}s trên timeline`;

      const spd = clipSpeedOf(clip);
      document.getElementById('cpSpeed').value = spd;
      document.getElementById('cpSpeedVal').innerText = spd.toFixed(2) + 'x';
      document.getElementById('cpKeepPitch').checked = clip.keepPitch !== false;
      const vol = (typeof clip.volume === 'number') ? clip.volume : 1;
      document.getElementById('cpVolume').value = Math.round(vol * 100);
      document.getElementById('cpVolumeVal').innerText = Math.round(vol * 100) + '%' + (clip.muted ? ' (tắt tiếng)' : '');
      const muteBtn = document.getElementById('btnCpMuteToggle');
      if (muteBtn) {
        muteBtn.classList.toggle('on', !!clip.muted);
        muteBtn.innerText = clip.muted ? '🔇 Đang tắt tiếng' : '🔇 Tắt tiếng';
      }
      document.querySelectorAll('#tabClipProps .cp-chip[data-vol]').forEach(btn => {
        const pv = parseFloat(btn.dataset.vol);
        btn.classList.toggle('on', !clip.muted && Math.abs(vol - pv) < 0.02);
      });
      document.getElementById('cpFadeIn').value = clip.fadeIn || 0;
      document.getElementById('cpFadeOut').value = clip.fadeOut || 0;
      document.getElementById('cpRotate').value = String(clip.rotate || 0);
      document.getElementById('cpFlipH').classList.toggle('on', !!clip.flipH);
      document.getElementById('cpFlipV').classList.toggle('on', !!clip.flipV);
      document.getElementById('cpReverse').checked = !!clip.reverse;
      document.getElementById('cpDetach').checked = !!clip.detachAudio;
      document.getElementById('cpFreeze').value = clip.freeze || 0;
      const badge = document.getElementById('cpCropBadge');
      if (clip.crop) {
        badge.style.display = 'block';
        badge.innerText = `crop: x=${clip.crop.x.toFixed(2)} y=${clip.crop.y.toFixed(2)} w=${clip.crop.w.toFixed(2)} h=${clip.crop.h.toFixed(2)}`;
      } else {
        badge.style.display = 'none';
      }

      // P4: transition + fx
      const isLast = videoClipsState.indexOf(clip) === videoClipsState.length - 1;
      const transSec = document.getElementById('cpTransSection');
      if (transSec) transSec.style.opacity = isLast ? '0.5' : '1';
      const tr = clip.trans || null;
      document.getElementById('cpTransType').value = tr ? tr.type : 'none';
      document.getElementById('cpTransDur').value = tr ? tr.dur : 0.5;
      document.getElementById('cpTransDur').disabled = !tr || isLast;
      document.getElementById('cpTransHint').innerText = isLast
        ? 'Đoạn cuối — không có đoạn kế để nối chuyển cảnh.'
        : 'Chỉ áp dụng giữa 2 đoạn liền kề; timeline tự co ngắn, phụ đề/nhạc tự canh lại.';
      const fx = clip.fx || {};
      const fxBright = Number.isFinite(Number(fx.brightness)) ? Number(fx.brightness) : 0;
      const fxContrast = (fx.contrast === undefined || fx.contrast === null || !Number.isFinite(Number(fx.contrast))) ? 1 : Number(fx.contrast);
      const fxSat = (fx.saturation === undefined || fx.saturation === null || !Number.isFinite(Number(fx.saturation))) ? 1 : Number(fx.saturation);
      const fxTemp = Number.isFinite(Number(fx.temperature)) ? Number(fx.temperature) : 0;
      const fxBlur = Number.isFinite(Number(fx.blur)) ? Number(fx.blur) : 0;
      document.getElementById('cpFxBrightness').value = Math.round(fxBright * 100);
      document.getElementById('cpFxBrightnessVal').innerText = Math.round(fxBright * 100) + '%';
      document.getElementById('cpFxContrast').value = Math.round(fxContrast * 100);
      document.getElementById('cpFxContrastVal').innerText = Math.round(fxContrast * 100) + '%';
      document.getElementById('cpFxSaturation').value = Math.round(fxSat * 100);
      document.getElementById('cpFxSaturationVal').innerText = Math.round(fxSat * 100) + '%';
      document.getElementById('cpFxTemperature').value = Math.round(fxTemp * 100);
      document.getElementById('cpFxTemperatureVal').innerText = Math.round(fxTemp * 100) + '%';
      document.getElementById('cpFxBlur').value = Math.round(fxBlur);
      document.getElementById('cpFxBlurVal').innerText = String(Math.round(fxBlur));
      document.getElementById('cpFxVignette').checked = !!fx.vignette;
    }
    window.updateClipPropsPanel = updateClipPropsPanel;

    function applyClipVisualPreview() {
      const v = mainPlayer;
      if (!v) return;
      const clip = getSelectedClip();
      const rot = clip ? (clip.rotate || 0) : 0;
      const fh = clip ? !!clip.flipH : false;
      const fv = clip ? !!clip.flipV : false;
      if (!clip) {
        v.style.transform = '';
        v.style.filter = '';
        v.style.boxShadow = '';
        return;
      }
      // P4: preview filter màu bằng CSS (gần đúng — render chính xác bằng FFmpeg eq/boxblur/vignette)
      const fx = clip.fx;
      if (fx) {
        const parts = [];
        const bVal = Number.isFinite(Number(fx.brightness)) ? Number(fx.brightness) : 0;
        const cVal = (fx.contrast === undefined || fx.contrast === null || !Number.isFinite(Number(fx.contrast))) ? 1 : Number(fx.contrast);
        const sVal = (fx.saturation === undefined || fx.saturation === null || !Number.isFinite(Number(fx.saturation))) ? 1 : Number(fx.saturation);
        const blurVal = Number.isFinite(Number(fx.blur)) ? Number(fx.blur) : 0;
        if (absNz(bVal)) parts.push(`brightness(${1 + bVal})`);
        if (Math.abs(cVal - 1) > 0.01) parts.push(`contrast(${cVal.toFixed(2)})`);
        if (Math.abs(sVal - 1) > 0.01) parts.push(`saturate(${sVal.toFixed(2)})`);
        if (blurVal > 0) parts.push(`blur(${(blurVal * 1.2).toFixed(1)}px)`);
        v.style.filter = parts.join(' ');
        v.style.boxShadow = fx.vignette ? 'inset 0 0 90px rgba(0,0,0,0.7)' : '';
      } else {
        v.style.filter = '';
        v.style.boxShadow = '';
      }
      if (!rot && !fh && !fv) {
        v.style.transform = '';
        return;
      }
      // Xoay 90/270 phải thu nhỏ vừa khung để không tràn canvas
      const r = v.getBoundingClientRect();
      const swap = (rot === 90 || rot === 270);
      const k = (swap && r.width > 0) ? r.height / r.width : 1;
      v.style.transformOrigin = 'center center';
      v.style.transform = `rotate(${rot}deg) scale(${fh ? -k : k}, ${fv ? -k : k})`;
    }

    function absNz(v) { return Math.abs(+v || 0) > 0.01; }

    // ===== P4: TRANSITION giữa 2 đoạn liền kề (xfade) =====
    function setClipTransition(clipId, type, dur) {
      const idx = videoClipsState.findIndex(c => c.id === clipId);
      if (idx === -1) return false;
      if (idx >= videoClipsState.length - 1) {
        showToast('⚠️ Chuyển cảnh chỉ áp dụng cho đoạn có đoạn kế liền sau!');
        return false;
      }
      const cur = videoClipsState[idx];
      const next = videoClipsState[idx + 1];
      const D0 = (cur.trans && cur.trans.dur) || 0;
      // khoảng hở giữa 2 đoạn (bù trừ phần chồng lấn của transition đang có)
      const gap = (next.at || 0) - ((cur.at || 0) + clipDurOf(cur)) + D0;
      if (Math.abs(gap) > 0.05) {
        showToast('⚠️ Chuyển cảnh chỉ áp dụng khi 2 đoạn LIỀN NHAU. Hãy xóa khoảng trống trước (Del = rip-nhịp)!');
        return false;
      }
      pushTimelineHistory(type ? 'Thêm/sửa chuyển cảnh' : 'Xóa chuyển cảnh');
      let D1 = 0;
      if (type) {
        D1 = Math.max(0.2, Math.min(1.0, parseFloat(dur) || 0.5, 0.9 * Math.min(clipDurOf(cur), clipDurOf(next))));
        cur.trans = { type: type, dur: +D1.toFixed(3) };
      } else {
        delete cur.trans;
      }
      const delta = D0 - D1;
      if (Math.abs(delta) > 1e-6) {
        for (let k = idx + 1; k < videoClipsState.length; k++) {
          videoClipsState[k].at = (videoClipsState[k].at || 0) + delta;
        }
      }
      renderVideoClipsTrack();
      updateClipPropsPanel();
      return true;
    }

    function openClipPropsTab() {
      const inContextOverlay = Boolean(document.body && document.body.classList && document.body.classList.contains('studio-context-open'));
      if (!inContextOverlay && document.getElementById('tabClipProps')?.style.display !== 'none') return;
      if (typeof switchTab === 'function') {
        switchTab('clip-props');
        return;
      }
      const btn = document.querySelector('.panel-tab[data-tab="clip-props"]')
        || [...document.querySelectorAll('.panel-tab')].find(b => b.textContent.includes('Clip') || b.textContent.includes('Thuộc Tính'));
      if (btn) btn.click();
    }

    function getVideoDisplayRect() {
      const v = mainPlayer;
      if (!v) return null;
      const r = v.getBoundingClientRect();
      const vw = v.videoWidth, vh = v.videoHeight;
      if (!vw || !vh || r.width <= 0) return null;
      const scale = Math.min(r.width / vw, r.height / vh);
      const w = vw * scale, h = vh * scale;
      return { left: r.left + (r.width - w) / 2, top: r.top + (r.height - h) / 2, width: w, height: h };
    }

    function removeCropOverlay() {
      if (cropOverlayEl) { cropOverlayEl.remove(); cropOverlayEl = null; }
      cropEditorActive = false;
      const btn = document.getElementById('cpCropToggle');
      if (btn) btn.classList.remove('on');
    }

    function buildCropOverlay() {
      const clip = getSelectedClip();
      const disp = getVideoDisplayRect();
      if (!clip || !disp) {
        showToast('⚠️ Chưa có video hoặc chưa chọn đoạn để cắt gọt!');
        return;
      }
      if (!clip.crop) clip.crop = { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
      cropEditorClipId = clip.id;
      cropEditorActive = true;
      renderCropOverlay();
      const btn = document.getElementById('cpCropToggle');
      if (btn) btn.classList.add('on');
      showToast('✂️ Kéo khung xanh để chọn vùng giữ, kéo 4 góc co giãn, lăn chuột trên khung để zoom. Bấm nút lần nữa để tắt.');
    }

    function renderCropOverlay() {
      const clip = getSelectedClip();
      const disp = getVideoDisplayRect();
      if (!clip || !clip.crop || !disp) { removeCropOverlay(); return; }
      const c = clip.crop;
      if (cropOverlayEl) cropOverlayEl.remove();
      const wrap = document.createElement('div');
      wrap.id = 'clipCropOverlay';
      wrap.style.cssText = `position:fixed; left:${disp.left}px; top:${disp.top}px; width:${disp.width}px; height:${disp.height}px; z-index:9998; pointer-events:none;`;
      const shade = (s) => `<div style="position:absolute; background:rgba(2,6,23,0.72); pointer-events:none; ${s}"></div>`;
      const handleCss = 'position:absolute; width:12px; height:12px; background:#38bdf8; border:2px solid #fff; border-radius:3px; pointer-events:auto; z-index:2;';
      wrap.innerHTML =
        shade(`left:0;top:0;width:100%;height:${(c.y * 100).toFixed(3)}%;`) +
        shade(`left:0;bottom:0;width:100%;height:${((1 - c.y - c.h) * 100).toFixed(3)}%;`) +
        shade(`left:0;top:${(c.y * 100).toFixed(3)}%;width:${(c.x * 100).toFixed(3)}%;height:${(c.h * 100).toFixed(3)}%;`) +
        shade(`right:0;top:${(c.y * 100).toFixed(3)}%;width:${((1 - c.x - c.w) * 100).toFixed(3)}%;height:${(c.h * 100).toFixed(3)}%;`) +
        `<div id="cropSelRect" style="position:absolute; left:${(c.x * 100).toFixed(3)}%; top:${(c.y * 100).toFixed(3)}%; width:${(c.w * 100).toFixed(3)}%; height:${(c.h * 100).toFixed(3)}%; border:2px solid #38bdf8; cursor:move; pointer-events:auto; box-shadow:0 0 0 1px rgba(0,0,0,0.6);"></div>` +
        `<div data-handle="nw" style="${handleCss} cursor:nwse-resize; left:${(c.x * disp.width - 6).toFixed(1)}px; top:${(c.y * disp.height - 6).toFixed(1)}px;"></div>` +
        `<div data-handle="ne" style="${handleCss} cursor:nesw-resize; left:${((c.x + c.w) * disp.width - 6).toFixed(1)}px; top:${(c.y * disp.height - 6).toFixed(1)}px;"></div>` +
        `<div data-handle="sw" style="${handleCss} cursor:nesw-resize; left:${(c.x * disp.width - 6).toFixed(1)}px; top:${((c.y + c.h) * disp.height - 6).toFixed(1)}px;"></div>` +
        `<div data-handle="se" style="${handleCss} cursor:nwse-resize; left:${((c.x + c.w) * disp.width - 6).toFixed(1)}px; top:${((c.y + c.h) * disp.height - 6).toFixed(1)}px;"></div>`;
      document.body.appendChild(wrap);
      cropOverlayEl = wrap;

      wrap.addEventListener('wheel', (e) => {
        e.preventDefault();
        const factor = e.deltaY < 0 ? 0.92 : 1.08;
        const cx = c.x + c.w / 2, cy = c.y + c.h / 2;
        c.w = Math.max(0.1, Math.min(1, c.w * factor));
        c.h = Math.max(0.1, Math.min(1, c.h * factor));
        c.x = Math.max(0, Math.min(1 - c.w, cx - c.w / 2));
        c.y = Math.max(0, Math.min(1 - c.h, cy - c.h / 2));
        renderCropOverlay();
      }, { passive: false });

      const rectEl = wrap.querySelector('#cropSelRect');
      rectEl.addEventListener('mousedown', (e) => {
        e.preventDefault();
        e.stopPropagation();
        pushTimelineHistory('Di chuyển vùng cắt gọt');
        const startX = e.clientX, startY = e.clientY;
        const c0 = { x: c.x, y: c.y };
        const onMove = (ev) => {
          c.x = Math.max(0, Math.min(1 - c.w, c0.x + (ev.clientX - startX) / disp.width));
          c.y = Math.max(0, Math.min(1 - c.h, c0.y + (ev.clientY - startY) / disp.height));
          renderCropOverlay();
        };
        const onUp = () => {
          window.removeEventListener('mousemove', onMove);
          window.removeEventListener('mouseup', onUp);
          renderVideoClipsTrack();
          updateClipPropsPanel();
        };
        window.addEventListener('mousemove', onMove);
        window.addEventListener('mouseup', onUp);
      });

      wrap.querySelectorAll('[data-handle]').forEach(hEl => {
        hEl.addEventListener('mousedown', (e) => {
          e.preventDefault();
          e.stopPropagation();
          pushTimelineHistory('Đổi kích thước vùng cắt gọt');
          const hName = hEl.dataset.handle;
          const startX = e.clientX, startY = e.clientY;
          const c0 = { x: c.x, y: c.y, w: c.w, h: c.h };
          const onMove = (ev) => {
            const dx = (ev.clientX - startX) / disp.width;
            const dy = (ev.clientY - startY) / disp.height;
            if (hName.includes('e')) c.w = Math.max(0.1, Math.min(1 - c.x, c0.w + dx));
            if (hName.includes('s')) c.h = Math.max(0.1, Math.min(1 - c.y, c0.h + dy));
            if (hName.includes('w')) {
              c.x = Math.max(0, Math.min(c0.x + c0.w - 0.1, c0.x + dx));
              c.w = c0.x + c0.w - c.x;
            }
            if (hName.includes('n')) {
              c.y = Math.max(0, Math.min(c0.y + c0.h - 0.1, c0.y + dy));
              c.h = c0.y + c0.h - c.y;
            }
            renderCropOverlay();
          };
          const onUp = () => {
            window.removeEventListener('mousemove', onMove);
            window.removeEventListener('mouseup', onUp);
            renderVideoClipsTrack();
            updateClipPropsPanel();
          };
          window.addEventListener('mousemove', onMove);
          window.addEventListener('mouseup', onUp);
        });
      });
    }

    function reflowFollowingClipsAfterDurChange(clip, oldDur) {
      if (!clip || !Array.isArray(videoClipsState)) return;
      const idx = videoClipsState.indexOf(clip);
      if (idx === -1) return;
      const newDur = clipDurOf(clip);
      const delta = newDur - oldDur;
      if (Math.abs(delta) < 1e-6) return;
      // Nếu clip rút ngắn hơn ngưỡng transition với đoạn trước, tự kẹp/gỡ transition đoạn trước
      if (idx > 0 && videoClipsState[idx - 1].trans) {
        const prev = videoClipsState[idx - 1];
        const oldPrevTrans = Number(prev.trans.dur) || 0;
        const maxPrevTrans = 0.9 * Math.min(clipDurOf(prev), newDur);
        let shiftPrev = 0;
        if (maxPrevTrans < 0.05) {
          delete prev.trans;
          shiftPrev = oldPrevTrans;
        } else if (oldPrevTrans > maxPrevTrans) {
          const clamped = +maxPrevTrans.toFixed(3);
          prev.trans.dur = clamped;
          shiftPrev = oldPrevTrans - clamped;
        }
        if (Math.abs(shiftPrev) > 1e-6) {
          for (let k = idx; k < videoClipsState.length; k++) {
            videoClipsState[k].at = Math.max(0, (videoClipsState[k].at || 0) + shiftPrev);
          }
        }
      }
      // Nếu clip rút ngắn hơn ngưỡng transition với đoạn kế, tự kẹp/gỡ transition hiện tại
      let transDelta = 0;
      if (clip.trans && idx < videoClipsState.length - 1) {
        const next = videoClipsState[idx + 1];
        const oldTrans = Number(clip.trans.dur) || 0;
        const maxTrans = 0.9 * Math.min(newDur, clipDurOf(next));
        if (maxTrans < 0.05) {
          delete clip.trans;
          transDelta = oldTrans;
        } else if (oldTrans > maxTrans) {
          const clamped = +maxTrans.toFixed(3);
          clip.trans.dur = clamped;
          transDelta = oldTrans - clamped;
        }
      }
      const shift = delta + transDelta;
      if (Math.abs(shift) > 1e-6) {
        for (let k = idx + 1; k < videoClipsState.length; k++) {
          videoClipsState[k].at = Math.max(0, (videoClipsState[k].at || 0) + shift);
        }
      }
    }

    function initClipPropsPanel() {
      const $ = (id) => document.getElementById(id);
      if (!$('cpSpeed') || $('cpSpeed').dataset.cpWired) return;
      $('cpSpeed').dataset.cpWired = '1';

      $('cpSpeed').addEventListener('input', () => {
        const clip = getSelectedClip();
        if (!clip) return;
        ensurePropHistory('speed', 'Đổi tốc độ đoạn');
        const oldDur = clipDurOf(clip);
        clip.speed = parseFloat($('cpSpeed').value) || 1;
        reflowFollowingClipsAfterDurChange(clip, oldDur);
        $('cpSpeedVal').innerText = clip.speed.toFixed(2) + 'x';
        if (mainPlayer && !mainPlayer.paused && mainPlayer.currentTime >= clip.start && mainPlayer.currentTime <= clip.end) {
          mainPlayer.playbackRate = clip.speed; // nghe thử đúng nhịp ngay
        }
        renderVideoClipsTrack();
      });
      $('cpSpeed').addEventListener('change', () => {
        commitPropEdit('speed');
        const clip = getSelectedClip();
        if (clip) showToast(`⚡ Tốc độ Đoạn ${videoClipsState.indexOf(clip) + 1}: ${clipSpeedOf(clip).toFixed(2)}x — timeline & phụ đề tự canh lại (Ctrl+Z hoàn tác)`);
      });

      document.querySelectorAll('#tabClipProps .cp-chip[data-speed]').forEach(btn => {
        btn.addEventListener('click', () => {
          const clip = getSelectedClip();
          if (!clip) return;
          pushTimelineHistory('Đổi tốc độ đoạn (preset)');
          const oldDur = clipDurOf(clip);
          clip.speed = parseFloat(btn.dataset.speed) || 1;
          reflowFollowingClipsAfterDurChange(clip, oldDur);
          renderVideoClipsTrack();
          updateClipPropsPanel();
          showToast(`⚡ Tốc độ Đoạn ${videoClipsState.indexOf(clip) + 1}: ${clip.speed}x`);
        });
      });

      $('cpKeepPitch').addEventListener('change', (e) => {
        const clip = getSelectedClip();
        if (!clip) return;
        pushTimelineHistory(e.target.checked ? 'Bật giữ cao độ' : 'Tắt giữ cao độ');
        clip.keepPitch = e.target.checked;
      });

      $('cpVolume').addEventListener('input', () => {
        const clip = getSelectedClip();
        if (!clip) return;
        ensurePropHistory('volume', 'Đổi âm lượng đoạn');
        clip.volume = parseFloat($('cpVolume').value) / 100;
        if (clip.volume > 0.001 && clip.muted) clip.muted = false;
        $('cpVolumeVal').innerText = Math.round(clip.volume * 100) + '%' + (clip.muted ? ' (tắt tiếng)' : '');
        const muteBtn = $('btnCpMuteToggle');
        if (muteBtn) {
          muteBtn.classList.toggle('on', !!clip.muted);
          muteBtn.innerText = clip.muted ? '🔇 Đang tắt tiếng' : '🔇 Tắt tiếng';
        }
        renderVideoClipsTrack({ light: true });
        previewClipAudio(clip);
      });
      $('cpVolume').addEventListener('change', () => {
        commitPropEdit('volume');
        renderVideoClipsTrack();
      });

      const muteToggleBtn = $('btnCpMuteToggle');
      if (muteToggleBtn) {
        muteToggleBtn.addEventListener('click', () => {
          const clip = getSelectedClip();
          if (!clip) return;
          toggleClipMuteById(clip.id);
        });
      }
      document.querySelectorAll('#tabClipProps .cp-chip[data-vol]').forEach(btn => {
        btn.addEventListener('click', () => {
          const clip = getSelectedClip();
          if (!clip) return;
          const pv = parseFloat(btn.dataset.vol);
          pushTimelineHistory(`Đổi âm lượng đoạn (${Math.round(pv * 100)}%)`);
          clip.volume = isNaN(pv) ? 1 : pv;
          clip.muted = pv <= 0.001;
          renderVideoClipsTrack();
          updateClipPropsPanel();
          previewClipAudio(clip);
          showToast(clip.muted ? '🔇 Đã tắt tiếng đoạn này' : `🔊 Âm lượng đoạn: ${Math.round(clip.volume * 100)}%`);
        });
      });

      $('cpFadeIn').addEventListener('change', (e) => {
        const clip = getSelectedClip();
        if (!clip) return;
        pushTimelineHistory('Đổi fade vào');
        clip.fadeIn = Math.max(0, parseFloat(e.target.value) || 0);
      });
      $('cpFadeOut').addEventListener('change', (e) => {
        const clip = getSelectedClip();
        if (!clip) return;
        pushTimelineHistory('Đổi fade ra');
        clip.fadeOut = Math.max(0, parseFloat(e.target.value) || 0);
      });

      $('cpRotate').addEventListener('change', (e) => {
        const clip = getSelectedClip();
        if (!clip) return;
        pushTimelineHistory('Xoay khung hình');
        clip.rotate = parseInt(e.target.value, 10) || 0;
        applyClipVisualPreview();
      });
      $('cpFlipH').addEventListener('click', () => {
        const clip = getSelectedClip();
        if (!clip) return;
        pushTimelineHistory(clip.flipH ? 'Bỏ lật ngang' : 'Lật ngang');
        clip.flipH = !clip.flipH;
        $('cpFlipH').classList.toggle('on', clip.flipH);
        applyClipVisualPreview();
      });
      $('cpFlipV').addEventListener('click', () => {
        const clip = getSelectedClip();
        if (!clip) return;
        pushTimelineHistory(clip.flipV ? 'Bỏ lật dọc' : 'Lật dọc');
        clip.flipV = !clip.flipV;
        $('cpFlipV').classList.toggle('on', clip.flipV);
        applyClipVisualPreview();
      });

      $('cpReverse').addEventListener('change', (e) => {
        const clip = getSelectedClip();
        if (!clip) return;
        if (e.target.checked && (clip.end - clip.start) > 60) {
          e.target.checked = false;
          showToast('⚠️ Chỉ đảo chiều được đoạn dài tối đa 60s.');
          return;
        }
        pushTimelineHistory(e.target.checked ? 'Bật phát ngược' : 'Tắt phát ngược');
        clip.reverse = e.target.checked;
        if (clip.reverse) {
          showToast('↩️ Đảo chiều được áp dụng khi dựng/xuất; preview nguồn chưa phát ngược.');
        }
      });

      $('cpDetach').addEventListener('change', (e) => {
        const clip = getSelectedClip();
        if (!clip) return;
        pushTimelineHistory(e.target.checked ? 'Tách âm thanh' : 'Ghép lại âm thanh');
        clip.detachAudio = e.target.checked;
      });

      $('cpFreeze').addEventListener('change', (e) => {
        const clip = getSelectedClip();
        if (!clip) return;
        pushTimelineHistory('Đóng băng khung đầu đoạn');
        const oldDur = clipDurOf(clip);
        clip.freeze = Math.max(0, parseFloat(e.target.value) || 0);
        reflowFollowingClipsAfterDurChange(clip, oldDur);
        renderVideoClipsTrack();
        updateClipPropsPanel();
      });

      $('cpCropToggle').addEventListener('click', () => {
        if (cropEditorActive) removeCropOverlay();
        else buildCropOverlay();
      });
      $('cpCropReset').addEventListener('click', () => {
        const clip = getSelectedClip();
        if (!clip || !clip.crop) return;
        pushTimelineHistory('Bỏ cắt gọt khung hình');
        clip.crop = null;
        removeCropOverlay();
        renderVideoClipsTrack();
        updateClipPropsPanel();
        showToast('↺ Đã bỏ cắt gọt khung hình của đoạn này');
      });

      // Preview di chuyển khi đổi kích thước cửa sổ → dựng lại overlay theo đúng vị trí
      window.addEventListener('resize', () => { if (cropEditorActive) renderCropOverlay(); });

      // ===== P4: chuyển cảnh + filter màu =====
      $('cpTransType').addEventListener('change', (e) => {
        const clip = getSelectedClip();
        if (!clip) return;
        const t = e.target.value;
        setClipTransition(clip.id, t === 'none' ? null : t, document.getElementById('cpTransDur').value);
      });
      $('cpTransDur').addEventListener('change', (e) => {
        const clip = getSelectedClip();
        if (!clip || !clip.trans) return;
        setClipTransition(clip.id, clip.trans.type, e.target.value);
      });

      const fxApply = (key, val) => {
        const clip = getSelectedClip();
        if (!clip) return;
        ensurePropHistory('fx' + key, 'Đổi hiệu ứng màu');
        clip.fx = { brightness: 0, contrast: 1, saturation: 1, temperature: 0, blur: 0, vignette: false, ...(clip.fx || {}) };
        clip.fx[key] = val;
        if (Math.abs(clip.fx.brightness) < 1e-3 && Math.abs(clip.fx.contrast - 1) < 1e-3
            && Math.abs(clip.fx.saturation - 1) < 1e-3 && Math.abs(clip.fx.temperature) < 1e-3
            && (clip.fx.blur || 0) < 0.5 && !clip.fx.vignette) {
          delete clip.fx; // về trung tính thì gỡ hẳn cho payload gọn
        }
        applyClipVisualPreview();
      };
      $('cpFxBrightness').addEventListener('input', (e) => {
        const v = (parseFloat(e.target.value) || 0) / 100;
        fxApply('brightness', v);
        document.getElementById('cpFxBrightnessVal').innerText = e.target.value + '%';
      });
      $('cpFxBrightness').addEventListener('change', () => commitPropEdit('fxbrightness'));
      $('cpFxContrast').addEventListener('input', (e) => {
        const parsed = parseFloat(e.target.value);
        const v = Number.isFinite(parsed) ? parsed / 100 : 1;
        fxApply('contrast', v);
        document.getElementById('cpFxContrastVal').innerText = e.target.value + '%';
      });
      $('cpFxContrast').addEventListener('change', () => commitPropEdit('fxcontrast'));
      $('cpFxSaturation').addEventListener('input', (e) => {
        const parsed = parseFloat(e.target.value);
        const v = Number.isFinite(parsed) ? parsed / 100 : 1;
        fxApply('saturation', v);
        document.getElementById('cpFxSaturationVal').innerText = e.target.value + '%';
      });
      $('cpFxSaturation').addEventListener('change', () => commitPropEdit('fxsaturation'));
      $('cpFxTemperature').addEventListener('input', (e) => {
        const v = (parseFloat(e.target.value) || 0) / 100;
        fxApply('temperature', v);
        document.getElementById('cpFxTemperatureVal').innerText = e.target.value + '%';
      });
      $('cpFxTemperature').addEventListener('change', () => commitPropEdit('fxtemperature'));
      $('cpFxBlur').addEventListener('input', (e) => {
        const v = parseFloat(e.target.value) || 0;
        fxApply('blur', v);
        document.getElementById('cpFxBlurVal').innerText = e.target.value;
      });
      $('cpFxBlur').addEventListener('change', () => commitPropEdit('fxblur'));
      $('cpFxVignette').addEventListener('change', (e) => {
        fxApply('vignette', e.target.checked);
      });
      $('cpFxReset').addEventListener('click', () => {
        const clip = getSelectedClip();
        if (!clip || !clip.fx) return;
        pushTimelineHistory('Đặt lại hiệu ứng màu');
        delete clip.fx;
        renderVideoClipsTrack();
        updateClipPropsPanel();
        applyClipVisualPreview();
        showToast('↺ Đã đặt lại hiệu ứng màu của đoạn này');
      });

      // Bộ lọc âm FFmpeg (Khử ồn / Lọc gió / Làm rõ giọng / -16 LUFS)
      if ($('afDenoise')) $('afDenoise').addEventListener('change', (e) => setTimelineAudioFilter('denoise', e.target.value));
      if ($('afHighpass')) $('afHighpass').addEventListener('change', (e) => setTimelineAudioFilter('highpass', e.target.checked));
      if ($('afVoiceEnhance')) $('afVoiceEnhance').addEventListener('change', (e) => setTimelineAudioFilter('voice_enhance', e.target.checked));
      if ($('afLoudnorm')) $('afLoudnorm').addEventListener('change', (e) => setTimelineAudioFilter('loudnorm', e.target.checked));
      if ($('btnAfReset')) $('btnAfReset').addEventListener('click', () => resetTimelineAudioFilters());
      updateAudioFiltersUI();
    }

    // ========================================================
    // P3: TRACK CHỮ & LOGO (text/overlay clips) + PREVIEW + PANEL
    // ========================================================
    let selectedTextClipId = null;

    function getTextTrack() { return timelineProject.tracks.find(t => t.type === 'text') || null; }
    function getOverlayTrack() { return timelineProject.tracks.find(t => t.type === 'overlay') || null; }
    function getMusicTrack() { return timelineProject.tracks.find(t => t.type === 'audio') || null; }
    function getAllTextClips() { return [...(getTextTrack()?.clips || []), ...(getOverlayTrack()?.clips || []), ...(getMusicTrack()?.clips || [])]; }
    function getSelectedTextClip() { return getAllTextClips().find(c => c.id === selectedTextClipId) || null; }

    const TEXT_PRESETS = {
      vang: { fontSize: 64, color: '#FFEB3B', outlineColor: '#000000', outlineWidth: 3, bgOpacity: 0, bold: true },
      trang: { fontSize: 56, color: '#FFFFFF', outlineColor: '#000000', outlineWidth: 2, bgOpacity: 0.75, bold: false },
      den: { fontSize: 56, color: '#0B1220', outlineColor: '#FFFFFF', outlineWidth: 3, bgOpacity: 0, bold: true },
      neon: { fontSize: 64, color: '#00E5CC', outlineColor: '#00E5CC', outlineWidth: 4, bgOpacity: 0, bold: true }
    };

    function newTextClip(atTl) {
      return {
        id: 'txt_' + Date.now() + '_' + Math.random().toString(36).substr(2, 4),
        text: 'Chữ mới',
        at: Math.max(0, atTl || 0),
        dur: 3,
        pos: { x: 0.5, y: 0.8 },
        boxWidthPct: 0.88,
        boxWidthLocked: false,
        style: { ...TEXT_PRESETS.vang },
        animIn: 'fade',
        animOut: 'none'
      };
    }

    function addTextClipAtPlayhead() {
      const track = getTextTrack();
      if (!track) return;
      pushTimelineHistory('Thêm chữ');
      const clip = newTextClip(getEditedTimelineTime());
      track.clips.push(clip);
      selectTextClip(clip.id);
      renderTextOverlayTrack();
      renderTextOverlayPreview();
      showToast('📝 Đã thêm chữ — kéo trực tiếp trên video để đặt vị trí, sửa trong panel Chữ & Logo');
    }

    function addOverlayClipFromFile(file) {
      const track = getOverlayTrack();
      if (!track || !file) return;
      if (file.size > 3 * 1024 * 1024) {
        showToast('⚠️ Ảnh quá lớn (>3MB). Hãy dùng logo/ảnh nhỏ hơn!');
        return;
      }
      const reader = new FileReader();
      reader.onload = () => {
        pushTimelineHistory('Thêm logo/ảnh overlay');
        const clip = {
          id: 'ovl_' + Date.now() + '_' + Math.random().toString(36).substr(2, 4),
          src: String(reader.result || ''),
          name: file.name,
          at: Math.max(0, getEditedTimelineTime()),
          dur: 3,
          pos: { x: 0.8, y: 0.88 },
          scale: 1,
          opacity: 1
        };
        track.clips.push(clip);
        selectTextClip(clip.id);
        renderTextOverlayTrack();
        renderTextOverlayPreview();
        showToast('🖼️ Đã thêm ảnh overlay — kéo trực tiếp trên video để đặt vị trí');
      };
      reader.readAsDataURL(file);
    }

    function deleteTextClipById(clipId) {
      const clip = getAllTextClips().find(c => c.id === clipId);
      if (!clip) return false;
      if (String(clip.id || '').startsWith('mus_')) {
        deleteMusicClipById(clipId);
        return true;
      }
      if (isTitleFrameClip(clip) && window.StudioTitleFrames && typeof window.StudioTitleFrames.remove === 'function') {
        window.StudioTitleFrames.remove(clipId);
        return true;
      }
      pushTimelineHistory('Xóa chữ/logo');
      const t = getTextTrack();
      const o = getOverlayTrack();
      if (t) t.clips = t.clips.filter(c => c.id !== clipId);
      if (o) o.clips = o.clips.filter(c => c.id !== clipId);
      if (selectedTextClipId === clipId) selectedTextClipId = null;
      renderTextOverlayTrack();
      renderTextOverlayPreview();
      updateTextPropsPanel();
      return true;
    }

    function selectTextClip(clipId) {
      const changed = (selectedTextClipId !== clipId);
      selectedTextClipId = clipId;
      clearMultiSelect();
      document.querySelectorAll('#textOverlayTrack .timeline-clip-card').forEach(c => {
        c.classList.toggle('active-clip', c.dataset.textClipId === clipId);
      });
      document.querySelectorAll('#musicTrack .timeline-clip-card').forEach(c => {
        c.classList.toggle('active-clip', c.dataset.musicClipId === clipId);
      });
      updateTextPropsPanel();
      openTextPropsTab();
      if (changed) renderTextOverlayPreview();
    }

    function isTitleFrameClip(clip) { return !!clip && (clip.kind === 'title' || !!clip.titleFrame); }

    let _openingTitleFrameProps = false;
    function openTextPropsTab() {
      const clip = getSelectedTextClip();
      if (isTitleFrameClip(clip) && window.StudioTitleFrames && typeof window.StudioTitleFrames.open === 'function') {
        if (!_openingTitleFrameProps) {
          _openingTitleFrameProps = true;
          try { window.StudioTitleFrames.open(clip.id); } finally { _openingTitleFrameProps = false; }
        }
        return;
      }
      const inContextOverlay = Boolean(document.body && document.body.classList && document.body.classList.contains('studio-context-open'));
      if (!inContextOverlay && document.getElementById('tabTextProps')?.style.display !== 'none') return;
      if (typeof switchTab === 'function') {
        switchTab('text-props');
        return;
      }
      const btn = document.querySelector('.panel-tab[data-tab="text-props"]')
        || [...document.querySelectorAll('.panel-tab')].find(b => b.textContent.includes('Lớp phủ') || b.textContent.includes('Chữ'));
      if (btn) btn.click();
    }

    function renderTextOverlayTrack() {
      const container = document.getElementById('textOverlayTrack');
      if (!container) return;
      container.innerHTML = '';
      const all = getAllTextClips().filter(c => c && !String(c.id || '').startsWith('mus_'));
      const badge = document.getElementById('badgeTextClipsCount');
      if (badge) badge.innerText = `${all.length} clip`;

      all.forEach((clip) => {
        const isText = String(clip.id).startsWith('txt_');
        const dur = Math.max(0.1, clip.dur || 3);
        const widthPx = Math.max(3, Math.round(dur * timelinePxPerSec) - 2);
        const leftPx = Math.round((clip.at || 0) * timelinePxPerSec) + 1;
        const card = document.createElement('div');
        card.className = 'timeline-clip-card ' + (isText ? 'text-clip-card' : 'overlay-clip-card') + (clip.id === selectedTextClipId ? ' active-clip' : '');
        card.style.left = leftPx + 'px';
        card.style.width = widthPx + 'px';
        card.dataset.textClipId = clip.id;
        const label = isText
          ? `📝 ${((clip.text || '').slice(0, 22) || '(trống)')}`
          : `🖼️ ${(clip.name || 'ảnh')}`;
        const safeClipId = _escTlHtml(clip.id);
        card.innerHTML = `
          <div class="clip-trim-handle handle-left" data-thandle="left" data-text-clip-id="${safeClipId}" title="Kéo đổi thời lượng"></div>
          <div class="clip-card-inner"><span class="clip-num-badge">${isText ? '📝' : '🖼️'}</span><span class="clip-dur-text" style="overflow:hidden;">${_escTlHtml(label)} (${dur.toFixed(1)}s)</span></div>
          <button type="button" class="btn-clip-mini" data-tl-del-text="1" style="color:#f87171;" title="Xóa">🗑️</button>
          <div class="clip-trim-handle handle-right" data-thandle="right" data-text-clip-id="${safeClipId}" title="Kéo đổi thời lượng"></div>
        `;
        const delTextBtn = card.querySelector('[data-tl-del-text]');
        if (delTextBtn) {
          delTextBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            deleteTextClipById(clip.id);
          });
        }

        card.addEventListener('mousedown', (e) => {
          if (e.target.closest('.clip-trim-handle') || e.target.closest('.btn-clip-mini')) return;
          e.stopPropagation();
          e.preventDefault();
          selectTextClip(clip.id);
          pushTimelineHistory('Di chuyển chữ/logo trên timeline');
          const startX = e.clientX;
          const at0 = clip.at || 0;
          const onMove = (ev) => {
            clip.at = Math.max(0, snapTimelineTime(at0 + (ev.clientX - startX) / timelinePxPerSec, null));
            renderTextOverlayTrack();
            renderTextOverlayPreview();
          };
          const onUp = () => {
            window.removeEventListener('mousemove', onMove);
            window.removeEventListener('mouseup', onUp);
            hideSnapGuide();
            updateTextPropsPanel();
          };
          window.addEventListener('mousemove', onMove);
          window.addEventListener('mouseup', onUp);
        });

        card.addEventListener('click', (e) => {
          if (e.target.closest('.clip-trim-handle') || e.target.closest('.btn-clip-mini')) return;
          e.stopPropagation();
          selectTextClip(clip.id);
        });

        container.appendChild(card);
      });

      container.querySelectorAll('[data-thandle]').forEach(h => {
        h.addEventListener('mousedown', (e) => {
          e.stopPropagation();
          e.preventDefault();
          const clip = getAllTextClips().find(c => c.id === h.dataset.textClipId);
          if (!clip) return;
          selectTextClip(clip.id);
          pushTimelineHistory('Đổi thời lượng chữ/logo');
          const startX = e.clientX;
          const dur0 = Math.max(0.1, clip.dur || 3);
          const at0 = clip.at || 0;
          const isLeft = h.dataset.thandle === 'left';
          const onMove = (ev) => {
            const d = (ev.clientX - startX) / timelinePxPerSec;
            if (isLeft) {
              const newAt = Math.max(0, at0 + d);
              clip.dur = Math.max(0.3, dur0 - (newAt - at0));
              clip.at = newAt;
            } else {
              clip.dur = Math.max(0.3, dur0 + d);
            }
            renderTextOverlayTrack();
            renderTextOverlayPreview();
          };
          const onUp = () => {
            window.removeEventListener('mousemove', onMove);
            window.removeEventListener('mouseup', onUp);
            updateTextPropsPanel();
          };
          window.addEventListener('mousemove', onMove);
          window.addEventListener('mouseup', onUp);
        });
      });
    }

    function renderTextOverlayPreview() {
      // P8-opt: gộp theo khung hình — timeupdate + kéo thả cùng lúc chỉ render 1 lần/frame
      scheduleRaf(_renderTextOverlayPreviewNow);
    }

    function titleFrameClamp(value, min, max, fallback) {
      const number = Number(value ?? fallback);
      return Math.max(min, Math.min(max, Number.isFinite(number) ? number : fallback));
    }

    // Shared with export: video-normalized frame and type size at 1920px high.
    function titleFramePreviewLayout(clip, disp) {
      const widthPct = titleFrameClamp(clip.boxWidthPct, 0.2, 1, 0.9);
      const heightPct = titleFrameClamp(clip.titleFrame?.heightPct, 0.04, 0.6, 0.14);
      const width = Math.max(1, Math.round(disp.width * widthPct));
      const height = Math.max(1, Math.round(disp.height * heightPct));
      const left = Math.round(Math.max(0, Math.min(disp.width - width, titleFrameClamp(clip.pos?.x, 0, 1, 0.5) * disp.width - width / 2)));
      const top = Math.round(Math.max(0, Math.min(disp.height - height, titleFrameClamp(clip.pos?.y, 0, 1, 0.5) * disp.height - height / 2)));
      const paddingX = Math.max(2, width * 0.04), paddingY = Math.max(2, height * 0.08);
      const innerWidth = Math.max(0.01, width - paddingX * 2), innerHeight = Math.max(0.01, height - paddingY * 2);
      const st = clip.style || {};
      const canvas = document.createElement('canvas');
      const context = typeof canvas.getContext === 'function' ? canvas.getContext('2d') : null;
      const wrapAt = (fontSize) => {
        if (context) context.font = (st.bold === false ? '400 ' : '700 ') + fontSize + 'px Arial';
        const measure = text => context ? context.measureText(text).width : Array.from(text).length * fontSize * 0.6;
        const lines = [];
        String(clip.text || '').replace(/\r\n?/g, '\n').split('\n').forEach(paragraph => {
          const words = paragraph.trim().split(/\s+/).filter(Boolean);
          let line = '';
          words.forEach(word => {
            if (line && measure(line + ' ' + word) > innerWidth) { lines.push(line); line = ''; }
            if (measure(word) > innerWidth) {
              for (const char of word) {
                if (line && measure(line + char) > innerWidth) { lines.push(line); line = ''; }
                line += char;
              }
            } else line += (line ? ' ' : '') + word;
          });
          lines.push(line);
        });
        return { lines, fits: lines.length * fontSize * 1.2 <= innerHeight && lines.every(line => measure(line) <= innerWidth) };
      };
      let fontSize = titleFrameClamp(st.fontSize, 0.1, 1000, 64) * disp.height / 1920;
      let wrapped = wrapAt(fontSize);
      if (!wrapped.fits) {
        let low = 0, high = fontSize;
        for (let i = 0; i < 20; i++) {
          const mid = (low + high) / 2;
          if (wrapAt(mid).fits) low = mid; else high = mid;
        }
        fontSize = low;
        wrapped = wrapAt(fontSize);
      }
      return { widthPct, heightPct, width, height, x: (left + width / 2) / disp.width, y: (top + height / 2) / disp.height, paddingX, paddingY, fontSize, lines: wrapped.lines };
    }

    function createTitleFramePreview(clip, disp, isSelected, layout) {
      const st = clip.style || {};
      const el = document.createElement('div');
      el.className = 'top-text-box top-title-frame' + (isSelected ? ' active' : '');
      Object.assign(el.style, {
        width: layout.width + 'px', height: layout.height + 'px', maxWidth: 'none',
        border: '0', borderRadius: '0', boxShadow: 'none',
        outline: isSelected ? '1.5px dashed #38bdf8' : 'none',
        background: String(clip.titleFrame?.background || '#000000').toUpperCase() === '#FFFFFF' ? '#FFFFFF' : '#000000'
      });
      const inner = document.createElement('div');
      inner.className = 'top-text-box-inner';
      inner.innerText = layout.lines.join('\n');
      Object.assign(inner.style, {
        height: '100%', padding: layout.paddingY + 'px ' + layout.paddingX + 'px',
        display: 'flex', justifyContent: 'center', alignItems: 'center',
        overflow: 'hidden', whiteSpace: 'pre', wordBreak: 'normal',
        fontFamily: 'Arial, sans-serif', fontSize: layout.fontSize + 'px',
        fontWeight: st.bold === false ? '400' : '700', lineHeight: '1.2',
        color: st.color || '#FFFFFF', background: 'transparent', borderRadius: '0',
        webkitTextStroke: Math.max(0, Number(st.outlineWidth ?? 0)) * disp.height / 1920 + 'px ' + (st.outlineColor || '#000000'),
        textShadow: 'none'
      });
      el.appendChild(inner);
      if (isSelected) {
        ['w', 'e', 'nw', 'ne', 'sw', 'se'].forEach(kind => {
          const h = document.createElement('div');
          h.className = 'top-text-handle handle-' + kind;
          h.dataset.tresize = kind;
          h.title = 'Kéo để đổi kích thước khung tiêu đề';
          h.addEventListener('mousedown', e => {
            e.preventDefault(); e.stopPropagation();
            pushTimelineHistory('Đổi kích thước khung tiêu đề');
            const startX = e.clientX, startY = e.clientY;
            const onMove = ev => {
              const dx = (ev.clientX - startX) / disp.width * 2;
              const dy = (ev.clientY - startY) / disp.height * 2;
              clip.boxWidthPct = +titleFrameClamp(layout.widthPct + (kind.includes('w') ? -dx : dx), 0.2, 1, 0.9).toFixed(3);
              clip.boxWidthLocked = true;
              if (kind.length === 2) clip.titleFrame = { ...(clip.titleFrame || {}), heightPct: +titleFrameClamp(layout.heightPct + (kind.includes('n') ? -dy : dy), 0.04, 0.6, 0.14).toFixed(3) };
              renderTextOverlayPreview(); updateTextPropsPanel();
            };
            const onUp = () => { window.removeEventListener('mousemove', onMove); window.removeEventListener('mouseup', onUp); };
            window.addEventListener('mousemove', onMove); window.addEventListener('mouseup', onUp);
          });
          el.appendChild(h);
        });
      }
      return el;
    }

    function _renderTextOverlayPreviewNow() {
      const layer = document.getElementById('textOverlayPreviewLayer');
      if (!layer) return;
      layer.innerHTML = '';
      const disp = getVideoDisplayRect();
      if (!disp) return;
      const layerRect = layer.getBoundingClientRect();
      const tlT = getEditedTimelineTime();
      const scaleF = disp.width / 1080; // fontSize trong style đặt theo canvas 1080px
      // Audio belongs on the music track, never an image overlay.
      [...(getTextTrack()?.clips || []), ...(getOverlayTrack()?.clips || [])].forEach(clip => {
        const at = clip.at || 0;
        const dur = Math.max(0.1, clip.dur || 3);
        if (tlT < at - 0.01 || tlT > at + dur + 0.01) return; // chỉ hiện khi playhead đang trong clip
        const isText = String(clip.id).startsWith('txt_');
        const isTitle = isTitleFrameClip(clip);
        const titleLayout = isTitle ? titleFramePreviewLayout(clip, disp) : null;
        let el = null;
        if (isTitle) {
          el = createTitleFramePreview(clip, disp, clip.id === selectedTextClipId, titleLayout);
        } else if (isText) {
          const st = clip.style || {};
          const isSelected = (clip.id === selectedTextClipId);
          const widthPct = Math.max(0.25, Math.min(0.95, Number(clip.boxWidthPct || 0.88)));
          const boxMaxPx = Math.round(disp.width * widthPct);
          el = document.createElement('div');
          el.className = 'top-text-box' + (isSelected ? ' active' : '');
          if (clip.boxWidthLocked) {
            el.style.width = boxMaxPx + 'px';
            el.style.maxWidth = Math.round(disp.width * 0.96) + 'px';
          } else {
            el.style.width = 'max-content';
            el.style.maxWidth = boxMaxPx + 'px';
          }

          const inner = document.createElement('div');
          inner.className = 'top-text-box-inner';
          inner.innerText = clip.text || '';
          inner.style.fontSize = Math.max(8, (st.fontSize || 64) * scaleF) + 'px';
          inner.style.color = st.color || '#FFFFFF';
          inner.style.fontWeight = st.bold ? '800' : '600';
          const ow = st.outlineWidth === undefined ? 3 : st.outlineWidth;
          inner.style.webkitTextStroke = `${Math.max(0.4, ow * scaleF * 0.6)}px ${st.outlineColor || '#000000'}`;
          inner.style.textShadow = `0 0 ${2 * scaleF}px ${st.outlineColor || '#000000'}`;
          if ((st.bgOpacity || 0) > 0.01) {
            inner.style.background = `rgba(0,0,0,${st.bgOpacity})`;
            inner.style.padding = `${4 * scaleF}px ${10 * scaleF}px`;
            inner.style.borderRadius = `${4 * scaleF}px`;
          }
          el.appendChild(inner);

          if (isSelected) {
            ['w', 'e', 'nw', 'ne', 'sw', 'se'].forEach(kind => {
              const h = document.createElement('div');
              h.className = `top-text-handle handle-${kind}`;
              h.dataset.tresize = kind;
              h.title = (kind === 'w' || kind === 'e') ? 'Kéo để dãn rộng / thu hẹp khung chữ' : 'Kéo góc để phóng to / thu nhỏ cỡ chữ';
              h.addEventListener('mousedown', (e) => {
                e.preventDefault();
                e.stopPropagation();
                pushTimelineHistory(kind === 'w' || kind === 'e' ? 'Đổi độ rộng khung chữ' : 'Đổi cỡ chữ');
                const startX = e.clientX;
                const startY = e.clientY;
                const rect = el.getBoundingClientRect();
                const startWidthPct = rect.width > 0 && disp.width > 0
                  ? Math.max(0.25, Math.min(0.95, rect.width / disp.width))
                  : widthPct;
                const startFontSize = st.fontSize || 64;
                const onMove = (ev) => {
                  const dx = ev.clientX - startX;
                  const dy = ev.clientY - startY;
                  if (kind === 'e' || kind === 'w') {
                    const deltaPx = (kind === 'e' ? dx : -dx) * 2;
                    const nextPct = Math.max(0.25, Math.min(0.95, startWidthPct + deltaPx / Math.max(120, disp.width)));
                    clip.boxWidthPct = +nextPct.toFixed(3);
                    clip.boxWidthLocked = true;
                  } else {
                    let delta = (kind === 'se' || kind === 'sw') ? (dx + dy) / 3 : (-dx - dy) / 3;
                    if (kind === 'sw') delta = (-dx + dy) / 3;
                    if (kind === 'ne') delta = (dx - dy) / 3;
                    const nextFs = Math.max(24, Math.min(160, Math.round(startFontSize + delta)));
                    clip.style = { ...(clip.style || {}), fontSize: nextFs };
                  }
                  renderTextOverlayPreview();
                  updateTextPropsPanel();
                };
                const onUp = () => {
                  window.removeEventListener('mousemove', onMove);
                  window.removeEventListener('mouseup', onUp);
                };
                window.addEventListener('mousemove', onMove);
                window.addEventListener('mouseup', onUp);
              });
              el.appendChild(h);
            });
          }
        } else {
          el = document.createElement('img');
          el.className = 'top-overlay-img';
          el.src = clip.src || '';
          el.style.opacity = (clip.opacity === undefined ? 1 : clip.opacity);
          el.onload = () => {
            el.style.width = Math.max(4, el.naturalWidth * (clip.scale || 1) * scaleF) + 'px';
            el.style.left = (disp.left - layerRect.left + (clip.pos?.x ?? 0.5) * disp.width) + 'px';
          };
        }
        if (!el) return;
        const previewPos = titleLayout || { x: clip.pos?.x ?? 0.5, y: clip.pos?.y ?? 0.8 };
        el.style.left = (disp.left - layerRect.left + previewPos.x * disp.width) + 'px';
        el.style.top = (disp.top - layerRect.top + previewPos.y * disp.height) + 'px';
        el.addEventListener('mousedown', (e) => {
          e.preventDefault();
          e.stopPropagation();
          selectTextClip(clip.id);
          pushTimelineHistory('Kéo vị trí chữ/logo trên video');
          const startX = e.clientX, startY = e.clientY;
          const p0 = { x: clip.pos?.x ?? 0.5, y: clip.pos?.y ?? 0.8 };
          const onMove = (ev) => {
            const nextLayout = isTitleFrameClip(clip) ? titleFramePreviewLayout(clip, disp) : null;
            const halfW = nextLayout ? nextLayout.width / (2 * disp.width) : 0;
            const halfH = nextLayout ? nextLayout.height / (2 * disp.height) : 0;
            clip.pos = {
              x: Math.max(halfW, Math.min(1 - halfW, p0.x + (ev.clientX - startX) / disp.width)),
              y: Math.max(halfH, Math.min(1 - halfH, p0.y + (ev.clientY - startY) / disp.height))
            };
            renderTextOverlayPreview();
            updateTextPropsPanel();
          };
          const onUp = () => {
            window.removeEventListener('mousemove', onMove);
            window.removeEventListener('mouseup', onUp);
          };
          window.addEventListener('mousemove', onMove);
          window.addEventListener('mouseup', onUp);
        });
        layer.appendChild(el);
      });
    }

    const _tpEditPushed = {};
    function ensureTextPropHistory(key, label) {
      if (!_tpEditPushed[key]) { pushTimelineHistory(label); _tpEditPushed[key] = true; }
    }
    function commitTextPropEdit(key) { _tpEditPushed[key] = false; }

    // ========================================================
    // P5: TRACK NHẠC & SFX (multi-layer audio) + WAVEFORM
    // ========================================================
    function addMusicClipFromFile(file) {
      const track = getMusicTrack();
      if (!track || !file) return;
      if (file.size > 8 * 1024 * 1024) {
        showToast('⚠️ File nhạc quá lớn (>8MB). Hãy dùng bản nén/ngắn hơn!');
        return;
      }
      const reader = new FileReader();
      reader.onload = () => {
        const src = String(reader.result || '');
        // Đọc thời lượng file nhạc qua Audio element (fallback 10s nếu đọc không được)
        const probe = new Audio();
        let settled = false;
        const create = (dur) => {
          if (settled) return;
          settled = true;
          pushTimelineHistory('Thêm nhạc/SFX');
          const clipDur = Math.max(0.3, Math.min(dur, 600));
          const clip = {
            id: 'mus_' + Date.now() + '_' + Math.random().toString(36).substr(2, 4),
            src: src,
            name: file.name,
            at: Math.max(0, getEditedTimelineTime()),
            dur: clipDur,
            srcStart: 0,
            srcDuration: clipDur,
            volume: 1,
            fadeIn: 0,
            fadeOut: 0,
            duck: false,
            muted: false
          };
          track.clips.push(clip);
          selectTextClip(clip.id);
          renderMusicTrack();
          showToast(`🎵 Đã thêm nhạc "${file.name}" (${clip.dur.toFixed(1)}s) — kéo trên timeline để đặt vị trí`);
        };
        probe.addEventListener('loadedmetadata', () => create(isFinite(probe.duration) && probe.duration > 0 ? probe.duration : 10));
        probe.addEventListener('error', () => create(10));
        setTimeout(() => create(10), 2500);
        probe.src = src;
      };
      reader.readAsDataURL(file);
    }

    function deleteMusicClipById(clipId) {
      const track = getMusicTrack();
      if (!track || !track.clips.some(c => c.id === clipId)) return;
      pushTimelineHistory('Xóa nhạc/SFX');
      track.clips = track.clips.filter(c => c.id !== clipId);
      if (selectedTextClipId === clipId) selectedTextClipId = null;
      if (_musicPreviewPlayers.has(clipId)) {
        try { _musicPreviewPlayers.get(clipId).pause(); } catch (e) {}
        _musicPreviewPlayers.delete(clipId);
      }
      renderMusicTrack();
      updateTextPropsPanel();
    }

    const _musicPreviewPlayers = new Map();

    function pauseMusicTrackPreview() {
      _musicPreviewPlayers.forEach(a => {
        try { a.pause(); } catch (e) {}
      });
    }

    function syncMusicTrackPreview(forceSeek = false) {
      const clips = getMusicTrack()?.clips || [];
      const validIds = new Set(clips.map(c => c.id));
      for (const [cid, aud] of _musicPreviewPlayers.entries()) {
        if (!validIds.has(cid)) {
          try { aud.pause(); } catch (e) {}
          _musicPreviewPlayers.delete(cid);
        }
      }
      if (!mainPlayer || !clips.length) {
        pauseMusicTrackPreview();
        return;
      }
      const tlT = (typeof getEditedTimelineTime === 'function') ? getEditedTimelineTime() : (mainPlayer.currentTime || 0);
      const isPlaying = !mainPlayer.paused;
      const masterVol = (typeof masterVolume === 'number' && Number.isFinite(masterVolume)) ? Math.max(0, Math.min(1, masterVolume)) : 1;
      clips.forEach((clip) => {
        const startAt = Math.max(0, clip.at || 0);
        const endAt = startAt + Math.max(0.1, clip.dur || 3);
        const srcStart = Math.max(0, Number(clip.srcStart ?? clip.offset ?? 0) || 0);
        const rawVol = clip.muted ? 0 : Math.max(0, Math.min(1, (typeof clip.volume === 'number') ? clip.volume : 1));
        const vol = Math.max(0, Math.min(1, rawVol * masterVol));
        const inRange = !clip.muted && rawVol > 0.001 && tlT >= startAt - 0.04 && tlT < endAt - 0.02;
        const targetLocal = srcStart + Math.max(0, tlT - startAt);
        let aud = _musicPreviewPlayers.get(clip.id);
        if (!inRange || !isPlaying) {
          if (aud) {
            try { aud.pause(); } catch (e) {}
            if (forceSeek && inRange && Math.abs((aud.currentTime || 0) - targetLocal) > 0.15) {
              try { aud.currentTime = targetLocal; } catch (e) {}
            }
          }
          return;
        }
        if (!aud) {
          aud = new Audio();
          _musicPreviewPlayers.set(clip.id, aud);
        }
        if (aud.src !== clip.src && !(aud.src && clip.src && aud.src.endsWith(clip.src))) {
          aud.src = clip.src;
        }
        aud.volume = vol;
        // Nhạc/SFX nằm theo trục thời gian timeline thực, luôn phát 1.0x kể cả khi video clip đang tua 2x.
        aud.playbackRate = 1.0;
        if (forceSeek || Math.abs((aud.currentTime || 0) - targetLocal) > 0.18) {
          try { aud.currentTime = targetLocal; } catch (e) {}
        }
        if (aud.paused) aud.play().catch(() => {});
      });
    }

    function splitMusicClipAtCurrent(clipId = null) {
      const track = getMusicTrack();
      if (!track || !Array.isArray(track.clips) || !track.clips.length) return false;
      const tlT = (typeof getEditedTimelineTime === 'function') ? getEditedTimelineTime() : (mainPlayer ? (mainPlayer.currentTime || 0) : 0);
      const targetId = clipId || selectedTextClipId;
      let idx = track.clips.findIndex(c => c.id === targetId && tlT > (c.at || 0) + 0.12 && tlT < (c.at || 0) + Math.max(0.1, c.dur || 3) - 0.12);
      if (idx === -1 && !clipId) {
        idx = track.clips.findIndex(c => tlT > (c.at || 0) + 0.12 && tlT < (c.at || 0) + Math.max(0.1, c.dur || 3) - 0.12);
      }
      if (idx === -1) {
        showToast('⚠️ Hãy đặt playhead BÊN TRONG đoạn nhạc/SFX (cách mép ≥ 0.12s) để cắt tách!');
        return false;
      }
      pushTimelineHistory('Cắt tách nhạc/SFX');
      const orig = track.clips[idx];
      const origAt = Math.max(0, Number(orig.at) || 0);
      const origDur = Math.max(0.1, Number(orig.dur) || 3);
      const origSrcStart = Math.max(0, Number(orig.srcStart ?? orig.offset ?? 0) || 0);
      const leftDur = +(tlT - origAt).toFixed(3);
      const rightDur = +(origAt + origDur - tlT).toFixed(3);
      const uid = Date.now() + '_' + Math.random().toString(36).slice(2, 6);
      const origFadeIn = Math.max(0, Number(orig.fadeIn) || 0);
      const origFadeOut = Math.max(0, Number(orig.fadeOut) || 0);
      const leftClip = {
        ...JSON.parse(JSON.stringify(orig)),
        id: 'mus_' + uid + '_a',
        at: +origAt.toFixed(3),
        dur: leftDur,
        srcStart: +origSrcStart.toFixed(3),
        fadeIn: +Math.min(origFadeIn, leftDur).toFixed(3),
        fadeOut: 0,
      };
      delete leftClip.offset;
      const rightClip = {
        ...JSON.parse(JSON.stringify(orig)),
        id: 'mus_' + uid + '_b',
        at: +tlT.toFixed(3),
        dur: rightDur,
        srcStart: +(origSrcStart + leftDur).toFixed(3),
        fadeIn: 0,
        fadeOut: +Math.min(origFadeOut, rightDur).toFixed(3),
      };
      delete rightClip.offset;
      if (_musicPreviewPlayers.has(orig.id)) {
        try { _musicPreviewPlayers.get(orig.id).pause(); } catch (e) {}
        _musicPreviewPlayers.delete(orig.id);
      }
      track.clips.splice(idx, 1, leftClip, rightClip);
      selectedTextClipId = rightClip.id;
      renderMusicTrack();
      updateTextPropsPanel();
      syncMusicTrackPreview(true);
      showToast(`✂️ Đã cắt tách nhạc/SFX tại ${formatTime(tlT)}!`);
      return true;
    }
    if (typeof window !== 'undefined') window.splitMusicClipAtCurrent = splitMusicClipAtCurrent;

    function upsertVoiceoverClipOnMusicTrack({ at = 0, dur = 2.5, src = '', name = '🎙️ Lồng tiếng Hook', cueTag = '' }) {
      const track = getMusicTrack();
      if (!track || !src) return null;
      pushTimelineHistory('Chèn lồng tiếng câu/Hook');
      const atNum = Math.max(0, +Number(at || 0).toFixed(3));
      const durNum = Math.max(0.3, +Number(dur || 2.5).toFixed(3));
      const existing = track.clips.find(c =>
        (cueTag && c.cueTag === cueTag)
        || (String(c.name || '').startsWith('🎙️') && Math.abs((c.at || 0) - atNum) < 0.4)
      );
      let clip = existing;
      if (clip) {
        clip.src = src;
        clip.name = name;
        clip.at = atNum;
        clip.dur = durNum;
        clip.muted = false;
        clip.volume = 1;
        if (cueTag) clip.cueTag = cueTag;
        if (_musicPreviewPlayers.has(clip.id)) {
          try { _musicPreviewPlayers.get(clip.id).pause(); } catch (e) {}
          _musicPreviewPlayers.delete(clip.id);
        }
      } else {
        clip = {
          id: 'mus_vo_' + Date.now() + '_' + Math.random().toString(36).substr(2, 4),
          src: src,
          name: name,
          cueTag: cueTag || undefined,
          at: atNum,
          dur: durNum,
          volume: 1,
          fadeIn: 0,
          fadeOut: 0,
          duck: false,
          muted: false,
        };
        track.clips.push(clip);
      }
      selectedTextClipId = clip.id;
      renderMusicTrack();
      updateTextPropsPanel();
      syncMusicTrackPreview(true);
      return clip;
    }

    function renderMusicTrack() {
      const container = document.getElementById('musicTrack');
      if (!container) return;
      container.innerHTML = '';
      const clips = getMusicTrack()?.clips || [];
      const badge = document.getElementById('badgeMusicClipsCount');
      if (badge) badge.innerText = `${clips.length} clip`;
      clips.forEach((clip) => {
        const dur = Math.max(0.1, clip.dur || 3);
        const widthPx = Math.max(3, Math.round(dur * timelinePxPerSec) - 2);
        const leftPx = Math.round((clip.at || 0) * timelinePxPerSec) + 1;
        const card = document.createElement('div');
        card.className = 'timeline-clip-card music-clip-card' + (clip.id === selectedTextClipId ? ' active-clip' : '');
        card.style.left = leftPx + 'px';
        card.style.width = widthPx + 'px';
        card.dataset.musicClipId = clip.id;
        const duckTag = clip.duck ? ' 🦆' : '';
        const safeClipId = _escTlHtml(clip.id);
        const safeMusicName = _escTlHtml((clip.name || 'nhạc').slice(0, 20));
        card.innerHTML = `
          <div class="clip-trim-handle handle-left" data-mhandle="left" data-music-clip-id="${safeClipId}" title="Kéo cắt đầu nhạc (dịch srcStart)"></div>
          <div class="clip-card-inner"><span class="clip-num-badge">${clip.muted ? '🔇' : '🎵'}</span><span class="clip-dur-text" style="overflow:hidden;">${safeMusicName}${duckTag} (${dur.toFixed(1)}s)</span></div>
          <button type="button" class="btn-clip-mini" data-tl-split-music="1" title="Cắt nhạc tại playhead">✂️</button>
          <button type="button" class="btn-clip-mini" data-tl-del-music="1" style="color:#f87171;" title="Xóa">🗑️</button>
          <div class="clip-trim-handle handle-right" data-mhandle="right" data-music-clip-id="${safeClipId}" title="Kéo đổi thời lượng"></div>
        `;
        const splitMusicBtn = card.querySelector('[data-tl-split-music]');
        if (splitMusicBtn) {
          splitMusicBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            if (typeof splitMusicClipAtCurrent === 'function') splitMusicClipAtCurrent(clip.id);
          });
        }
        const delMusicBtn = card.querySelector('[data-tl-del-music]');
        if (delMusicBtn) {
          delMusicBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            deleteMusicClipById(clip.id);
          });
        }
        card.addEventListener('mousedown', (e) => {
          if (e.target.closest('.clip-trim-handle') || e.target.closest('.btn-clip-mini')) return;
          e.stopPropagation();
          e.preventDefault();
          selectTextClip(clip.id);
          pushTimelineHistory('Di chuyển nhạc trên timeline');
          const startX = e.clientX;
          const at0 = clip.at || 0;
          const onMove = (ev) => {
            clip.at = Math.max(0, snapTimelineTime(at0 + (ev.clientX - startX) / timelinePxPerSec, null));
            scheduleRaf(() => renderMusicTrack()); // P8-opt: gộp render theo khung hình
          };
          const onUp = () => {
            window.removeEventListener('mousemove', onMove);
            window.removeEventListener('mouseup', onUp);
            hideSnapGuide();
            renderMusicTrack();
            updateTextPropsPanel();
          };
          window.addEventListener('mousemove', onMove);
          window.addEventListener('mouseup', onUp);
        });
        card.addEventListener('click', (e) => {
          if (e.target.closest('.clip-trim-handle') || e.target.closest('.btn-clip-mini')) return;
          e.stopPropagation();
          selectTextClip(clip.id);
        });
        container.appendChild(card);
      });
      container.querySelectorAll('[data-mhandle]').forEach(h => {
        h.addEventListener('mousedown', (e) => {
          e.stopPropagation();
          e.preventDefault();
          const clip = (getMusicTrack()?.clips || []).find(c => c.id === h.dataset.musicClipId);
          if (!clip) return;
          selectTextClip(clip.id);
          pushTimelineHistory('Đổi thời lượng nhạc');
          const startX = e.clientX;
          const dur0 = Math.max(0.1, clip.dur || 3);
          const at0 = clip.at || 0;
          const srcStart0 = Math.max(0, Number(clip.srcStart ?? clip.offset ?? 0) || 0);
          const maxSrcDur = Number.isFinite(Number(clip.srcDuration)) && Number(clip.srcDuration) > 0 ? Number(clip.srcDuration) : Infinity;
          const isLeft = h.dataset.mhandle === 'left';
          const onMove = (ev) => {
            const d = (ev.clientX - startX) / timelinePxPerSec;
            if (isLeft) {
              const minDelta = Math.max(-at0, -srcStart0);
              const maxDelta = dur0 - 0.3;
              const delta = Math.max(minDelta, Math.min(maxDelta, d));
              clip.at = +(at0 + delta).toFixed(3);
              clip.srcStart = +(srcStart0 + delta).toFixed(3);
              clip.dur = +(dur0 - delta).toFixed(3);
            } else {
              const maxDur = Number.isFinite(maxSrcDur) ? Math.max(0.3, maxSrcDur - srcStart0) : Infinity;
              clip.dur = +Math.max(0.3, Math.min(maxDur, dur0 + d)).toFixed(3);
            }
            renderMusicTrack();
          };
          const onUp = () => {
            window.removeEventListener('mousemove', onMove);
            window.removeEventListener('mouseup', onUp);
            updateTextPropsPanel();
            syncMusicTrackPreview(true);
          };
          window.addEventListener('mousemove', onMove);
          window.addEventListener('mouseup', onUp);
        });
      });
    }

    // ===== WAVEFORM (P5): peaks cache từ backend, vẽ theo zoom + timeline đã ghép =====
    let _waveformCache = null; // {stem, version, duration, peaks}

    async function loadAudioWaveform() {
      try {
        if (!currentVideo || !currentVideo.stem) return;
        const version = currentVideoVersion || 'final';
        const res = await fetch(`/api/workflow/audio/waveform?stem=${encodeURIComponent(currentVideo.stem)}&version=${version}&buckets=1600`);
        const data = await res.json();
        if (data && data.exists) {
          _waveformCache = { stem: currentVideo.stem, version, duration: data.duration || 0, peaks: data.peaks || [] };
        } else {
          _waveformCache = null;
        }
      } catch (err) {
        _waveformCache = null;
      }
      drawAudioWaveform();
    }

    function drawAudioWaveform() {
      // P6.2-opt: vẽ CHỈ vùng nhìn thấy trên canvas cỡ viewport (canvas 42.000px vượt giới hạn
      // trình duyệt và tốn RAM) — canvas được định vị lại theo scrollLeft, vẽ theo rAF khi cuộn.
      const canvas = document.getElementById('audioWaveformCanvas');
      const scrollEl = document.getElementById('timelineTracks');
      if (!canvas || !scrollEl) return;
      const content = canvas.parentElement;
      const height = content ? content.clientHeight : 30;
      const viewW = scrollEl.clientWidth;
      if (viewW <= 0 || height <= 0) return;
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      const targetW = Math.max(1, Math.round(viewW * dpr));
      const targetH = Math.max(1, Math.round(height * dpr));
      if (canvas.width !== targetW || canvas.height !== targetH) {
        canvas.width = targetW;
        canvas.height = targetH;
      }
      canvas.style.width = viewW + 'px';
      canvas.style.height = height + 'px';
      canvas.style.left = scrollEl.scrollLeft + 'px'; // neo canvas vào cửa sổ nhìn thấy
      const ctx = canvas.getContext('2d');
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, viewW, height);
      if (!_waveformCache || !_waveformCache.peaks.length) return;
      const peaks = _waveformCache.peaks;
      const n = peaks.length;
      const duration = _waveformCache.duration || 1;
      ctx.fillStyle = 'rgba(56, 189, 248, 0.55)';
      const barSrc = duration / n;                             // giây nguồn mỗi bucket
      const barPx = Math.max(0.75, barSrc * timelinePxPerSec); // độ rộng 1 bucket trên màn hình
      const viewT0 = scrollEl.scrollLeft / timelinePxPerSec;   // giây timeline tại mép trái
      const viewT1 = (scrollEl.scrollLeft + viewW) / timelinePxPerSec;
      for (let i = 0; i < n; i++) {
        const srcT = (i / n) * duration;
        const tlT = sourceTToTimelineTGlobal(srcT); // map qua timeline đã ghép (speed/gap-aware)
        if (tlT < viewT0 - barSrc || tlT > viewT1 + barSrc) continue; // ngoài cửa sổ nhìn thấy
        const x = tlT * timelinePxPerSec - scrollEl.scrollLeft;
        const h = Math.max(1, peaks[i] * (height - 4));
        ctx.fillRect(x, (height - h) / 2, Math.max(1, barPx * 0.85), h);
      }
    }

    function initMusicTrackUI() {
      const $ = (id) => document.getElementById(id);
      if (!$('btnAddMusicClip') || $('btnAddMusicClip').dataset.mWired) return;
      $('btnAddMusicClip').dataset.mWired = '1';
      $('btnAddMusicClip').addEventListener('click', () => $('tpMusicFileInput').click());
      $('tpMusicFileInput').addEventListener('change', (e) => {
        const f = e.target.files && e.target.files[0];
        addMusicClipFromFile(f);
        e.target.value = '';
      });
      // Kéo thả file nhạc thẳng vào track
      const zone = $('musicTrackContent');
      if (zone) {
        ['dragenter', 'dragover'].forEach(ev => zone.addEventListener(ev, (e) => {
          e.preventDefault();
          e.stopPropagation();
          if (e.dataTransfer && [...(e.dataTransfer.types || [])].includes('Files')) {
            zone.classList.add('drag-over-zone');
          }
        }));
        ['dragleave', 'dragend'].forEach(ev => zone.addEventListener(ev, () => zone.classList.remove('drag-over-zone')));
        zone.addEventListener('drop', (e) => {
          e.preventDefault();
          e.stopPropagation();
          zone.classList.remove('drag-over-zone');
          const files = [...((e.dataTransfer && e.dataTransfer.files) || [])].filter(f => /^audio\//.test(f.type) || /\.(mp3|wav|ogg|m4a|aac)$/i.test(f.name));
          files.slice(0, 5).forEach(f => addMusicClipFromFile(f));
          if (files.length > 5) showToast(`⚠️ Chỉ thêm 5 file đầu trong ${files.length} file`);
        });
      }
      // Panel nhạc
      $('tpVolume').addEventListener('input', () => {
        const clip = getSelectedTextClip();
        if (!clip || !String(clip.id).startsWith('mus_')) return;
        ensureTextPropHistory('tpVolume', 'Đổi âm lượng nhạc');
        clip.volume = (parseFloat($('tpVolume').value) || 100) / 100;
        $('tpVolumeVal').innerText = Math.round(clip.volume * 100) + '%';
      });
      $('tpVolume').addEventListener('change', () => commitTextPropEdit('tpVolume'));
      $('tpMFadeIn').addEventListener('change', (e) => {
        const clip = getSelectedTextClip();
        if (!clip || !String(clip.id).startsWith('mus_')) return;
        pushTimelineHistory('Đổi fade vào nhạc');
        clip.fadeIn = Math.max(0, parseFloat(e.target.value) || 0);
      });
      $('tpMFadeOut').addEventListener('change', (e) => {
        const clip = getSelectedTextClip();
        if (!clip || !String(clip.id).startsWith('mus_')) return;
        pushTimelineHistory('Đổi fade ra nhạc');
        clip.fadeOut = Math.max(0, parseFloat(e.target.value) || 0);
      });
      $('tpDuck').addEventListener('change', (e) => {
        const clip = getSelectedTextClip();
        if (!clip || !String(clip.id).startsWith('mus_')) return;
        pushTimelineHistory(e.target.checked ? 'Bật ducking nhạc' : 'Tắt ducking nhạc');
        clip.duck = e.target.checked;
        renderMusicTrack();
      });
      if ($('tpSplitMusic')) {
        $('tpSplitMusic').addEventListener('click', () => {
          if (selectedTextClipId && String(selectedTextClipId).startsWith('mus_')) {
            splitMusicClipAtCurrent(selectedTextClipId);
          }
        });
      }
      if ($('tpMSrcStart')) {
        $('tpMSrcStart').addEventListener('change', (e) => {
          const clip = getSelectedTextClip();
          if (!clip || !String(clip.id).startsWith('mus_')) return;
          pushTimelineHistory('Đổi điểm bắt đầu nhạc (offset)');
          const maxSrcDur = Number.isFinite(Number(clip.srcDuration)) && Number(clip.srcDuration) > 0 ? Number(clip.srcDuration) : Infinity;
          let nextStart = Math.max(0, parseFloat(e.target.value) || 0);
          if (Number.isFinite(maxSrcDur)) {
            nextStart = Math.min(Math.max(0, maxSrcDur - 0.3), nextStart);
            const maxRem = Math.max(0.3, maxSrcDur - nextStart);
            if ((Number(clip.dur) || 0.3) > maxRem) {
              clip.dur = +maxRem.toFixed(3);
            }
          }
          clip.srcStart = +nextStart.toFixed(3);
          delete clip.offset;
          renderMusicTrack();
          updateTextPropsPanel();
          syncMusicTrackPreview(true);
        });
      }
      window.addEventListener('resize', () => drawAudioWaveform());
      // P8-opt: cuộn timeline → vẽ lại waveform theo cửa sổ nhìn thấy (rAF)
      const tracksScroll = document.getElementById('timelineTracks');
      if (tracksScroll && !tracksScroll.dataset.wfScrollWired) {
        tracksScroll.dataset.wfScrollWired = '1';
        let _wfRafQueued = false;
        tracksScroll.addEventListener('scroll', () => {
          if (_wfRafQueued) return;
          _wfRafQueued = true;
          requestAnimationFrame(() => {
            _wfRafQueued = false;
            drawAudioWaveform();
          });
        }, { passive: true });
      }
    }

    function updateTextPropsPanel() {
      const empty = document.getElementById('tpEmptyMsg');
      const body = document.getElementById('tpBody');
      if (!empty || !body) return;
      const clip = getSelectedTextClip();
      if (!clip) { empty.style.display = 'block'; body.style.display = 'none'; return; }
      empty.style.display = 'none';
      body.style.display = 'flex';
      const isText = String(clip.id).startsWith('txt_');
      const isMusic = String(clip.id).startsWith('mus_');
      document.getElementById('tpClipTitle').innerText = isText ? '📝 Chữ' : (isMusic ? '🎵 Nhạc/SFX' : '🖼️ Logo/Ảnh');
      const mSrcStart = Math.max(0, Number(clip.srcStart ?? clip.offset ?? 0) || 0);
      document.getElementById('tpClipInfo').innerText = `tại ${formatTime(clip.at || 0)} · ${(clip.dur || 3).toFixed(1)}s`
        + (isMusic && mSrcStart > 0.01 ? ` · offset ${mSrcStart.toFixed(1)}s` : '')
        + (isMusic && clip.name ? ` · ${clip.name}` : '');
      document.getElementById('tpTextSection').style.display = isText ? 'block' : 'none';
      document.getElementById('tpStyleSection').style.display = isText ? 'block' : 'none';
      document.getElementById('tpAnimSection').style.display = isMusic ? 'none' : 'flex';
      document.getElementById('tpMusicSection').style.display = isMusic ? 'flex' : 'none';
      document.getElementById('tpScaleWrap').style.display = (!isText && !isMusic) ? 'inline-flex' : 'none';
      document.getElementById('tpOpacityWrap').style.display = (!isText && !isMusic) ? 'inline-flex' : 'none';
      if (document.getElementById('tpCenter')) {
        document.getElementById('tpCenter').style.display = isMusic ? 'none' : '';
      }
      if (isMusic) {
        const vol = (typeof clip.volume === 'number') ? clip.volume : 1;
        document.getElementById('tpVolume').value = Math.round(vol * 100);
        document.getElementById('tpVolumeVal').innerText = Math.round(vol * 100) + '%';
        document.getElementById('tpMFadeIn').value = clip.fadeIn || 0;
        document.getElementById('tpMFadeOut').value = clip.fadeOut || 0;
        document.getElementById('tpDuck').checked = !!clip.duck;
        if (document.getElementById('tpMSrcStart')) document.getElementById('tpMSrcStart').value = +mSrcStart.toFixed(2);
      } else if (isText) {
        const st = clip.style || {};
        document.getElementById('tpText').value = clip.text || '';
        document.getElementById('tpFontSize').value = st.fontSize || 64;
        document.getElementById('tpFontSizeVal').innerText = String(Math.round(st.fontSize || 64));
        document.getElementById('tpColor').value = st.color || '#FFEB3B';
        document.getElementById('tpOutlineColor').value = st.outlineColor || '#000000';
        document.getElementById('tpOutlineWidth').value = st.outlineWidth === undefined ? 3 : st.outlineWidth;
        document.getElementById('tpBold').checked = !!st.bold;
        document.getElementById('tpBgOpacity').value = Math.round((st.bgOpacity || 0) * 100);
        document.getElementById('tpBgOpacityVal').innerText = Math.round((st.bgOpacity || 0) * 100) + '%';
        if (document.getElementById('tpBoxWidth')) {
          const bwPct = Math.round((clip.boxWidthPct ?? 0.88) * 100);
          document.getElementById('tpBoxWidth').value = bwPct;
          document.getElementById('tpBoxWidthVal').innerText = bwPct + '%';
        }
      } else {
        document.getElementById('tpScale').value = clip.scale === undefined ? 1 : clip.scale;
        document.getElementById('tpOpacity').value = clip.opacity === undefined ? 1 : clip.opacity;
      }
      document.getElementById('tpAnimIn').value = clip.animIn || 'none';
      document.getElementById('tpAnimOut').value = clip.animOut || 'none';
      document.getElementById('tpAt').value = +(clip.at || 0).toFixed(2);
      document.getElementById('tpDur').value = +(clip.dur || 3).toFixed(2);
    }

    function initTextTrackUI() {
      const $ = (id) => document.getElementById(id);
      if (!$('btnAddTextClip') || $('btnAddTextClip').dataset.tpWired) return;
      $('btnAddTextClip').dataset.tpWired = '1';
      $('btnAddTextClip').addEventListener('click', addTextClipAtPlayhead);
      $('btnAddOverlayClip').addEventListener('click', () => $('tpFileInput').click());
      $('tpFileInput').addEventListener('change', (e) => {
        const f = e.target.files && e.target.files[0];
        addOverlayClipFromFile(f);
        e.target.value = '';
      });

      $('tpText').addEventListener('input', () => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        ensureTextPropHistory('tpText', 'Sửa chữ');
        clip.text = $('tpText').value;
        renderTextOverlayTrack();
        renderTextOverlayPreview();
      });
      $('tpText').addEventListener('change', () => commitTextPropEdit('tpText'));

      document.querySelectorAll('#tabTextProps [data-tpreset]').forEach(b => {
        b.addEventListener('click', () => {
          const clip = getSelectedTextClip();
          if (!clip) return;
          pushTimelineHistory('Đổi preset kiểu chữ');
          clip.style = { ...(clip.style || {}), ...TEXT_PRESETS[b.dataset.tpreset] };
          renderTextOverlayTrack();
          renderTextOverlayPreview();
          updateTextPropsPanel();
        });
      });

      $('tpFontSize').addEventListener('input', () => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        ensureTextPropHistory('tpFs', 'Đổi cỡ chữ');
        clip.style = { ...(clip.style || {}), fontSize: parseFloat($('tpFontSize').value) || 64 };
        $('tpFontSizeVal').innerText = String(Math.round(clip.style.fontSize));
        renderTextOverlayPreview();
      });
      $('tpFontSize').addEventListener('change', () => commitTextPropEdit('tpFs'));

      ['tpColor', 'tpOutlineColor'].forEach(id => {
        $(id).addEventListener('input', () => {
          const clip = getSelectedTextClip();
          if (!clip) return;
          ensureTextPropHistory('tpColor', 'Đổi màu chữ');
          clip.style = { ...(clip.style || {}) };
          if (id === 'tpColor') clip.style.color = $(id).value;
          else clip.style.outlineColor = $(id).value;
          renderTextOverlayPreview();
        });
        $(id).addEventListener('change', () => { commitTextPropEdit('tpColor'); renderTextOverlayTrack(); });
      });

      $('tpOutlineWidth').addEventListener('change', (e) => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        pushTimelineHistory('Đổi độ dày viền');
        clip.style = { ...(clip.style || {}), outlineWidth: Math.max(0, parseFloat(e.target.value) || 0) };
        renderTextOverlayPreview();
      });
      $('tpBold').addEventListener('change', (e) => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        pushTimelineHistory('Đổi đậm/nhạt');
        clip.style = { ...(clip.style || {}), bold: e.target.checked };
        renderTextOverlayPreview();
      });
      $('tpBgOpacity').addEventListener('input', () => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        ensureTextPropHistory('tpBg', 'Đổi nền mờ');
        clip.style = { ...(clip.style || {}), bgOpacity: (parseFloat($('tpBgOpacity').value) || 0) / 100 };
        $('tpBgOpacityVal').innerText = Math.round((clip.style.bgOpacity || 0) * 100) + '%';
        renderTextOverlayPreview();
      });
      $('tpBgOpacity').addEventListener('change', () => commitTextPropEdit('tpBg'));
      if ($('tpBoxWidth')) {
        $('tpBoxWidth').addEventListener('input', () => {
          const clip = getSelectedTextClip();
          if (!clip) return;
          ensureTextPropHistory('tpBw', 'Đổi độ rộng khung chữ');
          const pct = Math.max(25, Math.min(95, parseInt($('tpBoxWidth').value, 10) || 88));
          clip.boxWidthPct = +(pct / 100).toFixed(3);
          clip.boxWidthLocked = true;
          $('tpBoxWidthVal').innerText = pct + '%';
          renderTextOverlayPreview();
        });
        $('tpBoxWidth').addEventListener('change', () => commitTextPropEdit('tpBw'));
      }

      $('tpAnimIn').addEventListener('change', (e) => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        pushTimelineHistory('Đổi animation vào');
        clip.animIn = e.target.value;
      });
      $('tpAnimOut').addEventListener('change', (e) => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        pushTimelineHistory('Đổi animation ra');
        clip.animOut = e.target.value;
      });
      $('tpAt').addEventListener('change', (e) => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        pushTimelineHistory('Đổi vị trí clip');
        clip.at = Math.max(0, parseFloat(e.target.value) || 0);
        if (String(clip.id || '').startsWith('mus_')) {
          renderMusicTrack();
          syncMusicTrackPreview(true);
        } else {
          renderTextOverlayTrack();
          renderTextOverlayPreview();
        }
      });
      $('tpDur').addEventListener('change', (e) => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        pushTimelineHistory('Đổi thời lượng clip');
        let nextDur = Math.max(0.3, parseFloat(e.target.value) || 3);
        if (String(clip.id || '').startsWith('mus_')) {
          const maxSrcDur = Number.isFinite(Number(clip.srcDuration)) && Number(clip.srcDuration) > 0 ? Number(clip.srcDuration) : Infinity;
          const srcStart = Math.max(0, Number(clip.srcStart ?? clip.offset ?? 0) || 0);
          if (Number.isFinite(maxSrcDur)) {
            nextDur = Math.min(Math.max(0.3, maxSrcDur - srcStart), nextDur);
          }
          clip.dur = +nextDur.toFixed(3);
          renderMusicTrack();
          updateTextPropsPanel();
          syncMusicTrackPreview(true);
        } else {
          clip.dur = nextDur;
          renderTextOverlayTrack();
          renderTextOverlayPreview();
        }
      });
      $('tpScale').addEventListener('change', (e) => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        pushTimelineHistory('Đổi cỡ logo');
        clip.scale = Math.max(0.05, Math.min(3, parseFloat(e.target.value) || 1));
        renderTextOverlayPreview();
      });
      $('tpOpacity').addEventListener('change', (e) => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        pushTimelineHistory('Đổi độ mờ logo');
        clip.opacity = Math.max(0, Math.min(1, parseFloat(e.target.value) === 0 ? 0 : parseFloat(e.target.value) || 1));
        renderTextOverlayPreview();
      });
      $('tpCenter').addEventListener('click', () => {
        const clip = getSelectedTextClip();
        if (!clip) return;
        pushTimelineHistory('Đưa giữa màn hình');
        clip.pos = { x: 0.5, y: 0.5 };
        renderTextOverlayPreview();
        updateTextPropsPanel();
      });
      $('tpDelete').addEventListener('click', () => {
        if (selectedTextClipId) deleteTextClipById(selectedTextClipId);
      });

      window.addEventListener('resize', () => renderTextOverlayPreview());
    }

    function createTimelineClipCopyData(clip) {
      if (!clip || typeof clip !== 'object') return null;
      const copy = JSON.parse(JSON.stringify(clip));
      delete copy.id;
      delete copy.at;
      const start = Number(copy.start);
      const end = Number(copy.end);
      if (Number.isFinite(start) && Number.isFinite(end)) copy.duration = Math.max(0, end - start);
      return copy;
    }

    function createTimelineClipFromCopy(copyData, reservedIds = []) {
      const clip = JSON.parse(JSON.stringify(copyData || {}));
      delete clip.at;
      // A transition belongs to the original clip-to-next-clip boundary, not the copied clip.
      delete clip.trans;
      const start = Number(clip.start);
      const end = Number(clip.end);
      if (Number.isFinite(start) && Number.isFinite(end)) clip.duration = Math.max(0, end - start);
      const baseId = 'clip_' + Date.now() + '_' + Math.random().toString(36).slice(2, 10);
      let id = baseId;
      let suffix = 1;
      while (videoClipsState.some(existing => existing.id === id) || reservedIds.includes(id)) id = baseId + '_' + suffix++;
      clip.id = id;
      return clip;
    }

    function copySelectedClip() {
      if (!videoClipsState || !videoClipsState.length) return;
      if (!selectedClipId || !videoClipsState.some(c => c.id === selectedClipId)) {
        selectedClipId = videoClipsState[0].id;
      }
      const clipIdx = videoClipsState.findIndex(c => c.id === selectedClipId);
      if (clipIdx === -1) return;
      const clip = videoClipsState[clipIdx];
      const copiedData = createTimelineClipCopyData(clip);
      if (!copiedData) return;
      copiedClipBuffer = {
        clip: copiedData,
        start: copiedData.start,
        end: copiedData.end,
        duration: copiedData.duration,
        timelineDuration: clipDurOf(clip),
        sourceStem: (typeof currentVideo !== 'undefined' && currentVideo && currentVideo.stem) ? String(currentVideo.stem) : '',
        sourceVersion: timelineSourceVersion(),
        sourceIndex: clipIdx + 1
      };
      updateTimelineToolbarStates();
      // Hiệu ứng nháy nhẹ trên đoạn vừa copy
      const cardEl = document.querySelector(`#videoClipsContainer .timeline-clip-card[data-clip-id="${selectedClipId}"]`);
      if (cardEl) {
        cardEl.style.transition = 'transform 0.15s ease, box-shadow 0.15s ease';
        cardEl.style.transform = 'scale(0.97)';
        setTimeout(() => { cardEl.style.transform = ''; }, 160);
      }
      showToast(`📄 Đã sao chép Đoạn ${clipIdx + 1} (${formatTime(clip.start)} - ${formatTime(clip.end)})! Nhấn Ctrl+V để dán.`);
    }

    function pasteCopiedClip() {
      if (!videoClipsState || !videoClipsState.length) return;
      if (!copiedClipBuffer) {
        // Nếu người dùng chưa bấm Ctrl+C lần nào mà bấm Ctrl+V luôn, tự động copy đoạn đang chọn để dán tiện lợi
        copySelectedClip();
        if (!copiedClipBuffer) return;
      }

      if (!copiedClipMatchesCurrentSource()) {
        copiedClipBuffer = null;
        updateTimelineToolbarStates();
        showToast('⚠️ Đoạn đã copy thuộc video hoặc phiên bản khác. Hãy copy lại từ video hiện tại.');
        return;
      }

      pushTimelineHistory('Dán đoạn clip');
      const newClip = createTimelineClipFromCopy(copiedClipBuffer.clip || copiedClipBuffer);

      // THÔNG MINH: Nếu con trỏ playhead đang ở đầu video (<= 0.3s) -> Dán ngay vào ĐẦU VIDEO (HOOK)
      const curTime = (mainPlayer && !isNaN(mainPlayer.currentTime)) ? mainPlayer.currentTime : 0;
      if (curTime <= 0.3) {
        rippleInsertClip(videoClipsState, 0, newClip);
        setSingleSelection(newClip.id);
        renderVideoClipsTrack();
        updateTimelineToolbarStates();
        showToast(`📋 Đã dán đoạn video (${clipDurOf(newClip).toFixed(1)}s) lên ĐẦU VIDEO (HOOK) thành công!`);
        return;
      }

      const insertIdx = videoClipsState.findIndex(c => c.id === selectedClipId);
      if (insertIdx === -1) {
        rippleInsertClip(videoClipsState, getTimelineSpan(), newClip);
      } else {
        const anchor = videoClipsState[insertIdx];
        rippleInsertClip(videoClipsState, (anchor.at || 0) + clipDurOf(anchor), newClip);
      }

      setSingleSelection(newClip.id);
      renderVideoClipsTrack();
      updateTimelineToolbarStates();
      const newIdx = videoClipsState.findIndex(c => c.id === newClip.id);
      showToast(`📋 Đã dán đoạn video (${clipDurOf(newClip).toFixed(1)}s) vào vị trí Đoạn ${newIdx + 1} (Ctrl+V)!`);
    }

    function initVideoClipsForCurrentVideo(forceReset = false, opts = null) {
      if (!mainPlayer) return;
      const dur = mainPlayer.duration;
      if (isNaN(dur) || dur <= 0) return;
      const stem = currentVideo && currentVideo.stem ? String(currentVideo.stem) : '';
      const sourceVersion = timelineSourceVersion();
      const sameStem = !!stem && _timelineInitialized && _timelineLoadedStem === stem;
      const sameSource = sameStem && _timelineLoadedVersion === sourceVersion;
      const pendingSwitch = _timelinePendingSourceSwitch;
      const pendingSwitchMatches = pendingSwitch && pendingSwitch.stem === stem && pendingSwitch.sourceVersion === sourceVersion;
      if (pendingSwitchMatches) _timelinePendingSourceSwitch = null;
      // loadedmetadata runs on both source changes and proxy swaps. Keep edits only
      // when the stem AND source version are unchanged; raw<->final must load its
      // own saved project (prepareTimelineVideoSwitch flushes the previous one).
      const preserveSameStem = sameSource && forceReset && !(opts && (opts.saveFresh || opts.forceResetProject));
      if (sameStem && !sameSource && typeof cancelTimelineFreezePreview === 'function') cancelTimelineFreezePreview();
      if (preserveSameStem) {
        _timelineLoadedVersion = sourceVersion;
        renderVideoClipsTrack();
        updateTimelineToolbarStates();
        return;
      }
      const shouldReset = forceReset || !videoClipsState || !videoClipsState.length;
      if (shouldReset) {
        videoClipsState = [{
          id: 'clip_' + Date.now(),
          start: 0,
          end: dur,
          at: 0,
          duration: dur
        }];
        setSingleSelection(videoClipsState[0].id);
        timelineUndoStack = [];
        timelineRedoStack = [];
        _timelineLastRestoredStem = null;
        _timelineLoadedStem = stem || null;
        _timelineLoadedVersion = sourceVersion;
        _timelineInitialized = true;
        // New source starts clean; edits made while restore is in flight will set dirty.
        timelineProjectDirty = false;
        if (opts && opts.saveFresh) {
          // Chữ/logo/nhạc vừa được nướng vào video thành phẩm → xoá clip gốc để render lần sau không chồng lặp
          const textTrack = getTextTrack();
          const overlayTrack = getOverlayTrack();
          const musicTrack = getMusicTrack();
          if (textTrack) textTrack.clips = [];
          if (overlayTrack) overlayTrack.clips = [];
          if (musicTrack) musicTrack.clips = [];
          timelineProject.audioFilters = defaultTimelineAudioFilters();
          selectedTextClipId = null;
          renderTextOverlayTrack();
          renderTextOverlayPreview();
          renderMusicTrack();
          updateTextPropsPanel();
          updateAudioFiltersUI();
          // SaveFresh intentionally replaces only this source-version project.
          markTimelineProjectDirty();
          saveTimelineProjectNow(true);
          loadAudioWaveform();
          _proxyActiveStem = null;
          maybeSwitchToProxy();
        } else if (opts && opts.restore) {
          maybeRestoreTimelineProject(stem);
          loadAudioWaveform();
          _proxyRequestedStem = currentVideo ? currentVideo.stem : null;
          maybeSwitchToProxy();
        }
      } else {
        _timelineLoadedStem = stem || _timelineLoadedStem;
        _timelineLoadedVersion = sourceVersion;
        _timelineInitialized = true;
      }
      renderVideoClipsTrack();
      updateTimelineToolbarStates();
    }

    // ===== P8-opt: rAF scheduler — gộp nhiều render do kéo chuột/zoom thành 1 lần mỗi khung hình =====
    const _rafQueue = new Set();
    let _rafScheduled = false;
    function scheduleRaf(fn) {
      _rafQueue.add(fn);
      if (!_rafScheduled) {
        _rafScheduled = true;
        requestAnimationFrame(() => {
          _rafScheduled = false;
          const fns = Array.from(_rafQueue);
          _rafQueue.clear();
          fns.forEach(f => { try { f(); } catch (err) { console.warn('rAF render lỗi:', err); } });
        });
      }
    }

    let _tlInteracting = false; // đang kéo trim/drag → render nhẹ, bỏ qua các panel phụ
    function scheduleTimelineRender() {
      scheduleRaf(() => renderVideoClipsTrack({ light: true }));
    }

    function renderVideoClipsTrack(opts = null) {
      const container = document.getElementById('videoClipsContainer');
      const summaryEl = document.getElementById('timelineClipsSummary');
      const badgeCount = document.getElementById('badgeVideoClipsCount');
      if (!container) return;

      if (!videoClipsState || !videoClipsState.length) {
        const dur = (mainPlayer && !isNaN(mainPlayer.duration) && mainPlayer.duration > 0) ? mainPlayer.duration : 0;
        if (dur > 0) {
          videoClipsState = [{ id: 'clip_' + Date.now(), start: 0, end: dur, at: 0, duration: dur }];
          setSingleSelection(videoClipsState[0].id);
        } else {
          container.innerHTML = '<div style="display:flex;align-items:center;padding:0 10px;font-size:11px;color:#94a3b8;">Đang tải video...</div>';
          return;
        }
      }

      if (!selectedClipId || !videoClipsState.some(c => c.id === selectedClipId)) {
        setSingleSelection(videoClipsState[0].id);
      }

      // Chiều rộng track + ruler theo zoom hiện tại
      applyZoomLayout();

      const totalSpan = getTimelineSpan();
      const selCount = selectedClipIds.length;
      if (summaryEl) summaryEl.innerText = selCount > 1
        ? `${videoClipsState.length} đoạn (${selCount}) · ${formatTime(totalSpan)}`
        : `${videoClipsState.length} đoạn · ${formatTime(totalSpan)}`;
      if (badgeCount) badgeCount.innerText = `${videoClipsState.length} clip${videoClipsState.length > 1 ? 's' : ''}`;

      container.innerHTML = '';

      videoClipsState.forEach((clip, idx) => {
        const clipDur = clipDurOf(clip); // thời lượng TRÊN TIMELINE (đã chia speed + freeze)
        const widthPx = Math.max(3, Math.round(clipDur * timelinePxPerSec) - 2);
        const leftPx = Math.round((clip.at || 0) * timelinePxPerSec) + 1;
        const isActive = (clip.id === selectedClipId);
        const isMulti = (!isActive && selectedClipIds.includes(clip.id));
        const isHook = (idx === 0 && videoClipsState.length > 1);
        const isCompact = widthPx < 88;
        const isSuperCompact = widthPx < 44;

        const card = document.createElement('div');
        card.className = 'timeline-clip-card' + (isActive ? ' active-clip' : '') + (isMulti ? ' multi-selected' : '');
        card.style.left = leftPx + 'px';
        card.style.width = widthPx + 'px';
        card.dataset.clipId = clip.id;
        card.draggable = true;

        const clipVol = (typeof clip.volume === 'number') ? clip.volume : 1;
        const volBadge = clip.muted
          ? '<span style="font-size:9px; color:#f87171; font-weight:700;">🔇</span>'
          : (Math.abs(clipVol - 1) > 0.02 ? `<span style="font-size:9px; color:#fbbf24; font-weight:700;">🔉${Math.round(clipVol * 100)}%</span>` : '');

        const safeClipId = _escTlHtml(clip.id);
        card.innerHTML = `
          <div class="clip-trim-handle handle-left" title="Kéo để chỉnh điểm bắt đầu (Trim In) — dính snap nếu bật 🧲" data-handle="left" data-clip-id="${safeClipId}"></div>

          <div class="clip-card-inner">
            <span class="clip-num-badge ${isHook ? 'hook-badge' : ''}">${isHook ? (isCompact ? '🧲 Hook' : '🧲 Hook (Đoạn 1)') : (isSuperCompact ? `${idx + 1}` : `Đoạn ${idx + 1}`)}</span>
            ${volBadge}
            ${!isSuperCompact ? `<span class="clip-dur-text">${isCompact ? `${clipDur.toFixed(1)}s` : `${formatTime(clip.start)} - ${formatTime(clip.end)} (${clipDur.toFixed(1)}s)`}</span>` : ''}
          </div>

          <div class="clip-quick-actions" style="${isSuperCompact ? 'display: none;' : ''}">
            <button type="button" class="btn-clip-mini" data-clip-action="mute" title="${clip.muted ? 'Bật lại tiếng đoạn này' : 'Tắt tiếng riêng đoạn này (Hook)'}" style="${clip.muted ? 'color:#f87171;' : ''}">${clip.muted ? '🔇' : '🔊'}</button>
            ${!isHook ? '<button type="button" class="btn-clip-mini" data-clip-action="hook" title="Đưa đoạn này lên ĐẦU VIDEO (00:00 - Làm Hook)" style="color: #38bdf8; font-weight: bold; font-size: 11px;">🧲</button>' : ''}
            <button type="button" class="btn-clip-mini" data-clip-action="split" title="Cắt tại giây hiện tại (Phím C)">✂️</button>
            <button type="button" class="btn-clip-mini" data-clip-action="dup" title="Copy đoạn này (Ctrl+C)">📋</button>
            ${videoClipsState.length > 1 ? '<button type="button" class="btn-clip-mini" data-clip-action="del" style="color:#f87171;" title="Xóa đoạn này (Delete)">🗑️</button>' : ''}
          </div>

          <div class="clip-trim-handle handle-right" title="Kéo để chỉnh điểm kết thúc (Trim Out) — dính snap nếu bật 🧲" data-handle="right" data-clip-id="${safeClipId}"></div>
        `;
        const actionHandlers = {
          mute: toggleClipMuteById,
          hook: moveClipToHook,
          split: splitClipAtCurrent,
          dup: duplicateClipById,
          del: deleteClipById,
        };
        card.querySelectorAll('[data-clip-action]').forEach((btn) => {
          btn.addEventListener('click', (e) => {
            e.stopPropagation();
            const fn = actionHandlers[btn.dataset.clipAction];
            if (typeof fn === 'function') fn(clip.id);
          });
        });

        card.onclick = (e) => {
          if (e.target.closest('.clip-trim-handle') || e.target.closest('.btn-clip-mini')) return;
          e.stopPropagation();
          if (e.ctrlKey || e.metaKey || e.shiftKey) {
            toggleMultiSelect(clip.id, e.shiftKey && !e.ctrlKey && !e.metaKey);
            return;
          }
          clearMultiSelect();
          const cardRect = card.getBoundingClientRect();
          const relRatio = cardRect.width > 0 ? Math.max(0, Math.min(1, (e.clientX - cardRect.left) / cardRect.width)) : 0;
          const clickedClipTime = clip.start + relRatio * (clip.end - clip.start);
          selectClip(clip.id, clickedClipTime);
        };

        card.ondblclick = (e) => {
          if (e.target.closest('.clip-trim-handle') || e.target.closest('.btn-clip-mini')) return;
          e.stopPropagation();
          selectClip(clip.id);
          openClipPropsTab();
        };

        // Kéo thả đổi thứ tự các đoạn video chuẩn CapCut (hỗ trợ chèn trước / sau linh hoạt)
        card.ondragstart = (e) => {
          _activeDraggingClipId = clip.id;
          e.dataTransfer.setData('text/plain', clip.id);
          e.dataTransfer.effectAllowed = 'move';
          card.classList.add('dragging');
          document.body.classList.add('timeline-dragging-active');
        };
        card.ondragover = (e) => {
          e.preventDefault();
          e.stopPropagation();
          const cardRect = card.getBoundingClientRect();
          const isLeftHalf = (e.clientX - cardRect.left) < cardRect.width / 2;
          const headZone = document.getElementById('timelineHeadDropzone');

          if (idx === 0 && isLeftHalf) {
            if (headZone) headZone.classList.add('active');
            card.classList.add('drop-before');
            card.classList.remove('drop-after');
          } else {
            if (headZone) headZone.classList.remove('active');
            if (isLeftHalf) {
              card.classList.add('drop-before');
              card.classList.remove('drop-after');
            } else {
              card.classList.add('drop-after');
              card.classList.remove('drop-before');
            }
          }
        };
        card.ondragleave = () => {
          card.classList.remove('drop-before', 'drop-after');
        };
        card.ondrop = (e) => {
          e.preventDefault();
          e.stopPropagation();
          const headZone = document.getElementById('timelineHeadDropzone');
          if (headZone) headZone.classList.remove('active');
          const cardRect = card.getBoundingClientRect();
          const isLeftHalf = (e.clientX - cardRect.left) < cardRect.width / 2;
          card.classList.remove('drop-before', 'drop-after');
          const srcId = e.dataTransfer.getData('text/plain') || _activeDraggingClipId;
          if (srcId && srcId !== clip.id) {
            if (idx === 0 && isLeftHalf) {
              moveClipToHook(srcId);
            } else {
              insertClipAt(srcId, clip.id, isLeftHalf ? 'before' : 'after');
            }
          }
        };
        card.ondragend = () => {
          _activeDraggingClipId = null;
          card.classList.remove('dragging');
          document.body.classList.remove('timeline-dragging-active');
          const headZone = document.getElementById('timelineHeadDropzone');
          if (headZone) headZone.classList.remove('active');
          document.querySelectorAll('.timeline-clip-card').forEach(c => c.classList.remove('drop-before', 'drop-after', 'drag-over'));
        };

        container.appendChild(card);
      });

      // VÙNG THẢ ĐẦU VIDEO (HEAD DROP ZONE) - Bắt mọi cú kéo thả về phía đầu timeline
      let headZone = document.getElementById('timelineHeadDropzone');
      if (!headZone) {
        headZone = document.createElement('div');
        headZone.className = 'timeline-head-dropzone';
        headZone.id = 'timelineHeadDropzone';
        headZone.innerHTML = `
          <div class="head-drop-line"></div>
          <div class="head-drop-badge">🧲 ĐẦU VIDEO (HOOK)</div>
        `;
        headZone.ondragover = (e) => {
          e.preventDefault();
          e.stopPropagation();
          headZone.classList.add('active');
        };
        headZone.ondragleave = (e) => {
          headZone.classList.remove('active');
        };
        headZone.ondrop = (e) => {
          e.preventDefault();
          e.stopPropagation();
          headZone.classList.remove('active');
          const srcId = e.dataTransfer.getData('text/plain') || _activeDraggingClipId;
          if (srcId) moveClipToHook(srcId);
        };
      }
      container.prepend(headZone);

      // Bắt dragover & drop trên toàn bộ track container
      container.ondragover = (e) => {
        e.preventDefault();
        if (!_activeDraggingClipId) return;
        const rect = container.getBoundingClientRect();
        const scrollLeft = container.parentElement ? container.parentElement.scrollLeft : 0;
        const mouseX = e.clientX - rect.left + scrollLeft;
        const firstCard = container.querySelector('.timeline-clip-card');
        const firstCardLeft = firstCard ? parseFloat(firstCard.style.left || 0) : 0;

        if (mouseX <= firstCardLeft + 45) {
          headZone.classList.add('active');
          document.querySelectorAll('.timeline-clip-card').forEach(c => c.classList.remove('drop-before', 'drop-after'));
        } else {
          headZone.classList.remove('active');
        }
      };

      container.ondrop = (e) => {
        e.preventDefault();
        headZone.classList.remove('active');
        const srcId = e.dataTransfer.getData('text/plain') || _activeDraggingClipId;
        if (!srcId) return;
        const rect = container.getBoundingClientRect();
        const scrollLeft = container.parentElement ? container.parentElement.scrollLeft : 0;
        const mouseX = e.clientX - rect.left + scrollLeft;
        const firstCard = container.querySelector('.timeline-clip-card');
        const firstCardLeft = firstCard ? parseFloat(firstCard.style.left || 0) : 0;

        if (mouseX <= firstCardLeft + 60) {
          moveClipToHook(srcId);
        }
      };

      const trackContent = document.getElementById('videoClipsTrackContent');
      if (trackContent && !trackContent.dataset.dropInit) {
        trackContent.dataset.dropInit = '1';
        trackContent.addEventListener('dragover', (e) => {
          e.preventDefault();
          if (!_activeDraggingClipId) return;
          const rect = trackContent.getBoundingClientRect();
          const mouseX = e.clientX - rect.left + trackContent.scrollLeft;
          if (mouseX <= 80) {
            const hz = document.getElementById('timelineHeadDropzone');
            if (hz) hz.classList.add('active');
          }
        });
        trackContent.addEventListener('drop', (e) => {
          e.preventDefault();
          const hz = document.getElementById('timelineHeadDropzone');
          if (hz) hz.classList.remove('active');
          const srcId = e.dataTransfer.getData('text/plain') || _activeDraggingClipId;
          if (!srcId) return;
          const rect = trackContent.getBoundingClientRect();
          const mouseX = e.clientX - rect.left + trackContent.scrollLeft;
          if (mouseX <= 100) {
            moveClipToHook(srcId);
          }
        });
      }

      // P4: badge chuyển cảnh tại điểm nối (bấm để sửa)
      container.parentElement.querySelectorAll('.trans-chip').forEach(b => b.remove());
      videoClipsState.forEach((clip, idx) => {
        if (!clip.trans || idx >= videoClipsState.length - 1) return;
        const next = videoClipsState[idx + 1];
        const chip = document.createElement('div');
        chip.className = 'trans-chip';
        chip.style.left = Math.max(0, Math.round((next.at || 0) * timelinePxPerSec) - 36) + 'px';
        chip.textContent = `🔄 ${clip.trans.type} ${(+(clip.trans.dur) || 0.5).toFixed(1)}s`;
        chip.title = 'Bấm để sửa chuyển cảnh trong panel Thuộc Tính Clip';
        chip.onclick = (e) => {
          e.stopPropagation();
          clearMultiSelect();
          selectClip(clip.id);
          openClipPropsTab();
        };
        container.parentElement.appendChild(chip);
      });

      renderTimelineRuler();
      initTrimHandleListeners();
      updateTimelineToolbarStates();
      updatePlayhead();
      // P8-opt: khi đang kéo (light) bỏ qua các panel phụ nặng DOM để mousemove mượt
      if (!opts || !opts.light) {
        updateClipPropsPanel();
        applyClipVisualPreview();
        renderTextOverlayTrack();
        renderTextOverlayPreview();
        renderMusicTrack();
      }
    }

    function selectClip(clipId, seekToTime = null) {
      selectedClipId = clipId;
      if (!selectedClipIds.includes(clipId)) selectedClipIds = [clipId];
      lastMultiSelectAnchorId = clipId;
      selectedTextClipId = null; // chọn video clip → bỏ chọn chữ/logo
      document.querySelectorAll('#videoClipsContainer .timeline-clip-card').forEach(c => {
        c.classList.toggle('active-clip', c.dataset.clipId === clipId);
        c.classList.toggle('multi-selected', c.dataset.clipId !== clipId && selectedClipIds.includes(c.dataset.clipId));
      });
      document.querySelectorAll('#textOverlayTrack .timeline-clip-card, #musicTrack .timeline-clip-card').forEach(c => {
        c.classList.remove('active-clip');
      });
      const clip = videoClipsState.find(c => c.id === clipId);
      if (clip && mainPlayer) {
        const clipSpd = clipSpeedOf(clip);
        const baseSpd = (typeof currentPlaybackSpeed === 'number' && currentPlaybackSpeed > 0) ? currentPlaybackSpeed : 1;
        mainPlayer.playbackRate = Math.abs(clipSpd - 1) > 0.01 ? clipSpd : baseSpd;
        previewClipAudio(clip); // P2: nghe thử âm lượng/mute theo đoạn đang chọn
        if (typeof seekToTime === 'number' && !isNaN(seekToTime)) {
          mainPlayer.currentTime = Math.max(clip.start, Math.min(clip.end, seekToTime));
          updateTimecode();
          updatePlayhead();
          updateScrubberUI();
        } else if (mainPlayer.currentTime < clip.start || mainPlayer.currentTime > clip.end) {
          mainPlayer.currentTime = clip.start;
          updateTimecode();
          updatePlayhead();
          updateScrubberUI();
        }
      }
      updateClipPropsPanel();
      applyClipVisualPreview();
      updateTimelineToolbarStates();
      const tabTp = document.getElementById('tabTextProps');
      const inTitleContext = Boolean(document.body && document.body.dataset && document.body.dataset.studioContext === 'title');
      if (inTitleContext || (tabTp && tabTp.style.display !== 'none')) {
        openClipPropsTab();
      }
    }

    function insertClipAt(srcId, targetId, position = 'before') {
      const srcIdx = videoClipsState.findIndex(c => c.id === srcId);
      const targetIdx0 = videoClipsState.findIndex(c => c.id === targetId);
      if (srcIdx === -1 || targetIdx0 === -1) return;

      pushTimelineHistory('Chèn đổi vị trí đoạn');

      const src = rippleRemoveClipIdx(videoClipsState, srcIdx);
      const target = videoClipsState.find(c => c.id === targetId);
      if (!target) {
        // Trường hợp hiếm: target không còn — trả src về cuối timeline
        rippleInsertClip(videoClipsState, getTimelineSpan(), src);
      } else {
        const insertAt = position === 'after' ? (target.at || 0) + clipDurOf(target) : (target.at || 0);
        rippleInsertClip(videoClipsState, insertAt, src);
      }
      setSingleSelection(src.id);
      const newIdx = videoClipsState.findIndex(c => c.id === src.id);
      renderVideoClipsTrack();

      if (newIdx === 0) {
        showToast('🧲 Đã đưa đoạn video lên ĐẦU VIDEO (HOOK) thành công!');
      } else {
        showToast(`🔀 Đã chèn đoạn video vào vị trí Đoạn ${newIdx + 1}!`);
      }
    }

    function moveClipToHook(clipId) {
      const idx = videoClipsState.findIndex(c => c.id === clipId);
      if (idx === -1) return;
      if (idx === 0 && (videoClipsState[0].at || 0) === 0) {
        showToast('ℹ️ Đoạn này đã nằm ở đầu video (Hook) rồi!');
        return;
      }
      pushTimelineHistory('Đưa đoạn lên đầu làm Hook');
      const moved = rippleRemoveClipIdx(videoClipsState, idx);
      rippleInsertClip(videoClipsState, 0, moved);
      setSingleSelection(moved.id);
      renderVideoClipsTrack();
      const trackContent = document.getElementById('videoClipsTrackContent');
      if (trackContent) trackContent.scrollLeft = 0;
      if (mainPlayer) {
        mainPlayer.currentTime = moved.start;
        updateTimecode();
        updatePlayhead();
      }
      showToast('🧲 Đã đưa đoạn video lên ĐẦU VIDEO (HOOK) mở đầu!');
    }

    function moveSelectedClipToHook() {
      if (!selectedClipId && videoClipsState.length) setSingleSelection(videoClipsState[0].id);
      if (!selectedClipId) return;
      moveClipToHook(selectedClipId);
    }

    function splitCurrentClip() {
      if (!mainPlayer || !videoClipsState || !videoClipsState.length) return;
      const t = mainPlayer.currentTime;

      // Ưu tiên kiểm tra đoạn đang được chọn trước (nếu có nhiều đoạn trùng vùng thời gian do copy/paste)
      let clipIdx = videoClipsState.findIndex(c => c.id === selectedClipId && t > c.start + 0.12 && t < c.end - 0.12);
      if (clipIdx === -1) {
        clipIdx = videoClipsState.findIndex(c => t > c.start + 0.12 && t < c.end - 0.12);
      }

      if (clipIdx === -1) {
        showToast('⚠️ Hãy di chuyển thanh thời gian (Playhead) vào bên trong đoạn video (cách mép ít nhất 0.15s) rồi bấm phím C để cắt!');
        return;
      }

      pushTimelineHistory('Cắt đoạn video');

      const orig = videoClipsState[clipIdx];
      const copiedData = createTimelineClipCopyData(orig);
      if (!copiedData) return;
      const leftDurTl = (orig.reverse ? orig.end - t : t - orig.start) / clipSpeedOf(orig) + (orig.freeze || 0);
      const clip1 = createTimelineClipFromCopy(copiedData);
      const clip2 = createTimelineClipFromCopy(copiedData, [clip1.id]);

      // Keep playback order: a reversed clip consumes the high source range first.
      clip1.start = orig.reverse ? t : orig.start;
      clip1.end = orig.reverse ? orig.end : t;
      clip1.at = orig.at || 0;
      clip1.duration = clip1.end - clip1.start;
      clip1.freeze = orig.freeze || 0;
      delete clip1.trans;

      clip2.start = orig.reverse ? orig.start : t;
      clip2.end = orig.reverse ? t : orig.end;
      clip2.at = (orig.at || 0) + leftDurTl;
      clip2.duration = clip2.end - clip2.start;
      clip2.freeze = 0;
      if (Object.prototype.hasOwnProperty.call(copiedData, 'trans')) {
        clip2.trans = JSON.parse(JSON.stringify(copiedData.trans));
      }

      videoClipsState.splice(clipIdx, 1, clip1, clip2);
      setSingleSelection(clip2.id);
      renderVideoClipsTrack();
      updateTimelineToolbarStates();
      showToast(`✂️ Đã cắt tách đoạn video tại ${formatTime(t)} (Phím C)! Bấm Ctrl+Z để hoàn tác.`);
    }

    function splitClipAtCurrent(clipId) {
      setSingleSelection(clipId);
      splitCurrentClip();
    }

    function duplicateSelectedClip() {
      if (!selectedClipId && videoClipsState.length) setSingleSelection(videoClipsState[0].id);
      if (!selectedClipId) return;
      duplicateClipById(selectedClipId);
    }

    function duplicateClipById(clipId) {
      const idx = videoClipsState.findIndex(c => c.id === clipId);
      if (idx === -1) return;

      pushTimelineHistory('Nhân bản đoạn');

      const orig = videoClipsState[idx];
      const copiedData = createTimelineClipCopyData(orig);
      if (!copiedData) return;
      copiedClipBuffer = {
        clip: copiedData,
        start: copiedData.start,
        end: copiedData.end,
        duration: copiedData.duration,
        timelineDuration: clipDurOf(orig),
        sourceStem: (typeof currentVideo !== 'undefined' && currentVideo && currentVideo.stem) ? String(currentVideo.stem) : '',
        sourceVersion: timelineSourceVersion(),
        sourceIndex: idx + 1
      };
      const newClip = createTimelineClipFromCopy(copiedData);
      rippleInsertClip(videoClipsState, (orig.at || 0) + clipDurOf(orig), newClip);
      setSingleSelection(newClip.id);
      renderVideoClipsTrack();
      updateTimelineToolbarStates();
      showToast(`📋 Đã sao chép & dán đoạn video (${clipDurOf(newClip).toFixed(1)}s)!`);
    }

    function deleteSelectedClip(keepGap = false) {
      const ids = selectedClipIds.length ? [...selectedClipIds] : (selectedClipId ? [selectedClipId] : []);
      deleteClipsByIds(ids, keepGap);
    }

    function deleteClipById(clipId, keepGap = false) {
      // Nếu clip nằm trong một vùng multi-select đang bật: xóa cả nhóm
      const ids = (selectedClipIds.length > 1 && selectedClipIds.includes(clipId)) ? [...selectedClipIds] : [clipId];
      deleteClipsByIds(ids, keepGap);
    }

    function deleteClipsByIds(ids, keepGap) {
      if (!ids || !ids.length || !videoClipsState.length) return;
      if (videoClipsState.length - ids.length < 1) {
        showToast('⚠️ Không thể xóa hết mọi đoạn! Bạn có thể kéo mép 2 đầu để cắt ngắn đoạn này.');
        return;
      }
      pushTimelineHistory(keepGap ? 'Xóa đoạn để trống (Shift+Del)' : 'Xóa đoạn rip-nhịp (Del)');

      const origIndexById = new Map(videoClipsState.map((c, i) => [c.id, i]));
      const removedSet = new Set(ids);
      const removed = [];
      const firstRemovedAt = (() => {
        const c = videoClipsState.find(k => k.id === ids[0]);
        return c ? (c.at || 0) : 0;
      })();
      // Nếu một clip còn sống có transition trỏ vào clip sắp bị xóa, gỡ transition và bù lại khoảng chồng lấn
      const danglingTransCompensation = [];
      videoClipsState.forEach((c, i) => {
        if (!removedSet.has(c.id) && c.trans && i + 1 < videoClipsState.length && removedSet.has(videoClipsState[i + 1].id)) {
          const tdur = Number(c.trans.dur) || 0;
          if (tdur > 0) danglingTransCompensation.push({ afterAt: videoClipsState[i + 1].at || 0, tdur });
          delete c.trans;
        }
      });
      videoClipsState = videoClipsState.filter(c => {
        if (removedSet.has(c.id)) { removed.push(c); return false; }
        return true;
      });
      if (!keepGap) {
        // Rip-nhịp: chụp vị trí trước khi xóa để khi xóa >=2 đoạn cùng lúc không làm lệch ngưỡng dịch
        const origAtMap = new Map(videoClipsState.map(k => [k, k.at || 0]));
        removed.forEach(r => {
          const rDur = clipDurOf(r);
          const rTrans = (r.trans && Number(r.trans.dur)) ? Number(r.trans.dur) : 0;
          const effectiveShift = Math.max(0, rDur - rTrans);
          const re = (r.at || 0) + rDur - rTrans;
          videoClipsState.forEach(k => {
            if ((origAtMap.get(k) || 0) >= re - 1e-6) {
              k.at = Math.max(0, (k.at || 0) - effectiveShift);
            }
          });
        });
        danglingTransCompensation.forEach(({ afterAt, tdur }) => {
          videoClipsState.forEach(k => {
            if ((origAtMap.get(k) || 0) >= afterAt - 1e-6) {
              k.at = Math.max(0, (k.at || 0) + tdur);
            }
          });
        });
      }
      sortClipsByAt(videoClipsState);

      const next = videoClipsState.find(c => (c.at || 0) >= firstRemovedAt - 1e-6) || videoClipsState[videoClipsState.length - 1];
      setSingleSelection(next.id);
      renderVideoClipsTrack();
      showToast(keepGap
        ? `🗑️ Đã xóa ${removed.length} đoạn và GIỮ khoảng trống trên timeline (Shift+Del). Del thường sẽ dồn đoạn về trái.`
        : `🗑️ Đã xóa ${removed.length} đoạn (rip-nhịp). Nhấn Ctrl+Z nếu muốn lấy lại!`);
    }

    function resetVideoClips() {
      if (videoClipsState.length > 0) {
        pushTimelineHistory('Khôi phục gốc');
      }
      const dur = (mainPlayer && !isNaN(mainPlayer.duration) && mainPlayer.duration > 0) ? mainPlayer.duration : 0;
      if (dur > 0) {
        videoClipsState = [{ id: 'clip_' + Date.now(), start: 0, end: dur, at: 0, duration: dur }];
        setSingleSelection(videoClipsState[0].id);
      }
      renderVideoClipsTrack();
      showToast('🔄 Đã khôi phục về 1 đoạn video gốc! (Bấm Ctrl+Z để hoàn tác)');
    }

    function initTrimHandleListeners() {
      const handles = document.querySelectorAll('.clip-trim-handle');
      handles.forEach(h => {
        h.onmousedown = (e) => {
          e.stopPropagation();
          e.preventDefault();
          const handleType = h.dataset.handle;
          const clipId = h.dataset.clipId;
          const clip = videoClipsState.find(c => c.id === clipId);
          if (!clip || !mainPlayer) return;

          pushTimelineHistory('Kéo chỉnh độ dài đoạn');

          const startClientX = e.clientX;
          const initAt = clip.at || 0;
          const initStart = clip.start;
          const initEnd = clip.end;
          const initDur = clipDurOf(clip); // thời lượng TRÊN TIMELINE để kẹp mép kéo
          const srcDur = (mainPlayer && !isNaN(mainPlayer.duration) && mainPlayer.duration > 0) ? mainPlayer.duration : Math.max(initEnd, 10);
          const wasPlaying = !mainPlayer.paused;
          if (wasPlaying) mainPlayer.pause();
          setSingleSelection(clipId);

          // Giới hạn kéo theo hàng xóm (tính cả khoảng chồng lấn transition nếu có) để không đè đoạn kế hoặc giật vỡ transition
          const sorted = [...videoClipsState].sort((a, b) => (a.at || 0) - (b.at || 0));
          const myIdx = sorted.findIndex(c => c.id === clipId);
          const prevClip = myIdx > 0 ? sorted[myIdx - 1] : null;
          const prevTransDur = (prevClip && prevClip.trans && Number(prevClip.trans.dur)) ? Number(prevClip.trans.dur) : 0;
          const curTransDur = (clip.trans && Number(clip.trans.dur)) ? Number(clip.trans.dur) : 0;
          const prevEdge = prevClip ? Math.max(0, (prevClip.at || 0) + clipDurOf(prevClip) - prevTransDur) : 0;
          const nextEdge = myIdx < sorted.length - 1 ? (sorted[myIdx + 1].at || 0) + curTransDur : Infinity;

          let lastPreviewTs = 0;
          const previewTrim = (srcT) => {
            const now = performance.now();
            if (now - lastPreviewTs < 70) return;
            lastPreviewTs = now;
            try {
              mainPlayer.currentTime = Math.max(0, Math.min((mainPlayer.duration || srcT) - 0.05, srcT));
              updateTimecode();
            } catch (err) { /* bỏ qua lỗi seek khi video chưa sẵn sàng */ }
          };

          const onMouseMove = (moveE) => {
            const dt = (moveE.clientX - startClientX) / timelinePxPerSec;
            const spd = clipSpeedOf(clip);
            const initFreeze = clip.freeze || 0;

            if (handleType === 'left') {
              // Mép trái đi theo con trỏ (snap 8px); điểm in trượt theo đúng tỉ lệ speed
              let newAt = snapTimelineTime(initAt + dt, clipId);
              newAt = Math.max(prevEdge, Math.min(initAt + initDur - 0.2, newAt));
              let newStart = initStart + (newAt - initAt) * spd;
              newStart = Math.max(0, Math.min(initEnd - 0.2, newStart));
              clip.start = newStart;
              clip.at = initAt + (newStart - initStart) / spd;
              clip.duration = clip.end - clip.start;
              previewTrim(newStart + 0.02);
            } else if (handleType === 'right') {
              // Mép phải đi theo con trỏ (snap 8px); điểm out trượt theo tỉ lệ speed
              let newRight = snapTimelineTime(initAt + initDur + dt, clipId);
              const maxRight = Math.min(nextEdge, initAt + initFreeze + (srcDur - initStart) / spd);
              newRight = Math.max(initAt + 0.2, Math.min(maxRight, newRight));
              clip.end = Math.max(clip.start + 0.2, Math.min(srcDur, initStart + (newRight - initAt - initFreeze) * spd));
              clip.duration = clip.end - clip.start;
              previewTrim(clip.end - 0.02);
            }
            _tlInteracting = true;
            scheduleTimelineRender(); // P8-opt: gộp render theo khung hình khi kéo
          };

          const onMouseUp = () => {
            window.removeEventListener('mousemove', onMouseMove);
            window.removeEventListener('mouseup', onMouseUp);
            hideSnapGuide();
            // Kiểm tra lại transition liền kề sau khi trim (nếu hở gap hoặc ngắn hơn trans -> gỡ/kẹp gọn & dịch đều)
            const curSorted = [...videoClipsState].sort((a, b) => (a.at || 0) - (b.at || 0));
            const ci = curSorted.findIndex(c => c.id === clipId);
            if (ci > 0 && curSorted[ci - 1].trans) {
              const p = curSorted[ci - 1];
              const pd = Number(p.trans.dur) || 0;
              const gapPrev = (clip.at || 0) - ((p.at || 0) + clipDurOf(p)) + pd;
              const maxP = 0.9 * Math.min(clipDurOf(p), clipDurOf(clip));
              if (Math.abs(gapPrev) > 0.05) {
                delete p.trans;
              } else if (maxP < 0.05) {
                delete p.trans;
                for (let k = ci; k < curSorted.length; k++) {
                  curSorted[k].at = Math.max(0, (curSorted[k].at || 0) + pd);
                }
              } else if (pd > maxP) {
                const clamped = +maxP.toFixed(3);
                p.trans.dur = clamped;
                const shift = pd - clamped;
                for (let k = ci; k < curSorted.length; k++) {
                  curSorted[k].at = Math.max(0, (curSorted[k].at || 0) + shift);
                }
              }
            }
            if (ci >= 0 && ci < curSorted.length - 1 && clip.trans) {
              const n = curSorted[ci + 1];
              const cd = Number(clip.trans.dur) || 0;
              const gapNext = (n.at || 0) - ((clip.at || 0) + clipDurOf(clip)) + cd;
              const maxN = 0.9 * Math.min(clipDurOf(clip), clipDurOf(n));
              if (Math.abs(gapNext) > 0.05) {
                delete clip.trans;
              } else if (maxN < 0.05) {
                delete clip.trans;
                for (let k = ci + 1; k < curSorted.length; k++) {
                  curSorted[k].at = Math.max(0, (curSorted[k].at || 0) + cd);
                }
              } else if (cd > maxN) {
                const clamped = +maxN.toFixed(3);
                clip.trans.dur = clamped;
                const shift = cd - clamped;
                for (let k = ci + 1; k < curSorted.length; k++) {
                  curSorted[k].at = Math.max(0, (curSorted[k].at || 0) + shift);
                }
              }
            }
            if (wasPlaying) mainPlayer.play().catch(() => {});
            _tlInteracting = false;
            renderVideoClipsTrack();
            showToast(`✂️ Đã chỉnh độ dài đoạn: ${formatTime(clip.start)} - ${formatTime(clip.end)} (Ctrl+Z để hoàn tác)`);
          };

          window.addEventListener('mousemove', onMouseMove);
          window.addEventListener('mouseup', onMouseUp);
        };
      });
    }

    let _freezePreviewTimer = null;
    let _freezePreviewClipId = null;
    let _freezePreviewCompletedClipId = null;
    let _freezePauseIssued = false;
    let _freezeSeekIssued = false;
    let _freezeExpectedSeekTime = null;
    let _freezePreviewGeneration = 0;
    let _freezePreviewListenersBound = false;

    function cancelTimelineFreezePreview(preserveCompletion = false) {
      _freezePreviewGeneration += 1;
      if (_freezePreviewTimer) clearTimeout(_freezePreviewTimer);
      _freezePreviewTimer = null;
      _freezePreviewClipId = null;
      if (!preserveCompletion) _freezePreviewCompletedClipId = null;
      _freezePauseIssued = false;
      _freezeSeekIssued = false;
      _freezeExpectedSeekTime = null;
    }

    function bindTimelineFreezePreviewEvents() {
      if (_freezePreviewListenersBound || !mainPlayer || typeof mainPlayer.addEventListener !== 'function') return;
      _freezePreviewListenersBound = true;
      mainPlayer.addEventListener('play', () => {
        // An explicit user play during the hold cancels the scheduled resume
        // and counts as having consumed this clip's freeze interval.
        if (_freezePreviewTimer) {
          _freezePreviewCompletedClipId = _freezePreviewClipId;
          cancelTimelineFreezePreview(true);
        }
      });
      mainPlayer.addEventListener('pause', () => {
        if (_freezePreviewTimer && !_freezePauseIssued) cancelTimelineFreezePreview();
      });
      mainPlayer.addEventListener('seeking', () => {
        if (!_freezePreviewTimer) return;
        const now = Number(mainPlayer && mainPlayer.currentTime) || 0;
        if (_freezeSeekIssued && _freezeExpectedSeekTime !== null && Math.abs(now - _freezeExpectedSeekTime) <= 0.05) {
          _freezeSeekIssued = false;
          _freezeExpectedSeekTime = null;
          return;
        }
        cancelTimelineFreezePreview();
      });
      mainPlayer.addEventListener('loadedmetadata', () => cancelTimelineFreezePreview());
    }

    function holdTimelineFreezeFrame(clip) {
      const freeze = clip && Number(clip.freeze);
      if (!clip || !Number.isFinite(freeze) || freeze <= 0) return false;
      const t = Number(mainPlayer && mainPlayer.currentTime) || 0;
      if (_freezePreviewCompletedClipId === clip.id) {
        if (t <= (Number(clip.start) || 0) + 0.08) return false;
        _freezePreviewCompletedClipId = null;
      }
      if (t > (Number(clip.start) || 0) + 0.08) {
        if (_freezePreviewClipId === clip.id) cancelTimelineFreezePreview();
        return false;
      }
      if (_freezePreviewClipId === clip.id && _freezePreviewTimer) return true;
      bindTimelineFreezePreviewEvents();
      cancelTimelineFreezePreview();
      const generation = _freezePreviewGeneration;
      const sourceKey = String((mainPlayer && mainPlayer.currentSrc) || (mainPlayer && mainPlayer.src) || '') + '|' + String(currentVideo && currentVideo.stem || '') + '|' + timelineSourceVersion();
      _freezePreviewClipId = clip.id;
      selectedClipId = clip.id;
      try {
        _freezePauseIssued = true;
        mainPlayer.pause();
        _freezeSeekIssued = true;
        _freezeExpectedSeekTime = clip.reverse
          ? Math.max(Number(clip.start) || 0, (Number(clip.end) || 0) - 1 / 30)
          : (Number(clip.start) || 0);
        mainPlayer.currentTime = _freezeExpectedSeekTime;
      } catch (err) { /* media may not be seekable yet */ }
      // The seek event is asynchronous in browsers. Keep the one internal seek
      // marker until a later seek away from the held frame occurs.
      _freezePreviewTimer = setTimeout(() => {
        _freezePreviewTimer = null;
        const currentKey = String((mainPlayer && mainPlayer.currentSrc) || (mainPlayer && mainPlayer.src) || '') + '|' + String(currentVideo && currentVideo.stem || '') + '|' + timelineSourceVersion();
        const stillSameSource = currentKey === sourceKey;
        const stillSameIntent = _freezePreviewGeneration === generation && _freezePreviewClipId === clip.id && selectedClipId === clip.id;
        const stillAtHeldFrame = mainPlayer && Math.abs((Number(mainPlayer.currentTime) || 0) - (Number(clip.start) || 0)) <= 0.08;
        _freezePreviewClipId = null;
        _freezePreviewCompletedClipId = clip.id;
        _freezePauseIssued = false;
        _freezeSeekIssued = false;
        if (stillSameSource && stillSameIntent && stillAtHeldFrame && mainPlayer.paused) mainPlayer.play().catch(() => {});
      }, Math.max(0, freeze * 1000));
      _freezePauseIssued = false;
      return true;
    }

    function handleSmartTimelinePlayback() {
      if (!mainPlayer || mainPlayer.paused || isHandlingSmartPlay) return;
      if (!videoClipsState || !videoClipsState.length) return;

      const t = mainPlayer.currentTime;
      if (videoClipsState.length === 1) {
        const only = videoClipsState[0];
        const spd = clipSpeedOf(only);
        const baseSpd = (typeof currentPlaybackSpeed === 'number' && currentPlaybackSpeed > 0) ? currentPlaybackSpeed : 1;
        const targetRate = Math.abs(spd - 1) > 0.01 ? spd : baseSpd;
        if (Math.abs((mainPlayer.playbackRate || 1) - targetRate) > 0.03) {
          mainPlayer.playbackRate = targetRate;
        }
        previewClipAudio(only);
        if (holdTimelineFreezeFrame(only)) return;
        if (only.start > 0.05 && t < only.start - 0.05) {
          mainPlayer.currentTime = only.start;
        } else if (mainPlayer.duration && only.end < mainPlayer.duration - 0.08 && t >= only.end - 0.04) {
          mainPlayer.pause();
          mainPlayer.currentTime = Math.max(only.start, only.end - 0.02);
        }
        return;
      }

      let currIdx = videoClipsState.findIndex(c => c.id === selectedClipId && t >= c.start && t < c.end - 0.08);
      if (currIdx === -1) {
        currIdx = videoClipsState.findIndex(c => t >= c.start && t < c.end - 0.08);
      }

      if (currIdx !== -1) {
        const activeClip = videoClipsState[currIdx];
        if (holdTimelineFreezeFrame(activeClip)) return;
        const clipSpd = clipSpeedOf(activeClip);
        const baseSpd = (typeof currentPlaybackSpeed === 'number' && currentPlaybackSpeed > 0) ? currentPlaybackSpeed : 1;
        const targetRate = Math.abs(clipSpd - 1) > 0.01 ? clipSpd : baseSpd;
        if (Math.abs((mainPlayer.playbackRate || 1) - targetRate) > 0.03) {
          mainPlayer.playbackRate = targetRate;
        }
        previewClipAudio(activeClip);
        if (selectedClipId !== activeClip.id) {
          selectedClipId = activeClip.id;
          document.querySelectorAll('#videoClipsContainer .timeline-clip-card').forEach(c => {
            c.classList.toggle('active-clip', c.dataset.clipId === selectedClipId);
          });
          updateClipPropsPanel();
          applyClipVisualPreview();
        }
      } else {
        // Player chạy hết clip hiện tại: nhảy sang clip tiếp theo hoặc dừng ở cuối timeline chuẩn CapCut
        let activeIdx = videoClipsState.findIndex(c => c.id === selectedClipId);
        if (activeIdx === -1) activeIdx = 0;

        if (activeIdx + 1 >= videoClipsState.length) {
          const lastClip = videoClipsState[videoClipsState.length - 1];
          mainPlayer.pause();
          if (lastClip) {
            mainPlayer.currentTime = Math.max(lastClip.start, lastClip.end - 0.02);
          }
          return;
        }

        const nextIdx = activeIdx + 1;
        isHandlingSmartPlay = true;
        selectedClipId = videoClipsState[nextIdx].id;
        mainPlayer.currentTime = videoClipsState[nextIdx].start;
        mainPlayer.playbackRate = clipSpeedOf(videoClipsState[nextIdx]); // preview đúng tốc độ clip (P2)
        previewClipAudio(videoClipsState[nextIdx]);
        warmPreloadForNextClip(nextIdx); // P6.2: làm ấm buffer vùng clip kế

        document.querySelectorAll('#videoClipsContainer .timeline-clip-card').forEach(c => {
          c.classList.toggle('active-clip', c.dataset.clipId === selectedClipId);
        });
        updateClipPropsPanel();
        applyClipVisualPreview();

        setTimeout(() => { isHandlingSmartPlay = false; }, 90);
      }
    }

    // ===== P6.3: RENDER NỀN — payload dùng chung + poll tiến độ + huỷ =====
    let _activeRenderJobId = null;
    let _timelineCancelRequestedJobId = null;
    let _timelineApplyOutcome = 'idle';

    function setTimelineApplyOutcome(value) {
      _timelineApplyOutcome = value;
      if (typeof window !== 'undefined') window.timelineApplyOutcome = value;
    }

    const RENDER_TOKEN_HEADERS = () => ({
      'Content-Type': 'application/json',
      'X-Local-Control-Token': (typeof CONTROL_PLANE_TOKEN !== 'undefined' ? CONTROL_PLANE_TOKEN : '__REPLACE_TOKEN__'),
      'X-Dashboard-Input': '1'
    });

    function timelineCanvasExportFrame(options = null) {
      if (options && options.preserveSourceFrame) return null;
      let ratio = null;
      if (typeof canvasSettings !== 'undefined' && canvasSettings) ratio = canvasSettings.aspect_ratio;
      if (!ratio) ratio = (document.getElementById('exportFrameSel') || {}).value || '9:16';
      ratio = String(ratio).toLowerCase();
      if (ratio === 'original' || ratio === 'source' || ratio === 'auto') return null;
      if (ratio === '1:1') return { w: 1080, h: 1080 };
      if (ratio === '16:9') return { w: 1920, h: 1080 };
      if (ratio === '4:5') return { w: 1080, h: 1350 };
      return { w: 1080, h: 1920 };
    }

    function buildTimelineRenderPayload(options = null) {
      const toolbarVocalMode = (typeof currentVocalIsolationMode !== 'undefined' ? currentVocalIsolationMode : 'full');
      const hasVocalOverride = Boolean(options && typeof options.vocalMode === 'string' && options.vocalMode.trim());
      const globalVocalMode = hasVocalOverride ? options.vocalMode.trim().toLowerCase() : toolbarVocalMode;
      const effectiveTtsMix = (options && typeof options.ttsMix === 'boolean')
        ? options.ttsMix
        : Boolean(typeof manualTtsState !== 'undefined' && manualTtsState && manualTtsState.active);
      const projAudioFilters = getTimelineAudioFilters();
      return {
        stem: currentVideo.stem,
        vocal_mode: globalVocalMode,
        clips: videoClipsState.map(c => {
          const clipVocal = (hasVocalOverride && (!c.vocal_mode || c.vocal_mode === toolbarVocalMode))
            ? globalVocalMode
            : (c.vocal_mode || globalVocalMode);
          return {
            start: parseFloat(c.start.toFixed(3)),
            end: parseFloat(c.end.toFixed(3)),
            at: parseFloat((c.at || 0).toFixed(3)), // P4: vị trí timeline — backend map text/nhạc theo đây
            // P2: gửi kèm thuộc tính clip cho backend dựng filter
            speed: clipSpeedOf(c),
            volume: (typeof c.volume === 'number') ? parseFloat(c.volume.toFixed(3)) : 1,
            muted: !!c.muted,
            keepPitch: c.keepPitch !== false,
            fadeIn: parseFloat((c.fadeIn || 0).toFixed(3)),
            fadeOut: parseFloat((c.fadeOut || 0).toFixed(3)),
            vocal_mode: clipVocal,
            crop: c.crop || null,
            rotate: c.rotate || 0,
            flipH: !!c.flipH,
            flipV: !!c.flipV,
            reverse: !!c.reverse,
            freeze: parseFloat((c.freeze || 0).toFixed(3)),
            detachAudio: !!c.detachAudio,
            // P4: chuyển cảnh + filter màu
            trans: c.trans ? { type: c.trans.type, dur: +(+(c.trans.dur) || 0.5).toFixed(3) } : null,
            fx: c.fx ? {
              brightness: +(c.fx.brightness || 0).toFixed(3),
              contrast: +((c.fx.contrast === undefined ? 1 : c.fx.contrast)).toFixed(3),
              saturation: +((c.fx.saturation === undefined ? 1 : c.fx.saturation)).toFixed(3),
              temperature: +(c.fx.temperature || 0).toFixed(3),
              blur: +(c.fx.blur || 0).toFixed(2),
              vignette: !!c.fx.vignette
            } : null
          };
        }),
        // P3: chữ tự do + logo/overlay (at/dur theo timeline — backend tự map về file xuất)
        text_clips: (getTextTrack()?.clips || []).map(c => ({
          id: c.id,
          ...(c.kind ? { kind: c.kind } : {}),
          text: c.text || '',
          at: +(c.at || 0).toFixed(3),
          dur: +(c.dur || 3).toFixed(3),
          pos: { x: +(c.pos?.x ?? 0.5).toFixed(4), y: +(c.pos?.y ?? 0.8).toFixed(4) },
          boxWidthPct: +(c.boxWidthPct ?? 0.88).toFixed(3),
          ...(c.boxWidthLocked !== undefined ? { boxWidthLocked: !!c.boxWidthLocked } : {}),
          style: {
            fontSize: c.style?.fontSize || 64,
            color: c.style?.color || '#FFFFFF',
            outlineColor: c.style?.outlineColor || '#000000',
            outlineWidth: c.style?.outlineWidth === undefined ? 3 : c.style.outlineWidth,
            bgOpacity: c.style?.bgOpacity || 0,
            bold: !!c.style?.bold
          },
          animIn: c.animIn || 'none',
          animOut: c.animOut || 'none',
          ...(isTitleFrameClip(c) ? {
            titleFrame: {
              ...(c.titleFrame || {}),
              background: String(c.titleFrame?.background || '#000000').toUpperCase() === '#FFFFFF' ? '#FFFFFF' : '#000000',
              heightPct: titleFrameClamp(c.titleFrame?.heightPct, 0.04, 0.6, 0.14),
              hideSubtitles: c.titleFrame?.hideSubtitles !== false
            }
          } : {})
        })),
        overlay_clips: (getOverlayTrack()?.clips || []).map(c => ({
          id: c.id,
          src: c.src || '',
          at: +(c.at || 0).toFixed(3),
          dur: +(c.dur || 3).toFixed(3),
          pos: { x: +(c.pos?.x ?? 0.5).toFixed(4), y: +(c.pos?.y ?? 0.85).toFixed(4) },
          scale: c.scale === undefined ? 1 : c.scale,
          opacity: c.opacity === undefined ? 1 : c.opacity
        })),
        // P5: nhạc/SFX trộn lên audio nền (volume/fade/ducking/srcStart từng clip)
        audio_clips: (getMusicTrack()?.clips || []).map(c => ({
          id: c.id,
          src: c.src || '',
          at: +(c.at || 0).toFixed(3),
          dur: +(c.dur || 3).toFixed(3),
          srcStart: +Math.max(0, Number(c.srcStart ?? c.offset ?? 0) || 0).toFixed(3),
          volume: (typeof c.volume === 'number') ? +c.volume.toFixed(3) : 1,
          fadeIn: parseFloat((c.fadeIn || 0).toFixed(3)),
          fadeOut: parseFloat((c.fadeOut || 0).toFixed(3)),
          muted: !!c.muted,
          duck: !!c.duck
        })),
        ...(hasActiveTimelineAudioFilters(projAudioFilters) ? { audio_filters: projAudioFilters } : {}),
        // P6.2: canvas preset; original/preserveSourceFrame keeps source dimensions.
        export_frame: timelineCanvasExportFrame(options),
        tts_mix: effectiveTtsMix,
        target_version: currentVideoVersion || 'final'
      };
    }

    function handleApplyEditsSuccess(data, submittedStem, options = null) {
      // Render nền chạy tiếp khi người dùng đã chọn video khác → không được đè player/project hiện tại
      if (submittedStem && (!currentVideo || currentVideo.stem !== submittedStem)) {
        showToast(`🎉 Đã render xong cho "${submittedStem}" — video này đang không mở nên không tự cập nhật trình xem.`);
        renderMediaList();
        return;
      }
      _proxyActiveStem = null;
      _proxyRequestedStem = null;
      const preserveExportModal = Boolean(options && options.preserveExportModalControls);
      const exportModalEl = document.getElementById('exportModal');
      const exportModalOpen = Boolean(exportModalEl && exportModalEl.style && exportModalEl.style.display === 'flex');
      const skipAutoPlay = Boolean((options && options.skipAutoPlay) || exportModalOpen);

      if (typeof manualTtsState !== 'undefined' && manualTtsState && manualTtsState.active) {
        manualTtsState.active = false;
        if (!preserveExportModal) {
          const chkMix = document.getElementById('chkTtsMix');
          if (chkMix) chkMix.checked = false;
        }
        if (typeof updateManualTtsUI === 'function') updateManualTtsUI();
      }
      if (typeof currentVocalIsolationMode !== 'undefined' && currentVocalIsolationMode !== 'full') {
        currentVocalIsolationMode = 'full';
        if (typeof updateVocalUI === 'function') updateVocalUI();
      }
      if (typeof syncVocalPlayer === 'function') syncVocalPlayer();
      showToast(`🎉 ${data.message || 'Đã ghép video thành công!'}`);
      // Reload player with newly concatenated video
      if (data.video_url && mainPlayer) {
        // The rendered file is now the active FINAL source. Set this before
        // loadedmetadata/saveFresh so a repeated apply cannot target raw again.
        if (typeof currentVideoVersion !== 'undefined') currentVideoVersion = 'final';
        cancelTimelineFreezePreview();
        currentVideo.has_final = true;
        if (currentVideoData) {
          currentVideoData.has_final = true;
          currentVideoData.has_timeline_render = true;
          currentVideoData.final_video_url = data.final_video_url || data.video_url;
          if (typeof updateVersionButtonsState === 'function') updateVersionButtonsState(currentVideoData);
          currentVideoData.video_url = data.video_url;
        }
        window._pendingSaveFreshAfterApply = true;
        mainPlayer.src = data.video_url;
        mainPlayer.load();
        if (typeof bgBlurVideo !== 'undefined' && bgBlurVideo) {
          bgBlurVideo.src = data.video_url;
          bgBlurVideo.load();
        }
        if (!skipAutoPlay) {
          mainPlayer.play().catch(() => {});
        }
      }
      if (Array.isArray(data.subtitles)) {
        // Rendered subtitles belong to FINAL (including empty [] when all caption segments were cut out).
        if (typeof window !== 'undefined') {
          window._timelineFinalSubtitles = data.subtitles;
        }
        currentSubtitles = data.subtitles;
        if (typeof renderSubtitlesTimeline === 'function') renderSubtitlesTimeline();
        if (typeof updateSubtitlesOverlay === 'function') updateSubtitlesOverlay();
      }
      setTimeout(() => {
        // Fallback nếu loadedmetadata chưa kịp kích hoạt saveFresh hoặc bị cache
        if (!window._pendingSaveFreshAfterApply) return;
        if (submittedStem && (!currentVideo || currentVideo.stem !== submittedStem)) return;
        if (mainPlayer && mainPlayer.duration > 0) {
          window._pendingSaveFreshAfterApply = false;
          initVideoClipsForCurrentVideo(true, { saveFresh: true }); // P6.1: ghi đè project.json bằng video thành phẩm mới
          renderMediaList();
        }
      }, 1500);
    }

    async function applyTimelineEditsSync(payload, options = null) {
      try {
        const res = await fetch('/api/workflow/timeline/apply-edits', {
          method: 'POST',
          headers: RENDER_TOKEN_HEADERS(),
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (res.ok && (data.status === 'ok' || data.success)) {
          handleApplyEditsSuccess(data, payload.stem, options);
          return true;
        }
        showToast(`❌ Lỗi cắt ghép video: ${data.detail || 'Thất bại'}`);
        return false;
      } catch (err) {
        console.error('Lỗi cắt ghép video đồng bộ:', err);
        showToast('❌ Lỗi kết nối khi cắt ghép video.');
        return false;
      }
    }

    async function applyTimelineEditsToServer(options = null) {
      setTimelineApplyOutcome('pending');
      if (!currentVideo || !currentVideo.stem) {
        showToast('⚠️ Vui lòng chọn một video trước!');
        setTimelineApplyOutcome('error');
        return false;
      }
      if (!videoClipsState || !videoClipsState.length) {
        showToast('⚠️ Không có đoạn video nào để ghép!');
        setTimelineApplyOutcome('error');
        return false;
      }

      const btn = document.getElementById('btnApplyTimelineEdits');

      // P6.3: đang có job render → bấm lần nữa = HUỶ
      if (_activeRenderJobId) {
        const jobId = _activeRenderJobId;
        _timelineCancelRequestedJobId = jobId;
        if (btn) {
          btn.disabled = true;
          btn.innerText = '⏳ Đang huỷ...';
        }
        try {
          await fetch('/api/workflow/timeline/render-cancel', {
            method: 'POST',
            headers: RENDER_TOKEN_HEADERS(),
            body: JSON.stringify({ job_id: jobId })
          });
          showToast('⏹️ Đã gửi yêu cầu huỷ render...');
        } catch (err) { /* bỏ qua lỗi mạng */ }
        setTimelineApplyOutcome('cancelled');
        return false;
      }

      if (typeof flushPendingSubtitleSave === 'function') {
        await flushPendingSubtitleSave();
      }
      // Preserve the source-version project before rendering (media-flow also
      // calls prepareTimelineVideoSwitch, but this guard covers direct clicks).
      // Always enqueue a snapshot: a clean UI may still have a save in flight.
      if (currentVideo && currentVideo.stem && videoClipsState.length) await saveTimelineProjectNow(true);
      const payload = buildTimelineRenderPayload(options || {});
      if (btn) {
        btn.disabled = true;
        btn.innerText = '⏳ Đang gửi job...';
      }
      showToast(`🎬 Đang tạo job render nền cho ${videoClipsState.length} đoạn video...`);

      try {
        const res = await fetch('/api/workflow/timeline/apply-edits-async', {
          method: 'POST',
          headers: RENDER_TOKEN_HEADERS(),
          body: JSON.stringify(payload)
        });
        if (res.status === 404) {
          // backend cũ chưa có P6.3 → fallback render đồng bộ
          const ok = await applyTimelineEditsSync(payload, options);
          setTimelineApplyOutcome(ok ? 'success' : 'error');
          return ok;
        }
        const data = await res.json();
        if (!res.ok || !data.job_id) {
          showToast(`❌ ${data.detail || 'Không tạo được job render'}`);
          setTimelineApplyOutcome('error');
          return false;
        }
        _activeRenderJobId = data.job_id;
        _timelineCancelRequestedJobId = null;
        // Mở lại nút ngay sau khi đã có job_id để người dùng có thể bấm HUỶ render
        if (btn) {
          btn.disabled = false;
          btn.innerText = '⏳ Trong hàng đợi GPU... (bấm để huỷ)';
        }

        // Poll tiến độ tới khi xong / lỗi / huỷ
        while (_activeRenderJobId) {
          await new Promise(r => setTimeout(r, 800));
          const pollJobId = _activeRenderJobId;
          const sres = await fetch(`/api/workflow/timeline/render-status?job_id=${encodeURIComponent(pollJobId)}`);
          if (!sres.ok) throw new Error('Mất kết nối tới job render');
          const st = await sres.json();
          if (btn) btn.innerText = `⏳ ${st.progress || 0}% — ${st.stage || 'Đang xử lý'} (bấm để huỷ)`;
          if (st.status === 'done') {
            _activeRenderJobId = null;
            handleApplyEditsSuccess(st.result || {}, payload.stem, options);
            setTimelineApplyOutcome('success');
            return true;
          }
          if (st.status === 'error') {
            _activeRenderJobId = null;
            showToast(`❌ Lỗi render: ${st.stage || st.error || 'Thất bại'}`);
            setTimelineApplyOutcome('error');
            return false;
          }
          if (st.status === 'cancelled' || _timelineCancelRequestedJobId === pollJobId) {
            _activeRenderJobId = null;
            showToast('⏹️ Đã huỷ render');
            setTimelineApplyOutcome('cancelled');
            return false;
          }
        }
        setTimelineApplyOutcome('cancelled');
        return false;
      } catch (err) {
        console.error('Lỗi cắt ghép video:', err);
        showToast('❌ Lỗi kết nối khi gửi yêu cầu cắt ghép video.');
        setTimelineApplyOutcome('error');
        return false;
      } finally {
        _activeRenderJobId = null;
        if (btn) {
          btn.disabled = false;
          btn.innerText = (btn.dataset && btn.dataset.defaultLabel) ? btn.dataset.defaultLabel : 'Lưu bản cắt';
        }
      }
    }

    if (typeof window !== 'undefined') window.applyTimelineEditsToServer = applyTimelineEditsToServer;

    // ===== P7: TÍCH HỢP CONCAT (tiến trình ngoài — AGPL) =====
    async function openInConcat() {
      if (!currentVideo || !currentVideo.stem) {
        showToast('⚠️ Vui lòng chọn một video trước!');
        return;
      }
      try {
        const res = await fetch('/api/workflow/concat/open', {
          method: 'POST',
          headers: RENDER_TOKEN_HEADERS(),
          body: JSON.stringify({ stem: currentVideo.stem })
        });
        const data = await res.json();
        if (res.ok) {
          showToast('🧩 Đã mở Concat với thư mục project của video này!');
        } else {
          showToast('❌ ' + (data.detail || 'Lỗi mở Concat'));
        }
      } catch (err) {
        showToast('❌ Lỗi kết nối khi mở Concat');
      }
    }

    async function importConcatFile(input) {
      const f = input.files && input.files[0];
      input.value = '';
      if (!f) return;
      if (!currentVideo || !currentVideo.stem) {
        showToast('⚠️ Chọn một video trước (để đặt tên import theo video đang làm)!');
        return;
      }
      const fd = new FormData();
      fd.append('stem', currentVideo.stem);
      fd.append('file', f, f.name);
      showToast('📥 Đang nhập file từ Concat vào thư viện...');
      try {
        const res = await fetch('/api/workflow/concat/import', {
          method: 'POST',
          headers: {
            'X-Local-Control-Token': (typeof CONTROL_PLANE_TOKEN !== 'undefined' ? CONTROL_PLANE_TOKEN : '__REPLACE_TOKEN__'),
            'X-Dashboard-Input': '1'
          },
          body: fd
        });
        const data = await res.json();
        if (res.ok) {
          showToast(`📥 Đã nhập ${data.filename} (${data.size_mb}MB) vào thư viện!`);
          if (typeof renderMediaList === 'function') renderMediaList();
        } else {
          showToast('❌ ' + (data.detail || 'Lỗi nhập file'));
        }
      } catch (err) {
        showToast('❌ Lỗi kết nối khi nhập file');
      }
    }

    // ===== P6.2: PROXY 540p + PRELOAD CLIP KẾ + AUTO-CUT SILENCE =====
    let _proxyActiveStem = null;
    let _proxyRequestedStem = null;

    async function maybeSwitchToProxy() {
      try {
        if (!currentVideo || !currentVideo.stem || currentVideo.is_local) return;
        if (mainPlayer && String(mainPlayer.src || '').startsWith('blob:')) return;
        const ver = (currentVideoVersion === 'raw' || currentVideoVersion === 'input') ? 'raw' : 'final';
        const proxyTag = 'proxy_' + ver;
        if (_proxyActiveStem === (currentVideo.stem + '|' + ver) && (mainPlayer.src || '').indexOf(proxyTag) >= 0) return;
        const reqKey = currentVideo.stem + '|' + ver;
        _proxyRequestedStem = reqKey;
        const res = await fetch('/api/workflow/proxy/generate', {
          method: 'POST',
          headers: RENDER_TOKEN_HEADERS(),
          body: JSON.stringify({ stem: currentVideo.stem, version: ver })
        });
        const data = await res.json();
        if (!res.ok || !data.url) return;
        const curVerNow = (currentVideoVersion === 'raw' || currentVideoVersion === 'input') ? 'raw' : 'final';
        if (!currentVideo || (currentVideo.stem + '|' + curVerNow) !== reqKey) return;
        if (data.ready) {
          swapMainToProxy(data.url, reqKey);
          return;
        }
        // Poll chờ proxy (tối đa ~60s, 2s/lần) — không chặn thao tác
        for (let i = 0; i < 30; i++) {
          await new Promise(r => setTimeout(r, 2000));
          const curVer = (currentVideoVersion === 'raw' || currentVideoVersion === 'input') ? 'raw' : 'final';
          if (!currentVideo || (currentVideo.stem + '|' + curVer) !== _proxyRequestedStem) return;
          const sres = await fetch(`/api/workflow/proxy/status?stem=${encodeURIComponent(currentVideo.stem)}&version=${encodeURIComponent(ver)}`);
          const st = await sres.json();
          if (st.ready) { swapMainToProxy(st.url, reqKey); return; }
        }
      } catch (err) { /* preview vẫn chạy bản full nếu proxy lỗi */ }
    }

    function swapMainToProxy(url, reqKey) {
      if (!mainPlayer || !url) return;
      const curVer = (currentVideoVersion === 'raw' || currentVideoVersion === 'input') ? 'raw' : 'final';
      if (reqKey && (!currentVideo || (currentVideo.stem + '|' + curVer) !== reqKey)) return;
      // Không cắt ngang giữa lúc video đang phát (tránh giật/lag); đợi lúc tạm dừng mới hoán đổi mượt
      if (!mainPlayer.paused) {
        mainPlayer.addEventListener('pause', () => swapMainToProxy(url, reqKey), { once: true });
        return;
      }
      const t = mainPlayer.currentTime || 0;
      window._skipNextLoadedMetaInit = true;
      mainPlayer.addEventListener('loadedmetadata', () => {
        if (t > 0.05 && t < (mainPlayer.duration || 0)) {
          try { mainPlayer.currentTime = t; } catch (e) {}
        }
        if (typeof applyCanvasVisuals === 'function') applyCanvasVisuals();
      }, { once: true });
      mainPlayer.src = url;
      mainPlayer.load();
      _proxyActiveStem = reqKey || (currentVideo ? currentVideo.stem : null);
      _proxyRequestedStem = _proxyActiveStem;
      showToast('🪶 Đã chuyển sang proxy 540p cho tua cắt mượt (xuất video vẫn dùng bản gốc full)');
    }

    let _pendingSilencePreview = null;

    function _readSilenceOptions(opts = null) {
      const o = (opts && typeof opts === 'object') ? opts : {};
      const noiseEl = document.getElementById('silenceNoiseDb');
      const minEl = document.getElementById('silenceMinSec');
      const padEl = document.getElementById('silencePaddingSec');
      const rawNoise = o.noise_db !== undefined ? o.noise_db : (noiseEl ? parseFloat(noiseEl.value) : -35.0);
      const rawMin = o.min_silence_sec !== undefined ? o.min_silence_sec : (minEl ? parseFloat(minEl.value) : 0.65);
      const rawPad = o.padding_sec !== undefined ? o.padding_sec : (padEl ? parseFloat(padEl.value) : 0.08);
      return {
        noise_db: Number.isFinite(Number(rawNoise)) ? Math.max(-60, Math.min(-15, Number(rawNoise))) : -35.0,
        min_silence_sec: Number.isFinite(Number(rawMin)) ? Math.max(0.25, Math.min(5.0, Number(rawMin))) : 0.65,
        padding_sec: Number.isFinite(Number(rawPad)) ? Math.max(0.0, Math.min(0.3, Number(rawPad))) : 0.08,
        preview: Boolean(o.preview),
        skipConfirm: Boolean(o.skipConfirm),
      };
    }

    function applyPendingSilenceCut() {
      const p = _pendingSilencePreview;
      if (!p || !p.data || !Array.isArray(p.data.active_clips) || !p.data.active_clips.length) {
        showToast('⚠️ Chưa có bản xem trước khoảng lặng hợp lệ để áp dụng.');
        return false;
      }
      const activeVersion = (currentVideoVersion === 'raw' || currentVideoVersion === 'input') ? 'raw' : 'final';
      if (!currentVideo || currentVideo.stem !== p.stem || activeVersion !== p.version || _timelineProjectRevision !== p.revision) {
        _pendingSilencePreview = null;
        showToast('ℹ️ Timeline đã thay đổi; vui lòng quét lại khoảng lặng trước khi áp dụng.');
        return false;
      }
      const data = p.data;
      _pendingSilencePreview = null;
      pushTimelineHistory('Tự động cắt khoảng lặng');
      videoClipsState = data.active_clips;
      if (videoClipsState.length > 0) {
        setSingleSelection(videoClipsState[0].id);
      }
      markTimelineProjectDirty();
      renderVideoClipsTrack();
      updateTimelineToolbarStates();
      const previewEl = document.getElementById('silencePreviewResult');
      if (previewEl) previewEl.style.display = 'none';
      showToast(`✂️ Đã tự động cắt ${data.silence_count} khoảng lặng (tiết kiệm ${data.removed_seconds}s → còn ${data.active_clips.length} đoạn)!`);
      return true;
    }

    async function previewTimelineSilences(opts = null) {
      return autoCutTimelineSilences({ ...(opts || {}), preview: true });
    }

    async function autoCutTimelineSilences(opts = null) {
      try {
        if (!currentVideo || !currentVideo.stem) {
          showToast('⚠️ Vui lòng chọn một video trước khi cắt khoảng lặng');
          return null;
        }
        const cfg = _readSilenceOptions(opts);
        const ver = (currentVideoVersion === 'raw' || currentVideoVersion === 'input') ? 'raw' : 'final';
        const requestedStem = currentVideo.stem;
        const requestedRevision = _timelineProjectRevision;
        showToast(cfg.preview
          ? `🔍 Đang quét thử khoảng lặng (${cfg.noise_db}dB, ≥${cfg.min_silence_sec}s)...`
          : '🔍 Đang quét và phát hiện các khoảng lặng trong video...');
        const res = await fetch('/api/workflow/timeline/detect-silences', {
          method: 'POST',
          headers: RENDER_TOKEN_HEADERS(),
          body: JSON.stringify({
            stem: currentVideo.stem,
            version: ver,
            min_silence_sec: cfg.min_silence_sec,
            noise_db: cfg.noise_db,
            padding_sec: cfg.padding_sec,
            preview: cfg.preview,
          })
        });
        const data = await res.json();
        const activeVersion = (currentVideoVersion === 'raw' || currentVideoVersion === 'input') ? 'raw' : 'final';
        if (!currentVideo || currentVideo.stem !== requestedStem || activeVersion !== ver || _timelineProjectRevision !== requestedRevision) {
          showToast('ℹ️ Timeline đã thay đổi; giữ nguyên chỉnh sửa mới, bỏ kết quả cắt khoảng lặng cũ.');
          return null;
        }
        if (!res.ok) {
          showToast('❌ ' + (data.detail || 'Không thể phân tích khoảng lặng'));
          return null;
        }
        if (data.has_audio === false) {
          showToast('ℹ️ Video không có âm thanh để phân tích khoảng lặng.');
          return data;
        }
        if (data.all_silent) {
          showToast(`⚠️ Toàn bộ âm thanh dưới ngưỡng ${cfg.noise_db}dB — hãy hạ ngưỡng dB xuống thấp hơn rồi thử lại!`);
          return data;
        }
        if (!data.silence_count || !Array.isArray(data.active_clips) || data.active_clips.length === 0) {
          showToast(`✅ Video có nhịp thoại liên tục, không có khoảng lặng dài (> ${cfg.min_silence_sec}s) cần cắt!`);
          return data;
        }
        _pendingSilencePreview = { stem: requestedStem, version: ver, revision: requestedRevision, data };
        const previewEl = document.getElementById('silencePreviewResult');
        const previewTextEl = document.getElementById('silencePreviewText');
        if (previewTextEl) {
          previewTextEl.innerText = `Phát hiện ${data.silence_count} khoảng lặng (cắt bỏ ${data.removed_seconds}s → còn ${data.active_clips.length} đoạn).`;
        }
        if (cfg.preview) {
          if (previewEl) previewEl.style.display = 'flex';
          showToast(`🔍 Tìm thấy ${data.silence_count} khoảng lặng (tiết kiệm ${data.removed_seconds}s → còn ${data.active_clips.length} đoạn). Bấm Áp dụng để cắt!`);
          return data;
        }
        if (!cfg.skipConfirm && typeof confirm === 'function') {
          const ok = confirm(
            `Phát hiện ${data.silence_count} khoảng lặng (tổng ${data.removed_seconds}s, ngưỡng ${cfg.noise_db}dB / ≥${cfg.min_silence_sec}s).\n`
            + `Cắt bỏ sẽ giữ lại ${data.active_clips.length} đoạn và thay thế bố cục timeline hiện tại (có thể Ctrl+Z).\n\nÁp dụng cắt ngay?`
          );
          if (!ok) {
            if (previewEl) previewEl.style.display = 'flex';
            showToast('ℹ️ Đã giữ nguyên timeline (bạn có thể bấm Áp dụng khi sẵn sàng).');
            return data;
          }
        }
        applyPendingSilenceCut();
        return data;
      } catch (err) {
        console.error('Lỗi cắt khoảng lặng:', err);
        showToast('❌ Lỗi kết nối khi phân tích khoảng lặng');
        return null;
      }
    }
    if (typeof window !== 'undefined') {
      window.previewTimelineSilences = previewTimelineSilences;
      window.applyPendingSilenceCut = applyPendingSilenceCut;
      window.autoCutTimelineSilences = autoCutTimelineSilences;
    }

    function warmPreloadForNextClip(nextIdx) {
      try {
        if (!videoClipsState || videoClipsState.length <= 1) return;
        const pv = document.getElementById('preloadPlayer');
        if (!pv || !mainPlayer || !mainPlayer.src) return;
        if (pv.dataset.srcUrl !== mainPlayer.src) {
          pv.src = mainPlayer.src;
          pv.dataset.srcUrl = mainPlayer.src;
        }
        const nn = (nextIdx + 1 < videoClipsState.length) ? nextIdx + 1 : 0;
        const target = videoClipsState[nn].start || 0;
        if (Math.abs(pv.currentTime - target) > 0.1) {
          pv.currentTime = target; // kéo range request làm ấm cache HTTP vùng sắp phát
        }
      } catch (err) { /* bỏ qua */ }
    }
