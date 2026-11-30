"""
v1_auto_voice.py - Khóa giọng đọc video duy nhất (Tool V1 - Codex Plan)

Nguyên tắc:
1. Mỗi video chỉ chọn giọng MỘT LẦN dựa trên người nói đầu tiên được nhận diện đủ tin cậy.
2. Khóa giọng đó cho toàn bộ các câu trong video từ đầu đến cuối.
3. Người nói tiếp theo (dù đổi nam/nữ) TUYỆT ĐỐI KHÔNG làm đổi giọng video.
4. Quy tắc ánh xạ:
   - Người nói đầu là NỮ -> Khóa CapCut Mai (capcut-BV562_streaming, param: BV562_streaming).
   - Người nói đầu là NAM -> Khóa Thanh Niên Tự Tin (CapCut capcut-BV075_streaming, param: BV075_streaming).
   - Không xác định / nhiễu / quá ngắn -> Fallback về giọng mặc định cấu hình (CapCut Mai); ghi log rõ ràng.
5. Snapshot & Persistence:
   - Lưu lựa chọn vào voice_lock.json trong thư mục job (out_dir).
   - Khi resume, retry, hoặc chạy nền: Luôn đọc trực tiếp từ voice_lock.json đã lưu,
     đảm bảo không bị nhảy giọng kể cả khi cấu hình toàn cục thay đổi.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from config.paths import repo_root
from .v1_dual_voice_analysis import ANALYSIS_VERSION

logger = logging.getLogger("v1_auto_voice")

VOICE_FEMALE_ID = "capcut-BV562_streaming"
VOICE_FEMALE_PARAM = "BV562_streaming"
VOICE_MALE_ID = "capcut-BV075_streaming"
VOICE_MALE_PARAM = "BV075_streaming"
VOICE_LOCK_FILENAME = "voice_lock.json"

PITCH_BOUNDARY_HZ = 180.0  # < 180 Hz la nam, >= 180 Hz la nu
MIN_VOICED_FRAMES = 12     # It nhat ~12 voiced frames (~120ms am thanh huu thanh)
MIN_SEGMENT_DURATION = 0.4  # Do dai toi thieu de phan tich (giay)
CONFIDENCE_THRESHOLD = 0.70  # Nguong tin cay de khoa theo gioi tinh vs fallback


def _get_start_sec(seg: Any) -> float:
    if hasattr(seg, "start"):
        s = seg.start
        return s.total_seconds() if hasattr(s, "total_seconds") else float(s)
    if isinstance(seg, dict) and "start" in seg:
        s = seg["start"]
        return s.total_seconds() if hasattr(s, "total_seconds") else float(s)
    return 0.0


def _get_end_sec(seg: Any) -> float:
    if hasattr(seg, "end"):
        e = seg.end
        return e.total_seconds() if hasattr(e, "total_seconds") else float(e)
    if isinstance(seg, dict) and "end" in seg:
        e = seg["end"]
        return e.total_seconds() if hasattr(e, "total_seconds") else float(e)
    return 0.0


def _get_content(seg: Any) -> str:
    if hasattr(seg, "content"):
        return str(seg.content or "")
    if isinstance(seg, dict) and "content" in seg:
        return str(seg["content"] or "")
    if isinstance(seg, dict) and "text" in seg:
        return str(seg["text"] or "")
    return ""


def _get_index(seg: Any, default: int = 1) -> int:
    if hasattr(seg, "index"):
        try:
            return int(seg.index)
        except Exception:
            pass
    if isinstance(seg, dict) and "index" in seg:
        try:
            return int(seg["index"])
        except Exception:
            pass
    return default


_AUDIO_WAVEFORM_CACHE: Dict[Tuple[str, int, int, int], Tuple[np.ndarray, int]] = {}


def extract_segment_audio_slice(
    audio_path: str | Path,
    start_sec: float,
    end_sec: float,
    target_sr: int = 16000,
) -> Optional[Tuple[np.ndarray, int]]:
    """Trich xuat doan mau audio [start_sec, end_sec] tai sample rate muc tieu (co cache waveform RAM cho Dual Voice)."""
    if not audio_path or not os.path.exists(str(audio_path)):
        return None
    try:
        import librosa
        path_obj = Path(audio_path).resolve()
        stat = path_obj.stat()
        cache_key = (str(path_obj), int(stat.st_mtime_ns), int(stat.st_size), int(target_sr))
        duration = max(float(end_sec) - float(start_sec), 0.1)
        offset = max(0.0, float(start_sec))

        # Neu file am thanh <= 25 MB (~12 phut WAV 16kHz), cache toan bo mang 1D de cat lat cuc nhanh cho Dual Voice
        if stat.st_size <= 25 * 1024 * 1024:
            cached = _AUDIO_WAVEFORM_CACHE.get(cache_key)
            if cached is None:
                y_full, sr = librosa.load(str(path_obj), sr=target_sr)
                while len(_AUDIO_WAVEFORM_CACHE) >= 2:
                    _AUDIO_WAVEFORM_CACHE.pop(next(iter(_AUDIO_WAVEFORM_CACHE)))
                _AUDIO_WAVEFORM_CACHE[cache_key] = (y_full, sr)
            else:
                y_full, sr = cached
            s_idx = max(0, int(round(offset * sr)))
            e_idx = min(len(y_full), int(round((offset + duration) * sr)))
            y = y_full[s_idx:e_idx]
        else:
            y, sr = librosa.load(
                str(path_obj),
                sr=target_sr,
                offset=offset,
                duration=duration,
            )
        if len(y) < sr * 0.1:
            return None
        return y, sr
    except Exception as exc:
        logger.debug(
            "Khong the trich xuat audio slice tu %s (%.2f-%.2f): %s",
            audio_path, start_sec, end_sec, exc
        )
        return None


def estimate_f0_pitch(y: np.ndarray, sr: int) -> Tuple[float, int, float, str, float]:
    """
    Uoc luong cao do co ban (F0) su dung Parselmouth (Praat) voi fallback sang librosa.yin.
    Tra ve: (median_f0, voiced_frame_count, confidence, gender, mean_hnr)
    """
    if y is None or len(y) < sr * 0.1:
        return 0.0, 0, 0.0, "unknown", -99.0

    voiced_f0 = np.array([])
    mean_hnr = -99.0
    # 1. Parselmouth (Praat) - tieu chuan vang speech science
    try:
        import parselmouth
        snd = parselmouth.Sound(y.astype(np.float64), sampling_frequency=sr)
        # Kiem tra do hai hoa am thanh (Harmonics-to-Noise Ratio - HNR)
        hnr = snd.to_harmonicity()
        mean_hnr = float(parselmouth.praat.call(hnr, 'Get mean', 0, 0))
        # Am thoai con nguoi luon co HNR > 3.0 dB (thuong 10-25 dB). Nhieu trang co HNR < 0 dB.
        if mean_hnr >= 3.0:
            pitch = snd.to_pitch_cc(pitch_floor=75, pitch_ceiling=350, voicing_threshold=0.45)
            v = pitch.selected_array['frequency']
            voiced_f0 = v[(v >= 75) & (v <= 340)]
    except Exception as e:
        logger.debug("Parselmouth gap loi: %s; thu tiep librosa.yin", e)

    # 2. Fallback sang librosa.yin neu parselmouth khong tim thay khung thoai
    if len(voiced_f0) == 0:
        try:
            import librosa
            flatness = float(np.mean(librosa.feature.spectral_flatness(y=y)))
            if flatness <= 0.4:  # Bo qua neu la tieng on (spectral flatness cao)
                f0 = librosa.yin(y, fmin=75, fmax=350, sr=sr)
                voiced_f0 = f0[(f0 >= 75) & (f0 <= 340)]
        except Exception as e:
            logger.debug("librosa.yin gap loi: %s", e)

    if len(voiced_f0) < MIN_VOICED_FRAMES:
        return 0.0, len(voiced_f0), 0.0, "unknown", mean_hnr

    median_f0 = float(np.median(voiced_f0))
    voiced_count = len(voiced_f0)

    # Quy tac phan dinh:
    # Giong nam VN pho bien: 85 - 165 Hz (Nam Minh: 127 Hz, BV075: 165 Hz)
    # Giong nu VN pho bien: 200 - 260 Hz (Hoai My: 202 Hz, Mai BV562: 246 Hz)
    if median_f0 < 175.0:
        gender = "male"
        confidence = min(0.98, 0.80 + max(0.0, 165.0 - median_f0) * 0.005)
    elif median_f0 >= 185.0:
        gender = "female"
        confidence = min(0.98, 0.80 + max(0.0, median_f0 - 195.0) * 0.005)
    else:
        # Vung giap ranh (175 - 185 Hz)
        gender = "male" if median_f0 < 180.0 else "female"
        confidence = 0.55

    # Dieu chinh theo so luong voiced frame de tang do tin cay
    frame_scale = min(1.0, voiced_count / 30.0)
    confidence = float(np.clip(confidence * frame_scale, 0.0, 1.0))

    return median_f0, voiced_count, confidence, gender, mean_hnr


def detect_first_speaker_gender(
    audio_path: Optional[str | Path],
    srt_segments: Sequence[Any],
    backup_audio_path: Optional[str | Path] = None,
    **kwargs,
) -> Tuple[str, float, float, int]:
    """
    Nhan dien gioi tinh DUY NHAT dua tren cau thoai DAU TIEN thuc su trong video (Codex Plan).
    TUYET DOI KHONG nhay sang cau thu 2, 3 de tranh nham nguoi noi khac gioi xuat hien sau.
    Thu ca vocals_audio va original_audio tren dung cau dau tien de co tin hieu am hoc tot nhat.
    Neu cau dau khong du tin cay (conf < CONFIDENCE_THRESHOLD), kich hoat fallback an toan.
    """
    if not srt_segments:
        logger.info("Khong co phan doan phu de de nhan dien nguoi noi.")
        return "unknown", 0.0, 0.0, -1

    first_candidate = None
    for seg in srt_segments:
        start_s = _get_start_sec(seg)
        end_s = _get_end_sec(seg)
        content = _get_content(seg).strip()
        idx = _get_index(seg, 1)
        duration = max(0.0, end_s - start_s)
        # Bắt ngay câu thoại đầu tiên có từ ngữ, không nhảy qua câu ngắn sang người thứ 2
        if re.search(r'\w', content):
            first_candidate = (idx, start_s, end_s, content, duration)
            break

    if not first_candidate:
        logger.info("Khong tim thay doan phu de co loi thoai o dau video.")
        return "unknown", 0.0, 0.0, -1

    idx, start_s, end_s, content, dur = first_candidate
    logger.info("Phan tich am hoc cho cau thoai dau tien #%d [%.2f-%.2f]: '%s'", idx, start_s, end_s, content[:40])

    primary_path = Path(audio_path) if audio_path and Path(audio_path).is_file() else None
    secondary_path = Path(backup_audio_path) if backup_audio_path and Path(backup_audio_path).is_file() else None

    if not primary_path and not secondary_path:
        logger.warning("Khong tim thay file am thanh hop le de phan tich giong.")
        return "unknown", 0.0, 0.0, idx

    best_result = ("unknown", 0.0, 0.0, idx)

    # 1. Thu tren vocals_path (am thanh giong sach tach tu Demucs)
    if primary_path:
        slice_voc = extract_segment_audio_slice(primary_path, start_s, end_s)
        if slice_voc is not None:
            y_voc, sr_voc = slice_voc
            f0_voc, cnt_voc, conf_voc, gen_voc, hnr_voc = estimate_f0_pitch(y_voc, sr_voc)
            if 158.0 <= f0_voc <= 208.0 and cnt_voc >= 10 and hnr_voc >= 3.0:
                try:
                    from .v1_speaker_embedding import refine_ambiguous_pitch_gender
                    gen_voc, conf_voc = refine_ambiguous_pitch_gender(
                        y_voc, sr_voc, f0_voc, gen_voc, conf_voc
                    )
                except Exception as emb_err:
                    logger.debug("Formant/CAM++ disambiguation skipped on vocals: %s", emb_err)
            logger.debug(
                "Cau #%d (vocals): F0=%.1f, count=%d, conf=%.2f, gender=%s, HNR=%.1f",
                idx, f0_voc, cnt_voc, conf_voc, gen_voc, hnr_voc
            )
            if conf_voc > best_result[1]:
                best_result = (gen_voc, conf_voc, f0_voc, idx)

    # 2. Thu tren original_audio neu vocals chua dat do tin cay cao hoac HNR thap
    # (Vi Demucs co the da cat mat tan so giong noi khi tach nhac)
    if secondary_path and (best_result[1] < CONFIDENCE_THRESHOLD or best_result[0] == "unknown"):
        slice_orig = extract_segment_audio_slice(secondary_path, start_s, end_s)
        if slice_orig is not None:
            y_orig, sr_orig = slice_orig
            f0_orig, cnt_orig, conf_orig, gen_orig, hnr_orig = estimate_f0_pitch(y_orig, sr_orig)
            if 158.0 <= f0_orig <= 208.0 and cnt_orig >= 10 and hnr_orig >= 3.0:
                try:
                    from .v1_speaker_embedding import refine_ambiguous_pitch_gender
                    gen_orig, conf_orig = refine_ambiguous_pitch_gender(
                        y_orig, sr_orig, f0_orig, gen_orig, conf_orig
                    )
                except Exception as emb_err:
                    logger.debug("Formant/CAM++ disambiguation skipped on original: %s", emb_err)
            logger.debug(
                "Cau #%d (original): F0=%.1f, count=%d, conf=%.2f, gender=%s, HNR=%.1f",
                idx, f0_orig, cnt_orig, conf_orig, gen_orig, hnr_orig
            )
            if conf_orig > best_result[1]:
                best_result = (gen_orig, conf_orig, f0_orig, idx)

    # 3. Danh gia ket qua tren DUY NHAT cau dau
    gen, conf, f0, _ = best_result
    if conf >= CONFIDENCE_THRESHOLD:
        logger.info(
            "✅ Nhận diện thành công người nói đầu tiên (câu #%d): %s (F0=%.1f Hz, độ tin cậy=%.2f)",
            idx, "NỮ" if gen == "female" else "NAM", f0, conf
        )
        return gen, conf, f0, idx

    logger.info(
        "⚠️ Câu thoại đầu tiên (câu #%d) không đủ độ tin cậy (conf=%.2f, F0=%.1f Hz). "
        "KHÔNG phân tích các câu sau để tránh nhầm người nói tiếp theo. Kích hoạt fallback an toàn.",
        idx, conf, f0
    )
    return "unknown", conf, f0, idx


def infer_gender_from_script_context(video_path: Optional[str | Path], srt_segments: Sequence[Any]) -> Tuple[str, float]:
    """
    Infer gender from script content when first speaker analysis returns 'unknown'.
    Female keywords: makeup, fashion, beauty, cooking, family, baby, etc.
    Male keywords: automotive, tech, gaming, military, history, sports, etc.
    Returns: (gender, confidence) with female as default if unclear.
    """
    video_name = Path(video_path).stem if video_path else ""
    text = f"{video_name} " + " ".join(_get_content(seg) for seg in srt_segments if _get_content(seg))
    lower_text = text.lower()
    female_terms = ["化妆", "眼线", "美妆", "口红", "穿搭", "bjd", "娃娃", "妈妈", "美女", "姐姐", "妹妹",
                    "护肤", "美甲", "甜品", "教程", "可爱", "超萌", "仙女", "闺蜜", "怀孕", "宝宝",
                    "makeup", "fashion", "beauty", "cooking", "baby", "mom", "doll"]
    male_terms = ["汽车", "男装", "兄弟", "足球", "篮球", "数码", "显卡", "电脑", "硬核", "大叔", "评测",
                  "游戏", "王者", "军事", "历史", "钓鱼", "auto", "tech", "gaming", "military", "history"]
    female_score = sum(1 for t in female_terms if t in lower_text)
    male_score = sum(1 for t in male_terms if t in lower_text)
    if female_score >= max(male_score, 1):
        conf = min(0.92, 0.70 + female_score * 0.03)
        return "female", round(conf, 3)
    elif male_score > female_score:
        conf = min(0.92, 0.70 + male_score * 0.03)
        return "male", round(conf, 3)
    return "female", 0.70


def classify_all_segments_gender(
    srt_segments: Sequence[Any],
    vocals_path: Optional[str | Path] = None,
    original_audio_path: Optional[str | Path] = None,
    *,
    return_details: bool = False,
) -> Dict:
    """Classify each cue independently; uncertain cues remain explicitly unknown."""
    from .v1_dual_voice_analysis import classify_dialogue
    details = classify_dialogue(
        srt_segments, vocals_path, original_audio_path,
        read_slice=extract_segment_audio_slice, estimate=estimate_f0_pitch,
        get_start=_get_start_sec, get_end=_get_end_sec,
        get_index=_get_index, get_content=_get_content,
    )
    # CAM++ 512-D speaker verification for borderline cues when both male & female anchors exist
    probe_audio = vocals_path if (vocals_path and Path(vocals_path).is_file()) else (
        original_audio_path if (original_audio_path and Path(original_audio_path).is_file()) else None
    )
    if probe_audio and details:
        try:
            from .v1_speaker_embedding import (
                check_camplus_readiness,
                cosine_similarity,
                extract_speaker_embedding,
            )
            unknown_ids = [
                cid for cid, ev in details.items()
                if ev.get("gender") == "unknown"
                and ev.get("reason") in ("insufficient_voiced_evidence", "too_few_reliable_windows", "no_reliable_source")
            ]
            male_anchors = [
                cid for cid, ev in details.items()
                if ev.get("gender") == "male" and float(ev.get("confidence", 0.0)) >= 0.82
            ]
            female_anchors = [
                cid for cid, ev in details.items()
                if ev.get("gender") == "female" and float(ev.get("confidence", 0.0)) >= 0.82
            ]
            if unknown_ids and male_anchors and female_anchors and check_camplus_readiness()[0]:
                seg_by_id = {_get_index(s, pos + 1): s for pos, s in enumerate(srt_segments)}

                def _anchor_centroid(anchor_ids):
                    vecs = []
                    ranked = sorted(
                        anchor_ids,
                        key=lambda i: max(0.0, _get_end_sec(seg_by_id[i]) - _get_start_sec(seg_by_id[i])) if i in seg_by_id else 0.0,
                        reverse=True,
                    )[:3]
                    for aid in ranked:
                        seg_obj = seg_by_id.get(aid)
                        if seg_obj is None:
                            continue
                        sl = extract_segment_audio_slice(probe_audio, _get_start_sec(seg_obj), min(_get_end_sec(seg_obj), _get_start_sec(seg_obj) + 8.0))
                        if sl is not None:
                            emb = extract_speaker_embedding(sl[0], sl[1])
                            if emb is not None:
                                vecs.append(emb)
                    if not vecs:
                        return None
                    mean_v = np.mean(np.stack(vecs, axis=0), axis=0)
                    norm = float(np.linalg.norm(mean_v))
                    return (mean_v / norm).astype(np.float32) if norm > 1e-8 else None

                m_cent = _anchor_centroid(male_anchors)
                f_cent = _anchor_centroid(female_anchors)
                if m_cent is not None and f_cent is not None:
                    for uid in unknown_ids:
                        seg_obj = seg_by_id.get(uid)
                        if seg_obj is None:
                            continue
                        st_s, en_s = _get_start_sec(seg_obj), _get_end_sec(seg_obj)
                        if en_s - st_s < 0.45:
                            continue
                        sl = extract_segment_audio_slice(probe_audio, st_s, min(en_s, st_s + 8.0))
                        if sl is None:
                            continue
                        emb = extract_speaker_embedding(sl[0], sl[1])
                        if emb is None:
                            continue
                        sim_m = cosine_similarity(emb, m_cent)
                        sim_f = cosine_similarity(emb, f_cent)
                        if sim_m >= 0.72 and (sim_m - sim_f) >= 0.14:
                            details[uid] = dict(
                                details[uid],
                                gender="male",
                                confidence=round(min(0.92, sim_m), 3),
                                reason="camplus_speaker_verified",
                            )
                        elif sim_f >= 0.72 and (sim_f - sim_m) >= 0.14:
                            details[uid] = dict(
                                details[uid],
                                gender="female",
                                confidence=round(min(0.92, sim_f), 3),
                                reason="camplus_speaker_verified",
                            )
        except Exception as spk_err:
            logger.debug("CAM++ dialogue speaker verification skipped: %s", spk_err)
    return details if return_details else {
        index: evidence["gender"] for index, evidence in details.items()
    }


CONFIG_FILENAME = "v1_auto_voice.json"


def _resolve_control_dirs(workspace: Optional[str] = None) -> List[Path]:
    """
    Xác định tất cả các thư mục control trong workspace được yêu cầu để đảm bảo đồng bộ 100% (Codex Point 1).
    Nếu workspace có cả workspace/bot_system/control và workspace/control, trả về cả hai để đồng bộ.
    """
    if workspace:
        base_ws = Path(workspace)
    else:
        ws_env = os.getenv("AUTODUB_WORKSPACE")
        base_ws = Path(ws_env) if ws_env else repo_root() / "workspace"

    found_dirs: List[Path] = []
    seen = set()
    for sub in ["bot_system/control", "control"]:
        p = base_ws / sub
        if p.is_dir():
            resolved_str = str(p.resolve())
            if resolved_str not in seen:
                seen.add(resolved_str)
                found_dirs.append(p)

    if not found_dirs:
        # Nếu chưa thư mục nào tồn tại trong workspace này, dùng workspace/control chuẩn
        default_dir = base_ws / "control"
        found_dirs.append(default_dir)

    return found_dirs


def get_auto_voice_config_path(workspace: Optional[str] = None) -> Path:
    """Trả về file config ở thư mục control chính (ưu tiên thư mục đã có file)."""
    dirs = _resolve_control_dirs(workspace)
    for d in dirs:
        p = d / CONFIG_FILENAME
        if p.is_file():
            return p
    return dirs[0] / CONFIG_FILENAME


def get_auto_voice_config(workspace: Optional[str] = None) -> Dict[str, Any]:
    """Đọc cấu hình Auto Voice (enabled, female_voice_id, male_voice_id, dual_voice) từ thư mục control."""
    dirs = _resolve_control_dirs(workspace)
    for d in dirs:
        cfg_path = d / CONFIG_FILENAME
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                return {
                    "enabled": bool(data.get("enabled", True)),
                    "female_voice_id": str(data.get("female_voice_id") or VOICE_FEMALE_ID),
                    "male_voice_id": str(data.get("male_voice_id") or VOICE_MALE_ID),
                    "dual_voice": bool(data.get("dual_voice", False)),
                    "updated_at": str(data.get("updated_at", "")),
                    "updated_by": str(data.get("updated_by", "")),
                }
            except Exception as e:
                logger.warning("Không thể đọc cấu hình %s: %s", cfg_path, e)
    return {
        "enabled": True,
        "female_voice_id": VOICE_FEMALE_ID,
        "male_voice_id": VOICE_MALE_ID,
        "dual_voice": False,
        "updated_at": "",
        "updated_by": "default",
    }


def get_auto_voice_enabled(workspace: Optional[str] = None) -> bool:
    """Đọc trạng thái Auto Voice từ các thư mục control khả dụng."""
    return get_auto_voice_config(workspace)["enabled"]


def set_auto_voice_config(
    enabled: Optional[bool] = None,
    female_voice_id: Optional[str] = None,
    male_voice_id: Optional[str] = None,
    dual_voice: Optional[bool] = None,
    updated_by: str = "system",
    workspace: Optional[str] = None
) -> bool:
    """
    Ghi đồng bộ và nguyên tử trạng thái & cấu hình giọng Auto Voice vào TẤT CẢ các thư mục control hiện hữu.
    """
    dirs = _resolve_control_dirs(workspace)
    current = get_auto_voice_config(workspace)
    if enabled is not None:
        current["enabled"] = bool(enabled)
    if female_voice_id is not None:
        current["female_voice_id"] = str(female_voice_id)
    if male_voice_id is not None:
        current["male_voice_id"] = str(male_voice_id)
    if dual_voice is not None:
        current["dual_voice"] = bool(dual_voice)
    current.setdefault("dual_voice", False)
    current["updated_at"] = datetime.now(timezone.utc).isoformat()
    current["updated_by"] = str(updated_by)

    payload_json = json.dumps(current, indent=2, ensure_ascii=False)
    success_count = 0

    for d in dirs:
        cfg_path = d / CONFIG_FILENAME
        tmp = cfg_path.with_name(f"{cfg_path.name}.tmp.{uuid.uuid4().hex}")
        try:
            d.mkdir(parents=True, exist_ok=True)
            tmp.write_text(payload_json, encoding="utf-8")
            os.replace(tmp, cfg_path)
            # Kiểm tra xác thực đọc lại dữ liệu vừa ghi
            verify_data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if bool(verify_data.get("enabled")) != bool(current["enabled"]):
                raise IOError(f"Xác nhận ghi file {cfg_path} thất bại: giá trị không khớp mong muốn")
            success_count += 1
            logger.info("Đã đồng bộ cấu hình Auto Voice: enabled=%s, female=%s, male=%s (bởi %s) tại %s",
                        current["enabled"], current["female_voice_id"], current["male_voice_id"], updated_by, cfg_path)
        except Exception as e:
            logger.error("Lỗi khi lưu cấu hình auto voice tại %s: %s", cfg_path, e)
            try:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
            except Exception:
                pass
            return False

    return success_count > 0


def set_auto_voice_enabled(enabled: bool, updated_by: str = "system", workspace: Optional[str] = None) -> bool:
    """Wrapper tương thích ngược."""
    return set_auto_voice_config(enabled=enabled, updated_by=updated_by, workspace=workspace)


def get_auto_voice_mode(workspace: Optional[str] = None) -> str:
    return "auto" if get_auto_voice_enabled(workspace) else "manual"


def get_manual_voice_info(workspace: Optional[str] = None) -> Dict[str, Any]:
    try:
        import voice_selection
        return voice_selection.selected()
    except Exception as e:
        logger.warning("Không thể lấy giọng thủ công đang chọn: %s", e)
        return {
            "id": "capcut-BV562_streaming",
            "source": "capcut",
            "param": "BV562_streaming",
            "label": "CapCut · Mai (Chí Mai)"
        }



_FILE_SHA256_CACHE: Dict[Tuple[str, int, int, int], str] = {}


def compute_file_sha256(file_path: Optional[str | Path], max_bytes: int = 16 * 1024 * 1024) -> str:
    """Tính SHA-256 nội dung file nhanh và chính xác làm fingerprint gắn với snapshot."""
    if not file_path:
        return ""
    p = Path(file_path)
    if not p.is_file():
        return ""
    try:
        st = p.stat()
        size = int(st.st_size)
        cache_key = (str(p.resolve()), int(st.st_mtime_ns), size, int(max_bytes))
        cached = _FILE_SHA256_CACHE.get(cache_key)
        if cached is not None:
            return cached
        hasher = hashlib.sha256()
        hasher.update(str(size).encode("utf-8"))
        with open(p, "rb") as f:
            if size <= max_bytes:
                hasher.update(f.read())
            else:
                half = max_bytes // 2
                hasher.update(f.read(half))
                f.seek(max(0, size - half))
                hasher.update(f.read(half))
        digest = hasher.hexdigest()
        while len(_FILE_SHA256_CACHE) >= 32:
            _FILE_SHA256_CACHE.pop(next(iter(_FILE_SHA256_CACHE)))
        _FILE_SHA256_CACHE[cache_key] = digest
        return digest
    except Exception as e:
        logger.warning("Không thể tính hash file %s: %s", p, e)
        return ""


def _get_catalog(workspace: Optional[str] = None) -> List[Dict[str, Any]]:
    """Lấy danh mục giọng từ control dir hoặc voice_selection module."""
    try:
        import voice_selection
        supported = voice_selection.SUPPORTED_TTS_SOURCES
    except Exception:
        supported = {"capcut", "vieneu", "vie-tts", "edge", "fpt"}
    dirs = _resolve_control_dirs(workspace)
    for d in dirs:
        cat_file = d / "voice_catalog.json"
        if cat_file.is_file():
            try:
                items = json.loads(cat_file.read_text(encoding="utf-8"))
                if isinstance(items, list):
                    filtered = [
                        v for v in items
                        if isinstance(v, dict) and v.get("source") in supported
                    ]
                    if filtered:
                        return filtered
            except Exception:
                pass
    try:
        import voice_selection
        return voice_selection.catalog()
    except Exception:
        return []


def resolve_locked_voice(
    gender: str,
    confidence: float,
    median_f0: float,
    first_seg_index: int,
    workspace: Optional[str] = None,
    default_voice_id: Optional[str] = None,
    voice_mode: str = "auto",
    voice_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Quy tắc quyết định giọng (Unified Decision Matrix):
    - Chế độ MANUAL: Dùng trực tiếp giọng thủ công đang chọn, không nhận diện.
    - Chế độ AUTO:
      + Đọc cấu hình female_voice_id (mặc định: CapCut Mai) và male_voice_id (mặc định: Thanh Niên Tự Tin).
      + Câu thoại đầu là NỮ -> Dùng giọng nữ đã cấu hình.
      + Câu thoại đầu là NAM -> Dùng giọng nam đã cấu hình.
      + Câu đầu không chắc (conf < 0.70) -> Fallback về giọng thủ công đang chọn, ghi log rõ lý do.
    """

    # 1. CHẾ ĐỘ THỦ CÔNG (MANUAL MODE)
    if voice_mode == "manual":
        import voice_selection
        cfg_voice = (voice_config or {}).get("manual_voice") or voice_selection.selected()
        v_id = cfg_voice["id"]
        v_source = cfg_voice.get("source", "capcut")
        v_param = cfg_voice.get("param", "BV562_streaming")
        v_label = cfg_voice.get("label", "CapCut · Mai")

        logger.info("Chế độ Manual: Dùng trực tiếp giọng thủ công đã chọn: %s (%s). Bỏ qua bước nhận diện F0/HNR.", v_label, v_id)
        return {
            "voice_id": v_id,
            "voice_source": v_source,
            "voice_param": str(v_param),
            "voice_label": f"{v_label} (Chế độ thủ công)",
            "detected_gender": "manual",
            "confidence": 1.0,
            "median_f0": 0.0,
            "first_segment_index": 0,
            "rule": "manual_selection",
            "voice_mode": "manual",
        }

    # 2. CHẾ ĐỘ TỰ ĐỘNG (AUTO MODE)
    auto_cfg = voice_config if voice_config is not None else get_auto_voice_config(workspace)
    cfg_female_id = auto_cfg.get("female_voice_id") or VOICE_FEMALE_ID
    cfg_male_id = auto_cfg.get("male_voice_id") or VOICE_MALE_ID
    catalog = _get_catalog(workspace)

    # 2.1 NGUOI NOI DAU LA NU
    if gender == "female" and confidence >= CONFIDENCE_THRESHOLD:
        chosen = next((v for v in catalog if v.get("id") == cfg_female_id), None)
        if not chosen:
            chosen = next((v for v in catalog if v.get("id") == VOICE_FEMALE_ID), None) or (catalog[0] if catalog else None)

        v_id = chosen["id"] if chosen else VOICE_FEMALE_ID
        v_source = chosen["source"] if chosen else "capcut"
        v_param = chosen["param"] if chosen else VOICE_FEMALE_PARAM
        v_label = chosen["label"] if chosen else "CapCut · Mai"

        return {
            "voice_id": v_id,
            "voice_source": v_source,
            "voice_param": str(v_param),
            "voice_label": f"{v_label} (Khóa theo giọng nữ đầu video)",
            "detected_gender": "female",
            "confidence": confidence,
            "median_f0": median_f0,
            "first_segment_index": first_seg_index,
            "rule": f"first_speaker_female_{v_source}",
            "voice_mode": "auto",
        }

    # 2.2 NGUOI NOI DAU LA NAM
    if gender == "male" and confidence >= CONFIDENCE_THRESHOLD:
        chosen = next((v for v in catalog if v.get("id") == cfg_male_id), None)
        if not chosen:
            chosen = next((v for v in catalog if v.get("id") == VOICE_MALE_ID), None) or (catalog[0] if catalog else None)

        v_id = chosen["id"] if chosen else VOICE_MALE_ID
        v_source = chosen["source"] if chosen else "capcut"
        v_param = chosen["param"] if chosen else VOICE_MALE_PARAM
        v_label = chosen["label"] if chosen else "CapCut · Thanh Niên Tự Tin"

        return {
            "voice_id": v_id,
            "voice_source": v_source,
            "voice_param": str(v_param),
            "voice_label": f"{v_label} (Khóa theo giọng nam đầu video)",
            "detected_gender": "male",
            "confidence": confidence,
            "median_f0": median_f0,
            "first_segment_index": first_seg_index,
            "rule": f"first_speaker_male_{v_source}",
            "voice_mode": "auto",
        }

    # 4. CHẾ ĐỘ TỰ ĐỘNG - CÂU ĐẦU KHÔNG XÁC ĐỊNH CHẮC (UNKNOWN) -> FALLBACK VỀ GIỌNG THỦ CÔNG
    import voice_selection
    cfg_voice = (voice_config or {}).get("manual_voice") or voice_selection.selected()
    v_id = cfg_voice["id"]
    v_source = cfg_voice["source"]
    v_param = cfg_voice["param"]
    v_label = cfg_voice["label"]

    logger.info(
        "Chế độ Auto Voice: Câu đầu không xác định chắc giới tính (conf=%.2f < %.2f, F0=%.1f Hz, gender=%s). "
        "Lý do fallback: Âm thanh câu đầu mờ/ồn hoặc không đủ điều kiện phân loại cao độ. "
        "Chuyển sang giọng thủ công đang chọn: %s (%s).",
        confidence, CONFIDENCE_THRESHOLD, median_f0, gender, v_label, v_id
    )

    return {
        "voice_id": v_id,
        "voice_source": v_source,
        "voice_param": str(v_param),
        "voice_label": f"{v_label} (Fallback do câu đầu không xác định chắc giới tính)",
        "detected_gender": gender,
        "confidence": confidence,
        "median_f0": median_f0,
        "first_segment_index": first_seg_index,
        "rule": "fallback_manual_choice_unknown_first_speaker",
        "voice_mode": "auto",
    }


