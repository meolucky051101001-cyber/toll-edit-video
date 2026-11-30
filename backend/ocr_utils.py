import cv2
import logging
import os
import sys
import tempfile
import copy
import math
import time
from dataclasses import dataclass, field
from datetime import timedelta
from bisect import bisect_left
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

import numpy as np
import srt
try:
    from .v1_ocr_proxy import ocr_proxy
except ImportError:
    from v1_ocr_proxy import ocr_proxy
try:
    from .v1_stage_metrics import stage
    from .ocr_observation_ledger import (OCRObservationLedger, active_ledger, current_occurrences,
                                         observation_occurrences, video_observations)
except ImportError:
    from v1_stage_metrics import stage
    from ocr_observation_ledger import (OCRObservationLedger, active_ledger, current_occurrences,
                                       observation_occurrences, video_observations)

try:
    from .ai.v1_model_policy import current_v1_model_policy
    from .ai.v1_model_runtime import V1ModelRuntimeError, run_v1_ocr, runtime_module_available
except ImportError:
    from ai.v1_model_policy import current_v1_model_policy
    from ai.v1_model_runtime import V1ModelRuntimeError, run_v1_ocr, runtime_module_available

try:
    from .ocr_subtitle_locator import select_chinese_subtitle_band, detect_static_watermarks
except ImportError:
    from ocr_subtitle_locator import select_chinese_subtitle_band, detect_static_watermarks

try:
    from .v1_ocr_geometry import (value, sample_times, rescue_times, has_caption_evidence,
                                  geometry_summary, relax_subtitle_free_geometry, validate_mask_geometry, normalized_rows)
except ImportError:
    from v1_ocr_geometry import (value, sample_times, rescue_times, has_caption_evidence,
                                geometry_summary, relax_subtitle_free_geometry, validate_mask_geometry, normalized_rows)


logger = logging.getLogger(__name__)
reader = None
_paddle_failed = False

def get_ocr_reader():
    global reader
    if reader is None:
        logger.info("Initializing EasyOCR reader (CPU mode for safe stability)...")
        # Dùng CPU cho EasyOCR để tránh lỗi xung đột cudnnGetLibConfig Error code 127
        import easyocr

        reader = easyocr.Reader(['ch_sim'], gpu=False)
    return reader

def _close_ocr_session():
    import sys
    called = set()
    for mod_name in ("backend.ai.v1_model_runtime", "ai.v1_model_runtime"):
        mod = sys.modules.get(mod_name)
        fn = getattr(mod, "close_session", None) if mod is not None else None
        if callable(fn) and id(fn) not in called:
            called.add(id(fn))
            fn()
    if not called:
        try:
            from .ai.v1_model_runtime import close_session
        except ImportError:
            from ai.v1_model_runtime import close_session
        close_session()


def _should_close_warm_ocr_session():
    """Close warm OCR worker only under real VRAM/RAM pressure."""
    min_vram_mb = float(os.getenv("V1_OCR_KEEP_WARM_MIN_VRAM_MB", "1800"))
    try:
        try:
            from .v1_vram_monitor import get_vram_stats
        except ImportError:
            from v1_vram_monitor import get_vram_stats
        vstats = get_vram_stats(force_refresh=True)
        if vstats.get("available") and float(vstats.get("free_mb", 9999.0)) < min_vram_mb:
            logger.info(
                "[OCR] Free VRAM %.0f MB < %.0f MB; closing warm OCR session",
                float(vstats.get("free_mb", 0.0)), min_vram_mb,
            )
            return True
    except Exception:
        pass
    min_ram_mb = float(os.getenv("V1_OCR_KEEP_WARM_MIN_RAM_MB", "1500"))
    try:
        import psutil
        avail_mb = psutil.virtual_memory().available / (1024.0 * 1024.0)
        if avail_mb < min_ram_mb:
            logger.info(
                "[OCR] Available RAM %.0f MB < %.0f MB; closing warm OCR session",
                avail_mb, min_ram_mb,
            )
            return True
    except Exception:
        pass
    return False


def release_ocr_reader(force_close_session: bool = False):
    global reader, _paddle_failed
    was_failed = _paddle_failed
    _paddle_failed = False
    ledger = active_ledger()
    if ledger is not None:
        ledger.clear()
    keep_warm = os.getenv("V1_OCR_KEEP_WARM", "1").strip().lower() not in ("0", "false", "no")
    if force_close_session or was_failed or not keep_warm or _should_close_warm_ocr_session():
        _close_ocr_session()
    if reader is not None:
        logger.info("🧹 Đang giải phóng bộ nhớ RAM/VRAM của EasyOCR...")
        del reader
        reader = None
        import gc
        import torch
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()


try:
    from .ocr_track_coalescer import (
        _attach_source_caption_tracks,
        _bridge_source_caption_gaps,
        _coalesce_stationary_source_tracks,
        _has_chinese_overlap,
        _merge_colinear_frame_blocks,
        _ocr_field,
        _same_visual_caption,
        _set_ocr_field,
        _visual_caption_key,
        _visual_chinese_count,
        _visual_segment_center_y,
        _visual_watermark_text,
        normalize_visual_speech_timing,
        stabilize_samples,
    )
except ImportError:
    from ocr_track_coalescer import (
        _attach_source_caption_tracks,
        _bridge_source_caption_gaps,
        _coalesce_stationary_source_tracks,
        _has_chinese_overlap,
        _merge_colinear_frame_blocks,
        _ocr_field,
        _same_visual_caption,
        _set_ocr_field,
        _visual_caption_key,
        _visual_chinese_count,
        _visual_segment_center_y,
        _visual_watermark_text,
        normalize_visual_speech_timing,
        stabilize_samples,
    )


_active_ocr_roi = ContextVar("v1_ocr_band_roi", default=None)
_active_ocr_rec_model = ContextVar("v1_ocr_rec_model", default=None)


@contextmanager
def _ocr_band_roi(bounds):
    token = _active_ocr_roi.set(bounds)
    try:
        yield
    finally:
        _active_ocr_roi.reset(token)


@contextmanager
def _ocr_rec_model(model_name):
    token = _active_ocr_rec_model.set(model_name)
    try:
        yield
    finally:
        _active_ocr_rec_model.reset(token)


def _resolve_timeline_fast_rec_model(policy):
    """Use cached PP-OCRv6_tiny_rec for high-volume Pass 2 box timing if available."""
    if os.getenv("V1_OCR_TIMELINE_FAST_REC", "1").strip().lower() in ("0", "false", "no"):
        return None
    current_rec = str(getattr(policy, "paddle_recognition_model", "") or "").strip()
    if current_rec == "PP-OCRv6_tiny_rec":
        return None
    cache_dir = getattr(policy, "model_cache_directory", "") or ""
    if not cache_dir:
        return None
    tiny_dir = Path(cache_dir) / "paddlex" / "official_models" / "PP-OCRv6_tiny_rec_onnx"
    if tiny_dir.is_dir():
        return "PP-OCRv6_tiny_rec"
    return None


def _source_min_gap_frames(fps):
    """Caption-boundary precision: 2 frames at 30 fps, the same ~67 ms at higher rates."""
    from config.env import env_float, env_int
    frames = max(1, env_int("V1_OCR_SOURCE_MIN_GAP_FRAMES", 2))
    seconds = max(0.0, env_float("V1_OCR_SOURCE_MIN_GAP_S", 0.0667))
    return max(frames, round(seconds * max(0.0, float(fps or 0.0))))


def _ocr_model_input(frame, roi):
    """Return the pixels supplied to recognition and their vertical offset."""
    if roi is None or len(frame.shape) < 2 or frame.shape[0] < 160:
        return frame, 0
    top, bottom = map(float, roi)
    if 0.0 <= top < bottom <= 1.0 and bottom - top < 0.75:
        height = frame.shape[0]
        y0, y1 = int(height * top), math.ceil(height * bottom)
        if y1 - y0 >= 64:
            return frame[y0:y1, :], y0
    return frame, 0


def _readtext_batch(frames):
    if not all(hasattr(frame, "tobytes") and hasattr(frame, "dtype") for frame in frames):
        return _recognize_batch(frames)
    policy = current_v1_model_policy()
    roi = _active_ocr_roi.get()
    rec_override = _active_ocr_rec_model.get()
    policy_key = tuple(str(getattr(policy, name, "")) for name in (
        "ocr_backend", "paddle_detection_model", "paddle_recognition_model", "paddle_engine",
        "runtime_python", "model_cache_directory")) + ("bgr-native-v1",)
    if rec_override is not None:
        policy_key += (("rec", str(rec_override)),)
    if roi is not None:
        policy_key += (("roi", round(float(roi[0]), 3), round(float(roi[1]), 3)),)
    # Unscoped consumers (including rendered-pixel QC) only deduplicate within
    # this batch. They can never inherit recognition evidence from source OCR.
    ledger = active_ledger() or OCRObservationLedger("batch")
    before = ledger.metrics.get("ocr_unique_inputs", 0)
    inputs = [_ocr_model_input(frame, roi) for frame in frames]
    result = ledger.recognize([image for image, _ in inputs], _recognize_batch,
                              policy_key, current_occurrences())
    # Cached boxes are local to the model input. Map each occurrence back to
    # its own frame, even when two equal crops came from different heights.
    for index, (_, y0) in enumerate(inputs):
        if y0:
            result[index] = [
                ([[float(x), float(y) + y0] for x, y in bbox], text, score)
                for bbox, text, score in result[index]
            ]
    unique = ledger.metrics.get("ocr_unique_inputs", 0) - before
    logger.info("V1 OCR frames=%d unique_work=%d reused=%d",
                len(frames), unique, len(frames) - unique)
    return result


@stage("ocr_recognize_batch")
def _recognize_batch(frames):
    """Recognize sampled frames with PP-OCRv6 Tiny, then fall back safely."""

    global _paddle_failed
    policy = current_v1_model_policy()
    ocr_backend = getattr(policy, "ocr_backend", "auto")
    if not _paddle_failed and ocr_backend in {"auto", "paddle"} and runtime_module_available(
        "paddleocr", policy
    ):
        try:
            with tempfile.TemporaryDirectory(prefix="autodub-v1-ocr-frames-") as temporary:
                started = time.monotonic()
                paths = []
                for index, frame in enumerate(frames):
                    path = Path(temporary) / "frame_{:04d}.bmp".format(index)
                    if not cv2.imwrite(str(path), frame):
                        raise OSError("Could not write OCR frame {}".format(path))
                    paths.append(str(path))

                ledger = active_ledger()
                if ledger is not None:
                    ledger._add("ocr_png_write_seconds", time.monotonic() - started)
                started = time.monotonic()

                result = run_v1_ocr(
                    {
                        "images": paths,
                        "detection_model": getattr(policy, "paddle_detection_model", "PP-OCRv5_mobile_det"),
                        "recognition_model": _active_ocr_rec_model.get() or getattr(policy, "paddle_recognition_model", "PP-OCRv5_mobile_rec"),
                        "engine": getattr(policy, "paddle_engine", "onnx"),
                    },
                    timeout_seconds=float(
                        os.getenv("V1_OCR_TIMEOUT_SECONDS", "900")
                    ),
                    policy=policy,
                )
                if ledger is not None:
                    ledger._add("ocr_runtime_seconds", time.monotonic() - started)
                started = time.monotonic()
                by_path = {
                    str(item.get("path")): item.get("rows", [])
                    for item in result.get("images", [])
                }
                if any(path not in by_path for path in paths):
                    raise RuntimeError("OCR response omitted a sampled frame")
                output = []
                for path in paths:
                    rows = []
                    for item in by_path.get(path, []):
                        bbox = item.get("bbox", [])
                        text = str(item.get("text", "") or "")
                        score = float(item.get("score", 0.0) or 0.0)
                        if len(bbox) >= 4 and text.strip():
                            rows.append((bbox, text, score))
                    output.append(rows)
                if len(output) != len(frames):
                    raise RuntimeError("PP-OCRv6 returned an incomplete frame batch")
                if ledger is not None:
                    ledger._add("ocr_postprocess_seconds", time.monotonic() - started)
                logger.info(
                    "PP-OCRv6 Tiny completed %d sampled frames via %s",
                    len(frames),
                    policy.paddle_engine,
                )
                return output
        except (V1ModelRuntimeError, OSError, RuntimeError, TypeError, ValueError) as exc:
            # Close the failed model BEFORE opening the CPU fallback. Stay on
            # fallback until this video ends instead of loading both repeatedly.
            _close_ocr_session()
            _paddle_failed = True
            logger.error("PP-OCRv6 GPU failed; CPU fallback disabled: %s", exc)

    raise RuntimeError("V1 GPU OCR unavailable; CPU EasyOCR fallback disabled")


def extract_silent_subtitles_from_gaps(gap_segments, target_lang="vi", api_key=None):
    return []


class OCRBlock:
    """OCR text with temporal and screen geometry used by subtitle/QC stages."""

    def __init__(
        self,
        text,
        start,
        end,
        x_pct,
        max_x_pct,
        y_pct,
        max_y_pct,
        prob=1.0,
        sample_segment_id=None,
        sample_time=0.0,
        is_subtitle=None,
        is_packaging=None,
        is_static=None,
        in_subtitle_band=None,
        type=None,
        bg_color_ass=None,
        text_contrast_color_ass=None,
    ):
        self.text = text
        self.start = start
        self.end = end
        self.x_pct = x_pct
        self.max_x_pct = max_x_pct
        self.y_pct = y_pct
        self.max_y_pct = max_y_pct
        self.prob = prob
        self.sample_segment_id = sample_segment_id
        self.sample_time = sample_time
        self.is_subtitle = is_subtitle
        self.is_packaging = is_packaging
        self.is_static = is_static
        self.in_subtitle_band = in_subtitle_band
        self.type = type
        self.bg_color_ass = bg_color_ass
        self.text_contrast_color_ass = text_contrast_color_ass


