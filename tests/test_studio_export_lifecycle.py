"""Studio export regression tests: queue races, cancellation, and chosen aspect ratio."""
import asyncio
import json
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import workflow_api as wf


@pytest.fixture(autouse=True)
def isolated_export_registry():
    with patch.object(wf, "_EXPORT_JOBS", {}):
        yield


def submit(**overrides):
    payload = {"stem": "video", "resolution": "720p", "bitrate_kbps": 500}
    payload.update(overrides)
    return asyncio.run(wf.api_export_custom_video(payload))


@pytest.mark.parametrize("overrides", [
    {"format": "webm"}, {"resolution": "8k"}, {"bitrate_kbps": float("inf")},
    {"bitrate_kbps": 500.5}, {"bitrate_kbps": True}, {"canvas_settings": {"video_scale": float("nan")}},
])
def test_invalid_export_never_starts_worker(overrides):
    with patch.object(wf.threading, "Thread") as thread:
        with pytest.raises(wf.HTTPException) as failure:
            submit(**overrides)
    assert failure.value.status_code == 400
    thread.assert_not_called()
    assert not wf._EXPORT_JOBS


def test_repeated_clicks_reuse_one_frozen_export():
    with patch.object(wf.threading, "Thread") as thread:
        first = submit()
        second = submit()
    assert first["job_id"] == second["job_id"]
    assert second["reused"] is True
    assert thread.call_count == 1
    assert len(wf._EXPORT_JOBS) == 1


def test_different_options_cannot_queue_over_same_video():
    with patch.object(wf.threading, "Thread") as thread:
        submit()
        with pytest.raises(wf.HTTPException) as failure:
            submit(resolution="1080p")
    assert failure.value.status_code == 409
    assert thread.call_count == 1


def test_old_active_job_is_not_removed_by_ttl():
    wf._EXPORT_JOBS["active"] = {"status": "running", "stem": "other", "created_at": time.time() - 9000}
    wf._EXPORT_JOBS["expired"] = {"status": "done", "created_at": time.time() - 9000}
    with patch.object(wf.threading, "Thread"):
        submit()
    assert "active" in wf._EXPORT_JOBS
    assert "expired" not in wf._EXPORT_JOBS


def test_cancel_before_worker_initializes_never_executes_export():
    with patch.object(wf.threading, "Thread"):
        job_id = submit()["job_id"]
    result = asyncio.run(wf.api_export_cancel({"job_id": job_id}))
    assert result["cancelled"] is True
    with patch.object(wf, "_execute_custom_export") as execute:
        wf._export_job_worker(job_id, {"stem": "video"})
    execute.assert_not_called()
    assert wf._EXPORT_JOBS[job_id]["status"] == "cancelled"


def test_cancelled_encoder_exception_is_reported_as_cancelled():
    with patch.object(wf.threading, "Thread"):
        job_id = submit()["job_id"]

    def encoder_interrupted(payload, job_ctl):
        asyncio.run(wf.api_export_cancel({"job_id": job_id}))
        raise RuntimeError("encoder process was terminated")

    with patch.object(wf, "_execute_custom_export", side_effect=encoder_interrupted):
        wf._export_job_worker(job_id, {"stem": "video"})
    assert wf._EXPORT_JOBS[job_id]["status"] == "cancelled"
    assert wf._EXPORT_JOBS[job_id]["error"] is None


def test_cancel_completed_export_preserves_result_and_process():
    process = Mock()
    wf._EXPORT_JOBS["done"] = {"status": "done", "result": {"filename": "finished.mp4"},
                                "job_ctl": {"proc": process, "cancelled": False}}
    response = asyncio.run(wf.api_export_cancel({"job_id": "done"}))
    assert response["cancelled"] is False
    assert wf._EXPORT_JOBS["done"]["result"]["filename"] == "finished.mp4"
    assert wf._EXPORT_JOBS["done"]["job_ctl"]["cancelled"] is False
    process.kill.assert_not_called()


def test_publication_wins_late_cancel_before_worker_reports_done():
    wf._EXPORT_JOBS["publishing"] = {"status": "running", "job_ctl": {"published": True, "cancelled": False}}
    response = asyncio.run(wf.api_export_cancel({"job_id": "publishing"}))
    assert response["cancelled"] is False
    assert wf._EXPORT_JOBS["publishing"]["job_ctl"]["cancelled"] is False


def test_worker_start_failure_does_not_leave_queued_job():
    with patch.object(wf.threading, "Thread") as thread:
        thread.return_value.start.side_effect = RuntimeError("cannot start thread")
        with pytest.raises(wf.HTTPException) as failure:
            submit()
    assert failure.value.status_code == 503
    assert not wf._EXPORT_JOBS


