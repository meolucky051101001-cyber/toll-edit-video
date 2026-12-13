# -*- coding: utf-8 -*-
"""
VieNeu-TTS / Vie-TTS Service for Tool V1.
Cung cấp dịch vụ tổng hợp giọng đọc tiếng Việt chất lượng cao (VieNeu 48k & Vie-TTS catalog),
hỗ trợ thread-safe lock cho GPU inference và fallback thông minh sang CapCut TTS / Edge TTS
khi môi trường chưa cài đặt gói vieneu nội bộ.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from config.env import env_flag

logger = logging.getLogger(__name__)

# Singleton Vieneu engine instance & thread-safe lock for GPU inference
_vieneu_instance: Optional[Any] = None
_vieneu_lock = threading.Lock()
_chi_mai_registered = False

CAPCUT_BACKUP_VOICE = "BV562_streaming"
CLONED_CHI_MAI_VOICE_ID = "vieneu-chimai"
CLONED_CHI_MAI_PARAM = "Chi Mai"
CLONED_CHI_MAI_REF_PATH = Path(__file__).resolve().parents[1] / "assets" / "ref_chi_mai.wav"
CLONED_CHI_MAI_PROFILE_PATH = Path(__file__).resolve().parents[1] / "assets" / "chi_mai_profile.json"
CHI_MAI_CLARITY_FILTER = (
    "highpass=f=90,"
    "equalizer=f=280:width_type=q:width=1.2:g=-1.2,"
    "equalizer=f=3600:width_type=q:width=1.2:g=2.0,"
    "treble=g=1.2:f=7500,"
    "alimiter=limit=0.88:level=disabled"
)

VIENEU_PAUSE_PROFILE = "punct-v1"
VIENEU_MIN_CLAUSE_WORDS = 2
_CLAUSE_BREAK_RE = re.compile(r"([,;:]|[.!?…]+)(?=\s+\S)")

# Curated voice catalog for Tool V1 Dashboard, Bot & Pipeline
VIENEU_CURATED_VOICES: List[Dict[str, Any]] = [
    {
        "id": CLONED_CHI_MAI_VOICE_ID,
        "label": "VieNeu · Chị Mai (Clone CapCut 48k)",
        "source": "vieneu",
        "param": CLONED_CHI_MAI_PARAM,
        "gender": "female",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Clone giọng Chị Mai CapCut chạy offline trên GPU, không độ trễ API",
    },
    {
        "id": "vieneu-haidang",
        "label": "VieNeu · Hải Đăng (Nam Bắc 48k)",
        "source": "vieneu",
        "param": "Hải Đăng",
        "gender": "male",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Bắc · Phong cách tự nhiên, truyền cảm",
    },
    {
        "id": "vieneu-maianh",
        "label": "VieNeu · Mai Anh (Nữ Bắc 48k)",
        "source": "vieneu",
        "param": "Mai Anh",
        "gender": "female",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Bắc · Phong cách tin tức, sắc sảo",
    },
    {
        "id": "vieneu-trucly",
        "label": "VieNeu · Trúc Ly (Nữ Bắc 48k)",
        "source": "vieneu",
        "param": "Trúc Ly",
        "gender": "female",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Bắc · Phong cách tự nhiên, dịu dàng",
    },
    {
        "id": "vieneu-thienminh",
        "label": "VieNeu · Thiện Minh (Nam Kể chuyện 48k)",
        "source": "vieneu",
        "param": "Thiện Minh",
        "gender": "male",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Bắc · Phong cách kể chuyện, kịch tính",
    },
    {
        "id": "vieneu-thuydung",
        "label": "VieNeu · Thùy Dung (Nữ Nam 48k)",
        "source": "vieneu",
        "param": "Thùy Dung",
        "gender": "female",
        "region": "Nam",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Nam · Phong cách tin tức, phóng sự",
    },
    {
        "id": "vieneu-adambua",
        "label": "VieNeu · Adam Bựa (Nam Hài hước 48k)",
        "source": "vieneu",
        "param": "Adam bựa",
        "gender": "male",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Bắc · Phong cách tự nhiên, dí dỏm",
    },
    {
        "id": "vieneu-thaison",
        "label": "VieNeu · Thái Sơn (Nam Nam 48k)",
        "source": "vieneu",
        "param": "Thái Sơn",
        "gender": "male",
        "region": "Nam",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Nam · Phong cách kể chuyện, review phim",
    },
    {
        "id": "vieneu-phamtuyen",
        "label": "VieNeu · Phạm Tuyên (Nam Trầm ấm 48k)",
        "source": "vieneu",
        "param": "Phạm Tuyên",
        "gender": "male",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Bắc · Phong cách tự nhiên, trầm ấm",
    },
    {
        "id": "vieneu-ngochuyen",
        "label": "VieNeu · Ngọc Huyền (Nữ Tự nhiên 48k)",
        "source": "vieneu",
        "param": "Ngọc Huyền",
        "gender": "female",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Bắc · Giọng đọc tự nhiên, cuốn hút",
    },
    {
        "id": "vieneu-ngoctran",
        "label": "VieNeu · Ngọc Trân (Nữ Miền Trung 48k)",
        "source": "vieneu",
        "param": "Ngọc Trân",
        "gender": "female",
        "region": "Trung",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Trung · Phong cách tự nhiên mộc mạc",
    },
    {
        "id": "vieneu-quangson",
        "label": "VieNeu · Quang Sơn (Nam Miền Trung 48k)",
        "source": "vieneu",
        "param": "Quang Sơn",
        "gender": "male",
        "region": "Trung",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Trung · Phong cách tự nhiên, chân chất",
    },
    {
        "id": "vieneu-myduyen",
        "label": "VieNeu · Mỹ Duyên (Nữ Nam Đọc truyện 48k)",
        "source": "vieneu",
        "param": "Mỹ Duyên",
        "gender": "female",
        "region": "Nam",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Nam · Phong cách đọc truyện truyền cảm",
    },
    {
        "id": "vieneu-quynhanh",
        "label": "VieNeu · Quỳnh Anh (Nữ Bắc Đọc truyện 48k)",
        "source": "vieneu",
        "param": "Quỳnh Anh",
        "gender": "female",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Bắc · Phong cách đọc truyện, tâm sự",
    },
    {
        "id": "vieneu-thanhbinh",
        "label": "VieNeu · Thanh Bình (Nam Kể chuyện 48k)",
        "source": "vieneu",
        "param": "Thanh Bình",
        "gender": "male",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Bắc · Phong cách kể chuyện chậm rãi",
    },
    {
        "id": "vieneu-thientamduc",
        "label": "VieNeu · Thiền Tâm Đức (Nam Bắc Kể chuyện 48k)",
        "source": "vieneu",
        "param": "Thiền Tâm Đức",
        "gender": "male",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Bắc · Phong cách kể chuyện",
    },
    {
        "id": "vieneu-minhduc",
        "label": "VieNeu · Minh Đức (Nam Bắc Tin tức 48k)",
        "source": "vieneu",
        "param": "Minh Đức",
        "gender": "male",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Bắc · Phong cách tin tức",
    },
    {
        "id": "vieneu-xuanvinh",
        "label": "VieNeu · Xuân Vĩnh (Nam Bắc Tự nhiên 48k)",
        "source": "vieneu",
        "param": "Xuân Vĩnh",
        "gender": "male",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Bắc · Phong cách tự nhiên",
    },
    {
        "id": "vieneu-quoctuan",
        "label": "VieNeu · Quốc Tuấn (Nam Bắc Tự nhiên 48k)",
        "source": "vieneu",
        "param": "Quốc Tuấn",
        "gender": "male",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Bắc · Phong cách tự nhiên",
    },
    {
        "id": "vieneu-adam",
        "label": "VieNeu · Adam (Nam Miền Nam Tự nhiên 48k)",
        "source": "vieneu",
        "param": "Adam",
        "gender": "male",
        "region": "Nam",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Nam · Giọng đọc tự nhiên",
    },
    {
        "id": "vieneu-minhtriet",
        "label": "VieNeu · Minh Triết (Nam Miền Nam Tin tức 48k)",
        "source": "vieneu",
        "param": "Minh Triết",
        "gender": "male",
        "region": "Nam",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Nam · Phong cách tin tức",
    },
    {
        "id": "vieneu-ductri",
        "label": "VieNeu · Đức Trí (Nam Miền Nam Đọc truyện 48k)",
        "source": "vieneu",
        "param": "Đức Trí",
        "gender": "male",
        "region": "Nam",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nam · Nam · Phong cách đọc truyện",
    },
    {
        "id": "vieneu-ngoclinh",
        "label": "VieNeu · Ngọc Linh (Nữ Bắc Kể chuyện 48k)",
        "source": "vieneu",
        "param": "Ngọc Linh",
        "gender": "female",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Bắc · Phong cách kể chuyện",
    },
    {
        "id": "vieneu-doantrang",
        "label": "VieNeu · Đoan Trang (Nữ Bắc Tự nhiên 48k)",
        "source": "vieneu",
        "param": "Đoan Trang",
        "gender": "female",
        "region": "Bắc",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Bắc · Phong cách tự nhiên",
    },
    {
        "id": "vieneu-thucdoan",
        "label": "VieNeu · Thục Đoan (Nữ Miền Nam Kể chuyện 48k)",
        "source": "vieneu",
        "param": "Thục Đoan",
        "gender": "female",
        "region": "Nam",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Nam · Phong cách kể chuyện",
    },
    {
        "id": "vieneu-kimthanh",
        "label": "VieNeu · Kim Thanh (Nữ Miền Nam Đọc truyện 48k)",
        "source": "vieneu",
        "param": "Kim Thanh",
        "gender": "female",
        "region": "Nam",
        "fallback_capcut": CAPCUT_BACKUP_VOICE,
        "description": "Nữ · Nam · Phong cách đọc truyện",
    },
]


def is_vieneu_package_available() -> bool:
    """Kiểm tra gói vieneu có được cài đặt trong môi trường Python hay không."""
    return importlib.util.find_spec("vieneu") is not None


def get_vieneu_voice_metadata(voice_param_or_id: str) -> Optional[Dict[str, Any]]:
    """Tìm thông tin metadata giọng VieNeu theo ID hoặc param name."""
    vp_clean = (voice_param_or_id or "").strip()
    for item in VIENEU_CURATED_VOICES:
        if item["id"] == vp_clean or item["param"].lower() == vp_clean.lower():
            return item
    for item in VIENEU_CURATED_VOICES:
        if vp_clean.lower() in item["param"].lower() or item["param"].lower() in vp_clean.lower():
            return item
    return None


def get_vieneu_tts_instance() -> Any:
    """Lazy singleton loader for VieNeu-TTS v3 Turbo."""
    global _vieneu_instance
    if _vieneu_instance is None:
        with _vieneu_lock:
            if _vieneu_instance is None:
                if not is_vieneu_package_available():
                    raise RuntimeError("Gói Python vieneu chưa được cài đặt trong môi trường này")
                ct2_loaded_before_torch = "ctranslate2" in sys.modules and "torch" not in sys.modules
                import vieneu
                if ct2_loaded_before_torch and "torch" in sys.modules:
                    try:
                        sys.modules["torch"].backends.cudnn.enabled = False
                    except Exception:
                        pass
                logger.info("⏳ Đang khởi tạo VieNeu-TTS v3 Turbo engine (GPU/CUDA)...")
                _vieneu_instance = vieneu.Vieneu(mode="v3turbo")
                logger.info("✅ VieNeu-TTS v3 Turbo engine đã sẵn sàng!")
    return _vieneu_instance


def split_punctuation_clauses(text: str) -> List[Tuple[str, Optional[str]]]:
    parts: List[Tuple[str, Optional[str]]] = []
    start = 0
    for m in _CLAUSE_BREAK_RE.finditer(text):
        gap = "sentence" if m.group(1)[0] in ".!?…" else "minor"
        parts.append((text[start:m.end()].strip(), gap))
        start = m.end()
    parts.append((text[start:].strip(), None))
    parts = [(clause, gap) for clause, gap in parts if clause]
    merged: List[Tuple[str, Optional[str]]] = []
    for clause, gap in parts:
        if merged and len(merged[-1][0].split()) < VIENEU_MIN_CLAUSE_WORDS:
            clause = merged.pop()[0] + " " + clause
        merged.append((clause, gap))
    if len(merged) > 1 and len(merged[-1][0].split()) < VIENEU_MIN_CLAUSE_WORDS:
        clause, gap = merged.pop()
        merged[-1] = (merged[-1][0] + " " + clause, gap)
    return merged


def vieneu_pause_seconds() -> Dict[str, float]:
    from config.env import env_float

    def clamp(value: float) -> float:
        return min(1.5, max(0.0, value))

    return {
        "minor": clamp(env_float("V1_VIENEU_COMMA_PAUSE_S", 0.30)),
        "sentence": clamp(env_float("V1_VIENEU_SENTENCE_PAUSE_S", 0.40)),
    }


def vieneu_prosody_signature() -> list:
    if not env_flag("V1_VIENEU_PUNCT_PAUSES", True):
        return ["off"]
    pauses = vieneu_pause_seconds()
    return [VIENEU_PAUSE_PROFILE, pauses["minor"], pauses["sentence"]]


def _edge_silence(wav: Any, sr: int, thresh_db: float = -45.0, win_s: float = 0.01) -> Tuple[int, int]:
    import numpy as np

    n = int(wav.size)
    win = max(1, int(sr * win_s))
    count = n // win
    if count == 0:
        return n, 0
    env = np.abs(wav[: count * win].astype(np.float32)).reshape(count, win).mean(axis=1)
    voiced = np.flatnonzero(env > 10 ** (thresh_db / 20.0))
    if voiced.size == 0:
        return n, 0
    lead = int(voiced[0]) * win
    tail = n - min(n, (int(voiced[-1]) + 1) * win)
    return lead, tail


def join_clauses_with_pauses(wavs: List[Any], gaps: List[Optional[str]], sample_rate: int, edge_keep_s: float = 0.02) -> Any:
    import numpy as np

    pauses = vieneu_pause_seconds()
    keep = int(edge_keep_s * sample_rate)
    items = []
    for i, w in enumerate(wavs):
        w = np.asarray(w, dtype=np.float32).reshape(-1)
        if w.size:
            items.append((w, gaps[i - 1] if 0 < i <= len(gaps) else None))
    out: List[Any] = []
    prev_tail = 0
    last = len(items) - 1
    for i, (w, gap_before) in enumerate(items):
        lead, tail = _edge_silence(w, sample_rate)
        a = max(0, lead - keep) if i > 0 else 0
        b = w.size - (max(0, tail - keep) if i < last else 0)
        if i > 0:
            pause = pauses.get(gap_before or "", pauses["minor"])
            zeros = int(pause * sample_rate) - min(prev_tail, keep) - min(lead, keep)
            out.append(np.zeros(max(0, zeros), dtype=np.float32))
        out.append(w[a:b])
        prev_tail = tail
    if not out:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(out).astype(np.float32, copy=False)


def _ensure_cloned_voice_registered(tts: Any, voice_param: str) -> None:
    """Register the cloned CapCut Chi Mai voice on first use in this process."""
    global _chi_mai_registered
    if (voice_param or "").strip().lower() != CLONED_CHI_MAI_PARAM.lower():
        return
    if _chi_mai_registered:
        return
    try:
        if CLONED_CHI_MAI_PROFILE_PATH.is_file() and isinstance(getattr(tts, "_preset_voices", None), dict):
            import numpy as np

            profile = json.loads(CLONED_CHI_MAI_PROFILE_PATH.read_text(encoding="utf-8"))
            emb = profile.get("speaker_emb")
            if emb:
                tts._preset_voices[CLONED_CHI_MAI_PARAM] = {
                    "description": profile.get("description", ""),
                    "gender": profile.get("gender", "female"),
                    "style": profile.get("style", "tu_nhien"),
                    "speaker_emb": np.asarray(emb, dtype=np.float32),
                    "codes": None,
                }
                _chi_mai_registered = True
                logger.info("✅ Đã nạp hồ sơ giọng clone '%s' từ %s", CLONED_CHI_MAI_PARAM, CLONED_CHI_MAI_PROFILE_PATH)
                return

        if not CLONED_CHI_MAI_REF_PATH.is_file() or not hasattr(tts, "add_voice"):
            raise RuntimeError("Chi Mai requires a locally installed voice profile or reference")
        tts.add_voice(CLONED_CHI_MAI_PARAM, str(CLONED_CHI_MAI_REF_PATH), denoise=True, use_ref_codes=False)
        if hasattr(tts, "save_voices"):
            tts.save_voices()
        _chi_mai_registered = True
        logger.info("✅ Đã nạp hồ sơ giọng clone '%s' từ %s", CLONED_CHI_MAI_PARAM, CLONED_CHI_MAI_REF_PATH)
    except Exception as reg_err:
        raise RuntimeError("Cannot register the local Chi Mai voice") from reg_err


def should_use_vieneu_for_capcut_mai(voice_param: str) -> bool:
    """Return True when CapCut Mai (BV562_streaming) should run locally via VieNeu."""
    vp = (voice_param or "").strip()
    if vp not in (CAPCUT_BACKUP_VOICE, f"capcut-{CAPCUT_BACKUP_VOICE}"):
        return False
    if not env_flag("V1_CAPCUT_MAI_USE_VIENEU", True):
        return False
    if not is_vieneu_package_available():
        return False
    return CLONED_CHI_MAI_PROFILE_PATH.is_file() or CLONED_CHI_MAI_REF_PATH.is_file()


def uses_vieneu(source: str, voice: str) -> bool:
    return source in ("vieneu", "vie-tts") or (
        source == "capcut" and should_use_vieneu_for_capcut_mai(voice)
    )


def voice_synthesis_signature(source: str, voice: str) -> list:
    """Use the same provider decision for final clips, previews and prefetch."""
    if not uses_vieneu(source, voice):
        return [source, voice]
    meta = get_vieneu_voice_metadata(voice)
    param = CLONED_CHI_MAI_PARAM if source == "capcut" else (meta or {}).get("param", voice)
    signature = ["v3turbo", param, source != "capcut", vieneu_prosody_signature()]
    if param == CLONED_CHI_MAI_PARAM:
        signature.append(CHI_MAI_CLARITY_FILTER if env_flag("V1_CHI_MAI_CLARITY_EQ", True) else None)
        for path in (CLONED_CHI_MAI_PROFILE_PATH, CLONED_CHI_MAI_REF_PATH):
            try:
                signature.append(hashlib.sha256(path.read_bytes()).hexdigest())
                break
            except OSError:
                signature.append(None)
    return signature


def generate_tts_vieneu_sync(
    text: str,
    output_path: Union[str, Path],
    voice: str = "Hải Đăng",
    apply_watermark: bool = False,
    denoise: bool = True,
    temperature: float = 0.8,
    repetition_penalty: float = 1.2,
    allow_capcut_fallback: bool = True,
    on_fallback: Optional[Callable[[], None]] = None,
    **kwargs: Any,
) -> str:
    """
    Tạo âm thanh TTS bằng VieNeu v3 Turbo (hoặc an toàn chuyển sang CapCut TTS
    nếu gói vieneu chưa nạp trên máy).
    """
    out_file = Path(output_path).resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)

    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("Văn bản cần đọc không được để trống")

    # Kiểm tra metadata và ánh xạ tên giọng
    meta = get_vieneu_voice_metadata(voice)
    target_voice_param = meta["param"] if meta else (voice or "Hải Đăng")
    is_chi_mai = target_voice_param.strip().lower() == CLONED_CHI_MAI_PARAM.lower()

    infer_kwargs = dict(kwargs)
    if is_chi_mai:
        # Use cleaner, steadier Y4 Clean A sampling defaults for cloned Chi Mai
        if temperature == 0.8:
            temperature = 0.50
        if repetition_penalty == 1.2:
            repetition_penalty = 1.04
        infer_kwargs.setdefault("top_k", 16)
        infer_kwargs.setdefault("top_p", 0.90)
        infer_kwargs.setdefault("use_ref_codes", False)

    # Nếu có gói vieneu khả dụng -> Dùng trực tiếp engine 48k
    if is_vieneu_package_available():
        try:
            tts = get_vieneu_tts_instance()
            import numpy as np

            with _vieneu_lock:
                _ensure_cloned_voice_registered(tts, target_voice_param)
                clauses = split_punctuation_clauses(clean_text) if env_flag("V1_VIENEU_PUNCT_PAUSES", True) else []
                if len(clauses) > 1:
                    wavs = tts.infer_batch(
                        [c for c, _ in clauses],
                        voice=target_voice_param,
                        apply_watermark=apply_watermark,
                        denoise=denoise,
                        temperature=temperature,
                        repetition_penalty=repetition_penalty,
                        **infer_kwargs,
                    )
                    audio = join_clauses_with_pauses(wavs, [g for _, g in clauses[:-1]], tts.sample_rate)
                else:
                    audio = tts.infer(
                        clean_text,
                        voice=target_voice_param,
                        apply_watermark=apply_watermark,
                        denoise=denoise,
                        temperature=temperature,
                        repetition_penalty=repetition_penalty,
                        **infer_kwargs,
                    )

            arr = np.asarray(audio, dtype=np.float32).reshape(-1)
            if arr.size == 0 or not np.isfinite(arr).all() or float(np.max(np.abs(arr))) <= 1e-5:
                raise RuntimeError(f"VieNeu produced invalid or silent waveform for {target_voice_param!r}")

            out_str = str(out_file)
            flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
            apply_clarity = is_chi_mai and env_flag("V1_CHI_MAI_CLARITY_EQ", True)
            if out_str.lower().endswith(".mp3"):
                temp_wav = out_file.with_name(f"{out_file.stem}_vieneu_raw.wav")
                try:
                    tts.save(audio, str(temp_wav))
                    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(temp_wav)]
                    if apply_clarity:
                        cmd.extend(["-af", CHI_MAI_CLARITY_FILTER])
                    cmd.extend(["-c:a", "libmp3lame", "-b:a", "192k", out_str])
                    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=flags, check=True)
                finally:
                    if temp_wav.exists():
                        try:
                            temp_wav.unlink()
                        except OSError:
                            pass
            elif apply_clarity:
                temp_wav = out_file.with_name(f"{out_file.stem}_vieneu_raw.wav")
                try:
                    tts.save(audio, str(temp_wav))
                    cmd = [
                        "ffmpeg", "-y", "-v", "error", "-i", str(temp_wav),
                        "-af", CHI_MAI_CLARITY_FILTER,
                        "-c:a", "pcm_s16le", out_str,
                    ]
                    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=flags, check=True)
                except Exception:
                    tts.save(audio, out_str)
                finally:
                    if temp_wav.exists():
                        try:
                            temp_wav.unlink()
                        except OSError:
                            pass
            else:
                tts.save(audio, out_str)
            return out_str
        except Exception as vieneu_err:
            if not allow_capcut_fallback:
                raise
            logger.warning("VieNeu infer gặp lỗi (%s), chuyển sang CapCut TTS fallback: %s", voice, vieneu_err)
    elif not allow_capcut_fallback:
        raise RuntimeError("Gói Python vieneu chưa được cài đặt trong môi trường này")

    # Chuyển tiếp mượt mà sang CapCut TTS tương ứng
    fallback_voice = (meta.get("fallback_capcut") if meta else None) or "BV562_streaming"

    if on_fallback:
        on_fallback()
    from .voice_cloning import _run_capcut_tts
    _run_capcut_tts(clean_text, str(out_file), voice=fallback_voice)
    return str(out_file)


def run_capcut_or_cloned_mai_sync(
    text: str,
    output_path: Union[str, Path],
    voice_param: str = CAPCUT_BACKUP_VOICE,
    capcut_fallback: Optional[Callable[[], Any]] = None,
    *,
    on_fallback: Optional[Callable[[], None]] = None,
) -> bool:
    """
    Route CapCut Mai (BV562_streaming) through local VieNeu 'Chi Mai' when enabled,
    falling back seamlessly to CapCut API on failure or for other CapCut voices.
    """
    out_file = Path(output_path)
    if should_use_vieneu_for_capcut_mai(voice_param):
        try:
            generate_tts_vieneu_sync(
                text,
                out_file,
                voice=CLONED_CHI_MAI_PARAM,
                denoise=False,
                allow_capcut_fallback=False,
            )
            if out_file.is_file() and out_file.stat().st_size > 128:
                return True
            raise RuntimeError("VieNeu Chi Mai produced empty audio")
        except Exception as exc:
            if on_fallback:
                on_fallback()
            logger.warning(
                "VieNeu Chi Mai local failed for %r (%s); falling back to CapCut API",
                voice_param,
                exc,
            )
            try:
                if out_file.exists():
                    out_file.unlink()
            except OSError:
                pass

    if capcut_fallback is not None:
        return bool(capcut_fallback())
    from .voice_cloning import _run_capcut_tts
    return bool(_run_capcut_tts(text, str(out_file), voice=voice_param))


async def generate_tts_vieneu(
    text: str,
    output_path: Union[str, Path],
    voice: str = "Hải Đăng",
    apply_watermark: bool = False,
    denoise: bool = True,
    temperature: float = 0.8,
    repetition_penalty: float = 1.2,
    **kwargs: Any,
) -> str:
    """Asynchronous wrapper for VieNeu TTS."""
    return await asyncio.to_thread(
        generate_tts_vieneu_sync,
        text=text,
        output_path=output_path,
        voice=voice,
        apply_watermark=apply_watermark,
        denoise=denoise,
        temperature=temperature,
        repetition_penalty=repetition_penalty,
        **kwargs,
    )
