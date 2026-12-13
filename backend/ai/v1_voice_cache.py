"""Global validated speech cache shared across all jobs to save API quota."""
import hashlib
import json
import logging
import math
from pathlib import Path

import soundfile as sf

from pipeline_v2.atomic_io import atomic_copy_file, atomic_write_json
from v1_speech_guard import natural_speed_limit
from .v1_tech_pronunciation import prepare_voice_text
from .vieneu_tts_service import voice_synthesis_signature

logger = logging.getLogger(__name__)
GLOBAL_CACHE_DIR = Path(__file__).parent.parent / "voice_cache"

CACHE_KEY_VERSION = 13

def voice_cache_key(segment, voice_source, voice_param, max_duration=None):
    model = Path(str(voice_param))
    fingerprint = None
    if model.is_file():
        stat = model.stat()
        fingerprint = (stat.st_size, stat.st_mtime_ns)
    target_dur = float(max_duration) if max_duration is not None else (segment.end - segment.start).total_seconds()
    _, content = prepare_voice_text(segment.content, voice_source, voice_param)
    raw = [CACHE_KEY_VERSION, content, voice_source, str(voice_param), fingerprint, target_dur,
           natural_speed_limit(), voice_synthesis_signature(voice_source, str(voice_param))]
    return hashlib.sha256(json.dumps(raw, ensure_ascii=False).encode("utf-8")).hexdigest()

def is_valid_audio(audio_path: str | Path, min_duration: float = 0.15) -> bool:
    """Kiem tra audio thuc te: co the giai ma, co thoi luong hop le va khong phai audio cam (Codex Requirement)."""
    p = Path(audio_path)
    if not p.is_file() or p.stat().st_size < 256:
        return False
    try:
        from v1_speech_guard import load_audio
        seg = load_audio(p)
        dur_s = len(seg) / 1000.0
        if dur_s < min_duration:
            return False
        # Chặn audio câm hoàn toàn (anullsrc placeholder) không cho vào cache
        if getattr(seg, "max", 1) == 0 or getattr(seg, "dBFS", 0.0) == -float("inf") or getattr(seg, "dBFS", 0.0) < -75.0:
            return False
        return True
    except Exception:
        pass
    try:
        info = sf.info(str(p))
        return info.duration >= min_duration
    except Exception:
        return False


def read_voice_cache(path, key, text_content="", max_duration=None, *, metadata=None):
    target = Path(path)
    local_meta = Path(str(path) + ".cache.json")
    for audio, meta in ((target, local_meta), (GLOBAL_CACHE_DIR / f"{key}.mp3", GLOBAL_CACHE_DIR / f"{key}.json")):
        try:
            item = json.loads(meta.read_text(encoding="utf-8"))
            if item["key"] != key or item["size"] != audio.stat().st_size:
                continue
            speed = float(item["speed_ratio"])
            if not 1 <= speed <= natural_speed_limit() + 1e-9:
                continue
            if hashlib.sha256(audio.read_bytes()).hexdigest() != item["sha256"] or not is_valid_audio(audio):
                continue
            measured = float(sf.info(str(audio)).duration)
            if not math.isfinite(measured) or measured <= 0:
                continue
            if max_duration is not None and measured > max_duration + 0.005:
                continue
            if audio != target:
                atomic_copy_file(audio, target)
                # A concurrent producer may have replaced the global entry.
                if hashlib.sha256(target.read_bytes()).hexdigest() != item["sha256"]:
                    continue
                atomic_write_json(local_meta, item)
            if metadata is not None:
                metadata["speed_ratio"] = speed
            return measured
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            continue
    return None


def write_voice_cache(path, key, duration, text_content="", skip_global=False, *, speed_ratio=1.0):
    """The metadata is the commit record. A partial or mismatched pair is a miss."""
    try:
        audio = Path(path)
        if not math.isfinite(duration) or duration <= 0 or not 1 <= speed_ratio <= natural_speed_limit() + 1e-9:
            return
        if not is_valid_audio(audio):
            return
        measured = float(sf.info(str(audio)).duration)
        if not math.isfinite(measured) or measured <= 0 or abs(measured - duration) > .005:
            return
        item = dict(key=key, size=audio.stat().st_size, duration=measured, speed_ratio=speed_ratio,
                    sha256=hashlib.sha256(audio.read_bytes()).hexdigest())
        atomic_write_json(Path(str(path) + ".cache.json"), item)
        if not skip_global:
            atomic_copy_file(audio, GLOBAL_CACHE_DIR / f"{key}.mp3")
            atomic_write_json(GLOBAL_CACHE_DIR / f"{key}.json", item)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning("Could not cache speech clip: %s", type(exc).__name__)