@pytest.mark.parametrize("resolution,aspect,expected", [
    ("720p", "4:5", (720, 900)), ("1080p", "4:5", (1080, 1350)),
    ("720p", "16:9", (1280, 720)), ("1080p", "9:16", (1080, 1920)),
    ("2k", "1:1", (1440, 1440)),
])
def test_selected_export_ratio_is_respected(resolution, aspect, expected):
    assert wf._custom_export_dimensions(resolution, aspect, Path("source.mp4")) == expected


def test_original_ratio_uses_source_dimensions_and_releases_probe():
    probe = Mock()
    probe.get.side_effect = [1920.0, 1080.0]
    with patch.object(wf.cv2, "VideoCapture", return_value=probe):
        dimensions = wf._custom_export_dimensions("720p", "original", Path("landscape.mp4"))
    assert dimensions == (1280, 720)
    probe.release.assert_called_once()


def test_original_ratio_does_not_silently_turn_invalid_source_into_portrait():
    probe = Mock()
    probe.get.side_effect = [0.0, float("nan")]
    with patch.object(wf.cv2, "VideoCapture", return_value=probe):
        with pytest.raises(wf.HTTPException) as failure:
            wf._custom_export_dimensions("720p", "original", Path("unreadable.mp4"))
    assert failure.value.status_code == 400
    probe.release.assert_called_once()

@pytest.fixture
def export_workspace(tmp_path, monkeypatch):
    for name, directory in (("WORKSPACE", "jobs"), ("INPUT_DIR", "input"),
                            ("DOWNLOADS_DIR", "downloads"), ("OUTPUT_DIR", "output"),
                            ("THUMBNAILS_DIR", "thumbs")):
        path = tmp_path / directory
        path.mkdir()
        monkeypatch.setattr(wf, name, path)
    job = wf.WORKSPACE / "video"
    job.mkdir()
    return job


