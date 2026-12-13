"""Regressions for captions after cuts, source recovery and failed publication."""
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import workflow_api as wf  # noqa: E402


@pytest.fixture
def render_case(tmp_path, monkeypatch):
    directories = {name: tmp_path / name for name in ("workspace", "input", "downloads", "thumbs")}
    for directory in directories.values():
        directory.mkdir()
    for attr, name in (("WORKSPACE", "workspace"), ("INPUT_DIR", "input"), ("DOWNLOADS_DIR", "downloads"), ("THUMBNAILS_DIR", "thumbs")):
        monkeypatch.setattr(wf, attr, directories[name])
    stem = "stability_case"
    job = directories["workspace"] / stem
    job.mkdir()
    (directories["input"] / (stem + ".mp4")).write_bytes(b"source" * 512)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda _: None)
    monkeypatch.setattr(wf, "_assert_stem_not_in_active_pipeline", lambda _: None)
    monkeypatch.setattr(wf, "_valid_final_video", lambda path: Path(path).is_file())

    def render(source, clips, destination, **kwargs):
        Path(destination).write_bytes(b"rendered" * 512)
        kwargs["normalized_clips_out"]["clips"] = clips
        return True

    monkeypatch.setattr(wf, "_apply_timeline_edits_file", render)
    monkeypatch.setattr(wf.subprocess, "run", lambda *args, **kwargs: None)
    return job, lambda clips, version="raw": wf._execute_apply_edits({"stem": stem, "target_version": version, "clips": clips})


def srt(start, end, text):
    return f"1\n{wf.format_srt_timestamp(start)} --> {wf.format_srt_timestamp(end)}\n{text}\n"


def test_cut_with_no_cues_clears_both_active_tracks_and_recovers_from_sources(render_case):
    job, apply = render_case
    original = srt(0, 1, "source cue")
    translated = srt(0, 1, "translated cue")
    (job / "original.srt").write_text(original, encoding="utf-8")
    (job / "translated.srt").write_text(translated, encoding="utf-8")
    result = apply([{"start": 5, "end": 10}])
    assert result["subtitles"] == []
    assert (job / "translated.srt").read_text(encoding="utf-8") == ""
    assert (job / "original.srt").read_text(encoding="utf-8") == ""
    assert (job / "translated.source.srt").read_text(encoding="utf-8") == translated
    assert (job / "original.source.srt").read_text(encoding="utf-8") == original
    recovered = apply([{"start": 0, "end": 2}])
    assert recovered["subtitles"][0]["text"] == "translated cue"
    assert wf.parse_srt((job / "original.srt").read_text(encoding="utf-8"))[0]["text"] == "source cue"


def test_original_only_captions_are_retimed_without_creating_translation(render_case):
    job, apply = render_case
    (job / "original.srt").write_text(srt(5, 7, "source only"), encoding="utf-8")
    result = apply([{"start": 5, "end": 10}])
    cues = wf.parse_srt((job / "original.srt").read_text(encoding="utf-8"))
    assert (cues[0]["start"], cues[0]["end"]) == (0, 2)
    assert result["subtitles"] == []
    assert not (job / "translated.srt").exists()


def test_original_cues_keep_their_own_boundaries(render_case):
    job, apply = render_case
    (job / "original.srt").write_text(srt(5, 7, "merged original"), encoding="utf-8")
    (job / "translated.srt").write_text(srt(5, 6, "translation"), encoding="utf-8")
    apply([{"start": 5, "end": 10}])
    cues = wf.parse_srt((job / "original.srt").read_text(encoding="utf-8"))
    assert (cues[0]["start"], cues[0]["end"]) == (0, 2)


