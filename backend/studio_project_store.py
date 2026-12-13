"""Durable storage for Studio timeline projects.

Autosave requests are serialized per project and only complete, validated JSON
replaces a destination. Version-specific files prevent a rendered (final)
project from overwriting the source (raw) project when both use one stem.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

MAX_PROJECT_BYTES = 32 * 1024 * 1024
MAX_PROJECT_DEPTH = 64
MAX_TIMELINE_VALUE = 1_000_000_000.0
_VALID_SOURCE_VERSIONS = frozenset(("raw", "input", "final"))
_SOURCE_FILE_VERSIONS = {"raw": "raw", "input": "raw", "final": "final"}

_TIMING_KEYS = {
    "start", "end", "at", "dur", "duration", "offset", "in", "out",
    "srcstart", "srcend", "sourcestart", "sourceend", "timeline_start",
    "timeline_end", "starttime", "endtime", "time", "position", "source_duration",
}
_NONNEGATIVE_KEYS = _TIMING_KEYS | {"fps", "framerate"}
_SPEED_KEYS = {"speed", "rate", "playbackrate"}
_NORMALIZED_NONNEGATIVE_KEYS = {str(k).replace("_", "").replace("-", "").lower() for k in _NONNEGATIVE_KEYS}
_NORMALIZED_SPEED_KEYS = {str(k).replace("_", "").replace("-", "").lower() for k in _SPEED_KEYS}


class ProjectValidationError(ValueError):
    """Raised when a project cannot be safely persisted or restored."""


class ProjectConflictError(ValueError):
    """A newer project was saved since this editor loaded its base."""


def project_revision(project: Optional[Dict[str, Any]]) -> str:
    return hashlib.sha256(_canonical_bytes(project)).hexdigest() if project is not None else ""


def _normalise_key(key: Any) -> str:
    return str(key).strip().lower().replace("-", "").replace("_", "")


def _normalise_source_version(source_version: Optional[str]) -> Optional[str]:
    if source_version is None or source_version == "":
        return None
    if not isinstance(source_version, str) or source_version.strip().lower() not in _VALID_SOURCE_VERSIONS:
        raise ProjectValidationError("source_version phải là raw, input hoặc final")
    value = source_version.strip().lower()
    return "raw" if value == "input" else value


def _source_file_version(source_version: Optional[str]) -> Optional[str]:
    version = _normalise_source_version(source_version)
    return _SOURCE_FILE_VERSIONS.get(version) if version is not None else None


def _walk_json(value: Any, *, depth: int = 0, key: Any = None) -> None:
    """Validate JSON-compatible values and all numeric timeline values."""
    if depth > MAX_PROJECT_DEPTH:
        raise ProjectValidationError("Project quá sâu")
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ProjectValidationError("Project chứa giá trị số không hữu hạn")
        norm = _normalise_key(key) if key is not None else ""
        # Only timeline coordinates/durations are bounded. Metadata may carry
        # epoch milliseconds or other large finite numbers.
        if norm in _NORMALIZED_NONNEGATIVE_KEYS:
            if abs(float(value)) > MAX_TIMELINE_VALUE:
                raise ProjectValidationError("Giá trị thời gian trong project quá lớn")
            if float(value) < 0:
                raise ProjectValidationError(f"Giá trị {key} không được âm")
        if norm in _NORMALIZED_SPEED_KEYS and not 0.25 <= float(value) <= 4.0:
            raise ProjectValidationError("Tốc độ clip phải trong khoảng 0.25 đến 4")
        return
    if isinstance(value, list):
        for item in value:
            _walk_json(item, depth=depth + 1, key=None)
        return
    if isinstance(value, dict):
        for child_key, child_value in value.items():
            if not isinstance(child_key, str):
                raise ProjectValidationError("Tên trường project phải là chuỗi")
            _walk_json(child_value, depth=depth + 1, key=child_key)
        return
    raise ProjectValidationError("Project chứa kiểu dữ liệu không hỗ trợ")


def _canonical_bytes(project: Dict[str, Any], *, max_bytes: int = MAX_PROJECT_BYTES) -> bytes:
    try:
        encoded = json.dumps(
            project,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ProjectValidationError("Project không phải JSON hợp lệ") from exc
    if len(encoded) > max_bytes:
        raise ProjectValidationError("Project vượt quá kích thước cho phép")
    return encoded


def validate_project(project: Any, *, max_bytes: int = MAX_PROJECT_BYTES) -> Dict[str, Any]:
    """Return project after validating the timeline-compatible shape."""
    if not isinstance(project, dict):
        raise ProjectValidationError("Project không hợp lệ (phải là object)")
    tracks = project.get("tracks")
    if not isinstance(tracks, list) or not tracks:
        raise ProjectValidationError("Project không hợp lệ (thiếu tracks)")
    for track in tracks:
        if not isinstance(track, dict):
            raise ProjectValidationError("Track project không hợp lệ")
        if "clips" in track and not isinstance(track["clips"], list):
            raise ProjectValidationError("Danh sách clips không hợp lệ")
        for clip in track.get("clips", []):
            if not isinstance(clip, dict):
                raise ProjectValidationError("Clip project phải là object")
            for field in ("start", "end", "at", "dur", "duration", "speed", "freeze", "offset"):
                if field in clip and (isinstance(clip[field], bool) or not isinstance(clip[field], (int, float))):
                    raise ProjectValidationError(f"Giá trị {field} của clip phải là số")
            if "start" in clip and "end" in clip and clip["end"] <= clip["start"]:
                raise ProjectValidationError("Điểm kết thúc clip phải sau điểm bắt đầu")
    metadata_version = project.get("source_version")
    if metadata_version is not None:
        _normalise_source_version(metadata_version)
    _walk_json(project)
    _canonical_bytes(project, max_bytes=max_bytes)
    return project


_lock_guard = threading.Lock()
_stem_locks: Dict[str, threading.RLock] = {}


def project_filename(source_version: Optional[str] = None) -> str:
    """Return the legacy or version-isolated project filename."""
    version = _normalise_source_version(source_version)
    file_version = _source_file_version(version)
    return "project.json" if file_version is None else f"project.{file_version}.json"


def _project_target(path: Path | str, source_version: Optional[str] = None) -> Path:
    value = Path(path)
    version = _normalise_source_version(source_version)
    if value.name.startswith("project") and value.suffix == ".json":
        if version is None or value.name == project_filename(version):
            return value
        return value.with_name(project_filename(version))
    return value / project_filename(version)


def _lock_for(target: Path) -> threading.RLock:
    key = os.path.normcase(str(target.absolute()))
    with _lock_guard:
        lock = _stem_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _stem_locks[key] = lock
        return lock


def _read_valid_file(
    path: Path,
    *,
    max_bytes: int = MAX_PROJECT_BYTES,
    source_version: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return None
        raw = path.read_bytes()
        if len(raw) > max_bytes:
            return None
        data = json.loads(raw.decode("utf-8"))
        data = validate_project(data, max_bytes=max_bytes)
        version = _normalise_source_version(source_version)
        if version is not None:
            stored_version = _normalise_source_version(data.get("source_version"))
            if stored_version is None or _source_file_version(stored_version) != _source_file_version(version):
                return None
        return data
    except (OSError, UnicodeError, json.JSONDecodeError, ProjectValidationError, ValueError, TypeError):
        return None


def load_project(
    path: Path | str,
    *,
    source_version: Optional[str] = None,
    max_bytes: int = MAX_PROJECT_BYTES,
) -> Optional[Dict[str, Any]]:
    """Load a valid project, falling back only to its matching backup."""
    version = _normalise_source_version(source_version)
    target = _project_target(path, version)
    lock = _lock_for(target)
    with lock:
        data = _read_valid_file(target, max_bytes=max_bytes, source_version=version)
        if data is not None:
            return data
        return _read_valid_file(
            target.with_name(target.name + ".bak"),
            max_bytes=max_bytes,
            source_version=version,
        )


def _fsync_file(path: Path) -> None:
    # Windows may reject fsync on a read-only handle; the temporary file is
    # owned by this process, so reopen it read/write before syncing.
    with path.open("r+b") as handle:
        os.fsync(handle.fileno())


def _atomic_copy(source: Path, destination: Path) -> None:
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=str(destination.parent))
    temp_path = Path(raw_tmp)
    try:
        os.close(fd)
        shutil.copyfile(source, temp_path)
        _fsync_file(temp_path)
        os.replace(str(temp_path), str(destination))
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


def _atomic_write(target: Path, content: bytes) -> None:
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    temp_path = Path(raw_tmp)
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temp_path), str(target))
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


def save_project(
    path: Path | str,
    project: Any,
    *,
    stem: Optional[str] = None,
    source_version: Optional[str] = None,
    source_duration: Optional[float] = None,
    saved_at: Optional[str] = None,
    expected_revision: Optional[str] = None,
    max_bytes: int = MAX_PROJECT_BYTES,
) -> Dict[str, Any]:
    """Validate and atomically save a project, returning save metadata."""
    if not isinstance(project, dict):
        raise ProjectValidationError("Project không hợp lệ (phải là object)")
    requested_version = _normalise_source_version(source_version)
    embedded_version = _normalise_source_version(project.get("source_version")) if project.get("source_version") is not None else None
    if requested_version is not None and embedded_version not in (None, requested_version):
        raise ProjectValidationError("source_version không khớp project")
    effective_version = requested_version or embedded_version

    candidate = dict(project)
    if stem is not None:
        candidate["stem"] = stem
    if effective_version is not None:
        candidate["source_version"] = effective_version
    if source_duration is not None:
        if isinstance(source_duration, bool) or not isinstance(source_duration, (int, float)) or not math.isfinite(source_duration) or source_duration <= 0:
            raise ProjectValidationError("Thời lượng nguồn video phải là số hữu hạn lớn hơn 0")
        candidate["source_duration"] = float(source_duration)
    candidate["saved_at"] = saved_at or time.strftime("%Y-%m-%dT%H:%M:%S")
    validate_project(candidate, max_bytes=max_bytes)
    content = _canonical_bytes(candidate, max_bytes=max_bytes)

    target = _project_target(path, effective_version)
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = target.with_name(target.name + ".bak")
    lock = _lock_for(target)
    with lock:
        primary = _read_valid_file(target, max_bytes=max_bytes, source_version=effective_version)
        if expected_revision is not None:
            current = primary if primary is not None else _read_valid_file(
                backup, max_bytes=max_bytes, source_version=effective_version)
            if expected_revision != project_revision(current):
                raise ProjectConflictError("Project đã được sửa ở tab khác. Bản nháp hiện tại chưa ghi đè lên máy chủ.")
        if primary is not None:
            _atomic_copy(target, backup)
        _atomic_write(target, content)
    return {
        "path": str(target),
        "saved_at": candidate["saved_at"],
        "revision": hashlib.sha256(content).hexdigest(),
        "source_version": effective_version,
        "project": candidate,
    }


__all__ = [
    "MAX_PROJECT_BYTES",
    "ProjectValidationError",
    "ProjectConflictError",
    "project_revision",
    "load_project",
    "project_filename",
    "save_project",
    "validate_project",
]
