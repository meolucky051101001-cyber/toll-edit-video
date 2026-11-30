"""Xưng hô theo giới tính giọng đọc: giọng nam gọi người nghe là "bạn" thay vì "cậu"."""
from __future__ import annotations

import logging
import re
import unicodedata
from typing import Optional

logger = logging.getLogger(__name__)

_KEEP_AFTER = ("bé", "nhóc", "ta", "chàng", "chủ", "út", "cả", "ruột", "mợ", "ấm", "công", "học", "trai", "thanh")
_CAU_RE = re.compile(
    r"\bcậu\b(?!\s+(?:" + "|".join(_KEEP_AFTER) + r")\b)",
    re.IGNORECASE,
)


def _match_case(match: "re.Match[str]") -> str:
    word = match.group(0)
    if word.isupper():
        return "BẠN"
    if word[0].isupper():
        return "Bạn"
    return "bạn"


def normalize_male_address(text: str) -> str:
    return _CAU_RE.sub(_match_case, unicodedata.normalize("NFC", text))


def _catalog_entries() -> list:
    try:
        import voice_selection
        return list(voice_selection.catalog())
    except Exception:
        try:
            import voice_selection
            return [dict(v) for v in voice_selection.DEFAULT_CATALOG]
        except Exception:
            return []


def voice_gender(voice_source: str, voice_param: str) -> Optional[str]:
    param = str(voice_param or "")
    if voice_source in ("vieneu", "vie-tts"):
        from .vieneu_tts_service import get_vieneu_voice_metadata
        meta = get_vieneu_voice_metadata(param)
        gender = str((meta or {}).get("gender") or "").lower()
        return gender if gender in ("male", "female") else None
    for entry in _catalog_entries():
        if str(entry.get("param") or "") != param:
            continue
        label = str(entry.get("label") or "").lower()
        if "nữ" in label:
            return "female"
        if re.search(r"\bnam\b", label):
            return "male"
        break
    lowered = param.lower()
    if "female" in lowered:
        return "female"
    if "male" in lowered:
        return "male"
    return None


def apply_voice_address_policy(text: str, voice_source: str, voice_param: str) -> str:
    from config.env import env_flag
    if not env_flag("V1_MALE_VOICE_USE_BAN", True):
        return text
    if voice_gender(voice_source, voice_param) == "male":
        return normalize_male_address(text)
    return text
