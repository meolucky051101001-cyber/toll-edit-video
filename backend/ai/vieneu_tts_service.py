# -*- coding: utf-8 -*-
"""
VieNeu-TTS / Vie-TTS Service for Tool V1.
Cung cấp dịch vụ tổng hợp giọng đọc tiếng Việt chất lượng cao (VieNeu 48k & Vie-TTS catalog),
hỗ trợ thread-safe lock cho GPU inference và fallback thông minh sang CapCut TTS / Edge TTS
khi môi trường chưa cài đặt gói vieneu nội bộ.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

logger = logging.getLogger(__name__)

# Singleton Vieneu engine instance & thread-safe lock for GPU inference
_vieneu_instance: Optional[Any] = None
_vieneu_lock = threading.Lock()

CAPCUT_BACKUP_VOICE = "BV562_streaming"

# Curated voice catalog for Tool V1 Dashboard, Bot & Pipeline
VIENEU_CURATED_VOICES: List[Dict[str, Any]] = [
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


def generate_tts_vieneu_sync(
    text: str,
    output_path: Union[str, Path],
    voice: str = "Hải Đăng",
    apply_watermark: bool = False,
    denoise: bool = True,
    temperature: float = 0.8,
    repetition_penalty: float = 1.2,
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

    # Nếu có gói vieneu khả dụng -> Dùng trực tiếp engine 48k
    if is_vieneu_package_available():
        try:
            tts = get_vieneu_tts_instance()
            with _vieneu_lock:
                audio = tts.infer(
                    clean_text,
                    voice=target_voice_param,
                    apply_watermark=apply_watermark,
                    denoise=denoise,
                    temperature=temperature,
                    repetition_penalty=repetition_penalty,
                    **kwargs,
                )

            out_str = str(out_file)
            if out_str.lower().endswith(".mp3"):
                temp_wav = out_file.with_name(f"{out_file.stem}_vieneu_raw.wav")
                try:
                    tts.save(audio, str(temp_wav))
                    cmd = [
                        "ffmpeg", "-y", "-v", "error", "-i", str(temp_wav),
                        "-c:a", "libmp3lame", "-b:a", "192k", out_str
                    ]
                    flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
                    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=flags, check=True)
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
            logger.warning("VieNeu infer gặp lỗi (%s), chuyển sang CapCut TTS fallback: %s", voice, vieneu_err)

    # Chuyển tiếp mượt mà sang CapCut TTS tương ứng
    fallback_voice = (meta.get("fallback_capcut") if meta else None) or "BV562_streaming"

    from .voice_cloning import _run_capcut_tts
    _run_capcut_tts(clean_text, str(out_file), voice=fallback_voice)
    return str(out_file)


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