@pytest.mark.parametrize("source_version", ["raw", "final"])
def test_export_of_applied_timeline_never_reuses_untrimmed_audio(export_workspace, monkeypatch, source_version):
    source = wf.INPUT_DIR / "video.mp4"
    final = export_workspace / "final_video.mp4"
    source.write_bytes(b"uncut source")
    final.write_bytes(b"cut timeline")
    (export_workspace / "mixed.wav").write_bytes(b"untrimmed old mixed audio")
    (export_workspace / "manual_tts_track.wav").write_bytes(b"voice already mixed by timeline")
    commands = []

    def stop_after_command(command, job_ctl=None, timeout=900):
        commands.append(command)
        return subprocess.CompletedProcess(command, 1, "", "test stops encoding")

    monkeypatch.setattr(wf, "_valid_final_video", lambda path, defer=False: Path(path).is_file())
    monkeypatch.setattr(wf, "probe_stream_durations", lambda path: {"video": 2.0, "audio": 2.0})
    monkeypatch.setattr(wf, "_run_ffmpeg_ctl", stop_after_command)
    with pytest.raises(wf.HTTPException):
        wf._execute_custom_export({
            "stem": "video", "resolution": "720p", "bitrate_kbps": 500,
            "timeline_applied": True, "timeline_source_version": source_version, "tts_mix": True,
            "canvas_settings": {"aspect_ratio": "16:9", "auto_crop_black_bars": False},
        })
    assert commands
    for command in commands:
        assert command[command.index("-i") + 1] == str(final)
        assert str(source) not in command
        assert str(export_workspace / "mixed.wav") not in command
        assert str(export_workspace / "manual_tts_track.wav") not in command


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required for real media acceptance")
def test_real_cut_speed_and_export_keep_two_second_timeline(export_workspace):
    source = wf.INPUT_DIR / "video.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=24:duration=4",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(source),
    ], check=True, timeout=30, capture_output=True)
    wf._execute_apply_edits({"stem": "video", "target_version": "raw", "clips": [
        {"start": 0, "end": 1, "at": 0}, {"start": 2, "end": 4, "at": 1, "speed": 2},
    ]})
    exported = wf._execute_custom_export({
        "stem": "video", "resolution": "720p", "bitrate_kbps": 500,
        "timeline_applied": True, "timeline_source_version": "raw", "export_srt": False,
        "canvas_settings": {"aspect_ratio": "original", "auto_crop_black_bars": False},
    })
    output = Path(exported["output_file"])
    durations = wf.probe_stream_durations(str(output))
    assert abs(durations["video"] - 2.0) < 0.15
    cap = wf.cv2.VideoCapture(str(output))
    try:
        assert (int(cap.get(wf.cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(wf.cv2.CAP_PROP_FRAME_HEIGHT))) == (1280, 720)
    finally:
        cap.release()
    assert output.is_file()
    assert source.is_file()


@pytest.mark.parametrize("with_map", [True, False, "crop"])
def test_raw_timeline_export_retimes_source_covers_without_retiming_text_twice(export_workspace, monkeypatch, with_map):
    source = wf.INPUT_DIR / "video.mp4"
    source.write_bytes(b"original")
    (export_workspace / "final_video.mp4").write_bytes(b"edited")
    ass = export_workspace / "custom_styled.ass"
    metadata = {"version": 6, "settings": {}, "boxes": [{"start": 22, "end": 24,
                "x_pct": 0.2, "y_pct": 0.7, "max_x_pct": 0.8, "max_y_pct": 0.8}], "text_boxes": []}
    ass.write_text("[Script Info]\n; ToolV1BlurData: " + json.dumps(metadata) + "\n[Events]\n"
                   "Dialogue: 0,0:00:22.00,0:00:24.00,BgStyle,,0,0,0,,cover\n"
                   "Dialogue: 1,0:00:02.00,0:00:04.00,TextStyle,,0,0,0,,retimed text\n", encoding="utf-8")
    if with_map:
        (export_workspace / "studio_timeline_render.json").write_text(json.dumps({
            "target_version": "raw", "clips": [{"start": 20, "end": 30, **({"crop": {"x": 0.1, "w": 0.8}} if with_map == "crop" else {})}],
        }), encoding="utf-8")
    monkeypatch.setattr(wf, "_valid_final_video", lambda path, defer=False: Path(path).is_file())
    monkeypatch.setattr(wf, "probe_stream_durations", lambda path: {"video": 10.0, "audio": 10.0})
    monkeypatch.setattr(wf, "build_custom_ass_file", lambda *args: ass)
    monkeypatch.setattr(wf, "_run_ffmpeg_ctl", lambda command, job_ctl=None, **kwargs: subprocess.CompletedProcess(command, 1, "", "test stops encoding"))
    with pytest.raises(wf.HTTPException) as failure:
        wf._execute_custom_export({"stem": "video", "resolution": "720p", "bitrate_kbps": 500,
            "timeline_applied": True, "timeline_source_version": "raw",
            "canvas_settings": {"aspect_ratio": "16:9", "auto_crop_black_bars": False}})
    mapped = export_workspace / "timeline_export_styled.ass"
    if not with_map or with_map == "crop":
        assert failure.value.status_code == 409
        assert not mapped.exists()
        return
    text = mapped.read_text(encoding="utf-8")
    assert "0:00:02.00,0:00:04.00,BgStyle" in text
    assert "0:00:02.00,0:00:04.00,TextStyle" in text
    assert "0:00:22.00" not in text
    from subtitle_blur import read_ass_blur_metadata
    remapped_blur = read_ass_blur_metadata(text)
    assert remapped_blur["boxes"][0]["start"] == 2
    assert remapped_blur["boxes"][0]["end"] == 4


@pytest.mark.parametrize("prepended,expected_start", [(True, 0.8), (False, 0.0)])
def test_sidecar_srt_follows_successful_thumbnail_intro(export_workspace, monkeypatch, prepended, expected_start):
    (wf.INPUT_DIR / "video.mp4").write_bytes(b"source")
    (export_workspace / "thumbnail.jpg").write_bytes(b"thumbnail")
    (export_workspace / "translated.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8")
    monkeypatch.setattr(wf, "_valid_final_video", lambda path, defer=False: Path(path).is_file())
    monkeypatch.setattr(wf, "probe_stream_durations", lambda path: {"video": 2.0, "audio": 2.0})
    monkeypatch.setattr(wf, "build_custom_ass_file", lambda *args: None)
    def encode(command, job_ctl=None, **kwargs):
        Path(command[-1]).write_bytes(b"encoded")
        return subprocess.CompletedProcess(command, 0, "", "")
    monkeypatch.setattr(wf, "_run_ffmpeg_ctl", encode)
    monkeypatch.setattr(wf, "_prepend_thumbnail_file", lambda *args, **kwargs: prepended)
    result = wf._execute_custom_export({"stem": "video", "resolution": "720p", "bitrate_kbps": 500,
        "export_srt": True, "prepend_thumbnail": True, "thumbnail_duration_s": 0.8,
        "canvas_settings": {"aspect_ratio": "16:9", "auto_crop_black_bars": False}})
    subtitles = wf.parse_srt(Path(result["exported_srt"]).read_text(encoding="utf-8-sig"))
    assert subtitles[0]["start"] == expected_start
    assert subtitles[0]["end"] == expected_start + 1.0
