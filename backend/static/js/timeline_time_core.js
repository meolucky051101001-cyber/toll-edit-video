    function finiteOr(value, fallback) {
      return (typeof value === 'number' && Number.isFinite(value)) ? value : fallback;
    }

    function clipSpeedOf(c) {
      const speed = finiteOr(c && c.speed, 1);
      return speed >= 0.25 && speed <= 4 ? speed : 1;
    }

    function clipBoundsOf(c) {
      const start = finiteOr(c && c.start, 0);
      const rawEnd = finiteOr(c && c.end, start);
      return { start, end: Math.max(start, rawEnd) };
    }

    function clipFreezeOf(c) {
      return Math.max(0, finiteOr(c && c.freeze, 0));
    }

    function clipDurOf(c) {
      // Thời lượng timeline = phần nguồn / tốc độ + freeze-frame đầu đoạn (P2).
      const bounds = clipBoundsOf(c);
      return Math.max(0.01, (bounds.end - bounds.start) / clipSpeedOf(c) + clipFreezeOf(c));
    }

    function sourceToTimelineT(clip, sourceT) {
      const bounds = clipBoundsOf(clip);
      const source = Math.max(bounds.start, Math.min(bounds.end, finiteOr(sourceT, bounds.start)));
      const at = Math.max(0, finiteOr(clip && clip.at, 0));
      return at + clipFreezeOf(clip) + (source - bounds.start) / clipSpeedOf(clip);
    }

    function timelineToSourceT(clip, tlT) {
      const bounds = clipBoundsOf(clip);
      const at = Math.max(0, finiteOr(clip && clip.at, 0));
      const freeze = clipFreezeOf(clip);
      const local = Math.max(0, Math.min(clipDurOf(clip), finiteOr(tlT, at) - at));
      // During the freeze frame, source time stays at the first frame. The old
      // implementation accidentally advanced source time through the freeze.
      const playableLocal = Math.max(0, local - freeze);
      const playableDuration = Math.max(0, bounds.end - bounds.start) / clipSpeedOf(clip);
      return bounds.start + Math.min(playableDuration, playableLocal) * clipSpeedOf(clip);
    }

    // Map một giây NGUỒN sang trục timeline đã ghép (qua clip chứa nó); dùng cho track phụ đề (P2)

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { clipSpeedOf, clipDurOf, sourceToTimelineT, timelineToSourceT };
}