def test_final_reorder_does_not_rewrite_raw_caption_source(render_case):
    job, apply = render_case
    original = srt(0, 1, "first") + "\n" + srt(1, 2, "second").replace("1\n", "2\n", 1)
    (job / "translated.srt").write_text(original, encoding="utf-8")
    apply([{"start": 0, "end": 2}])
    apply([{"start": 1, "end": 2}, {"start": 0, "end": 1}], "final")
    source_before = (job / "translated.source.srt").read_text(encoding="utf-8")
    apply([{"start": 0, "end": 2}], "final")
    assert (job / "translated.source.srt").read_text(encoding="utf-8") == source_before
    assert [cue["text"] for cue in wf.parse_srt(source_before)] == ["first", "second"]


@pytest.mark.parametrize("clips,cues,expected", [
    ([{"start": 0, "end": 10, "reverse": True}], [{"start": 2, "end": 4, "text": "reverse"}], [(6, 8)]),
    ([{"start": 0, "end": 10, "freeze": 1}], [{"start": 0, "end": 2, "text": "hold"}], [(0, 3)]),
    ([{"start": 0, "end": 1}], [{"start": 0.1, "end": 0.2, "text": "short"}], [(0.1, 0.2)]),
    ([{"start": 0, "end": 10, "trans": {"type": "fade", "dur": 1}}, {"start": 20, "end": 20.5}], [{"start": 20, "end": 20.5, "text": "next"}], [(9.55, 10.05)]),
])
def test_srt_timing_matches_render_and_metadata(clips, cues, expected):
    out = wf._retime_subtitles_to_timeline(cues, [], clips)
    assert [(cue["start"], cue["end"]) for cue in out] == expected


def test_caption_write_failure_is_reported_instead_of_false_success(render_case, monkeypatch):
    job, apply = render_case
    (job / "translated.srt").write_text(srt(0, 2, "caption"), encoding="utf-8")
    original_write = wf.atomic_write_text

    def fail_caption(path, text, *args, **kwargs):
        if Path(path).name == "translated.srt":
            raise OSError("injected caption disk failure")
        return original_write(path, text, *args, **kwargs)

    monkeypatch.setattr(wf, "atomic_write_text", fail_caption)
    with pytest.raises(HTTPException) as caught:
        apply([{"start": 0, "end": 2}])
    assert caught.value.status_code == 500
    assert "phụ đề" in caught.value.detail

@pytest.mark.parametrize("srt_type", ["translated", "chinese", "bilingual"])
def test_export_uses_same_caption_snapshot_for_burn_and_sidecar(render_case, monkeypatch, srt_type):
    import subprocess
    job, _ = render_case
    (job / "original.srt").write_text(srt(0, 1, "original A"), encoding="utf-8")
    (job / "translated.srt").write_text(srt(0, 1, "translation A"), encoding="utf-8")
    monkeypatch.setattr(wf, "OUTPUT_DIR", job / "output")
    monkeypatch.setattr(wf, "probe_stream_durations", lambda _: {"video": 2, "audio": 2})
    burn_snapshots = []

    def build_ass(directory, cfg, *args):
        burn_snapshots.append(cfg["_studio_translated_srt_snapshot"])
        return None

    def encode(command, job_ctl=None, **kwargs):
        (job / "original.srt").write_text(srt(0, 1, "original B"), encoding="utf-8")
        (job / "translated.srt").write_text(srt(0, 1, "translation B"), encoding="utf-8")
        assert (job / "studio_export_caption_snapshot.srt").read_text(encoding="utf-8") == burn_snapshots[0]
        Path(command[-1]).write_bytes(b"encoded" * 1024)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(wf, "build_custom_ass_file", build_ass)
    monkeypatch.setattr(wf, "_run_ffmpeg_ctl", encode)
    result = wf._execute_custom_export({"stem": "stability_case", "resolution": "720p", "bitrate_kbps": 500,
        "export_srt": True, "srt_type": srt_type,
        "canvas_settings": {"aspect_ratio": "16:9", "auto_crop_black_bars": False}})
    sidecar = Path(result["exported_srt"]).read_text(encoding="utf-8-sig")
    assert " B" not in sidecar
    assert ("original A" if srt_type == "chinese" else "translation A") in sidecar
    if srt_type == "bilingual":
        assert "original A" in sidecar


