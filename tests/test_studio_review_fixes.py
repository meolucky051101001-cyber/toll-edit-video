"""Regression tests covering Studio Workflow P0, P1, and P2 review fixes."""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import shutil
import subprocess
import sys
import threading
import time
import wave
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import canvas_settings  # noqa: E402
import workflow_api as wf  # noqa: E402


def _write_valid_wav(path: Path, frames: int = 1600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav_f:
        wav_f.setnchannels(2)
        wav_f.setsampwidth(2)
        wav_f.setframerate(44100)
        wav_f.writeframes(b"\x01\x00\x01\x00" * frames)
    return path


def _make_image_bytes(fmt: str = "PNG", size=(32, 32), color=(20, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


@contextmanager
def _noop_gpu_ctx(*args, **kwargs):
    yield


@pytest.fixture
def studio_env(tmp_path, monkeypatch):
    dirs = {}
    for name in ("WORKSPACE", "INPUT_DIR", "DOWNLOADS_DIR", "OUTPUT_DIR", "THUMBNAILS_DIR"):
        d = tmp_path / name.lower()
        d.mkdir(parents=True, exist_ok=True)
        dirs[name] = d
        monkeypatch.setattr(wf, name, d)
    sx_jobs = tmp_path / "subextract_jobs"
    sx_jobs.mkdir(parents=True, exist_ok=True)
    dirs["SX_JOBS"] = sx_jobs
    monkeypatch.setenv("SUBEXTRACT_JOBS_DIR", str(sx_jobs))
    monkeypatch.setattr(wf, "batch_framing_state", {
        "status": "idle",
        "current": 0,
        "total": 0,
        "percent": 0.0,
        "current_file": "",
        "input_folder": "",
        "output_folder": "",
        "completed_files": [],
        "error_files": [],
        "message": "",
    })
    monkeypatch.setattr(wf, "batch_framing_thread", None)
    wf.batch_framing_stop_flag.clear()
    with wf._MANUAL_JOBS_LOCK:
        wf._MANUAL_JOBS.clear()
    with wf._TIMELINE_RENDER_LOCK:
        wf._TIMELINE_RENDER_ACTIVE_STEMS.clear()
    wf._PROXY_GENERATING.clear()

    app = FastAPI()
    app.include_router(wf.router)
    with TestClient(app) as client:
        yield dirs, client


# =========================================================================
# P0-1: Batch Framing settings unpacking & mirror dubbed audio preservation
# =========================================================================

def test_batch_framing_start_unpacks_nested_localized_blur_guard(studio_env):
    dirs, client = studio_env
    res = client.post("/api/workflow/batch-framing/start", json={
        "input_folder": str(dirs["OUTPUT_DIR"]),
        "output_folder": str(dirs["OUTPUT_DIR"] / "framed"),
        "settings": {"sub_cover_style": "localized_blur"},
    })
    assert res.status_code == 409
    assert "làm mờ" in res.json()["detail"]


def test_batch_framing_start_unpacks_ui_settings_payload(studio_env, monkeypatch):
    dirs, client = studio_env
    in_dir = dirs["OUTPUT_DIR"]
    out_dir = dirs["WORKSPACE"] / "framed_out"
    (in_dir / "Dubbed_demo.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"v" * 2048)

    captured_cmds = []
    gpu_stages = []

    @contextmanager
    def record_gpu(stage, **kwargs):
        gpu_stages.append(stage)
        yield

    def fake_run(cmd, **kwargs):
        captured_cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"o" * 2048)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    import v1_gpu_gatekeeper
    monkeypatch.setattr(v1_gpu_gatekeeper, "gpu_gatekeeper", record_gpu)
    monkeypatch.setattr(wf, "probe_stream_durations", lambda _: {"video": 5.0, "audio": 5.0})
    monkeypatch.setattr(wf, "_valid_final_video", lambda p, defer=False: Path(p).is_file())
    monkeypatch.setattr(wf.subprocess, "run", fake_run)

    res = client.post("/api/workflow/batch-framing/start", json={
        "input_folder": str(in_dir),
        "output_folder": str(out_dir),
        "settings": {
            "aspect_ratio": "16:9",
            "bg_type": "color",
            "bg_color": "#112233",
            "motion_bg_enabled": False,
            "auto_crop_black_bars": False,
            "protect_top_thumb": False,
            "mirror": True,
            "watermark_enabled": True,
            "watermark_text": "@StudioTest",
        },
    })
    assert res.status_code == 200, res.text
    for _ in range(60):
        st = client.get("/api/workflow/batch-framing/status").json()
        if st["status"] in ("done", "error", "stopped"):
            break
        time.sleep(0.05)

    assert st["status"] == "done", st
    assert gpu_stages == ["video_rendering"]
    assert len(captured_cmds) == 1
    fc = captured_cmds[0][captured_cmds[0].index("-filter_complex") + 1]
    assert "s=1920x1080" in fc
    assert "0x112233" in fc
    assert "hflip," in fc
    assert "@StudioTest" in fc


def test_batch_framing_mirror_preserves_mixed_wav_and_respects_image_bg_input_index(studio_env, monkeypatch):
    dirs, _ = studio_env
    in_dir = dirs["OUTPUT_DIR"]
    out_dir = dirs["WORKSPACE"] / "framed_mirror"
    dubbed = in_dir / "Dubbed_clipA.mp4"
    dubbed.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"d" * 2048)
    raw_phoi = dirs["INPUT_DIR"] / "clipA.mp4"
    raw_phoi.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"r" * 2048)

    job = dirs["WORKSPACE"] / "clipA"
    job.mkdir(parents=True)
    (job / "translated.srt").write_text("1\n00:00:00,000 --> 00:00:02,000\nXin chào\n", encoding="utf-8")
    mixed_wav = _write_valid_wav(job / "mixed.wav")

    bg_img = dirs["WORKSPACE"] / "bg.jpg"
    bg_img.write_bytes(_make_image_bytes("JPEG"))

    cmds = []

    def fake_run(cmd, **kwargs):
        cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"o" * 2048)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    import v1_gpu_gatekeeper
    monkeypatch.setattr(v1_gpu_gatekeeper, "gpu_gatekeeper", _noop_gpu_ctx)
    monkeypatch.setattr(wf, "resolve_image_bg_path", lambda _: str(bg_img))
    monkeypatch.setattr(wf, "probe_stream_durations", lambda _: {"video": 5.0, "audio": 5.0})
    monkeypatch.setattr(wf, "build_custom_ass_file", lambda *a, **kw: None)
    monkeypatch.setattr(wf, "_valid_final_video", lambda p, defer=False: Path(p).is_file())
    monkeypatch.setattr(wf.subprocess, "run", fake_run)

    wf._batch_framing_worker(in_dir, out_dir, {
        "settings": {
            "aspect_ratio": "9:16",
            "bg_type": "image",
            "bg_image_file": "bg.jpg",
            "mirror": True,
            "auto_crop_black_bars": False,
            "protect_top_thumb": False,
        }
    })
    assert len(cmds) == 1
    cmd = cmds[0]
    inputs = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-i"]
    assert inputs == [str(raw_phoi), str(bg_img), str(mixed_wav)]
    map_idx = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "-map"]
    assert map_idx == ["[outv]", "2:a?"]


