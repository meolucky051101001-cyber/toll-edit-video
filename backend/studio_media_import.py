"""Durable video uploads for Studio Quy Trinh.

The browser upload is deliberately staged outside the library until ffprobe has
accepted it and ffmpeg has produced a browser-playable MP4. The implementation
never calls UploadFile.read() without a size, so a two-gigabyte upload is
bounded by the filesystem rather than process memory.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, Optional


MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024
UPLOAD_CHUNK_BYTES = 1024 * 1024
FFMPEG_TIMEOUT_SECONDS = 60 * 60
SUPPORTED_VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".flv", ".mpeg", ".mpg", ".ts"}
)


class MediaImportError(ValueError):
    """A user-facing import failure with an HTTP-compatible status code."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _safe_upload_stem(filename: Optional[str], stem_hint: str = "") -> str:
    """Return a short filesystem-safe stem without accepting path components."""
    raw = str(stem_hint or "").strip() or Path(str(filename or "")).stem
    raw = unicodedata.normalize("NFKC", raw)
    raw = raw.replace("\\", "_").replace("/", "_")
    safe = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in raw)
    safe = re.sub(r"_+", "_", safe).strip("._-")
    return (safe[:96].strip("._-") or "video")


def _require_supported_extension(filename: Optional[str]) -> str:
    name = Path(str(filename or "")).name
    suffix = Path(name).suffix.lower()
    if not name or name != str(filename or "") or suffix not in SUPPORTED_VIDEO_EXTENSIONS:
        raise MediaImportError("Chỉ nhận file video MP4, MKV, MOV, AVI, WEBM, FLV, M4V, MPEG, MPG hoặc TS.")
    return suffix


def _run_checked(command: list[str], *, timeout: int = FFMPEG_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    """Run an external media probe/convert without shell interpolation."""
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        return subprocess.run(command, **kwargs)
    except FileNotFoundError as exc:
        raise MediaImportError("Máy chủ chưa cài ffmpeg/ffprobe.", 503) from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaImportError("Xử lý video quá thời gian cho phép.", 408) from exc
    except OSError as exc:
        raise MediaImportError(f"Không thể chạy công cụ xử lý video: {exc}", 503) from exc


def probe_video(path: Path) -> Dict[str, Any]:
    """Verify that path is a readable container with at least one video stream."""
    proc = _run_checked(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_streams", "-show_format", str(path),
        ],
        timeout=120,
    )
    if proc.returncode != 0:
        raise MediaImportError("File không phải video hợp lệ hoặc bị hỏng.")
    try:
        payload = json.loads(proc.stdout or "{}")
    except (TypeError, ValueError) as exc:
        raise MediaImportError("Không đọc được thông tin video.") from exc
    streams = payload.get("streams") or []
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    if not isinstance(video, dict) or not video.get("codec_name"):
        raise MediaImportError("File không chứa luồng video hợp lệ.")
    duration_raw = (payload.get("format") or {}).get("duration") or video.get("duration")
    try:
        duration_s = float(duration_raw) if duration_raw is not None else None
    except (TypeError, ValueError):
        duration_s = None
    return {
        "duration_s": duration_s if duration_s is None or duration_s >= 0 else None,
        "video_codec": str(video.get("codec_name") or ""),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "format": str((payload.get("format") or {}).get("format_name") or ""),
    }


def _normalize_to_mp4(source: Path, destination: Path) -> Dict[str, Any]:
    """Encode to H.264/AAC MP4 with fast-start metadata for browser playback."""
    proc = _run_checked(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-movflags", "+faststart", str(destination),
        ]
    )
    if proc.returncode != 0 or not destination.is_file() or destination.stat().st_size <= 0:
        detail = (proc.stderr or "").strip().splitlines()
        suffix = detail[-1][:240] if detail else "ffmpeg không tạo được đầu ra"
        raise MediaImportError(f"Không thể chuẩn hóa video: {suffix}", 422)
    return probe_video(destination)


async def import_uploaded_video(
    upload: Any,
    destination_dir: Path,
    *,
    stem_hint: str = "",
    prefix: str = "upload",
) -> Dict[str, Any]:
    """Stream, validate, normalize and atomically publish one uploaded video.

    upload only needs filename and async read(size) attributes, which keeps this
    helper straightforward to test without a running FastAPI app.
    """
    filename = getattr(upload, "filename", None)
    _require_supported_extension(filename)
    destination_dir = Path(destination_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    safe_stem = _safe_upload_stem(filename, stem_hint)
    final_name = f"{_safe_upload_stem(prefix)}_{safe_stem}_{token[:12]}.mp4"
    final_path = destination_dir / final_name
    staging_path = destination_dir / f".studio-upload-{token}.part"
    normalized_path = destination_dir / f".studio-normalize-{token}.mp4"
    total = 0
    try:
        with staging_path.open("xb") as out:
            while True:
                chunk = await upload.read(UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_BYTES:
                    raise MediaImportError("File quá lớn (tối đa 2GB).", 413)
                out.write(chunk)
        if total <= 0:
            raise MediaImportError("File video rỗng.")
        await asyncio.to_thread(probe_video, staging_path)
        info = await asyncio.to_thread(_normalize_to_mp4, staging_path, normalized_path)
        if final_path.exists():
            raise MediaImportError("Tên video bị trùng, hãy tải lại.", 409)
        os.replace(normalized_path, final_path)
        output_size = final_path.stat().st_size
        if output_size <= 0:
            raise MediaImportError("Video đầu ra rỗng.", 422)
        return {
            "status": "ok", "stem": final_path.stem, "filename": final_path.name,
            "path": final_path, "size_bytes": output_size,
            "size_mb": round(output_size / 1048576, 2),
            "duration_s": info.get("duration_s"),
            "video_codec": info.get("video_codec", ""),
            "width": info.get("width", 0), "height": info.get("height", 0),
            "source_size_bytes": total,
        }
    except MediaImportError:
        raise
    except OSError as exc:
        raise MediaImportError(f"Không thể lưu video: {exc}", 507) from exc
    finally:
        for path in (staging_path, normalized_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def align_subtitle_texts(
    primary_subtitles: Iterable[Dict[str, Any]],
    reference_subtitles: Iterable[Dict[str, Any]],
) -> list[str]:
    """Map source text to each primary cue by temporal overlap, not array index.

    A translated cue may split one source cue, or merge several source cues. In
    either case every overlapping source cue is retained in chronological
    order, including repeated text from distinct cues. Empty/no-overlap cues
    intentionally map to an empty string.
    """
    reference = list(reference_subtitles or [])
    result: list[str] = []
    for cue in primary_subtitles or []:
        try:
            start = float(cue.get("start", 0.0))
            end = float(cue.get("end", start))
        except (TypeError, ValueError):
            start, end = 0.0, 0.0
        if end < start:
            start, end = end, start
        matched: list[tuple[float, int, str]] = []
        for index, source in enumerate(reference):
            try:
                source_start = float(source.get("start", 0.0))
                source_end = float(source.get("end", source_start))
            except (TypeError, ValueError):
                continue
            overlap = min(end, source_end) - max(start, source_start)
            if overlap <= 0:
                continue
            text = str(source.get("text") or source.get("original_text") or "").strip()
            if text:
                matched.append((max(start, source_start), index, text))
        matched.sort(key=lambda item: (item[0], item[1]))
        # Keep repeated phrases from distinct adjacent source cues; cue identity
        # is already represented by each tuple in the overlap result.
        result.append(" ".join(text for _, _, text in matched))
    return result