def voice_lock_is_female(lock: Dict[str, Any]) -> bool:
    gender = str(lock.get("detected_gender") or "").strip().lower()
    if gender == "female":
        return True
    if gender in ("male", "dual"):
        return False
    if lock.get("voice_source") in ("vieneu", "vie-tts"):
        from .vieneu_tts_service import get_vieneu_voice_metadata
        meta = get_vieneu_voice_metadata(str(lock.get("voice_id") or lock.get("voice_param") or ""))
        if meta:
            return str(meta.get("gender") or "").lower() == "female"
    return "nữ" in str(lock.get("voice_label") or "").lower()


def female_output_dir_for_job(out_dir: str | Path) -> Optional[Path]:
    try:
        lock = json.loads((Path(out_dir) / VOICE_LOCK_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(lock, dict) or not voice_lock_is_female(lock):
        return None
    from config.env import env_str
    raw = env_str("V1_FEMALE_OUTPUT_DIR", r"D:\Vẽ").strip()
    if not raw:
        return None
    target = Path(raw)
    if not target.is_dir():
        logger.warning("V1_FEMALE_OUTPUT_DIR không tồn tại, dùng thư mục mặc định: %s", raw)
        return None
    return target


def get_locked_voice(
    out_dir: str | Path,
    expected_video_hash: Optional[str] = None,
    expected_mode: Optional[str] = None,
    expected_dual_voice: Optional[bool] = None,
    expected_job_id: Optional[str] = None,
    expected_config_hash: Optional[str] = None,
    expected_cue_hash: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Kiem tra va doc voice_lock.json neu da ton tai trong thu muc job va hop le."""
    lock_file = Path(out_dir) / VOICE_LOCK_FILENAME
    if lock_file.is_file():
        try:
            data = json.loads(lock_file.read_text(encoding="utf-8"))
            required = ["voice_id", "voice_source", "voice_param"]
            if not all(data.get(k) for k in required):
                logger.warning("File snapshot khóa giọng %s thiếu trường bắt buộc.", lock_file)
                return None
            data.setdefault("rule_version", "v1_codex_voice_snapshot_1.0")

            if expected_job_id and data.get("job_id") != expected_job_id:
                return None
            if not expected_job_id and expected_config_hash and data.get("config_hash"):
                if data["config_hash"] != expected_config_hash:
                    return None

            if expected_video_hash and data.get("video_hash"):
                if data["video_hash"] != expected_video_hash:
                    logger.info("Video hash không khớp (cũ=%s, mới=%s); bỏ qua snapshot cũ.", data["video_hash"][:8], expected_video_hash[:8])
                    return None

            if expected_mode and data.get("voice_mode"):
                if data["voice_mode"] != expected_mode:
                    logger.info("Chế độ giọng đổi từ %s sang %s; bỏ qua snapshot cũ.", data["voice_mode"], expected_mode)
                    return None

            if expected_dual_voice is not None and bool(data.get("dual_voice", False)) != expected_dual_voice:
                logger.info("Chế độ Dual Voice đổi từ %s sang %s; bỏ qua snapshot cũ.", data.get("dual_voice", False), expected_dual_voice)
                return None

            if expected_cue_hash:
                saved_hash = data.get("cue_hash")
                if saved_hash and saved_hash != expected_cue_hash:
                    return None
                # Preserve frozen legacy jobs on resume; a fresh selection uses
                # the new evidence policy and records the cue fingerprint.
                if not saved_hash and not expected_job_id:
                    return None

            if data.get("voice_source") in ("vieneu", "vie-tts"):
                try:
                    from .vieneu_tts_service import is_vieneu_package_available
                    vieneu_ready = is_vieneu_package_available()
                except Exception:
                    vieneu_ready = False
                if not vieneu_ready:
                    logger.info("Voice source 'vieneu' không khả dụng trong Tool V1; bỏ qua snapshot cũ để chọn lại giọng hợp lệ.")
                    return None

            return data
        except Exception as e:
            logger.warning("Không thể đọc file khóa giọng %s: %s", lock_file, e)
    return None


def decide_video_voice(
    out_dir: str | Path,
    srt_segments: Sequence[Any],
    vocals_path: Optional[str | Path] = None,
    original_audio_path: Optional[str | Path] = None,
    video_path: Optional[str | Path] = None,
    voice_mode: Optional[str] = None,
    workspace: Optional[str] = None,
    default_voice_id: Optional[str] = None,
    force_reselect: bool = False,
    job_id: Optional[str] = None,
    voice_config: Optional[Dict[str, Any]] = None,
    visual_sub_to_speech: bool = False,
    defer_script_fallback: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Hàm quyết định giọng chung (Unified Voice Decision Function - Codex Plan):
    - Chế độ Auto: Phân tích câu thoại đầu -> Chọn và lưu snapshot (Nữ -> CapCut Mai; Nam -> BV075; Unknown -> thủ công).
    - Chế độ Dual Voice: Phân vai Nam & Nữ theo từng câu trong cùng 1 video.
    - Chế độ Manual: Lấy giọng đã chọn thủ công -> Lưu snapshot (Thời gian phân tích = 0s, không chạy pitch).
    - Snapshot gắn với hash nội dung video và chế độ.
    - Nếu ghi snapshot thất bại, dừng trước TTS (fail-closed).
    """
    out_dir_path = Path(out_dir)
    out_dir_path.mkdir(parents=True, exist_ok=True)
    lock_file = out_dir_path / VOICE_LOCK_FILENAME

    raw_mode = (voice_mode or get_auto_voice_mode(workspace) or "auto").strip().lower()
    dialogue_mode_requested = raw_mode in ("dialogue", "smart_dialogue", "dual") or (
        os.getenv("V1_VOICE_DIALOGUE_MODE", "").strip().lower() in ("1", "true", "yes", "dialogue", "smart_dialogue")
    )
    actual_mode = "auto" if raw_mode in ("dialogue", "smart_dialogue", "dual") else raw_mode
    auto_cfg = voice_config if voice_config is not None else get_auto_voice_config(workspace)
    is_dual = bool(auto_cfg.get("dual_voice", False)) or dialogue_mode_requested
    if defer_script_fallback and is_dual and actual_mode != "manual":
        return None
    resolved_job_id = job_id or out_dir_path.name
    content_hash = compute_file_sha256(video_path or original_audio_path)
    snapshot_cfg = {
        "dual_voice": is_dual,
        "female_voice_id": auto_cfg.get("female_voice_id"),
        "male_voice_id": auto_cfg.get("male_voice_id"),
        "manual_voice": auto_cfg.get("manual_voice"),
        "dialogue_mode": dialogue_mode_requested,
    }
    cue_hash = None
    if is_dual and actual_mode != "manual":
        snapshot_cfg["analysis_version"] = ANALYSIS_VERSION
        cues = [(_get_index(seg, pos), _get_start_sec(seg), _get_end_sec(seg), _get_content(seg))
                for pos, seg in enumerate(srt_segments, 1)]
        if len({cue[0] for cue in cues}) != len(cues):
            raise ValueError("Duplicate subtitle cue IDs; cannot route voices safely")
        cue_hash = hashlib.sha256(json.dumps(cues, ensure_ascii=False).encode("utf-8")).hexdigest()
    if visual_sub_to_speech:
        snapshot_cfg["visual_sub_to_speech"] = True
    config_hash = hashlib.sha256(json.dumps(
        snapshot_cfg,
        sort_keys=True, ensure_ascii=False, default=str,
    ).encode("utf-8")).hexdigest()
    # OCR-recovered cues carry no trustworthy speaker audio; BGM pitch analysis
    # would otherwise lock the wrong gender.
    visual_only_transcript = (
        bool(visual_sub_to_speech)
        and bool(srt_segments)
        and all(getattr(seg, "visual_sub_to_speech", False) for seg in srt_segments)
    )

    # 1. Kiểm tra snapshot đã tồn tại và hợp lệ
    if not force_reselect:
        existing = get_locked_voice(
            out_dir_path,
            expected_video_hash=content_hash if content_hash else None,
            expected_mode=actual_mode,
            expected_dual_voice=is_dual if actual_mode != "manual" else False,
            expected_job_id=job_id,
            expected_config_hash=config_hash,
            expected_cue_hash=cue_hash,
        )
        if existing:
            logger.info(
                "🔒 Giữ nguyên quyết định giọng đã khóa cho video: %s (id=%s, nguồn=%s, mode=%s, dual=%s, rule=%s)",
                existing.get("voice_label"),
                existing.get("voice_id"),
                existing.get("voice_source"),
                existing.get("voice_mode"),
                existing.get("dual_voice", False),
                existing.get("rule"),
            )
            return existing

    # 2. Xử lý theo từng chế độ
    pitch_elapsed = 0.0
    if actual_mode == "manual":
        # MANUAL: Không nạp librosa, không tính cao độ, thời gian = 0.0s
        locked = resolve_locked_voice(
            gender="manual",
            confidence=1.0,
            median_f0=0.0,
            first_seg_index=0,
            workspace=workspace,
            default_voice_id=default_voice_id,
            voice_config=voice_config,
            voice_mode="manual",
        )
        locked["dual_voice"] = False
    elif is_dual:
        # DUAL VOICE: Phân vai Nam & Nữ trong cùng 1 video
        t0 = time.perf_counter()
        logger.info("👥 Chế độ Dual Voice đang BẬT: Đang phân loại giọng Nam/Nữ theo từng câu thoại...")
        if visual_only_transcript:
            logger.info("🎙️ Visual OCR transcript: bỏ phân tích âm học trên nhạc nền, dùng ngữ cảnh nội dung.")
            gender_evidence = {
                _get_index(seg, pos + 1): {
                    "gender": "unknown", "confidence": 0.0, "median_f0": 0.0,
                    "reason": "visual_ocr_transcript",
                }
                for pos, seg in enumerate(srt_segments)
            }
        else:
            gender_evidence = classify_all_segments_gender(
                srt_segments=srt_segments,
                vocals_path=vocals_path,
                original_audio_path=original_audio_path,
                return_details=True,
            )
        gender_map = {i: evidence["gender"] for i, evidence in gender_evidence.items()}
        # A short reply may be the other speaker. Temporal neighbours alone
        # cannot resolve unknown, conflicting or mixed acoustic evidence.
        dual_context_reason = ""
        if visual_sub_to_speech and not any(
            gender in ("male", "female") for gender in gender_map.values()
        ):
            inferred_gender, inferred_conf = infer_gender_from_script_context(video_path, srt_segments)
            logger.info(
                "🎙️ Video không lời thoại -> suy luận giọng theo ngữ cảnh nội dung: %s (conf=%.2f)",
                inferred_gender.upper(), inferred_conf,
            )
            dual_context_reason = f"visual_sub_to_speech_context_gender:{inferred_gender}"
            for pos, seg in enumerate(srt_segments):
                seg_idx = _get_index(seg, pos + 1)
                gender_map[seg_idx] = inferred_gender
                gender_evidence[seg_idx] = dict(
                    gender_evidence.get(seg_idx, {}),
                    gender=inferred_gender,
                    confidence=inferred_conf,
                    reason=dual_context_reason,
                )
        pitch_elapsed = time.perf_counter() - t0

        female_voice_info = resolve_locked_voice(
            gender="female",
            confidence=1.0,
            median_f0=220.0,
            first_seg_index=0,
            workspace=workspace,
            default_voice_id=default_voice_id,
            voice_config=voice_config,
            voice_mode="auto",
        )
        male_voice_info = resolve_locked_voice(
            gender="male",
            confidence=1.0,
            median_f0=120.0,
            first_seg_index=0,
            workspace=workspace,
            default_voice_id=default_voice_id,
            voice_config=voice_config,
            voice_mode="auto",
        )

        same_voice_for_both_roles = female_voice_info["voice_id"] == male_voice_info["voice_id"]
        if same_voice_for_both_roles:
            logger.warning(
                "Dual Voice: male/female roles use the same configured voice %s; auto-correcting to ensure distinct voices",
                female_voice_info["voice_id"]
            )
            shared_id = str(female_voice_info.get("voice_id", "")).lower()
            if shared_id == VOICE_FEMALE_ID.lower() or "female" in shared_id or "mai" in shared_id or "nu" in shared_id:
                cfg_override = dict(voice_config or {})
                cfg_override["male_voice_id"] = VOICE_MALE_ID
                male_voice_info = resolve_locked_voice(
                    gender="male",
                    confidence=1.0,
                    median_f0=120.0,
                    first_seg_index=0,
                    workspace=workspace,
                    default_voice_id=VOICE_MALE_ID,
                    voice_config=cfg_override,
                    voice_mode="auto",
                )
            else:
                cfg_override = dict(voice_config or {})
                cfg_override["female_voice_id"] = VOICE_FEMALE_ID
                female_voice_info = resolve_locked_voice(
                    gender="female",
                    confidence=1.0,
                    median_f0=220.0,
                    first_seg_index=0,
                    workspace=workspace,
                    default_voice_id=VOICE_FEMALE_ID,
                    voice_config=cfg_override,
                    voice_mode="auto",
                )
            same_voice_for_both_roles = female_voice_info["voice_id"] == male_voice_info["voice_id"]
            if same_voice_for_both_roles:
                male_voice_info = {
                    "voice_id": VOICE_MALE_ID,
                    "voice_source": "capcut",
                    "voice_param": VOICE_MALE_PARAM,
                    "voice_label": "CapCut · Thanh Niên Tự Tin (Khóa theo giọng nam đầu video)",
                    "detected_gender": "male",
                    "confidence": 1.0,
                    "median_f0": 120.0,
                    "first_segment_index": 0,
                    "rule": "first_speaker_male_capcut",
                    "voice_mode": "auto",
                }
                same_voice_for_both_roles = False
            logger.info(
                "Dual Voice: Phân vai rõ rệt -> Nữ: %s (%s), Nam: %s (%s)",
                female_voice_info.get("voice_id"), female_voice_info.get("voice_label"),
                male_voice_info.get("voice_id"), male_voice_info.get("voice_label")
            )
        fallback_voice_info = None
        segment_voices = {}
        # Pitch alone can assign a high male voice (or low female voice) to
        # the same role as the other speaker. Surface that ambiguity without
        # inventing a second speaker or changing frozen voice assignments.
        known_roles = {g for g in gender_map.values() if g in ("male", "female")}
        single_detected_role = (
            len(gender_map) >= 2 and len(known_roles) == 1
            and not visual_only_transcript and not dual_context_reason
        )
        review_indices = [
            i for i, g in gender_map.items() if g == "unknown" or single_detected_role
        ]
        for position, seg in enumerate(srt_segments, 1):
            seg_idx = _get_index(seg, position)
            g = gender_map.get(seg_idx, "unknown")
            if g == "female":
                chosen_v = female_voice_info
            elif g == "male":
                chosen_v = male_voice_info
            else:
                if fallback_voice_info is None:
                    fallback_voice_info = resolve_locked_voice(
                        gender="manual", confidence=1.0, median_f0=0.0,
                        first_seg_index=0, workspace=workspace,
                        default_voice_id=default_voice_id,
                        voice_config=voice_config, voice_mode="manual",
                    )
                chosen_v = fallback_voice_info
                logger.warning("Dual Voice cue #%s unresolved (%s); configured fallback %s, not a gender guess",
                               seg_idx, gender_evidence.get(seg_idx, {}).get("reason"), chosen_v["voice_id"])

            try:
                setattr(seg, "voice_source", chosen_v["voice_source"])
                setattr(seg, "voice_param", chosen_v["voice_param"])
                setattr(seg, "voice_id", chosen_v["voice_id"])
                setattr(seg, "gender", g)
            except Exception:
                pass
            if isinstance(seg, dict):
                seg["voice_source"] = chosen_v["voice_source"]
                seg["voice_param"] = chosen_v["voice_param"]
                seg["voice_id"] = chosen_v["voice_id"]
                seg["gender"] = g

            segment_voices[str(seg_idx)] = {
                "source": chosen_v["voice_source"],
                "param": str(chosen_v["voice_param"]),
                "id": chosen_v["voice_id"],
                "gender": g,
                "label": chosen_v.get("voice_label", ""),
                "confidence": gender_evidence.get(seg_idx, {}).get("confidence", 0.0),
                "reason": gender_evidence.get(seg_idx, {}).get("reason", "missing_cue"),
                "needs_voice_review": seg_idx in review_indices,
                "voice_review_reason": (
                    "dual_voice_single_detected_role" if single_detected_role and g != "unknown"
                    else gender_evidence.get(seg_idx, {}).get("reason", "missing_cue")
                    if g == "unknown" else ""
                ),
            }

        female_cnt = sum(1 for g in gender_map.values() if g == "female")
        male_cnt = sum(1 for g in gender_map.values() if g == "male")
        logger.info(
            "👥 Kết quả phân vai: %d câu NỮ (giọng: %s), %d câu NAM (giọng: %s)",
            female_cnt, female_voice_info.get("voice_id"), male_cnt, male_voice_info.get("voice_id")
        )

        f_lbl = female_voice_info.get("voice_label", "").split("(")[0].strip()
        m_lbl = male_voice_info.get("voice_label", "").split("(")[0].strip()
        locked = {
            "voice_id": female_voice_info["voice_id"],
            "voice_source": female_voice_info["voice_source"],
            "voice_param": str(female_voice_info["voice_param"]),
            "voice_label": f"Phân vai ({f_lbl} 👩 & {m_lbl} 👨)",
            "detected_gender": "dual",
            "confidence": min((e["confidence"] for e in gender_evidence.values()), default=0.0),
            "median_f0": 0.0,
            "first_segment_index": 0,
            "rule": "dual_voice_dialogue",
            "voice_mode": "auto",
            "dual_voice": True,
            "segment_voices": segment_voices,
            "gender_evidence": {str(i): evidence for i, evidence in gender_evidence.items()},
            "unresolved_segment_indices": [i for i, gender in gender_map.items() if gender == "unknown"],
            "analysis_version": ANALYSIS_VERSION,
            "requires_voice_review": bool(review_indices),
            "review_segment_indices": review_indices,
            "voice_review_policy": "single_role_review_1",
            "same_voice_for_both_roles": same_voice_for_both_roles,
        }
        if dual_context_reason:
            locked["reason"] = dual_context_reason
    else:
        # AUTO SINGLE VOICE: Phân tích âm học duy nhất câu thoại đầu tiên
        t0 = time.perf_counter()
        if visual_only_transcript:
            logger.info("🎙️ Visual OCR transcript: bỏ phân tích âm học trên nhạc nền, dùng ngữ cảnh nội dung.")
            gender, confidence, median_f0 = "unknown", 0.0, 0.0
            seg_idx = _get_index(srt_segments[0], 1)
        else:
            gender, confidence, median_f0, seg_idx = detect_first_speaker_gender(
                audio_path=vocals_path,
                srt_segments=srt_segments,
                backup_audio_path=original_audio_path,
            )
        pitch_elapsed = time.perf_counter() - t0
        logger.info(
            "⏱️ Thời gian phân tích cao độ giọng câu đầu: %.3f giây (gender=%s, conf=%.2f, F0=%.1f)",
            pitch_elapsed, gender, confidence, median_f0
        )

        context_reason = ""
        if visual_sub_to_speech and (gender == "unknown" or confidence < CONFIDENCE_THRESHOLD):
            if defer_script_fallback:
                return None  # Resolve from the final translated script at stage 6.
            inferred_gender, inferred_conf = infer_gender_from_script_context(video_path, srt_segments)
            logger.info("🎙️ Video không lời thoại -> suy luận theo ngữ cảnh nội dung: %s (conf=%.2f)", inferred_gender.upper(), inferred_conf)
            gender = inferred_gender
            confidence = inferred_conf
            context_reason = f"visual_sub_to_speech_context_gender:{inferred_gender}"

        locked = resolve_locked_voice(
            gender=gender,
            confidence=confidence,
            median_f0=median_f0,
            first_seg_index=seg_idx,
            workspace=workspace,
            default_voice_id=default_voice_id,
            voice_config=voice_config,
            voice_mode="auto",
        )
        locked["dual_voice"] = False
        if context_reason:
            locked["reason"] = context_reason

    # 3. Gắn metadata snapshot đầy đủ
    if cue_hash is not None:
        locked["cue_hash"] = cue_hash
    locked["job_id"] = resolved_job_id
    locked["video_hash"] = content_hash
    locked["voice_mode"] = actual_mode
    locked["config_hash"] = config_hash
    locked["analysis_time_sec"] = round(pitch_elapsed, 4)
    locked["rule_version"] = "v1_codex_voice_snapshot_2.0"
    locked["locked_at"] = datetime.now(timezone.utc).isoformat()

    # 4. Ghi snapshot nguyên tử (atomic write). Nếu thất bại, DỪNG TRƯỚC TTS (Codex Requirement)
    tmp_file = out_dir_path / f"{VOICE_LOCK_FILENAME}.tmp.{uuid.uuid4().hex}"
    try:
        tmp_file.write_text(json.dumps(locked, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_file, lock_file)
        logger.info(
            "🔒 Đã ghi snapshot quyết định giọng thành công vào %s: %s (id=%s, mode=%s)",
            lock_file, locked.get("voice_label"), locked.get("voice_id"), actual_mode
        )
    except Exception as e:
        logger.error("Không thể ghi snapshot vào %s: %s", lock_file, e)
        raise RuntimeError(f"Lỗi nghiêm trọng: Không thể lưu snapshot quyết định giọng vào {lock_file}: {e}")

    return locked


def lock_video_voice(
    out_dir: str | Path,
    srt_segments: Sequence[Any],
    vocals_path: Optional[str | Path] = None,
    original_audio_path: Optional[str | Path] = None,
    workspace: Optional[str] = None,
    default_voice_id: Optional[str] = None,
    force_reselect: bool = False,
    video_path: Optional[str | Path] = None,
    voice_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Wrapper tương thích ngược gọi decide_video_voice."""
    return decide_video_voice(
        out_dir=out_dir,
        srt_segments=srt_segments,
        vocals_path=vocals_path,
        original_audio_path=original_audio_path,
        video_path=video_path,
        voice_mode=voice_mode,
        workspace=workspace,
        default_voice_id=default_voice_id,
        force_reselect=force_reselect,
    )