# =========================================================================
# P0-2: Path & upload hardening (detect-crop, thumbnail/prepend, thumbnail/upload)
# =========================================================================

def test_detect_crop_rejects_outside_allowed_roots_403(studio_env, tmp_path, monkeypatch):
    dirs, client = studio_env
    outside_dir = tmp_path.parent / f"outside_probe_{time.time_ns()}"
    outside_dir.mkdir(exist_ok=True)
    outside_file = outside_dir / "secret.mp4"
    outside_file.write_bytes(b"secret")
    try:
        res = client.get("/api/workflow/detect-crop", params={"path": str(outside_file)})
        assert res.status_code == 403
    finally:
        outside_file.unlink(missing_ok=True)
        try:
            outside_dir.rmdir()
        except OSError:
            pass

    allowed_file = dirs["INPUT_DIR"] / "allowed.mp4"
    allowed_file.write_bytes(b"video")
    monkeypatch.setattr(wf, "_detect_crop_sync", lambda p, pad: {"status": "ok", "has_letterbox": False})
    ok = client.get("/api/workflow/detect-crop", params={"path": str(allowed_file)})
    assert ok.status_code == 200
    assert ok.json()["status"] == "ok"


def test_thumbnail_upload_validates_size_format_and_active_pipeline(studio_env, monkeypatch):
    dirs, client = studio_env
    job = dirs["WORKSPACE"] / "thumb_vid"
    job.mkdir()

    # 1. Active pipeline -> 409
    monkeypatch.setattr(wf.job_tracker, "get_status", lambda strict=False: {"active": True, "video_name": "thumb_vid.mp4"})
    r409 = client.post(
        "/api/workflow/thumbnail/upload",
        data={"stem": "thumb_vid"},
        files={"file": ("ok.png", _make_image_bytes("PNG"), "image/png")},
    )
    assert r409.status_code == 409

    monkeypatch.setattr(wf.job_tracker, "get_status", lambda strict=False: {"active": False})

    # 2. Fake HTML disguised as .jpg -> 400
    r_fake = client.post(
        "/api/workflow/thumbnail/upload",
        data={"stem": "thumb_vid"},
        files={"file": ("evil.jpg", b"<html><script>alert(1)</script></html>" * 30, "image/jpeg")},
    )
    assert r_fake.status_code == 400

    # 3. Truncated corrupt JPEG -> 400
    r_corrupt = client.post(
        "/api/workflow/thumbnail/upload",
        data={"stem": "thumb_vid"},
        files={"file": ("bad.jpg", b"\xff\xd8\xff\xe0" + b"garbage" * 100, "image/jpeg")},
    )
    assert r_corrupt.status_code == 400

    # 4. Oversized payload -> 413
    monkeypatch.setattr(wf, "_THUMBNAIL_UPLOAD_MAX_BYTES", 1024)
    r_big = client.post(
        "/api/workflow/thumbnail/upload",
        data={"stem": "thumb_vid"},
        files={"file": ("big.png", b"\x89PNG\r\n\x1a\n" + b"0" * 2048, "image/png")},
    )
    assert r_big.status_code == 413

    # 5. Valid PNG -> 200, normalized to real JPEG on disk
    monkeypatch.setattr(wf, "_THUMBNAIL_UPLOAD_MAX_BYTES", 15 * 1024 * 1024)
    r_ok = client.post(
        "/api/workflow/thumbnail/upload",
        data={"stem": "thumb_vid"},
        files={"file": ("good.png", _make_image_bytes("PNG"), "image/png")},
    )
    assert r_ok.status_code == 200, r_ok.text
    saved = (dirs["THUMBNAILS_DIR"] / "thumb_vid.jpg").read_bytes()
    assert saved.startswith(b"\xff\xd8\xff")
    assert (job / "thumbnail.jpg").read_bytes() == saved


def test_thumbnail_prepend_hardening_subextract_and_gpu_guard(studio_env, monkeypatch):
    dirs, client = studio_env

    # Traversal stem -> 400
    assert client.post("/api/workflow/thumbnail/prepend", json={"stem": "../evil"}).status_code == 400
    # Invalid duration -> 400
    assert client.post("/api/workflow/thumbnail/prepend", json={"stem": "sx_vid", "duration_s": True}).status_code == 400
    assert client.post("/api/workflow/thumbnail/prepend", json={"stem": "sx_vid", "duration_s": "nan"}).status_code == 400

    # SubExtract pointer-linked raw video
    stem = "subextract_deadbeef1234"
    sx_vid = dirs["SX_JOBS"] / "deadbeef1234" / "source.mp4"
    sx_vid.parent.mkdir(parents=True)
    sx_vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"s" * 2048)
    job = dirs["WORKSPACE"] / stem
    job.mkdir()
    (job / "handoff.json").write_text(json.dumps({"video": str(sx_vid)}), encoding="utf-8")
    (dirs["THUMBNAILS_DIR"] / f"{stem}.jpg").write_bytes(_make_image_bytes("JPEG"))

    # Active pipeline -> 409
    monkeypatch.setattr(wf.job_tracker, "get_status", lambda strict=False: {"active": True, "video_name": f"{stem}.mp4"})
    assert client.post("/api/workflow/thumbnail/prepend", json={"stem": stem, "duration_s": 0.8}).status_code == 409

    # Idle pipeline -> resolves SubExtract source and uses gpu_gatekeeper("video_rendering")
    monkeypatch.setattr(wf.job_tracker, "get_status", lambda strict=False: {"active": False})
    gpu_stages = []

    @contextmanager
    def record_gpu(stage, **kwargs):
        gpu_stages.append(stage)
        yield

    import v1_gpu_gatekeeper
    monkeypatch.setattr(v1_gpu_gatekeeper, "gpu_gatekeeper", record_gpu)
    monkeypatch.setattr(wf, "_prepend_thumbnail_file", lambda vp, tp, dur: True)

    res = client.post("/api/workflow/thumbnail/prepend", json={"stem": stem, "duration_s": 1.0})
    assert res.status_code == 200, res.text
    assert gpu_stages == ["video_rendering"]
    assert (job / f"final_{stem}.mp4").is_file()


# =========================================================================
# P1-3: Batch Framing concurrency, lock & error recovery
# =========================================================================