def test_empty_snapshot_removes_stale_ass_text_and_keeps_source_cover(tmp_path):
    (tmp_path / "final.ass").write_text("[Script Info]\nPlayResX: 160\nPlayResY: 90\n[V4+ Styles]\n[Events]\n"
        "Dialogue: 0,0:00:00.00,0:00:02.00,BgStyle,,0,0,0,,cover\n"
        "Dialogue: 1,0:00:00.00,0:00:02.00,TextStyle,,0,0,0,,old caption\n", encoding="utf-8")
    ass = wf.build_custom_ass_file(tmp_path, {"_studio_translated_srt_snapshot": ""}, 160, 90)
    assert ass is not None
    content = ass.read_text(encoding="utf-8")
    assert "old caption" not in content
    assert ",BgStyle," in content


def test_reverse_freeze_filter_holds_frame_and_silence_at_head():
    graph = wf._build_timeline_filter_graph([{"start": 0, "end": 2, "reverse": True, "freeze": 0.4}], True)
    video = next(line for line in graph["filter_lines"] if "[0:v]" in line)
    audio = next(line for line in graph["filter_lines"] if "[0:a]" in line)
    assert video.index("reverse") < video.index("tpad=start_duration=0.400:start_mode=clone")
    assert audio.index("areverse") < audio.index("adelay=400:all=1")

@pytest.mark.parametrize("version,new_text,expected_raw", [("raw", "", ""), ("final", "final edit", "raw original")])
def test_subtitle_save_keeps_source_deletions_and_versions_isolated(render_case, version, new_text, expected_raw):
    import asyncio
    job, _ = render_case
    (job / "translated.source.srt").write_text(srt(0, 1, "raw original"), encoding="utf-8")
    cues = [{"start": 0, "end": 1, "text": new_text}] if new_text else []
    result = asyncio.run(wf.api_save_workflow_subtitles({"stem": "stability_case", "video_version": version, "subtitles": cues}))
    assert result["status"] == "ok"
    source = (job / "translated.source.srt").read_text(encoding="utf-8")
    assert expected_raw in source
    if not expected_raw:
        assert source == ""

@pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="FFmpeg required")
def test_real_reverse_freeze_holds_blue_frame_and_starts_with_silence(tmp_path):
    import subprocess
    source, output = tmp_path / "source.mp4", tmp_path / "reverse-freeze.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=red:size=160x90:rate=24:duration=1",
        "-f", "lavfi", "-i", "color=blue:size=160x90:rate=24:duration=1", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "2:a", "-c:v", "libx264", "-preset", "ultrafast",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(source)], check=True, capture_output=True, timeout=30)
    graph = wf._build_timeline_filter_graph([{"start": 0, "end": 2, "reverse": True, "freeze": 0.4}], True, 160, 90)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(source), "-filter_complex", ";".join(graph["filter_lines"]),
        "-map", "[outv]", "-map", "[outa]", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(output)], check=True, capture_output=True, timeout=30)
    cap = wf.cv2.VideoCapture(str(output))
    try:
        cap.set(wf.cv2.CAP_PROP_POS_MSEC, 150)
        ok, frame = cap.read()
        assert ok and frame[:, :, 0].mean() > frame[:, :, 2].mean() + 100
        cap.set(wf.cv2.CAP_PROP_POS_MSEC, 2000)
        ok, frame = cap.read()
        assert ok and frame[:, :, 2].mean() > frame[:, :, 0].mean() + 100
    finally:
        cap.release()
    audio = subprocess.run(["ffmpeg", "-v", "error", "-i", str(output), "-vn", "-ac", "1", "-ar", "8000", "-f", "f32le", "-"], check=True, capture_output=True, timeout=30)
    samples = wf.np.frombuffer(audio.stdout, dtype="float32")
    assert float(wf.np.sqrt(wf.np.mean(samples[:2000] ** 2))) < 0.002
    assert float(wf.np.sqrt(wf.np.mean(samples[5000:7000] ** 2))) > 0.01
