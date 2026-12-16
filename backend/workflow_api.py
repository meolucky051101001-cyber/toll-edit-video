"""
Workflow API Module for AutoDub.
Cung cấp API phục vụ trang Studio Quy Trình, xem trước video hoàn tất vs video gốc,
lồng background chống re-up, và chèn khung chống re-up hàng loạt theo folder.
"""
import os
import io
import json
import logging
import mimetypes
import re
import tempfile
import time
import threading
import subprocess
import shutil
import hashlib
import html
import math
import secrets
import uuid
import job_tracker
from v1_integrity_errors import PipelineStateError
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple
import cv2
import numpy as np
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from urllib.parse import quote, unquote, urlencode
from fastapi import APIRouter, HTTPException, Query, Body, Request, UploadFile, File, Form
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from dashboard_media import media_status
from pipeline_v2.atomic_io import atomic_copy_file, atomic_replace_file, atomic_write_text
try:
    from backend.ffmpeg_encode import run_with_encoder_fallback
except ImportError:
    from ffmpeg_encode import run_with_encoder_fallback

import canvas_settings
from canvas_settings import (
    get_canvas_settings,
    resolve_motion_bg_path,
    resolve_image_bg_path
)

logger = logging.getLogger("workflow_api")
from workflow_helpers import (
    AUDIO_DENOISE_PRESETS,
    _HEX_COLOR_RE,
    _STEM_FORBIDDEN_CHARS,
    _STEM_MAX_LEN,
    _ass_time,
    _atempo_chain,
    _build_audio_filter_chain,
    _normalize_audio_filters,
    align_subtitle_texts,
    _backup_srt_before_render,
    _build_music_filter_lines,
    _build_tts_mix_filter_lines,
    _check_export_cancelled,
    _compose_bilingual_srt,
    _decode_audio_assets,
    _decode_overlay_assets,
    _export_stage,
    _hex_to_ass_color,
    _hex_to_ass_style_color,
    _payload_video_version,
    _proxy_is_fresh,
    _snapshot_srt_source,
    _srt_prev_copy,
    _srt_source_copy,
    _timeline_to_output_t,
    artifact_stem,
    build_ass_force_style,
    build_watermark_filter,
    detect_letterbox_crop,
    escape_ffmpeg_filter_path,
    format_srt_timestamp,
    glob_escape,
    resolve_output_dir,
    safe_font_name,
    safe_hex_color,
    safe_stem,
    safe_version,
)
from studio_project_store import ProjectConflictError, ProjectValidationError, load_project, project_revision, save_project
from studio_media_import import MediaImportError, import_uploaded_video
from studio_title_frames import (
    normalize_title_clip, title_ass_parts, title_hidden_intervals,
    normalize_intervals, hide_ass_captions, hide_srt_captions,
)

try:
    from backend.config.paths import AppPaths
    from backend.environment import read_environment
except ImportError:
    from config.paths import AppPaths
    from environment import read_environment

_BACKEND_ROOT = Path(__file__).resolve().parent
PATHS = AppPaths.from_environment(
    _BACKEND_ROOT.parent, read_environment(_BACKEND_ROOT)
)

router = APIRouter()


# Chỉ nhận các transition xfade do FFmpeg hỗ trợ (chặn chuỗi lạ chèn vào filter_complex).
XFADE_TRANSITIONS = frozenset({
    "fade", "fadeblack", "fadewhite", "fadegrays", "dissolve", "pixelize",
    "wipeleft", "wiperight", "wipeup", "wipedown", "wipetl", "wipetr", "wipebl", "wipebr",
    "slideleft", "slideright", "slideup", "slidedown",
    "smoothleft", "smoothright", "smoothup", "smoothdown",
    "circleopen", "circleclose", "circlecrop", "rectcrop",
    "vertopen", "vertclose", "horzopen", "horzclose",
    "radial", "distance", "diagtl", "diagtr", "diagbl", "diagbr",
    "hlslice", "hrslice", "vuslice", "vdslice", "hblur",
    "squeezeh", "squeezev", "zoomin",
})


_BATCH_DIR_RE = re.compile(r"\Abatch_[0-9a-f]{16}_(.+)\Z")
_job_index_lock = threading.RLock()
_manifest_entry_cache: Dict[str, Tuple[Tuple[int, int], Optional[Tuple[str, str, float, Path]]]] = {}
_legacy_marker_cache: Dict[str, Tuple[Tuple[int, int], Optional[Path]]] = {}


def _build_workspace_job_index(
    workspace: Path,
) -> Tuple[Dict[str, Dict[str, Tuple[float, Path]]], Dict[str, List[Path]]]:
    """Xây chỉ mục O(N_manifests + N_dirs) có cache theo (mtime_ns, size) cho toàn bộ workspace."""
    manifest_by_stem: Dict[str, Dict[str, Tuple[float, Path]]] = {}
    legacy_by_stem: Dict[str, List[Path]] = {}

    if not workspace.is_dir():
        return manifest_by_stem, legacy_by_stem

    ws_dirs_norm: set = set()
    try:
        with os.scandir(workspace) as ws_entries:
            for entry in ws_entries:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                ws_dirs_norm.add(os.path.normcase(entry.path))
                m = _BATCH_DIR_RE.match(entry.name)
                if not m:
                    continue
                b_stem = m.group(1)
                marker_path = Path(entry.path) / ".autodub-owned"
                try:
                    mst = marker_path.stat()
                except OSError:
                    continue
                m_sig = (mst.st_mtime_ns, mst.st_size)
                norm_dir = os.path.normcase(entry.path)
                with _job_index_lock:
                    cached_leg = _legacy_marker_cache.get(norm_dir)
                if cached_leg is not None and cached_leg[0] == m_sig:
                    resolved_leg = cached_leg[1]
                else:
                    resolved_leg = None
                    try:
                        resolved_cand = Path(entry.path).resolve()
                        if resolved_cand.parent == workspace and marker_path.read_text(encoding="utf-8") == str(resolved_cand):
                            resolved_leg = resolved_cand
                    except (OSError, UnicodeError):
                        resolved_leg = None
                    with _job_index_lock:
                        _legacy_marker_cache[norm_dir] = (m_sig, resolved_leg)
                        while len(_legacy_marker_cache) > 8192:
                            _legacy_marker_cache.pop(next(iter(_legacy_marker_cache)))
                if resolved_leg is not None:
                    legacy_by_stem.setdefault(b_stem, []).append(resolved_leg)
    except OSError:
        pass

    manifests_dir = workspace / "bot_system" / "manifests"
    if manifests_dir.is_dir():
        try:
            with os.scandir(manifests_dir) as mf_entries:
                for entry in mf_entries:
                    if not entry.name.endswith(".manifest.json"):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        st = entry.stat()
                    except OSError:
                        continue
                    sig = (st.st_mtime_ns, st.st_size)
                    norm_mf = os.path.normcase(entry.path)
                    with _job_index_lock:
                        cached_mf = _manifest_entry_cache.get(norm_mf)
                    if cached_mf is not None and cached_mf[0] == sig:
                        parsed = cached_mf[1]
                    else:
                        parsed = None
                        try:
                            manifest = json.loads(Path(entry.path).read_text(encoding="utf-8"))
                            source = Path(manifest["video_path"])
                            directory = Path(manifest["effective_config"]["output_dir"]).resolve()
                            updated = float(manifest.get("updated_at", 0))
                            if math.isfinite(updated) and directory != workspace and directory.is_relative_to(workspace):
                                key = os.path.normcase(str(source.resolve()))
                                parsed = (source.stem, key, updated, directory)
                        except (OSError, ValueError, KeyError, TypeError):
                            parsed = None
                        with _job_index_lock:
                            _manifest_entry_cache[norm_mf] = (sig, parsed)
                            while len(_manifest_entry_cache) > 8192:
                                _manifest_entry_cache.pop(next(iter(_manifest_entry_cache)))
                    if parsed is None:
                        continue
                    m_stem, src_key, updated, directory = parsed
                    dir_exists = (
                        os.path.normcase(str(directory)) in ws_dirs_norm
                        if directory.parent == workspace
                        else directory.is_dir()
                    )
                    if not dir_exists:
                        continue
                    by_source = manifest_by_stem.setdefault(m_stem, {})
                    if src_key not in by_source or updated > by_source[src_key][0]:
                        by_source[src_key] = (updated, directory)
        except OSError:
            pass

    return manifest_by_stem, legacy_by_stem


def resolve_job_dir(stem: str, _index: Optional[Any] = None) -> Path:
    """Thư mục job chung của pipeline và Studio.

    Ưu tiên thư mục trong manifest V1, rồi batch legacy có marker sở hữu,
    cuối cùng thư mục stem cũ. Tên trùng nhiều nguồn phải được phân giải trước.
    """
    raw_stem = safe_stem(stem)
    workspace = WORKSPACE.resolve()
    _builder = globals().get("_build_workspace_job_index")
    if _index is not None:
        manifest_map, legacy_map = _index
        by_source = manifest_map.get(raw_stem)
        candidates = {record[1] for record in by_source.values()} if by_source else set()
        if not candidates:
            candidates = set(legacy_map.get(raw_stem, ()))
    elif _builder is not None:
        manifest_map, legacy_map = _builder(workspace)
        by_source = manifest_map.get(raw_stem)
        candidates = {record[1] for record in by_source.values()} if by_source else set()
        if not candidates:
            candidates = set(legacy_map.get(raw_stem, ()))
    else:
        import json as _json
        import math as _math
        import os as _os
        manifests = workspace / "bot_system" / "manifests"
        by_source = {}
        for manifest_path in manifests.glob("*.manifest.json"):
            try:
                manifest = _json.loads(manifest_path.read_text(encoding="utf-8"))
                source = Path(manifest["video_path"])
                if source.stem != raw_stem:
                    continue
                directory = Path(manifest["effective_config"]["output_dir"]).resolve()
                if directory == workspace or not directory.is_relative_to(workspace) or not directory.is_dir():
                    continue
                updated = float(manifest.get("updated_at", 0))
                if not _math.isfinite(updated):
                    continue
                key = _os.path.normcase(str(source.resolve()))
                if key not in by_source or updated > by_source[key][0]:
                    by_source[key] = (updated, directory)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        candidates = {record[1] for record in by_source.values()}
        if not candidates and workspace.is_dir():
            pattern = re.compile(r"batch_[0-9a-f]{16}_" + re.escape(raw_stem) + r"\Z")
            for directory in workspace.iterdir():
                if not pattern.fullmatch(directory.name) or not directory.is_dir():
                    continue
                try:
                    resolved = directory.resolve()
                    if resolved.parent == workspace and (directory / ".autodub-owned").read_text(encoding="utf-8") == str(resolved):
                        candidates.add(resolved)
                except (OSError, UnicodeError):
                    continue
    if len(candidates) > 1:
        raise HTTPException(409, "Có nhiều video cùng tên; cần chọn đúng job trước khi chỉnh sửa trong Studio.")
    if candidates:
        return next(iter(candidates))
    raw_dir = WORKSPACE / raw_stem
    clean_dir = WORKSPACE / artifact_stem(raw_stem)
    if raw_dir == clean_dir or raw_dir.is_dir() or not clean_dir.is_dir():
        return raw_dir
    return clean_dir


def stream_file_url(path: Path | str, cache_bust: bool = False) -> str:
    """URL /stream-file có encode query — tên tệp chứa &, #, +, khoảng trắng vẫn đúng."""
    params: Dict[str, Any] = {"path": str(path)}
    if cache_bust:
        params["t"] = str(time.time_ns())
    return "/api/workflow/stream-file?" + urlencode(params)