def test_batch_framing_rejects_concurrent_start_and_recovers_early_exception(studio_env, monkeypatch):
    dirs, client = studio_env

    # Concurrent start rejected when starting or running
    for busy_state in ("starting", "running"):
        wf._batch_framing_state_update(status=busy_state)
        r = client.post("/api/workflow/batch-framing/start", json={
            "input_folder": str(dirs["INPUT_DIR"]),
            "output_folder": str(dirs["OUTPUT_DIR"] / "out"),
        })
        assert r.status_code == 409

    # Stop when idle does not corrupt status to "stopping"
    wf._batch_framing_state_update(status="idle")
    r_stop = client.post("/api/workflow/batch-framing/stop")
    assert r_stop.status_code == 200
    assert client.get("/api/workflow/batch-framing/status").json()["status"] == "idle"

    # Early exception sets status="error" instead of stranding state
    wf._batch_framing_state_update(status="starting")
    bad_out = dirs["WORKSPACE"] / "file_not_dir"
    bad_out.write_text("blocker", encoding="utf-8")
    wf._batch_framing_worker(dirs["INPUT_DIR"], bad_out, {"aspect_ratio": "9:16"})
    st = client.get("/api/workflow/batch-framing/status").json()
    assert st["status"] == "error"


# =========================================================================
# P1-4: Active pipeline guards across Studio routes & GPU TTS gatekeeper
# =========================================================================