def _sample_box_bg_colors(frame_bgr, scale_ratio, crop_offset, full_w, full_h, x_pct, max_x_pct, y_pct, max_y_pct):
    """Lấy mẫu màu nền viền ngoài bbox OCR từ frame ảnh gốc -> (bg_color_ass, contrast_text_ass)."""
    if frame_bgr is None or not hasattr(frame_bgr, "shape") or len(frame_bgr.shape) < 3:
        return None, None
    try:
        fh, fw = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
        if fh < 4 or fw < 4 or scale_ratio <= 0:
            return None, None
        px1 = max(0, min(fw - 1, int(round(float(x_pct) * float(full_w) * float(scale_ratio)))))
        px2 = max(px1 + 1, min(fw, int(round(float(max_x_pct) * float(full_w) * float(scale_ratio)))))
        py1 = max(0, min(fh - 1, int(round((float(y_pct) * float(full_h) - float(crop_offset)) * float(scale_ratio)))))
        py2 = max(py1 + 1, min(fh, int(round((float(max_y_pct) * float(full_h) - float(crop_offset)) * float(scale_ratio)))))

        pad = max(3, min(10, int(round((py2 - py1) * 0.25))))
        strips = []
        if py1 >= 2:
            top_s = frame_bgr[max(0, py1 - pad):py1, px1:px2]
            if top_s.size:
                strips.append(top_s.reshape(-1, 3))
        if py2 + 2 <= fh:
            bot_s = frame_bgr[py2:min(fh, py2 + pad), px1:px2]
            if bot_s.size:
                strips.append(bot_s.reshape(-1, 3))
        if px1 >= 2:
            left_s = frame_bgr[py1:py2, max(0, px1 - pad):px1]
            if left_s.size:
                strips.append(left_s.reshape(-1, 3))
        if px2 + 2 <= fw:
            right_s = frame_bgr[py1:py2, px2:min(fw, px2 + pad)]
            if right_s.size:
                strips.append(right_s.reshape(-1, 3))

        if not strips:
            center_crop = frame_bgr[py1:py2, px1:px2]
            if center_crop.size:
                strips.append(center_crop.reshape(-1, 3))
        if not strips:
            return None, None

        samples = np.concatenate(strips, axis=0)
        b, g, r = [max(0, min(255, int(round(float(v))))) for v in np.median(samples, axis=0)]
        luma = 0.299 * r + 0.587 * g + 0.114 * b
        bg_ass = f"&H00{b:02X}{g:02X}{r:02X}"
        fg_ass = "&H00FFFFFF" if luma < 128.0 else "&H00000000"
        return bg_ass, fg_ass
    except Exception:
        return None, None


def _merged_span(intervals):
    merged = []
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if merged and start <= merged[-1][1] + 0.2:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return sum(end - start for start, end in merged)


def _visual_grid_times(segments, duration, step=0.35):
    if duration <= 0:
        return []
    intervals = []
    for seg in segments or []:
        try:
            start = max(0.0, seg.start.total_seconds())
            end = min(duration, seg.end.total_seconds())
        except Exception:
            continue
        if end > start:
            intervals.append((start, end))
    intervals.sort()
    merged = []
    for start, end in intervals:
        if merged and start <= merged[-1][1] + 0.05:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    windows = []
    if not merged:
        windows = [(0.0, duration)]
    else:
        cursor = 0.0
        for start, end in merged:
            if start - cursor >= 1.8:
                windows.append((cursor, start))
            cursor = max(cursor, end)
        if duration - cursor >= 1.8:
            windows.append((cursor, duration))
        if not windows:
            windows = [(0.0, duration)]

    times = []
    for start, end in windows:
        current = max(0.0, start)
        while current < end - 0.0001:
            times.append(round(current, 3))
            current += step
    max_samples = max(100, int(os.getenv("V1_VISUAL_OCR_MAX_SAMPLES", "20000")))
    if len(times) > max_samples:
        raise RuntimeError(f"Caption scan requires {len(times)} samples, exceeding budget {max_samples}")
    return times


def _tracking_blocks_for_cluster(cluster, start_t, end_t, band, visual_mode):
    # A caption may occupy two text lines in the same sampled frame, so keep
    # every distinct line per sample instead of collapsing to one block.
    by_time = {}
    for sample in cluster:
        sample_time = round(float(_ocr_field(sample, "sample_time", 0.0) or 0.0), 3)
        key = _visual_caption_key(_ocr_field(sample, "text", "")) or str(
            _ocr_field(sample, "text", "") or ""
        )
        line = by_time.setdefault(sample_time, {})
        previous = line.get(key)
        if previous is None or (
            float(_ocr_field(sample, "prob", 0.0) or 0.0),
            len(str(_ocr_field(sample, "text", "") or "")),
        ) > (
            float(_ocr_field(previous, "prob", 0.0) or 0.0),
            len(str(_ocr_field(previous, "text", "") or "")),
        ):
            line[key] = sample
    times = sorted(by_time)
    if not times:
        return []
    default_top = float(getattr(band, "top", 0.75) or 0.75)
    default_bottom = float(getattr(band, "bottom", 0.82) or 0.82)
    blocks = []
    for position, sample_time in enumerate(times):
        left = start_t if position == 0 else (times[position - 1] + sample_time) * 0.5
        right = end_t if position == len(times) - 1 else (sample_time + times[position + 1]) * 0.5
        left = max(start_t, left)
        right = min(end_t, right)
        if right <= left:
            continue
        for sample in by_time[sample_time].values():
            def number(name, default):
                raw = _ocr_field(sample, name, None)
                try:
                    return float(raw)
                except (TypeError, ValueError):
                    return default

            x_pct = number("x_pct", 0.05)
            max_x_pct = number("max_x_pct", 0.95)
            y_pct = number("y_pct", default_top)
            max_y_pct = number("max_y_pct", default_bottom)
            if not (0.0 <= x_pct < max_x_pct <= 1.0):
                x_pct, max_x_pct = 0.05, 0.95
            if not (0.0 <= y_pct < max_y_pct <= 1.0):
                y_pct, max_y_pct = default_top, default_bottom
            block = OCRBlock(
                text=str(_ocr_field(sample, "text", "") or ""),
                start=max(start_t, number("visual_interval_start", left)),
                end=min(end_t, number("visual_interval_end", right)),
                x_pct=x_pct,
                max_x_pct=max_x_pct,
                y_pct=y_pct,
                max_y_pct=max_y_pct,
                prob=number("prob", 0.85),
                sample_segment_id=_ocr_field(sample, "sample_segment_id"),
                sample_time=sample_time,
                is_subtitle=True,
                in_subtitle_band=True,
                is_packaging=False,
                is_static=False,
                type="subtitle",
            )
            block.geometry_verified = bool(visual_mode)
            block.visual_locked = bool(visual_mode)
            blocks.append(block)
    return blocks


def _tracking_ocr_block(source, start_t, end_t, default_block):
    """Normalize dict/OCRBlock samples into a real OCRBlock cover interval."""
    def number(name, default):
        try:
            return float(_ocr_field(source, name, default))
        except (TypeError, ValueError):
            return float(default)

    text = str(_ocr_field(source, "text", "") or "")
    x_pct = number("x_pct", _ocr_field(default_block, "x_pct", 0.05))
    max_x_pct = number("max_x_pct", _ocr_field(default_block, "max_x_pct", 0.95))
    y_pct = number("y_pct", _ocr_field(default_block, "y_pct", 0.75))
    max_y_pct = number("max_y_pct", _ocr_field(default_block, "max_y_pct", 0.82))
    if not (0.0 <= x_pct < max_x_pct <= 1.0):
        x_pct, max_x_pct = 0.05, 0.95
    if not (0.0 <= y_pct < max_y_pct <= 1.0):
        y_pct, max_y_pct = 0.75, 0.82
    return OCRBlock(
        text=text,
        start=float(start_t),
        end=float(end_t),
        x_pct=x_pct,
        max_x_pct=max_x_pct,
        y_pct=y_pct,
        max_y_pct=max_y_pct,
        prob=number("prob", 0.85),
        sample_segment_id=_ocr_field(source, "sample_segment_id"),
        sample_time=number("sample_time", start_t),
        is_subtitle=True,
        in_subtitle_band=True,
        is_packaging=False,
        is_static=False,
        type="subtitle",
        bg_color_ass=_ocr_field(source, "bg_color_ass") or _ocr_field(default_block, "bg_color_ass"),
        text_contrast_color_ass=_ocr_field(source, "text_contrast_color_ass") or _ocr_field(default_block, "text_contrast_color_ass"),
    )


def _subtitle_from_recovery(rec, index, visual_mode):
    start_t = float(rec["start"])
    end_t = float(rec["end"])
    text = str(rec.get("text", "") or "").strip()
    best = rec.get("best_block")
    if isinstance(best, OCRBlock):
        best_block = copy.copy(best)
        best_block.start = start_t
        best_block.end = end_t
    else:
        best_block = _tracking_ocr_block(best or {}, start_t, end_t, {})
        best_block.text = text
    best_block.is_subtitle = True
    best_block.in_subtitle_band = True
    best_block.is_packaging = False
    best_block.is_static = False
    best_block.type = "subtitle"
    best_block.geometry_verified = bool(visual_mode) or bool(
        _ocr_field(best_block, "geometry_verified", False)
    )

    tracking = []
    for block in rec.get("tracking_blocks") or []:
        left = float(_ocr_field(block, "start", start_t) or start_t)
        right = float(_ocr_field(block, "end", end_t) or end_t)
        left = max(start_t, min(left, end_t))
        right = max(left, min(right, end_t))
        if right <= left:
            continue
        tracking.append(_tracking_ocr_block(block, left, right, best_block))
    if not tracking:
        tracking = [_tracking_ocr_block(best_block, start_t, end_t, best_block)]
    for block in tracking:
        block.geometry_verified = bool(visual_mode) or bool(
            _ocr_field(block, "geometry_verified", False)
        )
        block.visual_locked = bool(visual_mode)
    tracking = _coalesce_stationary_source_tracks(tracking)

    new_seg = srt.Subtitle(
        index=index,
        start=timedelta(seconds=start_t),
        end=timedelta(seconds=end_t),
        content=text,
    )
    new_seg.best_block = best_block
    new_seg.tracking_blocks = tracking
    new_seg.y_pct = best_block.y_pct
    new_seg.max_y_pct = best_block.max_y_pct
    new_seg.ocr_mask_status = "located"
    new_seg.geometry_verified = bool(visual_mode)
    new_seg.visual_sub_to_speech = bool(visual_mode)
    new_seg.visual_start_sec = float(rec.get("visual_start_sec", start_t))
    new_seg.visual_end_sec = float(rec.get("visual_end_sec", end_t))
    new_seg.is_subtitle = True
    new_seg.in_subtitle_band = True
    new_seg.is_packaging = False
    return new_seg


def _legacy_subtitle_from_recovery(rec, index):
    """Preserve the pre-visual recovery shape when the opt-in flag is off."""
    start_t = float(rec["start"])
    end_t = float(rec["end"])
    best = rec["best_block"]

    def field(name, default):
        return _ocr_field(best, name, default)

    best_block = OCRBlock(
        text=str(field("text", "") or ""),
        start=start_t,
        end=end_t,
        x_pct=float(field("x_pct", 0.0)),
        max_x_pct=float(field("max_x_pct", 1.0)),
        y_pct=float(field("y_pct", 0.0)),
        max_y_pct=float(field("max_y_pct", 1.0)),
        prob=float(field("prob", 1.0)),
    )
    new_seg = srt.Subtitle(
        index=index,
        start=timedelta(seconds=start_t),
        end=timedelta(seconds=end_t),
        content=str(rec["text"]),
    )
    new_seg.best_block = best_block
    new_seg.y_pct = best_block.y_pct
    new_seg.max_y_pct = best_block.max_y_pct
    new_seg.tracking_blocks = []
    new_seg.ocr_mask_status = "located"
    new_seg.geometry_verified = False
    return new_seg