def probe_stream_durations(file_path: str) -> Dict[str, Optional[float]]:
    """
    Lấy thời lượng chính xác của luồng video và audio để tránh lỗi đơ hình
    khi video phôi bị cắt sớm hơn âm thanh (Asymmetric Stream Truncation).
    """
    durations = {"video": None, "audio": None, "format": None}
    try:
        cmd = [
            "ffprobe", "-v", "quiet", "-print_format", "json",
            "-show_streams", "-show_format", str(file_path)
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if p.returncode == 0:
            data = json.loads(p.stdout)
            fmt_dur = data.get("format", {}).get("duration")
            if fmt_dur:
                durations["format"] = float(fmt_dur)
            for s in data.get("streams", []):
                ctype = s.get("codec_type")
                sdur = s.get("duration")
                if ctype in ("video", "audio") and sdur:
                    try:
                        durations[ctype] = float(sdur)
                    except ValueError as _phase6_exc:
                        logger.debug('Suppressed error in workflow_api.probe_stream_durations (float): %s', type(_phase6_exc).__name__, exc_info=False)
    except Exception as e:
        logger.warning(f"Lỗi khi probe stream durations cho {file_path}: {e}")
    return durations

def generate_smart_thumb_mask(video_path: str, tw: int = 1080, th: int = 1920, padding: int = 0) -> Optional[Dict[str, Any]]:
    """
    Phương án 1: Tự động phát hiện và bảo vệ thẻ chữ thumb trắng ở phía trên.
    Tạo ra một Alpha Mask (tw x th) chuẩn 8-bit grayscale:
      - Vùng viền đen: alpha = 0 (trong suốt để lộ nền vàng / sóng biển).
      - Vùng thẻ chữ thumb: alpha = 255 (giữ nguyên gốc 100% sắc nét, viền nét đen và đổ bóng).
      - Vùng video chính ở giữa: alpha = 255 (giữ nguyên gốc 100%).
      - Khử răng cưa mịn mép bằng GaussianBlur (5, 5).
    Trả về Dict chứa {'mask_path': str, 'thumb_found': bool, 'y_vid_top': int, 'y_vid_bot': int}
    """
    try:
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            return None
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if w <= 0 or h <= 0 or total_frames <= 0:
            cap.release()
            return None

        sample_pts = [0.10, 0.25, 0.50, 0.75, 0.90] if total_frames > 5 else [0.0]
        sample_indices = [int(total_frames * p) for p in sample_pts]
        top_list = []
        bot_list = []
        thumb_contours = []

        for idx in sample_indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ret, frame = cap.read()
            if not ret or frame is None:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            row_max = np.max(gray, axis=1)

            thresh = max(22, min(50, int(np.mean(row_max[:5])) + 12))
            mid = h // 2
            yt = mid
            while yt > 0 and row_max[yt] >= thresh:
                yt -= 1
            yb = mid
            while yb < h - 1 and row_max[yb] >= thresh:
                yb += 1

            top_list.append(yt)
            bot_list.append(yb)

            if yt > 20:
                top_part = gray[:yt, :]
                _, bin_top = cv2.threshold(top_part, 160, 255, cv2.THRESH_BINARY)
                cnts, _ = cv2.findContours(bin_top, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                for c in cnts:
                    if cv2.contourArea(c) > (w * yt * 0.08):
                        thumb_contours.append(c)

        cap.release()
        if not top_list or not bot_list:
            return None

        # Ranh giới an toàn: min của top để không lẹm vào video, max của bottom
        top = min(top_list)
        bottom = max(bot_list)

        # Kiểm tra xem có viền đen đáng kể hoặc có thumb không
        if top < 16 and (h - bottom) < 16 and not thumb_contours:
            return None

        mask = np.zeros((th, tw), dtype=np.uint8)
        sx = tw / float(w)
        sy = th / float(h)

        scaled_ytop = max(0, min(th, int(top * sy)))
        scaled_ybot = max(0, min(th, int(bottom * sy)))

        # Khóa bảo vệ vùng video chính ở giữa
        mask[scaled_ytop:scaled_ybot, :] = 255

        thumb_found = False
        thumb_box_info = None
        if thumb_contours:
            best_cnt = max(thumb_contours, key=cv2.contourArea)
            scaled_cnt = (best_cnt * [sx, sy]).astype(np.int32)
            hull = cv2.convexHull(scaled_cnt)
            cv2.drawContours(mask[:scaled_ytop, :], [hull], -1, 255, -1)
            thumb_found = True
            bx, by, bw_b, bh_b = cv2.boundingRect(scaled_cnt)
            thumb_box_info = {
                "x": int(bx), "y": int(by), "w": int(bw_b), "h": int(bh_b)
            }

        mask = cv2.GaussianBlur(mask, (5, 5), 0)

        out_dir = WORKSPACE / "temp_masks"
        out_dir.mkdir(parents=True, exist_ok=True)
        h_str = hashlib.md5(f"{video_path}_{top}_{bottom}_{thumb_found}".encode()).hexdigest()[:10]
        out_file = out_dir / f"mask_{h_str}_{tw}x{th}.png"
        cv2.imwrite(str(out_file), mask)

        return {
            "mask_path": str(out_file).replace("\\", "/"),
            "thumb_found": thumb_found,
            "thumb_box": thumb_box_info,
            "y_vid_top": scaled_ytop,
            "y_vid_bot": scaled_ybot,
            "top": top,
            "bottom": bottom
        }
    except Exception as e:
        logger.warning(f"Lỗi khi tạo smart thumb mask cho {video_path}: {e}")
        return None


def _has_ocr_cover_artifacts(job_dir: Optional[Path]) -> bool:
    """True khi job_dir có artifact OCR/ASS/handoff cần giữ quy tắc làm mờ chặt; video import thô không có."""
    if not job_dir or not job_dir.is_dir():
        return False
    return any((job_dir / name).is_file() for name in ("final.ass", "ocr.json", "tts.json", "handoff.json"))


def build_custom_ass_file(job_dir: Path, cfg: Dict[str, Any], tw: int = 1080, th: int = 1920) -> Optional[Path]:
    """
    Cập nhật kiểu chữ; chế độ làm mờ tạo lại metadata từ OCR nguồn.
    """
    from subtitle_blur import freeze_subtitle_settings
    subtitle_settings = freeze_subtitle_settings(cfg)
    localized = subtitle_settings["sub_cover_style"] == "localized_blur"
    orig_ass = job_dir / "final.ass"
    handoff_path = job_dir / "handoff.json"
    if localized:
        from v1_stage_runtime import load_payload
        from ass_utils import generate_ass_file
        tts_path, ocr_path = job_dir / "tts.json", job_dir / "ocr.json"
        if not any(p.is_file() for p in (orig_ass, tts_path, ocr_path, handoff_path)):
            # Video import cục bộ / video thô chưa chạy OCR: không có vùng che nguồn để làm mờ → fallback nhẹ nhàng.
            return None
        if (not tts_path.is_file() or not ocr_path.is_file()) and handoff_path.is_file():
            orig_ass = _build_handoff_ass(
                job_dir, subtitle_settings, "localized_blur", tw=tw, th=th
            )
        else:
            if not tts_path.is_file() or not ocr_path.is_file():
                raise ValueError("Cần artifact TTS/OCR và video nguồn để xuất lại kiểu làm mờ")
            tts, ocr = load_payload(tts_path), load_payload(ocr_path)
            if not isinstance(ocr.get("segments"), list):
                raise ValueError("Artifact OCR thiếu danh sách observation nguồn; cần chạy lại OCR")
            from v1_ocr_geometry import OCR_GEOMETRY_VERSION
            if ocr.get("geometry_version") != OCR_GEOMETRY_VERSION:
                raise ValueError("Geometry OCR cũ chưa đủ để làm mờ chính xác; cần chạy lại OCR")
            orig_ass = job_dir / "blur_source.ass"
            generate_ass_file(tts["segments"], [], orig_ass,
                              play_res_x=int(ocr.get("width") or tw),
                              play_res_y=int(ocr.get("height") or th),
                              main_y_pct=float(ocr.get("main_y_pct", 0.85)),
                              cover_style="localized_blur", blur_settings=subtitle_settings,
                              source_segments=ocr["segments"])
    elif not orig_ass.is_file() and handoff_path.is_file():
        orig_ass = _build_handoff_ass(
            job_dir,
            subtitle_settings,
            subtitle_settings.get("sub_cover_style") or "solid_box",
            tw=tw,
            th=th,
        )
    if not orig_ass.is_file():
        return None

    try:
        ass_text = orig_ass.read_text(encoding="utf-8", errors="replace")
        font_name = safe_font_name(cfg.get("sub_font_name", "Arial"))
        raw_size = int(cfg.get("sub_font_size", 18))
        font_size = int(raw_size * 2.1) if raw_size <= 24 else raw_size
        bold_val = -1 if cfg.get("sub_font_bold", True) else 0

        font_color_hex = safe_hex_color(cfg.get("sub_font_color", "#000000"), "#000000")
        bg_color_hex = safe_hex_color(cfg.get("sub_bg_color", "#ffffff"), "#ffffff")
        bg_opacity = float(cfg.get("sub_bg_opacity", 1.0))

        font_color_ass = _hex_to_ass_style_color(font_color_hex, default_hex="000000", alpha=1.0)
        bg_color_ass = _hex_to_ass_style_color(bg_color_hex, default_hex="ffffff", alpha=bg_opacity)

        stroke_width = int(cfg.get("sub_stroke_width", 0))
        stroke_color_hex = safe_hex_color(cfg.get("sub_stroke_color", "#000000"), "#000000")
        shadow_enabled = bool(cfg.get("sub_shadow", False))
        stroke_color_ass = _hex_to_ass_style_color(stroke_color_hex, default_hex="000000", alpha=1.0)
        shadow_val = 2 if shadow_enabled else 0
        if localized:
            stroke_width = max(2, stroke_width)
            shadow_val = max(1, shadow_val)
            if font_color_hex.lower() == "#000000":
                font_color_ass = "&H00FFFFFF"


        new_bg_style = f"Style: BgStyle,Arial,{font_size},{bg_color_ass},{bg_color_ass},{bg_color_ass},{bg_color_ass},0,0,0,0,100,100,0,0,1,0,0,5,0,0,0,1"
        new_txt_style = f"Style: TextStyle,{font_name},{font_size},{font_color_ass},&H000000FF,{stroke_color_ass},&H00000000,{bold_val},0,0,0,100,100,0,0,1,{stroke_width},{shadow_val},5,10,10,10,1"

        ass_text = re.sub(r"Style:\s*BgStyle,[^\r\n]+", new_bg_style, ass_text)
        ass_text = re.sub(r"Style:\s*TextStyle,[^\r\n]+", new_txt_style, ass_text)

        # Đồng bộ nội dung phụ đề mới nhất từ translated.srt (khi người dùng sửa chữ / dịch lại / kéo vị trí trong Studio)
        # nhưng vẫn giữ nguyên 100% các hộp che OCR (BgStyle) của bản gốc!
        trans_srt = job_dir / "translated.srt"
        has_snapshot = "_studio_translated_srt_snapshot" in cfg
        snapshot_text = cfg.get("_studio_translated_srt_snapshot")
        if (has_snapshot and snapshot_text is not None) or (not has_snapshot and not localized and trans_srt.is_file()):
            try:
                pos_x_cfg = float(cfg.get("sub_pos_x_pct", 0.50))
                pos_y_cfg = float(cfg.get("sub_pos_y_pct", 0.82))
                pos_changed = abs(pos_x_cfg - 0.50) > 0.015 or abs(pos_y_cfg - 0.82) > 0.015
                srt_newer = not has_snapshot and trans_srt.stat().st_mtime > orig_ass.stat().st_mtime + 0.5
                if has_snapshot or srt_newer or pos_changed:
                    srt_cues = parse_srt(snapshot_text if has_snapshot else trans_srt.read_text(encoding="utf-8", errors="replace"))
                    if srt_cues or has_snapshot:
                        m_rx = re.search(r"PlayResX:\s*(\d+)", ass_text)
                        m_ry = re.search(r"PlayResY:\s*(\d+)", ass_text)
                        play_w = int(m_rx.group(1)) if m_rx else tw
                        play_h = int(m_ry.group(1)) if m_ry else th

                        default_pos_tag = f"{{\\an5\\pos({int(round(play_w * pos_x_cfg))},{int(round(play_h * pos_y_cfg))})}}"
                        if not pos_changed:
                            m_existing_pos = re.search(r"Dialogue:\s*\d+,[^,]+,[^,]+,TextStyle,[^,]*,[^,]*,[^,]*,[^,]*,[^,]*,(\{[^}]*\\pos\([^)]+\)[^}]*\})", ass_text)
                            if m_existing_pos:
                                default_pos_tag = m_existing_pos.group(1)

                        import textwrap as _tw_mod
                        kept_lines = [
                            ln for ln in ass_text.splitlines()
                            if not re.match(r"^Dialogue:\s*\d+,[^,]+,[^,]+,TextStyle,", ln)
                        ]
                        for cue in srt_cues:
                            raw_t = (cue.get("text") or "").strip()
                            if not raw_t:
                                continue
                            wrapped_lines = []
                            for part in raw_t.splitlines():
                                p_clean = part.strip()
                                if p_clean:
                                    wrapped_lines.extend(_tw_mod.wrap(p_clean, width=36) or [p_clean])
                            ass_txt_body = "\\N".join(wrapped_lines).replace("{", "(").replace("}", ")")
                            s_ts = _ass_time(float(cue.get("start", 0.0)))
                            e_ts = _ass_time(max(float(cue.get("start", 0.0)) + 0.08, float(cue.get("end", 0.0))))
                            kept_lines.append(f"Dialogue: 1,{s_ts},{e_ts},TextStyle,,0,0,0,,{default_pos_tag}{ass_txt_body}")
                        ass_text = "\n".join(kept_lines)
            except Exception as _sync_ass_exc:
                logger.debug("Suppressed error syncing translated.srt into custom ASS: %s", _sync_ass_exc)

        # P8: hiệu ứng vào/ra cho từng câu phụ đề (không đụng \pos/\move sẵn có)
        anim_in = str(cfg.get("sub_anim_in", "none") or "none").strip().lower()
        anim_out = str(cfg.get("sub_anim_out", "none") or "none").strip().lower()
        anim_tags = []
        if anim_in == "fade" or anim_out == "fade":
            anim_tags.append(f"\\fad({250 if anim_in == 'fade' else 0},{250 if anim_out == 'fade' else 0})")
        if anim_in == "pop":
            anim_tags.append("\\fscx40\\fscy40\\t(0,220,\\fscx100\\fscy100)")
        elif anim_in == "zoom":
            anim_tags.append("\\t(0,350,\\fscx104\\fscy104)")
        if anim_tags:
            anim_block = "".join(anim_tags)
            injected = []
            for ln in ass_text.splitlines():
                if ln.startswith("Dialogue:") and "{" in ln:
                    ln = ln.replace("{", "{" + anim_block, 1)
                injected.append(ln)
            ass_text = "\n".join(injected)

        custom_ass = job_dir / "custom_styled.ass"
        custom_ass.write_text(ass_text, encoding="utf-8")
        return custom_ass
    except Exception as e:
        logger.warning(f"Error customizing ASS file: {e}")
        if localized:
            raise
        return None


ROOT = _BACKEND_ROOT
WORKSPACE = PATHS.workspace
INPUT_DIR = PATHS.input_dir
OUTPUT_DIR = PATHS.output_dir
DOWNLOADS_DIR = WORKSPACE / "downloads"


def _delivered_output_dirs() -> List[Path]:
    """Danh sách thư mục xuất thành phẩm (OUTPUT_DIR + V1_FEMALE_OUTPUT_DIR nếu hợp lệ)."""
    dirs: List[Path] = []
    seen = set()

    def _add(p: Optional[Path]) -> None:
        if not p:
            return
        try:
            res = p.resolve()
            if p.is_dir() and res not in seen:
                seen.add(res)
                dirs.append(p)
        except OSError:
            pass

    _add(OUTPUT_DIR)
    female_env = os.getenv("V1_FEMALE_OUTPUT_DIR")
    if female_env is not None:
        raw_female = female_env.strip()
        if raw_female:
            _add(Path(raw_female))
    elif OUTPUT_DIR == PATHS.output_dir:
        _add(Path(r"D:\Vẽ"))
    return dirs


_DEFAULT_SUBEXTRACT_JOBS_DIR = Path(
    r"C:\Users\admin\Documents\Qoder\2026-10-29\6b462a65\data\jobs"
)


def _subextract_jobs_root() -> Optional[Path]:
    """Thư mục chứa video nguồn SubExtract được phép truy cập từ Studio."""
    raw = os.getenv("SUBEXTRACT_JOBS_DIR", str(_DEFAULT_SUBEXTRACT_JOBS_DIR)).strip()
    if not raw:
        return None
    try:
        return Path(raw).resolve()
    except OSError:
        return None


def _read_json_dict(path: Path) -> Dict[str, Any]:
    """Đọc tệp JSON dạng dict một cách an toàn; trả rỗng nếu lỗi/không tồn tại."""
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _find_handoff_raw_video(job_dir: Path, min_size: int = 0) -> Optional[Path]:
    """Tìm video gốc cho thư mục job SubExtract (hardlink nội bộ hoặc pointer hợp lệ)."""
    if not job_dir.is_dir():
        return None
    local_cand = job_dir / f"{job_dir.name}.mp4"
    try:
        if local_cand.is_file() and local_cand.stat().st_size > min_size:
            return local_cand
    except OSError:
        pass
    meta = _read_json_dict(job_dir / "handoff.json")
    for key in ("video", "video_original"):
        raw = meta.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            cand = Path(raw).resolve()
            if is_safe_stream_path(cand) and cand.is_file() and cand.stat().st_size > min_size:
                return cand
        except OSError:
            continue
    return None


def _find_handoff_delivered_video(stem: str, defer: bool = False) -> Optional[Path]:
    """Tìm thành phẩm Dubbed_<source>_<short8>.mp4 cho job SubExtract."""
    job_dir = resolve_job_dir(stem)
    res = _read_json_dict(job_dir / "handoff_result.json")
    out_dirs = _delivered_output_dirs()
    out_name = str(res.get("output_name") or "").strip()
    if out_name and Path(out_name).name == out_name:
        for out_dir in out_dirs:
            cand = out_dir / out_name
            try:
                if cand.is_file() and _valid_final_video(cand, defer=defer):
                    return cand
            except OSError:
                continue
    for key in ("delivered", "final_video"):
        raw = res.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            cand = Path(raw).resolve()
            if is_safe_stream_path(cand) and cand.is_file() and _valid_final_video(cand, defer=defer):
                return cand
        except OSError:
            continue
    if stem.startswith("subextract_"):
        short = stem[len("subextract_"):][:8]
        if len(short) == 8:
            for out_dir in out_dirs:
                try:
                    for cand in out_dir.glob(f"Dubbed_*_{short}.mp4"):
                        if cand.is_file() and _valid_final_video(cand, defer=defer):
                            return cand
                except OSError:
                    continue
    return None


def _find_raw_video_for_stem(
    stem: str,
    job_dir: Optional[Path] = None,
    *,
    include_step1: bool = True,
    min_size: int = 0,
) -> Optional[Path]:
    """Tìm video gốc dùng chung cho preview, Studio video-data, apply-edits và custom export."""
    target_dir = job_dir if job_dir is not None else resolve_job_dir(stem)
    candidates = [INPUT_DIR / f"{stem}.mp4", DOWNLOADS_DIR / f"{stem}.mp4"]
    if include_step1 and target_dir.is_dir():
        candidates.append(target_dir / "step1_extracted.mp4")
    for cand in candidates:
        try:
            if cand.is_file() and cand.stat().st_size > min_size:
                return cand
        except OSError:
            continue
    return _find_handoff_raw_video(target_dir, min_size=min_size)


def _build_handoff_ass(
    job_dir: Path,
    subtitle_settings: Dict[str, Any],
    cover_style: str,
    tw: int = 1080,
    th: int = 1920,
) -> Path:
    """Dựng blur_source.ass trực tiếp từ handoff.json khi job SubExtract chưa có ocr.json/tts.json."""
    import copy
    from datetime import timedelta
    import srt
    import handoff_api
    from ass_utils import generate_ass_file

    meta = _read_json_dict(job_dir / "handoff.json")
    cues = meta.get("cues")
    if not isinstance(cues, list) or not cues:
        raise ValueError("Artifact SubExtract thiếu danh sách phụ đề trong handoff.json")

    main_y = float(meta.get("main_y_pct") or 0.88)
    play_w = int(meta.get("width") or tw)
    play_h = int(meta.get("height") or th)
    require_geom = cover_style == "localized_blur"

    trans_override: Optional[List[Dict[str, Any]]] = None
    trans_srt = job_dir / "translated.srt"
    if trans_srt.is_file():
        try:
            trans_override = parse_srt(trans_srt.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            trans_override = None

    segments: List[Any] = []
    source_segments: List[Any] = []
    for pos, cue in enumerate(cues, start=1):
        if not isinstance(cue, dict):
            continue
        raw_text = str(cue.get("text") or "").strip()
        trans_text = str(cue.get("trans") or "").strip()
        if trans_override is not None and len(trans_override) == len(cues):
            edited_line = str(trans_override[pos - 1].get("text") or "").strip()
            if edited_line:
                trans_text = edited_line
        display = trans_text or raw_text
        if not display:
            continue
        start_s = float(cue.get("start") or 0.0)
        end_s = max(start_s + 0.08, float(cue.get("end") or (start_s + 0.25)))
        idx = int(cue.get("index") or pos)
        src_seg = srt.Subtitle(
            index=idx,
            start=timedelta(seconds=start_s),
            end=timedelta(seconds=end_s),
            content=raw_text or display,
        )
        handoff_api._attach_geometry(
            src_seg,
            cue.get("box"),
            main_y,
            require_source_geometry=require_geom,
        )
        disp_seg = copy.deepcopy(src_seg)
        disp_seg.content = display
        source_segments.append(src_seg)
        segments.append(disp_seg)

    if not segments:
        raise ValueError("Artifact SubExtract không có câu phụ đề hợp lệ để tạo ASS")

    out_ass = job_dir / "blur_source.ass"
    generate_ass_file(
        segments,
        [],
        out_ass,
        play_res_x=play_w,
        play_res_y=play_h,
        main_y_pct=main_y,
        cover_style=cover_style,
        blur_settings=subtitle_settings,
        source_segments=source_segments,
    )
    return out_ass


def _find_delivered_dubbed_video(stem: str, defer: bool = False) -> Optional[Path]:
    """Tìm Dubbed_<stem>.mp4 hoặc thành phẩm SubExtract trong OUTPUT_DIR (D:\\banve) và thư mục giọng nữ (D:\\Vẽ)."""
    for out_dir in _delivered_output_dirs():
        cand = out_dir / f"Dubbed_{stem}.mp4"
        try:
            if cand.is_file() and _valid_final_video(cand, defer=defer):
                return cand
        except OSError:
            continue
    if stem.startswith("subextract_"):
        return _find_handoff_delivered_video(stem, defer=defer)
    return None

# ===== BATCH FOLDER FRAMING STATE & WORKER =====
batch_framing_lock = threading.RLock()
batch_framing_state: Dict[str, Any] = {
    "status": "idle",  # "idle", "starting", "running", "stopping", "done", "stopped", "error"
    "current": 0,
    "total": 0,
    "percent": 0.0,
    "current_file": "",
    "input_folder": "",
    "output_folder": "",
    "completed_files": [],
    "error_files": [],
    "message": ""
}
batch_framing_stop_flag = threading.Event()
batch_framing_thread: Optional[threading.Thread] = None


def _batch_framing_state_update(**fields: Any) -> None:
    with batch_framing_lock:
        batch_framing_state.update(fields)


def _batch_framing_state_snapshot() -> Dict[str, Any]:
    with batch_framing_lock:
        snap = dict(batch_framing_state)
        snap["completed_files"] = list(batch_framing_state.get("completed_files") or [])
        snap["error_files"] = list(batch_framing_state.get("error_files") or [])
        return snap


def _extract_batch_framing_cfg(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Hợp nhất cấu hình Batch Framing từ payload.settings (UI mới) và top-level (legacy)."""
    if not isinstance(payload, dict):
        return {}
    cfg = {k: v for k, v in payload.items() if k != "settings"}
    nested = payload.get("settings")
    if isinstance(nested, dict):
        cfg.update(nested)
    return cfg


def _valid_final_video(path: Path, defer: bool = False) -> bool:
    if defer:
        try:
            st = path.stat()
            if st.st_size <= 512:
                return False
            key = ("mp4_fast", str(path), st.st_size, st.st_mtime_ns)
            hit = _artifact_cache_get(_audio_valid_cache, key)
            if hit is not None:
                return hit
            with open(path, "rb") as fh:
                hdr = fh.read(32)
            ok = b"ftyp" in hdr
            _artifact_cache_put(_audio_valid_cache, key, ok)
            return ok
        except OSError:
            return False
    return media_status(path, defer=False)["status"] == "valid"


def _valid_video_file(path: Path, *, require_audio: bool = True) -> bool:
    """Validate an MP4 output; allow video-only streams when audio is intentionally absent."""
    if _valid_final_video(path):
        return True
    if require_audio:
        return False
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
    except OSError:
        return False
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r.returncode != 0:
            return False
        data = json.loads(r.stdout)
        streams = data.get("streams", [])
        video = any(
            s.get("codec_type") == "video" and int(s.get("width", 0)) > 0 and int(s.get("height", 0)) > 0
            for s in streams
        )
        duration = float(data.get("format", {}).get("duration", 0) or 0)
        return bool(video and math.isfinite(duration) and duration > 0.05)
    except Exception:
        return False


_artifact_cache_lock = threading.Lock()
_audio_valid_cache: Dict[tuple, bool] = {}
_srt_valid_cache: Dict[tuple, bool] = {}


def _artifact_cache_get(cache: Dict[tuple, bool], key: tuple) -> Optional[bool]:
    with _artifact_cache_lock:
        return cache.get(key)


def _artifact_cache_put(cache: Dict[tuple, bool], key: tuple, value: bool) -> None:
    with _artifact_cache_lock:
        cache[key] = value
        while len(cache) > 16384:
            cache.pop(next(iter(cache)))


def _valid_audio(path: Path) -> bool:
    try:
        stat = path.stat()
        if stat.st_size <= 44:
            return False
        key = (str(path), stat.st_size, stat.st_mtime_ns)
    except OSError:
        return False
    cached = _artifact_cache_get(_audio_valid_cache, key)
    if cached is not None:
        return cached
    valid = False
    try:
        import wave
        with wave.open(str(path), "rb") as wf:
            valid = wf.getnframes() > 0 and wf.getframerate() > 0 and wf.getnchannels() > 0
    except Exception:
        try:
            import soundfile as sf
            info = sf.info(str(path))
            valid = info.frames > 0 and info.samplerate > 0 and info.channels > 0
        except (OSError, RuntimeError, ValueError):
            valid = False
    _artifact_cache_put(_audio_valid_cache, key, valid)
    return valid


def _valid_srt(path: Path, fast: bool = False) -> bool:
    try:
        stat = path.stat()
        if stat.st_size <= 10:
            return False
        key = (str(path), stat.st_size, stat.st_mtime_ns, bool(fast))
    except OSError:
        return False
    cached = _artifact_cache_get(_srt_valid_cache, key)
    if cached is not None:
        return cached
    if fast:
        try:
            with open(path, "rb") as fh:
                head = fh.read(1536).decode("utf-8-sig", errors="replace")
            valid = "-->" in head
        except OSError:
            valid = False
        _artifact_cache_put(_srt_valid_cache, key, valid)
        return valid
    try:
        segments = parse_srt(path.read_text(encoding="utf-8-sig"))
        valid = bool(segments) and all(s["end"] > s["start"] >= 0 and s["text"] for s in segments)
    except (OSError, UnicodeError):
        valid = False
    _artifact_cache_put(_srt_valid_cache, key, valid)
    return valid


def safe_check_job_artifacts(
    stem: str,
    defer_media: bool = False,
    _index: Optional[Tuple[Dict[str, Any], Dict[str, Any]]] = None,
) -> Dict[str, bool]:
    """Kiểm tra sự tồn tại của các artifact một cách an toàn trên Windows filesystem."""
    res = {
        "step1": False,
        "step2": False,
        "step3": False,
        "step3_5": False,
        "step4": False,
        "step5": False,
        "step6": False,
    }
    try:
        job_dir = resolve_job_dir(stem, _index=_index)
        if job_dir.is_dir():
            res["step1"] = _valid_audio(job_dir / "original.wav")
            no_voc = job_dir / "no_vocals.wav"
            if _valid_audio(no_voc):
                res["step2"] = True
            else:
                bs_dir = job_dir / "bs_roformer"
                if bs_dir.is_dir() and any(
                    _valid_audio(p)
                    for p in bs_dir.iterdir()
                    if p.name.lower().endswith(".wav")
                    and ("instrumental" in p.name.lower() or p.name.lower() == "no_vocals.wav")
                ):
                    res["step2"] = True
                else:
                    res["step2"] = any(
                        _valid_audio(p)
                        for pattern in ("no_vocals.wav", "*_(Instrumental)_*.wav")
                        for p in job_dir.rglob(pattern)
                    )
            res["step3"] = _valid_srt(job_dir / "original.srt", fast=defer_media)
            res["step3_5"] = res["step3"]
            res["step4"] = _valid_srt(job_dir / "translated.srt", fast=defer_media)
            res["step5"] = _valid_audio(job_dir / "mixed.wav")
            try:
                final_cand = job_dir / f"final_{stem}.mp4"
                if final_cand.is_file() and _valid_final_video(final_cand, defer=defer_media):
                    res["step6"] = True
            except OSError as _phase6_exc:
                logger.debug('Suppressed error in workflow_api.safe_check_job_artifacts (final_cand): %s', type(_phase6_exc).__name__, exc_info=False)
    except HTTPException:
        pass
    except OSError as _phase6_exc:
        logger.debug('Suppressed error in workflow_api.safe_check_job_artifacts (job_dir.is_dir): %s', type(_phase6_exc).__name__, exc_info=False)

    # Kiểm tra thêm trong banve & thư mục giọng nữ (D:\Vẽ)
    try:
        if _find_delivered_dubbed_video(stem, defer=defer_media):
            res["step6"] = True
    except OSError as _phase6_exc:
        logger.debug('Suppressed error in workflow_api.safe_check_job_artifacts (delivered_dubbed): %s', type(_phase6_exc).__name__, exc_info=False)

    return res


def parse_srt(srt_text: str) -> List[Dict[str, Any]]:
    """Phân tích nội dung tệp phụ đề SRT thành danh sách timestamp và text."""
    subtitles = []
    srt_text = srt_text.replace("\r\n", "\n").replace("\r", "\n")  # chuẩn hóa CRLF
    blocks = re.split(r"\n\s*\n", srt_text.strip())
    # P9: file không có dòng trống giữa các câu → tách theo mẫu "số thứ tự + dòng timestamp" đứng trước
    if len(blocks) == 1 and srt_text.count("-->") > 1:
        blocks = re.split(r"\n(?=\s*\d+\s*\n\d{2}:)", srt_text.strip())
    
    for block in blocks:
        lines = [l.strip() for l in block.split('\n') if l.strip()]
        if len(lines) < 2:
            continue
            
        time_line_idx = 1 if lines[0].isdigit() else 0
        if time_line_idx >= len(lines):
            continue
            
        time_match = re.search(r'(\d{2}:\d{2}:\d{2}[,\.]\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}[,\.]\d{3})', lines[time_line_idx])
        if not time_match:
            continue
            
        start_str, end_str = time_match.group(1), time_match.group(2)
        text = " ".join(lines[time_line_idx + 1:])
        
        def srt_to_sec(ts):
            ts = ts.replace(',', '.')
            parts = ts.split(':')
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
            
        try:
            start_sec = srt_to_sec(start_str)
            end_sec = srt_to_sec(end_str)
            subtitles.append({
                "index": len(subtitles) + 1,
                "start": start_sec,
                "end": end_sec,
                "start_str": start_str,
                "end_str": end_str,
                "text": text
            })
        except Exception:
            continue
            
    return subtitles


def _sync_srt_source_text(path: Path) -> None:
    """Giữ timestamp gốc nhưng cập nhật nội dung câu người dùng đã sửa ở timeline xuất."""
    source = _srt_source_copy(path)
    if not path.is_file() or not source.is_file():
        return
    try:
        src_subs = parse_srt(source.read_text(encoding="utf-8", errors="replace"))
        cur_subs = parse_srt(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return
    if not src_subs or len(src_subs) != len(cur_subs):
        return
    if not any((s.get("text") or "").strip() != (c.get("text") or "").strip()
               for s, c in zip(src_subs, cur_subs)):
        return
    blocks = [
        f"{s['index']}\n{s['start_str']} --> {s['end_str']}\n{(c.get('text') or '').strip()}\n"
        for s, c in zip(src_subs, cur_subs)
    ]
    try:
        atomic_write_text(source, "\n".join(blocks))
    except Exception as e:
        logger.warning(f"Không đồng bộ được nội dung SRT gốc cho {path.name}: {e}")


def _sync_or_snapshot_srt_source(path: Path) -> None:
    if _srt_source_copy(path).is_file():
        _sync_srt_source_text(path)
    else:
        _snapshot_srt_source(path)


def get_current_control_token() -> str:
    """Lấy token xác thực từ file workspace để bypass xác thực cục bộ."""
    try:
        from .control_token import read_control_token
    except ImportError:
        from control_token import read_control_token
    return read_control_token(WORKSPACE)


# ===== ROUTES =====

def _render_workflow_page_sync(runtime_token: Optional[str]) -> Tuple[str, int]:
    TEMPLATES_DIR = ROOT / "templates"
    template_path = TEMPLATES_DIR / "workflow.html"
    if not template_path.exists():
        return "<h2>Chưa tìm thấy file template workflow.html</h2>", 404
    content = template_path.read_text(encoding="utf-8")
    token = runtime_token or get_current_control_token()
    content = content.replace("__REPLACE_TOKEN__", token)
    content = content.replace("CONTROL_PLANE_TOKEN_PLACEHOLDER", token)
    curr_paths = AppPaths.from_environment(_BACKEND_ROOT.parent, read_environment(_BACKEND_ROOT))
    downloads_dir = curr_paths.workspace / "downloads"
    default_in = str(downloads_dir) if downloads_dir.is_dir() else str(curr_paths.input_dir)
    configured_paths = {
        "input": default_in,
        "output": str(curr_paths.output_dir),
        "framed_output": str(curr_paths.output_dir / "chong_reup"),
        "downloads": str(downloads_dir),
    }
    content = content.replace(
        "__CONFIGURED_INPUT_DIR__", html.escape(configured_paths["input"], quote=True)
    )
    content = content.replace(
        "__CONFIGURED_OUTPUT_DIR__",
        html.escape(configured_paths["output"], quote=True),
    )
    content = content.replace(
        "__CONFIGURED_FRAMED_OUTPUT_DIR__",
        html.escape(configured_paths["framed_output"], quote=True),
    )
    path_script = (
        "<script>window.AUTO_DUB_PATHS = "
        + json.dumps(configured_paths, ensure_ascii=True).replace("</", "<\\/")
        + ";</script>"
    )
    content = content.replace("</head>", f"{path_script}</head>", 1)
    return content, 200


@router.get("/quy-trinh", response_class=HTMLResponse)
async def serve_workflow_page(request: Request):
    """Phục vụ trang giao diện Studio Quy trình & Chống Re-up."""
    runtime = getattr(request.app.state, "pipeline_runtime", None)
    runtime_token = getattr(runtime, "LOCAL_TOKEN", None)
    content, status_code = await asyncio.to_thread(_render_workflow_page_sync, runtime_token)
    return HTMLResponse(content, status_code=status_code, headers={"Cache-Control": "no-store"})


@router.get("/api/canvas-settings")
async def api_get_canvas_settings():
    """Lấy cấu hình tỷ lệ và background hiện tại kèm danh sách motion & image backgrounds."""
    def _load() -> Dict[str, Any]:
        cfg = canvas_settings.get_canvas_settings()
        cfg["motion_backgrounds"] = canvas_settings.get_available_motion_backgrounds()
        cfg["image_backgrounds"] = canvas_settings.get_available_image_backgrounds()
        return cfg

    return await asyncio.to_thread(_load)


@router.post("/api/canvas-settings")
async def api_save_canvas_settings(payload: Dict[str, Any] = Body(...)):
    """Lưu cấu hình tỷ lệ và background mới cho xử lý hàng loạt."""
    return await asyncio.to_thread(canvas_settings.save_canvas_settings, payload)


@router.get("/api/workflow/motion-backgrounds")
async def api_get_motion_backgrounds():
    """Lấy danh sách các video nền chuyển động có sẵn (sóng biển, cảnh biển, rừng cây,...)."""
    return {"motion_backgrounds": await asyncio.to_thread(canvas_settings.get_available_motion_backgrounds)}


@router.get("/api/workflow/image-backgrounds")
async def api_get_image_backgrounds():
    """Lấy danh sách các ảnh nền có sẵn (Tia sáng vàng ngôi sao, xanh neon, đỏ cam,...)."""
    return {"image_backgrounds": await asyncio.to_thread(canvas_settings.get_available_image_backgrounds)}


def _detect_crop_sync(clean_p: str, padding: int) -> Dict[str, Any]:
    crop_info = detect_letterbox_crop(clean_p, padding=padding)
    thumb_info = generate_smart_thumb_mask(clean_p, tw=1080, th=1920, padding=padding)
    return {
        "status": "ok",
        "has_letterbox": crop_info is not None,
        "crop_box": crop_info,
        "thumb_info": thumb_info
    }


@router.get("/api/workflow/detect-crop")
async def api_detect_crop(path: str = Query(...), padding: int = Query(0)):
    """Tự động phát hiện viền đen kèm tọa độ vùng video an toàn tuyệt đối và thẻ chữ thumb để trực quan hóa trên Canvas."""
    clean_p = unquote(path).strip().strip('"').strip("'")
    if not clean_p:
        return JSONResponse({"status": "error", "message": "Tệp không tồn tại"}, status_code=404)
    try:
        target_p = Path(clean_p).resolve()
    except (OSError, ValueError):
        return JSONResponse({"status": "error", "message": "Đường dẫn tệp không hợp lệ"}, status_code=400)
    if not is_safe_stream_path(target_p):
        raise HTTPException(status_code=403, detail="Truy cập tệp ngoài phạm vi được phép bị từ chối")
    if target_p.suffix.lower() not in {".mp4", ".mov", ".mkv", ".webm", ".avi"}:
        raise HTTPException(status_code=403, detail="Định dạng tệp video không được hỗ trợ")
    if not target_p.is_file():
        return JSONResponse({"status": "error", "message": "Tệp không tồn tại"}, status_code=404)
    safe_padding = max(-200, min(200, int(padding)))
    return JSONResponse(await asyncio.to_thread(_detect_crop_sync, str(target_p), safe_padding))

FOLDER_PICKER_LOCK = asyncio.Lock()

@router.api_route("/api/workflow/choose-folder", methods=["GET", "POST"])
async def api_choose_workflow_folder(
    request: Request,
    initial_dir: Optional[str] = Query(None),
    title: Optional[str] = Query(None),
    must_exist: bool = Query(True)
):
    """Mở hộp thoại chọn thư mục Windows trực tiếp (Folder Picker Dialog)."""
    initial = initial_dir or ""
    dialog_title = title or "Chọn thư mục"
    need_exist = must_exist

    if request.method == "POST":
        try:
            body = await request.json()
            if isinstance(body, dict):
                initial = body.get("initial_dir") or body.get("path") or initial
                dialog_title = body.get("title") or dialog_title
                if "must_exist" in body:
                    need_exist = bool(body["must_exist"])
        except Exception as _phase6_exc:
            logger.debug('Suppressed error in workflow_api.api_choose_workflow_folder (request.json): %s', type(_phase6_exc).__name__, exc_info=False)

    initial = str(initial).strip().strip('"').strip("'")
    if not initial or not Path(initial).is_dir():
        if initial and Path(initial).parent.is_dir():
            initial = str(Path(initial).parent)
        else:
            initial = str(INPUT_DIR if "đầu vào" in dialog_title.lower() or "input" in dialog_title.lower() else OUTPUT_DIR)

    if FOLDER_PICKER_LOCK.locked():
        raise HTTPException(status_code=409, detail="Hộp thoại chọn thư mục đang mở trên màn hình.")

    async with FOLDER_PICKER_LOCK:
        import sys
        script_path = ROOT / "choose_video_folder.py"
        python_exe = sys.executable

        proc = await asyncio.create_subprocess_exec(
            python_exe, str(script_path), initial, dialog_title, str(need_exist).lower(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=180)
            if proc.returncode != 0:
                raise HTTPException(status_code=500, detail="Không mở được cửa sổ chọn thư mục Windows.")
            res = json.loads(stdout.decode("utf-8", errors="replace"))
            return {"status": "ok", "path": res.get("path", "")}
        except asyncio.TimeoutError:
            if proc.returncode is None:
                proc.kill()
                await proc.communicate()
            raise HTTPException(status_code=408, detail="Quá thời gian chọn thư mục.")


@router.get("/api/workflow/videos")
async def api_get_workflow_videos():
    """Liệt kê danh sách video trong phôi, downloads và banve kèm tình trạng 6 bước."""
    items = await asyncio.to_thread(_collect_workflow_videos)
    return {"videos": items}


_video_scan_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="workflow-videos")
_srt_preview_cache: Dict[tuple, Tuple[str, str]] = {}


def _extract_first_srt_preview(
    stem: str,
    _index: Optional[Tuple[Dict[str, Any], Dict[str, Any]]] = None,
) -> Tuple[str, str]:
    """Đọc siêu nhẹ 1.5KB đầu tiên của translated.srt (ưu tiên) hoặc original.srt để lấy câu mở đầu."""
    try:
        job_dir = resolve_job_dir(stem, _index=_index)
        if not job_dir.is_dir():
            return "", ""
    except Exception:
        return "", ""

    for fname, lang in (("translated.srt", "vi"), ("original.srt", "zh")):
        srt_p = job_dir / fname
        try:
            st = srt_p.stat()
            if st.st_size <= 0:
                continue
            cache_key = (os.path.normcase(str(srt_p)), st.st_size, st.st_mtime_ns)
        except OSError:
            continue
        with _artifact_cache_lock:
            hit = _srt_preview_cache.get(cache_key)
        if hit is not None:
            if hit[0]:
                return hit
            continue
        preview = ""
        try:
            with open(srt_p, "rb") as fh:
                head = fh.read(1536).decode("utf-8-sig", errors="replace")
            lines = []
            for raw_line in head.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                s = raw_line.strip()
                if not s:
                    if lines:
                        break
                    continue
                if s.isdigit() or "-->" in s:
                    continue
                lines.append(s)
                if len(" ".join(lines)) >= 72:
                    break
            preview = " ".join(lines).strip()
            if len(preview) > 84:
                preview = preview[:82].rstrip() + "…"
        except OSError:
            preview = ""
        val = (preview, lang if preview else "")
        with _artifact_cache_lock:
            _srt_preview_cache[cache_key] = val
            while len(_srt_preview_cache) > 8192:
                _srt_preview_cache.pop(next(iter(_srt_preview_cache)))
        if preview:
            return val
    return "", ""


def _workflow_video_entry(
    path: Path,
    source: str,
    _index: Optional[Tuple[Dict[str, Any], Dict[str, Any]]] = None,
    *,
    stem_override: Optional[str] = None,
    filename_override: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    try:
        stat = path.stat()
        stem = stem_override or path.stem
        preview_text, preview_lang = _extract_first_srt_preview(stem, _index=_index)
        entry = {
            "stem": stem,
            "filename": filename_override or path.name,
            "source": source,
            "size_mb": round(stat.st_size / (1024 * 1024), 2),
            "created_at": stat.st_mtime,
            "steps": safe_check_job_artifacts(stem, defer_media=True, _index=_index),
            "thumbnail_url": f"/api/workflow/thumbnail/{quote(stem, safe='')}",
            "preview_text": preview_text,
            "preview_lang": preview_lang,
        }
        if extra:
            entry.update(extra)
        return entry
    except OSError:
        return None


def _collect_workflow_videos() -> List[Dict[str, Any]]:
    candidates: List[Tuple[Path, str, Optional[str], Optional[str], Optional[Dict[str, Any]]]] = []
    seen_stems = set()
    for directory, source in ((INPUT_DIR, "phoi"), (DOWNLOADS_DIR, "downloads")):
        if not directory.exists():
            continue
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not entry.is_file() or not entry.name.lower().endswith(".mp4"):
                        continue
                    stem = Path(entry.name).stem
                    if stem in seen_stems:
                        continue
                    seen_stems.add(stem)
                    candidates.append((Path(entry.path), source, None, None, None))
        except OSError as _phase6_exc:
            logger.debug('Suppressed error in workflow_api._collect_workflow_videos (os.scandir): %s', type(_phase6_exc).__name__, exc_info=False)

    workspace_root = WORKSPACE.resolve()
    if workspace_root.is_dir():
        try:
            with os.scandir(workspace_root) as entries:
                for entry in entries:
                    if not entry.is_dir() or not entry.name.startswith("subextract_"):
                        continue
                    stem = entry.name
                    if stem in seen_stems:
                        continue
                    sub_dir = Path(entry.path)
                    meta_path = sub_dir / "handoff.json"
                    if not meta_path.is_file():
                        continue
                    meta = _read_json_dict(meta_path)
                    raw_path = _find_handoff_raw_video(sub_dir)
                    media_path = raw_path or _find_handoff_delivered_video(stem, defer=True)
                    if not media_path:
                        continue
                    seen_stems.add(stem)
                    source_filename = str(meta.get("source_filename") or media_path.name or f"{stem}.mp4").strip()
                    candidates.append((
                        media_path,
                        "subextract",
                        stem,
                        source_filename,
                        {"is_subextract": True, "source_filename": source_filename},
                    ))
        except OSError as _phase6_exc:
            logger.debug('Suppressed error in workflow_api._collect_workflow_videos (subextract scandir): %s', type(_phase6_exc).__name__, exc_info=False)

    if not candidates:
        return []
    shared_index = _build_workspace_job_index(workspace_root)
    items = [item for item in _video_scan_pool.map(
        lambda c: _workflow_video_entry(
            c[0],
            c[1],
            _index=shared_index,
            stem_override=c[2],
            filename_override=c[3],
            extra=c[4],
        ),
        candidates,
    ) if item]
    items.sort(key=lambda item: item.get("created_at", 0), reverse=True)
    return items


def _find_vocal_files(job_dir: Optional[Path]) -> Tuple[Optional[Path], Optional[Path]]:
    """
    Tìm file nhạc nền đã tách (instrumental / no_vocals) và file giọng nói đã tách (vocals).
    Ưu tiên thư mục bs_roformer (BS-RoFormer SDR 12.97dB), sau đó đến htdemucs và thư mục gốc.
    Chỉ chấp nhận các tệp âm thanh hợp lệ (_valid_audio) để tránh nhận nhầm tệp rỗng/lỗi dở dang.
    """
    if not job_dir or not isinstance(job_dir, Path) or not job_dir.is_dir():
        return None, None
    inst_path = None
    voc_path = None
    _skip_names = {"original.wav", "mixed.wav", "manual_tts_track.wav", "_studio_tts_bed.wav"}

    # 1. Kiểm tra thư mục bs_roformer
    bs_dir = job_dir / "bs_roformer"
    if bs_dir.is_dir():
        for f in bs_dir.iterdir():
            fn = f.name.lower()
            if fn.endswith(".wav") and fn not in _skip_names and _valid_audio(f):
                if "instrumental" in fn and not inst_path:
                    inst_path = f
                elif "vocals" in fn and not voc_path:
                    voc_path = f

    # 2. Kiểm tra thư mục htdemucs hoặc quét toàn bộ job_dir
    if not (inst_path and voc_path):
        for root, dirs, files in os.walk(job_dir):
            for fname in files:
                fl = fname.lower()
                if fl.endswith(".wav") and fl not in _skip_names:
                    cand = Path(root) / fname
                    if (fl == "no_vocals.wav" or "instrumental" in fl or fl == "bgm.wav") and not inst_path:
                        if _valid_audio(cand):
                            inst_path = cand
                    elif (fl == "vocals.wav" or ("vocals" in fl and "no_vocals" not in fl)) and not voc_path:
                        if _valid_audio(cand):
                            voc_path = cand
            if inst_path and voc_path:
                break

    return inst_path, voc_path


def _get_workflow_video_data_sync(stem: str) -> Dict[str, Any]:
    job_dir = resolve_job_dir(stem)

    # 1. Tìm video phôi/download/SubExtract gốc (raw_video)
    raw_video_url = ""
    try:
        raw_cand = _find_raw_video_for_stem(stem, job_dir=job_dir, include_step1=True)
        if raw_cand:
            raw_video_url = stream_file_url(raw_cand)
    except OSError as _phase6_exc:
        logger.debug('Suppressed error in workflow_api.api_get_workflow_video_data (raw_cand): %s', type(_phase6_exc).__name__, exc_info=False)

    # 2. Tìm video thành phẩm hoàn tất (final_video - ĐÃ LỒNG TIẾNG & CHE SUB)
    has_timeline_manifest = job_dir.is_dir() and (job_dir / "studio_timeline_render.json").is_file()
    final_video_url = ""
    final_video_path: Optional[Path] = None
    try:
        if job_dir.is_dir():
            for item in job_dir.iterdir():
                if item.name == f"final_{stem}.mp4" and _valid_video_file(item, require_audio=not has_timeline_manifest):
                    final_video_path = item
                    final_video_url = stream_file_url(item)
                    break
        if not final_video_url:
            delivered_cand = _find_delivered_dubbed_video(stem)
            if delivered_cand:
                final_video_path = delivered_cand
                final_video_url = stream_file_url(delivered_cand)
    except OSError as _phase6_exc:
        logger.debug('Suppressed error in workflow_api.api_get_workflow_video_data (job_dir.is_dir): %s', type(_phase6_exc).__name__, exc_info=False)

    # Mặc định: Nếu đã có bản hoàn tất, phát bản hoàn tất (đầy đủ âm thanh lồng tiếng & che sub)
    # Nếu chưa hoàn tất, phát bản gốc
    active_video_url = final_video_url if final_video_url else raw_video_url

    # 3. Phân tích phụ đề gốc và phụ đề dịch
    orig_subtitles = []
    trans_subtitles = []
    try:
        if job_dir.is_dir():
            orig_srt_file = job_dir / "original.srt"
            if orig_srt_file.is_file():
                try:
                    orig_subtitles = parse_srt(orig_srt_file.read_text(encoding="utf-8", errors="replace"))
                except Exception as e:
                    logger.warning(f"Error parsing original.srt: {e}")

            trans_srt_file = job_dir / "translated.srt"
            if trans_srt_file.is_file():
                try:
                    trans_subtitles = parse_srt(trans_srt_file.read_text(encoding="utf-8", errors="replace"))
                except Exception as e:
                    logger.warning(f"Error parsing translated.srt: {e}")
    except OSError as _phase6_exc:
        logger.debug('Suppressed error in workflow_api.api_get_workflow_video_data (job_dir.is_dir): %s', type(_phase6_exc).__name__, exc_info=False)

    combined_subs = []
    if trans_subtitles:
        # Translation timings remain authoritative; source text follows temporal overlap.
        aligned_orig = align_subtitle_texts(trans_subtitles, orig_subtitles)
        for i, ts in enumerate(trans_subtitles):
            combined_subs.append({
                "index": ts["index"],
                "start": ts["start"],
                "end": ts["end"],
                "start_str": ts["start_str"],
                "end_str": ts["end_str"],
                "text": ts["text"],
                "original_text": aligned_orig[i] if i < len(aligned_orig) else ""
            })
    elif orig_subtitles:
        for os_item in orig_subtitles:
            combined_subs.append({
                "index": os_item["index"],
                "start": os_item["start"],
                "end": os_item["end"],
                "start_str": os_item["start_str"],
                "end_str": os_item["end_str"],
                "text": os_item["text"],
                "original_text": os_item["text"]
            })

    # 4. Stream URLs cho từng bước
    step1_audio = ""
    step5_audio = ""
    try:
        if job_dir.is_dir():
            if (job_dir / "original.wav").is_file():
                step1_audio = stream_file_url(job_dir / "original.wav")
            if (job_dir / "mixed.wav").is_file():
                step5_audio = stream_file_url(job_dir / "mixed.wav")
    except OSError as _phase6_exc:
        logger.debug('Suppressed error in workflow_api.api_get_workflow_video_data (job_dir.is_dir): %s', type(_phase6_exc).__name__, exc_info=False)

    has_demucs = False
    try:
        if job_dir.is_dir() and ((job_dir / "htdemucs").is_dir() or (job_dir / "bs_roformer").is_dir()):
            has_demucs = True
    except OSError as _phase6_exc:
        logger.debug('Suppressed error in workflow_api.api_get_workflow_video_data (job_dir.is_dir): %s', type(_phase6_exc).__name__, exc_info=False)

    inst_file, voc_file = _find_vocal_files(job_dir) if job_dir.is_dir() else (None, None)
    has_vocal_sep = bool(inst_file and voc_file and inst_file.is_file() and voc_file.is_file())
    inst_url = stream_file_url(inst_file) if (inst_file and inst_file.is_file()) else ""
    voc_url = stream_file_url(voc_file) if (voc_file and voc_file.is_file()) else ""

    manual_tts_file = job_dir / "manual_tts_track.wav" if job_dir.is_dir() else None
    has_manual_tts = bool(manual_tts_file and _valid_audio(manual_tts_file))
    manual_tts_url = stream_file_url(manual_tts_file, cache_bust=True) if has_manual_tts else ""
    manual_tts_newer = False
    if has_manual_tts and manual_tts_file:
        try:
            if not final_video_path or not final_video_path.is_file():
                manual_tts_newer = True
            else:
                manual_tts_newer = manual_tts_file.stat().st_mtime >= final_video_path.stat().st_mtime - 0.5
        except OSError:
            manual_tts_newer = False

    eff_step5_audio = step5_audio or manual_tts_url

    has_timeline_render = bool(job_dir.is_dir() and (job_dir / "studio_timeline_render.json").is_file())
    return {
        "stem": stem,
        "thumbnail_url": f"/api/workflow/thumbnail/{quote(stem, safe='')}",
        "video_url": active_video_url,
        "final_video_url": final_video_url,
        "raw_video_url": raw_video_url,
        "has_final": bool(final_video_url),
        "has_timeline_render": has_timeline_render,
        "has_ai_sub": bool(trans_subtitles),
        "has_chinese_sub": bool(orig_subtitles),
        "has_manual_tts": has_manual_tts,
        "manual_tts_newer": manual_tts_newer,
        "manual_tts_url": manual_tts_url,
        "chinese_subtitles": orig_subtitles,
        "vietnamese_subtitles": trans_subtitles,
        "subtitles": combined_subs,
        "vocal_separation": {
            "has_separated": has_vocal_sep,
            "has_instrumental": bool(inst_url),
            "has_vocals": bool(voc_url),
            "instrumental_url": inst_url,
            "vocals_url": voc_url,
            "status": "completed" if has_vocal_sep else "none"
        },
        "steps": {
            "step1": {"ready": bool(step1_audio), "audio_url": step1_audio, "title": "Trích xuất âm thanh (original.wav)"},
            "step2": {
                "ready": has_demucs or has_vocal_sep or bool(inst_url),
                "title": "Tách âm nền BS-RoFormer / Demucs (bs_roformer)",
                "instrumental_url": inst_url,
                "vocals_url": voc_url,
            },
            "step3": {"ready": bool(orig_subtitles), "count": len(orig_subtitles), "title": "Nhận diện giọng Faster-Whisper (original.srt)"},
            "step3_5": {"ready": bool(orig_subtitles), "title": "Quét chữ & che phụ đề cũ (OCR Subtitle Band)"},
            "step4": {"ready": bool(trans_subtitles), "count": len(trans_subtitles), "title": "Dịch phụ đề Gemini AI (translated.srt)"},
            "step5": {"ready": bool(eff_step5_audio), "audio_url": eff_step5_audio, "title": "Lồng tiếng AI TTS (mixed.wav)"},
            "step6": {"ready": bool(final_video_url), "video_url": final_video_url, "title": "Xuất bản video NVENC GPU (final.mp4)"}
        }
    }


@router.get("/api/workflow/video-data")
async def api_get_workflow_video_data(stem: str = Query(...)):
    """
    Trả về dữ liệu video hoàn tất (lồng tiếng + che sub) vs video gốc,
    cùng phụ đề, âm thanh và thông tin 6 bước chi tiết.
    """
    stem = safe_stem(stem)
    return await asyncio.to_thread(_get_workflow_video_data_sync, stem)


def is_safe_stream_path(target_path: Path) -> bool:
    """Kiểm tra đường dẫn file có nằm trong các thư mục được phép phục vụ không (chống Path Traversal)."""
    allowed_roots: List[Path] = [
        WORKSPACE.resolve(),
        INPUT_DIR.resolve(),
        OUTPUT_DIR.resolve(),
        DOWNLOADS_DIR.resolve(),
    ]
    sx_root = _subextract_jobs_root()
    if sx_root is not None:
        allowed_roots.append(sx_root)
    for out_d in _delivered_output_dirs():
        try:
            r_out = out_d.resolve()
            if r_out not in allowed_roots:
                allowed_roots.append(r_out)
        except OSError:
            pass
    # Bổ sung các thư mục batch framing nếu đang hoạt động
    with batch_framing_lock:
        batch_folders = [batch_framing_state.get(k) for k in ("input_folder", "output_folder")]
    for fld in batch_folders:
        if fld:
            try:
                allowed_roots.append(Path(fld).resolve())
            except Exception as _phase6_exc:
                logger.debug('Suppressed error in workflow_api.is_safe_stream_path (allowed_roots.append): %s', type(_phase6_exc).__name__, exc_info=False)

    resolved = target_path.resolve()
    for root in allowed_roots:
        try:
            if resolved == root or resolved.is_relative_to(root):
                return True
        except (ValueError, AttributeError):
            try:
                resolved.relative_to(root)
                return True
            except ValueError as _phase6_exc:
                logger.debug('Suppressed error in workflow_api.is_safe_stream_path (resolved.relative_to): %s', type(_phase6_exc).__name__, exc_info=False)
    return False


@router.get("/api/workflow/stream-file")
async def api_stream_workflow_file(path: str = Query(...)):
    """Stream file media an toàn cho trình phát web."""
    try:
        clean_p = Path(path).resolve()
        if not is_safe_stream_path(clean_p):
            raise HTTPException(status_code=403, detail="Truy cập tệp ngoài phạm vi được phép bị từ chối")

        if not clean_p.is_file():
            raise HTTPException(status_code=404, detail="Không tìm thấy tệp")

        valid_exts = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".wav", ".mp3", ".aac", ".jpg", ".png", ".webp"}
        if clean_p.suffix.lower() not in valid_exts:
            raise HTTPException(status_code=403, detail="Định dạng tệp không được hỗ trợ")

        media_type = mimetypes.guess_type(clean_p.name)[0] or "application/octet-stream"
        return FileResponse(str(clean_p), media_type=media_type)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Lỗi stream file: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ===== BATCH FOLDER FRAMING ENDPOINTS =====

@router.post("/api/workflow/batch-framing/scan")
async def api_scan_batch_folder(payload: Dict[str, Any] = Body(...)):
    """Quét toàn bộ video có trong một thư mục bất kỳ do người dùng chỉ định."""
    folder_path = payload.get("folder_path", "").strip()
    if not folder_path:
        raise HTTPException(status_code=400, detail="Vui lòng nhập đường dẫn thư mục")

    p = Path(folder_path)
    if not p.is_dir():
        raise HTTPException(status_code=404, detail=f"Không tìm thấy thư mục: {folder_path}")

    found_videos = []
    valid_exts = {".mp4", ".mov", ".mkv", ".webm"}
    try:
        for f in p.glob("*"):
            if f.is_file() and f.suffix.lower() in valid_exts and f.stat().st_size > 1000:
                found_videos.append({
                    "name": f.name,
                    "stem": f.stem,
                    "path": str(f).replace("\\", "/"),
                    "size_mb": round(f.stat().st_size / (1024 * 1024), 2),
                    "modified": f.stat().st_mtime
                })
        found_videos.sort(key=lambda x: x["modified"], reverse=True)
        return {
            "status": "ok",
            "folder_path": str(p).replace("\\", "/"),
            "total": len(found_videos),
            "videos": found_videos
        }
    except Exception as e:
        logger.error(f"Lỗi quét thư mục: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def _build_anti_reup_video_filter(
    v_input_path: Path,
    cfg: Dict[str, Any],
    tw: int,
    th: int,
    srt_filter: str = "",
    real_motion_override: Optional[str] = None,
) -> Tuple[List[str], str]:
    """Xây dựng extra_inputs & filter_complex cho chế độ khung nền chống Re-up (dùng chung cho Xuất lẻ & Hàng loạt)."""
    bg_type = str(cfg.get("bg_type", "image")).lower()
    motion_bg_enabled = bool(cfg.get("motion_bg_enabled", False))
    if motion_bg_enabled:
        bg_type = "video_motion"
    elif bg_type == "video_motion" and not motion_bg_enabled:
        bg_type = "image"

    bg_motion_file = str(cfg.get("bg_motion_file", "song_bien.mp4"))
    bg_image_file = str(cfg.get("bg_image_file", "tia_sang_vang_ngoi_sao.jpg"))
    auto_crop_black_bars = bool(cfg.get("auto_crop_black_bars", True))
    video_scale = float(cfg.get("video_scale", 1.0))
    mirror = bool(cfg.get("mirror", False))
    protect_top_thumb = bool(cfg.get("protect_top_thumb", True))
    crop_padding = int(cfg.get("crop_padding", 0))

    flip_str = "hflip," if mirror else ""
    fw = max(100, int(tw * video_scale)) & ~1
    fh = max(100, int(th * video_scale)) & ~1
    safe_color = safe_hex_color(cfg.get("bg_color", "#f59e0b"), "#f59e0b").replace("#", "0x")

    real_motion_path = (
        real_motion_override
        if real_motion_override is not None
        else (resolve_motion_bg_path(bg_motion_file) if bg_type == "video_motion" else "")
    )
    real_image_path = resolve_image_bg_path(bg_image_file) if bg_type == "image" else ""
    smart_mask_info = (
        generate_smart_thumb_mask(str(v_input_path), tw=tw, th=th, padding=crop_padding)
        if protect_top_thumb
        else None
    )

    if smart_mask_info and smart_mask_info.get("thumb_found"):
        mask_file = smart_mask_info["mask_path"]
        fg_chain = f"[0:v]{flip_str}scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},setsar=1[fg];"
        tail_chain = f"[fg][msk]alphamerge=shortest=1[fg_alpha];[bg][fg_alpha]overlay=0:0:shortest=1{srt_filter}[outv]"
        if bg_type == "video_motion" and real_motion_path and os.path.isfile(real_motion_path):
            extra_inputs = ["-stream_loop", "-1", "-i", real_motion_path, "-loop", "1", "-i", mask_file]
            fc = (
                f"[1:v]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},setsar=1[bg];"
                f"{fg_chain}[2:v]scale={tw}:{th},setsar=1[msk];{tail_chain}"
            )
        elif bg_type == "image" and real_image_path and os.path.isfile(real_image_path):
            extra_inputs = ["-loop", "1", "-i", real_image_path, "-loop", "1", "-i", mask_file]
            fc = (
                f"[1:v]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},setsar=1[bg];"
                f"{fg_chain}[2:v]scale={tw}:{th},setsar=1[msk];{tail_chain}"
            )
        elif bg_type == "blur":
            extra_inputs = ["-loop", "1", "-i", mask_file]
            fc = (
                f"[0:v]split=2[v_orig][v_bg];"
                f"[v_bg]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},boxblur=25:5,setsar=1,colorlevels=rimax=0.65:gimax=0.65:bimax=0.65[bg];"
                f"[v_orig]{flip_str}scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},setsar=1[fg];"
                f"[1:v]scale={tw}:{th},setsar=1[msk];{tail_chain}"
            )
        else:
            extra_inputs = ["-loop", "1", "-i", mask_file]
            fc = f"color=c={safe_color}:s={tw}x{th}:r=30[bg];{fg_chain}[1:v]scale={tw}:{th},setsar=1[msk];{tail_chain}"
        return extra_inputs, fc

    crop_prefix = ""
    if auto_crop_black_bars:
        crop_box = detect_letterbox_crop(str(v_input_path), padding=crop_padding)
        if crop_box:
            crop_prefix = f"crop={crop_box['w']}:{crop_box['h']}:{crop_box['x']}:{crop_box['y']},"

    if video_scale >= 0.99:
        scale_fg = f"{crop_prefix}{flip_str}scale={tw}:{th}:force_original_aspect_ratio=decrease,setsar=1"
        overlay_coord = "(W-w)/2:(H-h)/2"
    else:
        scale_fg = f"{crop_prefix}{flip_str}scale={fw}:{fh}:force_original_aspect_ratio=decrease,setsar=1"
        overlay_coord = "(W-w)/2:(H-h)/2"

    extra_inputs: List[str] = []
    if bg_type == "video_motion" and real_motion_path and os.path.isfile(real_motion_path):
        extra_inputs = ["-stream_loop", "-1", "-i", real_motion_path]
        fc = (
            f"[1:v]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},setsar=1[bg];"
            f"[0:v]{scale_fg}[fg];[bg][fg]overlay={overlay_coord}:shortest=1{srt_filter}[outv]"
        )
    elif bg_type == "image" and real_image_path and os.path.isfile(real_image_path):
        extra_inputs = ["-loop", "1", "-i", real_image_path]
        fc = (
            f"[1:v]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},setsar=1[bg];"
            f"[0:v]{scale_fg}[fg];[bg][fg]overlay={overlay_coord}:shortest=1{srt_filter}[outv]"
        )
    elif bg_type == "blur":
        fc = (
            f"[0:v]split=2[bg_in][fg_in];"
            f"[bg_in]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},boxblur=25:5,setsar=1,colorlevels=rimax=0.65:gimax=0.65:bimax=0.65[bg];"
            f"[fg_in]{scale_fg}[fg];[bg][fg]overlay={overlay_coord}:shortest=1{srt_filter}[outv]"
        )
    else:
        fc = f"color=c={safe_color}:s={tw}x{th}:r=30[bg];[0:v]{scale_fg}[fg];[bg][fg]overlay={overlay_coord}:shortest=1{srt_filter}[outv]"
    return extra_inputs, fc


def _batch_framing_worker(input_dir: Path, output_dir: Path, cfg: Dict[str, Any]):
    """Tiến trình ngầm lồng khung chống re-up hàng loạt cho cả thư mục."""
    cfg = _extract_batch_framing_cfg(cfg)
    try:
        if str(cfg.get("sub_cover_style", "solid_box")).lower() == "localized_blur":
            _batch_framing_state_update(
                status="error",
                message="Đổi kiểu che sang làm mờ cần xuất từ video nguồn trong Studio; chèn khung hàng loạt chỉ xử lý thành phẩm.",
            )
            return

        with batch_framing_lock:
            if batch_framing_state.get("status") == "stopping" and batch_framing_stop_flag.is_set():
                batch_framing_state.update({
                    "status": "stopped",
                    "message": "Đã dừng tiến trình theo yêu cầu của bạn",
                })
                return
            if batch_framing_state.get("status") != "starting":
                batch_framing_stop_flag.clear()

        aspect = str(cfg.get("aspect_ratio", "9:16")).lower()
        bg_type = str(cfg.get("bg_type", "image")).lower()
        motion_bg_enabled = bool(cfg.get("motion_bg_enabled", False))
        if motion_bg_enabled:
            bg_type = "video_motion"
        elif bg_type == "video_motion" and not motion_bg_enabled:
            bg_type = "image"

        bg_motion_file = str(cfg.get("bg_motion_file", "song_bien.mp4"))
        mirror = bool(cfg.get("mirror", False))

        if aspect == "9:16":
            tw, th = 1080, 1920
        elif aspect == "16:9":
            tw, th = 1920, 1080
        elif aspect == "1:1":
            tw, th = 1080, 1080
        elif aspect == "4:5":
            tw, th = 1080, 1350
        else:
            tw, th = 1080, 1920

        real_motion_path = resolve_motion_bg_path(bg_motion_file) if bg_type == "video_motion" else ""

        # Lấy danh sách video
        valid_exts = {".mp4", ".mov", ".mkv", ".webm"}
        video_files = [
            f for f in input_dir.glob("*")
            if f.is_file() and f.suffix.lower() in valid_exts and f.stat().st_size > 1000
        ]
        total = len(video_files)

        with batch_framing_lock:
            if batch_framing_stop_flag.is_set():
                batch_framing_state.update({
                    "status": "stopped",
                    "message": "Đã dừng tiến trình theo yêu cầu của bạn",
                })
                return
            batch_framing_state.update({
                "status": "running",
                "current": 0,
                "total": total,
                "percent": 0.0,
                "current_file": "",
                "completed_files": [],
                "error_files": [],
                "message": f"Bắt đầu xử lý {total} video...",
            })

        output_dir.mkdir(parents=True, exist_ok=True)

        for idx, v_file in enumerate(video_files, 1):
            if batch_framing_stop_flag.is_set():
                _batch_framing_state_update(
                    status="stopped",
                    message="Đã dừng tiến trình theo yêu cầu của bạn",
                )
                return

            _batch_framing_state_update(
                current=idx,
                current_file=v_file.name,
                percent=round(((idx - 1) / total) * 100, 1),
            )

            out_name = f"ChongReup_{v_file.stem}.mp4"
            out_path = output_dir / out_name

            # Xây dựng filter graph
            # Đảm bảo khi lật video (mirror), phụ đề tiếng Việt KHÔNG BAO GIỜ bị lật ngược chữ
            is_rendered_input = v_file.stem.startswith(("Dubbed_", "final_"))
            raw_stem = v_file.stem
            if raw_stem.startswith("Dubbed_"):
                raw_stem = raw_stem[7:]
            elif raw_stem.startswith("final_"):
                raw_stem = raw_stem[6:]

            try:
                job_dir = resolve_job_dir(raw_stem)
            except HTTPException:
                job_dir = WORKSPACE / raw_stem
            srt_file = None
            if job_dir.is_dir() and (job_dir / "translated.srt").is_file():
                srt_file = job_dir / "translated.srt"

            input_v = v_file
            audio_input = v_file
            srt_filter = ""
            # Nếu lật ngược và có file phụ đề dịch + phôi gốc, dùng phôi gốc lật rồi ghép sub lên trên
            # đồng thời bảo toàn âm thanh lồng tiếng Việt (job_dir/mixed.wav hoặc v_file), không lấy tiếng Trung gốc.
            if mirror and srt_file:
                raw_source = _find_raw_video_for_stem(raw_stem, job_dir=job_dir, include_step1=True)
                if raw_source is None:
                    for raw_dir in (INPUT_DIR, DOWNLOADS_DIR):
                        for ext in (".mov", ".mkv", ".webm", ".avi"):
                            cand = raw_dir / f"{raw_stem}{ext}"
                            if cand.is_file():
                                raw_source = cand
                                break
                        if raw_source is not None:
                            break

                # Chỉ chèn lại phụ đề khi dùng nguồn chưa burn-sub (phôi gốc hoặc video đầu vào không phải bản Dubbed_/final_).
                if raw_source is not None or not is_rendered_input:
                    if raw_source is not None:
                        input_v = raw_source

                    mixed_wav = job_dir / "mixed.wav"
                    if job_dir.is_dir() and mixed_wav.is_file() and _valid_audio(mixed_wav):
                        audio_input = mixed_wav
                    else:
                        audio_input = v_file

                    custom_ass = build_custom_ass_file(job_dir, cfg, tw, th) if job_dir.is_dir() else None
                    if custom_ass and custom_ass.is_file():
                        clean_ass = escape_ffmpeg_filter_path(custom_ass)
                        srt_filter = f",ass='{clean_ass}'"
                    else:
                        clean_srt = escape_ffmpeg_filter_path(srt_file)
                        style_str = build_ass_force_style(cfg, default_font_size=16)
                        srt_filter = f",subtitles='{clean_srt}':force_style='{style_str}'"

            # Kiểm tra bất đối xứng thời lượng video vs audio (ngăn ngừa đơ hình ở cuối)
            stream_durs = probe_stream_durations(str(input_v))
            v_dur = stream_durs.get("video")
            separate_audio = audio_input.resolve() != input_v.resolve()
            if separate_audio:
                audio_durs = probe_stream_durations(str(audio_input))
                a_dur = audio_durs.get("audio") or audio_durs.get("format")
            else:
                a_dur = stream_durs.get("audio") or stream_durs.get("format")
            duration_args = []
            if v_dur and a_dur and (v_dur < a_dur - 1.0):
                logger.info(
                    f"Video {v_file.name} có luồng video ({v_dur:.2f}s) ngắn hơn audio ({a_dur:.2f}s) "
                    f"-> Tự động cắt khớp {v_dur:.2f}s để tránh đơ màn hình"
                )
                duration_args = ["-t", f"{v_dur:.3f}"]

            extra_inputs, fc = _build_anti_reup_video_filter(
                input_v, cfg, tw, th, srt_filter=srt_filter, real_motion_override=real_motion_path
            )

            # Lồng Watermark mờ mờ cố định ở góc phải nếu được kích hoạt
            wm_filt = build_watermark_filter(cfg, tw, th)
            if wm_filt:
                fc = fc.replace("[outv]", f"{wm_filt}[outv]")

            cmd_inputs = ["ffmpeg", "-y", "-i", str(input_v)]
            if extra_inputs:
                cmd_inputs.extend(extra_inputs)
            if separate_audio:
                audio_idx = cmd_inputs.count("-i")
                cmd_inputs.extend(["-i", str(audio_input)])
                map_audio = f"{audio_idx}:a?"
            else:
                map_audio = "0:a?"

            def build_framing_command(encoder_args):
                return cmd_inputs + [
                    "-filter_complex", fc,
                    "-map", "[outv]",
                    "-map", map_audio,
                    "-c:v",
                ] + encoder_args + [
                    "-c:a", "aac",
                    "-b:a", "192k",
                    "-movflags", "+faststart",
                    "-shortest",
                ] + duration_args + [
                    str(out_path)
                ]

            success = False
            sem_acquired = False
            try:
                from v1_gpu_gatekeeper import gpu_gatekeeper

                while not sem_acquired:
                    if batch_framing_stop_flag.is_set():
                        _batch_framing_state_update(
                            status="stopped",
                            message="Đã dừng tiến trình theo yêu cầu của bạn",
                        )
                        return
                    sem_acquired = _TIMELINE_RENDER_SEM.acquire(timeout=0.25)

                if batch_framing_stop_flag.is_set():
                    _batch_framing_state_update(
                        status="stopped",
                        message="Đã dừng tiến trình theo yêu cầu của bạn",
                    )
                    return
                with gpu_gatekeeper("video_rendering", check_stop=batch_framing_stop_flag.is_set):
                    if batch_framing_stop_flag.is_set():
                        _batch_framing_state_update(
                            status="stopped",
                            message="Đã dừng tiến trình theo yêu cầu của bạn",
                        )
                        return
                    success, _ = run_with_encoder_fallback(
                        build_framing_command,
                        ["h264_nvenc", "-preset", "p4", "-b:v", "7500k"],
                        ["libx264", "-preset", "veryfast", "-crf", "22"],
                        run=lambda command: subprocess.run(
                            command, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=300,
                        ),
                        ok=lambda result: result.returncode == 0 and _valid_final_video(out_path),
                        should_stop=batch_framing_stop_flag.is_set,
                    )
            except Exception as e:
                if batch_framing_stop_flag.is_set():
                    out_path.unlink(missing_ok=True)
                    _batch_framing_state_update(
                        status="stopped",
                        message="Đã dừng tiến trình theo yêu cầu của bạn",
                    )
                    return
                logger.error(f"Batch framing render failed for {v_file.name}: {e}")
                success = False
            finally:
                if sem_acquired:
                    _TIMELINE_RENDER_SEM.release()

            if batch_framing_stop_flag.is_set():
                if not success:
                    out_path.unlink(missing_ok=True)
                _batch_framing_state_update(
                    status="stopped",
                    message="Đã dừng tiến trình theo yêu cầu của bạn",
                )
                return

            if not success:
                out_path.unlink(missing_ok=True)

            with batch_framing_lock:
                if success:
                    clean_out_str = str(out_path).replace("\\", "/")
                    batch_framing_state["completed_files"].append({
                        "name": out_name,
                        "path": clean_out_str,
                        "size_mb": round(out_path.stat().st_size / (1024 * 1024), 2),
                        "url": stream_file_url(out_path),
                    })
                else:
                    batch_framing_state["error_files"].append(v_file.name)
                batch_framing_state["percent"] = round((idx / total) * 100, 1)

        with batch_framing_lock:
            if batch_framing_stop_flag.is_set():
                batch_framing_state.update({
                    "status": "stopped",
                    "message": "Đã dừng tiến trình theo yêu cầu của bạn",
                })
            else:
                done_count = len(batch_framing_state["completed_files"])
                batch_framing_state.update({
                    "status": "done",
                    "current": total,
                    "percent": 100.0,
                    "message": f"Hoàn tất! Đã chèn khung chống re-up cho {done_count}/{total} video.",
                })
    except Exception as exc:
        logger.exception("Batch framing worker lỗi không mong muốn")
        _batch_framing_state_update(
            status="error",
            message=f"Lỗi chèn khung hàng loạt: {exc}"[:300],
        )
    finally:
        with batch_framing_lock:
            if batch_framing_state.get("status") in ("starting", "running", "stopping"):
                if batch_framing_stop_flag.is_set():
                    batch_framing_state.update({
                        "status": "stopped",
                        "message": "Đã dừng tiến trình theo yêu cầu của bạn",
                    })
                else:
                    batch_framing_state.update({
                        "status": "error",
                        "message": batch_framing_state.get("message") or "Tiến trình chèn khung kết thúc bất thường",
                    })


@router.post("/api/workflow/batch-framing/start")
async def api_start_batch_framing(payload: Dict[str, Any] = Body(...)):
    """Khởi chạy tiến trình lồng khung chống re-up hàng loạt cho cả thư mục."""
    global batch_framing_thread
    cfg = _extract_batch_framing_cfg(payload)
    if str(cfg.get("sub_cover_style", "solid_box")).lower() == "localized_blur":
        raise HTTPException(
            status_code=409,
            detail="Đổi kiểu che sang làm mờ cần xuất từ video nguồn trong Studio; chèn khung hàng loạt chỉ xử lý thành phẩm.",
        )

    input_folder = str(payload.get("input_folder") or "").strip()
    output_folder = str(payload.get("output_folder") or "").strip()
    if not input_folder:
        raise HTTPException(status_code=400, detail="Vui lòng nhập thư mục đầu vào")
    if not output_folder:
        output_folder = str(Path(input_folder) / "chong_reup")

    input_dir = Path(input_folder)
    output_dir = Path(output_folder)
    if not input_dir.is_dir():
        raise HTTPException(status_code=404, detail="Thư mục đầu vào không tồn tại")
    if output_dir.exists() and not output_dir.is_dir():
        raise HTTPException(status_code=400, detail="Thư mục xuất đang trỏ tới một tệp, không phải thư mục")

    with batch_framing_lock:
        active_status = batch_framing_state.get("status") in ("starting", "running", "stopping")
        active_thread = batch_framing_thread is not None and batch_framing_thread.is_alive()
        if active_status or active_thread:
            raise HTTPException(
                status_code=409,
                detail="Đang có một tiến trình chèn khung hàng loạt đang chạy!",
            )

        batch_framing_stop_flag.clear()
        batch_framing_state.update({
            "status": "starting",
            "current": 0,
            "total": 0,
            "percent": 0.0,
            "current_file": "",
            "input_folder": str(input_dir).replace("\\", "/"),
            "output_folder": str(output_dir).replace("\\", "/"),
            "completed_files": [],
            "error_files": [],
            "message": "Đang khởi tạo danh sách video...",
        })
        worker_thread = threading.Thread(
            target=_batch_framing_worker,
            args=(input_dir, output_dir, cfg),
            daemon=True,
        )
        try:
            worker_thread.start()
        except RuntimeError as exc:
            batch_framing_state.update({
                "status": "error",
                "message": "Không thể khởi chạy luồng chèn khung hàng loạt.",
            })
            raise HTTPException(
                status_code=503,
                detail="Không thể khởi chạy tiến trình chèn khung hàng loạt. Vui lòng thử lại.",
            ) from exc
        batch_framing_thread = worker_thread
    return {"status": "ok", "message": "Đã bắt đầu tiến trình chèn khung chống re-up hàng loạt"}


@router.get("/api/workflow/batch-framing/status")
async def api_get_batch_framing_status():
    """Lấy trạng thái tiến trình chèn khung hàng loạt theo thời gian thực."""
    return _batch_framing_state_snapshot()


@router.post("/api/workflow/batch-framing/stop")
async def api_stop_batch_framing():
    """Dừng tiến trình chèn khung hàng loạt ngay lập tức."""
    with batch_framing_lock:
        active_thread = batch_framing_thread is not None and batch_framing_thread.is_alive()
        if batch_framing_state.get("status") in ("starting", "running", "stopping") or active_thread:
            batch_framing_stop_flag.set()
            if batch_framing_state.get("status") in ("starting", "running"):
                batch_framing_state["status"] = "stopping"
                batch_framing_state["message"] = "Đang dừng lại..."
    return {"status": "ok", "message": "Đã gửi yêu cầu dừng"}

# =========================================================================
# FEATURE: THUMBNAIL MANAGEMENT (CAPTURE, UPLOAD, VIEW, DOWNLOAD)
# =========================================================================

THUMBNAILS_DIR = WORKSPACE / "thumbnails"
THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)

def _find_video_for_stem(stem: str, video_version: Optional[str] = None) -> Optional[Path]:
    """Chọn đúng nguồn preview khi có phiên bản; giữ thứ tự cũ cho client legacy."""
    stem = safe_stem(stem)
    clean_stem = artifact_stem(stem)
    job_dir = resolve_job_dir(stem)
    if video_version is not None:
        video_version = safe_version(video_version)
        if video_version == "raw":
            return _find_raw_video_for_stem(stem, job_dir=job_dir, include_step1=True)
        cand_final = job_dir / f"final_{stem}.mp4"
        has_tl_manifest = (job_dir / "studio_timeline_render.json").is_file()
        if cand_final.is_file() and _valid_video_file(cand_final, require_audio=not has_tl_manifest):
            return cand_final
        return _find_delivered_dubbed_video(stem)
    cand_banve = _find_delivered_dubbed_video(stem, defer=True)
    raw_cand = _find_raw_video_for_stem(stem, job_dir=job_dir, include_step1=True)

    for cand in (cand_banve, raw_cand):
        if cand and cand.is_file() and cand.stat().st_size > 1000:
            return cand
            
    for d in (DOWNLOADS_DIR, INPUT_DIR, *_delivered_output_dirs()):
        if d.is_dir():
            for f in d.glob("*"):
                if f.is_file() and f.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm") and (f.stem == stem or clean_stem in f.stem):
                    return f
    return None

def _ensure_thumbnail_file(stem: str) -> Path:
    """Trả về file thumbnail, tự trích xuất frame tại 1.0s nếu chưa có."""
    stem = safe_stem(stem)
    clean_stem = artifact_stem(stem)
    thumb_file = THUMBNAILS_DIR / f"{clean_stem}.jpg"

    if thumb_file.is_file() and thumb_file.stat().st_size > 0:
        return thumb_file

    job_dir = resolve_job_dir(stem)
    if job_dir.is_dir() and (job_dir / "thumbnail.jpg").is_file():
        try:
            shutil.copy2(job_dir / "thumbnail.jpg", thumb_file)
            return thumb_file
        except Exception as _phase6_exc:
            logger.debug('Suppressed error in workflow_api._ensure_thumbnail_file (shutil.copy2): %s', type(_phase6_exc).__name__, exc_info=False)

    video_source = _find_video_for_stem(stem)
    if video_source:
        try:
            cmd = [
                "ffmpeg", "-y",
                "-ss", "1.0",
                "-i", str(video_source),
                "-vframes", "1",
                "-q:v", "2",
                str(thumb_file)
            ]
            res = subprocess.run(cmd, capture_output=True, timeout=12)
            if res.returncode == 0 and thumb_file.is_file() and thumb_file.stat().st_size > 500:
                return thumb_file
        except Exception as e:
            logger.warning(f"Lỗi tự động trích xuất thumbnail cho {stem}: {e}")

    raise HTTPException(status_code=404, detail="Thumbnail not found")


@router.get("/api/workflow/thumbnail/{stem}")
async def api_get_video_thumbnail(stem: str):
    """Lấy ảnh thumbnail của video theo stem. Nếu chưa có, tự động trích xuất frame tại 1.0s."""
    thumb_file = await asyncio.to_thread(_ensure_thumbnail_file, stem)
    return FileResponse(thumb_file, media_type="image/jpeg")


def _thumbnail_timestamp(value: Any) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError("boolean timestamp")
        timestamp_s = float(value)
    except (ValueError, TypeError, OverflowError):
        raise HTTPException(status_code=400, detail="Thời điểm chụp phải là số hữu hạn")
    if not math.isfinite(timestamp_s):
        raise HTTPException(status_code=400, detail="Thời điểm chụp phải là số hữu hạn")
    return max(0.0, timestamp_s)


def _clamp_thumbnail_timestamp(video_source: Path, timestamp_s: float) -> float:
    """Không seek ra ngoài frame cuối, kể cả khi player đang ở đúng cuối video."""
    try:
        result = subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=duration,avg_frame_rate:format=duration",
            "-of", "json", str(video_source),
        ], capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            metadata = json.loads(result.stdout)
            stream = next(iter(metadata.get("streams", [])), {})
            duration = None
            for value in (stream.get("duration"), metadata.get("format", {}).get("duration")):
                try:
                    candidate = _thumbnail_timestamp(value)
                    if candidate > 0:
                        duration = candidate
                        break
                except HTTPException:
                    continue
            frame_s = 0.04
            try:
                numerator, _, denominator = str(stream.get("avg_frame_rate", "25/1")).partition("/")
                rate = float(numerator) / float(denominator or 1)
                if math.isfinite(rate) and rate > 0:
                    frame_s = 1.0 / rate
            except (ValueError, TypeError, ZeroDivisionError, OverflowError):
                pass
            if duration is not None:
                return min(timestamp_s, max(0.0, duration - frame_s))
    except (ValueError, TypeError, ZeroDivisionError, OSError, subprocess.SubprocessError, HTTPException):
        logger.debug("Không đọc được thời lượng thumbnail cho %s", video_source, exc_info=False)
    return timestamp_s


def _capture_thumbnail_sync(stem: str, timestamp_s: float, video_version: Optional[str] = None) -> Dict[str, Any]:
    stem = safe_stem(stem)
    timestamp_s = _thumbnail_timestamp(timestamp_s)
    if video_version is not None:
        video_version = safe_version(video_version)
    clean_stem = artifact_stem(stem)
    thumb_file = THUMBNAILS_DIR / f"{clean_stem}.jpg"

    video_source = _find_video_for_stem(stem, video_version)
    if not video_source:
        raise HTTPException(status_code=404, detail="Không tìm thấy tệp video để chụp thumbnail")
    timestamp_s = _clamp_thumbnail_timestamp(video_source, timestamp_s)
    staged_thumb = THUMBNAILS_DIR / f".capture_{clean_stem}_{time.time_ns()}.jpg"

    try:
        cmd = [
            "ffmpeg", "-y",
            "-ss", f"{timestamp_s:.6f}",
            "-i", str(video_source),
            "-vframes", "1",
            "-q:v", "2",
            str(staged_thumb)
        ]
        res = subprocess.run(cmd, capture_output=True, timeout=12)
        if res.returncode == 0 and staged_thumb.is_file() and staged_thumb.stat().st_size > 0:
            atomic_replace_file(staged_thumb, thumb_file)
            job_dir = resolve_job_dir(stem)
            if job_dir.is_dir():
                try:
                    shutil.copy2(thumb_file, job_dir / "thumbnail.jpg")
                except Exception as _phase6_exc:
                    logger.debug('Suppressed error in workflow_api._capture_thumbnail_sync (shutil.copy2): %s', type(_phase6_exc).__name__, exc_info=False)
            return {
                "status": "ok",
                "success": True,
                "message": f"Đã chụp khung hình tại {timestamp_s:.2f}s làm Thumbnail thành công!",
                "thumbnail_url": f"/api/workflow/thumbnail/{quote(clean_stem, safe='')}?t={time.time_ns()}",
                "timestamp_s": timestamp_s,
                "video_version": video_version,
            }
        raise RuntimeError(f"FFmpeg capture thất bại: {res.stderr.decode('utf-8', 'ignore')}")
    except Exception as e:
        logger.error(f"Lỗi chụp thumbnail cho {stem}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        staged_thumb.unlink(missing_ok=True)


_THUMBNAIL_UPLOAD_MAX_BYTES = 15 * 1024 * 1024
_THUMBNAIL_UPLOAD_CHUNK_BYTES = 256 * 1024
_THUMBNAIL_UPLOAD_MAX_PIXELS = 40_000_000


def _validate_and_normalize_thumbnail_bytes(raw_bytes: bytes) -> bytes:
    """Xác thực magic bytes + giải mã Pillow để chặn tệp giả mạo và chuẩn hóa về JPEG hợp lệ."""
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Tệp ảnh không hợp lệ hoặc rỗng")
    valid_magic = (
        raw_bytes.startswith(b"\xff\xd8\xff")
        or raw_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        or (len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP")
        or raw_bytes.startswith(b"BM")
    )
    if not valid_magic:
        raise HTTPException(status_code=400, detail="Tệp tải lên không phải ảnh hợp lệ (chỉ hỗ trợ JPG, PNG, WEBP, BMP)")

    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(raw_bytes)) as probe_img:
            if (probe_img.format or "").upper() not in {"JPEG", "PNG", "WEBP", "BMP"}:
                raise HTTPException(status_code=400, detail="Định dạng ảnh không được hỗ trợ")
            pw, ph = probe_img.size
            if pw <= 0 or ph <= 0 or pw > 16384 or ph > 16384 or (pw * ph) > _THUMBNAIL_UPLOAD_MAX_PIXELS:
                raise HTTPException(status_code=400, detail="Kích thước ảnh thumbnail vượt quá giới hạn cho phép")
            probe_img.verify()
        with Image.open(io.BytesIO(raw_bytes)) as img:
            w, h = img.size
            if w <= 0 or h <= 0 or w > 16384 or h > 16384 or (w * h) > _THUMBNAIL_UPLOAD_MAX_PIXELS:
                raise HTTPException(status_code=400, detail="Kích thước ảnh thumbnail không hợp lệ")
            normalized = ImageOps.exif_transpose(img)
            if normalized.mode in ("RGBA", "LA") or (normalized.mode == "P" and "transparency" in normalized.info):
                rgba = normalized.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (0, 0, 0))
                bg.paste(rgba, mask=rgba.getchannel("A"))
                rgb_img = bg
            else:
                rgb_img = normalized.convert("RGB")
            out = io.BytesIO()
            rgb_img.save(out, format="JPEG", quality=92)
            return out.getvalue()
    except HTTPException:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError, EOFError) as exc:
        raise HTTPException(status_code=400, detail="Tệp ảnh bị lỗi hoặc không thể đọc") from exc


@router.post("/api/workflow/thumbnail/capture")
async def api_capture_thumbnail(payload: Dict[str, Any] = Body(...)):
    """Chụp khung hình tại giây chỉ định của video làm Thumbnail."""
    stem = safe_stem(payload.get("stem", ""))
    timestamp_s = _thumbnail_timestamp(payload.get("timestamp_s", 1.0))
    video_version = safe_version(payload["video_version"]) if "video_version" in payload else None
    _assert_stem_not_in_active_pipeline(stem)
    return await asyncio.to_thread(_capture_thumbnail_sync, stem, timestamp_s, video_version)


@router.post("/api/workflow/thumbnail/upload")
async def api_upload_thumbnail(stem: str = Form(...), file: UploadFile = File(...)):
    """Tải tệp ảnh từ máy tính lên để làm Thumbnail cho video."""
    try:
        stem = safe_stem(stem)
        _assert_stem_not_in_active_pipeline(stem)
        clean_stem = artifact_stem(stem)

        buf = bytearray()
        while True:
            chunk = await file.read(_THUMBNAIL_UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > _THUMBNAIL_UPLOAD_MAX_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Tệp ảnh thumbnail vượt quá giới hạn 15 MB",
                )
        raw_bytes = bytes(buf)
    finally:
        await file.close()

    jpeg_bytes = await asyncio.to_thread(_validate_and_normalize_thumbnail_bytes, raw_bytes)

    def _save_thumbnail_bytes() -> None:
        THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)
        thumb_file = THUMBNAILS_DIR / f"{clean_stem}.jpg"
        staged = THUMBNAILS_DIR / f".upload_{clean_stem}_{time.time_ns()}.jpg"
        try:
            staged.write_bytes(jpeg_bytes)
            atomic_replace_file(staged, thumb_file)
        finally:
            staged.unlink(missing_ok=True)

        job_dir = resolve_job_dir(stem)
        if job_dir.is_dir():
            job_staged = job_dir / f".thumbnail_{time.time_ns()}.jpg"
            try:
                job_staged.write_bytes(jpeg_bytes)
                atomic_replace_file(job_staged, job_dir / "thumbnail.jpg")
            except Exception as _phase6_exc:
                logger.debug(
                    'Suppressed error in workflow_api.api_upload_thumbnail (optional operation): %s',
                    type(_phase6_exc).__name__, exc_info=False,
                )
            finally:
                job_staged.unlink(missing_ok=True)

    await asyncio.to_thread(_save_thumbnail_bytes)

    return {
        "status": "ok",
        "success": True,
        "message": "Đã tải lên Thumbnail cho video thành công!",
        "thumbnail_url": f"/api/workflow/thumbnail/{quote(clean_stem, safe='')}?t={time.time_ns()}"
    }


@router.get("/api/workflow/thumbnail/download/{stem}")
async def api_download_thumbnail(stem: str):
    """Tải tệp thumbnail về máy tính."""
    stem = safe_stem(stem)
    clean_stem = artifact_stem(stem)
    thumb_file = THUMBNAILS_DIR / f"{clean_stem}.jpg"
    if thumb_file.is_file():
        return FileResponse(thumb_file, filename=f"thumbnail_{clean_stem}.jpg", media_type="image/jpeg")
    raise HTTPException(status_code=404, detail="Chưa có thumbnail cho video này")


def _prepend_thumbnail_file(video_path: Path, thumb_path: Path, duration_s: float = 0.8,
                            job_ctl: Optional[Dict[str, Any]] = None) -> bool:
    """Ghép ảnh thumbnail vào đầu video_path bằng FFmpeg NVENC (fallback CPU)."""
    if not video_path.is_file() or not thumb_path.is_file():
        return False
    duration_s = max(0.2, min(5.0, float(duration_s)))
    cmd_probe = [
        "ffprobe", "-v", "error",
        "-show_entries", "stream=codec_type,width,height,r_frame_rate,sample_rate,channel_layout,channels",
        "-of", "json", str(video_path)
    ]
    p_res = subprocess.run(cmd_probe, capture_output=True, text=True, encoding="utf-8", errors="replace")
    streams = []
    try:
        streams = json.loads(p_res.stdout).get("streams", [])
    except Exception as _phase6_exc:
        logger.debug('Suppressed error in workflow_api._prepend_thumbnail_file (optional operation): %s', type(_phase6_exc).__name__, exc_info=False)

    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    tw = v_stream.get("width") or 1080
    th = v_stream.get("height") or 1920
    fps = v_stream.get("r_frame_rate") or "30/1"
    sr = (a_stream.get("sample_rate") if a_stream else None) or "44100"

    temp_out = video_path.parent / f"_prep_{video_path.name}"

    # Chỉ scale và crop ảnh thumbnail [0:v] về đúng kích thước tw x th và fps của video chính [1:v]
    # Giữ nguyên video chính [1:v] với setsar=1,fps={fps} để tránh tốn tài nguyên scale/crop toàn bộ video
    filter_complex = (
        f"[0:v]scale={tw}:{th}:force_original_aspect_ratio=increase,crop={tw}:{th},setsar=1,fps={fps}[thumb_v];"
        f"[1:v]setsar=1,fps={fps}[main_v];"
        f"[thumb_v][main_v]concat=n=2:v=1:a=0[outv]"
    )

    audio_maps = []
    if a_stream:
        ch_layout = a_stream.get("channel_layout") or ("stereo" if a_stream.get("channels") == 2 else "mono")
        filter_complex += (
            f";aevalsrc=0:d={duration_s}:s={sr}[silent_raw];"
            f"[silent_raw]aformat=sample_rates={sr}:channel_layouts={ch_layout}[silent_a];"
            f"[1:a]aformat=sample_rates={sr}:channel_layouts={ch_layout}[main_a];"
            f"[silent_a][main_a]concat=n=2:v=0:a=1[outa]"
        )
        audio_maps = ["-map", "[outa]", "-c:a", "aac", "-b:a", "192k"]

    if job_ctl and job_ctl.get("cancelled"):
        return False

    def build_thumbnail_command(encoder_args):
        return [
            "ffmpeg", "-y",
            "-loop", "1", "-t", str(duration_s), "-i", str(thumb_path),
            "-i", str(video_path),
            "-filter_complex", filter_complex,
            "-map", "[outv]",
        ] + audio_maps + [
            "-c:v",
        ] + encoder_args + [
            "-shortest", "-movflags", "+faststart",
            str(temp_out)
        ]

    success, _ = run_with_encoder_fallback(
        build_thumbnail_command,
        ["h264_nvenc", "-preset", "p4", "-b:v", "4000k"],
        ["libx264", "-preset", "veryfast", "-crf", "22"],
        run=lambda command: _run_ffmpeg_ctl(command, job_ctl, timeout=300),
        ok=lambda result: (
            result.returncode == 0
            and temp_out.is_file()
            and temp_out.stat().st_size > 1000
        ),
        should_stop=lambda: bool(job_ctl and job_ctl.get("cancelled")),
    )

    if success:
        try:
            atomic_replace_file(temp_out, video_path)
            return True
        except Exception as e:
            logger.warning(f"Atomic replace thumbnail video thất bại, thử copy đè: {e}")
        try:
            shutil.copy2(temp_out, video_path)
            temp_out.unlink(missing_ok=True)
            return True
        except Exception as e:
            logger.error(f"Error publishing thumbnail-prepended video: {e}")
            return False
    else:
        if temp_out.is_file():
            temp_out.unlink(missing_ok=True)
        return False


def _prepend_thumbnail_sync(stem: str, duration_s: float) -> Dict[str, Any]:
    stem = safe_stem(stem)
    _assert_stem_not_in_active_pipeline(stem)
    clean_stem = artifact_stem(stem)
    duration_s = max(0.2, min(5.0, duration_s))

    # 1. Tìm thumbnail
    thumb_file = THUMBNAILS_DIR / f"{clean_stem}.jpg"
    job_dir = resolve_job_dir(stem)
    if not thumb_file.is_file() and job_dir.is_dir() and (job_dir / "thumbnail.jpg").is_file():
        thumb_file = job_dir / "thumbnail.jpg"

    # 2. Tìm video nguồn (hỗ trợ cả SubExtract pointer & step1) và video thành phẩm
    source_video = _find_raw_video_for_stem(stem, job_dir=job_dir, include_step1=True)

    final_video = None
    if job_dir.is_dir():
        for item in job_dir.iterdir():
            if item.name == f"final_{stem}.mp4" and _valid_final_video(item):
                final_video = item
                break
    if not final_video:
        final_video = _find_delivered_dubbed_video(stem)

    target_video = final_video if final_video else source_video
    if not target_video or not target_video.is_file():
        raise HTTPException(status_code=404, detail="Không tìm thấy tệp video để ghép thumbnail")

    # Nếu chưa có thumbnail, tự động trích xuất frame an toàn (clamped & atomic staging)
    if not thumb_file.is_file():
        THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)
        extract_ts = _clamp_thumbnail_timestamp(target_video, 1.0)
        staged_thumb = THUMBNAILS_DIR / f".extract_{clean_stem}_{time.time_ns()}.jpg"
        try:
            cmd_extract = [
                "ffmpeg", "-y",
                "-ss", f"{extract_ts:.6f}",
                "-i", str(target_video),
                "-vframes", "1",
                "-q:v", "2",
                str(staged_thumb)
            ]
            ext_res = subprocess.run(cmd_extract, capture_output=True, timeout=10)
            if ext_res.returncode == 0 and staged_thumb.is_file() and staged_thumb.stat().st_size > 0:
                atomic_replace_file(staged_thumb, thumb_file)
        finally:
            staged_thumb.unlink(missing_ok=True)

    if not thumb_file.is_file() or thumb_file.stat().st_size <= 0:
        raise HTTPException(status_code=400, detail="Không thể tạo hoặc tìm thấy ảnh thumbnail")

    owner = f"prepend_{uuid.uuid4().hex[:8]}"
    _reserve_timeline_render_stem(stem, owner)
    try:
        from v1_gpu_gatekeeper import gpu_gatekeeper

        with _TIMELINE_RENDER_SEM:
            with gpu_gatekeeper("video_rendering"):
                _assert_stem_not_in_active_pipeline(stem)
                job_dir.mkdir(parents=True, exist_ok=True)
                dest_final = job_dir / f"final_{stem}.mp4"

                # Nếu target_video khác dest_final (ví dụ đang dùng source_video hoặc bản delivered),
                # làm việc trên bản tạm rồi chỉ phát hành atomically sang dest_final khi ghép thành công.
                if str(target_video.resolve()) != str(dest_final.resolve()):
                    staged_work = job_dir / f".prep_work_{clean_stem}_{time.time_ns()}.mp4"
                    try:
                        shutil.copy2(target_video, staged_work)
                        ok = _prepend_thumbnail_file(staged_work, thumb_file, duration_s)
                        if ok:
                            atomic_replace_file(staged_work, dest_final)
                    finally:
                        staged_work.unlink(missing_ok=True)
                else:
                    ok = _prepend_thumbnail_file(dest_final, thumb_file, duration_s)
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail=f"GPU đang bận, chưa thể ghép thumbnail: {exc}") from exc
    finally:
        _release_timeline_render_stem(stem, owner)

    if not ok:
        raise HTTPException(status_code=500, detail="Không thể ghép thumbnail vào đầu video bằng FFmpeg")

    stream_url = stream_file_url(dest_final, cache_bust=True)
    return {
        "status": "ok",
        "success": True,
        "message": f"Đã ghép Thumbnail ({duration_s:.1f}s) vào đầu video thành công!",
        "video_url": stream_url,
        "final_video_url": stream_url,
        "has_final": True
    }


@router.post("/api/workflow/thumbnail/prepend")
async def api_prepend_thumbnail_to_video(payload: Dict[str, Any] = Body(...)):
    """Ghép ảnh Thumbnail (đã chèn chữ) vào đầu video trong khoảng thời lượng duration_s (mặc định 0.8s)."""
    stem = safe_stem(payload.get("stem", ""))
    _assert_stem_not_in_active_pipeline(stem)
    raw_dur = payload.get("duration_s", 0.8)
    if isinstance(raw_dur, bool):
        raise HTTPException(status_code=400, detail="Thời lượng thumbnail không hợp lệ")
    try:
        duration_s = float(raw_dur)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=400, detail="Thời lượng thumbnail không hợp lệ") from exc
    if not math.isfinite(duration_s):
        raise HTTPException(status_code=400, detail="Thời lượng thumbnail phải là số hữu hạn")
    return await asyncio.to_thread(_prepend_thumbnail_sync, stem, duration_s)


# =========================================================================
# FEATURE: CAPCUT-STYLE TIMELINE CUT, CLONE & CONCATENATION
# =========================================================================

# Giới hạn hiệu ứng clip P2
_TIMELINE_SPEED_MIN = 0.25
_TIMELINE_SPEED_MAX = 4.0
_TIMELINE_REVERSE_MAX_SRC_SEC = 60.0  # reverse buffer toàn bộ frame trong RAM


def _timeline_clip_effects(c: Dict[str, Any]) -> Dict[str, Any]:
    """Đọc & kẹp giới hạn thuộc tính clip kiểu CapCut (speed/volume/fade/crop/...)."""

    def _num(key: str, default: float, lo: float, hi: float) -> float:
        raw = c.get(key, default)
        if raw is None or raw == "":
            raw = default
        try:
            v = float(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Thuộc tính clip {key} không hợp lệ") from exc
        if not math.isfinite(v):
            raise ValueError(f"Thuộc tính clip {key} phải là số hữu hạn")
        return max(lo, min(hi, v))

    speed = _num("speed", 1.0, _TIMELINE_SPEED_MIN, _TIMELINE_SPEED_MAX)
    crop = None
    crop_raw = c.get("crop") if isinstance(c.get("crop"), dict) else None
    if crop_raw:
        try:
            cx, cy = float(crop_raw.get("x", 0.0)), float(crop_raw.get("y", 0.0))
            cw, ch = float(crop_raw.get("w", 1.0)), float(crop_raw.get("h", 1.0))
            if not all(math.isfinite(v) for v in (cx, cy, cw, ch)):
                raise ValueError("Crop clip phải chứa số hữu hạn")
            cx = min(0.95, max(0.0, cx))
            cy = min(0.95, max(0.0, cy))
            cw = min(1.0, max(0.05, cw))
            ch = min(1.0, max(0.05, ch))
            cw = min(cw, 1.0 - cx)
            ch = min(ch, 1.0 - cy)
            crop = {"x": cx, "y": cy, "w": cw, "h": ch}
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Crop clip không hợp lệ") from exc
    rot = int(_num("rotate", 0, 0, 359))
    rot = rot - (rot % 90)

    # P4: filter màu/hiệu ứng per-clip (eq/colorbalance/boxblur/vignette)
    fx = None
    fx_raw = c.get("fx") if isinstance(c.get("fx"), dict) else None
    if fx_raw:
        try:
            fx_values = {
                "brightness": float(fx_raw.get("brightness", 0.0) or 0.0),
                "contrast": float(fx_raw.get("contrast", 1.0) or 1.0),
                "saturation": float(fx_raw.get("saturation", 1.0) or 1.0),
                "temperature": float(fx_raw.get("temperature", 0.0) or 0.0),
                "blur": float(fx_raw.get("blur", 0.0) or 0.0),
            }
            if not all(math.isfinite(v) for v in fx_values.values()):
                raise ValueError("Hiệu ứng clip phải chứa số hữu hạn")
            fx = {
                "brightness": max(-1.0, min(1.0, fx_values["brightness"])),
                "contrast": max(0.0, min(3.0, fx_values["contrast"])),
                "saturation": max(0.0, min(3.0, fx_values["saturation"])),
                "temperature": max(-1.0, min(1.0, fx_values["temperature"])),
                "blur": max(0.0, min(20.0, fx_values["blur"])),
                "vignette": bool(fx_raw.get("vignette")),
            }
            neutral = (abs(fx["brightness"]) < 1e-3 and abs(fx["contrast"] - 1.0) < 1e-3
                       and abs(fx["saturation"] - 1.0) < 1e-3 and abs(fx["temperature"]) < 1e-3
                       and fx["blur"] < 0.5 and not fx["vignette"])
            if neutral:
                fx = None
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Hiệu ứng clip không hợp lệ") from exc

    audio_filters = _normalize_audio_filters(c.get("audio_filters") or c.get("audio_enhance"))

    return {
        "speed": speed,
        "volume": _num("volume", 1.0, 0.0, 2.0),
        "muted": bool(c.get("muted")),
        "keep_pitch": bool(c.get("keepPitch", True)),
        "fade_in": _num("fadeIn", 0.0, 0.0, 10.0),
        "fade_out": _num("fadeOut", 0.0, 0.0, 10.0),
        "crop": crop,
        "rotate": rot if rot in (90, 180, 270) else 0,
        "flip_h": bool(c.get("flipH")),
        "flip_v": bool(c.get("flipV")),
        "reverse": bool(c.get("reverse")),
        "freeze": _num("freeze", 0.0, 0.0, 10.0),
        "detach_audio": bool(c.get("detachAudio")),
        "fx": fx,
        "audio_filters": audio_filters,
    }


def _build_timeline_filter_graph(
    clips: List[Dict[str, Any]],
    has_audio: bool,
    src_w: int = 0,
    src_h: int = 0,
    audio_src_idx: int = 0,
    skip_video: bool = False,
    tag_prefix: str = "",
    audio_sample_rate: int = 44100,
    pad_audio: bool = False,
) -> Dict[str, Any]:
    """
    Sinh filter_complex hoàn chỉnh cho timeline CapCut (P2) — HÀM THUẦN để unit test.

    Mỗi clip có thể mang: speed (0.25–4x, setpts + atempo giữ pitch), volume/mute,
    fadeIn/fadeOut (video+audio), crop {x,y,w,h} chuẩn hóa (luôn format=yuv420p TRƯỚC
    crop theo bug NVDEC nv12), rotate 90/180/270, flipH/flipV, reverse (giới hạn 60s
    nguồn vì buffer cả đoạn trong RAM), freeze-frame đầu đoạn (tpad + im lặng audio
    tương ứng), detachAudio (audio giữ tốc độ gốc → chuyển sang mode amix+adelay),
    fx (P4: eq/colorbalance/boxblur/vignette per-clip) và trans (P4: chuyển cảnh sang
    đoạn kế — chuỗi xfade/acrossfade thay concat, seg_starts rút ngắn theo duration).

    Trả về: {"filter_lines", "mode": "concat"|"mix", "total_dur", "seg_starts",
              "seg_durs", "effects"} — filter_lines kết thúc bằng [outv] (và [outa] nếu có âm thanh).
    """
    effects = [_timeline_clip_effects(c) for c in clips]
    if not effects:
        return {"filter_lines": [], "mode": "concat", "total_dur": 0.0, "seg_starts": [], "seg_durs": [], "effects": []}

    filter_lines: List[str] = []
    v_parts: List[str] = []
    a_parts: List[str] = []
    seg_starts: List[float] = []
    seg_durs: List[float] = []
    outv_tag = f"[{tag_prefix}outv]"
    outa_tag = f"[{tag_prefix}outa]"

    tl_cursor = 0.0
    for idx, (c, eff) in enumerate(zip(clips, effects)):
        st = c["start"]
        en = c["end"]
        src_dur = max(0.05, en - st)
        speed = eff["speed"]
        freeze = eff["freeze"]
        tl_dur = src_dur / speed + freeze
        tl_start = tl_cursor
        tl_cursor += tl_dur
        seg_starts.append(tl_start)
        seg_durs.append(tl_dur)

        # ---- VIDEO ----
        if not skip_video:
            v_tag = f"{tag_prefix}v{idx}"
            vchain = [f"trim=start={st:.3f}:end={en:.3f}"]
            if abs(speed - 1.0) > 1e-6:
                vchain.append(f"setpts=(PTS-STARTPTS)/{speed:.5f}")
            else:
                vchain.append("setpts=PTS-STARTPTS")
            # Ràng buộc repo: format=yuv420p PHẢI đứng trước crop/transpose (bug NVDEC nv12 xanh nửa phải)
            vchain.append("format=yuv420p")
            # P4: filter màu/hiệu ứng per-clip (đặt ngay sau format, trước crop/rotate)
            if eff["fx"]:
                fx = eff["fx"]
                if abs(fx["brightness"]) > 1e-3 or abs(fx["contrast"] - 1.0) > 1e-3 or abs(fx["saturation"] - 1.0) > 1e-3:
                    vchain.append(
                        f"eq=brightness={fx['brightness']:.3f}:contrast={fx['contrast']:.3f}:saturation={fx['saturation']:.3f}"
                    )
                if abs(fx["temperature"]) > 1e-3:
                    t_amt = fx["temperature"] * 0.3
                    vchain.append(f"colorbalance=rs={t_amt:.3f}:bs={-t_amt:.3f}")
                if fx["blur"] > 0:
                    vchain.append(f"boxblur={min(20, max(1, int(round(fx['blur']))))}")
                if fx["vignette"]:
                    vchain.append("vignette=PI/5")
            if eff["crop"]:
                cr = eff["crop"]
                vchain.append(
                    "crop=w='trunc(iw*%.5f/2)*2':h='trunc(ih*%.5f/2)*2':"
                    "x='trunc(iw*%.5f/2)*2':y='trunc(ih*%.5f/2)*2'"
                    % (cr["w"], cr["h"], cr["x"], cr["y"])
                )
            if eff["rotate"] == 90:
                vchain.append("transpose=1")
            elif eff["rotate"] == 180:
                vchain.append("transpose=1,transpose=1")
            elif eff["rotate"] == 270:
                vchain.append("transpose=2")
            if eff["flip_h"]:
                vchain.append("hflip")
            if eff["flip_v"]:
                vchain.append("vflip")
            allow_reverse = eff["reverse"] and src_dur <= _TIMELINE_REVERSE_MAX_SRC_SEC
            if eff["reverse"] and not allow_reverse:
                logger.warning(
                    f"Timeline clip #{idx}: reverse bị bỏ qua vì đoạn dài {src_dur:.1f}s "
                    f">(giới hạn {_TIMELINE_REVERSE_MAX_SRC_SEC:.0f}s)"
                )
            if allow_reverse:
                vchain.append("reverse")
            if freeze > 0:
                vchain.append(f"tpad=start_duration={freeze:.3f}:start_mode=clone")
            if eff["fade_in"] > 0:
                vchain.append(f"fade=t=in:st=0:d={eff['fade_in']:.3f}")
            if eff["fade_out"] > 0:
                vchain.append(f"fade=t=out:st={max(0.0, tl_dur - eff['fade_out']):.3f}:d={eff['fade_out']:.3f}")
            # Sau crop/rotate kích thước thay đổi → ép về đúng kích thước nguồn để concat không lệch
            needs_refit = bool(eff["crop"]) or eff["rotate"] in (90, 270)
            if needs_refit and src_w > 0 and src_h > 0:
                vchain.append(f"scale={src_w}:{src_h}:force_original_aspect_ratio=decrease")
                vchain.append(f"pad={src_w}:{src_h}:(ow-iw)/2:(oh-ih)/2:color=black")
            filter_lines.append("[0:v]" + ",".join(vchain) + f"[{v_tag}]")
            v_parts.append(f"[{v_tag}]")

        # ---- AUDIO ----
        if has_audio:
            a_tag = f"{tag_prefix}a{idx}"
            raw_sr = int(audio_sample_rate or 44100)
            sr = 48000 if raw_sr > 96000 else max(8000, raw_sr)
            c_vocal_mode = str(c.get("vocal_mode") or "").strip().lower()
            is_muted = bool(eff["muted"]) or c_vocal_mode == "mute"
            achain = (["apad"] if pad_audio else []) + [f"atrim=start={st:.3f}:end={en:.3f}"]
            if eff["muted"]:
                # Giữ volume=0 ngay sau atrim, đồng thời VẪN áp dụng asetpts + speed để A/V khớp tuyệt đối.
                achain.append("volume=0")
            if not eff["detach_audio"] and abs(speed - 1.0) > 1e-6:
                if eff["keep_pitch"]:
                    achain.append("asetpts=PTS-STARTPTS")
                    achain.extend(_atempo_chain(speed))
                else:
                    # Chuẩn hóa về [44100..48000] trước asetrate để 0.25x..4x luôn giữ đúng độ dài và cao độ,
                    # kể cả với nguồn 8kHz (không bị kẹp 4000Hz) hoặc 192kHz (vượt trần AAC).
                    work_sr = max(44100, min(48000, sr))
                    target_sr = max(4000, int(round(work_sr * speed)))
                    achain.append(f"aresample={work_sr}")
                    achain.append(f"asetrate={target_sr}")
                    achain.append(f"aresample={work_sr}")
                    achain.append("asetpts=PTS-STARTPTS")
            else:
                achain.append("asetpts=PTS-STARTPTS")
            if not is_muted:
                if abs(eff["volume"] - 1.0) > 1e-6:
                    achain.append(f"volume={eff['volume']:.5f}")
                clip_af = _build_audio_filter_chain(eff.get("audio_filters"), sample_rate=sr)
                if clip_af:
                    achain.extend(clip_af)
                if allow_reverse if not skip_video else (eff["reverse"] and src_dur <= _TIMELINE_REVERSE_MAX_SRC_SEC):
                    achain.append("areverse")
            if freeze > 0:
                # The silent hold remains at the head even when playback is reversed.
                achain.append(f"adelay={int(round(freeze * 1000))}:all=1")
            a_dur = src_dur if eff["detach_audio"] else tl_dur
            if not is_muted:
                if eff["fade_in"] > 0:
                    achain.append(f"afade=t=in:st=0:d={eff['fade_in']:.3f}")
                if eff["fade_out"] > 0:
                    achain.append(f"afade=t=out:st={max(0.0, a_dur - eff['fade_out']):.3f}:d={eff['fade_out']:.3f}")
            if c_vocal_mode == "mute" and not eff["muted"]:
                achain.append("volume=0")
            a_in_tag = f"[{audio_src_idx}:a]"
            filter_lines.append(a_in_tag + ",".join(achain) + f"[{a_tag}]")
            a_parts.append(f"[{a_tag}]")

    n = len(clips)

    # P4: đọc transition giữa các cặp clip liền kề (client đã dồn `at` của đoạn sau khi đặt)
    trans_list: List[tuple] = []  # (idx, type, dur)
    for i in range(n - 1):
        traw = clips[i].get("trans") if isinstance(clips[i].get("trans"), dict) else None
        if not traw:
            continue
        ttype = str(traw.get("type") or "").strip().lower()
        if not ttype or ttype not in XFADE_TRANSITIONS:
            continue
        raw_tdur = traw.get("dur", 0.5)
        try:
            tdur = float(0.5 if raw_tdur is None or raw_tdur == "" else raw_tdur)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Thời lượng chuyển cảnh không hợp lệ") from exc
        if not math.isfinite(tdur):
            raise ValueError("Thời lượng chuyển cảnh phải là số hữu hạn")
        tdur = max(0.0, min(1.0, tdur))
        tdur = min(tdur, 0.9 * min(seg_durs[i], seg_durs[i + 1]))
        if tdur < 0.05:
            continue
        trans_list.append((i, ttype, tdur))

    # transition rút ngắn output: vị trí output của các đoạn sau dời về trái tương ứng
    for (_i, _t, tdur) in trans_list:
        for j in range(_i + 1, n):
            seg_starts[j] -= tdur
    total_dur = sum(seg_durs) - sum(td for (_i, _t, td) in trans_list)
    any_detach = has_audio and any(e["detach_audio"] for e in effects)

    if not trans_list:
        if has_audio and not any_detach and not skip_video:
            # Mode proven: concat A/V đồng bộ từng cặp (không đổi hành vi cũ khi không có detach)
            concat_in = "".join(v + a for v, a in zip(v_parts, a_parts))
            filter_lines.append(f"{concat_in}concat=n={n}:v=1:a=1{outv_tag}{outa_tag}")
            mode = "concat"
        elif has_audio and not any_detach and skip_video:
            filter_lines.append("".join(a_parts) + f"concat=n={n}:v=0:a=1{outa_tag}")
            mode = "concat"
        elif has_audio:
            # Mode tách audio: video concat riêng; audio từng clip đặt đúng vị trí timeline rồi trộn
            if not skip_video:
                filter_lines.append("".join(v_parts) + f"concat=n={n}:v=1:a=0{outv_tag}")
            for i, (a_tag, tl_start) in enumerate(zip(a_parts, seg_starts)):
                filter_lines.append(f"{a_tag}adelay={int(round(tl_start * 1000))}:all=1[{tag_prefix}ad{i}]")
            filter_lines.append(
                "".join(f"[{tag_prefix}ad{i}]" for i in range(n)) + f"amix=inputs={n}:normalize=0:duration=longest[{tag_prefix}mixout]"
            )
            filter_lines.append(f"[{tag_prefix}mixout]apad=whole_dur={total_dur:.3f}{outa_tag}")
            mode = "mix"
        else:
            if not skip_video:
                filter_lines.append("".join(v_parts) + f"concat=n={n}:v=1:a=0{outv_tag}")
            mode = "concat"
    else:
        # P4: có transition — nối video bằng chuỗi xfade (cặp có trans) / concat (cặp thường);
        # offset của xfade = thời điểm bắt đầu chuyển cảnh trên output
        if not skip_video:
            acc_v = seg_durs[0]
            prev_tag = f"[{tag_prefix}v0]"
            for i in range(n - 1):
                tr = next((t for t in trans_list if t[0] == i), None)
                last_join = (i == n - 2)
                if tr:
                    _i, ttype, tdur = tr
                    offset = max(0.0, acc_v - tdur)
                    out_tag = outv_tag if last_join else f"[{tag_prefix}vx{i}]"
                    filter_lines.append(
                        f"{prev_tag}[{tag_prefix}v{i + 1}]xfade=transition={ttype}:duration={tdur:.3f}:offset={offset:.3f}{out_tag}"
                    )
                    acc_v = acc_v + seg_durs[i + 1] - tdur
                else:
                    out_tag = outv_tag if last_join else f"[{tag_prefix}vc{i}]"
                    filter_lines.append(f"{prev_tag}[{tag_prefix}v{i + 1}]concat=n=2:v=1:a=0{out_tag}")
                    acc_v = acc_v + seg_durs[i + 1]
                prev_tag = out_tag
        if has_audio and not any_detach:
            # audio đi song song: acrossfade tại cặp có trans, concat tại cặp thường
            prev_a = f"[{tag_prefix}a0]"
            for i in range(n - 1):
                tr = next((t for t in trans_list if t[0] == i), None)
                last_join = (i == n - 2)
                if tr:
                    out_tag = outa_tag if last_join else f"[{tag_prefix}ax{i}]"
                    filter_lines.append(f"{prev_a}[{tag_prefix}a{i + 1}]acrossfade=d={tr[2]:.3f}:c1=tri:c2=tri{out_tag}")
                else:
                    out_tag = outa_tag if last_join else f"[{tag_prefix}ac{i}]"
                    filter_lines.append(f"{prev_a}[{tag_prefix}a{i + 1}]concat=n=2:v=0:a=1{out_tag}")
                prev_a = out_tag
            mode = "concat"
        elif has_audio:
            # mode mix: audio amix theo seg_starts (đã tính transition), video xfade như trên
            for i, (a_tag, tl_start) in enumerate(zip(a_parts, seg_starts)):
                filter_lines.append(f"{a_tag}adelay={int(round(tl_start * 1000))}:all=1[{tag_prefix}ad{i}]")
            filter_lines.append(
                "".join(f"[{tag_prefix}ad{i}]" for i in range(n)) + f"amix=inputs={n}:normalize=0:duration=longest[{tag_prefix}mixout]"
            )
            filter_lines.append(f"[{tag_prefix}mixout]apad=whole_dur={total_dur:.3f}{outa_tag}")
            mode = "mix"
        else:
            mode = "concat"

    return {
        "filter_lines": filter_lines,
        "mode": mode,
        "total_dur": total_dur,
        "seg_starts": seg_starts,
        "seg_durs": seg_durs,
        "effects": effects,
        "v_parts": v_parts,
        "a_parts": a_parts,
    }


# =========================================================================
# P3: TEXT / OVERLAY CLIPS (chữ tự do + logo/sticker, burn ASS + overlay filter)
# =========================================================================


def _build_text_ass_clips(
    text_clips: List[Dict[str, Any]],
    play_res_x: int = 1080,
    play_res_y: int = 1920,
) -> str:
    """
    P3: sinh nội dung file ASS cho các clip chữ tự do — HÀM THUẦN để unit test.

    Mỗi clip: {at, dur (giây TRONG FILE XUẤT — đã map qua _timeline_to_output_t),
               text, pos {x,y} chuẩn hóa (tâm chữ), style {fontSize, color, outlineColor,
               outlineWidth, bgOpacity, bold}, animIn ('none'|'fade'|'slideUp'|'pop'),
               animOut ('none'|'fade')}
    Mỗi clip một Style riêng (để dùng BorderStyle=3 — khung nền — khi bgOpacity > 0).
    Vị trí dùng \\an5 + \\pos theo PlayRes thật nên khớp preview ≤ 1-2 px.
    """
    res_x = max(2, int(play_res_x or 1080))
    res_y = max(2, int(play_res_y or 1920))
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {res_x}",
        f"PlayResY: {res_y}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
    ]

    def _clip_style(i: int, c: Dict[str, Any]) -> str:
        style = c.get("style") or {}
        fs = max(12.0, float(style.get("fontSize", 64) or 64))
        color = _hex_to_ass_color(style.get("color", "#FFFFFF"))
        oc = _hex_to_ass_color(style.get("outlineColor", "#000000"))
        ow = max(0.0, float(style.get("outlineWidth", 3) or 3))
        bg_op = min(1.0, max(0.0, float(style.get("bgOpacity", 0) or 0)))
        bold = -1 if style.get("bold") else 0
        back_alpha = f"{int(round((1.0 - bg_op) * 255)):02X}"
        border_style = 3 if bg_op > 0.01 else 1
        return (
            f"Style: TC{i},Arial,{fs:.0f},{color},&H00FFFFFF,{oc},"
            f"&H{back_alpha}000000,{bold},0,0,0,100,100,0,0,{border_style},{ow:.1f},0,5,10,10,10,1"
        )

    body_styles: List[str] = []
    body_events: List[str] = []
    for i, c in enumerate(text_clips):
        if isinstance(c.get("titleFrame"), dict):
            title_styles, title_events = title_ass_parts(c, i, res_x, res_y)
            body_styles.extend(title_styles)
            body_events.extend(title_events)
            continue
        body_styles.append(_clip_style(i, c))
        at = max(0.0, float(c.get("at", 0.0) or 0.0))
        dur = max(0.1, float(c.get("dur", 3.0) or 3.0))
        pos = c.get("pos") if isinstance(c.get("pos"), dict) else {}
        px = min(1.0, max(0.0, float(pos.get("x", 0.5)))) * res_x
        py = min(1.0, max(0.0, float(pos.get("y", 0.8)))) * res_y

        anim_in = (c.get("animIn") or "none").strip().lower()
        anim_out = (c.get("animOut") or "none").strip().lower()
        tags = ["\\an5"]
        if anim_in == "slideup":
            tags.append(f"\\move({px:.0f},{min(res_y - 2, py + 140):.0f},{px:.0f},{py:.0f},0,250)")
        else:
            tags.append(f"\\pos({px:.0f},{py:.0f})")
        if anim_in == "pop":
            tags.append("\\fscx40\\fscy40\\t(0,220,\\fscx100\\fscy100)")
        if anim_in == "fade" or anim_out == "fade":
            in_ms = 250 if anim_in == "fade" else 0
            out_ms = 250 if anim_out == "fade" else 0
            tags.append(f"\\fad({in_ms},{out_ms})")

        raw_text = str(c.get("text") or "").replace("{", "(").replace("}", ")").strip()
        bw_raw = c.get("boxWidthPct")
        if bw_raw is not None and raw_text:
            try:
                bw_pct = max(0.25, min(0.95, float(bw_raw)))
                style_fs = max(12.0, float((c.get("style") or {}).get("fontSize", 64) or 64))
                max_chars = max(6, int((res_x * bw_pct) / (style_fs * 0.54)))
                import textwrap as _tw
                wrapped_lines: List[str] = []
                for ln in raw_text.replace("\r\n", "\n").split("\n"):
                    ln_s = ln.strip()
                    if not ln_s:
                        wrapped_lines.append("")
                    elif len(ln_s) <= max_chars:
                        wrapped_lines.append(ln_s)
                    else:
                        wrapped_lines.extend(_tw.wrap(ln_s, width=max_chars, break_long_words=True) or [ln_s])
                ass_text = "\\N".join(wrapped_lines) or " "
            except (TypeError, ValueError):
                ass_text = raw_text.replace("\r\n", "\n").replace("\n", "\\N") or " "
        else:
            ass_text = raw_text.replace("\r\n", "\n").replace("\n", "\\N") or " "
        body_events.append(
            f"Dialogue: 0,{_ass_time(at)},{_ass_time(at + dur)},TC{i},,0,0,0,,"
            f"{{{''.join(tags)}}}{ass_text}"
        )

    lines.extend(body_styles)
    lines.extend(["", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"])
    lines.extend(body_events)
    return "\n".join(lines) + "\n"


def _retime_subtitles_to_timeline(
    trans_subs: List[Dict[str, Any]],
    orig_subs: List[Dict[str, Any]],
    clips: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Map cues with the same reverse/freeze/transition intervals as source covers."""
    from studio_timeline_metadata import _map_interval, _timeline_segments

    updated: List[Dict[str, Any]] = []
    aligned_orig = align_subtitle_texts(trans_subs, orig_subs)
    for segment in _timeline_segments(clips):
        for source_index, cue in enumerate(trans_subs):
            start, end = float(cue.get("start", 0.0)), float(cue.get("end", 0.0))
            for out_start, out_end in _map_interval(start, end, [segment]):
                updated.append({
                    "index": 0,
                    "start": round(out_start, 3),
                    "end": round(out_end, 3),
                    "start_str": format_srt_timestamp(out_start),
                    "end_str": format_srt_timestamp(out_end),
                    "text": (cue.get("text") or "").strip(),
                    "original_text": aligned_orig[source_index] if source_index < len(aligned_orig) else "",
                })
    updated.sort(key=lambda cue: (cue["start"], cue["end"]))
    for index, cue in enumerate(updated, 1):
        cue["index"] = index
    return updated


def _run_ffmpeg_ctl(cmd: List[str], job_ctl: Optional[Dict[str, Any]] = None, timeout: int = 900):
    """
    P6.3: chạy ffmpeg với hỗ trợ tiến độ + huỷ job.
    job_ctl: {"cancelled": bool, "proc": Popen|None, "progress": fn(0..1)|None, "total_dur": float}
    Không có job_ctl → hành vi cũ (subprocess.run).
    Huỷ: endpoint đặt cancelled=True + kill proc → readline EOF → trả CompletedProcess rc=99.
    """
    if not job_ctl:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    ctl_lock = job_ctl.setdefault("_lock", threading.RLock())
    with ctl_lock:
        if job_ctl.get("cancelled"):
            return subprocess.CompletedProcess(cmd, 99, "", "")
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        # Publish the process handle while holding the same lock as cancel. This closes
        # the Popen-to-registration window in which cancellation used to miss FFmpeg.
        job_ctl["proc"] = proc
        if job_ctl.get("cancelled"):
            try:
                proc.kill()
            except OSError:
                pass
    err_tail: List[str] = []
    time_re = re.compile(r"time=\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
    total = float(job_ctl.get("total_dur") or 0.0)
    cb = job_ctl.get("progress")
    try:
        for line in proc.stderr:
            err_tail.append(line)
            if len(err_tail) > 200:
                err_tail.pop(0)
            if cb and total > 0:
                m = time_re.search(line)
                if m:
                    secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                    try:
                        cb(min(1.0, secs / total))
                    except Exception as _phase6_exc:
                        logger.debug('Suppressed error in workflow_api._run_ffmpeg_ctl (cb): %s', type(_phase6_exc).__name__, exc_info=False)
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            logger.warning("FFmpeg did not exit after timeout kill")
    finally:
        # Retain the handle for status/debug inspection; terminal jobs are guarded by
        # their lifecycle lock so a later cancel will not try to interrupt completed work.
        with ctl_lock:
            job_ctl["last_proc"] = proc
    with ctl_lock:
        rc = 99 if job_ctl.get("cancelled") else proc.returncode
    return subprocess.CompletedProcess(cmd, rc, "", "".join(err_tail))


def _apply_timeline_edits_file(
    video_path: Path,
    clips: List[Dict[str, Any]],
    out_path: Path,
    text_clips: Optional[List[Dict[str, Any]]] = None,
    overlay_clips: Optional[List[Dict[str, Any]]] = None,
    audio_clips: Optional[List[Dict[str, Any]]] = None,
    workspace_dir: Optional[Path] = None,
    job_ctl: Optional[Dict[str, Any]] = None,
    export_frame: Optional[Dict[str, int]] = None,
    vocal_mode: str = "full",
    tts_mix: bool = False,
    normalized_clips_out: Optional[Dict[str, Any]] = None,
    audio_filters: Optional[Dict[str, Any]] = None,
    save_pre_overlay_path: Optional[Path] = None,
) -> bool:
    """
    Cắt, ghép nối và nhân bản các đoạn video theo danh sách clips:
    [{'start': 0.0, 'end': 5.2, 'at': 0.0, 'speed': 1.0, ...}, ...]
    Hỗ trợ kéo thả đổi thứ tự, nhân bản từng đoạn hoặc nhân bản toàn bộ video.
    P2: speed/volume/fade/crop/rotate/flip/reverse/freeze/detachAudio.
    P3: text_clips (burn ASS) + overlay_clips (overlay filter ảnh) đặt đúng vị trí file xuất
        (at/dur trên timeline có gap được map qua _timeline_to_output_t).
    P5: audio_clips (nhạc nền/SFX dataURL) trộn lên audio sẵn có, có volume/fade/ducking.
    P6.3: job_ctl ({"cancelled", "proc", "progress", "total_dur"}) — render nền có tiến độ + huỷ.
    P6.2: export_frame {"w","h"} — scale/pad khung xuất (9:16, 1:1, 16:9).
    Sử dụng GPU NVENC (fallback CPU libx264) đảm bảo âm thanh và hình ảnh đồng bộ 100%.
    """
    if not video_path.is_file() or not clips:
        return False
    # Validate special title fields before probing or rendering; ordinary text keeps
    # its existing rendering path and font-size semantics.
    text_clips = [normalize_title_clip(c) if isinstance(c.get("titleFrame"), dict) else c
                  for c in (text_clips or []) if isinstance(c, dict)]

    # Validate ranges before launching ffprobe/FFmpeg; an empty or malformed clip list
    # must never be turned into a synthetic 50ms render.
    _effect_keys = ("at", "speed", "volume", "muted", "keepPitch", "fadeIn", "fadeOut",
                    "crop", "rotate", "flipH", "flipV", "reverse", "freeze", "detachAudio",
                    "trans", "fx", "vocal_mode", "audio_filters", "audio_enhance")
    clip_ranges = []
    for c in clips:
        if not isinstance(c, dict) or "start" not in c or "end" not in c:
            raise ValueError("Clip timeline phải có start/end hợp lệ; chưa render video.")
        try:
            start_value = float(c["start"])
            end_value = float(c["end"])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Clip timeline không hợp lệ; chưa render video.") from exc
        if not math.isfinite(start_value) or not math.isfinite(end_value) or end_value <= start_value:
            raise ValueError("Clip timeline phải có thời gian hữu hạn và end lớn hơn start.")
        clip_ranges.append((c, start_value, end_value))

    cmd_probe = [
        "ffprobe", "-v", "error",
        "-show_entries", "stream=codec_type,width,height,r_frame_rate,sample_rate,channel_layout,channels,duration:format=duration",
        "-of", "json", str(video_path)
    ]
    p_res = subprocess.run(cmd_probe, capture_output=True, text=True, encoding="utf-8", errors="replace")
    probe_data = {}
    try:
        probe_data = json.loads(p_res.stdout)
    except Exception as _phase6_exc:
        logger.debug('Suppressed error in workflow_api._apply_timeline_edits_file (optional operation): %s', type(_phase6_exc).__name__, exc_info=False)
    streams = probe_data.get("streams", []) if isinstance(probe_data, dict) else []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    src_w = int(v_stream.get("width") or 0)
    src_h = int(v_stream.get("height") or 0)
    source_duration = 0.0
    for raw_duration in ((probe_data.get("format") or {}).get("duration"), v_stream.get("duration")):
        try:
            candidate_duration = float(raw_duration)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(candidate_duration) and candidate_duration > 0:
            source_duration = candidate_duration
            break

    # Keep clip effects, but clip all source ranges to the actual media bounds.
    valid_clips = []
    for c, start_value, end_value in clip_ranges:
        st = max(0.0, start_value)
        en = end_value
        if source_duration > 0:
            st = min(st, source_duration)
            en = min(en, source_duration)
        if en <= st:
            continue
        if en - st < 0.05:
            raise ValueError("Mỗi đoạn clip phải dài ít nhất 0,05 giây sau khi cắt theo nguồn.")
        entry = {"start": st, "end": en}
        for k in _effect_keys:
            if k in c:
                entry[k] = c[k]
        # Catch non-finite numeric effect values before they can become invalid filters.
        effects = _timeline_clip_effects(entry)
        if effects["reverse"] and en - st > _TIMELINE_REVERSE_MAX_SRC_SEC:
            raise ValueError(f"Đảo chiều chỉ hỗ trợ đoạn tối đa {_TIMELINE_REVERSE_MAX_SRC_SEC:.0f} giây; hãy tách đoạn trước.")
        valid_clips.append(entry)

    if not valid_clips:
        raise ValueError("Không có đoạn clip nằm trong thời lượng video nguồn.")
    if normalized_clips_out is not None:
        normalized_clips_out["clips"] = [dict(clip) for clip in valid_clips]
        normalized_clips_out["source_duration"] = source_duration

    vocal_mode_norm = str(vocal_mode or "full").strip().lower()
    alt_audio_path = None
    ws_path = Path(workspace_dir) if workspace_dir else None
    inst_f, voc_f = _find_vocal_files(ws_path) if ws_path else (None, None)
    if ws_path and vocal_mode_norm in ("no_vocals", "vocals"):
        if vocal_mode_norm == "no_vocals" and inst_f and inst_f.is_file():
            alt_audio_path = inst_f
        elif vocal_mode_norm == "vocals" and voc_f and voc_f.is_file():
            alt_audio_path = voc_f

    manual_tts_wav = (ws_path / "manual_tts_track.wav") if ws_path else None
    has_active_tts_mix = bool(tts_mix and manual_tts_wav and _valid_audio(manual_tts_wav))
    any_clip_attenuated = any(
        bool(c.get("muted"))
        or float(c.get("volume", 1.0) if c.get("volume") is not None else 1.0) < 0.999
        or str(c.get("vocal_mode") or "").strip().lower() == "mute"
        for c in valid_clips
    )
    extra_audio_inputs: List[str] = []
    audio_src_idx = 0
    graph_clips = valid_clips
    deferred_tts_idx: Optional[int] = None

    if has_active_tts_mix and ws_path and manual_tts_wav:
        if vocal_mode_norm == "mute":
            # Tắt tiếng nền gốc, nhưng giữ nguyên 100% giọng lồng AI mới!
            alt_audio_path = manual_tts_wav
            a_stream = a_stream or {"codec_type": "audio"}
            if any_clip_attenuated:
                graph_clips = [{**c, "muted": False, "volume": 1.0, "vocal_mode": "full"} for c in valid_clips]
        else:
            bed_src = None
            bed_vol = 1.0
            if vocal_mode_norm in ("full", "no_vocals") and inst_f and inst_f.is_file():
                bed_src = inst_f
                bed_vol = 0.85
            elif vocal_mode_norm == "vocals" and voc_f and voc_f.is_file():
                bed_src = voc_f
                bed_vol = 0.85
            elif (ws_path / "original.wav").is_file():
                bed_src = ws_path / "original.wav"
                bed_vol = 0.20
            elif a_stream:
                bed_src = video_path
                bed_vol = 0.20

            if any_clip_attenuated:
                # Có đoạn bị tắt/giảm tiếng (vd: cảnh Hook): tách riêng nhạc nền video (chịu mute/volume của clip)
                # và track TTS AI (giữ 100% giọng lồng AI mới, không bị mute oan cùng Hook!).
                if bed_src and bed_src.is_file():
                    if bed_src != video_path:
                        extra_audio_inputs.append(str(bed_src))
                        audio_src_idx = 1
                    else:
                        audio_src_idx = 0
                    deferred_tts_idx = 1 + len(extra_audio_inputs)
                    extra_audio_inputs.append(str(manual_tts_wav))
                    graph_clips = [
                        {
                            **c,
                            "volume": round(
                                max(0.0, float(c.get("volume", 1.0) if c.get("volume") is not None else 1.0)) * bed_vol,
                                5,
                            ),
                        }
                        for c in valid_clips
                    ]
                    a_stream = a_stream or {"codec_type": "audio"}
                else:
                    alt_audio_path = manual_tts_wav
                    graph_clips = [{**c, "muted": False, "volume": 1.0, "vocal_mode": "full"} for c in valid_clips]
                    a_stream = a_stream or {"codec_type": "audio"}
            elif bed_src and bed_src.is_file():
                bed_out = ws_path / "_studio_tts_bed.wav"
                mix_fc = _build_tts_mix_filter_lines("0:a?", 1, base_volume=bed_vol)
                cmd_bed = [
                    "ffmpeg", "-y", "-v", "error",
                    "-i", str(bed_src), "-i", str(manual_tts_wav),
                    "-filter_complex", mix_fc,
                    "-map", "[expaout]", "-c:a", "pcm_s16le", str(bed_out)
                ]
                res_bed = subprocess.run(cmd_bed, capture_output=True, text=True, timeout=120)
                if res_bed.returncode == 0 and _valid_audio(bed_out):
                    alt_audio_path = bed_out
                    a_stream = a_stream or {"codec_type": "audio"}
                else:
                    alt_audio_path = manual_tts_wav
                    a_stream = a_stream or {"codec_type": "audio"}
            else:
                alt_audio_path = manual_tts_wav
                a_stream = a_stream or {"codec_type": "audio"}

    if deferred_tts_idx is None:
        extra_audio_inputs = [str(alt_audio_path)] if (alt_audio_path and alt_audio_path.is_file()) else []
        audio_src_idx = 1 if extra_audio_inputs else 0
    audio_offset = len(extra_audio_inputs)

    if vocal_mode_norm == "mute" and not has_active_tts_mix:
        graph_clips = [{**c, "muted": True} for c in graph_clips]

    eff_audio_sr = 44100
    if isinstance(a_stream, dict):
        try:
            raw_sr = int(a_stream.get("sample_rate") or 0)
            if 8000 <= raw_sr <= 96000:
                eff_audio_sr = raw_sr
            elif raw_sr > 96000:
                eff_audio_sr = 48000
        except (TypeError, ValueError):
            eff_audio_sr = 44100

    use_pad_for_main_audio = bool(alt_audio_path and alt_audio_path.is_file())
    graph = _build_timeline_filter_graph(
        graph_clips, bool(a_stream), src_w, src_h,
        audio_src_idx=audio_src_idx, audio_sample_rate=eff_audio_sr,
        pad_audio=use_pad_for_main_audio,
    )
    if not graph or not graph.get("filter_lines"):
        return False

    if deferred_tts_idx is not None and a_stream:
        tts_clips = [{**c, "muted": False, "volume": 1.0, "vocal_mode": "full", "fadeIn": 0.0, "fadeOut": 0.0} for c in valid_clips]
        tts_graph = _build_timeline_filter_graph(
            tts_clips, True, src_w, src_h,
            audio_src_idx=deferred_tts_idx, skip_video=True, tag_prefix="tts",
            audio_sample_rate=eff_audio_sr,
        )
        if tts_graph and tts_graph.get("filter_lines"):
            replaced_outa = False
            for i, ln in enumerate(graph["filter_lines"]):
                if "[outa]" in ln:
                    graph["filter_lines"][i] = ln.replace("[outa]", "[bed_only_a]", 1)
                    replaced_outa = True
                    break
            if replaced_outa:
                graph["filter_lines"].extend(tts_graph["filter_lines"])
                graph["filter_lines"].append("[bed_only_a][ttsouta]amix=inputs=2:normalize=0:duration=first[outa]")

    base_dir = Path(workspace_dir) if workspace_dir else out_path.parent
    proj_audio_filters = _normalize_audio_filters(audio_filters)
    all_clips_silenced = bool(
        graph_clips
        and not has_active_tts_mix
        and all(
            bool(c.get("muted")) or str(c.get("vocal_mode") or "").strip().lower() == "mute"
            for c in graph_clips
        )
    )

    # ---- P3/P5: hậu xử lý video (text ASS + overlay ảnh) và audio (nhạc/SFX) ----
    text_clips = [c for c in (text_clips or []) if isinstance(c, dict)]
    overlay_clips = [c for c in (overlay_clips or []) if isinstance(c, dict)]
    audio_clips = [c for c in (audio_clips or []) if isinstance(c, dict)]
    overlay_inputs: List[str] = []
    music_inputs: List[str] = []
    needs_video_post = bool(text_clips or overlay_clips)

    # Decode music assets early so silent source videos (a_stream=None) can still
    # synthesize an anullsrc stereo bed and mix audio_clips cleanly into the MP4.
    decoded_audio_assets: List[Optional[Path]] = _decode_audio_assets(audio_clips, base_dir) if audio_clips else []
    has_valid_music_clips = any(asset is not None for asset in decoded_audio_assets)
    synthetic_silent_bed = bool(not a_stream and has_valid_music_clips)
    needs_audio_post = bool(audio_clips) and (bool(a_stream) or synthetic_silent_bed)
    has_output_audio = bool(a_stream) or synthetic_silent_bed
    audio_maps = ["-map", "[outa]", "-c:a", "aac", "-b:a", "192k"] if has_output_audio else []

    if needs_video_post:
        # đổi tag đầu ra của graph thành [basev] rồi xâu chuỗi hậu xử lý
        for i, ln in enumerate(graph["filter_lines"]):
            if "[outv]" in ln:
                graph["filter_lines"][i] = ln.replace("[outv]", "[basev]", 1)
                break
    if needs_audio_post:
        if synthetic_silent_bed:
            bed_dur = max(0.1, float(graph.get("total_dur", 0.0) or 0.0))
            graph["filter_lines"].append(
                f"anullsrc=r=44100:cl=stereo,atrim=0:{bed_dur:.3f},asetpts=PTS-STARTPTS[basea]"
            )
        else:
            for i, ln in enumerate(graph["filter_lines"]):
                if "[outa]" in ln:
                    graph["filter_lines"][i] = ln.replace("[outa]", "[basea]", 1)
                    break

    write_pre_overlay = bool(needs_video_post and save_pre_overlay_path is not None)
    mapped_overlay_records: List[Dict[str, Any]] = []
    mapped_text_records: List[Dict[str, Any]] = []

    if needs_video_post:
        if write_pre_overlay:
            graph["filter_lines"].append("[basev]split=2[basev_post][basev_clean]")
            cur = "[basev_post]"
        else:
            cur = "[basev]"
        if overlay_clips:
            asset_paths = _decode_overlay_assets(overlay_clips, base_dir)
            for i, (oc, asset) in enumerate(zip(overlay_clips, asset_paths)):
                if not asset:
                    logger.warning(f"Overlay clip #{i}: ảnh hỏng/không hỗ trợ — bỏ qua")
                    continue
                at_tl = max(0.0, float(oc.get("at", 0.0) or 0.0))
                dur_tl = max(0.1, float(oc.get("dur", 3.0) or 3.0))
                at_out = _timeline_to_output_t(valid_clips, graph, at_tl)
                end_out = _timeline_to_output_t(valid_clips, graph, at_tl + dur_tl)
                pos = oc.get("pos") if isinstance(oc.get("pos"), dict) else {}
                px = min(1.0, max(0.0, float(pos.get("x", 0.5))))
                py = min(1.0, max(0.0, float(pos.get("y", 0.85))))
                scale = min(3.0, max(0.05, float(oc.get("scale", 1.0) or 1.0)))
                opacity = min(1.0, max(0.0, float(oc.get("opacity", 1.0) or 1.0)))
                img_idx = 1 + audio_offset + len(overlay_inputs)
                overlay_inputs.append(str(asset))
                mapped_overlay_records.append({
                    "id": str(oc.get("id") or f"ov{i}"),
                    "asset_rel": os.path.relpath(str(asset), str(base_dir)).replace("\\", "/"),
                    "at": round(at_out, 3),
                    "dur": round(max(0.1, end_out - at_out), 3),
                    "pos": {"x": round(px, 4), "y": round(py, 4)},
                    "scale": round(scale, 4),
                    "opacity": round(opacity, 3),
                })
                pre = ["format=rgba"]
                if opacity < 0.999:
                    pre.append(f"colorchannelmixer=aa={opacity:.3f}")
                if abs(scale - 1.0) > 1e-3:
                    pre.append(f"scale='max(2,trunc(iw*{scale:.4f}/2)*2)':-2")
                ov_tag = f"vo{i}"
                graph["filter_lines"].append(f"[{img_idx}:v]{','.join(pre)}[ovi{i}]")
                graph["filter_lines"].append(
                    f"{cur}[ovi{i}]overlay=x='main_w*{px:.4f}-w/2':y='main_h*{py:.4f}-h/2'"
                    f":enable='between(t,{at_out:.3f},{end_out:.3f})'[{ov_tag}]"
                )
                cur = f"[{ov_tag}]"

        if text_clips:
            mapped = []
            for tc in text_clips:
                at_tl = max(0.0, float(tc.get("at", 0.0) or 0.0))
                dur_tl = max(0.1, float(tc.get("dur", 3.0) or 3.0))
                at_out = _timeline_to_output_t(valid_clips, graph, at_tl)
                end_out = _timeline_to_output_t(valid_clips, graph, at_tl + dur_tl)
                if isinstance(tc.get("titleFrame"), dict) and end_out <= at_out:
                    continue
                mapped.append({**tc, "at": at_out, "dur": max(0.1, end_out - at_out)})
            mapped_text_records = mapped
            if normalized_clips_out is not None:
                # Already mapped into committed file time. Export must NEVER retime
                # these intervals through the source clip map a second time.
                normalized_clips_out["title_hidden_intervals"] = title_hidden_intervals(mapped)
            ass_path = base_dir / "text_clips.ass"
            ass_path.write_text(_build_text_ass_clips(mapped, src_w or 1080, src_h or 1920), encoding="utf-8")
            try:
                ass_ref = escape_ffmpeg_filter_path(os.path.relpath(str(ass_path), os.getcwd()))
            except ValueError:
                ass_ref = escape_ffmpeg_filter_path(ass_path)
            graph["filter_lines"].append(f"{cur}subtitles='{ass_ref}'[outv]")
        else:
            # Chỉ có overlay (không có text): nối chuỗi overlay vào [outv], tránh sinh [basev]null[outv]
            graph["filter_lines"].append(f"{cur}null[outv]")

    if normalized_clips_out is not None:
        normalized_clips_out["mapped_text_clips"] = mapped_text_records
        normalized_clips_out["mapped_overlay_clips"] = mapped_overlay_records
        normalized_clips_out["has_title_frames"] = any(
            isinstance(tc.get("titleFrame"), dict) for tc in mapped_text_records
        )
        if src_w > 0 and src_h > 0:
            normalized_clips_out["pre_overlay_size"] = [src_w, src_h]

    pre_mix_af_chain = (
        _build_audio_filter_chain(proj_audio_filters, include_pre_mix=True, include_loudnorm=False, sample_rate=eff_audio_sr)
        if (proj_audio_filters and bool(a_stream) and not all_clips_silenced)
        else []
    )
    post_mix_ln_chain = (
        _build_audio_filter_chain(proj_audio_filters, include_pre_mix=False, include_loudnorm=True, sample_rate=eff_audio_sr)
        if (proj_audio_filters and has_output_audio and (not all_clips_silenced or has_valid_music_clips))
        else []
    )

    if needs_audio_post:
        # P5: nhạc/SFX trộn lên audio nền có sẵn; vị trí map qua timeline→output (gap-aware)
        music_base_tag = "[basea]"
        if pre_mix_af_chain:
            graph["filter_lines"].append(f"[basea]{','.join(pre_mix_af_chain)}[basea_af]")
            music_base_tag = "[basea_af]"
        music_meta = []
        for i, (ac, asset) in enumerate(zip(audio_clips, decoded_audio_assets)):
            if not asset:
                logger.warning(f"Audio clip #{i}: file nhạc hỏng/không hỗ trợ — bỏ qua")
                continue
            at_tl = max(0.0, float(ac.get("at", 0.0) or 0.0))
            dur_tl = max(0.1, float(ac.get("dur", 3.0) or 3.0))
            raw_src_start = ac.get("srcStart", ac.get("offset", 0.0))
            try:
                src_start = float(0.0 if raw_src_start is None or raw_src_start == "" else raw_src_start)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("Điểm bắt đầu clip nhạc (srcStart) không hợp lệ") from exc
            if not math.isfinite(src_start) or src_start < 0:
                raise ValueError("Điểm bắt đầu clip nhạc (srcStart) phải là số không âm hữu hạn")
            at_out = _timeline_to_output_t(valid_clips, graph, at_tl)
            end_out = _timeline_to_output_t(valid_clips, graph, at_tl + dur_tl)
            if end_out - at_out < 0.05:
                continue
            music_inputs.append(str(asset))
            music_meta.append({
                "a_idx": 1 + audio_offset + len(overlay_inputs) + len(music_inputs) - 1,
                "at_out": at_out,
                "dur_out": max(0.05, end_out - at_out),
                "src_start": src_start,
                "volume": min(2.0, max(0.0, float(ac.get("volume", 1.0) or 1.0))),
                "fade_in": max(0.0, float(ac.get("fadeIn", 0.0) or 0.0)),
                "fade_out": max(0.0, float(ac.get("fadeOut", 0.0) or 0.0)),
                "muted": bool(ac.get("muted")),
                "duck": bool(ac.get("duck")),
            })
        if music_meta:
            music_res = _build_music_filter_lines(music_meta, music_base_tag, graph.get("total_dur", 0.0))
            graph["filter_lines"].extend(music_res["lines"])
        else:
            graph["filter_lines"].append(f"{music_base_tag}anull[outa]")
    elif pre_mix_af_chain and has_output_audio:
        for i in range(len(graph["filter_lines"]) - 1, -1, -1):
            if "[outa]" in graph["filter_lines"][i]:
                graph["filter_lines"][i] = graph["filter_lines"][i].replace("[outa]", "[preaf]", 1)
                break
        graph["filter_lines"].append(f"[preaf]{','.join(pre_mix_af_chain)}[outa]")

    if post_mix_ln_chain and has_output_audio:
        for i in range(len(graph["filter_lines"]) - 1, -1, -1):
            if "[outa]" in graph["filter_lines"][i]:
                graph["filter_lines"][i] = graph["filter_lines"][i].replace("[outa]", "[preln]", 1)
                break
        graph["filter_lines"].append(f"[preln]{','.join(post_mix_ln_chain)}[outa]")

    # Repair: nếu [outv] bị đổi thành [basev] mà chuỗi hậu xử lý không tái tạo [outv] → nối lại qua null
    if needs_video_post and "[outv]" not in " ".join(graph["filter_lines"]):
        graph["filter_lines"].append("[basev]null[outv]")

    # P6.2: preset khung xuất — scale/pad về 9:16 / 1:1 / 16:9 nếu khác kích thước nguồn
    if export_frame:
        try:
            ew = int(export_frame.get("w") or 0)
            eh = int(export_frame.get("h") or 0)
        except Exception:
            ew = eh = 0
        if ew >= 64 and eh >= 64 and ew <= 4096 and eh <= 4096 and (ew != src_w or eh != src_h):
            for i in range(len(graph["filter_lines"]) - 1, -1, -1):
                if "[outv]" in graph["filter_lines"][i]:
                    graph["filter_lines"][i] = graph["filter_lines"][i].replace("[outv]", "[preexp]", 1)
                    break
            graph["filter_lines"].append(
                f"[preexp]scale={ew}:{eh}:force_original_aspect_ratio=decrease,"
                f"pad={ew}:{eh}:(ow-iw)/2:(oh-ih)/2:color=black,format=yuv420p[outv]"
            )

    filter_complex = ";".join(graph["filter_lines"])
    temp_out = out_path.parent / f"_temp_edit_{out_path.name}"
    temp_out.unlink(missing_ok=True)
    temp_clean = (
        save_pre_overlay_path.parent / f"_temp_clean_{save_pre_overlay_path.name}"
        if write_pre_overlay and save_pre_overlay_path is not None
        else None
    )
    if temp_clean is not None:
        temp_clean.unlink(missing_ok=True)

    if job_ctl is not None:
        job_ctl.setdefault("total_dur", graph.get("total_dur") or 0.0)
        if job_ctl.get("cancelled"):
            return False

    def build_timeline_edit_command(encoder_args):
        pre_overlay_output_args: List[str] = []
        if temp_clean is not None:
            # Put secondary clean output before temp_out so cmd[-1] remains temp_out.
            pre_overlay_output_args = [
                "-map", "[basev_clean]",
                "-an",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                "-movflags", "+faststart",
                str(temp_clean),
            ]
        return [
            "ffmpeg", "-y",
            "-i", str(video_path),
        ] + [x for p in (extra_audio_inputs + overlay_inputs + music_inputs) for x in ("-i", p)] + [
            "-filter_complex", filter_complex,
        ] + pre_overlay_output_args + [
            "-map", "[outv]"
        ] + audio_maps + [
            "-c:v",
        ] + encoder_args + [
            "-shortest",
            "-movflags", "+faststart",
            str(temp_out)
        ]

    try:
        success, _ = run_with_encoder_fallback(
            build_timeline_edit_command,
            ["h264_nvenc", "-preset", "p4", "-b:v", "4500k"],
            ["libx264", "-preset", "veryfast", "-crf", "20"],
            run=lambda command: _run_ffmpeg_ctl(command, job_ctl, timeout=600),
            ok=lambda result: (
                result.returncode == 0
                and temp_out.is_file()
                and temp_out.stat().st_size > 1000
            ),
            should_stop=lambda: bool(job_ctl is not None and job_ctl.get("cancelled")),
        )
    except Exception as e:
        logger.warning(f"Timeline edit CPU failed: {e}")
        success = False

    def _publish_pre_overlay() -> None:
        if temp_clean is not None and save_pre_overlay_path is not None:
            try:
                if temp_clean.is_file() and temp_clean.stat().st_size > 1000:
                    atomic_replace_file(temp_clean, save_pre_overlay_path)
                    if normalized_clips_out is not None:
                        normalized_clips_out["pre_overlay_written"] = True
                else:
                    temp_clean.unlink(missing_ok=True)
            except Exception as exc:
                logger.warning(f"Không lưu được bản pre-overlay sạch (không ảnh hưởng bản chính): {exc}")
                temp_clean.unlink(missing_ok=True)

    if success:
        # Publish only by same-directory atomic replacement. Never copy over the existing
        # final as a fallback: a failed/interrupted copy can destroy the last good export.
        if job_ctl is not None:
            ctl_lock = job_ctl.setdefault("_lock", threading.RLock())
            with ctl_lock:
                if job_ctl.get("cancelled"):
                    if temp_clean is not None:
                        temp_clean.unlink(missing_ok=True)
                    return False
                try:
                    atomic_replace_file(temp_out, out_path)
                    _publish_pre_overlay()
                    job_ctl["committed"] = True
                    return True
                except Exception as e:
                    logger.error(f"Atomic replace video thất bại; giữ nguyên bản cũ và file tạm để khôi phục: {e}")
                    return False
        try:
            atomic_replace_file(temp_out, out_path)
            _publish_pre_overlay()
            return True
        except Exception as e:
            logger.error(f"Atomic replace video thất bại; giữ nguyên bản cũ và file tạm để khôi phục: {e}")
            return False
    if temp_clean is not None:
        temp_clean.unlink(missing_ok=True)
    return False


@router.post("/api/workflow/timeline/apply-edits")
async def api_apply_timeline_edits(payload: Dict[str, Any] = Body(...)):
    """Render đồng bộ (giữ tương thích client cũ; client mới dùng /apply-edits-async P6.3)."""
    stem = safe_stem(payload.get("stem"))
    owner = f"sync:{threading.get_ident()}:{time.time_ns()}"
    _reserve_timeline_render_stem(stem, owner)
    try:
        return await asyncio.to_thread(_execute_apply_edits, payload)
    finally:
        _release_timeline_render_stem(stem, owner)


def _execute_apply_edits(payload: Dict[str, Any], job_ctl: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Thân dùng chung cho render đồng bộ và render nền P6.3.
    Payload:
      - stem: str
      - clips: List[Dict] — mỗi clip:
          {start, end, speed (0.25–4x), volume (0–2), muted, keepPitch, fadeIn, fadeOut,
           crop {x,y,w,h} chuẩn hóa, rotate (0/90/180/270), flipH, flipV, reverse,
           freeze (giây đóng băng đầu đoạn), detachAudio}
      - target_version: Optional[str] ('final' hoặc 'raw')
      - text_clips: Optional[List[Dict]] — P3: {id, text, at, dur, pos {x,y}, style {...}, animIn, animOut}
        (at/dur trên timeline; backend tự map về vị trí file xuất và burn bằng ASS)
      - overlay_clips: Optional[List[Dict]] — P3: {id, src dataURL ảnh, at, dur, pos, scale, opacity}
      - audio_clips: Optional[List[Dict]] — P5: {id, src dataURL nhạc, at, dur, volume, fadeIn,
        fadeOut, muted, duck} — trộn lên audio nền có sẵn (giọng AI + BGM)
    job_ctl: P6.3 — {"cancelled", "proc", "progress", "stage_cb", "total_dur"}
    """
    def _prog(pct: int, msg: str) -> None:
        if job_ctl:
            cb = job_ctl.get("stage_cb")
            if cb:
                try:
                    cb(pct, msg)
                except Exception as _phase6_exc:
                    logger.debug('Suppressed error in workflow_api._prog (cb): %s', type(_phase6_exc).__name__, exc_info=False)

    stem = safe_stem(payload.get("stem"))
    _assert_stem_not_in_active_pipeline(stem)
    clean_stem = artifact_stem(stem)

    clips = payload.get("clips", [])
    if not clips or not isinstance(clips, list):
        raise HTTPException(status_code=400, detail="Danh sách phân đoạn clip không hợp lệ")

    job_dir = resolve_job_dir(stem)
    source_video = _find_raw_video_for_stem(stem, job_dir=job_dir, include_step1=False)

    has_timeline_manifest = job_dir.is_dir() and (job_dir / "studio_timeline_render.json").is_file()
    final_video = None
    if job_dir.is_dir():
        for item in job_dir.iterdir():
            if item.name == f"final_{stem}.mp4" and _valid_video_file(item, require_audio=not has_timeline_manifest):
                final_video = item
                break
    if not final_video:
        final_video = _find_delivered_dubbed_video(stem)

    target_version = payload.get("target_version", "final")
    input_video = (final_video if (target_version == "final" and final_video) else (source_video or final_video))
    if not input_video or not input_video.is_file():
        raise HTTPException(status_code=404, detail="Không tìm thấy tệp video để chỉnh sửa")
    render_source_version = "final" if final_video and input_video == final_video else "raw"

    job_dir.mkdir(parents=True, exist_ok=True)
    dest_final = job_dir / f"final_{stem}.mp4"
    _prog(10, "Đã tìm thấy video nguồn")

    text_clips_in = payload.get("text_clips") if isinstance(payload.get("text_clips"), list) else []
    try:
        title_requests = [normalize_title_clip(c) for c in text_clips_in
                          if isinstance(c, dict) and isinstance(c.get("titleFrame"), dict)]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if render_source_version == "final" and any(c["titleFrame"]["hideSubtitles"] for c in title_requests):
        raise HTTPException(status_code=409, detail="Phụ đề đã nướng trong Thành phẩm không thể ẩn theo title. Hãy chọn Video gốc hoặc tắt Ẩn phụ đề của title.")
    overlay_clips_in = payload.get("overlay_clips") if isinstance(payload.get("overlay_clips"), list) else []
    audio_clips_in = payload.get("audio_clips") if isinstance(payload.get("audio_clips"), list) else []
    export_frame_in = payload.get("export_frame") if isinstance(payload.get("export_frame"), dict) else None
    vocal_mode_in = str(payload.get("vocal_mode", "full")).strip().lower()
    tts_mix_in = bool(payload.get("tts_mix", False))
    audio_filters_in = payload.get("audio_filters") if isinstance(payload.get("audio_filters"), dict) else (
        payload.get("audio_enhance") if isinstance(payload.get("audio_enhance"), dict) else None
    )
    prev_manifest: Dict[str, Any] = {}
    manifest_path = job_dir / "studio_timeline_render.json"
    if manifest_path.is_file():
        try:
            loaded_prev = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded_prev, dict):
                prev_manifest = loaded_prev
        except (OSError, ValueError, TypeError):
            prev_manifest = {}

    pre_overlay_path = job_dir / "studio_pre_overlay.mp4"
    has_visual_overlays = bool(text_clips_in or overlay_clips_in)
    _prog(20, "Bắt đầu render FFmpeg (GPU)...")
    normalized_clips_out: Dict[str, Any] = {}
    edit_kwargs: Dict[str, Any] = dict(
        text_clips=text_clips_in,
        overlay_clips=overlay_clips_in,
        audio_clips=audio_clips_in,
        workspace_dir=job_dir,
        job_ctl=job_ctl,
        export_frame=export_frame_in,
        vocal_mode=vocal_mode_in,
        normalized_clips_out=normalized_clips_out,
    )
    if tts_mix_in:
        edit_kwargs["tts_mix"] = True
    if audio_filters_in:
        edit_kwargs["audio_filters"] = audio_filters_in
    if has_visual_overlays:
        edit_kwargs["save_pre_overlay_path"] = pre_overlay_path
    try:
        ok = _apply_timeline_edits_file(
            input_video, clips, dest_final,
            **edit_kwargs,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=500, detail="Lỗi khi cắt ghép video bằng FFmpeg")
    if job_ctl and job_ctl.get("cancelled") and not job_ctl.get("committed"):
        raise HTTPException(status_code=499, detail="Đã huỷ render")

    # This manifest binds ASS/OCR source-time metadata to the exact committed edit.
    # Store the normalized source ranges emitted by the renderer, not the raw UI list.
    render_clips = normalized_clips_out.get("clips") or clips
    try:
        render_manifest: Dict[str, Any] = {
            "target_version": render_source_version,
            "clips": render_clips,
            "title_intervals_timebase": "output",
            "title_hidden_intervals": normalized_clips_out.get("title_hidden_intervals", []),
        }
        if has_visual_overlays:
            render_manifest["mapped_text_clips"] = normalized_clips_out.get("mapped_text_clips", [])
            render_manifest["mapped_overlay_clips"] = normalized_clips_out.get("mapped_overlay_clips", [])
            render_manifest["has_title_frames"] = bool(normalized_clips_out.get("has_title_frames"))
            if normalized_clips_out.get("pre_overlay_size"):
                render_manifest["pre_overlay_size"] = normalized_clips_out["pre_overlay_size"]
            if normalized_clips_out.get("pre_overlay_written") and pre_overlay_path.is_file():
                render_manifest["pre_overlay_video"] = pre_overlay_path.name
        elif (
            render_source_version == "final"
            and prev_manifest.get("pre_overlay_video")
            and (job_dir / Path(str(prev_manifest["pre_overlay_video"])).name).is_file()
            and len(render_clips) == 1
        ):
            # Re-applying an unmodified 1-clip final (including audio-only changes like mute/no_vocals/tts_mix
            # triggered from Export Modal): preserve the video-only clean pre-overlay & mapped overlays.
            c0 = render_clips[0]
            eff0 = _timeline_clip_effects(c0)
            src_dur_val = float(normalized_clips_out.get("source_duration") or 0.0)
            prev_sz = prev_manifest.get("pre_overlay_size")
            frame_resized = False
            if export_frame_in and isinstance(prev_sz, list) and len(prev_sz) == 2:
                try:
                    ew = int(export_frame_in.get("w") or 0)
                    eh = int(export_frame_in.get("h") or 0)
                    if ew >= 64 and eh >= 64 and (ew != int(prev_sz[0]) or eh != int(prev_sz[1])):
                        frame_resized = True
                except (TypeError, ValueError):
                    frame_resized = False
            is_passthrough = (
                not frame_resized
                and float(c0.get("start", 0.0)) <= 0.05
                and (src_dur_val <= 0 or abs(float(c0.get("end", 0.0)) - src_dur_val) <= 0.15)
                and abs(eff0["speed"] - 1.0) < 1e-6
                and eff0["freeze"] <= 0.0
                and not eff0["reverse"]
                and not eff0["crop"]
                and eff0["rotate"] == 0
                and not eff0["flip_h"]
                and not eff0["flip_v"]
                and eff0["fx"] is None
            )
            if is_passthrough:
                render_manifest["pre_overlay_video"] = Path(str(prev_manifest["pre_overlay_video"])).name
                if prev_sz:
                    render_manifest["pre_overlay_size"] = prev_sz
                render_manifest["mapped_text_clips"] = prev_manifest.get("mapped_text_clips", [])
                render_manifest["mapped_overlay_clips"] = prev_manifest.get("mapped_overlay_clips", [])
                render_manifest["has_title_frames"] = bool(prev_manifest.get("has_title_frames"))
                if not render_manifest["title_hidden_intervals"] and prev_manifest.get("title_hidden_intervals"):
                    render_manifest["title_hidden_intervals"] = prev_manifest["title_hidden_intervals"]
        atomic_write_text(
            manifest_path,
            json.dumps(render_manifest, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n",
        )
    except Exception as exc:
        logger.exception("Could not persist Studio timeline render mapping")
        raise HTTPException(status_code=500, detail="Video đã render nhưng không lưu được mapping phụ đề") from exc

    try:
        (job_dir / "proxy_final.mp4").unlink(missing_ok=True)
    except OSError:
        pass
    _prog(85, "Đã render xong — căn lại phụ đề...")

    # Tự động đồng bộ và căn chỉnh lại tệp phụ đề translated.srt theo timeline clips mới
    # (P2: _retime_subtitles_to_timeline tính cả speed/freeze của từng clip)
    updated_subs = []
    trans_srt_file = job_dir / "translated.srt"
    orig_srt_file = job_dir / "original.srt"
    if any(path.is_file() or _srt_source_copy(path).is_file() for path in (trans_srt_file, orig_srt_file)):
        try:
            # Raw renders always begin from source-time captions. Final renders
            # map the active captions and never rewrite the immutable raw copy.
            rendering_from_final = render_source_version == "final"
            source_subs = {}
            available = {}
            for path in (trans_srt_file, orig_srt_file):
                source = _srt_source_copy(path)
                if path.is_file() and not source.is_file():
                    _snapshot_srt_source(path)
                read_path = path if rendering_from_final else (source if source.is_file() else path)
                available[path] = read_path.is_file()
                source_subs[path] = parse_srt(read_path.read_text(encoding="utf-8", errors="replace")) if read_path.is_file() else []
                _backup_srt_before_render(path)

            updated_subs = _retime_subtitles_to_timeline(source_subs[trans_srt_file], source_subs[orig_srt_file], render_clips)
            updated_orig = _retime_subtitles_to_timeline(source_subs[orig_srt_file], [], render_clips)
            for path, cues in ((trans_srt_file, updated_subs), (orig_srt_file, updated_orig)):
                if available[path]:
                    blocks = [f"{cue['index']}\n{cue['start_str']} --> {cue['end_str']}\n{cue['text']}\n" for cue in cues]
                    # An empty edit must clear old cues as well as return [].
                    atomic_write_text(path, "\n".join(blocks))
        except Exception as exc:
            logger.exception("Could not publish retimed Studio captions")
            raise HTTPException(status_code=500, detail="Video đã render nhưng không lưu được phụ đề; hãy thử áp dụng lại.") from exc
    _prog(93, "Đang cập nhật thumbnail...")

    # Tự động cập nhật thumbnail
    thumb_file = THUMBNAILS_DIR / f"{clean_stem}.jpg"
    try:
        cmd_th = [
            "ffmpeg", "-y", "-ss", "0.8",
            "-i", str(dest_final),
            "-frames:v", "1", "-q:v", "2",
            str(thumb_file)
        ]
        subprocess.run(cmd_th, capture_output=True, timeout=15)
        if job_dir.is_dir() and thumb_file.is_file():
            shutil.copy2(thumb_file, job_dir / "thumbnail.jpg")
    except Exception as _phase6_exc:
        logger.debug('Suppressed error in workflow_api._execute_apply_edits (str): %s', type(_phase6_exc).__name__, exc_info=False)

    stream_url = stream_file_url(dest_final, cache_bust=True)
    return {
        "status": "ok",
        "success": True,
        "message": f"Đã cắt và ghép {len(clips)} phân đoạn video chuẩn CapCut thành công!",
        "video_url": stream_url,
        "final_video_url": stream_url,
        "has_final": True,
        "total_clips": len(clips),
        "subtitles": updated_subs
    }


# =========================================================================
# FEATURE: CAPCUT-STYLE CUSTOM EXPORT & SRT DOWNLOAD
# =========================================================================

@router.get("/api/workflow/timeline/project")
async def api_get_timeline_project(
    stem: str = Query(...),
    source_version: Optional[str] = Query(default=None),
):
    """Đọc project autosave, khôi phục từ backup nếu primary bị hỏng."""
    stem = safe_stem(stem)
    clean_stem = artifact_stem(stem)
    try:
        data = await asyncio.to_thread(load_project, resolve_job_dir(stem), source_version=source_version)
    except ProjectValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if data is None:
        logger.warning("project %s (%s) không hợp lệ hoặc chưa có; bỏ qua khôi phục", clean_stem, source_version or "legacy")
        return {"exists": False, "revision": ""}
    return {
        "exists": True,
        "revision": await asyncio.to_thread(project_revision, data),
        "project": data,
        "saved_at": data.get("saved_at"),
        "source_duration": data.get("source_duration"),
        **({"source_version": data.get("source_version")} if data.get("source_version") else {}),
    }


@router.post("/api/workflow/timeline/project")
async def api_save_timeline_project(payload: Dict[str, Any] = Body(...)):
    """Validate and atomically save a timeline project with recoverable backup."""
    stem = (payload.get("stem") or "").strip()
    project = payload.get("project")
    source_version = payload.get("source_version")
    if not stem:
        raise HTTPException(status_code=400, detail="Thiếu mã nhận diện video (stem)")
    if not isinstance(project, dict) or not isinstance(project.get("tracks"), list) or not project["tracks"]:
        raise HTTPException(status_code=400, detail="Project không hợp lệ (thiếu tracks)")

    stem = safe_stem(stem)
    _assert_stem_not_in_active_pipeline(stem)
    job_dir = resolve_job_dir(stem)
    try:
        result = await asyncio.to_thread(
            save_project,
            job_dir,
            project,
            stem=stem,
            source_version=source_version,
            source_duration=payload.get("source_duration"),
            expected_revision=payload.get("expected_revision"),
        )
    except ProjectConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ProjectValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        logger.exception("Không thể lưu project %s", stem)
        raise HTTPException(status_code=500, detail="Không thể lưu project an toàn") from exc
    response = {
        "status": "ok",
        "saved": True,
        "path": result["path"],
        "saved_at": result["saved_at"],
        "revision": result["revision"],
        "source_duration": result["project"].get("source_duration"),
    }
    if result.get("source_version"):
        response["source_version"] = result["source_version"]
    return response


def _build_waveform_sync(stem: str, version: str, buckets: int) -> Dict[str, Any]:
    """
    P5: dải biên độ (waveform peaks) của audio video cho track timeline.
    Bóc PCM 8kHz mono bằng ffmpeg, lấy max theo bucket, cache tại
    workspace/<stem>/waveform_<version>.json (theo mtime + size file nguồn).
    """
    stem = safe_stem(stem, field="stem")
    version = safe_version(version)
    clean_stem = artifact_stem(stem)
    n_buckets = max(200, min(4000, int(buckets or 1600)))

    job_dir = resolve_job_dir(stem)
    src_file = None
    if version != "raw":
        cand_final = job_dir / f"final_{stem}.mp4"
        if cand_final.is_file() and _valid_final_video(cand_final):
            src_file = cand_final
    if src_file is None:
        for cand in (INPUT_DIR / f"{stem}.mp4", DOWNLOADS_DIR / f"{stem}.mp4"):
            if cand.is_file():
                src_file = cand
                break
    if src_file is None:
        return {"exists": False}

    cache_file = job_dir / f"waveform_{version}.json"
    st = src_file.stat()
    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            requested = cached.get("requested_buckets", cached.get("buckets"))
            if (cached.get("mtime") == st.st_mtime and cached.get("size") == st.st_size
                    and requested == n_buckets and isinstance(cached.get("peaks"), list)):
                return {"exists": True, "cached": True, "duration": cached.get("duration"),
                        "peaks": cached.get("peaks"), "buckets": n_buckets}
        except Exception as _phase6_exc:
            logger.debug('Suppressed error in workflow_api._build_waveform_sync (json.loads): %s', type(_phase6_exc).__name__, exc_info=False)

    cmd = ["ffmpeg", "-v", "error", "-i", str(src_file), "-map", "0:a:0",
           "-ac", "1", "-ar", "8000", "-f", "s16le", "-"]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=120)
    except Exception as e:
        logger.warning(f"Waveform: ffmpeg fail cho {clean_stem}: {e}")
        return {"exists": False}
    if res.returncode != 0 or not res.stdout:
        return {"exists": False}

    samples = np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    duration = len(samples) / 8000.0
    if duration <= 0:
        return {"exists": False}
    n = min(n_buckets, max(1, int(duration * 20)))
    pad = (-len(samples)) % n
    if pad:
        samples = np.concatenate([samples, np.zeros(pad, dtype=np.float32)])
    peaks = np.abs(samples.reshape(n, -1)).max(axis=1)
    peaks = np.maximum(peaks, 1e-6)
    mx = float(peaks.max())
    peaks = (peaks / (mx if mx > 0 else 1.0)).round(4).tolist()

    payload = {"mtime": st.st_mtime, "size": st.st_size, "buckets": n,
               "requested_buckets": n_buckets,
               "duration": round(duration, 3), "peaks": peaks}
    try:
        atomic_write_text(cache_file, json.dumps(payload))
    except Exception as _phase6_exc:
        logger.debug('Suppressed error in workflow_api._build_waveform_sync (atomic_write_text): %s', type(_phase6_exc).__name__, exc_info=False)
    return {"exists": True, "cached": False, "duration": round(duration, 3), "peaks": peaks, "buckets": n}


@router.get("/api/workflow/audio/waveform")
async def api_audio_waveform(stem: str = Query(...), version: str = Query("final"), buckets: int = Query(1600)):
    """Trả waveform peaks; phần ffmpeg/numpy chạy trong thread để không chặn HTTP."""
    return await asyncio.to_thread(_build_waveform_sync, stem, version, buckets)


# =========================================================================
# FEATURE: LỌC ÂM THANH NHÂN VẬT GỐC CHUẨN CAPCUT (BS-ROFORMER / DEMUCS)
# =========================================================================
_vocal_separation_tasks: Dict[str, Dict[str, Any]] = {}
_vocal_separation_lock = threading.Lock()


def _run_vocal_separation_worker(stem: str) -> None:
    task = _vocal_separation_tasks.get(stem)
    if not task:
        return
    stem = safe_stem(stem)
    job_dir = resolve_job_dir(stem)
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        task["status"] = "running"
        task["progress"] = 15
        task["message"] = "Đang kiểm tra âm thanh gốc..."

        # 1. Tìm hoặc trích xuất original.wav chất lượng cao
        orig_wav = job_dir / "original.wav"
        if not orig_wav.is_file():
            raw_v = _manual_resolve_raw_video(stem, job_dir)
            if not raw_v or not raw_v.is_file():
                task["status"] = "error"
                task["message"] = "Không tìm thấy video gốc để trích xuất âm thanh"
                return
            task["message"] = "Đang trích xuất âm thanh chất lượng cao từ video..."
            try:
                from video_utils import extract_audio_from_video
                ok_ext = extract_audio_from_video(str(raw_v), str(orig_wav))
            except Exception as e_ext:
                logger.warning(f"Lỗi extract_audio_from_video: {e_ext}")
                ok_ext = False
            if not ok_ext or not orig_wav.is_file():
                task["status"] = "error"
                task["message"] = "Trích xuất âm thanh từ video thất bại"
                return

        task["progress"] = 25
        task["message"] = "Chờ hàng đợi GPU rảnh để tách âm BS-RoFormer..."

        from video_utils import separate_vocals_demucs
        from contextlib import nullcontext
        try:
            from v1_gpu_gatekeeper import gpu_gatekeeper
            gpu_ctx = gpu_gatekeeper("studio_vocal_sep")
        except Exception:
            gpu_ctx = nullcontext()

        with gpu_ctx:
            task["progress"] = 40
            task["message"] = "Đang lọc âm thanh bằng BS-RoFormer AI (SDR 12.97dB)..."
            try:
                v_path, bg_path = separate_vocals_demucs(str(orig_wav), str(job_dir), separation_mode="roformer")
            except TypeError as exc:
                if "separation_mode" not in str(exc):
                    raise
                v_path, bg_path = separate_vocals_demucs(str(orig_wav), str(job_dir))

        inst_f, voc_f = _find_vocal_files(job_dir)
        if inst_f and inst_f.is_file():
            task["status"] = "completed"
            task["progress"] = 100
            task["has_separated"] = bool(inst_f and voc_f and voc_f.is_file())
            task["has_instrumental"] = True
            task["has_vocals"] = bool(voc_f and voc_f.is_file())
            task["message"] = "Tách âm thanh hoàn tất!"
            task["instrumental_url"] = stream_file_url(inst_f, cache_bust=True)
            task["vocals_url"] = stream_file_url(voc_f, cache_bust=True) if (voc_f and voc_f.is_file()) else ""
            task["instrumental_path"] = str(inst_f)
            task["vocals_path"] = str(voc_f) if (voc_f and voc_f.is_file()) else ""
            logger.info(f"Vocal separation completed for {stem}: inst={inst_f.name}, voc={voc_f.name if voc_f else 'None'}")
        else:
            task["status"] = "error"
            task["message"] = "Không tìm thấy file kết quả sau khi tách âm"
    except Exception as e:
        logger.exception(f"Lỗi khi tách âm thanh AI cho {stem}: {e}")
        task["status"] = "error"
        task["message"] = f"Lỗi tách âm: {str(e)}"


@router.get("/api/workflow/audio/vocal-status")
async def api_get_vocal_status(stem: str = Query(...)):
    stem = safe_stem(stem)
    job_dir = resolve_job_dir(stem)
    inst_f, voc_f = _find_vocal_files(job_dir) if job_dir.is_dir() else (None, None)

    task = _vocal_separation_tasks.get(stem)
    if inst_f and voc_f and inst_f.is_file() and voc_f.is_file():
        return {
            "has_separated": True,
            "has_instrumental": True,
            "has_vocals": True,
            "instrumental_url": stream_file_url(inst_f, cache_bust=True),
            "vocals_url": stream_file_url(voc_f, cache_bust=True),
            "status": "completed",
            "progress": 100,
            "message": "Đã có sẵn file tách âm BS-RoFormer"
        }
    if task and task.get("status") == "running":
        return {
            "has_separated": False,
            "has_instrumental": bool(inst_f and inst_f.is_file()),
            "has_vocals": bool(voc_f and voc_f.is_file()),
            "status": task.get("status", "running"),
            "progress": task.get("progress", 0),
            "message": task.get("message", ""),
            "instrumental_url": stream_file_url(inst_f, cache_bust=True) if (inst_f and inst_f.is_file()) else task.get("instrumental_url", ""),
            "vocals_url": stream_file_url(voc_f, cache_bust=True) if (voc_f and voc_f.is_file()) else task.get("vocals_url", "")
        }
    if inst_f and inst_f.is_file():
        return {
            "has_separated": False,
            "has_instrumental": True,
            "has_vocals": False,
            "instrumental_url": stream_file_url(inst_f, cache_bust=True),
            "vocals_url": "",
            "status": "partial",
            "progress": 100,
            "message": "Đã có sẵn nhạc nền tách lời (no_vocals)"
        }
    if task:
        return {
            "has_separated": False,
            "has_instrumental": False,
            "has_vocals": False,
            "status": task.get("status", "running"),
            "progress": task.get("progress", 0),
            "message": task.get("message", ""),
            "instrumental_url": task.get("instrumental_url", ""),
            "vocals_url": task.get("vocals_url", "")
        }
    return {
        "has_separated": False,
        "has_instrumental": False,
        "has_vocals": False,
        "status": "none",
        "progress": 0,
        "message": "Chưa tách âm thanh"
    }


@router.post("/api/workflow/audio/separate-vocals")
async def api_trigger_separate_vocals(payload: Dict[str, Any] = Body(...)):
    stem = safe_stem(payload.get("stem"))
    _assert_stem_not_in_active_pipeline(stem)
    job_dir = resolve_job_dir(stem)

    inst_f, voc_f = _find_vocal_files(job_dir) if job_dir.is_dir() else (None, None)
    if inst_f and voc_f and inst_f.is_file() and voc_f.is_file():
        return {
            "status": "completed",
            "progress": 100,
            "has_separated": True,
            "message": "Đã có sẵn file tách âm",
            "instrumental_url": stream_file_url(inst_f, cache_bust=True),
            "vocals_url": stream_file_url(voc_f, cache_bust=True)
        }

    with _vocal_separation_lock:
        existing = _vocal_separation_tasks.get(stem)
        if existing and existing.get("status") == "running":
            return {
                "status": "running",
                "progress": existing.get("progress", 20),
                "message": existing.get("message", "Đang tách...")
            }

        _vocal_separation_tasks[stem] = {
            "status": "running",
            "progress": 10,
            "message": "Bắt đầu tiến trình tách âm...",
            "started_at": time.time()
        }
        t = threading.Thread(target=_run_vocal_separation_worker, args=(stem,), daemon=True)
        t.start()

    return {
        "status": "started",
        "progress": 10,
        "message": "Đã khởi động tiến trình tách âm BS-RoFormer AI trên GPU"
    }


@router.get("/api/workflow/audio/separate-status")
async def api_get_separate_status(stem: str = Query(...)):
    stem = safe_stem(stem)
    job_dir = resolve_job_dir(stem)
    inst_f, voc_f = _find_vocal_files(job_dir) if job_dir.is_dir() else (None, None)
    if inst_f and voc_f and inst_f.is_file() and voc_f.is_file():
        return {
            "status": "completed",
            "progress": 100,
            "has_separated": True,
            "instrumental_url": stream_file_url(inst_f, cache_bust=True),
            "vocals_url": stream_file_url(voc_f, cache_bust=True),
            "message": "Tách âm hoàn tất!"
        }
    task = _vocal_separation_tasks.get(stem)
    if task:
        return task
    return {"status": "none", "progress": 0, "message": "Không có tác vụ nào"}


# =========================================================================
# P6.3: RENDER NỀN CHO APPLY-EDITS (job + tiến độ + huỷ + hàng đợi GPU 1 luồng)
# =========================================================================
_TIMELINE_RENDER_JOBS: Dict[str, Dict[str, Any]] = {}
_TIMELINE_RENDER_LOCK = threading.Lock()
_TIMELINE_RENDER_ACTIVE_STEMS: Dict[str, str] = {}
_TIMELINE_RENDER_SEM = threading.Semaphore(1)  # GPU RTX 4050 chỉ render 1 job cùng lúc


def _reserve_timeline_render_stem(stem: str, owner: str) -> None:
    with _TIMELINE_RENDER_LOCK:
        current = _TIMELINE_RENDER_ACTIVE_STEMS.get(stem)
        if current is not None:
            raise HTTPException(status_code=409, detail="Video này đang được render trong Studio.")
        _TIMELINE_RENDER_ACTIVE_STEMS[stem] = owner


def _release_timeline_render_stem(stem: str, owner: str) -> None:
    with _TIMELINE_RENDER_LOCK:
        if _TIMELINE_RENDER_ACTIVE_STEMS.get(stem) == owner:
            _TIMELINE_RENDER_ACTIVE_STEMS.pop(stem, None)


def _timeline_render_worker(job_id: str, payload: Dict[str, Any]) -> None:
    job = _TIMELINE_RENDER_JOBS.get(job_id)
    if job is None:
        return
    job_lock = job.setdefault("_lock", threading.RLock())

    def report_progress(frac: float) -> None:
        with job_lock:
            if job.get("status") == "running" and not job.get("cancel_requested"):
                job.update({
                    "progress": 20 + int(max(0.0, min(1.0, frac)) * 60),
                    "stage": "Đang render FFmpeg (GPU)...",
                })

    def report_stage(pct: int, msg: str) -> None:
        with job_lock:
            if job.get("status") == "running" and not job.get("cancel_requested"):
                job.update({"progress": int(pct), "stage": msg})

    job_ctl: Dict[str, Any] = {
        "cancelled": False,
        "proc": None,
        "total_dur": 0.0,
        "_lock": job_lock,
        "progress": report_progress,
        "stage_cb": report_stage,
    }
    with job_lock:
        # A cancel can arrive after Thread.start but before this worker runs.
        if job.get("status") != "queued" or job.get("cancel_requested"):
            job.update({"status": "cancelled", "stage": "Đã huỷ", "progress": 0})
            job.setdefault("finished_at", time.time())
            _release_timeline_render_stem(str(job.get("stem") or ""), job_id)
            return
        job["job_ctl"] = job_ctl

    try:
        with _TIMELINE_RENDER_SEM:
            with job_lock:
                if job_ctl["cancelled"] or job.get("cancel_requested") or job.get("status") != "queued":
                    job.update({"status": "cancelled", "stage": "Đã huỷ", "progress": 0})
                    return
                job.update({"status": "running", "progress": 5, "stage": "Chuẩn bị..."})
            try:
                result = _execute_apply_edits(payload, job_ctl=job_ctl)
                with job_lock:
                    if job_ctl.get("cancelled") and not job_ctl.get("committed"):
                        job.update({"status": "cancelled", "stage": "Đã huỷ", "progress": 0})
                    else:
                        job.update({"status": "done", "progress": 100, "stage": "Hoàn tất", "result": result})
            except HTTPException as e:
                with job_lock:
                    cancelled = bool(job_ctl.get("cancelled") and not job_ctl.get("committed"))
                    job.update({
                        "status": "cancelled" if cancelled else "error",
                        "stage": "Đã huỷ" if cancelled else str(e.detail)[:200],
                        "error": None if cancelled else str(e.detail),
                    })
            except Exception as e:
                with job_lock:
                    cancelled = bool(job_ctl.get("cancelled") and not job_ctl.get("committed"))
                    if not cancelled:
                        logger.exception("Timeline render job lỗi")
                    job.update({
                        "status": "cancelled" if cancelled else "error",
                        "stage": "Đã huỷ" if cancelled else str(e)[:200],
                        "error": None if cancelled else str(e),
                    })
    finally:
        with job_lock:
            if job.get("status") in ("done", "error", "cancelled"):
                job.setdefault("finished_at", time.time())
        _release_timeline_render_stem(str(job.get("stem") or ""), job_id)


@router.post("/api/workflow/timeline/apply-edits-async")
async def api_apply_timeline_edits_async(payload: Dict[str, Any] = Body(...)):
    """P6.3: tạo job render nền (hàng đợi GPU 1 luồng), trả job_id ngay để client poll tiến độ."""
    stem = safe_stem(payload.get("stem"))
    if not isinstance(payload.get("clips"), list) or not payload.get("clips"):
        raise HTTPException(status_code=400, detail="Payload render nền không hợp lệ (thiếu clips)")
    import uuid as _uuid

    job_id = _uuid.uuid4().hex[:12]
    _reserve_timeline_render_stem(stem, job_id)
    now = time.time()
    job: Dict[str, Any] = {
        "status": "queued", "progress": 0, "stage": "Trong hàng đợi GPU...",
        "created_at": now, "stem": stem, "cancel_requested": False,
    }
    with _TIMELINE_RENDER_LOCK:
        # Remove only expired terminal jobs; never orphan a queued or running worker.
        for k, value in list(_TIMELINE_RENDER_JOBS.items()):
            if value.get("status") in ("done", "error", "cancelled") and now - value.get("finished_at", value.get("created_at", now)) > 1800:
                _TIMELINE_RENDER_JOBS.pop(k, None)
        _TIMELINE_RENDER_JOBS[job_id] = job
    try:
        threading.Thread(target=_timeline_render_worker, args=(job_id, payload), daemon=True).start()
    except RuntimeError as exc:
        with _TIMELINE_RENDER_LOCK:
            _TIMELINE_RENDER_JOBS.pop(job_id, None)
        _release_timeline_render_stem(stem, job_id)
        raise HTTPException(status_code=503, detail="Chưa thể khởi chạy tác vụ render. Vui lòng thử lại.") from exc
    return {"status": "ok", "job_id": job_id}


@router.get("/api/workflow/timeline/render-status")
async def api_timeline_render_status(job_id: str = Query(...)):
    with _TIMELINE_RENDER_LOCK:
        job = _TIMELINE_RENDER_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Không tìm thấy job render")
        return {
            "status": job.get("status"),
            "progress": job.get("progress", 0),
            "stage": job.get("stage", ""),
            "result": job.get("result"),
        }


@router.post("/api/workflow/timeline/render-cancel")
async def api_timeline_render_cancel(payload: Dict[str, Any] = Body(...)):
    """P6.3: request cancellation and kill the registered FFmpeg process safely."""
    job_id = str((payload or {}).get("job_id") or "")
    job = _TIMELINE_RENDER_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Không tìm thấy job render")
    job_lock = job.setdefault("_lock", threading.RLock())
    proc = None
    release_queued_stem = False
    with job_lock:
        status = job.get("status")
        if status in ("done", "error", "cancelled"):
            return {"status": "ok", "cancelled": status == "cancelled", "job_status": status}
        ctl = job.get("job_ctl")
        if ctl and ctl.get("committed"):
            return {"status": "ok", "cancelled": False, "job_status": status}
        job["cancel_requested"] = True
        if ctl is not None:
            ctl["cancelled"] = True
            proc = ctl.get("proc")
        queued = status == "queued"
        job.update({
            "status": "cancelled" if queued else "cancelling",
            "stage": "Đã huỷ" if queued else "Đang dừng render...",
            "progress": 0 if queued else job.get("progress", 0),
        })
        release_queued_stem = queued
        if queued:
            job["finished_at"] = time.time()
        stem = str(job.get("stem") or "")
    if proc is not None:
        try:
            proc.kill()
        except OSError:
            logger.debug("Tiến trình render đã dừng", exc_info=False)
    if release_queued_stem:
        _release_timeline_render_stem(stem, job_id)
    return {"status": "ok", "cancelled": True}


# =========================================================================
# P7: TÍCH HỢP CONCAT (jub0t/concat — AGPL-3.0, CHỈ gọi như tiến trình ngoài)
# =========================================================================

CONCAT_EXE_CANDIDATES = [
    Path(r"C:\tool v1\bin\concat\app\PFiles64\Concat\concat.exe"),
]


def _find_concat_exe() -> Optional[Path]:
    for p in CONCAT_EXE_CANDIDATES:
        if p.is_file():
            return p
    return None


@router.post("/api/workflow/concat/open")
async def api_concat_open(payload: Dict[str, Any] = Body(...)):
    """
    P7: mở Concat với thư mục project của video (tiến trình ngoài, detached).
    AGPL: chỉ thực thi nhị phân, không nhúng/sao chép mã nguồn Concat.
    """
    stem = safe_stem(payload.get("stem"))
    exe = _find_concat_exe()
    if not exe:
        raise HTTPException(status_code=404, detail="Không tìm thấy concat.exe (bin/concat/app/PFiles64/Concat/concat.exe)")
    job_dir = resolve_job_dir(stem)
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.Popen(
            [str(exe), "--project", str(job_dir)],
            cwd=str(job_dir),
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Không mở được Concat: {e}")
    return {"status": "ok", "pid": proc.pid, "project_dir": str(job_dir)}


def _require_studio_upload_request(request: Request) -> None:
    """Require the same local token and dashboard marker as other input routes."""
    headers = request.headers
    origin = headers.get("origin")
    if headers.get("X-Dashboard-Input") != "1" or origin not in (None, "http://127.0.0.1:8088", "http://localhost:8088"):
        raise HTTPException(status_code=403, detail="Yêu cầu không hợp lệ")
    provided = headers.get("X-Local-Control-Token", "")
    expected = get_current_control_token()
    if not expected or not provided or not secrets.compare_digest(str(provided), str(expected)):
        raise HTTPException(status_code=403, detail="Yêu cầu thiếu hoặc sai X-Local-Control-Token")


@router.post("/api/workflow/import")
async def api_workflow_import(request: Request, file: UploadFile = File(...)):
    """Stream a browser upload, verify it, normalize it and publish atomically."""
    _require_studio_upload_request(request)
    try:
        result = await import_uploaded_video(file, INPUT_DIR, prefix="studio")
    except MediaImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    path = result["path"]
    return {
        "status": "ok",
        "stem": result["stem"],
        "filename": result["filename"],
        "size_mb": result["size_mb"],
        "size_bytes": result["size_bytes"],
        "duration_s": result.get("duration_s"),
        "raw_video_url": stream_file_url(path),
        "video_url": stream_file_url(path),
    }


@router.post("/api/workflow/concat/import")
async def api_concat_import(request: Request, stem: str = Form(...), file: UploadFile = File(...)):
    """
    P7: nhập file video xuất từ Concat vào THƯ VIỆN (INPUT_DIR) như một video phôi mới,
    để chạy lại pipeline / chỉnh sửa tiếp trong Studio.

    Uses the same bounded staging and validation as the canonical Studio import.
    """
    _require_studio_upload_request(request)
    stem_clean = artifact_stem(safe_stem(stem, field="stem"))
    try:
        result = await import_uploaded_video(file, INPUT_DIR, stem_hint=stem_clean, prefix="concat")
    except MediaImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {
        "status": "ok",
        "stem": result["stem"],
        "filename": result["filename"],
        "size_mb": result["size_mb"],
        "size_bytes": result["size_bytes"],
    }


# =========================================================================
# P6.2: PROXY 540p CHO PREVIEW MƯỢT + PRESET KHUNG XUẤT
# =========================================================================
_PROXY_GENERATING: set = set()


def _resolve_timeline_source_video(stem: str, version: str) -> Optional[Path]:
    """Chọn file nguồn theo phiên bản: final (mặc định) hoặc raw (phôi)."""
    stem = safe_stem(stem, field="stem")
    version = safe_version(version)
    job_dir = resolve_job_dir(stem)
    if version != "raw":
        cand_final = job_dir / f"final_{stem}.mp4"
        has_tl_manifest = (job_dir / "studio_timeline_render.json").is_file()
        if cand_final.is_file() and _valid_video_file(cand_final, require_audio=not has_tl_manifest):
            return cand_final
        delivered = _find_delivered_dubbed_video(stem)
        if delivered:
            return delivered
    for cand in (INPUT_DIR / f"{stem}.mp4", DOWNLOADS_DIR / f"{stem}.mp4"):
        if cand.is_file():
            return cand
    return None


def _proxy_path_for(stem: str, version: str) -> Path:
    return resolve_job_dir(stem) / f"proxy_{safe_version(version)}.mp4"


def _assert_stem_not_in_active_pipeline(stem: str) -> None:
    """
    Chặn ghi đè vào thư mục job_dir của đúng video đang được Tool V1 (telegram_bot / batch worker / handoff)
    xử lý trực tiếp, đảm bảo Studio Quy Trình không bao giờ gây xung đột file với pipeline chính.
    """
    if not stem:
        return
    try:
        import handoff_api
        if handoff_api.is_stem_active(stem):
            raise HTTPException(
                status_code=409,
                detail=f"Video '{stem}' đang được Tool V1 handoff xử lý — vui lòng chờ chạy xong rồi chỉnh sửa!",
            )
    except HTTPException:
        raise
    except Exception:
        pass
    try:
        st = job_tracker.get_status(strict=False)
        if not isinstance(st, dict):
            return
        active_names = []
        if st.get("active") and st.get("video_name"):
            active_names.append(str(st["video_name"]))
        workers = st.get("workers")
        if isinstance(workers, dict):
            for w in workers.values():
                if isinstance(w, dict) and w.get("active") and w.get("video_name"):
                    active_names.append(str(w["video_name"]))
        if not active_names:
            return
        target_clean = artifact_stem(stem)
        for vname in active_names:
            v_stem = Path(vname).stem
            if not v_stem:
                continue
            if v_stem == stem or (target_clean and artifact_stem(v_stem) == target_clean):
                raise HTTPException(
                    status_code=409,
                    detail=f"Video '{stem}' đang được Tool V1 xử lý trực tiếp — vui lòng chờ chạy xong rồi chỉnh sửa!",
                )
    except HTTPException:
        raise
    except Exception:
        pass


def _is_gpu_busy_with_pipeline() -> bool:
    """Kiểm tra nhanh xem pipeline chính đang chạy hoặc VRAM đang cao để proxy nhường GPU."""
    try:
        st = job_tracker.get_status(strict=False)
        if isinstance(st, dict):
            if st.get("active"):
                return True
            workers = st.get("workers")
            if isinstance(workers, dict) and any(isinstance(w, dict) and w.get("active") for w in workers.values()):
                return True
    except Exception:
        pass
    try:
        from v1_vram_monitor import is_vram_safe_for_gpu_step
        if not is_vram_safe_for_gpu_step(min_free_mb=1400.0):
            return True
    except Exception:
        pass
    return False


def _proxy_generate_worker(src_path: Path, proxy_path: Path, key: str) -> None:
    try:
        # đuôi .mp4 để ffmpeg đo được muxer (file .mp4.tmp sẽ lỗi "Invalid argument")
        tmp = proxy_path.parent / ("tmp_" + proxy_path.name)
        tmp.unlink(missing_ok=True)
        # Khi Tool V1 đang xử lý video hoặc VRAM thấp, nhường 100% GPU cho pipeline chính và tạo proxy 540p bằng CPU
        def build_proxy_command(encoder_args):
            is_nvenc = encoder_args[0] == "h264_nvenc"
            return [
                "ffmpeg", "-y", "-v", "error",
            ] + (["-hwaccel", "cuda"] if is_nvenc else []) + [
                "-i", str(src_path),
                "-vf",
                "scale='min(540,iw)':-2,format=yuv420p" if is_nvenc else "scale='min(540,iw)':-2",
                "-c:v",
            ] + encoder_args + [
                "-c:a", "copy", "-movflags", "+faststart", str(tmp),
            ]

        def proxy_encode_ok(result):
            encoder = result.args[result.args.index("-c:v") + 1]
            return (
                (encoder != "h264_nvenc" or result.returncode == 0)
                and tmp.is_file()
                and tmp.stat().st_size > 1_000
            )

        success, _ = run_with_encoder_fallback(
            build_proxy_command,
            ["h264_nvenc", "-preset", "p1", "-rc", "vbr", "-cq", "28"],
            ["libx264", "-preset", "veryfast", "-crf", "28"],
            run=lambda command: subprocess.run(
                command, capture_output=True,
                timeout=300 if "h264_nvenc" in command else 600,
            ),
            ok=proxy_encode_ok,
            before_fallback=lambda: tmp.unlink(missing_ok=True),
            skip_nvenc=_is_gpu_busy_with_pipeline(),
        )
        if success and tmp.is_file() and tmp.stat().st_size > 1_000:
            proxy_path.unlink(missing_ok=True)
            tmp.rename(proxy_path)
        else:
            tmp.unlink(missing_ok=True)
    except Exception as e:
        logger.warning(f"Proxy generate fail cho {proxy_path.name}: {e}")
    finally:
        _PROXY_GENERATING.discard(key)


@router.post("/api/workflow/proxy/generate")
async def api_proxy_generate(payload: Dict[str, Any] = Body(...)):
    """
    P6.2: tạo proxy 540p nền cho preview mượt (không chặn request).
    Trả {ready: true, url} nếu proxy đã có và mới hơn nguồn; ngược lại khởi tạo
    thread generate và trả {ready: false, started: true}.
    """
    stem = safe_stem(payload.get("stem"), field="stem")
    _assert_stem_not_in_active_pipeline(stem)
    version = safe_version(payload.get("version") or "final")
    src = _resolve_timeline_source_video(stem, version)
    if not src:
        raise HTTPException(status_code=404, detail="Không tìm thấy video nguồn")
    proxy_path = _proxy_path_for(stem, version)
    url = stream_file_url(proxy_path, cache_bust=True)
    if _proxy_is_fresh(proxy_path, src):
        return {"ready": True, "url": url}
    key = f"{stem}|{version}"
    if key not in _PROXY_GENERATING:
        _PROXY_GENERATING.add(key)
        proxy_path.parent.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=_proxy_generate_worker, args=(src, proxy_path, key), daemon=True).start()
    return {"ready": False, "started": True, "url": url}


@router.get("/api/workflow/proxy/status")
async def api_proxy_status(stem: str = Query(...), version: str = Query("final")):
    stem = safe_stem(stem, field="stem")
    version = safe_version(version)
    src = _resolve_timeline_source_video(stem, version)
    if not src:
        return {"ready": False, "exists": False}
    proxy_path = _proxy_path_for(stem, version)
    if _proxy_is_fresh(proxy_path, src):
        return {"ready": True, "exists": True,
                "url": stream_file_url(proxy_path, cache_bust=True)}
    return {"ready": False, "exists": proxy_path.is_file(), "generating": f"{stem}|{version}" in _PROXY_GENERATING}


@router.post("/api/workflow/timeline/detect-silences")
async def api_timeline_detect_silences(payload: Dict[str, Any] = Body(...)):
    """
    Phát hiện các khoảng lặng trong video bằng FFmpeg silencedetect để tự động cắt bỏ khoảng trống (Auto-Cut Silence).
    Hỗ trợ tùy chỉnh ngưỡng noise_db / min_silence_sec / padding_sec và chế độ preview trước khi ghi đè timeline.
    """
    stem = safe_stem(payload.get("stem"), field="stem video")
    version = safe_version(payload.get("version") or "final")

    def _finite_float(key: str, default: float, lo: float, hi: float) -> float:
        raw = payload.get(key, default)
        if isinstance(raw, bool):
            raise HTTPException(status_code=400, detail=f"Tham số {key} không hợp lệ")
        try:
            val = float(default if raw is None or raw == "" else raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(status_code=400, detail=f"Tham số {key} phải là số hợp lệ") from exc
        if not math.isfinite(val):
            raise HTTPException(status_code=400, detail=f"Tham số {key} phải là số hữu hạn")
        return max(lo, min(hi, val))

    min_silence_sec = _finite_float("min_silence_sec", 0.65, 0.25, 5.0)
    noise_db = _finite_float("noise_db", -35.0, -60.0, -15.0)
    padding_sec = _finite_float("padding_sec", 0.08, 0.0, 0.3)
    preview = bool(payload.get("preview", False))

    src = _resolve_timeline_source_video(stem, version)
    if not src or not src.is_file():
        raise HTTPException(status_code=404, detail="Không tìm thấy video nguồn để phân tích khoảng lặng")

    def _run_silence_detect() -> Dict[str, Any]:
        # Lấy tổng thời lượng video & kiểm tra có stream audio không
        total_dur = 0.0
        has_audio_stream = True
        try:
            pr = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:format=duration", "-of", "json", str(src)],
                capture_output=True, text=True, timeout=15,
            )
            if pr.returncode == 0 and pr.stdout.strip():
                pdata = json.loads(pr.stdout)
                raw_d = (pdata.get("format") or {}).get("duration")
                if raw_d is not None:
                    total_dur = float(raw_d)
                streams = pdata.get("streams") or []
                if streams:
                    has_audio_stream = any(s.get("codec_type") == "audio" for s in streams)
        except Exception as _phase6_exc:
            logger.debug('Suppressed error in workflow_api._run_silence_detect (subprocess.run): %s', type(_phase6_exc).__name__, exc_info=False)

        if not has_audio_stream:
            return {
                "status": "ok",
                "preview": preview,
                "noise_db": noise_db,
                "min_silence_sec": min_silence_sec,
                "padding_sec": padding_sec,
                "total_duration": round(total_dur, 3),
                "new_duration": round(total_dur, 3),
                "removed_seconds": 0.0,
                "silence_count": 0,
                "active_clip_count": 0,
                "all_silent": False,
                "has_audio": False,
                "silences": [],
                "active_clips": [],
                "message": "Video không có luồng âm thanh để phát hiện khoảng lặng.",
            }

        cmd = [
            "ffmpeg", "-hide_banner", "-nostats", "-i", str(src),
            "-af", f"silencedetect=noise={noise_db:.1f}dB:d={min_silence_sec:.2f}",
            "-f", "null", "-",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        stderr = res.stderr or ""
        # Parse start/end events sequentially (including negative AAC priming timestamps like -0.0001)
        # so silence intervals never shift out of alignment.
        raw_pairs: List[Tuple[float, float]] = []
        open_start: Optional[float] = None
        max_seen_end = 0.0
        for m in re.finditer(r"silence_(start|end):\s*(-?[0-9]+(?:\.[0-9]+)?)", stderr):
            ev_kind = m.group(1)
            ev_val = max(0.0, float(m.group(2)))
            if ev_kind == "start":
                open_start = ev_val
            else:
                max_seen_end = max(max_seen_end, ev_val)
                s_start = open_start if open_start is not None else 0.0
                raw_pairs.append((s_start, ev_val))
                open_start = None
        if total_dur <= 0 and max_seen_end > 0:
            total_dur = max_seen_end + 1.0
        if open_start is not None and total_dur > open_start:
            raw_pairs.append((open_start, total_dur))

        silences = []
        for s_val, e_val in raw_pairs:
            eff_s = min(e_val, s_val + padding_sec)
            eff_e = max(eff_s, e_val - padding_sec)
            if eff_e - eff_s >= min_silence_sec * 0.7:
                silences.append({
                    "start": round(eff_s, 3),
                    "end": round(eff_e, 3),
                    "duration": round(eff_e - eff_s, 3),
                })

        active_clips = []
        cursor = 0.0
        at_acc = 0.0
        clip_idx = 1
        for sil in silences:
            if sil["start"] - cursor >= 0.15:
                c_start = round(cursor, 3)
                c_end = round(sil["start"], 3)
                c_dur = round(c_end - c_start, 3)
                active_clips.append({
                    "id": f"clip_speech_{int(time.time())}_{clip_idx}",
                    "start": c_start,
                    "end": c_end,
                    "at": round(at_acc, 3),
                    "duration": c_dur,
                })
                at_acc += c_dur
                clip_idx += 1
            cursor = max(cursor, sil["end"])

        if total_dur > 0 and (total_dur - cursor) >= 0.15:
            c_start = round(cursor, 3)
            c_end = round(total_dur, 3)
            c_dur = round(c_end - c_start, 3)
            active_clips.append({
                "id": f"clip_speech_{int(time.time())}_{clip_idx}",
                "start": c_start,
                "end": c_end,
                "at": round(at_acc, 3),
                "duration": c_dur,
            })
            at_acc += c_dur

        removed_sec = round(sum(s["duration"] for s in silences), 2)
        all_silent = bool(total_dur > 0 and len(silences) > 0 and len(active_clips) == 0)
        return {
            "status": "ok",
            "preview": preview,
            "noise_db": noise_db,
            "min_silence_sec": min_silence_sec,
            "padding_sec": padding_sec,
            "total_duration": round(total_dur, 3),
            "new_duration": round(at_acc, 3),
            "removed_seconds": removed_sec,
            "silence_count": len(silences),
            "active_clip_count": len(active_clips),
            "all_silent": all_silent,
            "has_audio": True,
            "silences": silences,
            "active_clips": active_clips,
        }

    return await asyncio.to_thread(_run_silence_detect)


@router.get("/static/css/{fname}")
async def api_static_css(fname: str):
    if "/" in fname or "\\" in fname or ".." in fname or not fname.endswith(".css"):
        raise HTTPException(status_code=404, detail="File không hợp lệ")
    stylesheet = Path(__file__).resolve().parent / "static" / "css" / fname
    if not stylesheet.is_file():
        raise HTTPException(status_code=404, detail="Không tìm thấy file CSS")
    return FileResponse(stylesheet, media_type="text/css", headers={"Cache-Control": "no-cache"})


@router.get("/static/js/{fname}")
async def api_static_js(fname: str):
    """P6.4: phục vụ module JS tách từ workflow.html (chỉ .js, chặn traversal)."""
    if "/" in fname or "\\" in fname or ".." in fname or not fname.endswith(".js"):
        raise HTTPException(status_code=404, detail="File không hợp lệ")
    p = Path(__file__).resolve().parent / "static" / "js" / fname
    if not p.is_file():
        raise HTTPException(status_code=404, detail="Không tìm thấy file JS")
    # no-cache: browser luôn revalidate (etag) — chỉnh sửa module có hiệu lực ngay sau reload
    return FileResponse(p, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


# =========================================================================
# P9: MANUAL STUDIO PIPELINE — cho video thô vào → tạo sub Trung → dịch tại chỗ → sửa/hook → xuất
# =========================================================================
_MANUAL_JOBS: Dict[str, Dict[str, Any]] = {}
_MANUAL_JOBS_LOCK = threading.RLock()
_MANUAL_JOB_TTL = 1800
_MANUAL_JOB_ACTIVE_LIMIT = 16
_MANUAL_JOB_MAX_STORED = 128
_MANUAL_JOB_TERMINAL = frozenset({"done", "error", "cancelled"})
_MANUAL_TTS_MIX_BATCH_SIZE = 32


def _uses_local_gpu_tts(voice_source: str, voice_param: str = "") -> bool:
    """Kiểm tra giọng TTS có sử dụng mô hình GPU cục bộ (VieNeu / Vie-TTS) hay không."""
    src = (voice_source or "").strip().lower()
    if src in ("vieneu", "vie-tts"):
        return True
    try:
        from ai.vieneu_tts_service import uses_vieneu
        return bool(uses_vieneu(src, voice_param or ""))
    except Exception:
        return False


def _prune_manual_jobs_unlocked(now: float) -> None:
    expired = [
        key for key, value in _MANUAL_JOBS.items()
        if value.get("status") in _MANUAL_JOB_TERMINAL
        and now - value.get("finished_at", value.get("created_at", now)) > _MANUAL_JOB_TTL
    ]
    for key in expired:
        _MANUAL_JOBS.pop(key, None)

    if len(_MANUAL_JOBS) >= _MANUAL_JOB_MAX_STORED:
        terminal_items = sorted(
            (
                (value.get("finished_at", value.get("created_at", now)), key)
                for key, value in _MANUAL_JOBS.items()
                if value.get("status") in _MANUAL_JOB_TERMINAL
            ),
            key=lambda item: item[0],
        )
        excess = len(_MANUAL_JOBS) - _MANUAL_JOB_MAX_STORED + 1
        for _, key in terminal_items[:excess]:
            _MANUAL_JOBS.pop(key, None)


def _create_manual_job(kind: str, stem: str = "") -> str:
    now = time.time()
    job_id = uuid.uuid4().hex[:12]
    with _MANUAL_JOBS_LOCK:
        _prune_manual_jobs_unlocked(now)
        active_count = sum(
            1 for value in _MANUAL_JOBS.values()
            if value.get("status") not in _MANUAL_JOB_TERMINAL
        )
        if active_count >= _MANUAL_JOB_ACTIVE_LIMIT:
            raise HTTPException(
                status_code=429,
                detail="Hàng đợi tác vụ Studio đang đầy. Vui lòng chờ một tác vụ hoàn tất.",
            )
        _MANUAL_JOBS[job_id] = {
            "status": "queued",
            "progress": 0,
            "stage": "Trong hàng đợi...",
            "kind": kind,
            "stem": stem,
            "created_at": now,
        }
    return job_id


def _assemble_manual_tts_track(
    ok_cues: List[Any],
    tts_dir: Path,
    out_wav: Path,
    dur: float,
    *,
    batch_size: int = _MANUAL_TTS_MIX_BATCH_SIZE,
    stop_requested=None,
) -> None:
    """Lắp ráp manual_tts_track.wav theo lô để tránh vượt giới hạn dòng lệnh Windows và quá tải FFmpeg."""
    from batch_control import run

    if not ok_cues:
        raise ValueError("Không có câu TTS hợp lệ để lắp bản lồng")
    batch_size = max(2, int(batch_size))
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    dur = max(float(dur), 1.0)

    def _run_ffmpeg_mix(cmd: List[str], expected_out: Path) -> None:
        if stop_requested and stop_requested():
            raise RuntimeError("Đã hủy lắp bản lồng theo lệnh dừng")
        res = run(cmd, capture_output=True, text=True, timeout=300)
        if res.returncode != 0 or not expected_out.is_file():
            raise RuntimeError("FFmpeg lắp bản lồng thất bại: " + (res.stderr or "")[-200:])

    def _mix_cue_chunk(chunk: List[Any], dest: Path) -> None:
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo:d={dur:.3f}",
        ]
        fc_parts = [f"[0:a]aformat=sample_rates=44100:channel_layouts=stereo,atrim=0:{dur:.3f}[bed]"]
        amix_in = "[bed]"
        for k, cue in enumerate(chunk):
            idx_in = 1 + k
            ms = max(0, int(round(cue.start.total_seconds() * 1000)))
            cmd.extend(["-i", str(tts_dir / f"{cue.index}.mp3")])
            fc_parts.append(
                f"[{idx_in}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
                f"adelay={ms}:all=1[c{k}]"
            )
            amix_in += f"[c{k}]"
        fc_parts.append(f"{amix_in}amix=inputs={len(chunk) + 1}:normalize=0:duration=first[outa]")
        cmd.extend(["-filter_complex", ";".join(fc_parts), "-map", "[outa]", "-c:a", "pcm_s16le", str(dest)])
        _run_ffmpeg_mix(cmd, dest)

    def _merge_wavs(wavs: List[Path], dest: Path) -> None:
        cmd = ["ffmpeg", "-y", "-v", "error"]
        fc_parts = []
        amix_in = ""
        for idx, wav_path in enumerate(wavs):
            cmd.extend(["-i", str(wav_path)])
            fc_parts.append(f"[{idx}:a]aformat=sample_rates=44100:channel_layouts=stereo[w{idx}]")
            amix_in += f"[w{idx}]"
        fc_parts.append(f"{amix_in}amix=inputs={len(wavs)}:normalize=0:duration=first[outa]")
        cmd.extend(["-filter_complex", ";".join(fc_parts), "-map", "[outa]", "-c:a", "pcm_s16le", str(dest)])
        _run_ffmpeg_mix(cmd, dest)

    if len(ok_cues) <= batch_size:
        staged = out_wav.parent / f".tmp_{out_wav.stem}_{time.time_ns()}.wav"
        try:
            _mix_cue_chunk(ok_cues, staged)
            atomic_replace_file(staged, out_wav)
        finally:
            staged.unlink(missing_ok=True)
        return

    with tempfile.TemporaryDirectory(dir=out_wav.parent, prefix="_tts_mix_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        level_files: List[Path] = []
        for chunk_idx in range(0, len(ok_cues), batch_size):
            chunk = ok_cues[chunk_idx:chunk_idx + batch_size]
            chunk_wav = tmp_dir / f"chunk_{chunk_idx // batch_size}.wav"
            _mix_cue_chunk(chunk, chunk_wav)
            level_files.append(chunk_wav)

        level = 0
        while len(level_files) > 1:
            level += 1
            next_level: List[Path] = []
            consumed: List[Path] = []
            for group_idx in range(0, len(level_files), batch_size):
                group = level_files[group_idx:group_idx + batch_size]
                if len(group) == 1:
                    next_level.append(group[0])
                else:
                    merged_wav = tmp_dir / f"merge_l{level}_{group_idx // batch_size}.wav"
                    _merge_wavs(group, merged_wav)
                    next_level.append(merged_wav)
                    consumed.extend(group)
            for old_wav in consumed:
                old_wav.unlink(missing_ok=True)
            level_files = next_level

        staged = out_wav.parent / f".tmp_{out_wav.stem}_{time.time_ns()}.wav"
        try:
            os.replace(level_files[0], staged)
            atomic_replace_file(staged, out_wav)
        finally:
            staged.unlink(missing_ok=True)


class _ManualSegment:
    """Shim segment cho translate_subtitles: index/start(timedelta)/end/content.
    Copy attribute từ srt.Subtitle để tương thích mọi nhánh dịch (to_srt, compose...)."""

    def __init__(self, index: int, start_td, end_td, content: str):
        try:
            import srt as _srt_lib

            base = _srt_lib.Subtitle(index=index, start=start_td, end=end_td, content=content, proprietary=())
            self.__dict__.update(base.__dict__)
        except ImportError as _phase6_exc:
            logger.debug('Suppressed error in workflow_api.__init__ (_srt_lib.Subtitle): %s', type(_phase6_exc).__name__, exc_info=False)
        self.index = index
        self.start = start_td
        self.end = end_td
        self.content = content

    def to_srt(self, **kwargs) -> str:
        start_s = format_srt_timestamp(self.start.total_seconds())
        end_s = format_srt_timestamp(self.end.total_seconds())
        return f"{self.index}" + chr(10) + f"{start_s} --> {end_s}" + chr(10) + self.content + chr(10)

def _manual_resolve_raw_video(stem: str, job_dir: Optional[Path] = None) -> Optional[Path]:
    stem = safe_stem(stem)
    clean = artifact_stem(stem)
    raw_source_dirs = [
        INPUT_DIR,
        DOWNLOADS_DIR,
        Path("D:/workspace/downloads"),
        Path("C:/tool v1/workspace/downloads"),
        WORKSPACE / "downloads",
    ]
    seen = set()
    dirs = []
    for d in raw_source_dirs:
        try:
            resolved = d.resolve()
            if resolved not in seen and d.is_dir():
                seen.add(resolved)
                dirs.append(d)
        except Exception as _phase6_exc:
            logger.debug('Suppressed error in workflow_api._manual_resolve_raw_video (d.resolve): %s', type(_phase6_exc).__name__, exc_info=False)

    # 1. Khớp chính xác <stem>.<ext> hoặc <clean>.<ext> trong các thư mục phôi/downloads
    for d in dirs:
        for ext in (".mp4", ".mov", ".mkv", ".webm", ".avi"):
            p = d / f"{stem}{ext}"
            if p.is_file():
                return p
            p_clean = d / f"{clean}{ext}"
            if p_clean.is_file():
                return p_clean

    # 2. Khớp tiền tố trong các thư mục phôi/downloads: <stem>_<tiêu_đề>.mp4
    for d in dirs:
        for p in sorted(d.glob(f"{glob_escape(stem)}*.mp4")):
            if p.is_file():
                return p
        if clean != stem:
            for p in sorted(d.glob(f"{glob_escape(clean)}*.mp4")):
                if p.is_file():
                    return p

    # 3. File gốc trong job dir (cả C: lẫn D:) và pointer SubExtract handoff.json (ưu tiên trước OUTPUT_DIR/final_*)
    job_dirs = [WORKSPACE / clean, WORKSPACE / stem, Path("D:/workspace") / clean, Path("D:/workspace") / stem]
    try:
        resolved_dir = resolve_job_dir(stem)
        job_dirs.insert(0, resolved_dir)
    except HTTPException:
        pass
    if job_dir is not None:
        job_dirs.insert(0, Path(job_dir))
    seen_jdirs = set()
    uniq_job_dirs = []
    for d in job_dirs:
        try:
            rd = d.resolve()
        except OSError:
            rd = d
        if rd not in seen_jdirs:
            seen_jdirs.add(rd)
            uniq_job_dirs.append(d)

    for d in uniq_job_dirs:
        if d.is_dir():
            for name in (f"{stem}.mp4", f"{clean}.mp4", "step1_extracted.mp4"):
                p = d / name
                if p.is_file():
                    return p
            handoff_raw = _find_handoff_raw_video(d)
            if handoff_raw is not None:
                return handoff_raw

    # 4. Fallback bản thành phẩm trong job dir (bỏ qua proxy/temp)
    _skip_prefixes = ("proxy_", "tmp_", "_prep_", ".")
    for d in uniq_job_dirs:
        if d.is_dir():
            for name in (f"final_{stem}.mp4", f"final_{clean}.mp4"):
                p = d / name
                if p.is_file():
                    return p
            for p in sorted(d.glob("*.mp4")):
                if p.is_file() and not p.name.startswith(_skip_prefixes):
                    return p

    # 5. Fallback trong OUTPUT_DIR / banve & thư mục giọng nữ
    out_dirs = [OUTPUT_DIR, *_delivered_output_dirs(), Path("D:/banve")]
    seen_out = set()
    for out_d in out_dirs:
        try:
            ro = out_d.resolve()
        except OSError:
            continue
        if ro in seen_out or not out_d.is_dir():
            continue
        seen_out.add(ro)
        for name in (f"{stem}.mp4", f"{clean}.mp4", f"Dubbed_{stem}.mp4", f"Dubbed_{clean}.mp4"):
            p = out_d / name
            if p.is_file():
                return p
        for p in sorted(out_d.glob(f"{glob_escape(stem)}*.mp4")):
            if p.is_file():
                return p
        if clean != stem:
            for p in sorted(out_d.glob(f"{glob_escape(clean)}*.mp4")):
                if p.is_file():
                    return p

    return None


def _pipeline_lock():
    # `python backend/main.py` serves the application as __main__. Importing
    # main again would create another FastAPI app and an unrelated lock.
    import sys
    entrypoint = sys.modules.get("__main__")
    if (entrypoint is not None
            and getattr(entrypoint, "UNIFIED_PIPELINE_LOCK", None) is not None
            and Path(getattr(entrypoint, "__file__", "")).resolve() == _BACKEND_ROOT / "main.py"):
        return entrypoint.UNIFIED_PIPELINE_LOCK
    import main
    return main.UNIFIED_PIPELINE_LOCK


def _wait_pipeline_free(job_id: str, max_wait_s: int = 1800) -> bool:
    """
    Chờ trạng thái rảnh để hiển thị tiến độ; hàm này không cấp quyền xử lý.
    Worker phải vào _manual_pipeline_ownership trước mọi thao tác ghi/model.
    """
    deadline = time.monotonic() + max_wait_s
    while time.monotonic() < deadline:
        try:
            locked = _pipeline_lock().locked()
            state = job_tracker.get_status(strict=True)
            active = state["active"] or any(w["active"] for w in state.get("workers", {}).values())
        except Exception as exc:
            logger.warning("workflow_api._wait_pipeline_free: cannot verify state (%s)", type(exc).__name__, exc_info=False)
            raise PipelineStateError("Không xác minh được khóa/trạng thái pipeline; chưa chạy tác vụ.") from exc
        if locked or active:
            _manual_job_set(job_id, stage="Pipeline đang chạy — chờ tài nguyên rảnh...")
            time.sleep(min(3, max(0, deadline - time.monotonic())))
            continue
        return True
    return False


@contextmanager
def _manual_pipeline_ownership(job_id: str, event_loop):
    """Hold API admission and the cross-process lease for the entire worker."""
    import stop_service
    import shared_state
    from batch_control import stop_check

    if not _wait_pipeline_free(job_id):
        raise PipelineStateError("Hết thời gian chờ pipeline rảnh; chưa chạy tác vụ.")
    lock = _pipeline_lock()

    async def acquire():
        await asyncio.wait_for(lock.acquire(), timeout=1800)

    # The endpoint passes its running loop; no asyncio lock is operated directly
    # from this native thread, and a client disconnect cannot release it early.
    asyncio.run_coroutine_threadsafe(acquire(), event_loop).result()
    claimed = False
    token = None
    try:
        deadline = time.monotonic() + 1800
        while not claimed:
            try:
                with job_tracker._LOCK:
                    job_tracker._claim_batch_lock_unlocked(job_id)
                claimed = True
            except job_tracker.JobAlreadyRunningError:
                if time.monotonic() >= deadline:
                    raise PipelineStateError("Hết thời gian chờ quyền xử lý Studio.")
                time.sleep(0.25)
        # Clear stale stop state only after admission is reserved; a live batch
        # cannot start between the idle check and this operation.
        try:
            if stop_service.is_stop_requested(WORKSPACE) or shared_state.stop_requested:
                stop_service.clear_stop(WORKSPACE, source="workflow_api", reason="idle manual job starts")
                shared_state.stop_requested = False
                if stop_service.is_stop_requested(WORKSPACE):
                    raise PipelineStateError("Không xóa được cờ dừng cũ; chưa chạy tác vụ.")
        except Exception as exc:
            raise PipelineStateError("Không xác minh được cờ dừng; chưa chạy tác vụ.") from exc
        from disk_guard import ensure_free_space
        ensure_free_space(WORKSPACE, purpose="tạo phụ đề trong Studio")
        token = stop_check.set(lambda: bool(shared_state.stop_requested) or stop_service.is_stop_requested(WORKSPACE))
        yield
    finally:
        if token is not None:
            stop_check.reset(token)
        try:
            if claimed:
                job_tracker.release_batch(job_id)
        finally:
            event_loop.call_soon_threadsafe(lock.release)


def _manual_job_set(job_id: str, **kw) -> None:
    with _MANUAL_JOBS_LOCK:
        job = _MANUAL_JOBS.get(job_id)
        if job is not None:
            job.update(kw)
            if job.get("status") in _MANUAL_JOB_TERMINAL:
                job.setdefault("finished_at", time.time())


@router.post("/api/workflow/manual/generate-cn")
async def api_manual_generate_cn(payload: Dict[str, Any] = Body(...)):
    """
    P9 bước 1: tạo phụ đề tiếng Trung GỐC cho video thô (tách audio + Whisper ASR),
    KHÔNG dịch — người dùng xem/sửa sub gốc trước rồi mới gọi /manual/translate.
    Chạy nền (GPU Whisper), trả job_id để poll /manual/job-status.
    """
    stem = safe_stem(payload.get("stem"))
    _assert_stem_not_in_active_pipeline(stem)
    video_path = _manual_resolve_raw_video(stem)
    if not video_path:
        raise HTTPException(status_code=404, detail="Không tìm thấy video thô cho stem này (INPUT_DIR/DOWNLOADS)")

    job_id = _create_manual_job("cn", stem=stem)
    event_loop = asyncio.get_running_loop()

    def worker():
        try:
            # Dùng chung GPU Whisper với pipeline — chờ pipeline chính rảnh
            _manual_job_set(job_id, status="running", stage="Chờ pipeline rảnh...")
            with _manual_pipeline_ownership(job_id, event_loop):
                _assert_stem_not_in_active_pipeline(stem)
                job_dir = resolve_job_dir(stem)
                job_dir.mkdir(parents=True, exist_ok=True)
                wav = job_dir / "original.wav"
                _manual_job_set(job_id, progress=10, stage="Tách audio 16kHz...")
                from batch_control import run
                run(
                    ["ffmpeg", "-y", "-v", "error", "-i", str(video_path),
                     "-vn", "-ac", "1", "-ar", "16000", str(wav)],
                    capture_output=True, timeout=600, check=True,
                )
                _manual_job_set(job_id, progress=25, stage="ASR tiếng Trung (Whisper)... — video càng dài càng lâu")
                from ai.v1_asr_isolated import extract_subtitles_isolated

                srt_path = job_dir / "original.srt"
                _, voc_stem = _find_vocal_files(job_dir)
                from v1_gpu_gatekeeper import gpu_gatekeeper
                with gpu_gatekeeper("studio_speech_asr"):
                    if voc_stem and voc_stem.is_file():
                        segments = extract_subtitles_isolated(voc_stem, srt_path, original_audio_path=wav)
                    else:
                        segments = extract_subtitles_isolated(wav, srt_path)
                _snapshot_srt_source(srt_path)
                cn_subtitles = parse_srt(srt_path.read_text(encoding="utf-8", errors="replace")) if srt_path.is_file() else []
                _manual_job_set(
                    job_id,
                    status="done",
                    progress=100,
                    stage=f"Đã tạo {len(cn_subtitles) or len(segments)} câu sub tiếng Trung — bấm 'Dịch' để dịch sang tiếng Việt",
                    result={
                        "count": len(cn_subtitles) or len(segments),
                        "srt": str(srt_path),
                        "subtitles": cn_subtitles,
                    },
                )
        except Exception as e:
            logger.exception("Manual generate-cn job lỗi")
            _manual_job_set(job_id, status="error", stage=str(e)[:220])

    try:
        threading.Thread(target=worker, daemon=True).start()
    except RuntimeError as exc:
        with _MANUAL_JOBS_LOCK:
            _MANUAL_JOBS.pop(job_id, None)
        raise HTTPException(status_code=503, detail="Chưa thể khởi chạy tác vụ tạo sub. Vui lòng thử lại.") from exc
    return {"status": "ok", "job_id": job_id}


@router.post("/api/workflow/manual/translate")
async def api_manual_translate(payload: Dict[str, Any] = Body(...)):
    """
    P9 bước 2: dịch NGAY TẠI ĐÓ — đọc original.srt HIỆN TẠI (đã qua người dùng sửa),
    dịch bằng LLM (Gemini→OpenAI→DeepSeek→fallback), ghi translated.srt và trả
    danh sách phụ đề để Studio hiển thị ngay trên timeline.
    """
    stem = safe_stem(payload.get("stem"))
    _assert_stem_not_in_active_pipeline(stem)
    target_lang = (payload.get("target_lang") or "vi").strip()
    job_dir = resolve_job_dir(stem)
    srt_original = job_dir / "original.srt"
    payload_cn = payload.get("chinese_subtitles")
    supplied_cn_srt: Optional[str] = None
    if isinstance(payload_cn, list) and payload_cn:
        cn_blocks = []
        for idx, c_item in enumerate(payload_cn, 1):
            if not isinstance(c_item, dict):
                raise HTTPException(status_code=400, detail="Dữ liệu phụ đề tiếng Trung không hợp lệ")
            c_txt = (c_item.get("text") or c_item.get("original_text") or "").strip()
            if not c_txt:
                continue
            try:
                c_st = float(c_item.get("start", 0.0))
                c_en = float(c_item.get("end", c_st + 2.0))
            except (TypeError, ValueError, OverflowError) as exc:
                raise HTTPException(status_code=400, detail="Mốc thời gian phụ đề không hợp lệ") from exc
            if not math.isfinite(c_st) or not math.isfinite(c_en):
                raise HTTPException(status_code=400, detail="Mốc thời gian phụ đề không hợp lệ")
            cn_blocks.append(f"{idx}\n{format_srt_timestamp(c_st)} --> {format_srt_timestamp(c_en)}\n{c_txt}\n")
        if cn_blocks:
            supplied_cn_srt = "\n".join(cn_blocks)
    if supplied_cn_srt is None and not srt_original.is_file():
        raise HTTPException(status_code=400, detail="Chưa có sub Trung gốc — bấm 'Sub Trung' trước đã!")

    job_id = _create_manual_job("translate", stem=stem)
    event_loop = asyncio.get_running_loop()

    def worker():
        try:
            from datetime import timedelta

            _manual_job_set(job_id, status="running", stage="Chờ pipeline rảnh...")
            with _manual_pipeline_ownership(job_id, event_loop):
                _assert_stem_not_in_active_pipeline(stem)
                if supplied_cn_srt is not None:
                    job_dir.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(srt_original, supplied_cn_srt)
                _manual_job_set(job_id, progress=15, stage="Đọc sub Trung đã sửa...")
                from ai.translation import translate_subtitles

                raw_blocks = parse_srt(srt_original.read_text(encoding="utf-8", errors="replace"))
                if not raw_blocks:
                    raise RuntimeError("original.srt trống hoặc lỗi định dạng")
                segments = []
                for i, b in enumerate(raw_blocks):
                    segments.append(_ManualSegment(
                        index=i + 1,
                        start_td=timedelta(seconds=float(b.get("start", 0.0))),
                        end_td=timedelta(seconds=float(b.get("end", 0.0))),
                        content=(b.get("text") or "").strip(),
                    ))
                _manual_job_set(job_id, progress=30, stage=f"Đang dịch {len(segments)} câu bằng LLM...")
                from batch_control import stop_check
                translate_subtitles(segments, target_lang, api_key=os.getenv("GEMINI_API_KEY", ""), video_path=None,
                                    stop_checker=stop_check.get())
                _manual_job_set(job_id, progress=80, stage="Đang ghi translated.srt...")
                srt_translated = job_dir / "translated.srt"
                atomic_write_text(srt_translated, "\n".join(seg.to_srt() for seg in segments))
                # Bản .source giữ timestamp gốc — chỉ đồng bộ nội dung nếu đã có (tránh ghi đè
                # timestamp raw bằng timestamp đã retime của bản final).
                _sync_or_snapshot_srt_source(srt_original)
                _sync_or_snapshot_srt_source(srt_translated)

                subtitles = []
                for seg in segments:
                    subtitles.append({
                        "index": seg.index,
                        "start": round(seg.start.total_seconds(), 3),
                        "end": round(seg.end.total_seconds(), 3),
                        "start_str": format_srt_timestamp(seg.start.total_seconds()),
                        "end_str": format_srt_timestamp(seg.end.total_seconds()),
                        "text": seg.content,
                        "original_text": raw_blocks[seg.index - 1].get("text", "") if seg.index - 1 < len(raw_blocks) else "",
                    })
                _manual_job_set(
                    job_id,
                    status="done",
                    progress=100,
                    stage=f"Đã dịch {len(subtitles)} câu — timeline đã hiển thị phụ đề Việt",
                    result={"count": len(subtitles), "subtitles": subtitles},
                )
        except Exception as e:
            logger.exception("Manual translate job lỗi")
            _manual_job_set(job_id, status="error", stage=str(e)[:220])

    try:
        threading.Thread(target=worker, daemon=True).start()
    except RuntimeError as exc:
        with _MANUAL_JOBS_LOCK:
            _MANUAL_JOBS.pop(job_id, None)
        raise HTTPException(status_code=503, detail="Chưa thể khởi chạy tác vụ dịch. Vui lòng thử lại.") from exc
    return {"status": "ok", "job_id": job_id}


@router.get("/api/workflow/manual/job-status")
async def api_manual_job_status(job_id: str = Query(...)):
    with _MANUAL_JOBS_LOCK:
        job = _MANUAL_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Không tìm thấy job")
        return {
            "status": job.get("status"),
            "progress": job.get("progress", 0),
            "stage": job.get("stage", ""),
            "kind": job.get("kind", ""),
            "result": job.get("result"),
        }


@router.post("/api/workflow/manual/generate-tts")
async def api_manual_generate_tts(payload: Dict[str, Any] = Body(...)):
    """
    P9 bước 3: tạo giọng đọc tiếng Việt NGAY TRONG Studio — đọc từng câu đã dịch trong
    translated.srt bằng ĐÚNG các API TTS pipeline đang dùng (CapCut TTS / Vie-TTS / FPT / Edge,
    qua generate_single_tts), speed-fit theo khoảng trống từng câu, lắp thành bản lồng
    manual_tts_track.wav phủ full video. Trả job_id để poll /manual/job-status.
    voice_id: tùy chọn — id giọng trong voice catalog; mặc định dùng giọng đang chọn của tool.
    """
    stem = safe_stem(payload.get("stem"))
    _assert_stem_not_in_active_pipeline(stem)
    job_dir = resolve_job_dir(stem)
    srt_translated = job_dir / "translated.srt"
    supplied_srt = None

    # P9: Nhận phụ đề trực tiếp từ payload nếu người dùng tự gõ/sửa trong Studio
    payload_subs = payload.get("subtitles") or []
    if payload_subs and isinstance(payload_subs, list):
        srt_blocks = []
        for idx, s in enumerate(payload_subs, 1):
            text = (s.get("text") or "").strip()
            if not text:
                continue
            start = float(s.get("start", 0.0))
            end = float(s.get("end", start + 2.0))
            srt_blocks.append(f"{idx}\n{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}\n{text}\n")
        if srt_blocks:
            supplied_srt = "\n".join(srt_blocks)

    if supplied_srt is None and (not srt_translated.is_file() or not srt_translated.read_text(encoding="utf-8", errors="replace").strip()):
        single_text = (payload.get("text") or "").strip()
        if single_text:
            supplied_srt = f"1\n00:00:00,000 --> 00:00:10,000\n{single_text}\n"
        elif (job_dir / "chinese.srt").is_file() or (job_dir / "raw.srt").is_file():
            raise HTTPException(status_code=400, detail="Đã có phụ đề gốc nhưng chưa dịch — bấm nút 'Dịch Ngay' trên timeline trước khi tạo giọng!")
        else:
            raise HTTPException(status_code=400, detail="Chưa có phụ đề Việt — vui lòng gõ phụ đề vào ô chữ hoặc bấm 'Sub Trung ➔ Dịch Ngay' trước khi tạo giọng!")

    # Xác định giọng: payload.voice_id > giọng đang chọn của tool (voice_selection.selected)
    voice_id = (payload.get("voice_id") or "").strip()
    try:
        import voice_selection
        voice_entry = None
        if voice_id:
            voice_entry = next((v for v in voice_selection.catalog() if v["id"] == voice_id), None)
            if not voice_entry:
                raise HTTPException(status_code=400, detail=f"Giọng '{voice_id}' không có trong catalog")
        else:
            voice_entry = voice_selection.selected()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Lỗi đọc catalog giọng: {e}")
    if not voice_entry:
        raise HTTPException(status_code=400, detail="Không xác định được giọng đọc")

    video_path = _manual_resolve_raw_video(stem, job_dir=job_dir)
    video_dur = 0.0
    if video_path:
        # Thời lượng video để phủ bed audio
        try:
            probe = await asyncio.to_thread(
                subprocess.run,
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(video_path)],
                capture_output=True, text=True, timeout=30)
            video_dur = float(json.loads(probe.stdout)["format"]["duration"])
        except Exception:
            video_dur = 0.0

    if video_dur <= 0.0:
        # Fallback 1: lấy từ payload frontend (mainPlayer.duration)
        try:
            video_dur = float(payload.get("duration") or 0.0)
        except (TypeError, ValueError):
            video_dur = 0.0

    job_id = _create_manual_job("tts", stem=stem)
    event_loop = asyncio.get_running_loop()

    def owned_worker():
        def _stop_requested() -> bool:
            from batch_control import stop_check
            predicate = stop_check.get()
            return bool(predicate and predicate())

        try:
            import asyncio
            from datetime import timedelta

            _assert_stem_not_in_active_pipeline(stem)
            job_dir.mkdir(parents=True, exist_ok=True)
            if supplied_srt is not None:
                atomic_write_text(srt_translated, supplied_srt)
                if _payload_video_version(payload, job_dir, stem) == "raw":
                    _snapshot_srt_source(srt_translated)
                else:
                    _sync_srt_source_text(srt_translated)

            voice_source = str(voice_entry.get("source") or "capcut")
            voice_param = str(voice_entry.get("param") or "")
            provider_label = str(voice_entry.get("label") or voice_source)

            _manual_job_set(job_id, status="running", progress=5, stage=f"Chuẩn bị giọng: {provider_label}...")

            from disk_guard import ensure_free_space
            ensure_free_space(WORKSPACE, purpose="tạo giọng đọc trong Studio")

            tts_dir = job_dir / "manual_tts"
            tts_dir.mkdir(parents=True, exist_ok=True)

            raw_blocks = parse_srt(srt_translated.read_text(encoding="utf-8", errors="replace"))
            if not raw_blocks:
                raise RuntimeError("translated.srt trống")
            cues = []
            for i, b in enumerate(raw_blocks):
                cues.append(_ManualSegment(
                    index=i + 1,
                    start_td=timedelta(seconds=float(b.get("start", 0.0))),
                    end_td=timedelta(seconds=float(b.get("end", 0.0))),
                    content=(b.get("text") or "").strip(),
                ))

            try:
                only_cue_index = int(payload.get("only_cue_index") or 0)
            except (TypeError, ValueError):
                only_cue_index = 0

            # Nếu yêu cầu đọc lại đúng 1 câu VÀ các câu còn lại đã có file mp3 cache -> chỉ tạo lại đúng 1 câu (~1.5s)!
            can_partial = (
                1 <= only_cue_index <= len(cues)
                and all((tts_dir / f"{c.index}.mp3").is_file() for c in cues if c.index != only_cue_index)
            )
            if can_partial:
                (tts_dir / f"{only_cue_index}.mp3").unlink(missing_ok=True)
                cues_to_synth = [c for c in cues if c.index == only_cue_index]
            else:
                for old in tts_dir.glob("*.mp3"):
                    old.unlink(missing_ok=True)
                cues_to_synth = cues

            from ai.voice_cloning import generate_single_tts

            async def run_all():
                failed = []
                total = len(cues_to_synth)
                for step_idx, cue in enumerate(cues_to_synth, 1):
                    if _stop_requested():
                        return failed, True
                    cue_dur = max(0.5, (cue.end - cue.start).total_seconds())
                    _manual_job_set(job_id, progress=10 + int(80 * (step_idx - 1) / max(1, total)),
                                    stage=f"Đang đọc câu #{cue.index} ({step_idx}/{total} · {provider_label})...")
                    try:
                        await generate_single_tts(cue, str(tts_dir), voice_source, voice_param,
                                                  api_key=os.getenv("GEMINI_API_KEY", ""),
                                                  target_max_duration=cue_dur)
                    except Exception as cue_err:
                        if _stop_requested():
                            return failed, True
                        logger.warning(f"Manual TTS câu {cue.index} lỗi: {cue_err}")
                        failed.append(cue.index)
                return failed, False

            if _uses_local_gpu_tts(voice_source, voice_param):
                from v1_gpu_gatekeeper import gpu_gatekeeper
                _manual_job_set(job_id, progress=8, stage=f"Chờ GPU rảnh cho {provider_label}...")
                with gpu_gatekeeper("ai_tts", min_free_mb=1200.0, check_stop=_stop_requested):
                    failed_idx, was_cancelled = asyncio.run(run_all())
            else:
                failed_idx, was_cancelled = asyncio.run(run_all())

            if was_cancelled:
                done_so_far = len([c for c in cues if (tts_dir / f"{c.index}.mp3").is_file()])
                _manual_job_set(
                    job_id, status="cancelled",
                    stage=f"Đã hủy tạo giọng theo lệnh dừng — {done_so_far}/{len(cues)} câu đã tạo (không phải lỗi TTS)",
                )
                return

            ok_cues = [c for c in cues if (tts_dir / f"{c.index}.mp3").is_file()]
            if not ok_cues:
                raise RuntimeError(
                    f"Không tạo được file giọng nào — API TTS không trả về audio "
                    f"({len(failed_idx)}/{len(cues_to_synth)} câu lỗi, xem log 'Manual TTS câu ... lỗi')"
                )

            # Lắp bản lồng theo lô: bed im lặng full video + từng câu đặt đúng vị trí
            _manual_job_set(job_id, progress=92, stage="Lắp ráp bản lồng hoàn chỉnh...")
            max_cue_end = max([c.end.total_seconds() for c in cues] + [0.0]) if cues else 0.0
            dur = max(video_dur, max_cue_end, 1.0)
            _assemble_manual_tts_track(
                ok_cues,
                tts_dir,
                job_dir / "manual_tts_track.wav",
                dur,
                stop_requested=_stop_requested,
            )

            cue_mp3 = tts_dir / f"{only_cue_index}.mp3" if 1 <= only_cue_index <= len(cues) else None
            cue_audio_url = stream_file_url(cue_mp3, cache_bust=True) if (cue_mp3 and cue_mp3.is_file()) else ""
            stage_msg = (
                f"Đã cập nhật giọng câu #{only_cue_index} ({provider_label})"
                if can_partial
                else f"Đã tạo giọng đọc {len(ok_cues)}/{len(cues)} câu bằng {provider_label}"
                     + (f" — {len(failed_idx)} câu lỗi" if failed_idx else "")
            )
            _manual_job_set(
                job_id,
                status="done",
                progress=100,
                stage=stage_msg,
                result={
                    "count": len(ok_cues), "failed": failed_idx,
                    "partial_cue": only_cue_index if can_partial else 0,
                    "cue_audio_url": cue_audio_url,
                    "track_url": stream_file_url(job_dir / "manual_tts_track.wav", cache_bust=True),
                    "voice": provider_label,
                },
            )
        except Exception as e:
            if _stop_requested():
                done_so_far = len([c for c in cues if (tts_dir / f"{c.index}.mp3").is_file()]) if "cues" in locals() else 0
                total_cues = len(cues) if "cues" in locals() else 0
                _manual_job_set(
                    job_id,
                    status="cancelled",
                    stage=f"Đã hủy tạo giọng theo lệnh dừng — {done_so_far}/{total_cues} câu đã tạo (không phải lỗi TTS)",
                )
                return
            logger.exception("Manual generate-tts job lỗi")
            _manual_job_set(job_id, status="error", stage=str(e)[:220])

    def worker():
        try:
            with _manual_pipeline_ownership(job_id, event_loop):
                owned_worker()
        except Exception as exc:
            logger.exception("Manual generate-tts admission lỗi")
            _manual_job_set(job_id, status="error", stage=str(exc)[:220])

    try:
        threading.Thread(target=worker, daemon=True).start()
    except RuntimeError as exc:
        with _MANUAL_JOBS_LOCK:
            _MANUAL_JOBS.pop(job_id, None)
        raise HTTPException(status_code=503, detail="Chưa thể khởi chạy tác vụ tạo giọng. Vui lòng thử lại.") from exc
    return {"status": "ok", "job_id": job_id}


@router.post("/api/workflow/manual/synthesize-cue")
async def api_manual_synthesize_cue(payload: Dict[str, Any] = Body(...)):
    """
    Tổng hợp giọng AI cho ĐÚNG 1 câu (vd: câu Hook mới thêm trên bản Hoàn Tất) — trả về data_url + duration
    để chèn trực tiếp vào track Nhạc & SFX / Voiceover trên timeline mà không ghi đè giọng lồng phần còn lại.
    """
    import base64
    import hashlib
    from datetime import timedelta

    stem = safe_stem(payload.get("stem"))
    _assert_stem_not_in_active_pipeline(stem)
    text = str(payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Vui lòng nhập nội dung chữ cần đọc cho câu/Hook")

    voice_id = str(payload.get("voice_id") or "").strip()
    try:
        import voice_selection
        if voice_id:
            voice_entry = next((v for v in voice_selection.catalog() if v["id"] == voice_id), None)
            if not voice_entry:
                raise HTTPException(status_code=400, detail=f"Giọng '{voice_id}' không có trong catalog")
        else:
            voice_entry = voice_selection.selected()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Lỗi đọc catalog giọng: {exc}")
    if not voice_entry:
        raise HTTPException(status_code=400, detail="Không xác định được giọng đọc")

    try:
        target_dur = float(payload.get("target_duration") or 0.0)
    except (TypeError, ValueError):
        target_dur = 0.0
    target_max = target_dur if 0.5 <= target_dur <= 60.0 else None

    job_dir = resolve_job_dir(stem)
    cue_dir = job_dir / "audio_assets" / "hook_cues"
    cue_dir.mkdir(parents=True, exist_ok=True)

    from disk_guard import ensure_free_space
    ensure_free_space(WORKSPACE, purpose="tạo giọng câu Hook trong Studio")

    digest = hashlib.sha1(f"{voice_entry['id']}|{target_max or 0}|{text}".encode("utf-8")).hexdigest()[:12]
    # Đặt tên theo số index an toàn để generate_single_tts ghi đúng {index}.mp3
    safe_idx = f"cue_{digest}"
    out_mp3 = cue_dir / f"{safe_idx}.mp3"

    voice_source = str(voice_entry.get("source") or "capcut")
    voice_param = str(voice_entry.get("param") or "")
    provider_label = str(voice_entry.get("label") or voice_source)

    from ai.voice_cloning import generate_single_tts
    seg = _ManualSegment(
        index=safe_idx,
        start_td=timedelta(seconds=0.0),
        end_td=timedelta(seconds=max(1.5, target_max or 4.0)),
        content=text,
    )
    try:
        if _uses_local_gpu_tts(voice_source, voice_param):
            from v1_gpu_gatekeeper import async_gpu_gatekeeper
            async with async_gpu_gatekeeper("ai_tts", min_free_mb=1200.0):
                await generate_single_tts(
                    seg,
                    str(cue_dir),
                    voice_source,
                    voice_param,
                    api_key=os.getenv("GEMINI_API_KEY", ""),
                    target_max_duration=target_max,
                )
        else:
            await generate_single_tts(
                seg,
                str(cue_dir),
                voice_source,
                voice_param,
                api_key=os.getenv("GEMINI_API_KEY", ""),
                target_max_duration=target_max,
            )
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail=f"GPU đang bận, chưa tạo được giọng câu Hook: {exc}") from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Tạo giọng câu Hook thất bại: {exc}")

    if not out_mp3.is_file() or out_mp3.stat().st_size < 100:
        raise HTTPException(status_code=500, detail="API TTS không trả về tệp âm thanh hợp lệ")

    raw_bytes = await asyncio.to_thread(out_mp3.read_bytes)
    measured_dur = 0.0
    try:
        probe = await asyncio.to_thread(
            subprocess.run,
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(out_mp3)],
            capture_output=True, text=True, timeout=15,
        )
        measured_dur = float(json.loads(probe.stdout)["format"]["duration"])
    except Exception:
        measured_dur = max(1.0, min(15.0, len(text.split()) * 0.42))

    data_url = ""
    if len(raw_bytes) <= 4 * 1024 * 1024:
        data_url = "data:audio/mpeg;base64," + base64.b64encode(raw_bytes).decode("ascii")

    return {
        "status": "ok",
        "audio_url": stream_file_url(out_mp3, cache_bust=True),
        "data_url": data_url,
        "duration": round(max(0.2, measured_dur), 3),
        "voice": provider_label,
        "text": text,
    }


def _load_download_srt_sync(stem: str, sub_type: str) -> Tuple[str, str]:
    job_dir = resolve_job_dir(stem)
    if not job_dir.is_dir():
        raise HTTPException(status_code=404, detail="Không tìm thấy thư mục công việc của video")

    orig_srt_file = job_dir / "original.srt"
    trans_srt_file = job_dir / "translated.srt"

    if sub_type == "chinese" or sub_type == "original":
        if not orig_srt_file.is_file():
            raise HTTPException(status_code=404, detail="Chưa có tệp phụ đề tiếng Trung")
        return orig_srt_file.read_text(encoding="utf-8", errors="replace"), f"{stem}_TiengTrung.srt"
    if sub_type == "bilingual":
        orig_subs = parse_srt(orig_srt_file.read_text(encoding="utf-8", errors="replace")) if orig_srt_file.is_file() else []
        trans_subs = parse_srt(trans_srt_file.read_text(encoding="utf-8", errors="replace")) if trans_srt_file.is_file() else []
        if not trans_subs and not orig_subs:
            raise HTTPException(status_code=404, detail="Chưa có phụ đề để tạo song ngữ")
        return _compose_bilingual_srt(orig_subs, trans_subs), f"{stem}_SongNgu.srt"
    if not trans_srt_file.is_file():
        raise HTTPException(status_code=404, detail="Chưa có tệp phụ đề tiếng Việt")
    return trans_srt_file.read_text(encoding="utf-8", errors="replace"), f"{stem}_TiengViet.srt"


@router.get("/api/workflow/download-srt")
async def api_download_srt(stem: str = Query(...), type: str = Query("translated")):
    """
    Tải tệp phụ đề .SRT (tiếng Việt, tiếng Trung, hoặc song ngữ).
    """
    stem = safe_stem(stem)
    if type not in ("translated", "vietnamese", "chinese", "original", "bilingual"):
        raise HTTPException(status_code=400, detail="Loại phụ đề không hợp lệ")

    content, filename = await asyncio.to_thread(_load_download_srt_sync, stem, type)

    safe_fn = re.sub(r'[^a-zA-Z0-9_.-]', '_', filename)
    encoded_fn = quote(filename, safe="")
    from fastapi.responses import Response
    return Response(
        content=content.encode("utf-8-sig"),
        media_type="application/x-subrip",
        headers={
            "Content-Disposition": f"attachment; filename=\"{safe_fn}\"; filename*=UTF-8''{encoded_fn}",
            "Access-Control-Expose-Headers": "Content-Disposition"
        }
    )


@router.post("/api/workflow/save-subtitles")
async def api_save_workflow_subtitles(payload: Dict[str, Any] = Body(...)):
    """Lưu phụ đề đã chỉnh sửa từ giao diện trực tiếp vào tệp translated.srt."""
    stem = safe_stem(payload.get("stem"), field="stem video")
    _assert_stem_not_in_active_pipeline(stem)
    subs = payload.get("subtitles", [])
    job_dir = resolve_job_dir(stem)
    if not job_dir.is_dir():
        job_dir.mkdir(parents=True, exist_ok=True)

    srt_blocks = []
    for idx, s in enumerate(subs, 1):
        text = (s.get("text") or "").strip()
        start = float(s.get("start", 0))
        end = float(s.get("end", start + 2.0))
        srt_blocks.append(f"{idx}\n{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}\n{text}\n")

    trans_srt = job_dir / "translated.srt"
    atomic_write_text(trans_srt, "\n".join(srt_blocks))
    if _payload_video_version(payload, job_dir, stem) == "raw":
        # Empty is authoritative too; final edits keep their own source timeline.
        atomic_write_text(_srt_source_copy(trans_srt), "\n".join(srt_blocks))
    return {"status": "ok", "saved_count": len(subs)}


# =========================================================================
# P9.1: EXPORT NỀN — job + tiến độ + huỷ, dùng chung hàng đợi GPU với render
# =========================================================================
_EXPORT_JOBS: Dict[str, Dict[str, Any]] = {}
_EXPORT_JOBS_LOCK = threading.RLock()
_EXPORT_JOB_TTL = 7200
_EXPORT_ACTIVE_LIMIT = 16
_EXPORT_TERMINAL = frozenset({"done", "error", "cancelled"})


def _normalise_custom_export_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Validate before enqueueing and freeze the options used by the worker."""
    try:
        data = json.loads(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=400, detail="Tùy chọn xuất chứa giá trị không hợp lệ") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Tùy chọn xuất không hợp lệ")
    data["stem"] = safe_stem(data.get("stem"))
    resolution = str(data.get("resolution", "1080p")).lower()
    if resolution not in ("720p", "1080p", "2k", "1440p", "4k"):
        raise HTTPException(status_code=400, detail="Độ phân giải xuất không hợp lệ")
    try:
        raw_bitrate = data.get("bitrate_kbps", 8000)
        bitrate = int(raw_bitrate)
        if isinstance(raw_bitrate, bool) or float(raw_bitrate) != bitrate:
            raise ValueError("bitrate must be an integer")
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=400, detail="Bitrate xuất không hợp lệ") from exc
    if not 100 <= bitrate <= 100000:
        raise HTTPException(status_code=400, detail="Bitrate phải trong khoảng 100 - 100.000 kbps")
    export_format = str(data.get("format", "mp4")).lower()
    if export_format not in ("mp4", "mov"):
        raise HTTPException(status_code=400, detail="Định dạng xuất chỉ hỗ trợ MP4 hoặc MOV")
    data.update({"resolution": resolution, "bitrate_kbps": bitrate, "format": export_format})
    return data


def _export_job_worker(job_id: str, payload: Dict[str, Any]) -> None:
    with _EXPORT_JOBS_LOCK:
        job = _EXPORT_JOBS.get(job_id)
        if job is None:
            return
        job_ctl = job["job_ctl"]

    def stage(pct, message):
        with _EXPORT_JOBS_LOCK:
            if job.get("status") == "running" and not job_ctl.get("cancelled"):
                job.update({"progress": max(job.get("progress", 0), int(pct)), "stage": message})

    def progress(frac):
        stage(15 + int(max(0.0, min(1.0, frac)) * 70), job.get("stage", "Đang xuất video..."))

    job_ctl.update({"stage_cb": stage, "progress": progress})
    with _TIMELINE_RENDER_SEM:
        with _EXPORT_JOBS_LOCK:
            if job_ctl.get("cancelled") or job.get("cancel_requested"):
                job.update({"status": "cancelled", "stage": "Đã huỷ", "progress": 0, "finished_at": time.time()})
                return
            job.update({"status": "running", "progress": 3, "stage": "Đang chuẩn bị xuất video..."})
        try:
            result = _execute_custom_export(payload, job_ctl=job_ctl)
            with _EXPORT_JOBS_LOCK:
                if job_ctl.get("cancelled") and not job_ctl.get("published"):
                    job.update({"status": "cancelled", "stage": "Đã huỷ", "progress": 0})
                else:
                    job.update({"status": "done", "progress": 100, "stage": "Hoàn tất", "result": result})
        except Exception as exc:
            cancelled = bool(job_ctl.get("cancelled"))
            detail = str(exc.detail) if isinstance(exc, HTTPException) else str(exc)
            if not cancelled:
                logger.exception("Export job lỗi")
            with _EXPORT_JOBS_LOCK:
                job.update({"status": "cancelled" if cancelled else "error",
                            "stage": "Đã huỷ" if cancelled else detail[:200],
                            "error": None if cancelled else detail})
        finally:
            with _EXPORT_JOBS_LOCK:
                job["finished_at"] = time.time()
                job_ctl["proc"] = None


@router.post("/api/workflow/export-custom")
async def api_export_custom_video(payload: Dict[str, Any] = Body(...)):
    """Validate once, deduplicate repeated clicks, then enqueue a frozen export."""
    data = _normalise_custom_export_payload(payload)
    import uuid as _uuid

    signature = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    now = time.time()
    job_id = _uuid.uuid4().hex[:12]
    job: Dict[str, Any] = {
        "stem": data["stem"], "signature": signature,
        "status": "queued", "progress": 0, "stage": "Trong hàng đợi xuất video...",
        "created_at": now, "cancel_requested": False,
        "job_ctl": {"cancelled": False, "proc": None, "total_dur": 0.0, "job_id": job_id, "_lock": _EXPORT_JOBS_LOCK},
    }
    with _EXPORT_JOBS_LOCK:
        expired = [key for key, value in _EXPORT_JOBS.items()
                   if value.get("status") in _EXPORT_TERMINAL
                   and now - value.get("finished_at", value.get("created_at", now)) > _EXPORT_JOB_TTL]
        for key in expired:
            _EXPORT_JOBS.pop(key, None)
        active = [(key, value) for key, value in _EXPORT_JOBS.items() if value.get("status") not in _EXPORT_TERMINAL]
        for existing_id, existing in active:
            if existing.get("stem") == data["stem"]:
                if existing.get("signature") == signature and not existing.get("cancel_requested"):
                    return {"status": "ok", "job_id": existing_id, "queued": existing.get("status") == "queued", "reused": True}
                raise HTTPException(status_code=409, detail="Video này đang được xuất. Chờ tác vụ hoàn tất hoặc hủy trước khi xuất với tùy chọn khác.")
        if len(active) >= _EXPORT_ACTIVE_LIMIT:
            raise HTTPException(status_code=429, detail="Hàng đợi xuất đang đầy. Vui lòng chờ một tác vụ hoàn tất.")
        _EXPORT_JOBS[job_id] = job
    try:
        threading.Thread(target=_export_job_worker, args=(job_id, data), daemon=True).start()
    except RuntimeError as exc:
        with _EXPORT_JOBS_LOCK:
            _EXPORT_JOBS.pop(job_id, None)
        raise HTTPException(status_code=503, detail="Chưa thể khởi chạy tác vụ xuất. Vui lòng thử lại.") from exc
    return {"status": "ok", "job_id": job_id, "queued": True}


@router.get("/api/workflow/export-status")
async def api_export_status(job_id: str = Query(...)):
    with _EXPORT_JOBS_LOCK:
        job = _EXPORT_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Không tìm thấy job xuất video")
        return {key: job.get(key, default) for key, default in
                (("status", None), ("progress", 0), ("stage", ""), ("result", None), ("error", None))}


@router.post("/api/workflow/export-cancel")
async def api_export_cancel(payload: Dict[str, Any] = Body(...)):
    """Cancel queued/running work while preserving already published exports."""
    job_id = str((payload or {}).get("job_id") or "")
    with _EXPORT_JOBS_LOCK:
        job = _EXPORT_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Không tìm thấy job xuất video")
        ctl = job.get("job_ctl")
        if job.get("status") in _EXPORT_TERMINAL or (ctl and ctl.get("published")):
            return {"status": "ok", "cancelled": job.get("status") == "cancelled", "job_status": job.get("status")}
        job["cancel_requested"] = True
        if ctl is None:
            ctl = {"proc": None}
            job["job_ctl"] = ctl
        ctl["cancelled"] = True
        proc = ctl.get("proc")
        queued = job.get("status") == "queued"
        job.update({"status": "cancelled" if queued else "cancelling",
                    "stage": "Đã huỷ" if queued else "Đang dừng xuất video..."})
        if queued:
            job["finished_at"] = time.time()
    if proc is not None:
        try:
            proc.kill()
        except OSError:
            logger.debug("Tiến trình xuất đã dừng", exc_info=False)
    return {"status": "ok", "cancelled": True}


def _custom_export_dimensions(resolution: str, aspect: str, source: Path) -> Tuple[int, int]:
    short_side = {"720p": 720, "1080p": 1080, "2k": 1440, "1440p": 1440, "4k": 2160}[resolution]
    ratios = {"9:16": (9, 16), "16:9": (16, 9), "1:1": (1, 1), "4:5": (4, 5)}
    if aspect == "original":
        cap = cv2.VideoCapture(str(source))
        try:
            width, height = cap.get(cv2.CAP_PROP_FRAME_WIDTH), cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
        finally:
            cap.release()
        if not all(math.isfinite(value) and value > 0 for value in (width, height)):
            raise HTTPException(status_code=400, detail="Chưa đọc được tỷ lệ video gốc. Hãy chọn một tỷ lệ khung hình để xuất.")
    else:
        width, height = ratios.get(aspect, ratios["9:16"])
    scale = short_side / min(width, height)
    return max(2, int(round(width * scale / 2)) * 2), max(2, int(round(height * scale / 2)) * 2)


def _execute_custom_export(payload: Dict[str, Any], job_ctl: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Xuất video chuẩn CapCut: Tùy chọn độ phân giải, bitrate (kbps), FPS, định dạng,
    xuất kèm file .SRT và áp dụng tùy chọn chống re-up.
    """
    _check_export_cancelled(job_ctl)
    _export_stage(job_ctl, 4, "Đang kiểm tra nguồn video...")
    payload = _normalise_custom_export_payload(payload)
    stem = payload["stem"]
    _assert_stem_not_in_active_pipeline(stem)
    resolution = payload["resolution"]
    bitrate_kbps = payload["bitrate_kbps"]
    export_format = payload["format"]
    fps = str(payload.get("fps", "30")).lower()
    if fps not in ("24", "30", "60", "original"):
        fps = "original"
    export_srt = bool(payload.get("export_srt", True))
    srt_type = str(payload.get("srt_type", "translated")).lower()
    if srt_type not in ("translated", "vietnamese", "chinese", "original", "bilingual"):
        srt_type = "translated"
    use_anti_reup = bool(payload.get("use_anti_reup", False))
    cfg = payload.get("canvas_settings") or get_canvas_settings()
    if not isinstance(cfg, dict):
        cfg = get_canvas_settings()

    out_dir = resolve_output_dir(payload.get("output_folder", ""), OUTPUT_DIR)

    job_dir = resolve_job_dir(stem)
    source_video = _find_raw_video_for_stem(stem, job_dir=job_dir, include_step1=True)

    # Tìm final video (đã lồng tiếng & che sub)
    has_timeline_manifest = job_dir.is_dir() and (job_dir / "studio_timeline_render.json").is_file()
    final_video = None
    if job_dir.is_dir():
        for item in job_dir.iterdir():
            if item.name == f"final_{stem}.mp4" and _valid_video_file(item, require_audio=not has_timeline_manifest):
                final_video = item
                break
    if not final_video:
        final_video = _find_delivered_dubbed_video(stem)

    timeline_applied = payload.get("timeline_applied") is True
    timeline_source_version = safe_version(payload.get("timeline_source_version", "raw")) if timeline_applied else None
    requested_vocal_mode = str(payload.get("vocal_mode", "full")).strip().lower()
    requested_tts_mix = bool(payload.get("tts_mix", False))
    if timeline_applied:
        if not final_video:
            raise HTTPException(status_code=409, detail="Chưa có bản cắt ghép để xuất. Vui lòng áp dụng timeline rồi thử lại.")
        # The timeline render already contains its cuts, effects, music and voice.
        # Still honor explicit mute-without-TTS if requested directly on custom export.
        source_video = final_video
        keep_mute = requested_vocal_mode == "mute" and not requested_tts_mix
        payload = {**payload, "tts_mix": False, "vocal_mode": "mute" if keep_mute else "full"}
    if not source_video and not final_video:
        raise HTTPException(status_code=404, detail="Không tìm thấy tệp video nguồn")
    localized_requested = str(cfg.get("sub_cover_style", "solid_box")).lower() == "localized_blur"
    if localized_requested and not source_video:
        raise HTTPException(status_code=409, detail="Đổi sang làm mờ cần video nguồn; không thể bỏ hộp trắng đã nướng trong thành phẩm")
    localized_export = localized_requested and _has_ocr_cover_artifacts(job_dir)
    if localized_requested and not localized_export:
        logger.info("Video '%s' không có artifact OCR/ASS nguồn — bỏ qua localized_blur khi xuất", stem)
    if localized_export and timeline_applied and timeline_source_version == "final":
        raise HTTPException(status_code=409, detail="Làm mờ phụ đề cần dựng timeline từ Video gốc. Hãy chọn Video gốc để giữ đúng các đoạn cắt.")


    _check_export_cancelled(job_ctl)
    _export_stage(job_ctl, 7, "Đang phân tích khung hình và bộ lọc...")

    # Xác định kích thước đích (tw, th)
    aspect = str(cfg.get("aspect_ratio", "9:16")).lower()
    tw, th = _custom_export_dimensions(resolution, aspect, source_video or final_video)

    # Tên file xuất
    clean_stem = artifact_stem(stem, 40)
    out_filename = f"CapCut_{clean_stem}_{resolution}_{bitrate_kbps}k.{export_format}"
    out_path = out_dir / out_filename
    temp_out = out_dir / f".{out_path.stem}.{os.getpid()}.{time.time_ns()}{out_path.suffix}"

    # Freeze captions once: edits during encoding belong to the next export.
    caption_snapshot = {}
    caption_mtimes = {}
    for caption_name in ("original.srt", "translated.srt"):
        caption_path = job_dir / caption_name
        caption_snapshot[caption_name] = caption_path.read_text(encoding="utf-8", errors="replace") if caption_path.is_file() else None
        caption_mtimes[caption_name] = caption_path.stat().st_mtime if caption_path.is_file() else 0.0
    srt_file = job_dir / "translated.srt" if caption_snapshot["translated.srt"] is not None else None

    # Thiết lập bộ lọc FFmpeg
    extra_inputs = []
    mirror = bool(cfg.get("mirror", False))
    auto_crop_black_bars = bool(cfg.get("auto_crop_black_bars", True))

    # Audio input & vocal isolation mode
    vocal_mode = str(payload.get("vocal_mode", "full")).strip().lower()
    inst_path, voc_path = _find_vocal_files(job_dir) if job_dir.is_dir() else (None, None)
    tts_wav_cand = (job_dir / "manual_tts_track.wav") if job_dir.is_dir() else None
    tts_mix_active = bool(payload.get("tts_mix") and tts_wav_cand and tts_wav_cand.is_file())
    tts_base_volume = 1.0

    if vocal_mode == "no_vocals" and inst_path and inst_path.is_file():
        audio_input_path = inst_path
        if tts_mix_active:
            tts_base_volume = 0.85
    elif vocal_mode == "vocals" and voc_path and voc_path.is_file():
        audio_input_path = voc_path
        if tts_mix_active:
            tts_base_volume = 0.85
    elif vocal_mode == "mute":
        audio_input_path = None
    elif tts_mix_active:
        # Khi trộn giọng lồng AI mới (tts_mix=True) và người dùng đang để "full":
        # TUYỆT ĐỐI không lấy mixed.wav / final_video (đã có giọng cũ -> gây chồng 2 giọng đọc cùng lúc!).
        # Ưu tiên nhạc nền BS-RoFormer (inst_path); nếu chưa tách nhạc thì hạ nhỏ âm thanh gốc (0.20).
        if inst_path and inst_path.is_file():
            audio_input_path = inst_path
            tts_base_volume = 0.85
        elif job_dir.is_dir() and (job_dir / "original.wav").is_file():
            audio_input_path = job_dir / "original.wav"
            tts_base_volume = 0.20
        elif source_video and source_video.is_file():
            audio_input_path = source_video
            tts_base_volume = 0.20
        else:
            audio_input_path = None
    else:
        audio_source = final_video if final_video else source_video
        if job_dir.is_dir() and (job_dir / "mixed.wav").is_file():
            audio_input_path = job_dir / "mixed.wav"
        else:
            audio_input_path = audio_source

    if timeline_applied:
        audio_input_path = None if (vocal_mode == "mute" and not tts_mix_active) else final_video
    v_input_path = source_video if source_video else final_video
    flip_str = "hflip," if mirror else ""

    srt_filter = ""
    title_hidden = []
    timeline_render_map: Dict[str, Any] = {}
    if timeline_applied:
        title_map_path = job_dir / "studio_timeline_render.json"
        if title_map_path.is_file():
            try:
                title_map = json.loads(title_map_path.read_text(encoding="utf-8"))
                if isinstance(title_map, dict):
                    timeline_render_map = title_map
                if title_map.get("title_hidden_intervals"):
                    if title_map.get("title_intervals_timebase") != "output":
                        raise ValueError("Title intervals must already be in output time")
                    title_hidden = normalize_intervals(title_map["title_hidden_intervals"])
            except (OSError, ValueError, TypeError) as exc:
                raise HTTPException(status_code=409, detail="Chưa đọc được thời gian ẩn phụ đề title. Hãy áp dụng lại timeline.") from exc
    if title_hidden and timeline_source_version == "final":
        raise HTTPException(status_code=409, detail="Phụ đề đã nướng trong Thành phẩm không thể ẩn theo title. Hãy chọn Video gốc hoặc tắt Ẩn phụ đề của title.")

    # P0 #8: Khi timeline có Chữ/Title/Logo và export bật mirror/auto-crop/anti-reup,
    # dùng bản pre-overlay sạch để lật/cắt viền đen/đặt nền rồi mới nướng chữ/title/logo ở độ phân giải đích.
    deferred_text_clips: List[Dict[str, Any]] = []
    deferred_overlay_clips: List[Dict[str, Any]] = []
    use_deferred_overlays = False
    if timeline_applied and timeline_render_map:
        raw_mapped_text = timeline_render_map.get("mapped_text_clips")
        raw_mapped_ovl = timeline_render_map.get("mapped_overlay_clips")
        has_mapped_visuals = bool(
            (isinstance(raw_mapped_text, list) and raw_mapped_text)
            or (isinstance(raw_mapped_ovl, list) and raw_mapped_ovl)
        )
        pre_ovl_name = str(timeline_render_map.get("pre_overlay_video") or "").strip()
        pre_ovl_cand = (job_dir / Path(pre_ovl_name).name) if pre_ovl_name else None
        if has_mapped_visuals and (mirror or auto_crop_black_bars or use_anti_reup) and pre_ovl_cand and _valid_video_file(pre_ovl_cand, require_audio=False):
            use_deferred_overlays = True
            v_input_path = pre_ovl_cand
            deferred_text_clips = [c for c in (raw_mapped_text or []) if isinstance(c, dict)]
            deferred_overlay_clips = [c for c in (raw_mapped_ovl or []) if isinstance(c, dict)]
        elif timeline_render_map.get("has_title_frames") and auto_crop_black_bars:
            # Không có bản pre-overlay (vd: bản cũ): tắt auto-crop để không cắt mất Title Frame đặt trong viền đen.
            auto_crop_black_bars = False

    ass_cfg = {**cfg, "_studio_translated_srt_snapshot": caption_snapshot["translated.srt"]}
    if localized_requested and not localized_export:
        ass_cfg["sub_cover_style"] = "solid_box"
    custom_ass = build_custom_ass_file(job_dir, ass_cfg, tw, th) if job_dir.is_dir() else None
    if custom_ass and custom_ass.is_file() and timeline_applied and timeline_source_version == "raw":
        # TextStyle has already been rebuilt from the retimed SRT. Source OCR
        # cover events and embedded blur boxes still need the actual clip map.
        from studio_timeline_metadata import retime_ass_dialogues
        try:
            ass_content = custom_ass.read_text(encoding="utf-8-sig")
            source_cover = any(line.startswith("Dialogue:") and ",BgStyle," in line
                               for line in ass_content.splitlines())
            if source_cover or "; ToolV1BlurData: " in ass_content:
                render_map = json.loads((job_dir / "studio_timeline_render.json").read_text(encoding="utf-8"))
                if render_map.get("target_version") not in {"raw", "input"}:
                    raise ValueError("Timeline map does not describe the raw source")
                mapped_clips = render_map.get("clips")
                if isinstance(mapped_clips, list) and any(
                    clip.get("crop") or clip.get("rotate") or clip.get("flipH") or clip.get("flipV")
                    for clip in mapped_clips if isinstance(clip, dict)
                ):
                    raise HTTPException(status_code=409, detail="Vùng che phụ đề chưa hỗ trợ crop/lật/xoay riêng từng đoạn. Hãy đặt lại các biến đổi này hoặc tắt vùng che rồi xuất lại.")
                ass_content = retime_ass_dialogues(ass_content, mapped_clips, style_filter={"BgStyle"})
                custom_ass = job_dir / "timeline_export_styled.ass"
                atomic_write_text(custom_ass, ass_content, encoding="utf-8")
        except (OSError, ValueError, TypeError) as exc:
            raise HTTPException(status_code=409, detail="Chưa ánh xạ được vùng che phụ đề theo timeline. Hãy áp dụng lại cắt ghép từ Video gốc rồi xuất.") from exc
    if custom_ass and custom_ass.is_file():
        if title_hidden:
            # Captions are now in file time. Hide text AND cover/blur only during
            # titles, leaving the complete immutable SRT snapshot for sidecars.
            custom_content = hide_ass_captions(custom_ass.read_text(encoding="utf-8-sig"), title_hidden)
            custom_ass = job_dir / "title_export_styled.ass"
            atomic_write_text(custom_ass, custom_content, encoding="utf-8")
        clean_ass = escape_ffmpeg_filter_path(custom_ass)
        srt_filter = f",ass='{clean_ass}'"
    elif srt_file and caption_snapshot["translated.srt"]:
        srt_file = job_dir / "studio_export_caption_snapshot.srt"
        burn_caption_text = caption_snapshot["translated.srt"]
        if title_hidden:
            burn_cues = hide_srt_captions(parse_srt(burn_caption_text), title_hidden)
            burn_caption_text = "\n\n".join(
                f"{index}\n{format_srt_timestamp(cue['start'])} --> {format_srt_timestamp(cue['end'])}\n{cue['text']}"
                for index, cue in enumerate(burn_cues, 1)
            ) + "\n"
        atomic_write_text(srt_file, burn_caption_text)
        clean_srt = escape_ffmpeg_filter_path(srt_file)
        style_str = build_ass_force_style(cfg, default_font_size=18)
        if burn_caption_text.strip():
            srt_filter = f",subtitles='{clean_srt}':force_style='{style_str}'"

    # Kiểm tra bất đối xứng thời lượng video vs audio (ngăn ngừa đơ hình ở cuối)
    if timeline_applied and timeline_source_version == "final":
        srt_filter = ""  # Subtitles were already burned into the final source clips.
    stream_durs = probe_stream_durations(str(v_input_path))
    v_dur = stream_durs.get("video")
    a_dur = stream_durs.get("audio") or stream_durs.get("format")
    duration_args = []
    if v_dur and a_dur and (v_dur < a_dur - 1.0):
        logger.info(f"Video {v_input_path} có luồng video ({v_dur:.2f}s) ngắn hơn audio ({a_dur:.2f}s) -> Tự động cắt khớp {v_dur:.2f}s để tránh đơ màn hình")
        duration_args = ["-t", f"{v_dur:.3f}"]

    crop_padding = int(cfg.get("crop_padding", 0))

    if use_anti_reup:
        reup_cfg = cfg if auto_crop_black_bars == bool(cfg.get("auto_crop_black_bars", True)) else {**cfg, "auto_crop_black_bars": auto_crop_black_bars}
        extra_inputs, fc = _build_anti_reup_video_filter(
            v_input_path, reup_cfg, tw, th, srt_filter=srt_filter
        )
    else:
        # Không chống re-up: Xuất kích thước chuẩn
        crop_prefix = ""
        if auto_crop_black_bars:
            crop_box = detect_letterbox_crop(str(v_input_path), padding=crop_padding)
            if crop_box:
                crop_prefix = f"crop={crop_box['w']}:{crop_box['h']}:{crop_box['x']}:{crop_box['y']},"

        srt_edited_after_final = False
        if srt_file and final_video and source_video:
            try:
                srt_edited_after_final = caption_mtimes["translated.srt"] > final_video.stat().st_mtime + 0.5
            except OSError:
                srt_edited_after_final = False

        if final_video and not use_deferred_overlays and not mirror and not localized_export and not ((tts_mix_active or srt_edited_after_final) and source_video) and (not timeline_applied or timeline_source_version == "final"):
            fc = f"[0:v]{crop_prefix}scale={tw}:{th}:force_original_aspect_ratio=decrease,pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2,setsar=1[outv]"
            v_input_path = final_video
        else:
            fc = f"[0:v]{crop_prefix}{flip_str}scale={tw}:{th}:force_original_aspect_ratio=decrease,pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2,setsar=1{srt_filter}[outv]"

    if localized_export:
        from subtitle_blur import read_ass_blur_metadata, build_localized_blur_filter
        from v1_media_streams import probe_main_video
        if custom_ass is None:
            raise HTTPException(status_code=409, detail="Thiếu ASS/geometry để làm mờ nguồn")
        metadata = read_ass_blur_metadata(custom_ass.read_text(encoding="utf-8-sig"))
        if metadata is None:
            raise HTTPException(status_code=409, detail="ASS chưa chứa vùng phụ đề nguồn đã xác minh")
        source_info = probe_main_video(str(v_input_path))
        source_blur_metrics = {}
        blur_chain = build_localized_blur_filter(metadata["boxes"], source_info.width,
                                                 source_info.height, metadata["settings"], prefix="exportblur",
                                                 metrics=source_blur_metrics)
        if blur_chain:
            fc = "[0:v]" + blur_chain + "[export_source];" + fc.replace("[0:v]", "[export_source]")
        # Translated glyphs use the final ASS canvas, after crop/mirror/scale.
        text_blur_metrics = {}
        text_blur = build_localized_blur_filter(metadata.get("text_boxes", []), tw, th,
                                                metadata["settings"], prefix="exporttext", metrics=text_blur_metrics)
        logger.info("Studio localized blur plans source=%s text=%s", source_blur_metrics, text_blur_metrics)
        if text_blur and srt_filter:
            fc = fc.replace(srt_filter, "," + text_blur + srt_filter, 1)

    # Lắp ráp lệnh FFmpeg (gắn deferred overlays/text SAU crop/hflip/scale/anti-reup và TRƯỚC watermark)
    cmd_inputs = ["ffmpeg", "-y", "-i", str(v_input_path)]
    if extra_inputs:
        cmd_inputs.extend(extra_inputs)

    if use_deferred_overlays and (deferred_overlay_clips or deferred_text_clips):
        fc = fc.replace("[outv]", "[preovl]", 1)
        cur_v = "[preovl]"
        job_dir_resolved = job_dir.resolve()
        ovl_res_ratio = 1.0
        pre_sz = timeline_render_map.get("pre_overlay_size") if isinstance(timeline_render_map, dict) else None
        if isinstance(pre_sz, list) and len(pre_sz) == 2:
            try:
                pw, ph = int(pre_sz[0] or 0), int(pre_sz[1] or 0)
                if pw > 0 and ph > 0:
                    ovl_res_ratio = max(0.2, min(6.0, min(tw / pw, th / ph)))
            except (TypeError, ValueError):
                ovl_res_ratio = 1.0
        for i, oc in enumerate(deferred_overlay_clips):
            rel = str(oc.get("asset_rel") or "").strip()
            if not rel:
                continue
            cand = (job_dir / rel).resolve()
            try:
                cand.relative_to(job_dir_resolved)
            except ValueError:
                continue
            if not cand.is_file():
                continue
            img_idx = cmd_inputs.count("-i")
            cmd_inputs.extend(["-i", str(cand)])
            at_out = max(0.0, float(oc.get("at", 0.0) or 0.0))
            dur_out = max(0.1, float(oc.get("dur", 3.0) or 3.0))
            end_out = at_out + dur_out
            pos = oc.get("pos") if isinstance(oc.get("pos"), dict) else {}
            px = min(1.0, max(0.0, float(pos.get("x", 0.5))))
            py = min(1.0, max(0.0, float(pos.get("y", 0.85))))
            scale = min(3.0, max(0.05, float(oc.get("scale", 1.0) or 1.0)))
            eff_scale = max(0.05, min(12.0, scale * ovl_res_ratio))
            opacity = min(1.0, max(0.0, float(oc.get("opacity", 1.0) or 1.0)))
            pre = ["format=rgba"]
            if opacity < 0.999:
                pre.append(f"colorchannelmixer=aa={opacity:.3f}")
            if abs(eff_scale - 1.0) > 1e-3:
                pre.append(f"scale='max(2,trunc(iw*{eff_scale:.4f}/2)*2)':-2")
            fc += f";[{img_idx}:v]{','.join(pre)}[expovi{i}]"
            fc += (
                f";{cur_v}[expovi{i}]overlay=x='main_w*{px:.4f}-w/2':y='main_h*{py:.4f}-h/2'"
                f":enable='between(t,{at_out:.3f},{end_out:.3f})'[expvo{i}]"
            )
            cur_v = f"[expvo{i}]"

        if deferred_text_clips:
            export_text_ass = job_dir / "export_text_clips.ass"
            atomic_write_text(
                export_text_ass,
                _build_text_ass_clips(deferred_text_clips, tw, th),
                encoding="utf-8",
            )
            esc_text_ass = escape_ffmpeg_filter_path(export_text_ass)
            fc += f";{cur_v}subtitles='{esc_text_ass}'[outv]"
        else:
            fc += f";{cur_v}null[outv]"

    # Lồng Watermark mờ mờ cố định ở góc phải nếu được kích hoạt
    wm_filt = build_watermark_filter(cfg, tw, th)
    if wm_filt:
        fc = fc.replace("[outv]", f"{wm_filt}[outv]")

    # Thêm audio input nếu khác video input
    map_audio = "0:a?"
    if audio_input_path is None:
        map_audio = ""
    elif str(audio_input_path) != str(v_input_path):
        audio_idx = cmd_inputs.count("-i")
        cmd_inputs.extend(["-i", str(audio_input_path)])
        map_audio = f"{audio_idx}:a?"

    # P9: trộn bản lồng tiếng AI (manual_tts_track.wav) lên audio xuất — flag từ modal
    if payload.get("tts_mix"):
        tts_wav = job_dir / "manual_tts_track.wav"
        if tts_wav.is_file():
            tts_idx = cmd_inputs.count("-i")
            cmd_inputs.extend(["-i", str(tts_wav)])
            base_has_audio = False
            if map_audio:
                if audio_input_path and str(audio_input_path) == str(v_input_path):
                    base_has_audio = stream_durs.get("audio") is not None
                elif audio_input_path:
                    base_has_audio = probe_stream_durations(str(audio_input_path)).get("audio") is not None
            if map_audio and base_has_audio:
                fc += ";" + _build_tts_mix_filter_lines(map_audio, tts_idx, base_volume=tts_base_volume)
                map_audio = "[expaout]"
            else:
                pad_sfx = f",apad=whole_dur={float(v_dur):.3f}" if (v_dur and float(v_dur) > 0.1) else ""
                fc += f";[{tts_idx}:a]aformat=sample_rates=44100:channel_layouts=stereo{pad_sfx}[expaout]"
                map_audio = "[expaout]"
        else:
            logger.warning("Export tts_mix bật nhưng thiếu manual_tts_track.wav — bỏ qua trộn")

    # Bộ lọc âm FFmpeg (khử ồn / highpass / làm rõ giọng / -16 LUFS) khi xuất trực tiếp không qua timeline apply
    export_af_cfg = None if timeline_applied else _normalize_audio_filters(
        payload.get("audio_filters") or payload.get("audio_enhance")
    )
    if export_af_cfg and map_audio:
        af_chain = _build_audio_filter_chain(export_af_cfg, sample_rate=44100)
        if af_chain:
            if map_audio == "[expaout]":
                fc = fc.replace("[expaout]", "[expaout_preaf]", 1)
                fc += f";[expaout_preaf]{','.join(af_chain)}[expaout]"
            else:
                # Chỉ áp dụng filter graph audio khi nguồn audio thực sự có audio stream
                audio_probe = probe_stream_durations(str(audio_input_path)) if audio_input_path else {}
                if audio_probe.get("audio") is not None:
                    raw_a = map_audio.replace("?", "")
                    fc += f";[{raw_a}]{','.join(af_chain)}[expafout]"
                    map_audio = "[expafout]"

    fps_args = ["-r", fps] if fps in ("24", "30", "60") else []

    if job_ctl is not None:
        try:
            job_ctl["total_dur"] = float(v_dur or a_dur or 0.0)
        except (TypeError, ValueError):
            job_ctl["total_dur"] = 0.0

    _check_export_cancelled(job_ctl)
    _export_stage(job_ctl, 12, "Đang mã hóa video bằng GPU NVENC...")

    # Dense OCR tracks can exceed the Windows command-line length limit.
    filter_path = temp_out.with_suffix(".filters.txt") if len(fc) > 8000 else None
    filter_args = ["-/filter_complex", str(filter_path)] if filter_path else ["-filter_complex", fc]
    try:
        if filter_path:
            filter_path.write_text(fc, encoding="utf-8")

        def build_custom_export_command(encoder_args):
            return cmd_inputs + filter_args + [
                "-map", "[outv]",
            ] + (["-map", map_audio] if map_audio else ["-an"]) + [
                "-c:v",
            ] + encoder_args + fps_args + [
                "-c:a", "aac",
                "-b:a", "192k",
                "-movflags", "+faststart",
                "-shortest",
            ] + duration_args + [
                str(temp_out)
            ]

        def before_custom_export_fallback():
            _check_export_cancelled(job_ctl)
            _export_stage(job_ctl, 15, "GPU lỗi — chuyển mã hóa CPU (libx264)...")

        expect_export_audio = False
        if map_audio:
            if map_audio.startswith("["):
                expect_export_audio = True
            elif audio_input_path and str(audio_input_path) == str(v_input_path):
                expect_export_audio = stream_durs.get("audio") is not None
            elif audio_input_path:
                expect_export_audio = probe_stream_durations(str(audio_input_path)).get("audio") is not None

        success, _ = run_with_encoder_fallback(
            build_custom_export_command,
            [
                "h264_nvenc", "-preset", "p4", "-b:v", f"{bitrate_kbps}k",
                "-maxrate", f"{int(bitrate_kbps * 1.5)}k",
                "-bufsize", f"{bitrate_kbps * 2}k",
            ],
            [
                "libx264", "-preset", "medium", "-b:v", f"{bitrate_kbps}k",
                "-maxrate", f"{int(bitrate_kbps * 1.5)}k",
                "-bufsize", f"{bitrate_kbps * 2}k",
            ],
            run=lambda command: _run_ffmpeg_ctl(
                command, job_ctl,
                timeout=600 if command[command.index("-c:v") + 1] == "h264_nvenc" else 900,
            ),
            ok=lambda result: result.returncode == 0 and _valid_video_file(temp_out, require_audio=expect_export_audio),
            before_fallback=before_custom_export_fallback,
            should_stop=lambda: bool(job_ctl and job_ctl.get("cancelled")),
        )
        _check_export_cancelled(job_ctl)

        if not success:
            raise HTTPException(status_code=500, detail="Không thể xuất video bằng FFmpeg")

        # Gắn Thumbnail vào đầu video nếu người dùng yêu cầu
        thumbnail_offset_s = 0.0
        prepend_thumb = bool(payload.get("prepend_thumbnail", False))
        if prepend_thumb:
            clean_stem = artifact_stem(stem)
            thumb_f = THUMBNAILS_DIR / f"{clean_stem}.jpg"
            if not thumb_f.is_file() and job_dir.is_dir() and (job_dir / "thumbnail.jpg").is_file():
                thumb_f = job_dir / "thumbnail.jpg"
            if thumb_f.is_file():
                try:
                    _export_stage(job_ctl, 86, "Đang ghép thumbnail vào đầu video...")
                    intro_duration = max(0.2, min(5.0, float(payload.get("thumbnail_duration_s", 0.8))))
                    if _prepend_thumbnail_file(temp_out, thumb_f, intro_duration, job_ctl=job_ctl):
                        thumbnail_offset_s = intro_duration
                except Exception as e_prep:
                    logger.warning(f"Không thể ghép thumbnail vào video xuất {out_path}: {e_prep}")
                _check_export_cancelled(job_ctl)

        _export_stage(job_ctl, 96, "Đang hoàn tất file xuất...")
        with _EXPORT_JOBS_LOCK:
            _check_export_cancelled(job_ctl)
            atomic_replace_file(temp_out, out_path)
            if job_ctl is not None:
                job_ctl["published"] = True
    except BaseException:
        try:
            if temp_out.is_file():
                temp_out.unlink()
        except OSError as _phase6_exc:
            logger.debug('Suppressed error in workflow_api._execute_custom_export (temp_out.is_file): %s', type(_phase6_exc).__name__, exc_info=False)
        raise
    finally:
        if filter_path:
            filter_path.unlink(missing_ok=True)

    # Xuất kèm file SRT nếu người dùng yêu cầu
    exported_srt_path = ""
    if export_srt:
        srt_target = out_dir / f"{out_path.stem}.srt"
        orig_text = caption_snapshot["original.srt"]
        trans_text = caption_snapshot["translated.srt"]
        sidecar_text = None
        if srt_type == "chinese" and orig_text is not None:
            sidecar_text = orig_text
        elif srt_type == "bilingual" and (trans_text is not None or orig_text is not None):
            sidecar_text = _compose_bilingual_srt(parse_srt(orig_text or ""), parse_srt(trans_text or ""))
        elif trans_text is not None:
            sidecar_text = trans_text
        if sidecar_text is not None:
            atomic_write_text(srt_target, sidecar_text, encoding="utf-8-sig")
            exported_srt_path = str(srt_target)

    if exported_srt_path and thumbnail_offset_s > 0:
        shifted = parse_srt(srt_target.read_text(encoding="utf-8-sig"))
        shifted_srt = "\n\n".join(
            f"{index}\n{format_srt_timestamp(row['start'] + thumbnail_offset_s)} --> "
            f"{format_srt_timestamp(row['end'] + thumbnail_offset_s)}\n{row['text']}"
            for index, row in enumerate(shifted, 1)
        )
        atomic_write_text(srt_target, shifted_srt + ("\n" if shifted_srt else ""), encoding="utf-8-sig")

    size_mb = round(out_path.stat().st_size / (1024 * 1024), 2)
    return {
        "status": "ok",
        "message": f"Xuất video thành công ({resolution}, {bitrate_kbps} kbps, {fps} fps)",
        "output_file": str(out_path).replace("\\", "/"),
        "filename": out_path.name,
        "size_mb": size_mb,
        "exported_srt": exported_srt_path.replace("\\", "/") if exported_srt_path else "",
        "stream_url": stream_file_url(out_path)
    }
