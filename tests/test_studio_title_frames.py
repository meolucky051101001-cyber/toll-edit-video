"""Title geometry, safe ASS, caption hiding and real libass pixel regression checks."""
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

import workflow_api as wf
from studio_title_frames import (
    fit_title_text, frame_geometry, hide_ass_captions, hide_srt_captions,
    normalize_title_clip, title_hidden_intervals,
)


def title(**overrides):
    clip = {"id": "txt_title", "text": "Title riêng", "at": 0.2, "dur": 0.4,
            "pos": {"x": 0.5, "y": 0.5}, "boxWidthPct": 0.9,
            "style": {"fontSize": 64, "color": "#FFFFFF", "outlineWidth": 0, "bold": True},
            "titleFrame": {"background": "#000000", "heightPct": 0.14, "hideSubtitles": True}}
    clip.update(overrides)
    return clip


def test_rectangle_is_independent_of_text_and_font():
    first = normalize_title_clip(title(text="", style={"fontSize": 12}))
    second = normalize_title_clip(title(text="Long title " * 80, style={"fontSize": 240}))
    assert frame_geometry(first, 1080, 1920) == frame_geometry(second, 1080, 1920)
    ass = wf._build_text_ass_clips([first], 1080, 1920)
    assert "\\p1}m 0 0 l 972 0 972 269 0 269" in ass
    assert "Dialogue: 0," in ass and "Dialogue: 1," in ass
    assert "BorderStyle=3" not in ass


def test_title_font_uses_1920_reference_while_generic_text_stays_unchanged():
    ass = wf._build_text_ass_clips([title(text="A"), {"text": "A", "style": {"fontSize": 64}}], 1080, 960)
    assert "Style: TT0,Arial,32.000," in ass
    assert "Style: TC1,Arial,64," in ass
    assert ",1,0.000,0,5," in ass


def test_frame_clamps_at_source_edges_and_white_preset():
    clip = normalize_title_clip(title(pos={"x": 0, "y": 1}, boxWidthPct=2,
                                      style={"color": "#000000"},
                                      titleFrame={"background": "#FFFFFF", "heightPct": 0.8}))
    assert frame_geometry(clip, 100, 200) == (0, 80, 100, 200)
    ass = wf._build_text_ass_clips([clip], 100, 200)
    assert "Style: TF0,Arial,1,&H00FFFFFF" in ass
    assert "Style: TT0,Arial," in ass
    assert "\\clip(0,80,100,200)" in ass


@pytest.mark.parametrize("field,value", [("at", float("nan")), ("dur", float("inf")),
                                          ("boxWidthPct", "nan"), ("style", {"fontSize": "inf"}),
                                          ("titleFrame", {"heightPct": float("nan")})])
def test_nonfinite_title_fields_rejected(field, value):
    with pytest.raises(ValueError, match="hữu hạn"):
        wf._build_text_ass_clips([title(**{field: value})])


def test_color_and_text_cannot_inject_ass_styles_or_overrides():
    ass = wf._build_text_ass_clips([title(text=r"C:\New\n\h{\pos(0,0)}",
                                        style={"color": "#FFFFFF\nStyle: Injected", "outlineColor": "evil"},
                                        titleFrame={"background": "red,0\nDialogue: injected"})])
    assert "Injected" not in ass and "injected" not in ass
    assert "C:\\\u2060New" in ass
    assert "\\\u2060n" in ass and "\\\u2060h" in ass
    assert r"{\pos(0,0)}" not in ass


def test_multiline_and_long_words_fit_inside_fixed_frame():
    clip = normalize_title_clip(title(text="Dòng đầu\n" + "W" * 180, boxWidthPct=0.2,
                                      style={"fontSize": 240}, titleFrame={"heightPct": 0.04}))
    size, lines = fit_title_text(clip, 1080, 1920)
    assert size < 240
    assert len(lines) > 1
    assert size * 1.2 * len(lines) <= 77 * 0.84 + 0.01
    assert "".join(lines).replace(" ", "") == clip["text"].replace("\n", "").replace(" ", "")