def _perform_visual_subtitle_ocr(cap, width, height, duration, existing_segments, stopped, metrics=None,
                                 *, source_band=None, source_segments=None):
    """Recover burned-in captions without relying on an ASR transcript."""
    if metrics is None:
        metrics = {}
    source_only = source_band is not None
    source_roi = None
    if (
        source_only
        and getattr(source_band, "support", 0) > 0
        and getattr(source_band, "mode", "") != "default"
    ):
        y_mins = [float(source_band.top)]
        y_maxs = [float(source_band.bottom)]
        for sel in (getattr(source_band, "selected_by_segment", None) or {}).values():
            try:
                y0 = float(_ocr_field(sel, "y_pct", source_band.top))
                y1 = float(_ocr_field(sel, "max_y_pct", source_band.bottom))
                if 0.0 <= y0 < y1 <= 1.0:
                    y_mins.append(y0)
                    y_maxs.append(y1)
            except (TypeError, ValueError):
                continue
        r0 = max(0.0, min(y_mins) - 0.06)
        r1 = min(1.0, max(y_maxs) + 0.06)
        if (r1 - r0) < 0.75:
            source_roi = (r0, r1)
    times = _visual_grid_times([] if source_only else existing_segments, duration, step=0.35)
    if not times:
        return [], 0.85

    all_blocks = []
    observations = {}
    frame_times = {}
    raw_frame_count = float(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    if not math.isfinite(raw_frame_count) or raw_frame_count < 1:
        raise RuntimeError("Cannot refine captions without a decoded frame count")
    frame_count = int(round(raw_frame_count))
    header_duration = float(duration)
    timeline_duration = header_duration
    nominal_fps = frame_count / max(timeline_duration, 0.1)
    nominal_step = max(1.0 / max(nominal_fps, 1.0), 0.001)
    max_vfr_pts = header_duration + max(2.0, header_duration * 0.10)
    clock_warnings = 0
    duration_extended_logged = False
    batch_size = max(1, int(os.getenv("V1_OCR_VISUAL_BATCH_SIZE", "8")))
    timeline_rec_model = (
        _resolve_timeline_fast_rec_model(current_v1_model_policy())
        if source_only
        else None
    )
    if timeline_rec_model:
        metrics["timeline_recognition_model"] = timeline_rec_model
    scale = min(1.0, 960.0 / max(width, 1))
    scaled_size = (max(1, round(width * scale)), max(1, round(height * scale)))
    last_decoded_index = None

    def decoded_position(expected_index=None):
        nonlocal last_decoded_index, frame_count, timeline_duration, clock_warnings, duration_extended_logged
        # POS_FRAMES is the next frame after a successful read; POS_MSEC is
        # the returned frame's PTS. Keep both rather than deriving either from
        # average FPS, which is not an invertible clock for VFR sources.
        next_index = float(cap.get(cv2.CAP_PROP_POS_FRAMES))
        sample_time = float(cap.get(cv2.CAP_PROP_POS_MSEC)) / 1000.0
        if not math.isfinite(next_index) or abs(next_index - round(next_index)) > .001:
            raise RuntimeError("Decoder did not report a valid caption frame index")
        frame_index = int(round(next_index)) - 1
        if frame_index >= frame_count and expected_index is not None and frame_index == expected_index and frame_index == frame_count:
            frame_count = frame_index + 1
        if not 0 <= frame_index < frame_count:
            raise RuntimeError("Decoded caption frame lies outside the source frame count")
        if expected_index is not None and frame_index != expected_index:
            raise RuntimeError(f"Caption seek returned frame {frame_index}, expected {expected_index}")

        if frame_index == 0:
            if -.1 <= sample_time < 0:
                sample_time = 0.0
            if not math.isfinite(sample_time) or not 0 <= sample_time < timeline_duration:
                raise RuntimeError("Decoder did not report a valid caption frame timestamp")
            if frame_index in frame_times:
                previous_pts = frame_times[frame_index]
                if abs(previous_pts - sample_time) <= 0.10:
                    sample_time = previous_pts
                else:
                    raise RuntimeError("Decoder returned inconsistent caption frame timestamps")
        else:
            if frame_index in frame_times:
                previous_pts = frame_times[frame_index]
                if (not math.isfinite(sample_time) or abs(previous_pts - sample_time) > 0.05) and clock_warnings < 5:
                    logger.warning(
                        "[OCR_CLOCK] Reused cached PTS %.4fs on rewind for frame %d (raw=%.4fs)",
                        previous_pts, frame_index, sample_time if math.isfinite(sample_time) else -1.0,
                    )
                    clock_warnings += 1
                sample_time = previous_pts
            else:
                prev_idx = (
                    frame_index - 1
                    if (frame_index - 1) in frame_times
                    else (
                        last_decoded_index
                        if last_decoded_index is not None and last_decoded_index < frame_index and last_decoded_index in frame_times
                        else None
                    )
                )
                prev_pts = frame_times[prev_idx] if prev_idx is not None else None
                bad_pts = (
                    not math.isfinite(sample_time)
                    or sample_time <= 0
                    or sample_time > max_vfr_pts
                    or (prev_pts is not None and sample_time <= prev_pts)
                )
                if bad_pts:
                    if prev_pts is not None:
                        if math.isfinite(sample_time) and 0 < sample_time <= prev_pts:
                            fixed_time = prev_pts + 0.001
                        else:
                            fixed_time = prev_pts + nominal_step * max(1, frame_index - prev_idx)
                    else:
                        fixed_time = frame_index * nominal_step
                    if clock_warnings < 5:
                        logger.warning(
                            "[OCR_CLOCK] Normalized invalid caption PTS on frame %d (raw=%.4fs -> %.4fs, duration=%.3fs)",
                            frame_index, sample_time if math.isfinite(sample_time) else -1.0, fixed_time, timeline_duration,
                        )
                        clock_warnings += 1
                    sample_time = fixed_time
                if sample_time >= timeline_duration:
                    step = (sample_time - prev_pts) if (prev_pts is not None and 0.001 <= sample_time - prev_pts <= 0.5) else nominal_step
                    new_timeline = sample_time + step
                    if not duration_extended_logged:
                        logger.info(
                            "[OCR_CLOCK] Extending visual timeline duration %.3fs -> %.3fs for decoded frame %d (pts=%.3fs)",
                            timeline_duration, new_timeline, frame_index, sample_time,
                        )
                        duration_extended_logged = True
                    timeline_duration = new_timeline

        frame_times[frame_index] = sample_time
        last_decoded_index = frame_index
        return frame_index, sample_time

    def reset_source_decoder():
        nonlocal last_decoded_index
        # OpenCV's VFR seeks can report a requested ordinal for a different
        # decoded frame. Only a rewind followed by sequential decode preserves
        # the correspondence between image, ordinal and presentation time.
        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
        last_decoded_index = None

    def advance_source_frame(allow_tail_eof=False):
        expected = 0 if last_decoded_index is None else last_decoded_index + 1
        if expected >= frame_count:
            raise RuntimeError("Source caption request exceeds the decoded frame count")
        if stopped():
            raise RuntimeError("OCR stop requested")
        grab = getattr(cap, "grab", None)
        retrieve = getattr(cap, "retrieve", None)
        if callable(grab) and callable(retrieve):
            if not grab():
                if allow_tail_eof and last_decoded_index is not None and expected >= max(1, int(frame_count * 0.90)):
                    return None
                raise RuntimeError(f"Cannot decode caption transition frame {expected}")
            index, pts = decoded_position(expected_index=expected)
            return index, pts, None
        ok, image = cap.read()
        if not ok:
            if allow_tail_eof and last_decoded_index is not None and expected >= max(1, int(frame_count * 0.90)):
                return None
            raise RuntimeError(f"Cannot decode caption transition frame {expected}")
        index, pts = decoded_position(expected_index=expected)
        return index, pts, image

    def source_image(sample):
        index, pts, image = sample
        if image is None:
            ok, image = cap.retrieve()
            if not ok:
                raise RuntimeError(f"Cannot retrieve caption transition frame {index}")
        return index, pts, image

    def source_frame_at(index):
        if last_decoded_index is not None and index <= last_decoded_index:
            reset_source_decoder()
        while last_decoded_index is None or last_decoded_index < index:
            sample = advance_source_frame()
        return source_image(sample)

    def append_rows(rows, frame_index, sample_time, orig_frame, frame_scale=1.0):
        frame_blocks = []
        for mapped in normalized_rows(rows, scale, 0, width, height):
            bg_ass, fg_ass = _sample_box_bg_colors(
                orig_frame, frame_scale, 0, width, height,
                mapped["x_pct"], mapped["max_x_pct"], mapped["y_pct"], mapped["max_y_pct"],
            )
            block = OCRBlock(
                **mapped,
                start=sample_time - 1.2,
                end=sample_time + 1.2,
                sample_segment_id=0,
                sample_time=sample_time,
                bg_color_ass=bg_ass,
                text_contrast_color_ass=fg_ass,
            )
            block.sample_in_cue = True
            all_blocks.append(block)
            frame_blocks.append(block)
        observations[frame_index] = frame_blocks

    def recognize_samples(samples, roi_bounds=None):
        if stopped():
            raise RuntimeError("OCR stop requested")
        images = [
            item[2]
            if (len(item) > 3 and item[3]) or scale >= 1
            else cv2.resize(item[2], scaled_size, interpolation=cv2.INTER_AREA)
            for item in samples
        ]
        occ_tag = "full" if roi_bounds is None else f"roi:{roi_bounds[0]:.3f}:{roi_bounds[1]:.3f}"
        with observation_occurrences([(0, item[0], item[1], occ_tag, scaled_size)
                                      for item in samples]):
            rec_ctx = _ocr_rec_model(timeline_rec_model) if timeline_rec_model else nullcontext()
            with rec_ctx:
                with _ocr_band_roi(roi_bounds):
                    recognized = _readtext_batch(images)
        metrics["visual_ocr_calls"] = metrics.get("visual_ocr_calls", 0) + 1
        metrics["visual_requested_frames"] = metrics.get("visual_requested_frames", 0) + len(samples)
        if len(recognized or []) != len(samples):
            raise RuntimeError("OCR returned incomplete source caption observations")
        for item, rows in zip(samples, recognized):
            prescaled = len(item) > 3 and item[3]
            append_rows(rows, item[0], item[1], item[2], frame_scale=scale if prescaled else 1.0)

    roi_diff_enabled = bool(
        source_only
        and source_roi is not None
        and os.getenv("V1_OCR_ROI_DIFF_SKIP", "1").strip().lower() not in ("0", "false", "no")
    )
    last_real_sig = None
    consecutive_roi_skips = 0
    pending_roi_clones = []

    def _compute_roi_sig(frame_bgr):
        if not roi_diff_enabled or frame_bgr is None or not hasattr(frame_bgr, "shape"):
            return None
        fh, fw = frame_bgr.shape[:2]
        y0 = max(0, int(fh * float(source_roi[0])))
        y1 = min(fh, math.ceil(fh * float(source_roi[1])))
        if y1 - y0 < 16 or fw < 16:
            return None
        crop = frame_bgr[y0:y1, :]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
        tw = min(360, fw)
        th = max(12, round(crop.shape[0] * tw / max(fw, 1)))
        if gray.shape[1] != tw or gray.shape[0] != th:
            gray = cv2.resize(gray, (tw, th), interpolation=cv2.INTER_AREA)
        # Never skip uniform/synthetic test frames (std < 2.0)
        if float(gray.std()) < 2.0:
            return None
        edges = cv2.Canny(gray, 60, 160) > 0
        return gray, edges

    def _can_reuse_roi_frame(cur_sig, cur_time):
        if cur_sig is None or last_real_sig is None or consecutive_roi_skips >= 2:
            return False
        prev_gray, prev_edges, prev_time, _ = last_real_sig
        if (cur_time - prev_time) > 1.05 or cur_sig[0].shape != prev_gray.shape:
            return False
        diff = cv2.absdiff(cur_sig[0], prev_gray)
        if float(diff.mean()) >= 1.0:
            return False
        if int(cv2.blur(diff, (5, 5)).max()) >= 5:
            return False
        union = int(np.logical_or(cur_sig[1], prev_edges).sum())
        if union > 0:
            changed = int(np.logical_xor(cur_sig[1], prev_edges).sum())
            if (changed / union) >= 0.025:
                return False
        return True

    def _flush_roi_clones():
        if not pending_roi_clones:
            return
        remaining_clones = []
        for clone_idx, clone_time, template_idx in pending_roi_clones:
            tpl_blocks = observations.get(template_idx)
            if tpl_blocks is None:
                remaining_clones.append((clone_idx, clone_time, template_idx))
                continue
            cloned_list = []
            for blk in tpl_blocks:
                nb = copy.copy(blk)
                nb.start = clone_time - 1.2
                nb.end = clone_time + 1.2
                nb.sample_time = clone_time
                all_blocks.append(nb)
                cloned_list.append(nb)
            observations[clone_idx] = cloned_list
            metrics["visual_roi_diff_skips"] = metrics.get("visual_roi_diff_skips", 0) + 1
        pending_roi_clones[:] = remaining_clones

    logger.info("Visual OCR-to-TTS: scanning %d dense timeline samples (step=0.35s)", len(times))
    samples = []
    reset_source_decoder()
    coarse_sample = None
    eof_reached = False
    for position, target_time in enumerate(times):
        while (coarse_sample is None or (coarse_sample[1] < target_time
                                        and last_decoded_index < frame_count - 1)):
            next_sample = advance_source_frame(allow_tail_eof=True)
            if next_sample is None:
                eof_reached = True
                logger.warning(
                    "[OCR_CLOCK] Source EOF at frame %d before header frame_count (%d); clamping coarse scan",
                    last_decoded_index, frame_count,
                )
                frame_count = last_decoded_index + 1
                break
            coarse_sample = next_sample
        # Retrieve before advancing again; grab() avoids converting skipped
        # frames to full-resolution BGR images.
        if eof_reached:
            if coarse_sample is not None and coarse_sample[2] is None:
                coarse_sample = source_frame_at(last_decoded_index)
            if coarse_sample is not None:
                frame_index, current_time, frame = coarse_sample
                if frame_index not in observations and all(s[0] != frame_index for s in samples):
                    samples.append((frame_index, current_time, frame))
            if samples:
                recognize_samples(samples, roi_bounds=source_roi)
                samples.clear()
            _flush_roi_clones()
            break
        coarse_sample = source_image(coarse_sample)
        frame_index, current_time, frame = coarse_sample
        cur_sig = _compute_roi_sig(frame)
        if last_real_sig is not None and frame_index != last_real_sig[3] and _can_reuse_roi_frame(cur_sig, current_time):
            pending_roi_clones.append((frame_index, current_time, last_real_sig[3]))
            consecutive_roi_skips += 1
        else:
            samples.append((frame_index, current_time, frame))
            if cur_sig is not None:
                last_real_sig = (cur_sig[0], cur_sig[1], current_time, frame_index)
            else:
                last_real_sig = None
            consecutive_roi_skips = 0
        if len(samples) >= batch_size or position + 1 == len(times):
            if samples:
                recognize_samples(samples, roi_bounds=source_roi)
                samples.clear()
            _flush_roi_clones()
        if (position + 1) % 100 == 0:
            logger.info(
                "Visual OCR progress: %d/%d decoded samples, OCR batches=%d",
                position + 1, len(times), metrics.get("visual_ocr_calls", 0),
            )
    _flush_roi_clones()

    if not all_blocks:
        return [], 0.85
    band = source_band if source_only else select_chinese_subtitle_band(
        blocks=all_blocks,
        segment_texts={},
        frame_width=width,
        frame_height=height,
        allow_visual_only=True,
        duration=duration,
    )
    metrics["detected_watermarks"] = detect_static_watermarks(
        all_blocks,
        duration=duration,
        subtitle_top=getattr(band, "top", None),
        subtitle_bottom=getattr(band, "bottom", None),
    )
    if getattr(band, "support", 0) <= 0 or getattr(band, "mode", "") == "default":
        logger.info("Visual OCR-to-TTS: no dynamic Chinese subtitle band found")
        return [], 0.85

    refine_roi = source_roi
    if refine_roi is None and getattr(band, "support", 0) > 0 and getattr(band, "mode", "") != "default":
        r0 = max(0.0, float(band.top) - 0.06)
        r1 = min(1.0, float(band.bottom) + 0.06)
        if (r1 - r0) < 0.75:
            refine_roi = (r0, r1)

    try:
        from .visual_caption_timing import refine_observations, observation_intervals
    except ImportError:
        from visual_caption_timing import refine_observations, observation_intervals

    timed_speech_keys = []
    speech_keys = set()
    for seg in source_segments or []:
        keys = set()
        for raw in (getattr(seg, "content", ""), getattr(seg, "paraformer_alt", "")):
            k = _visual_caption_key(raw)
            if k:
                keys.add(k)
        if not keys:
            continue
        speech_keys.update(keys)
        try:
            s_sec = float(seg.start.total_seconds())
            e_sec = float(seg.end.total_seconds())
        except AttributeError:
            s_sec = float(_ocr_field(seg, "start", -1.0) or -1.0)
            e_sec = float(_ocr_field(seg, "end", -1.0) or -1.0)
        if e_sec > s_sec >= 0.0:
            timed_speech_keys.append((s_sec, e_sec, tuple(sorted(keys))))

    def _speech_score(key, candidate_keys):
        if not key or not candidate_keys:
            return 0.0
        if key in candidate_keys:
            return 1.0
        if len(key) >= 4 and any(key in sp for sp in candidate_keys):
            return 1.0
        best = 0.0
        klen = len(key)
        for speech in candidate_keys:
            slen = len(speech)
            if 2 * min(klen, slen) >= .65 * (klen + slen):
                score = SequenceMatcher(None, key, speech, autojunk=False).ratio()
                if score > best:
                    best = score
            if best < 0.90 and klen >= 4 and slen >= klen + 4:
                for idx in range(0, slen - klen + 1):
                    score = SequenceMatcher(None, key, speech[idx:idx + klen], autojunk=False).ratio()
                    if score > best:
                        best = score
                        if best >= 0.95:
                            return best
        return best

    @lru_cache(maxsize=4096)
    def _speech_sim_bucket(key, time_bucket):
        if time_bucket is None or not timed_speech_keys:
            return _speech_score(key, speech_keys)
        t_sec = time_bucket * 0.5
        nearby = []
        for s_sec, e_sec, keys in timed_speech_keys:
            if s_sec - 2.0 <= t_sec <= e_sec + 2.0:
                nearby.extend(keys)
        return _speech_score(key, nearby)

    def speech_similarity(text, sample_time=None):
        key = _visual_caption_key(text)
        if not key:
            return 0.0
        bucket = None if (sample_time is None or not timed_speech_keys) else int(round(float(sample_time) * 2.0))
        return _speech_sim_bucket(key, bucket)

    # Use individual speech-matching OCR rows, not an expanded/composite band
    # that may also enclose a creator watermark or nearby packaging labels.
    source_seeds = []
    if source_only:
        seed_candidates = [
            b for b in all_blocks
            if _visual_chinese_count(b.text) >= 4
            and speech_similarity(b.text, getattr(b, "sample_time", None)) >= .65
        ]
        by_frame_time = {}
        for b in seed_candidates:
            by_frame_time.setdefault(getattr(b, "sample_time", None), []).append(b)
        clusters = []
        for block in seed_candidates:
            cjk_n = _visual_chinese_count(block.text)
            bw = float(block.max_x_pct - block.x_pct)
            bcx = (float(block.x_pct) + float(block.max_x_pct)) * 0.5
            in_primary_band = (
                block.max_y_pct >= band.top - .015 and block.y_pct <= band.bottom + .015
            )
            if (
                not in_primary_band
                and cjk_n <= 5
                and bw < 0.25
                and abs(bcx - 0.5) > 0.15
                and any(
                    other is not block
                    and (
                        (other.max_y_pct >= band.top - .015 and other.y_pct <= band.bottom + .015)
                        or float(other.max_x_pct - other.x_pct) >= max(0.28, bw * 1.6)
                    )
                    for other in by_frame_time.get(getattr(block, "sample_time", None), ())
                )
            ):
                continue
            center = (block.y_pct + block.max_y_pct) / 2
            group = next((g for g in clusters if abs(center - g[0]) < .025), None)
            if group is None:
                group = [center, []]
                clusters.append(group)
            group[1].append(block)
        support = max((len(g[1]) for g in clusters), default=0)
        band_sel_centers = []
        for sel in (getattr(source_band, "selected_by_segment", None) or {}).values():
            try:
                sy0 = float(_ocr_field(sel, "y_pct", -1.0))
                sy1 = float(_ocr_field(sel, "max_y_pct", -1.0))
                if 0.0 <= sy0 < sy1 <= 1.0:
                    band_sel_centers.append((sy0 + sy1) * 0.5)
            except (TypeError, ValueError):
                continue
        source_seeds = [
            b
            for g_cy, group in clusters
            if (
                len(group) >= max(1, support * .25)
                or (len(group) >= 2 and max(speech_similarity(x.text, getattr(x, "sample_time", None)) for x in group) >= .82)
                or any(abs(g_cy - sc) <= .025 for sc in band_sel_centers)
            )
            for b in group
        ]

    active_windows = []
    if source_only and source_segments:
        raw_windows = []
        for seg in source_segments:
            try:
                s_sec = float(seg.start.total_seconds())
                e_sec = float(seg.end.total_seconds())
            except AttributeError:
                s_sec = float(_ocr_field(seg, "start", 0.0) or 0.0)
                e_sec = float(_ocr_field(seg, "end", 0.0) or 0.0)
            if e_sec > s_sec:
                raw_windows.append((max(0.0, s_sec - 1.0), e_sec + 1.2))
        for w0, w1 in sorted(raw_windows):
            if active_windows and w0 <= active_windows[-1][1]:
                active_windows[-1] = (active_windows[-1][0], max(active_windows[-1][1], w1))
            else:
                active_windows.append((w0, w1))

    def in_active_speech_window(t_sec):
        if not active_windows:
            return True
        return any(w0 <= t_sec <= w1 for w0, w1 in active_windows)

    def active_frame_interval(left_idx, right_idx):
        if not active_windows:
            return True
        t_left = frame_times.get(left_idx, 0.0)
        t_right = frame_times.get(right_idx, float(timeline_duration or 0.0))
        return any(w0 <= t_right and w1 >= t_left for w0, w1 in active_windows)

    seed_heights = sorted(
        max(0.001, float(s.max_y_pct - s.y_pct))
        for s in source_seeds
        if float(s.max_y_pct - s.y_pct) > 0.005
    )
    median_seed_h = seed_heights[len(seed_heights) // 2] if seed_heights else 0.0
    max_seed_h = seed_heights[-1] if seed_heights else 0.0
    max_allowed_block_h = max(median_seed_h * 1.66, max_seed_h * 1.40) if median_seed_h > 0.0 else 1.0
    seed_cxs = sorted(
        (float(s.x_pct) + float(s.max_x_pct)) * 0.5
        for s in source_seeds
    )
    seed_anchor_cx = seed_cxs[len(seed_cxs) // 2] if seed_cxs else 0.5
    seeds_centered = bool(
        source_seeds
        and max(abs(((s.x_pct + s.max_x_pct) * 0.5) - seed_anchor_cx) for s in source_seeds) <= 0.08
    )
    seed_char_widths = sorted(
        float(s.max_x_pct - s.x_pct) / max(len(_visual_caption_key(s.text)), _visual_chinese_count(s.text), 1)
        for s in source_seeds
        if _visual_chinese_count(s.text) >= 4 and float(s.max_x_pct - s.x_pct) > 0.02
    )
    median_seed_char_w = seed_char_widths[len(seed_char_widths) // 2] if seed_char_widths else 0.0
    seed_rows = {(s.y_pct + s.max_y_pct) / 2: set() for s in source_seeds}
    seed_vertical = set()
    for seed in source_seeds:
        cy = (seed.y_pct + seed.max_y_pct) / 2
        seed_vertical.add((cy, seed.max_y_pct - seed.y_pct))
        seed_rows[cy].add((seed.x_pct + seed.max_x_pct) / 2)

    @lru_cache(maxsize=1024)
    def in_seed_row(center, height):
        return any(abs(center - y) <= min(height, h * 1.30) * .52 + .004 for y, h in seed_vertical)

    @lru_cache(maxsize=512)
    def horizontal_anchors(center):
        return sorted({x for y, values in seed_rows.items() if abs(center - y) <= .03 for x in values})

    def _rescue_split_single_cjk_blocks(raw_blocks):
        if len(raw_blocks) <= 1:
            return raw_blocks
        items = [copy.copy(b) for b in raw_blocks]
        used_single = set()
        for i, main_b in enumerate(items):
            if _visual_chinese_count(main_b.text) < 2 or float(main_b.prob) < 0.60:
                continue
            if _visual_watermark_text(main_b.text):
                continue
            my1, my2 = float(main_b.y_pct), float(main_b.max_y_pct)
            mh = my2 - my1
            if mh <= 0.0:
                continue
            mcy = (my1 + my2) * 0.5
            mx1, mx2 = float(main_b.x_pct), float(main_b.max_x_pct)
            for j, sub_b in enumerate(items):
                if i == j or j in used_single:
                    continue
                if _visual_chinese_count(sub_b.text) != 1 or float(sub_b.prob) < 0.50:
                    continue
                if _visual_watermark_text(sub_b.text):
                    continue
                sy1, sy2 = float(sub_b.y_pct), float(sub_b.max_y_pct)
                sh = sy2 - sy1
                if sh <= 0.0 or max(mh, sh) > min(mh, sh) * 1.65:
                    continue
                scy = (sy1 + sy2) * 0.5
                sx1, sx2 = float(sub_b.x_pct), float(sub_b.max_x_pct)
                gap_x = max(0.0, sx1 - mx2, mx1 - sx2)
                if abs(mcy - scy) <= min(0.016, max(mh, sh) * 0.35) and gap_x <= 0.065:
                    left_t, right_t = (sub_b.text, main_b.text) if sx1 <= mx1 else (main_b.text, sub_b.text)
                    main_b.x_pct = min(mx1, sx1)
                    main_b.max_x_pct = max(mx2, sx2)
                    main_b.y_pct = min(my1, sy1)
                    main_b.max_y_pct = max(my2, sy2)
                    main_b.text = f"{left_t}{right_t}".strip()
                    mx1, mx2 = main_b.x_pct, main_b.max_x_pct
                    my1, my2 = main_b.y_pct, main_b.max_y_pct
                    used_single.add(j)
        return [b for idx, b in enumerate(items) if idx not in used_single]

    def caption_blocks(blocks):
        selected = []
        selected_meta = []
        for block in _rescue_split_single_cjk_blocks(blocks):
            cjk_n = _visual_chinese_count(block.text)
            sim = speech_similarity(block.text, getattr(block, "sample_time", None)) if (source_only and cjk_n >= 4) else 0.0
            matches_speech = bool(
                source_only and ((cjk_n >= 6 and sim >= .8) or (cjk_n >= 4 and sim >= .88))
            )
            block_h = max(0.0, float(block.max_y_pct - block.y_pct))
            in_band = block.max_y_pct >= band.top - .035 and block.y_pct <= band.bottom + .035
            center = (block.y_pct + block.max_y_pct) / 2
            if source_only and source_seeds:
                in_band = (
                    (median_seed_h <= 0.0 or (median_seed_h * 0.56 <= block_h <= max_allowed_block_h))
                    and in_seed_row(center, block_h)
                )
            english = getattr(band, 'mode', '') == 'english_match'
            readable = (cjk_n >= 2 or
                        (english and sum(c.isascii() and c.isalpha() for c in block.text) >= 4))
            if (not (in_band or matches_speech) or block.prob < .60 or not readable
                    or _visual_watermark_text(block.text)):
                continue
            if source_only and not matches_speech and cjk_n >= 3 and sim < 0.55:
                px_w = max(0.0, float(block.max_x_pct - block.x_pct)) * max(width, 1)
                px_h = max(1.0, block_h * max(height, 1))
                char_units = max(len(_visual_caption_key(block.text)), cjk_n, 1)
                blk_char_w = max(0.0, float(block.max_x_pct - block.x_pct)) / char_units
                if (
                    px_w < px_h * cjk_n * 0.42
                    or (median_seed_char_w > 0.0 and blk_char_w < median_seed_char_w * 0.52)
                    or ("/" in str(block.text or "") and sim < 0.40)
                ):
                    continue
            cx = (block.x_pct + block.max_x_pct) / 2
            anchor_cx = seed_anchor_cx if (source_only and source_seeds) else .5
            dx = abs(cx - anchor_cx)
            if source_only and source_seeds:
                xs = horizontal_anchors(center)
                pos = bisect_left(xs, cx)
                for x in xs[max(0, pos - 1):pos + 1]:
                    dx = min(dx, abs(cx - x))
            off_center = (
                dx > (.145 if (source_only and seeds_centered) else .25)
                or (block.max_x_pct - block.x_pct < .25 and dx > .15)
            )
            if not matches_speech and off_center:
                continue
            selected.append(block)
            selected_meta.append((in_band, off_center, cjk_n))
        if source_only and any(in_b for in_b, _, _ in selected_meta):
            selected = [
                blk for blk, (in_b, off_c, cn) in zip(selected, selected_meta)
                if in_b or not (off_c and cn <= 5)
            ]
        return _merge_colinear_frame_blocks(selected)

    speech_intervals = sorted(
        (seg.start.total_seconds(), seg.end.total_seconds(), _visual_caption_key(seg.content))
        for seg in (source_segments or []) if hasattr(getattr(seg, "start", None), "total_seconds")
        and hasattr(getattr(seg, "end", None), "total_seconds") and getattr(seg, "content", None)
    )
    speech_starts = [start for start, _, _ in speech_intervals]

    def caption_signature(blocks):
        rows = []
        for block in caption_blocks(blocks):
            # Ignore subpixel OCR jitter and inline Latin flicker inside CJK cues;
            # any visible caption change or move still refines to the exact frame.
            raw_text = str(block.text or "")
            if _visual_chinese_count(raw_text) >= 2:
                sig_text = "".join(c for c in raw_text if "\u3400" <= c <= "\u9fff")
            else:
                sig_text = _visual_caption_key(raw_text)
            t = block.sample_time
            cue = bisect_left(speech_starts, t) - 1 if t is not None else -1
            # Relax tiny box jitter only on a complete, confidently matched
            # spoken line. Split lines in one utterance need every transition.
            if (cue < 0 or not (speech_intervals[cue][0] + .18 <= t <= speech_intervals[cue][1] - .18)
                    or block.prob < .93 or _visual_caption_key(raw_text) != speech_intervals[cue][2]):
                cue = -1
            rows.append((sig_text,
                         round(block.x_pct * 20), round(block.max_x_pct * 20),
                         round(block.y_pct * 25), round(block.max_y_pct * 25),
                         block.x_pct, block.max_x_pct, block.y_pct, block.max_y_pct, cue))
        return tuple(sorted(rows))

    def same_caption(left, right):
        if len(left) != len(right):
            return False
        for a, b in zip(left, right):
            if a[:5] == b[:5]:
                continue
            if (not source_only or a[9] < 0 or a[9] != b[9] or a[0] != b[0]
                    or max(abs(a[5] - b[5]), abs(a[6] - b[6])) * width > 2
                    or max(abs(a[7] - b[7]), abs(a[8] - b[8])) * height > 2):
                return False
        return True

    eff_fps = frame_count / max(float(duration or 0.0), 0.1)
    stable_gap = max(12, int(round(eff_fps * 0.42))) if source_only else None
    transition_cache = {}
    unsettled_targets = None
    max_transition_cache = 384
    cache_bytes = 96 * 1024**2
    try:
        import psutil
        if psutil.virtual_memory().available >= int(2.5 * 1024 * 1024 * 1024):
            max_transition_cache = 768
            cache_bytes *= 2
    except Exception:
        pass
    # Retain the exact OCR band and the neighbouring pixels used for colour
    # sampling. A 4K portrait input must not reserve hundreds of full frames.
    sw, sh = scaled_size
    cache_y0, cache_y1 = 0, sh
    if source_only and refine_roi is not None and sh >= 160:
        top, bottom = refine_roi
        y0, y1 = int(sh * top), math.ceil(sh * bottom)
        if bottom - top < .75 and y1 - y0 >= 64:
            pad = math.ceil(.005 * sh) + 12
            cache_y0, cache_y1 = max(0, y0 - pad), min(sh, y1 + pad)
    max_transition_cache = min(max_transition_cache, cache_bytes // max(1, 3 * sw * (cache_y1 - cache_y0)))

    def _ensure_unsettled_targets():
        nonlocal unsettled_targets
        if unsettled_targets is not None:
            return
        if 0 not in observations or (frame_count - 1) not in observations:
            return
        ordered_obs = sorted(observations)
        cand = []
        for l_idx, r_idx in zip(ordered_obs, ordered_obs[1:]):
            gap = r_idx - l_idx
            if gap <= 1:
                continue
            if same_caption(caption_signature(observations[l_idx]), caption_signature(observations[r_idx])):
                if stable_gap is None or gap <= stable_gap:
                    continue
                if active_windows and not active_frame_interval(l_idx, r_idx):
                    continue
            cand.extend(range(l_idx + 1, min(r_idx, l_idx + 1 + max_transition_cache - len(cand))))
            if len(cand) >= max_transition_cache:
                break
        unsettled_targets = set(cand)

    def _fetch_transition_sample(target_index):
        nonlocal timeline_duration, clock_warnings
        cached = transition_cache.pop(target_index, None)
        if cached is not None:
            image = cached[1]
            if (cache_y0 or cache_y1 != sh) and isinstance(image, np.ndarray):
                full = np.zeros((sh, *image.shape[1:]), dtype=image.dtype)
                full[cache_y0:cache_y1] = image
                image = full
            return (target_index, cached[0], image, True)
        _ensure_unsettled_targets()
        if last_decoded_index is not None and target_index <= last_decoded_index:
            reset_source_decoder()
        sample = None
        while last_decoded_index is None or last_decoded_index < target_index:
            next_sample = advance_source_frame(allow_tail_eof=True)
            if next_sample is None:
                eof_idx = last_decoded_index
                eof_pts = frame_times[eof_idx]
                _, _, eof_raw = source_frame_at(eof_idx)
                synth_pts = eof_pts + 0.001 * max(1, target_index - eof_idx)
                frame_times[target_index] = synth_pts
                if synth_pts >= timeline_duration:
                    timeline_duration = synth_pts + nominal_step
                if clock_warnings < 5:
                    logger.warning(
                        "[OCR_CLOCK] Source EOF at frame %d before header frame_count (%d); synthesizing monotonic sample for %d (pts=%.3fs)",
                        eof_idx, frame_count, target_index, synth_pts,
                    )
                    clock_warnings += 1
                return (target_index, synth_pts, eof_raw)
            sample = next_sample
            cur_idx = sample[0]
            if cur_idx == target_index:
                break
            if (
                unsettled_targets
                and cur_idx in unsettled_targets
                and cur_idx not in transition_cache
                and cur_idx not in observations
                and len(transition_cache) < max_transition_cache
            ):
                _, c_pts, c_raw = source_image(sample)
                c_scaled = (
                    cv2.resize(c_raw, scaled_size, interpolation=cv2.INTER_AREA)
                    if scale < 1
                    else c_raw
                )
                if isinstance(c_scaled, np.ndarray):
                    c_scaled = c_scaled[cache_y0:cache_y1].copy()
                transition_cache[cur_idx] = (c_pts, c_scaled)
        f_idx, f_pts, f_raw = source_image(sample)
        return (f_idx, f_pts, f_raw)

    def observe_frames(indices):
        for offset in range(0, len(indices), batch_size):
            samples = []
            for index in indices[offset:offset + batch_size]:
                if stopped():
                    raise RuntimeError("OCR stop requested")
                samples.append(_fetch_transition_sample(index))
            recognize_samples(samples, roi_bounds=refine_roi)
        return [observations[index] for index in indices]

    refine_min_gap = (
        _source_min_gap_frames(eff_fps)
        if (source_only and frame_count >= 60)
        else 1
    )
    refine_kwargs = dict(
        max_extra_frames=frame_count if source_only else 4000,
        max_stable_gap_frames=stable_gap,
        observe_batch=observe_frames,
        active_interval=active_frame_interval if active_windows else None,
    )
    if refine_min_gap > 1:
        refine_kwargs["min_gap_frames"] = refine_min_gap
    refine_kwargs["equivalent"] = same_caption
    try:
        refined, extra = refine_observations(observations, frame_count, None,
                                             caption_signature, stopped,
                                             **refine_kwargs)
    finally:
        transition_cache.clear()
    metrics["visual_boundary_frames"] = extra
    for blocks, left, right in observation_intervals(refined, None, timeline_duration, frame_times=frame_times):
        for block in blocks:
            block.visual_interval_start = left
            block.visual_interval_end = right
    all_blocks = [block for blocks in refined.values() for block in blocks]

    if source_only:
        tracks = []
        for blocks, left, right in observation_intervals(refined, None, timeline_duration, frame_times=frame_times):
            for block in caption_blocks(blocks):
                track = _tracking_ocr_block(block, left, right, block)
                track.geometry_verified = True
                # Spoken ASR cues keep their speech/TTS display lifetime; only
                # mute visual_sub_to_speech cues lock dialogue timing to OCR.
                track.visual_locked = False
                tracks.append(track)
        if refine_min_gap > 1 and frame_times:
            ordered_ref = sorted(refined)
            for idx_l, idx_r in zip(ordered_ref, ordered_ref[1:]):
                if not (1 < (idx_r - idx_l) <= refine_min_gap):
                    continue
                if same_caption(caption_signature(refined[idx_l]), caption_signature(refined[idx_r])):
                    continue
                t_l = float(frame_times.get(idx_l, 0.0))
                t_r = float(frame_times.get(idx_r, t_l))
                if t_r > t_l:
                    for block in caption_blocks(refined[idx_r]):
                        track = _tracking_ocr_block(block, t_l, t_r, block)
                        track.geometry_verified = True
                        track.visual_locked = False
                        tracks.append(track)
        metrics['source_timeline'] = dict(observed_frames=len(refined), track_count=len(tracks),
                                          duration=timeline_duration, max_stable_gap_frames=stable_gap,
                                          min_gap_frames=refine_min_gap)
        return tracks, float(band.top)

    recovered = recover_missing_subtitles_from_ocr(
        all_blocks=all_blocks,
        srt_segments=existing_segments or [],
        band=band,
        duration=timeline_duration,
        visual_sub_to_speech=True,
    )
    segments = [
        _subtitle_from_recovery(rec, index=position + 1, visual_mode=True)
        for position, rec in enumerate(recovered)
    ]
    logger.info("Visual OCR-to-TTS recovered %d subtitle cues", len(segments))
    return segments, float(getattr(band, "top", 0.85) or 0.85)


def _ocr_segment_id(seg, ordinal):
    sid = getattr(seg, 'index', None)
    return sid if sid is not None else ordinal


def _decoded_occurrence(cap, crop_offset, scale):
    # Metadata is diagnostic only; exact input equality decides every reuse.
    try:
        index = float(cap.get(cv2.CAP_PROP_POS_FRAMES)) - 1
        pts = float(cap.get(cv2.CAP_PROP_POS_MSEC)) / 1000.
        if not math.isfinite(index) or index < 0 or not math.isfinite(pts) or pts < 0:
            return (0, None, None, crop_offset, scale)
        return (0, index, pts, crop_offset, scale)
    except (KeyError, TypeError, ValueError):
        return (0, None, None, crop_offset, scale)

def _ocr_stopped():
    prefixes = (f"{__package__}.", "") if __package__ else ("",)
    for prefix in prefixes:
        shared_state = sys.modules.get(prefix + "shared_state")
        batch_control = sys.modules.get(prefix + "batch_control")
        if shared_state is not None and batch_control is not None and hasattr(batch_control, "stop_check"):
            predicate = batch_control.stop_check.get()
            return bool(getattr(shared_state, 'stop_requested', False)) or bool(predicate and predicate())
    try:
        from . import shared_state
        from .batch_control import stop_check
    except (ImportError, ValueError):
        try:
            import shared_state
            from batch_control import stop_check
        except (ImportError, ValueError):
            shared_state = None
            stop_check = None
    predicate = stop_check.get() if stop_check else None
    return bool(shared_state and getattr(shared_state, 'stop_requested', False)) or bool(predicate and predicate())


@dataclass
class _OcrFrameBatch:
    """Bounded frame batches and early ROI state for one OCR invocation."""
    width: int
    height: int
    srt_segments: object
    segment_texts: dict
    is_adaptive: bool
    ocr_strategy: str
    fps: float
    duration: float
    metrics: dict
    crop_y_start: int = 0
    crop_y_end: int = 0
    captured_frames: list = field(default_factory=list)
    captured_occurrences: list = field(default_factory=list)
    recognized_samples: list = field(default_factory=list)
    early_band_checked: bool = False
    early_band_locked: bool = False
    sampled_seg_indices: set = field(default_factory=set)
    block_colors: dict = field(default_factory=dict)

    def __post_init__(self):
        self.crop_y_end = self.height

    def _read_coarse_batch(self):
        """Spend server-recognizer samples on cues whose endpoints disagree."""
        frames = self.captured_frames
        by_cue = {}
        if self.ocr_strategy == "full" and not self.is_adaptive:
            for i, sample in enumerate(frames):
                by_cue.setdefault(sample[4], []).append(i)
        interiors = set()
        for indices in by_cue.values():
            if len(indices) < 3:
                continue
            # Inspect the entire picture cheaply before splitting a model batch.
            # Cuts, moving captions and new lines keep the original dense batch.
            previews = [cv2.resize(frames[i][2], (160, 160), interpolation=cv2.INTER_AREA)
                        for i in indices]
            for offset, i in enumerate(indices[1:-1], 1):
                if all(cv2.norm(previews[offset], edge, cv2.NORM_INF) <= 12
                       for edge in (previews[0], previews[-1])):
                    interiors.add(i)
        rows = [None] * len(frames)

        def recognize(indices):
            if not indices:
                return
            with observation_occurrences([self.captured_occurrences[i] for i in indices]):
                results = _readtext_batch([frames[i][2] for i in indices])
            if len(results) != len(indices):
                raise RuntimeError("OCR returned incomplete frame results")
            for i, result in zip(indices, results):
                rows[i] = result

        recognize([i for i in range(len(frames)) if i not in interiors])
        retry = []
        for indices in by_cue.values():
            skipped = [i for i in indices[1:-1] if i in interiors]
            if not skipped:
                continue
            first, last = indices[0], indices[-1]
            text = _visual_caption_key(frames[first][3].content)
            def confirmed_box(index):
                # Logos, a second line or an uncertain reading require all
                # scheduled samples. The dense pass still measures lifetimes.
                found = rows[index]
                if len(found) == 1 and len(text) >= 4:
                    box, value, prob = found[0]
                    if prob >= .94 and _visual_caption_key(value) == text:
                        return np.asarray(box, dtype=float)
                return None
            a, b = confirmed_box(first), confirmed_box(last)
            if a is None or b is None or a.shape != (4, 2) or b.shape != a.shape or np.max(np.abs(a - b)) > 3:
                retry.extend(skipped)
                continue
            # Confirm at native resolution inside the recognized box. A
            # one-character edit must not disappear in the small preview.
            x0, y0 = np.floor(np.minimum(a, b).min(axis=0)).astype(int)
            x1, y1 = np.ceil(np.maximum(a, b).max(axis=0)).astype(int) + 1
            region = np.s_[max(0, y0):y1, max(0, x0):x1]
            for i in skipped:
                roi = frames[i][2][region]
                if roi.size and all(cv2.norm(roi, frames[j][2][region], cv2.NORM_INF) <= 10 for j in (first, last)):
                    self.metrics["coarse_interior_skips"] = self.metrics.get("coarse_interior_skips", 0) + 1
                else:
                    retry.append(i)
        recognize(sorted(retry))
        return rows

    def flush_frames(self):
        if not self.captured_frames:
            return
        if _ocr_stopped():
            raise RuntimeError('OCR stop requested')
        results = self._read_coarse_batch()
        for item, rows in zip(self.captured_frames, results):
            if rows is None:
                continue
            current_time, scale_ratio, proc_frame, target_seg, seg_idx, crop_offset = item
            try:
                sample_id = _ocr_segment_id(target_seg, seg_idx)
                for row_pos, mb in enumerate(normalized_rows(rows, scale_ratio, crop_offset, self.width, self.height)):
                    bg_ass, fg_ass = _sample_box_bg_colors(
                        proc_frame,
                        scale_ratio,
                        crop_offset,
                        self.width,
                        self.height,
                        mb["x_pct"],
                        mb["max_x_pct"],
                        mb["y_pct"],
                        mb["max_y_pct"],
                    )
                    if bg_ass:
                        self.block_colors[(round(float(current_time), 4), sample_id, row_pos)] = (bg_ass, fg_ass)
                        self.block_colors[(round(float(current_time), 4), sample_id, str(mb.get("text", "")))] = (bg_ass, fg_ass)
            except Exception:
                pass
            self.recognized_samples.append((current_time, scale_ratio, target_seg, seg_idx, rows, crop_offset))
        self.captured_frames.clear()
        self.captured_occurrences.clear()

        # Early Subtitle Band Lock: khi video có >= 16 câu thoại ở chế độ 'full'
        # và sau 24 frame đầu tiên đã xác lập được dải phụ đề cố định độ tin cậy cao,
        # khóa ROI theo trục dọc và chỉ lấy 1 mẫu/câu cho phần còn lại để tăng tốc 2.5x.
        if (
            not self.early_band_checked
            and not self.is_adaptive
            and self.ocr_strategy == "full"
            and len(self.srt_segments) >= 16
            and len(self.recognized_samples) >= 24
        ):
            self.early_band_checked = True
            try:
                early_blocks = []
                for c_time, s_ratio, t_seg, s_idx, r_rows, c_off in self.recognized_samples:
                    s_id = _ocr_segment_id(t_seg, s_idx)
                    for mb in normalized_rows(r_rows, s_ratio, c_off, self.width, self.height):
                        eb = OCRBlock(
                            **mb,
                            start=c_time - 1.2,
                            end=c_time + 1.2,
                            sample_segment_id=s_id,
                            sample_time=c_time,
                        )
                        eb.sample_in_cue = (
                            t_seg.start.total_seconds() <= c_time < t_seg.end.total_seconds()
                        )
                        early_blocks.append(eb)
                early_band = select_chinese_subtitle_band(
                    blocks=early_blocks,
                    segment_texts=self.segment_texts,
                    frame_width=self.width,
                    frame_height=self.height,
                    default_top=0.75,
                    default_bottom=0.82,
                )
                if (
                    getattr(early_band, "mode", "") == "asr_match"
                    and getattr(early_band, "support", 0) >= 10
                    and (float(getattr(early_band, "bottom", 1.0)) - float(getattr(early_band, "top", 0.0))) <= 0.10
                ):
                    self.early_band_locked = True
                    self.crop_y_start = max(0, int((float(early_band.top) - 0.18) * self.height))
                    self.crop_y_end = min(self.height, math.ceil((float(early_band.bottom) + 0.18) * self.height))
                    logger.info(
                        "⚡ Early Subtitle Band Lock kích hoạt sau %d frame (support=%d, Y=%.3f..%.3f) -> ROI [%d:%d], 1 sample/cue cho phần còn lại",
                        len(self.recognized_samples),
                        early_band.support,
                        early_band.top,
                        early_band.bottom,
                        self.crop_y_start,
                        self.crop_y_end,
                    )
            except Exception as eb_err:
                logger.debug("Early Subtitle Band Lock check skipped: %s", eb_err)


@stage("ocr", cleanup=release_ocr_reader)
@ocr_proxy
@video_observations
def perform_video_ocr(video_path, target_lang='vi', sample_rate=1.0, api_key=None, srt_segments=None, visual_sub_to_speech=False, **kwargs):
    logger.info(f"Bắt đầu OCR toàn diện trên video {video_path}")

    cap, fps, width, height, duration = _open_ocr_video(video_path, kwargs)
    all_blocks = []
    if visual_sub_to_speech and not srt_segments:
        logger.info("Visual OCR-to-TTS mode active: no speech transcript")
        v_metrics = kwargs.setdefault('metrics', {})
        try:
            visual_segments, visual_main_y = _perform_visual_subtitle_ocr(
                cap, width, height, duration, [], _ocr_stopped, metrics=v_metrics
            )
        finally:
            cap.release()
        if not visual_segments:
            logger.warning("Visual OCR-to-TTS completed but found zero dynamic captions")
            return [], width, height, 0.85
        normalize_visual_speech_timing(visual_segments, duration=duration)
        visual_segments.sort(key=lambda item: item.start)
        for idx, seg in enumerate(visual_segments, start=1):
            seg.index = idx
        logger.info("Visual OCR-to-TTS pipeline complete: %d cues recovered", len(visual_segments))
        return visual_segments, width, height, visual_main_y
    ocr_strategy = _choose_ocr_strategy(video_path, duration, srt_segments, kwargs)
    sampling = _ocr_target_timestamps(cap, srt_segments, duration, kwargs, ocr_strategy)
    if sampling is None:
        return [], width, height, 0.85
    target_timestamps, is_adaptive, metrics = sampling
    metrics["duration"] = float(duration or 0.0)
    segment_texts = _ocr_segment_texts(srt_segments)
    batch = _OcrFrameBatch(width, height, srt_segments, segment_texts, is_adaptive,
                           ocr_strategy, fps, duration, metrics)
    _collect_ocr_samples(cap, batch, target_timestamps)
    _append_ocr_recognized(batch.recognized_samples, all_blocks, batch.width, batch.height, block_colors=batch.block_colors)
    observation_times = {}
    for item in batch.recognized_samples:
        observation_times.setdefault(_ocr_segment_id(item[2], item[3]), set()).add(item[0])
    sampled_ids = set(observation_times)
    batch.recognized_samples.clear()

    band = select_chinese_subtitle_band(
        blocks=all_blocks,
        segment_texts=batch.segment_texts,
        frame_width=batch.width,
        frame_height=batch.height,
        default_top=0.75,
        default_bottom=0.82,
    )
    band = _rescue_ocr_coordinates(video_path, batch, band, all_blocks, observation_times, sampled_ids)
    _initialize_ocr_geometry(batch, band, sampled_ids, all_blocks)
    main_y_pct = _apply_ocr_subtitle_band(batch, band, observation_times, all_blocks)
    will_scan_source_timeline = bool(
        ocr_strategy != 'smart_skip' and srt_segments
        and getattr(band, 'support', 0) > 0 and getattr(band, 'mode', '') != 'default'
    )
    # Save unresolved evidence before attempting lifetime acquisition.
    _report_ocr_geometry(
        srt_segments, all_blocks, band,
        {**kwargs, 'strict_geometry': False} if will_scan_source_timeline else kwargs,
        metrics,
    )
    # Keep smart-skip's bounded per-cue workload for long videos.
    if will_scan_source_timeline:
        source_cap, _, _, _, _ = _open_ocr_video(video_path, kwargs)
        source_started = time.monotonic()
        try:
            source_tracks, _ = _perform_visual_subtitle_ocr(
                source_cap, width, height, duration, [], _ocr_stopped, metrics=metrics,
                source_band=band, source_segments=srt_segments)
            _attach_source_caption_tracks(srt_segments, source_tracks)
        except Exception:
            metrics['source_timeline_seconds'] = round(time.monotonic() - source_started, 3)
            _save_failed_source_timeline_metrics(kwargs, metrics)
            raise
        finally:
            source_cap.release()
        metrics['source_timeline_seconds'] = round(time.monotonic() - source_started, 3)
        _report_ocr_geometry(srt_segments, all_blocks, band, kwargs, metrics)
    return [], width, height, main_y_pct


def _open_ocr_video(video_path, kwargs):
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        cap.release()
        raise RuntimeError('OCR cannot open video; mask coordinates not verified')

    fps = cap.get(cv2.CAP_PROP_FPS)
    if not fps or fps < 1: fps = 30
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    frame_count_key = getattr(cv2, "CAP_PROP_FRAME_COUNT", None)
    # Frame count / nominal FPS underestimates the timeline of VFR inputs.
    duration = float(kwargs.get("_source_duration", 0) or 0)
    if not math.isfinite(duration) or duration <= 0:
        duration = cap.get(frame_count_key) / fps if frame_count_key is not None else 0
    if width <= 0 or height <= 0:
        cap.release()
        raise ValueError("Video has invalid dimensions")
    return cap, fps, width, height, duration


def _choose_ocr_strategy(video_path, duration, srt_segments, kwargs):
    # === TỐI ƯU HÓA SIÊU TỐC OCR THEO TỪNG ĐOẠN THOẠI (SMART SKIP OCR) ===
    short_thresh = float(os.getenv("V1_SHORT_MAX_SECONDS", "420.0"))
    effective_duration = duration
    if effective_duration <= 0 and srt_segments:
        try:
            effective_duration = max(s.end.total_seconds() for s in srt_segments)
        except Exception:
            pass

    if effective_duration > 0 and effective_duration <= short_thresh:
        ocr_strategy = "full"
        logger.info("Chế độ OCR cho video ngắn (%.1fs <= %.0fs): 'full' (đã tắt smart_skip)", effective_duration, short_thresh)
    else:
        ocr_strategy = kwargs.get("ocr_strategy")
        if not ocr_strategy or ocr_strategy == "auto":
            try:
                try:
                    from backend.job_config_service import resolve_job_frozen_config
                except ImportError:
                    from job_config_service import resolve_job_frozen_config
                frozen = resolve_job_frozen_config(video_path)
                if frozen and "effective_config" in frozen and "planned_pipeline" in frozen["effective_config"]:
                    ocr_strategy = frozen["effective_config"]["planned_pipeline"].get("ocr_strategy")
                elif frozen and "routing" in frozen and frozen["routing"]:
                    ocr_strategy = frozen["routing"].get("planned_pipeline", {}).get("ocr_strategy")
            except Exception:
                pass

        if not ocr_strategy or ocr_strategy == "auto":
            try:
                from .v1_feature_flags import get_feature_flags
            except ImportError:
                try:
                    from v1_feature_flags import get_feature_flags
                except ImportError:
                    get_feature_flags = lambda: {}
            flags = get_feature_flags()
            enable_smart = flags.get("V1_SMART_SKIP_OCR")
            if enable_smart is None:
                enable_smart = os.getenv("V1_SMART_SKIP_OCR", os.getenv("ENABLE_SMART_SKIP_OCR", "true")).strip().lower() in ("1", "true", "yes", "on")
            else:
                enable_smart = bool(enable_smart)

            if effective_duration > short_thresh and enable_smart:
                ocr_strategy = "smart_skip"
            else:
                ocr_strategy = "full"

    logger.info("Chế độ OCR đã chọn: '%s' (effective_duration=%.1fs, caller=%s)", ocr_strategy, effective_duration, kwargs.get("ocr_strategy"))
    return ocr_strategy


def _ocr_target_timestamps(cap, srt_segments, duration, kwargs, ocr_strategy):
    target_timestamps = []
    if "adaptive" in kwargs:
        is_adaptive = bool(kwargs["adaptive"])
    else:
        is_adaptive = (ocr_strategy != "smart_skip")
    metrics = kwargs.get('metrics')
    if metrics is None:
        metrics = {}
    interval = max(0.08, min(0.5, float(os.getenv("OCR_TRACK_INTERVAL", "0.2"))))

    if srt_segments:
        # Cover every speech segment; process recognition in bounded batches.
        interval = max(0.1, min(5.0, float(os.getenv("V1_OCR_TRACK_INTERVAL", "0.55"))))
        max_samples_per_cue = max(1, int(os.getenv("V1_OCR_MAX_SAMPLES_PER_SEGMENT", "8")))
        total_segs = len(srt_segments)
        for seg_idx, seg in enumerate(srt_segments):
            s = seg.start.total_seconds()
            e = seg.end.total_seconds()
            if e <= s:
                continue

            if duration > 0:
                e = min(e, duration)
            cue_dur = max(0.1, e - s)
            # Smart mode saves extra samples, NEVER the only geometry sample.
            if ocr_strategy == 'smart_skip':
                count = 1
            elif cue_dur <= 2.05:
                count = min(max_samples_per_cue, max(1, math.ceil(cue_dur / 1.2)))
            else:
                count = min(max_samples_per_cue, max(3, math.ceil(cue_dur / interval)))
            if not is_adaptive:
                # Explicit coarse mode keeps a bounded scan per speech cue.
                count = min(count, 4)
            for t in sample_times(s, e, count):
                target_timestamps.append((t, seg, seg_idx))
        if ocr_strategy == 'smart_skip':
            logger.info('Smart OCR: one mandatory full-frame geometry sample per cue (%d cues)', total_segs)
    else:
        # Without a transcript there is no reliable way to distinguish scene text.
        cap.release()
        return None
    return target_timestamps, is_adaptive, metrics


def _ocr_segment_texts(srt_segments):
    segment_texts = {}
    if srt_segments:
        for idx, seg in enumerate(srt_segments):
            s_id = getattr(seg, 'index', None)
            s_key = s_id if s_id is not None else idx
            segment_texts[s_key] = str(getattr(seg, 'content', '') or '').strip()

        # A short ASR interjection may be printed with the next full sentence.
        # Only borrow immediate contiguous speech; never seed from arbitrary scene text.
        for idx, seg in enumerate(srt_segments):
            key = getattr(seg, "index", None)
            key = key if key is not None else idx
            own = segment_texts[key]
            if len("".join(c for c in own if "\u3400" <= c <= "\u9fff")) <= 4:
                context = [own]
                if idx and (seg.start - srt_segments[idx - 1].end).total_seconds() <= .3:
                    context.insert(0, str(srt_segments[idx - 1].content))
                if idx + 1 < len(srt_segments) and (srt_segments[idx + 1].start - seg.end).total_seconds() <= .3:
                    context.append(str(srt_segments[idx + 1].content))
                segment_texts[key] = " ".join(context)
    return segment_texts


def _read_ocr_frame_at(cap, current_time, fps):
    """Return the frame a seek to ``current_time`` would return.

    Timestamps that lie a little ahead are reached by decoding forward
    (grab only), which avoids a keyframe seek per sample on long-GOP sources.
    """
    from config.env import env_float
    fps = max(float(fps or 30.0), 1.0)
    target_frame = math.floor(current_time * fps + 0.5)
    max_skip = env_float("V1_OCR_SEQUENTIAL_MAX_SKIP_S", 12.0)
    grab, retrieve = getattr(cap, "grab", None), getattr(cap, "retrieve", None)
    position_frame = round(float(cap.get(cv2.CAP_PROP_POS_MSEC) or 0.0) / 1000.0 * fps)
    if (max_skip > 0 and callable(grab) and callable(retrieve)
            and position_frame < target_frame <= position_frame + max_skip * fps):
        stalled = 0
        last_pos = position_frame
        for _ in range(int(math.ceil(max_skip * fps)) + 2):
            if not grab():
                break
            cur_pos = round(float(cap.get(cv2.CAP_PROP_POS_MSEC) or 0.0) / 1000.0 * fps)
            if cur_pos >= target_frame:
                return retrieve()
            if cur_pos <= last_pos:
                stalled += 1
                if stalled >= 5:
                    break
            else:
                stalled = 0
                last_pos = cur_pos
    cap.set(cv2.CAP_PROP_POS_MSEC, current_time * 1000)
    return cap.read()


def _collect_ocr_samples(cap, batch, target_timestamps):
    if batch.is_adaptive:
        try:
            from .ocr_adaptive import collect_adaptive_samples
        except ImportError:
            from ocr_adaptive import collect_adaptive_samples
        samples = collect_adaptive_samples(cap, batch.srt_segments, batch.width, batch.height,
                                          batch.fps, batch.duration, _readtext_batch, _ocr_stopped, batch.metrics)
        batch.recognized_samples.extend((t, ratio, seg, idx, holder['rows'], 0)
                                  for t, ratio, seg, idx, holder in samples)
        target_timestamps = []

    try:
        for current_time, target_seg, seg_idx in target_timestamps:
            if _ocr_stopped():
                cap.release()
                raise RuntimeError('OCR stop requested')

            if batch.early_band_locked and seg_idx in batch.sampled_seg_indices:
                continue

            ret, frame = _read_ocr_frame_at(cap, current_time, batch.fps)
            if not ret:
                cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, (current_time - 0.2)) * 1000)
                ret, frame = cap.read()
            if not ret:
                logger.warning('Could not decode OCR verification frame at %.2fs, skipping frame sample', current_time)
                continue

            batch.sampled_seg_indices.add(seg_idx)

            # Include both edges; bottom captions used to be clipped before OCR.
            cropped_frame = frame[batch.crop_y_start:batch.crop_y_end, :]

            # Bounded GPU input; higher-resolution rescue only for missing cues.
            orig_crop_h, orig_crop_w = cropped_frame.shape[:2]
            scale_ratio = 1.0
            if orig_crop_w > 960:
                scale_ratio = 960.0 / orig_crop_w
                target_w = 960
                target_h = int(orig_crop_h * scale_ratio)
                proc_frame = cv2.resize(cropped_frame, (target_w, target_h), interpolation=cv2.INTER_AREA)
            else:
                proc_frame = cropped_frame

            batch.captured_frames.append((current_time, scale_ratio, proc_frame, target_seg, seg_idx, batch.crop_y_start))
            batch.captured_occurrences.append(_decoded_occurrence(cap, batch.crop_y_start, scale_ratio))
            if len(batch.captured_frames) >= 12:
                batch.flush_frames()

    finally:
        cap.release()
    batch.flush_frames()
    if target_timestamps and not batch.captured_frames and not batch.recognized_samples:
        raise RuntimeError("Could not decode any video frames for OCR verification")


def _append_ocr_recognized(samples, all_blocks, width, height, block_colors=None):
    color_lookup = block_colors if isinstance(block_colors, dict) else {}
    for current_time, scale_ratio, target_seg, seg_idx, results, crop_offset in samples:
        sample_id = _ocr_segment_id(target_seg, seg_idx)
        t_key = round(float(current_time), 4)
        for row_pos, mb in enumerate(normalized_rows(results, scale_ratio, crop_offset, width, height)):
            bg_ass, fg_ass = color_lookup.get(
                (t_key, sample_id, row_pos),
                color_lookup.get((t_key, sample_id, str(mb.get("text", ""))), (None, None)),
            )
            block = OCRBlock(**mb, start=current_time - 1.2,
                             end=current_time + 1.2,
                             sample_segment_id=sample_id,
                             sample_time=current_time,
                             bg_color_ass=bg_ass,
                             text_contrast_color_ass=fg_ass)
            block.sample_in_cue = (target_seg.start.total_seconds() <= current_time
                                   < target_seg.end.total_seconds())
            all_blocks.append(block)


def _rescue_ocr_coordinates(video_path, batch, band, all_blocks, observation_times, sampled_ids):
    # Rescue only missing coordinates: two in-cue samples, higher resolution,
    # established subtitle ROI (or full frame if no reliable track exists).
    missing = [(i, seg) for i, seg in enumerate(batch.srt_segments)
               if _ocr_segment_id(seg, i) not in band.selected_by_segment]
    # A stable band narrows the rescue ROI; it does not prove the missing cue's
    # coordinates. Keep the in-cue rescue even when neighbouring cues are clear.
    if missing and not (batch.ocr_strategy == "full" and band.support == 0 and len(batch.srt_segments) >= 3):
        logger.info('OCR geometry rescue: %d/%d cues, GPU only', len(missing), len(batch.srt_segments))
        rescue_cap = cv2.VideoCapture(video_path)
        if not rescue_cap.isOpened():
            rescue_cap.release()
            raise RuntimeError('OCR rescue cannot open video')
        roi_start = max(0, int((band.top - .08) * batch.height)) if band.support else 0
        roi_end = min(batch.height, math.ceil((band.bottom + .08) * batch.height)) if band.support else batch.height
        try:
            for seg_idx, target_seg in missing:
                if _ocr_stopped():
                    raise RuntimeError('OCR stop requested')
                end = target_seg.end.total_seconds()
                if batch.duration > 0:
                    end = min(end, batch.duration)
                for current_time in rescue_times(target_seg.start.total_seconds(), end):
                    rescue_cap.set(cv2.CAP_PROP_POS_MSEC, current_time * 1000)
                    ok, frame = rescue_cap.read()
                    if not ok:
                        rescue_cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, (current_time - 0.2)) * 1000)
                        ok, frame = rescue_cap.read()
                    if not ok:
                        logger.warning('Could not decode OCR rescue frame at %.2fs, skipping frame sample', current_time)
                        continue
                    crop = frame[roi_start:roi_end, :]
                    scale_ratio = min(1., 1280. / batch.width)
                    proc = cv2.resize(crop, (round(batch.width * scale_ratio), max(1, round((roi_end-roi_start) * scale_ratio))), interpolation=cv2.INTER_AREA) if scale_ratio < 1 else crop
                    batch.captured_frames.append((current_time, scale_ratio, proc, target_seg, seg_idx, roi_start))
                    batch.captured_occurrences.append(_decoded_occurrence(rescue_cap, roi_start, scale_ratio))
                    if len(batch.captured_frames) >= 12:
                        batch.flush_frames()
            batch.flush_frames()
        finally:
            rescue_cap.release()
        for item in batch.recognized_samples:
            observation_times.setdefault(_ocr_segment_id(item[2], item[3]), set()).add(item[0])
        sampled_ids.update(observation_times)
        _append_ocr_recognized(batch.recognized_samples, all_blocks, batch.width, batch.height, block_colors=batch.block_colors)
        band = select_chinese_subtitle_band(all_blocks, batch.segment_texts, batch.width, batch.height)
    return band


def _initialize_ocr_geometry(batch, band, sampled_ids, all_blocks):
    for idx, seg in enumerate(batch.srt_segments):
        sid = _ocr_segment_id(seg, idx)
        seg.best_block = None
        seg.tracking_blocks = []
        seg.ocr_mask_status = ('located' if sid in band.selected_by_segment else
                               'unresolved' if sid not in sampled_ids or has_caption_evidence(all_blocks, sid, band)
                               else 'no_caption_evidence')


def _apply_ocr_subtitle_band(batch, band, observation_times, all_blocks):
    if band.support > 0 and band.mode != "default":
        global_med_top = band.top
        global_med_bottom = band.bottom
        main_y_pct = global_med_top
        logger.info(f"🎯 Global Subtitle Band detected ({band.mode}, support={band.support}): Top={global_med_top:.3f}, Bottom={global_med_bottom:.3f}")

        if batch.srt_segments:
            import re as _re
            from difflib import SequenceMatcher as _SequenceMatcher

            def _cjk_only(text):
                return "".join(_re.findall(r"[\u4e00-\u9fff\u3400-\u4dbf]", str(text or "")))

            def _maybe_correct_asr_from_ocr(seg_obj, selected_rows, best_row, seg_start=None, seg_end=None, prev_asr="", next_asr=""):
                asr_text = str(getattr(seg_obj, "content", "") or "").strip()
                asr_cjk = _cjk_only(asr_text)
                if len(asr_cjk) < 2:
                    return
                rows = list(selected_rows or [])

                def record_review(status, reason, candidate="", evidence=()):
                    seg_obj.ocr_text_review = {
                        "status": status, "reason": reason, "asr_text": asr_text,
                        "caption_text": candidate,
                        "sample_times": sorted(set(float(r["sample_time"]) for r in evidence)),
                    }

                # A best box can represent a different time in the same subtitle
                # band. Never revive it after all observations were out of cue.
                if not rows and best_row:
                    rows = [best_row]
                if seg_start is not None and seg_end is not None:
                    in_cue = [
                        r for r in rows
                        if r.get("sample_time") is not None
                        and (seg_start + 0.04) <= float(r["sample_time"]) <= (seg_end - 0.04)
                    ]
                    if not in_cue:
                        in_cue = [
                            r for r in rows
                            if r.get("sample_time") is not None
                            and seg_start <= float(r["sample_time"]) <= seg_end
                        ]
                    rows = in_cue
                    if not rows:
                        record_review("kept_asr", "no_in_cue_caption")
                        return
                prev_cjk_seg = _cjk_only(prev_asr)
                next_cjk_seg = _cjk_only(next_asr)
                ordered_texts = []
                ordered_probs = []
                for row in rows:
                    prob = float(row.get("prob", 0.0) or 0.0)
                    txt = str(row.get("text", "") or "").strip()
                    txt_cjk = _cjk_only(txt)
                    if prob < 0.80 or len(txt_cjk) < 2:
                        continue
                    if len(rows) > 1:
                        adj_match = (
                            (prev_cjk_seg and _SequenceMatcher(None, txt_cjk, prev_cjk_seg).ratio() >= 0.65)
                            or (next_cjk_seg and _SequenceMatcher(None, txt_cjk, next_cjk_seg).ratio() >= 0.65)
                        )
                        own_match = _SequenceMatcher(None, txt_cjk, asr_cjk).ratio()
                        if adj_match and own_match < 0.65:
                            continue
                    if not ordered_texts:
                        ordered_texts.append(txt)
                        ordered_probs.append(prob)
                    else:
                        prev_cjk = _cjk_only(ordered_texts[-1])
                        if txt_cjk == prev_cjk:
                            ordered_probs[-1] = max(ordered_probs[-1], prob)
                            continue
                        if prev_cjk in txt_cjk:
                            ordered_texts[-1] = txt
                            ordered_probs[-1] = max(ordered_probs[-1], prob)
                        elif txt_cjk in prev_cjk:
                            ordered_probs[-1] = max(ordered_probs[-1], prob)
                            continue
                        elif _SequenceMatcher(None, txt_cjk, prev_cjk).ratio() >= 0.75:
                            if prob > ordered_probs[-1]:
                                ordered_texts[-1] = txt
                                ordered_probs[-1] = prob
                            continue
                        else:
                            ordered_texts.append(txt)
                            ordered_probs.append(prob)
                if not ordered_texts:
                    return
                avg_prob = sum(ordered_probs) / len(ordered_probs)
                if avg_prob < 0.85:
                    return
                combined_ocr = "，".join(ordered_texts)
                ocr_cjk = _cjk_only(combined_ocr)
                if not ocr_cjk or ocr_cjk == asr_cjk:
                    return
                if len(ocr_cjk) > len(asr_cjk) * 1.35 + 1:
                    record_review("kept_asr", "caption_exceeds_speech", combined_ocr)
                    return
                # Never truncate a longer ASR sentence with a partial OCR fragment
                if ocr_cjk in asr_cjk and len(ocr_cjk) < len(asr_cjk):
                    return
                if len(ocr_cjk) < len(asr_cjk) * 0.72 and asr_cjk not in ocr_cjk:
                    return
                it = iter(asr_cjk)
                if len(ocr_cjk) <= len(asr_cjk) and all(ch in it for ch in ocr_cjk):
                    return
                sim = _SequenceMatcher(None, asr_cjk, ocr_cjk).ratio()
                # Similarity of CJK alone hides OCR damage to numbers and Latin
                # (90 -> 9日, 尺 -> R). Apply substitutions to the ASR string,
                # preserving its punctuation, prefix/suffix and every non-CJK
                # token. Insertions/deletions need a separate content review.
                if min(len(asr_cjk), len(ocr_cjk)) >= 4 and 0.80 <= sim < 0.99:
                    token_pattern = r"[\w]"
                    asr_matches = list(_re.finditer(token_pattern, asr_text))
                    asr_tokens = [m.group() for m in asr_matches]
                    ocr_tokens = _re.findall(token_pattern, combined_ocr)
                    if len(asr_tokens) != len(ocr_tokens):
                        record_review("kept_asr", "caption_changes_token_count", combined_ocr)
                        return
                    changes = [(i, before, after) for i, (before, after) in
                               enumerate(zip(asr_tokens, ocr_tokens)) if before != after]
                    if any(not _cjk_only(before) or not _cjk_only(after)
                           for _, before, after in changes):
                        record_review("kept_asr", "caption_changes_non_cjk", combined_ocr)
                        return
                    # More than one glyph can be OCR corruption rather than a
                    # homophone. Require the same caption at independent times;
                    # repeated boxes from one image do not establish consensus.
                    evidence = [r for r in rows
                                if float(r.get("prob", 0.0) or 0.0) >= 0.85
                                and r.get("sample_time") is not None
                                and _re.findall(token_pattern, str(r.get("text", ""))) == ocr_tokens]
                    times = sorted(set(round(float(r["sample_time"]), 3) for r in evidence))
                    if len(changes) > 1 and (len(times) < 2 or times[-1] - times[0] < 0.25):
                        record_review("kept_asr", "multiple_glyphs_without_consensus", combined_ocr, evidence)
                        return
                    repaired = list(asr_text)
                    for i, _, after in changes:
                        repaired[asr_matches[i].start()] = after
                    repaired = "".join(repaired)
                    record_review("corrected", "cjk_substitution", combined_ocr, evidence)
                    logger.info(f"OCR Homophone Auto-Correct: '{asr_text}' -> '{repaired}' (sim={sim:.2f}, prob={avg_prob:.2f})")
                    seg_obj.content = repaired

            for idx, seg in enumerate(batch.srt_segments):
                s_id = getattr(seg, 'index', None)
                s_key = s_id if s_id is not None else idx
                b = band.selected_by_segment.get(s_key)

                seg_s = max(0.0, seg.start.total_seconds() - 0.3)
                next_start = (batch.srt_segments[idx + 1].start.total_seconds()
                              if idx + 1 < len(batch.srt_segments) else batch.duration)
                seg_e = min(seg.end.total_seconds() + 0.4, next_start) if next_start > seg.end.total_seconds() else (seg.end.total_seconds() + 0.3)
                if batch.duration > 0:
                    seg_e = min(seg_e, batch.duration)

                if b:
                    selected = stabilize_samples(band.selected_by_sample.get(s_key, []))
                    tracking = []
                    observed = sorted(observation_times.get(s_key, []))
                    selected_times = {row['sample_time'] for row in selected}
                    verified_absence = [t for t in observed if t not in selected_times and
                                        not has_caption_evidence(
                                            [block for block in all_blocks
                                             if block.sample_segment_id == s_key
                                             and abs(block.sample_time-t) < .00001], s_key, band)]
                    for position, row in enumerate(selected):
                        left = seg_s if position == 0 else (selected[position - 1]["sample_time"] + row["sample_time"]) / 2.0
                        right = seg_e if position == len(selected) - 1 else (row["sample_time"] + selected[position + 1]["sample_time"]) / 2.0
                        if batch.is_adaptive:
                            # Bound each observation by confirmed empty frames;
                            # one missed sample is tolerated, sustained absence is not.
                            before = [t for t in verified_absence if left <= t < row['sample_time']]
                            after = [t for t in verified_absence if row['sample_time'] < t <= right]
                            if len(before) >= 2 or (position == 0 and before):
                                left = (before[-1] + row['sample_time']) / 2.
                            if len(after) >= 2 or (position == len(selected)-1 and after):
                                right = (row['sample_time'] + after[0]) / 2.
                        if right > left:
                            tracking.append(OCRBlock(
                                **{key: row[key] for key in
                                   ("text", "x_pct", "max_x_pct", "y_pct", "max_y_pct")},
                                start=max(seg_s, left), end=min(seg_e, right),
                                prob=row.get("prob", 0.0),
                                sample_segment_id=s_key, sample_time=row["sample_time"],
                                is_subtitle=True, in_subtitle_band=True,
                                is_packaging=False, type='subtitle',
                                bg_color_ass=row.get("bg_color_ass"),
                                text_contrast_color_ass=row.get("text_contrast_color_ass"),
                            ))
                    seg.tracking_blocks = tracking

                    box_x1 = min([float(b["x_pct"])] + [float(r["x_pct"]) for r in selected]) if selected else float(b["x_pct"])
                    box_x2 = max([float(b["max_x_pct"])] + [float(r["max_x_pct"]) for r in selected]) if selected else float(b["max_x_pct"])
                    seg.best_block = OCRBlock(
                        text=b["text"],
                        start=seg_s,
                        end=seg_e,
                        x_pct=box_x1,
                        max_x_pct=box_x2,
                        y_pct=b["y_pct"],
                        max_y_pct=b["max_y_pct"],
                        prob=b.get("prob", 1.0),
                        is_subtitle=True, in_subtitle_band=True,
                        is_packaging=False, type='subtitle',
                        bg_color_ass=b.get("bg_color_ass"),
                        text_contrast_color_ass=b.get("text_contrast_color_ass"),
                    )
                    seg.is_subtitle = True
                    seg.in_subtitle_band = True
                    seg.is_packaging = False
                    seg.geometry_verified = batch.is_adaptive
                    for track in tracking:
                        track.geometry_verified = batch.is_adaptive
                    seg.y_pct = b["y_pct"]
                    seg.max_y_pct = b["max_y_pct"]
                    seg.ocr_mask_status = 'located'
                    prev_asr_txt = str(getattr(batch.srt_segments[idx - 1], 'content', '') or '') if idx > 0 else ''
                    next_asr_txt = str(getattr(batch.srt_segments[idx + 1], 'content', '') or '') if idx + 1 < len(batch.srt_segments) else ''
                    _maybe_correct_asr_from_ocr(
                        seg,
                        selected,
                        b,
                        seg_start=seg.start.total_seconds(),
                        seg_end=seg.end.total_seconds(),
                        prev_asr=prev_asr_txt,
                        next_asr=next_asr_txt,
                    )
                    logger.info(f"Sync (Subtitle Band): '{str(getattr(seg, 'content', ''))[:15]}' -> Y: {seg.y_pct:.3f} - {seg.max_y_pct:.3f}")
                else:
                    # Selection already attempted spatial rescue. An unselected
                    # row is still ambiguous; proximity to the band cannot turn
                    # it into verified caption evidence or erase an unresolved cue.
                    seg.best_block = None
                    seg.tracking_blocks = []
                    seg.y_pct = global_med_top
                    seg.max_y_pct = global_med_bottom
                    seg.is_subtitle = True
                    seg.in_subtitle_band = False
                    seg.is_packaging = False
                    seg.geometry_verified = False
                    logger.info("No validated caption track for cue #%s (%s)",
                                s_key, seg.ocr_mask_status)

        # BỔ SUNG CÂU THOẠI TỪ OCR (Nếu ASR bị nhạc to át mất câu)
        try:
                recovered_subs = recover_missing_subtitles_from_ocr(
                    all_blocks=all_blocks,
                    srt_segments=batch.srt_segments,
                    band=band,
                    duration=batch.duration,
                    visual_sub_to_speech=False,
                )
                if recovered_subs:
                    logger.info(f"🎯 OCR Fallback phát hiện {len(recovered_subs)} câu phụ đề bị ASR bỏ sót: {[r['text'] for r in recovered_subs]}")
                    segments = [
                        _legacy_subtitle_from_recovery(rec, index=len(batch.srt_segments) + position + 1)
                        for position, rec in enumerate(recovered_subs)
                    ]
                    batch.srt_segments.extend(segments)
                    batch.srt_segments.sort(key=lambda s: s.start)
                    for idx, seg in enumerate(batch.srt_segments, start=1):
                        seg.index = idx
        except Exception as ocr_rec_err:
            logger.warning(f"OCR subtitle recovery error: {ocr_rec_err}")
    else:
        logger.info("No reliable Chinese subtitle band detected (video without subtitles or only static packaging/logos).")
        main_y_pct = 0.85
        if batch.srt_segments:
            for seg in batch.srt_segments:
                seg.best_block = None
                seg.tracking_blocks = []
                seg.y_pct = 0.85
                seg.max_y_pct = 0.90
                if seg.ocr_mask_status != 'unresolved':
                    seg.ocr_mask_status = 'no_caption_evidence'
    return main_y_pct


def _report_ocr_geometry(srt_segments, all_blocks, band, kwargs, metrics):
    relaxation = relax_subtitle_free_geometry(srt_segments, all_blocks, band)
    report = geometry_summary(srt_segments)
    if relaxation:
        report['subtitle_free_relaxation'] = relaxation
        logger.info('OCR subtitle-free relaxation: %s', relaxation)
    detected_watermarks = detect_static_watermarks(
        all_blocks,
        duration=float(metrics.get("duration", 0.0) or 0.0) if isinstance(metrics, dict) else 0.0,
        subtitle_top=getattr(band, "top", None),
        subtitle_bottom=getattr(band, "bottom", None),
    )
    if isinstance(metrics, dict):
        metrics["detected_watermarks"] = detected_watermarks
    if detected_watermarks:
        logger.info("OCR static watermark candidates (%d): %s", len(detected_watermarks), [w.get("text") for w in detected_watermarks])
    logger.info('OCR geometry audit: %s', report)
    if kwargs.get('geometry_report_path'):
        try:
            from .v1_stage_runtime import save_payload
        except ImportError:
            from v1_stage_runtime import save_payload
        details = {}
        if kwargs.get('include_observations'):
            details['observations'] = [vars(block) for block in all_blocks]
        save_payload(
            kwargs['geometry_report_path'],
            geometry=report,
            sampling=metrics,
            watermarks=detected_watermarks,
            **details,
        )
    validate_mask_geometry(srt_segments, strict=kwargs.get('strict_geometry'))


def _save_failed_source_timeline_metrics(kwargs, metrics):
    """Retain the final counters without presenting initial geometry as success."""
    path = kwargs.get('geometry_report_path')
    if not path:
        return
    try:
        try:
            from .v1_stage_runtime import load_payload, save_payload
        except ImportError:
            from v1_stage_runtime import load_payload, save_payload
        report = load_payload(path)
        report.update(sampling=metrics, status='failed', failed_phase='source_caption_timeline',
                      geometry_is_initial_snapshot=True)
        save_payload(path, **report)
    except Exception:
        # Diagnostics must not replace the source timing/decoder exception.
        logger.exception('Unable to retain failed source-caption OCR metrics')


def _recover_missing_subtitles_legacy(all_blocks, srt_segments, band, duration=None):
    """Pre-visual recovery path; must stay byte-for-byte equivalent in behaviour."""
    if not all_blocks or getattr(band, "support", 0) <= 0 or getattr(band, "mode", "") == "default":
        return []
    existing_intervals = []
    if srt_segments:
        for seg in srt_segments:
            existing_intervals.append((seg.start.total_seconds() - 0.5, seg.end.total_seconds() + 0.5))

    candidates = []
    for b in all_blocks:
        if (_ocr_field(b, 'is_packaging') is True or _ocr_field(b, 'is_static') is True
                or _ocr_field(b, 'is_subtitle') is False or _ocr_field(b, 'in_subtitle_band') is False
                or str(_ocr_field(b, 'type', '')).lower() in ('packaging', 'logo', 'watermark', 'background')):
            continue
        prob = float(_ocr_field(b, "prob", 1.0))
        text = str(_ocr_field(b, "text", "")).strip()
        y_pct = float(_ocr_field(b, "y_pct", 0.0))
        sample_time = float(_ocr_field(b, "sample_time", 0.0))
        if not (band.top - 0.035 <= y_pct <= band.bottom + 0.035):
            continue
        ch_chars = [c for c in text if "\u3400" <= c <= "\u9fff"]
        if prob < 0.60 or len(ch_chars) < 2:
            continue
        if any(st <= sample_time <= et for st, et in existing_intervals):
            continue
        candidates.append(b)

    if not candidates:
        return []

    def get_st(blk):
        return float(_ocr_field(blk, "sample_time", 0.0))

    candidates.sort(key=get_st)
    clusters = []
    current_cluster = [candidates[0]]
    for b in candidates[1:]:
        prev_time = get_st(current_cluster[-1])
        same_caption = SequenceMatcher(
            None, str(_ocr_field(current_cluster[0], "text", "") or ""),
            str(_ocr_field(b, "text", "") or ""), autojunk=False,
        ).ratio() >= 0.8
        if get_st(b) - prev_time <= 1.5 and same_caption:
            current_cluster.append(b)
        else:
            clusters.append(current_cluster)
            current_cluster = [b]
    if current_cluster:
        clusters.append(current_cluster)

    recovered = []
    for cluster in clusters:
        times = [get_st(b) for b in cluster]
        if len(set(times)) < 2:
            continue
        start_t = max(0.0, min(times) - 0.3)
        end_t = max(times) + 0.5
        if duration and duration > 0:
            end_t = min(end_t, duration)
        if end_t - start_t < 0.8 and len(cluster) < 2:
            continue
        best_block = max(
            cluster,
            key=lambda item: (float(_ocr_field(item, "prob", 0.0)), len(str(_ocr_field(item, "text", "")))),
        )
        text = str(_ocr_field(best_block, "text", "")).strip()
        if not text:
            continue
        recovered.append({
            "start": start_t,
            "end": end_t,
            "text": text,
            "best_block": best_block,
            "samples": cluster,
        })

    return recovered


def _is_static_packaging_or_watermark(cluster, duration=None):
    for block in cluster:
        if _visual_watermark_text(_ocr_field(block, "text", "")):
            return True
    times = [float(_ocr_field(block, "sample_time", 0.0) or 0.0) for block in cluster]
    if not times:
        return True
    if max(times) - min(times) > 8.5:
        return True
    if duration and duration >= 15.0:
        intervals = []
        for block, sample_time in zip(cluster, times):
            try:
                left = float(_ocr_field(block, "start", sample_time) or sample_time)
                right = float(_ocr_field(block, "end", sample_time) or sample_time)
            except (TypeError, ValueError):
                left = right = sample_time
            intervals.append((left, right))
        if _merged_span(intervals) > 0.32 * float(duration):
            return True
    return False


def _recover_missing_subtitles_visual(all_blocks, srt_segments, band, duration=None):
    existing_intervals = []
    if srt_segments:
        for seg in srt_segments:
            existing_intervals.append((seg.start.total_seconds() - 0.5, seg.end.total_seconds() + 0.5))

    candidates = []
    for b in all_blocks:
        if (_ocr_field(b, 'is_packaging') is True or _ocr_field(b, 'is_static') is True
                or _ocr_field(b, 'is_subtitle') is False or _ocr_field(b, 'in_subtitle_band') is False
                or str(_ocr_field(b, 'type', '')).lower() in ('packaging', 'logo', 'watermark', 'background')):
            continue
        prob = float(_ocr_field(b, "prob", 1.0))
        text = str(_ocr_field(b, "text", "")).strip()
        y_pct = float(_ocr_field(b, "y_pct", 0.0))
        max_y_pct = float(_ocr_field(b, "max_y_pct", 0.0) or 0.0)
        sample_time = float(_ocr_field(b, "sample_time", 0.0))
        x_pct = float(_ocr_field(b, "x_pct", 0.0) or 0.0)
        max_x_pct = float(_ocr_field(b, "max_x_pct", 1.0) or 1.0)
        # A two-line caption can straddle the band edge; keep any block that
        # vertically intersects it instead of requiring the top row inside.
        if not (max_y_pct >= band.top - 0.035 and y_pct <= band.bottom + 0.035):
            continue
        # Device/UI readouts sit in a narrow, off-center block; captions are
        # either wide or centered in the frame.
        if max_x_pct - x_pct < 0.14 and abs((x_pct + max_x_pct) * 0.5 - 0.5) > 0.15:
            continue
        if prob < 0.60 or _visual_chinese_count(text) < 2:
            continue
        if any(st <= sample_time <= et for st, et in existing_intervals):
            continue
        candidates.append(b)

    if not candidates:
        return []

    def get_st(blk):
        return float(_ocr_field(blk, "sample_time", 0.0))

    def block_width(blk):
        return max(0.0, float(_ocr_field(blk, "max_x_pct", 1.0) or 1.0)
                   - float(_ocr_field(blk, "x_pct", 0.0) or 0.0))

    def block_center_x(blk):
        return (float(_ocr_field(blk, "x_pct", 0.0) or 0.0)
                + float(_ocr_field(blk, "max_x_pct", 1.0) or 1.0)) * 0.5

    def caption_line_plausible(blk):
        width = block_width(blk)
        cjk = _visual_chinese_count(_ocr_field(blk, "text", ""))
        if width >= 0.16 and cjk >= 2:
            return True
        if width >= 0.10 and abs(block_center_x(blk) - 0.5) <= 0.05:
            return True
        return cjk >= 4 and width >= 0.12

    def frame_caption_blocks(blocks):
        # Appliance/UI labels sit on their own row above or below the caption
        # with a visible gap. Keep the widest caption row plus only the rows
        # stacked against it, so those labels never enter the cue text.
        ordered = sorted(blocks, key=lambda blk: (
            float(_ocr_field(blk, "y_pct", 0.0) or 0.0),
            float(_ocr_field(blk, "x_pct", 0.0) or 0.0),
        ))
        plausible = [blk for blk in ordered if caption_line_plausible(blk)]
        if not plausible:
            return []
        seed = max(
            plausible,
            key=lambda blk: (block_width(blk), _visual_chinese_count(_ocr_field(blk, "text", ""))),
        )
        group = [seed]
        changed = True
        while changed and len(group) < 2:
            changed = False
            group_top = min(float(_ocr_field(blk, "y_pct", 0.0) or 0.0) for blk in group)
            group_bottom = max(float(_ocr_field(blk, "max_y_pct", 0.0) or 0.0) for blk in group)
            for blk in plausible:
                if any(blk is member for member in group):
                    continue
                top = float(_ocr_field(blk, "y_pct", 0.0) or 0.0)
                bottom = float(_ocr_field(blk, "max_y_pct", 0.0) or 0.0)
                gap = max(0.0, group_top - bottom, top - group_bottom)
                if gap > 0.02:
                    continue
                group.append(blk)
                changed = True
                if len(group) >= 2:
                    break
        return group

    def frame_caption_text(group):
        visual_lines = []
        for blk in sorted(group, key=lambda item: (
            float(_ocr_field(item, "y_pct", 0.0) or 0.0),
            float(_ocr_field(item, "x_pct", 0.0) or 0.0),
        )):
            text = str(_ocr_field(blk, "text", "") or "").strip()
            if not text:
                continue
            center_y = (float(_ocr_field(blk, "y_pct", 0.0) or 0.0)
                        + float(_ocr_field(blk, "max_y_pct", 0.0) or 0.0)) * 0.5
            target = next(
                (line for line in visual_lines if abs(line["center"] - center_y) <= 0.025),
                None,
            )
            key = _visual_caption_key(text)
            if target is None:
                visual_lines.append({"center": center_y, "text": text, "seen": {key}})
            elif key not in target["seen"]:
                target["seen"].add(key)
                target["text"] += text
        return "\n".join(line["text"] for line in visual_lines if line["text"])

    # One sampled frame can hold two caption lines. Cluster whole frames, not
    # individual blocks, so lines never split one caption into micro-cues.
    by_sample = {}
    for b in candidates:
        by_sample.setdefault(round(get_st(b), 3), []).append(b)

    groups = []
    for sample_time in sorted(by_sample):
        captions = frame_caption_blocks(by_sample[sample_time])
        if not captions:
            continue
        text = frame_caption_text(captions)
        if not text:
            continue
        groups.append({"time": sample_time, "blocks": captions, "text": text,
                       "prob": sum(float(_ocr_field(b, "prob", 0.0) or 0.0)
                                   for b in captions) / len(captions)})

    def group_score(group):
        return (
            group["prob"],
            _visual_chinese_count(group["text"]),
            len(group["text"]),
        )

    clusters = []
    for group in groups:
        if not clusters:
            clusters.append([group])
            continue
        cluster = clusters[-1]
        previous = cluster[-1]
        best_text = max(cluster, key=group_score)["text"]
        same_caption = (
            _same_visual_caption(best_text, group["text"], threshold=0.72)
            or _same_visual_caption(previous["text"], group["text"], threshold=0.72)
        )
        if group["time"] - previous["time"] <= 0.85 and same_caption:
            cluster.append(group)
        else:
            clusters.append([group])

    recovered = []
    for cluster in clusters:
        cluster_blocks = [b for group in cluster for b in group["blocks"]]
        if _is_static_packaging_or_watermark(cluster_blocks, duration):
            logger.info(
                "Visual OCR: dropped static/watermark caption %r",
                str(cluster[0]["text"])[:24],
            )
            continue
        times = [group["time"] for group in cluster]
        start_t = min(float(_ocr_field(b, "visual_interval_start", max(0., get_st(b) - .12)))
                      for b in cluster_blocks)
        end_t = max(float(_ocr_field(b, "visual_interval_end", get_st(b) + .15))
                    for b in cluster_blocks)
        if duration and duration > 0:
            end_t = min(end_t, duration)
        if end_t <= start_t:
            continue
        best_group = max(cluster, key=group_score)
        text = best_group["text"].strip()
        if not text:
            continue
        best_block = max(
            best_group["blocks"],
            key=lambda item: (
                _visual_chinese_count(_ocr_field(item, "text", "")),
                float(_ocr_field(item, "prob", 0.0)),
                len(str(_ocr_field(item, "text", "") or "")),
            ),
        )
        tracking = _tracking_blocks_for_cluster(cluster_blocks, start_t, end_t, band, visual_mode=True)
        if not tracking:
            tracking = [_tracking_ocr_block(best_block, start_t, end_t, best_block)]
        recovered.append({
            "start": start_t,
            "end": end_t,
            "text": text,
            "best_block": best_block,
            "samples": cluster_blocks,
            "tracking_blocks": tracking,
            "visual_start_sec": start_t,
            "visual_end_sec": end_t,
        })

    return recovered


def recover_missing_subtitles_from_ocr(all_blocks, srt_segments, band, duration=None, visual_sub_to_speech=False):
    """
    Recover missing speech segments from reliable OCR blocks in the Chinese Subtitle Band
    that were missed by Whisper ASR (e.g. drowned out by loud music).
    When visual_sub_to_speech=True, use denser clustering rules for burned-in captions.
    """
    if not visual_sub_to_speech:
        return _recover_missing_subtitles_legacy(all_blocks, srt_segments, band, duration)
    if not all_blocks or getattr(band, "support", 0) <= 0 or getattr(band, "mode", "") == "default":
        return []
    return _recover_missing_subtitles_visual(all_blocks, srt_segments, band, duration)