def test_all_studio_write_routes_block_active_pipeline_stem(studio_env, monkeypatch):
    dirs, client = studio_env
    stem = "inflight_video"
    (dirs["INPUT_DIR"] / f"{stem}.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"v" * 2048)
    job = dirs["WORKSPACE"] / stem
    job.mkdir()
    monkeypatch.setattr(wf.job_tracker, "get_status", lambda strict=False: {"active": True, "video_name": f"{stem}.mp4"})

    assert client.post("/api/workflow/manual/generate-cn", json={"stem": stem}).status_code == 409

    # translate MUST reject BEFORE overwriting original.srt
    r_tr = client.post("/api/workflow/manual/translate", json={
        "stem": stem,
        "chinese_subtitles": [{"start": 0.0, "end": 1.0, "text": "不应写入"}],
    })
    assert r_tr.status_code == 409
    assert not (job / "original.srt").exists()

    assert client.post("/api/workflow/manual/generate-tts", json={
        "stem": stem,
        "subtitles": [{"start": 0.0, "end": 1.0, "text": "Xin chào"}],
    }).status_code == 409

    assert client.post("/api/workflow/timeline/project", json={
        "stem": stem,
        "project": {"tracks": [{"type": "video", "clips": [{"id": "c1", "start": 0, "end": 1}]}]},
    }).status_code == 409

    assert client.post("/api/workflow/proxy/generate", json={"stem": stem, "version": "raw"}).status_code == 409
    assert client.post("/api/workflow/thumbnail/capture", json={"stem": stem, "timestamp_s": 0.0}).status_code == 409
    assert client.post(
        "/api/workflow/thumbnail/upload",
        data={"stem": stem},
        files={"file": ("a.png", _make_image_bytes("PNG"), "image/png")},
    ).status_code == 409
    assert client.post("/api/workflow/thumbnail/prepend", json={"stem": stem}).status_code == 409


def test_gpu_gatekeeper_guards_local_vieneu_tts_in_generate_and_synthesize(studio_env, monkeypatch):
    dirs, _ = studio_env
    stem = "vid_vieneu"
    (dirs["INPUT_DIR"] / f"{stem}.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"v" * 2048)

    gpu_calls = []

    @contextmanager
    def fake_gatekeeper(stage_name="gpu_task", **kwargs):
        gpu_calls.append(stage_name)
        yield

    async def fake_single_tts(cue, out_dir, source, param, **kw):
        Path(out_dir, f"{cue.index}.mp3").write_bytes(b"ID3" + b"\xff" * 256)

    def fake_batch_run(cmd, **kw):
        _write_valid_wav(Path(cmd[-1]))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    import ai.voice_cloning as vc_mod
    import batch_control
    import disk_guard
    import v1_gpu_gatekeeper
    import voice_selection

    catalog = [
        {"id": "vieneu-haidang", "source": "vieneu", "param": "Hải Đăng", "label": "VieNeu Hải Đăng"},
        {"id": "vie-tts-test", "source": "vie-tts", "param": "Mai Anh", "label": "Vie-TTS Mai Anh"},
        {"id": "edge-test", "source": "edge", "param": "vi-VN-NamMinhNeural", "label": "Edge Nam Minh"},
    ]
    monkeypatch.setattr(wf.job_tracker, "get_status", lambda strict=False: {"active": False})
    monkeypatch.setattr(wf, "_manual_pipeline_ownership", _noop_gpu_ctx)
    monkeypatch.setattr(voice_selection, "catalog", lambda: catalog)
    monkeypatch.setattr(disk_guard, "ensure_free_space", lambda *a, **kw: None)
    monkeypatch.setattr(vc_mod, "generate_single_tts", fake_single_tts)
    monkeypatch.setattr(batch_control, "run", fake_batch_run)
    monkeypatch.setattr(v1_gpu_gatekeeper, "gpu_gatekeeper", fake_gatekeeper)
    monkeypatch.setattr(
        wf.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, json.dumps({"format": {"duration": "2.0"}}), ""),
    )

    async def _run():
        # 1. generate-tts with vieneu -> acquires ai_tts
        res = await wf.api_manual_generate_tts({
            "stem": stem,
            "voice_id": "vieneu-haidang",
            "subtitles": [{"start": 0.0, "end": 2.0, "text": "Xin chào"}],
            "duration": 3.0,
        })
        for _ in range(40):
            st = await wf.api_manual_job_status(res["job_id"])
            if st["status"] in ("done", "error"):
                break
            await asyncio.sleep(0.05)
        assert st["status"] == "done", st

        # 2. synthesize-cue with vie-tts -> acquires ai_tts via async_gpu_gatekeeper
        cue_res = await wf.api_manual_synthesize_cue({
            "stem": stem,
            "text": "Câu hook thử nghiệm",
            "voice_id": "vie-tts-test",
        })
        assert cue_res["status"] == "ok"

        # 3. synthesize-cue with cloud edge -> does NOT acquire ai_tts
        edge_res = await wf.api_manual_synthesize_cue({
            "stem": stem,
            "text": "Câu edge không dùng GPU",
            "voice_id": "edge-test",
        })
        assert edge_res["status"] == "ok"

    asyncio.run(_run())
    assert gpu_calls == ["ai_tts", "ai_tts"]


# =========================================================================
# P1-5: _MANUAL_JOBS lock, TTL eviction & bounded capacity
# =========================================================================

def test_manual_jobs_ttl_eviction_and_active_limit(studio_env):
    now = time.time()
    with wf._MANUAL_JOBS_LOCK:
        wf._MANUAL_JOBS["old_done"] = {"status": "done", "created_at": now - 3600, "finished_at": now - 3600}
        wf._MANUAL_JOBS["fresh_done"] = {"status": "done", "created_at": now - 10, "finished_at": now - 10}

    jid = wf._create_manual_job("cn", stem="a")
    with wf._MANUAL_JOBS_LOCK:
        assert "old_done" not in wf._MANUAL_JOBS
        assert "fresh_done" in wf._MANUAL_JOBS
        assert jid in wf._MANUAL_JOBS

    # Fill up to active limit -> next raises 429
    for i in range(wf._MANUAL_JOB_ACTIVE_LIMIT - 1):
        wf._create_manual_job("cn", stem=f"s{i}")
    with pytest.raises(HTTPException) as exc_info:
        wf._create_manual_job("cn", stem="overflow")
    assert exc_info.value.status_code == 429


# =========================================================================
# P1-6: No importlib.reload(canvas_settings) on requests
# =========================================================================

def test_canvas_settings_routes_do_not_call_importlib_reload(studio_env, monkeypatch):
    _, client = studio_env
    monkeypatch.setattr(canvas_settings, "get_canvas_settings", lambda: {"aspect_ratio": "9:16"})
    monkeypatch.setattr(canvas_settings, "save_canvas_settings", lambda p: {"status": "ok", "settings": p})
    monkeypatch.setattr(canvas_settings, "get_available_motion_backgrounds", lambda: [])
    monkeypatch.setattr(canvas_settings, "get_available_image_backgrounds", lambda: [])

    with patch.object(importlib, "reload", side_effect=AssertionError("importlib.reload must not be called")):
        assert client.get("/api/canvas-settings").status_code == 200
        assert client.post("/api/canvas-settings", json={"aspect_ratio": "16:9"}).status_code == 200
        assert client.get("/api/workflow/motion-backgrounds").status_code == 200
        assert client.get("/api/workflow/image-backgrounds").status_code == 200


# =========================================================================
# P1-7: _manual_resolve_raw_video handoff pointer fallback
# =========================================================================

def test_manual_resolve_raw_video_falls_back_to_subextract_handoff_pointer(studio_env):
    dirs, _ = studio_env
    stem = "subextract_cafebabe0001"
    sx_src = dirs["SX_JOBS"] / "cafebabe0001" / "source.mp4"
    sx_src.parent.mkdir(parents=True)
    sx_src.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"h" * 2048)

    job = dirs["WORKSPACE"] / stem
    job.mkdir()
    (job / "handoff.json").write_text(json.dumps({"video": str(sx_src)}), encoding="utf-8")
    # Even if a final render exists, raw pointer must be preferred
    (job / f"final_{stem}.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"f" * 2048)

    resolved = wf._manual_resolve_raw_video(stem)
    assert resolved == sx_src.resolve()


# =========================================================================
# P2-8: Chunked / batched FFmpeg mixing for long TTS tracks
# =========================================================================

def test_assemble_manual_tts_track_batches_many_cues(tmp_path, monkeypatch):
    tts_dir = tmp_path / "tts"
    tts_dir.mkdir()
    cues = []
    for i in range(1, 71):
        (tts_dir / f"{i}.mp3").write_bytes(b"ID3-fake")
        cues.append(wf._ManualSegment(i, timedelta(seconds=(i - 1) * 0.5), timedelta(seconds=i * 0.5), f"Câu {i}"))

    recorded_cmds = []

    def fake_run(cmd, **kw):
        recorded_cmds.append(cmd)
        _write_valid_wav(Path(cmd[-1]))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    import batch_control
    monkeypatch.setattr(batch_control, "run", fake_run)

    out_wav = tmp_path / "manual_tts_track.wav"
    wf._assemble_manual_tts_track(cues, tts_dir, out_wav, dur=40.0, batch_size=16)

    assert out_wav.is_file()
    # 70 cues / 16 => 5 chunk commands + 1 merge command = 6 bounded commands
    assert len(recorded_cmds) == 6
    for cmd in recorded_cmds:
        assert cmd.count("-i") <= 17
        assert len(" ".join(cmd)) < 16000


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
def test_assemble_manual_tts_track_real_ffmpeg_batched_audio(tmp_path):
    tts_dir = tmp_path / "tts"
    tts_dir.mkdir()
    cues = []
    # 5 short 0.25s sine cues at t=0.1, 0.6, 1.1, 1.6, 2.1s with batch_size=2 (3 chunks -> 2 merges)
    starts = [0.1, 0.6, 1.1, 1.6, 2.1]
    for i, st in enumerate(starts, 1):
        mp3 = tts_dir / f"{i}.mp3"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=660:duration=0.25",
             "-c:a", "libmp3lame", "-b:a", "128k", str(mp3)],
            check=True, capture_output=True, timeout=20,
        )
        cues.append(wf._ManualSegment(i, timedelta(seconds=st), timedelta(seconds=st + 0.25), f"C{i}"))

    out_wav = tmp_path / "manual_tts_track.wav"
    wf._assemble_manual_tts_track(cues, tts_dir, out_wav, dur=3.0, batch_size=2)
    assert out_wav.is_file()
    with wave.open(str(out_wav), "rb") as wf_wav:
        sr = wf_wav.getframerate()
        ch = wf_wav.getnchannels()
        raw = wf_wav.readframes(wf_wav.getnframes())
    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    mono = samples.reshape(-1, ch).mean(axis=1)
    assert abs(len(mono) / sr - 3.0) < 0.05
    # Verify BOTH first cue (0.15..0.30s) and last cue (2.15..2.30s) are audible with equal level (no attenuation)
    first_rms = float(np.sqrt(np.mean(mono[int(0.15 * sr):int(0.30 * sr)] ** 2)))
    last_rms = float(np.sqrt(np.mean(mono[int(2.15 * sr):int(2.30 * sr)] ** 2)))
    quiet_rms = float(np.sqrt(np.mean(mono[int(2.60 * sr):int(2.85 * sr)] ** 2)))
    assert first_rms > 0.03
    assert last_rms > 0.03
    assert abs(first_rms - last_rms) < 0.015
    assert quiet_rms < 0.005


# =========================================================================
# P2-9: HTML escaping in workflow.html
# =========================================================================