def test_hiding_subtracts_both_ass_layers_and_blur_but_keeps_titles():
    marker = {"version": 1, "settings": {"keep": True},
              "boxes": [{"start": 0, "end": 5, "x": 10}],
              "text_boxes": [{"start": 0, "end": 5, "x": 20}]}
    content = "[Script Info]\n; ToolV1BlurData: " + json.dumps(marker) + "\n[Events]\n" + "\n".join([
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        "Dialogue: 1,0:00:00.00,0:00:05.00,TextStyle,,0,0,0,,Xin,chào",
        r"Dialogue: 0,0:00:00.00,0:00:05.00,BgStyle,,0,0,0,,{\p1}m 0 0 l 10 10",
        "Dialogue: 0,0:00:00.00,0:00:05.00,TF0,,0,0,0,,title",
    ])
    hidden = [{"start": 1, "end": 2}, {"start": 1.5, "end": 3}]
    result = hide_ass_captions(content, hidden)
    assert result.count(",TextStyle,") == 2 and result.count(",BgStyle,") == 2
    assert "0:00:00.00,0:00:01.00,TextStyle" in result
    assert "0:00:03.00,0:00:05.00,TextStyle" in result
    assert "0:00:00.00,0:00:05.00,TF0" in result
    metadata = json.loads(next(line.split(": ", 1)[1] for line in result.splitlines() if line.startswith("; ToolV1BlurData:")))
    assert metadata["boxes"] == [{"start": 0, "end": 1, "x": 10}, {"start": 3, "end": 5, "x": 10}]
    assert metadata["settings"] == {"keep": True}
    assert ",,Xin,chào" in result


def test_hiding_srt_burn_preserves_original_sidecar_cues():
    cues = [{"start": 0, "end": 5, "text": "Full sidecar"}]
    assert hide_srt_captions(cues, [{"start": 1, "end": 3}]) == [
        {"start": 0, "end": 1, "text": "Full sidecar"},
        {"start": 3, "end": 5, "text": "Full sidecar"}]
    assert cues == [{"start": 0, "end": 5, "text": "Full sidecar"}]
    assert title_hidden_intervals([title(at=4, dur=2), title(at=5, dur=3)]) == [{"start": 4, "end": 8}]
    assert title_hidden_intervals([title(titleFrame={"hideSubtitles": False})]) == []


def test_renderer_records_hide_intervals_in_output_time_once(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    normalized = {}
    probe = subprocess.CompletedProcess([], 0, json.dumps({"streams": [{"codec_type": "video", "width": 320, "height": 240}], "format": {"duration": "8"}}), "")
    def fake_ffmpeg(cmd, job_ctl=None, **kwargs):
        Path(cmd[-1]).write_bytes(b"rendered" * 1024)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    with patch.object(wf.subprocess, "run", return_value=probe), patch.object(wf, "_run_ffmpeg_ctl", side_effect=fake_ffmpeg):
        assert wf._apply_timeline_edits_file(source, [{"start": 0, "end": 2, "at": 0}, {"start": 4, "end": 8, "at": 6, "speed": 2}],
                                             tmp_path / "out.mp4", text_clips=[title(at=6.5, dur=1)],
                                             normalized_clips_out=normalized)
    assert normalized["title_hidden_intervals"] == [{"start": 2.5, "end": 3.5}]


@pytest.mark.parametrize("background", ["#000000", "#FFFFFF"])
def test_real_ffmpeg_rectangle_pixels_bounds_and_timing(tmp_path, background):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg unavailable")
    from PIL import Image
    clip = title(text="", boxWidthPct=1, titleFrame={"background": background, "heightPct": 0.2})
    ass = tmp_path / "title.ass"
    ass.write_text(wf._build_text_ass_clips([clip], 320, 240), encoding="utf-8")
    result = subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=320x240:r=10:d=1",
                             "-vf", "ass=title.ass", "-threads", "1", "-frames:v", "10", "frame%02d.png"],
                            cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    before = Image.open(tmp_path / "frame01.png").convert("RGB")
    during = Image.open(tmp_path / "frame04.png").convert("RGB")
    after = Image.open(tmp_path / "frame09.png").convert("RGB")
    expected = 255 if background == "#FFFFFF" else 0
    left, top, right, bottom = frame_geometry(normalize_title_clip(clip), 320, 240)
    assert (left, right) == (0, 320)
    for x in (0, 160, 319):
        for y in (top, top + 1, bottom - 1):
            assert all(abs(channel - expected) <= 2 for channel in during.getpixel((x, y)))
        for y in (top - 1, bottom):
            assert during.getpixel((x, y))[0] > 240
            assert during.getpixel((x, y))[1] < 5
    assert before.getpixel((160, 120))[0] > 240
    assert after.getpixel((160, 120))[0] > 240