@pytest.mark.skipif(not shutil.which("node"), reason="Node required for workflow.html JS check")
def test_workflow_html_escapes_untrusted_innerhtml_interpolations():
    html_path = ROOT / "backend" / "templates" / "workflow.html"
    content = html_path.read_text(encoding="utf-8")

    # Verify dangerous inline onclick interpolations were removed
    assert "onclick=\"previewRenderedVideo('${f.url}'" not in content
    assert "onclick=\"selectVoiceFromModal('${v.id}'\"" not in content
    assert "title=\"${f.name}\"" not in content
    assert "<b>${v.label}</b>" not in content
    assert "<b>${cfg.female_voice_label" not in content

    # Run escapeHtml and safeCssColor inside Node VM
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(process.argv[1], 'utf8');
const start = html.indexOf('    function escapeHtml(value) {');
const end = html.indexOf('    // State', start);
assert.ok(start > 0 && end > start);
const ctx = vm.createContext({});
vm.runInContext(html.slice(start, end), ctx);
assert.equal(ctx.escapeHtml('<img src=x onerror="alert(1)">\'&'), '&lt;img src=x onerror=&quot;alert(1)&quot;&gt;&#39;&amp;');
assert.equal(ctx.safeCssColor('#f59e0b'), '#f59e0b');
assert.equal(ctx.safeCssColor('red; background:url(javascript:alert(1))'), '');
console.log('escapeHtml ok');
"""
    r = subprocess.run(["node", "-e", script, str(html_path)], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "escapeHtml ok" in r.stdout


# =========================================================================
# P2-10: asyncio.to_thread offload for page, video-data, download-srt
# =========================================================================

def test_offloaded_read_routes_work_and_use_to_thread(studio_env, monkeypatch):
    dirs, client = studio_env
    stem = "vid_read"
    job = dirs["WORKSPACE"] / stem
    job.mkdir()
    (job / "translated.srt").write_text("1\n00:00:00,000 --> 00:00:01,500\nXin chào\n", encoding="utf-8")

    real_to_thread = asyncio.to_thread
    called_funcs = []

    async def spy_to_thread(func, *args, **kwargs):
        called_funcs.append(getattr(func, "__name__", str(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(wf.asyncio, "to_thread", spy_to_thread)

    r_page = client.get("/quy-trinh")
    assert r_page.status_code == 200
    assert "AUTO_DUB_PATHS" in r_page.text

    r_data = client.get("/api/workflow/video-data", params={"stem": stem})
    assert r_data.status_code == 200
    assert r_data.json()["has_ai_sub"] is True

    r_srt = client.get("/api/workflow/download-srt", params={"stem": stem, "type": "translated"})
    assert r_srt.status_code == 200
    assert "filename*=UTF-8''" in r_srt.headers["content-disposition"]
    assert "Xin chào" in r_srt.content.decode("utf-8-sig")

    assert "_render_workflow_page_sync" in called_funcs
    assert "_get_workflow_video_data_sync" in called_funcs
    assert "_load_download_srt_sync" in called_funcs
    assert r_page.headers.get("cache-control") == "no-store"


# =========================================================================
# Review round 2 regressions: edge cases, races, bombs, DOM wiring
# =========================================================================

def test_batch_framing_4x5_and_no_double_burn_when_dubbed_raw_missing(studio_env, monkeypatch):
    dirs, _ = studio_env
    in_dir = dirs["OUTPUT_DIR"]
    out_dir = dirs["WORKSPACE"] / "framed_edge"
    (in_dir / "Dubbed_clipNoRaw.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"d" * 2048)
    job = dirs["WORKSPACE"] / "clipNoRaw"
    job.mkdir(parents=True)
    (job / "translated.srt").write_text("1\n00:00:00,000 --> 00:00:02,000\nXin chào\n", encoding="utf-8")

    cmds = []

    def fake_run(cmd, **kw):
        cmds.append(cmd)
        Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"o" * 2048)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    import v1_gpu_gatekeeper
    monkeypatch.setattr(v1_gpu_gatekeeper, "gpu_gatekeeper", _noop_gpu_ctx)
    monkeypatch.setattr(wf, "probe_stream_durations", lambda _: {"video": 5.0, "audio": 5.0})
    monkeypatch.setattr(wf, "build_custom_ass_file", lambda *a, **kw: None)
    monkeypatch.setattr(wf, "_valid_final_video", lambda p, defer=False: Path(p).is_file())
    monkeypatch.setattr(wf.subprocess, "run", fake_run)

    wf._batch_framing_worker(in_dir, out_dir, {
        "settings": {
            "aspect_ratio": "4:5",
            "bg_type": "color",
            "mirror": True,
            "auto_crop_black_bars": False,
            "protect_top_thumb": False,
        }
    })
    assert len(cmds) == 1
    fc = cmds[0][cmds[0].index("-filter_complex") + 1]
    assert "s=1080x1350" in fc
    assert "subtitles=" not in fc and "ass=" not in fc


def test_batch_framing_stop_on_last_file_and_semaphore_interrupt(studio_env, monkeypatch):
    dirs, client = studio_env
    in_dir = dirs["OUTPUT_DIR"]
    out_dir = dirs["WORKSPACE"] / "framed_stop"
    (in_dir / "only_one.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"d" * 2048)

    import v1_gpu_gatekeeper
    monkeypatch.setattr(v1_gpu_gatekeeper, "gpu_gatekeeper", _noop_gpu_ctx)
    monkeypatch.setattr(wf, "probe_stream_durations", lambda _: {"video": 5.0, "audio": 5.0})

    # 1. Stop when idle must not poison batch_framing_stop_flag
    wf.batch_framing_stop_flag.clear()
    wf._batch_framing_state_update(status="idle")
    assert client.post("/api/workflow/batch-framing/stop").status_code == 200
    assert not wf.batch_framing_stop_flag.is_set()

    # 2. Stop during last file render -> status='stopped', error_files=[], partial output deleted
    def fake_run_stop(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"partial-corrupt")
        wf.batch_framing_stop_flag.set()
        return subprocess.CompletedProcess(cmd, 1, "", "stopped")

    monkeypatch.setattr(wf.subprocess, "run", fake_run_stop)
    wf._batch_framing_state_update(status="starting", completed_files=[], error_files=[], message="")
    wf._batch_framing_worker(in_dir, out_dir, {
        "aspect_ratio": "9:16",
        "bg_type": "color",
        "auto_crop_black_bars": False,
        "protect_top_thumb": False,
    })
    snap = wf._batch_framing_state_snapshot()
    assert snap["status"] == "stopped", snap
    assert snap["error_files"] == []
    assert not (out_dir / "ChongReup_only_one.mp4").exists()

    # 3. Stop while blocked on _TIMELINE_RENDER_SEM exits promptly
    wf.batch_framing_stop_flag.clear()
    wf._batch_framing_state_update(status="starting", completed_files=[], error_files=[], message="")
    assert wf._TIMELINE_RENDER_SEM.acquire(timeout=1.0)
    try:
        t0 = time.monotonic()
        t = threading.Thread(
            target=wf._batch_framing_worker,
            args=(in_dir, out_dir, {"aspect_ratio": "9:16", "bg_type": "color", "auto_crop_black_bars": False, "protect_top_thumb": False}),
            daemon=True,
        )
        t.start()
        time.sleep(0.1)
        wf.batch_framing_stop_flag.set()
        t.join(timeout=3.0)
        assert not t.is_alive(), "Worker stayed blocked on _TIMELINE_RENDER_SEM after stop"
        assert (time.monotonic() - t0) < 3.0
        assert wf._batch_framing_state_snapshot()["status"] == "stopped"
    finally:
        wf._TIMELINE_RENDER_SEM.release()


def test_detect_crop_blocks_non_video_files_inside_workspace(studio_env):
    dirs, client = studio_env
    secret = dirs["WORKSPACE"] / ".dashboard_control_token"
    secret.write_text("secret-token", encoding="utf-8")
    res = client.get("/api/workflow/detect-crop", params={"path": str(secret)})
    assert res.status_code == 403


def test_thumbnail_prepend_failure_never_leaks_raw_as_final(studio_env, monkeypatch):
    dirs, client = studio_env
    stem = "raw_only_fail"
    (dirs["INPUT_DIR"] / f"{stem}.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"r" * 2048)
    (dirs["THUMBNAILS_DIR"] / f"{stem}.jpg").write_bytes(_make_image_bytes("JPEG"))

    import v1_gpu_gatekeeper
    monkeypatch.setattr(wf.job_tracker, "get_status", lambda strict=False: {"active": False})
    monkeypatch.setattr(v1_gpu_gatekeeper, "gpu_gatekeeper", _noop_gpu_ctx)
    monkeypatch.setattr(wf, "_prepend_thumbnail_file", lambda vp, tp, dur: False)

    res = client.post("/api/workflow/thumbnail/prepend", json={"stem": stem, "duration_s": 0.8})
    assert res.status_code == 500
    assert not (dirs["WORKSPACE"] / stem / f"final_{stem}.mp4").exists()


def test_thumbnail_upload_blocks_pixel_bomb_and_handles_rgba_and_exif(studio_env, monkeypatch):
    _, client = studio_env
    monkeypatch.setattr(wf.job_tracker, "get_status", lambda strict=False: {"active": False})

    # 1. RGBA PNG with transparency -> cleanly composited to JPEG
    rgba_buf = io.BytesIO()
    Image.new("RGBA", (40, 20), (255, 0, 0, 128)).save(rgba_buf, format="PNG")
    r_rgba = client.post(
        "/api/workflow/thumbnail/upload",
        data={"stem": "rgba_vid"},
        files={"file": ("alpha.png", rgba_buf.getvalue(), "image/png")},
    )
    assert r_rgba.status_code == 200, r_rgba.text

    # 2. EXIF orientation=6 portrait JPEG (40x20 raw -> 20x40 after exif_transpose)
    exif_img = Image.new("RGB", (40, 20), (10, 200, 30))
    exif = exif_img.getexif()
    exif[274] = 6  # Rotate 90 CW
    exif_buf = io.BytesIO()
    exif_img.save(exif_buf, format="JPEG", exif=exif)
    normalized = wf._validate_and_normalize_thumbnail_bytes(exif_buf.getvalue())
    with Image.open(io.BytesIO(normalized)) as out_im:
        assert out_im.size == (20, 40)

    # 3. Pixel-count ceiling blocks decompression bomb before decoding
    monkeypatch.setattr(wf, "_THUMBNAIL_UPLOAD_MAX_PIXELS", 100)
    with pytest.raises(HTTPException) as exc_info:
        wf._validate_and_normalize_thumbnail_bytes(_make_image_bytes("PNG", size=(32, 32)))
    assert exc_info.value.status_code == 400


def test_manual_translate_does_not_mutate_original_srt_when_queue_full_or_invalid(studio_env, monkeypatch):
    dirs, client = studio_env
    stem = "tr_guard"
    job = dirs["WORKSPACE"] / stem
    job.mkdir()
    monkeypatch.setattr(wf.job_tracker, "get_status", lambda strict=False: {"active": False})

    # Malformed timestamp -> 400, no disk write
    r_bad = client.post("/api/workflow/manual/translate", json={
        "stem": stem,
        "chinese_subtitles": [{"start": "not-a-num", "end": 1.0, "text": "你好"}],
    })
    assert r_bad.status_code == 400
    assert not (job / "original.srt").exists()

    # Queue full -> 429, no disk write
    with wf._MANUAL_JOBS_LOCK:
        for i in range(wf._MANUAL_JOB_ACTIVE_LIMIT):
            wf._MANUAL_JOBS[f"busy_{i}"] = {"status": "running", "created_at": time.time()}
    r_429 = client.post("/api/workflow/manual/translate", json={
        "stem": stem,
        "chinese_subtitles": [{"start": 0.0, "end": 1.0, "text": "你好"}],
    })
    assert r_429.status_code == 429
    assert not (job / "original.srt").exists()


def test_manual_generate_tts_stop_during_gpu_wait_marks_cancelled(studio_env, monkeypatch):
    dirs, _ = studio_env
    stem = "tts_stop_gpu"
    (dirs["INPUT_DIR"] / f"{stem}.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"v" * 2048)

    import batch_control
    import disk_guard
    import v1_gpu_gatekeeper
    import voice_selection

    stopped = {"flag": False}

    @contextmanager
    def fake_ownership(job_id, loop):
        tok = batch_control.stop_check.set(lambda: stopped["flag"])
        try:
            yield
        finally:
            batch_control.stop_check.reset(tok)

    @contextmanager
    def stopping_gpu(stage_name="ai_tts", **kwargs):
        stopped["flag"] = True
        raise RuntimeError("Batch stop requested while waiting for GPU")
        yield

    catalog = [{"id": "vieneu-haidang", "source": "vieneu", "param": "Hải Đăng", "label": "VieNeu Hải Đăng"}]
    monkeypatch.setattr(wf.job_tracker, "get_status", lambda strict=False: {"active": False})
    monkeypatch.setattr(wf, "_manual_pipeline_ownership", fake_ownership)
    monkeypatch.setattr(voice_selection, "catalog", lambda: catalog)
    monkeypatch.setattr(disk_guard, "ensure_free_space", lambda *a, **kw: None)
    monkeypatch.setattr(v1_gpu_gatekeeper, "gpu_gatekeeper", stopping_gpu)
    monkeypatch.setattr(
        wf.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, json.dumps({"format": {"duration": "2.0"}}), ""),
    )

    async def _run():
        res = await wf.api_manual_generate_tts({
            "stem": stem,
            "voice_id": "vieneu-haidang",
            "subtitles": [{"start": 0.0, "end": 1.5, "text": "Xin chào"}],
            "duration": 2.0,
        })
        for _ in range(40):
            st = await wf.api_manual_job_status(res["job_id"])
            if st["status"] in ("done", "error", "cancelled"):
                return st
            await asyncio.sleep(0.05)
        return st

    final_st = asyncio.run(_run())
    assert final_st["status"] == "cancelled", final_st


def test_manual_resolve_raw_video_prefers_handoff_over_output_dir_and_skips_proxy(studio_env):
    dirs, _ = studio_env
    stem = "subextract_shadow001"
    sx_src = dirs["SX_JOBS"] / "shadow001" / "source.mp4"
    sx_src.parent.mkdir(parents=True)
    sx_src.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"h" * 2048)

    job = dirs["WORKSPACE"] / stem
    job.mkdir()
    (job / "handoff.json").write_text(json.dumps({"video": str(sx_src)}), encoding="utf-8")
    # Shadow file in OUTPUT_DIR must NOT beat SubExtract handoff pointer
    (dirs["OUTPUT_DIR"] / f"{stem}_export.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"e" * 2048)
    assert wf._manual_resolve_raw_video(stem) == sx_src.resolve()

    # Job dir containing only proxy/tmp mp4 must return None
    proxy_stem = "only_proxy_vid"
    pjob = dirs["WORKSPACE"] / proxy_stem
    pjob.mkdir()
    (pjob / "proxy_raw.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"p" * 2048)
    (pjob / "tmp_proxy_final.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"t" * 2048)
    assert wf._manual_resolve_raw_video(proxy_stem) is None


@pytest.mark.skipif(not shutil.which("node"), reason="Node required for workflow.html DOM VM check")
def test_workflow_html_dom_wiring_and_poll_batch_status():
    html_path = ROOT / "backend" / "templates" / "workflow.html"
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(process.argv[1], 'utf8');

function extractSlice(startMarker, endMarker) {
  const s = html.indexOf(startMarker);
  assert.ok(s >= 0, 'Missing start marker: ' + startMarker);
  const e = html.indexOf(endMarker, s);
  assert.ok(e > s, 'Missing end marker: ' + endMarker);
  return html.slice(s, e);
}

const helpersCode = extractSlice('    function escapeHtml(value) {', '    // State');
const voiceRenderCode = extractSlice('    function renderVoiceModalCards() {', '    function selectVoiceFromModal(');
const pollCode = extractSlice('    async function pollBatchStatus() {', '    function previewRenderedVideo(');

function makeEl(id) {
  return {
    id,
    value: '',
    style: {},
    innerText: '',
    innerHTML: '',
    dataset: {},
    children: [],
    listeners: {},
    addEventListener(ev, fn) { this.listeners[ev] = fn; },
    appendChild(child) { this.children.push(child); },
    querySelector(sel) {
      if (sel === '.btn-batch-preview') {
        if (!this._previewBtn) {
          this._previewBtn = makeEl('previewBtn');
        }
        return this._previewBtn;
      }
      return null;
    },
    querySelectorAll(sel) {
      const m = this.innerHTML.matchAll(/class="([^"]+)"[^>]*data-voice-id="([^"]+)"/g);
      const out = [];
      for (const hit of m) {
        if (sel === '.btn-voice-preview' && hit[1].includes('btn-voice-preview')) {
          const decoded = hit[2].replace(/&#39;/g, "'").replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
          out.push({ dataset: { voiceId: decoded }, listeners: {}, addEventListener(ev, fn) { this.listeners[ev] = fn; } });
        }
        if (sel === '.btn-voice-select' && hit[1].includes('btn-voice-select')) {
          const decoded = hit[2].replace(/&#39;/g, "'").replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
          out.push({ dataset: { voiceId: decoded }, listeners: {}, addEventListener(ev, fn) { this.listeners[ev] = fn; } });
        }
      }
      if (sel === '.btn-voice-preview') this._previewBtns = out;
      if (sel === '.btn-voice-select') this._selectBtns = out;
      return out;
    }
  };
}

const els = {};
for (const id of [
  'voiceCardsGrid', 'voiceSearchInput', 'voiceModalCount',
  'batchProgressBox', 'batchProgressFill', 'batchProgressStatusText',
  'batchProgressPctText', 'batchProgressCurFile',
  'btnStartBatchFraming', 'btnStopBatchFraming',
  'batchCompletedBox', 'batchCompletedList', 'batchCompletedCount'
]) els[id] = makeEl(id);

const calls = { previewVoice: [], selectVoice: [], previewVideo: [], toasts: [], cleared: 0 };
let nextStatus = { status: 'stopping', percent: 40, current: 2, total: 5, message: 'Đang dừng...' };

const ctx = vm.createContext({
  document: {
    getElementById: (id) => els[id] || null,
    createElement: (tag) => makeEl(tag),
  },
  fetch: async () => ({ ok: true, json: async () => nextStatus }),
  clearInterval: () => { calls.cleared += 1; },
  batchStatusPollTimer: 123,
  _allVoices: [
    { id: "v'1\"<tag>&x", source: 'constructor', label: '<b>Evil</b>' },
  ],
  _activeModalProvider: 'all',
  _activeModalGender: 'all',
  _currentSelectedVoiceId: '',
  getVoiceGender: () => 'female',
  formatVoiceDisplay: (v) => ({ name: v.label, desc: 'desc' }),
  playOrPauseVoicePreview: (id) => calls.previewVoice.push(id),
  selectVoiceFromModal: (id) => calls.selectVoice.push(id),
  previewRenderedVideo: (url, name) => calls.previewVideo.push([url, name]),
  showToast: (msg) => calls.toasts.push(msg),
});

vm.runInContext(helpersCode + '\n' + voiceRenderCode + '\n' + pollCode, ctx);

// 1. safeCssColor normalizes #rgb and strips alpha before concat
assert.equal(ctx.safeCssColor('#f5a'), '#ff55aa');
assert.equal(ctx.safeCssColor('#f59e0b88'), '#f59e0b');
assert.equal(ctx.safeCssColor('expression(alert(1))'), '');

// 2. renderVoiceModalCards escapes HTML, handles prototype source='constructor', wires clicks with raw ID
ctx.renderVoiceModalCards();
assert.ok(!els.voiceCardsGrid.innerHTML.includes('<b>Evil</b>'));
assert.ok(els.voiceCardsGrid.innerHTML.includes('&lt;b&gt;Evil&lt;/b&gt;'));
assert.equal(els.voiceCardsGrid._previewBtns.length, 1);
assert.equal(els.voiceCardsGrid._selectBtns.length, 1);
els.voiceCardsGrid._previewBtns[0].listeners.click();
els.voiceCardsGrid._selectBtns[0].listeners.click();
assert.deepEqual(calls.previewVoice, ["v'1\"<tag>&x"]);
assert.deepEqual(calls.selectVoice, ["v'1\"<tag>&x"]);

// 3. pollBatchStatus keeps polling on 'stopping', clears and updates UI on 'stopped' and 'error', and wires preview button
(async () => {
  await ctx.pollBatchStatus();
  assert.equal(calls.cleared, 0, 'Must NOT stop polling while status=stopping');
  assert.equal(els.btnStartBatchFraming.style.display, 'none');
  assert.ok(els.batchProgressStatusText.innerText.includes('Đang dừng'));

  nextStatus = {
    status: 'stopped',
    message: 'Đã dừng bởi người dùng',
    completed_files: [{ name: "a'<b>.mp4", size_mb: 1.5, url: "/api/workflow/stream-file?path=x'1" }],
  };
  await ctx.pollBatchStatus();
  assert.equal(calls.cleared, 1);
  assert.equal(els.btnStartBatchFraming.style.display, 'inline-flex');
  assert.ok(els.batchProgressStatusText.innerText.includes('Đã dừng'));
  assert.equal(els.batchCompletedList.children.length, 1);
  const row = els.batchCompletedList.children[0];
  assert.ok(!row.innerHTML.includes("<b>"));
  row._previewBtn.listeners.click();
  assert.deepEqual(calls.previewVideo, [["/api/workflow/stream-file?path=x'1", "a'<b>.mp4"]]);

  ctx.batchStatusPollTimer = 456;
  nextStatus = { status: 'error', message: 'Disk full' };
  await ctx.pollBatchStatus();
  assert.equal(calls.cleared, 2);
  assert.ok(els.batchProgressStatusText.innerText.includes('Lỗi'));
  assert.equal(els.batchProgressCurFile.innerText, 'Disk full');
  console.log('DOM_WIRING_OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
    r = subprocess.run(["node", "-e", script, str(html_path)], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "DOM_WIRING_OK" in r.stdout


def test_escape_ffmpeg_filter_path_handles_quotes_with_real_ffmpeg(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg required")
    ass_path = tmp_path / "it's [1],test;ok.ass"
    srt_path = tmp_path / "it's [1],test;ok.srt"
    ass_path.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 320\nPlayResY: 240\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:00.20,Default,,0,0,0,,Hello\n",
        encoding="utf-8",
    )
    srt_path.write_text("1\n00:00:00,000 --> 00:00:00,200\nHello\n", encoding="utf-8")

    esc_ass = wf.escape_ffmpeg_filter_path(ass_path)
    esc_srt = wf.escape_ffmpeg_filter_path(srt_path)
    for fc in (f"[0:v]null,ass='{esc_ass}'[outv]", f"[0:v]null,subtitles='{esc_srt}':force_style='FontName=Arial'[outv]"):
        res = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=160x120:d=0.1", "-filter_complex", fc, "-map", "[outv]", "-f", "null", "-"],
            capture_output=True, text=True, timeout=15,
        )
        assert res.returncode == 0, f"Filter failed for {fc}: {res.stderr}"


def test_timeline_js_escapes_clip_metadata_and_removes_inline_id_onclick():
    if not shutil.which("node"):
        pytest.skip("node required")
    tl_path = BACKEND_DIR / "static" / "js" / "timeline.js"
    script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const src = fs.readFileSync(process.argv[1], 'utf8').replace(/\r\n/g, '\n');

// Zero inline onclick interpolating clip.id
assert.ok(!/onclick="[^"]*\$\{clip\.id\}/.test(src), 'Found unescaped inline onclick interpolating clip.id');

function extractFn(text, sig) {
  const indented = '    ' + sig;
  const start = text.indexOf(indented);
  assert.ok(start >= 0, 'Missing ' + sig);
  const end = text.indexOf('\n    }', start);
  assert.ok(end > start, 'Missing closing brace for ' + sig);
  return text.slice(start, end + '\n    }'.length);
}

const escSrc = extractFn(src, 'function _escTlHtml(');
const tSrc = extractFn(src, 'function renderTextOverlayTrack(');
const mSrc = extractFn(src, 'function renderMusicTrack(');

const ctx = vm.createContext({});
vm.runInContext(escSrc, ctx);
assert.equal(ctx._escTlHtml(`<img src=x onerror="alert('1')">&`), `&lt;img src=x onerror=&quot;alert(&#39;1&#39;)&quot;&gt;&amp;`);

const els = {};
function makeEl(id) {
  const el = {
    id, style: {}, dataset: {}, className: '', innerText: '', children: [],
    classList: { add() {}, remove() {}, toggle() {} },
    listeners: {},
    addEventListener(ev, fn) { this.listeners[ev] = fn; },
    appendChild(ch) { this.children.push(ch); },
    querySelectorAll() { return []; },
    querySelector(sel) {
      if (sel === '[data-tl-del-text]' || sel === '[data-tl-del-music]') {
        if (!this._actionBtn) {
          this._actionBtn = { listeners: {}, addEventListener(ev, fn) { this.listeners[ev] = fn; } };
        }
        return this._actionBtn;
      }
      return null;
    },
  };
  return el;
}
['textOverlayTrack', 'badgeTextClipsCount', 'musicTrack', 'badgeMusicClipsCount'].forEach(id => { els[id] = makeEl(id); });

const deleted = { text: [], music: [] };
const tlCtx = vm.createContext({
  document: { getElementById: (id) => els[id] || null, createElement: (tag) => makeEl(tag) },
  window: { removeEventListener() {}, addEventListener() {} },
  getAllTextClips: () => [
    { id: "txt_id'\"<1>", text: "<img src=x onerror=alert(1)>", at: 0, dur: 2 },
    { id: "ovl_id'\"<2>", name: "<iframe src=x>", at: 2, dur: 1 },
  ],
  getMusicTrack: () => ({ clips: [{ id: "mus'\"<2>", name: "<svg onload=alert(1)>", at: 0, dur: 2, muted: false }] }),
  timelinePxPerSec: 60,
  selectedTextClipId: '',
  deleteTextClipById: (id) => deleted.text.push(id),
  deleteMusicClipById: (id) => deleted.music.push(id),
  selectTextClip() {},
  pushTimelineHistory() {},
  snapTimelineTime: (v) => v,
  scheduleRaf() {},
  renderTextOverlayTrack() {},
  renderTextOverlayPreview() {},
  renderMusicTrack() {},
  hideSnapGuide() {},
  autoSaveTimelineProject() {},
});
vm.runInContext(escSrc + '\n' + tSrc + '\n' + mSrc, tlCtx);
tlCtx.renderTextOverlayTrack();
tlCtx.renderMusicTrack();

const textCard = els.textOverlayTrack.children[0];
const musicCard = els.musicTrack.children[0];
assert.ok(!textCard.innerHTML.includes('<img'), 'Unescaped <img> in textOverlayCard');
assert.ok(textCard.innerHTML.includes('&lt;img'), 'Expected escaped &lt;img in textOverlayCard');
assert.ok(!musicCard.innerHTML.includes('<svg'), 'Unescaped <svg> in musicCard');
assert.ok(musicCard.innerHTML.includes('&lt;svg'), 'Expected escaped &lt;svg in musicCard');

textCard._actionBtn.listeners.click({ stopPropagation() {} });
musicCard._actionBtn.listeners.click({ stopPropagation() {} });
assert.deepEqual(deleted.text, ["txt_id'\"<1>"]);
assert.deepEqual(deleted.music, ["mus'\"<2>"]);
console.log('TIMELINE_XSS_OK');
"""
    r = subprocess.run(["node", "-e", script, str(tl_path)], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "TIMELINE_XSS_OK" in r.stdout