@pytest.fixture
def title_export_workspace(tmp_path, monkeypatch):
    for name, directory in (("WORKSPACE", "jobs"), ("INPUT_DIR", "input"),
                            ("DOWNLOADS_DIR", "downloads"), ("OUTPUT_DIR", "output"),
                            ("THUMBNAILS_DIR", "thumbs")):
        path = tmp_path / directory
        path.mkdir()
        monkeypatch.setattr(wf, name, path)
    job = wf.WORKSPACE / "video"
    job.mkdir()
    (wf.INPUT_DIR / "video.mp4").write_bytes(b"raw")
    (job / "final_video.mp4").write_bytes(b"edited")
    monkeypatch.setattr(wf, "_valid_final_video", lambda path, defer=False: Path(path).is_file())
    monkeypatch.setattr(wf, "probe_stream_durations", lambda path: {"video": 5, "audio": 5})
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *args, **kwargs: None)
    return job


@pytest.mark.parametrize("use_ass,hide_entire", [(True, False), (False, False), (False, True)])
def test_custom_export_hides_burn_only_and_preserves_complete_sidecar(title_export_workspace, monkeypatch, use_ass, hide_entire):
    job = title_export_workspace
    original_srt = "1\n00:00:00,000 --> 00:00:05,000\nFull caption\n"
    (job / "translated.srt").write_text(original_srt, encoding="utf-8")
    (job / "studio_timeline_render.json").write_text(json.dumps({
        "target_version": "raw", "clips": [{"start": 20, "end": 25}],
        "title_intervals_timebase": "output",
        "title_hidden_intervals": [{"start": 0 if hide_entire else 1, "end": 5 if hide_entire else 3}],
    }), encoding="utf-8")
    ass = job / "custom_styled.ass"
    ass.write_text("[Script Info]\n[Events]\n"
                   "Dialogue: 0,0:00:20.00,0:00:25.00,BgStyle,,0,0,0,,cover\n"
                   "Dialogue: 1,0:00:00.00,0:00:05.00,TextStyle,,0,0,0,,Full caption\n", encoding="utf-8")
    monkeypatch.setattr(wf, "build_custom_ass_file", lambda *args: ass if use_ass else None)
    commands = []
    def encode(command, job_ctl=None, **kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b"exported")
        return subprocess.CompletedProcess(command, 0, "", "")
    monkeypatch.setattr(wf, "_run_ffmpeg_ctl", encode)
    result = wf._execute_custom_export({"stem": "video", "resolution": "720p", "bitrate_kbps": 500,
        "timeline_applied": True, "timeline_source_version": "raw", "export_srt": True,
        "canvas_settings": {"aspect_ratio": "16:9", "auto_crop_black_bars": False}})
    sidecar = wf.parse_srt(Path(result["exported_srt"]).read_text(encoding="utf-8-sig"))
    assert [(c["start"], c["end"], c["text"]) for c in sidecar] == [(0, 5, "Full caption")]
    assert (job / "translated.srt").read_text(encoding="utf-8") == original_srt
    if use_ass:
        burn = (job / "title_export_styled.ass").read_text(encoding="utf-8")
        for style in ("TextStyle", "BgStyle"):
            assert f"0:00:00.00,0:00:01.00,{style}" in burn
            assert f"0:00:03.00,0:00:05.00,{style}" in burn
        assert "0:00:20.00" not in burn
    else:
        burn = wf.parse_srt((job / "studio_export_caption_snapshot.srt").read_text(encoding="utf-8"))
        assert [(c["start"], c["end"]) for c in burn] == ([] if hide_entire else [(0, 1), (3, 5)])
        graph = commands[0][commands[0].index("-filter_complex") + 1]
        assert ("subtitles=" not in graph) if hide_entire else ("subtitles=" in graph)


def test_final_source_cannot_claim_to_remove_baked_subtitles(title_export_workspace, monkeypatch):
    monkeypatch.setattr(wf, "_assert_stem_not_in_active_pipeline", lambda *args: None)
    with pytest.raises(wf.HTTPException) as failure:
        wf._execute_apply_edits({"stem": "video", "target_version": "final", "clips": [{"start": 0, "end": 5}],
                                 "text_clips": [title()]})
    assert failure.value.status_code == 409
    assert "Video gốc" in failure.value.detail
