"""Stage 1 deep regression tests: 8 P0 bugs, P1 #12, FFmpeg Audio Filters, Silence Preview, Music srcStart.

Uses real FFmpeg 8.1.2, ffprobe, numpy FFT, and PIL/OpenCV pixel inspection to verify
actual media outputs rather than only string matching.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import shutil
import subprocess
import sys
import time
import wave
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import workflow_api as wf  # noqa: E402
from workflow_helpers import _build_audio_filter_chain, _normalize_audio_filters  # noqa: E402

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _probe_json(path: Path) -> dict:
    res = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,width,height,sample_rate,channels,duration:format=duration",
            "-of", "json", str(path),
        ],
        capture_output=True, text=True, check=True, timeout=20,
    )
    return json.loads(res.stdout)


def _decode_mono_f32(path: Path, sr: int = 44100) -> np.ndarray:
    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
        capture_output=True, check=True, timeout=30,
    )
    return np.frombuffer(res.stdout, dtype=np.float32)


def _dominant_freq_hz(samples: np.ndarray, sr: int = 44100) -> float:
    if len(samples) < 256:
        return 0.0
    win = samples * np.hanning(len(samples))
    spec = np.abs(np.fft.rfft(win))
    freqs = np.fft.rfftfreq(len(win), d=1.0 / sr)
    # Ignore DC bin
    idx = int(np.argmax(spec[1:]) + 1)
    return float(freqs[idx])


def _make_tone_video(path: Path, duration: float = 4.0, freq: float = 440.0, sr: int = 44100, size: str = "160x120") -> Path:
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=navy:s={size}:r=25:d={duration}",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration}:sample_rate={sr}",
            "-ac", "2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-shortest", str(path),
        ],
        check=True, capture_output=True, timeout=30,
    )
    return path


def _make_silent_video(path: Path, duration: float = 2.0, size: str = "160x120", color: str = "blue") -> Path:
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c={color}:s={size}:r=25:d={duration}",
            "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(path),
        ],
        check=True, capture_output=True, timeout=30,
    )
    return path


def _make_wav_dataurl(path: Path, segments: list[tuple[float, float]], sr: int = 44100) -> str:
    """Create a stereo WAV with consecutive (freq_hz, duration_s) segments and return data URL."""
    chunks = []
    for freq, dur in segments:
        t = np.arange(int(round(sr * dur)), dtype=np.float32) / sr
        mono = (0.5 * np.sin(2 * np.pi * freq * t)) if freq > 0 else np.zeros_like(t)
        stereo = np.stack([mono, mono], axis=1)
        chunks.append((stereo * 32767.0).astype(np.int16))
    pcm = np.concatenate(chunks, axis=0)
    with wave.open(str(path), "wb") as wf_wav:
        wf_wav.setnchannels(2)
        wf_wav.setsampwidth(2)
        wf_wav.setframerate(sr)
        wf_wav.writeframes(pcm.tobytes())
    return "data:audio/wav;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _extract_frame_rgb(video_path: Path, ts: float = 0.5) -> Image.Image:
    out_png = video_path.with_suffix(f".frame_{int(ts * 1000)}.png")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-ss", f"{ts:.3f}", "-i", str(video_path), "-frames:v", "1", str(out_png)],
        check=True, capture_output=True, timeout=20,
    )
    return Image.open(out_png).convert("RGB")


# =========================================================================
# P0 #1: muted=True / vocal_mode="mute" A/V sync & duration fidelity
# =========================================================================

@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_p0_1_muted_hook_clip_with_speed_preserves_exact_av_sync_and_duration(tmp_path):
    src = _make_tone_video(tmp_path / "src.mp4", duration=4.0, freq=440.0)
    out = tmp_path / "out.mp4"
    # Hook clip [2..4] at 2x speed (1.0s) muted + main clip [0..2] at 1x speed (2.0s) unmuted -> exact 3.0s
    ok = wf._apply_timeline_edits_file(
        src,
        [
            {"start": 2.0, "end": 4.0, "at": 0.0, "speed": 2.0, "muted": True},
            {"start": 0.0, "end": 2.0, "at": 1.0, "speed": 1.0, "muted": False},
        ],
        out,
        workspace_dir=tmp_path,
    )
    assert ok and out.is_file()
    info = _probe_json(out)
    v_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in info["streams"] if s["codec_type"] == "audio")
    v_dur = float(v_stream["duration"])
    a_dur = float(a_stream["duration"])
    assert abs(v_dur - 3.0) < 0.15, f"Video duration {v_dur} != 3.0"
    assert abs(a_dur - 3.0) < 0.15, f"Audio duration {a_dur} != 3.0"
    assert abs(v_dur - a_dur) < 0.12, f"A/V desync: v={v_dur}, a={a_dur}"

    samples = _decode_mono_f32(out, sr=44100)
    first_sec = samples[int(0.1 * 44100):int(0.85 * 44100)]
    second_part = samples[int(1.25 * 44100):int(2.75 * 44100)]
    assert float(np.sqrt(np.mean(first_sec ** 2))) < 1e-3, "Muted Hook segment must be silent"
    assert float(np.sqrt(np.mean(second_part ** 2))) > 0.05, "Unmuted clip after Hook must be audible"


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_p0_1_global_vocal_mode_mute_and_tts_mix_muted_hook_keep_sync(tmp_path):
    src = _make_tone_video(tmp_path / "src.mp4", duration=4.0, freq=440.0)
    # 1. Global vocal_mode="mute" on reordered Hook [2..4] + [0..1] -> exact 3.0s silent
    out_mute = tmp_path / "out_mute.mp4"
    ok = wf._apply_timeline_edits_file(
        src,
        [{"start": 2.0, "end": 4.0, "at": 0.0}, {"start": 0.0, "end": 1.0, "at": 2.0}],
        out_mute,
        workspace_dir=tmp_path,
        vocal_mode="mute",
    )
    assert ok and out_mute.is_file()
    info = _probe_json(out_mute)
    v_dur = float(next(s for s in info["streams"] if s["codec_type"] == "video")["duration"])
    a_dur = float(next(s for s in info["streams"] if s["codec_type"] == "audio")["duration"])
    assert abs(v_dur - 3.0) < 0.15 and abs(a_dur - 3.0) < 0.15
    assert float(np.sqrt(np.mean(_decode_mono_f32(out_mute) ** 2))) < 1e-3

    # 2. tts_mix=True + muted Hook at 2x speed -> exact 2.0s AND TTS voice heard during Hook
    _make_wav_dataurl(tmp_path / "manual_tts_track.wav", [(660.0, 4.0)])
    out_tts = tmp_path / "out_tts.mp4"
    ok_tts = wf._apply_timeline_edits_file(
        src,
        [{"start": 2.0, "end": 4.0, "at": 0.0, "speed": 2.0, "muted": True}, {"start": 0.0, "end": 1.0, "at": 1.0}],
        out_tts,
        workspace_dir=tmp_path,
        vocal_mode="full",
        tts_mix=True,
    )
    assert ok_tts and out_tts.is_file()
    info_t = _probe_json(out_tts)
    v_dur_t = float(next(s for s in info_t["streams"] if s["codec_type"] == "video")["duration"])
    a_dur_t = float(next(s for s in info_t["streams"] if s["codec_type"] == "audio")["duration"])
    assert abs(v_dur_t - 2.0) < 0.15 and abs(a_dur_t - 2.0) < 0.15
    samples_t = _decode_mono_f32(out_tts, sr=44100)
    hook_audio = samples_t[int(0.1 * 44100):int(0.85 * 44100)]
    assert float(np.sqrt(np.mean(hook_audio ** 2))) > 0.05, "TTS voice must remain audible during muted Hook"


# =========================================================================
# P0 #2: Silent video preserves audio_clips via synthesized anullsrc bed
# =========================================================================

@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_p0_2_silent_video_mixes_audio_clips_into_output(tmp_path):
    silent_src = _make_silent_video(tmp_path / "silent.mp4", duration=2.0)
    music_url = _make_wav_dataurl(tmp_path / "bgm.wav", [(523.25, 1.5)])
    out = tmp_path / "out_with_music.mp4"

    ok = wf._apply_timeline_edits_file(
        silent_src,
        [{"start": 0.0, "end": 2.0, "at": 0.0}],
        out,
        audio_clips=[{"id": "mus_1", "src": music_url, "at": 0.4, "dur": 1.2, "volume": 1.0}],
        workspace_dir=tmp_path,
    )
    assert ok and out.is_file()
    info = _probe_json(out)
    a_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert len(a_streams) == 1, "Output must contain mixed audio stream even when source video was silent"
    assert abs(float(a_streams[0]["duration"]) - 2.0) < 0.18
    samples = _decode_mono_f32(out, sr=44100)
    mid = samples[int(0.6 * 44100):int(1.4 * 44100)]
    assert float(np.sqrt(np.mean(mid ** 2))) > 0.05
    assert abs(_dominant_freq_hz(mid, 44100) - 523.25) < 20.0


# =========================================================================
# P0 #3: keepPitch=False shifts pitch AND matches 2x video duration
# =========================================================================

@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
@pytest.mark.parametrize("src_sr", [44100, 48000])
def test_p0_3_keep_pitch_false_shifts_frequency_and_duration_at_2x(tmp_path, src_sr):
    src = _make_tone_video(tmp_path / f"tone_{src_sr}.mp4", duration=4.0, freq=440.0, sr=src_sr)
    out_chipmunk = tmp_path / f"out_nopitch_{src_sr}.mp4"
    out_keep = tmp_path / f"out_keeppitch_{src_sr}.mp4"

    assert wf._apply_timeline_edits_file(
        src, [{"start": 0.0, "end": 4.0, "at": 0.0, "speed": 2.0, "keepPitch": False}],
        out_chipmunk, workspace_dir=tmp_path,
    )
    assert wf._apply_timeline_edits_file(
        src, [{"start": 0.0, "end": 4.0, "at": 0.0, "speed": 2.0, "keepPitch": True}],
        out_keep, workspace_dir=tmp_path,
    )

    info_np = _probe_json(out_chipmunk)
    v_dur = float(next(s for s in info_np["streams"] if s["codec_type"] == "video")["duration"])
    a_dur = float(next(s for s in info_np["streams"] if s["codec_type"] == "audio")["duration"])
    assert abs(v_dur - 2.0) < 0.15 and abs(a_dur - 2.0) < 0.15

    np_samples = _decode_mono_f32(out_chipmunk, sr=44100)
    kp_samples = _decode_mono_f32(out_keep, sr=44100)
    np_hz = _dominant_freq_hz(np_samples[4410:-4410], 44100)
    kp_hz = _dominant_freq_hz(kp_samples[4410:-4410], 44100)
    assert abs(np_hz - 880.0) < 25.0, f"keepPitch=False at 2x must shift 440Hz -> ~880Hz, got {np_hz:.1f}Hz"
    assert abs(kp_hz - 440.0) < 25.0, f"keepPitch=True at 2x must keep ~440Hz, got {kp_hz:.1f}Hz"


# =========================================================================
# P0 #5: Local imported / non-OCR video exports smoothly under localized_blur
# =========================================================================

@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_p0_5_local_video_without_ocr_exports_cleanly_when_localized_blur_enabled(tmp_path, monkeypatch):
    for name, folder in (("WORKSPACE", "ws"), ("INPUT_DIR", "inp"), ("DOWNLOADS_DIR", "dl"), ("OUTPUT_DIR", "out"), ("THUMBNAILS_DIR", "th")):
        d = tmp_path / folder
        d.mkdir()
        monkeypatch.setattr(wf, name, d)
    monkeypatch.setattr(wf, "_assert_stem_not_in_active_pipeline", lambda *a: None)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *a, **kw: None)

    stem = "studio_local_vlog"
    raw = _make_tone_video(wf.INPUT_DIR / f"{stem}.mp4", duration=1.5)
    assert raw.is_file()

    # Apply timeline edit WITH crop + flipH + rotate on local video (no OCR artifacts!)
    apply_res = wf._execute_apply_edits({
        "stem": stem,
        "target_version": "raw",
        "clips": [{"start": 0.0, "end": 1.5, "at": 0.0, "flipH": True, "crop": {"x": 0.05, "y": 0.05, "w": 0.9, "h": 0.9}}],
    })
    assert apply_res["status"] == "ok"

    # Export with global canvas_settings having sub_cover_style="localized_blur" -> must NOT crash!
    exp_res = wf._execute_custom_export({
        "stem": stem,
        "resolution": "720p",
        "bitrate_kbps": 1200,
        "fps": "original",
        "format": "mp4",
        "export_srt": False,
        "timeline_applied": True,
        "timeline_source_version": "raw",
        "canvas_settings": {"aspect_ratio": "original", "sub_cover_style": "localized_blur", "auto_crop_black_bars": False},
    })
    assert exp_res["status"] == "ok"
    assert Path(exp_res["output_file"]).is_file()

    # Also test timeline_source_version="final" on local video with localized_blur -> still succeeds!
    exp_res_final = wf._execute_custom_export({
        "stem": stem,
        "resolution": "720p",
        "bitrate_kbps": 1200,
        "fps": "original",
        "format": "mp4",
        "export_srt": False,
        "timeline_applied": True,
        "timeline_source_version": "final",
        "canvas_settings": {"aspect_ratio": "original", "sub_cover_style": "localized_blur", "auto_crop_black_bars": False},
    })
    assert exp_res_final["status"] == "ok"


# =========================================================================
# P0 #6: Anti-Reup export finishes promptly on silent video & vocal_mode="mute"
# =========================================================================

@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
@pytest.mark.parametrize("bg_type", ["color", "image", "video_motion"])
def test_p0_6_anti_reup_does_not_hang_on_silent_video_or_mute(tmp_path, monkeypatch, bg_type):
    for name, folder in (("WORKSPACE", "ws"), ("INPUT_DIR", "inp"), ("DOWNLOADS_DIR", "dl"), ("OUTPUT_DIR", "out"), ("THUMBNAILS_DIR", "th")):
        d = tmp_path / folder
        d.mkdir(exist_ok=True)
        monkeypatch.setattr(wf, name, d)
    monkeypatch.setattr(wf, "_assert_stem_not_in_active_pipeline", lambda *a: None)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *a, **kw: None)

    bg_img = tmp_path / "bg.jpg"
    Image.new("RGB", (360, 640), (240, 180, 20)).save(bg_img, format="JPEG")
    bg_vid = _make_silent_video(tmp_path / "motion.mp4", duration=0.5, size="360x640", color="teal")
    monkeypatch.setattr(wf, "resolve_image_bg_path", lambda _: str(bg_img))
    monkeypatch.setattr(wf, "resolve_motion_bg_path", lambda _: str(bg_vid))

    stem = f"silent_reup_{bg_type}"
    _make_silent_video(wf.INPUT_DIR / f"{stem}.mp4", duration=1.0, size="180x320")

    t0 = time.monotonic()
    res = wf._execute_custom_export({
        "stem": stem,
        "resolution": "720p",
        "bitrate_kbps": 1000,
        "fps": "24",
        "format": "mp4",
        "export_srt": False,
        "use_anti_reup": True,
        "vocal_mode": "mute",
        "canvas_settings": {
            "aspect_ratio": "9:16",
            "bg_type": bg_type,
            "motion_bg_enabled": bg_type == "video_motion",
            "bg_color": "#f59e0b",
            "bg_image_file": "bg.jpg",
            "bg_motion_file": "motion.mp4",
            "auto_crop_black_bars": False,
            "protect_top_thumb": False,
            "video_scale": 1.0,
        },
    })
    elapsed = time.monotonic() - t0
    assert res["status"] == "ok"
    assert elapsed < 15.0, f"Anti-Reup export took too long ({elapsed:.1f}s) for {bg_type}"
    out_info = _probe_json(Path(res["output_file"]))
    v_dur = float(next(s for s in out_info["streams"] if s["codec_type"] == "video")["duration"])
    assert abs(v_dur - 1.0) < 0.25


# =========================================================================
# P0 #7: Anti-Reup video_scale=1.0 preserves full height of 9:16 in 16:9 / 1:1 / 4:5
# =========================================================================

@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
@pytest.mark.parametrize("aspect,tw,th", [("16:9", 640, 360), ("1:1", 360, 360), ("4:5", 360, 450)])
def test_p0_7_anti_reup_scale_1_0_does_not_crop_vertical_video(tmp_path, aspect, tw, th):
    # Create a 9:16 vertical video (180x320): top 32px bright GREEN, middle BLUE, bottom 32px bright RED
    img = Image.new("RGB", (180, 320), (20, 40, 220))
    for y in range(0, 36):
        for x in range(180):
            img.putpixel((x, y), (0, 240, 0))
    for y in range(284, 320):
        for x in range(180):
            img.putpixel((x, y), (240, 0, 0))
    frame_png = tmp_path / "vert.png"
    img.save(frame_png)
    vert_mp4 = tmp_path / "vert.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-loop", "1", "-t", "1", "-i", str(frame_png),
         "-r", "10", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(vert_mp4)],
        check=True, capture_output=True, timeout=20,
    )

    extra_inputs, fc = wf._build_anti_reup_video_filter(
        vert_mp4,
        {"bg_type": "color", "bg_color": "#202020", "video_scale": 1.0, "auto_crop_black_bars": False, "protect_top_thumb": False},
        tw, th,
    )
    assert "force_original_aspect_ratio=decrease" in fc
    assert ":shortest=1" in fc
    out_mp4 = tmp_path / f"out_{aspect.replace(':', 'x')}.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(vert_mp4)] + extra_inputs +
        ["-filter_complex", fc, "-map", "[outv]", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(out_mp4)],
        check=True, capture_output=True, timeout=20,
    )
    out_img = _extract_frame_rgb(out_mp4, 0.3)
    assert out_img.size == (tw, th)
    # Center column must still show GREEN near the very top and RED near the very bottom!
    top_rgb = out_img.getpixel((tw // 2, 6))
    bot_rgb = out_img.getpixel((tw // 2, th - 7))
    assert top_rgb[1] > 180 and top_rgb[0] < 60, f"Top band cropped in {aspect}! got {top_rgb}"
    assert bot_rgb[0] > 180 and bot_rgb[1] < 60, f"Bottom band cropped in {aspect}! got {bot_rgb}"


# =========================================================================
# P0 #8: mirror=True & auto_crop_black_bars=True preserve upright Title & Logo
# =========================================================================

@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_p0_8_mirror_and_auto_crop_preserve_title_frame_and_upright_logo(tmp_path, monkeypatch):
    for name, folder in (("WORKSPACE", "ws"), ("INPUT_DIR", "inp"), ("DOWNLOADS_DIR", "dl"), ("OUTPUT_DIR", "out"), ("THUMBNAILS_DIR", "th")):
        d = tmp_path / folder
        d.mkdir()
        monkeypatch.setattr(wf, name, d)
    monkeypatch.setattr(wf, "_assert_stem_not_in_active_pipeline", lambda *a: None)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *a, **kw: None)

    # Letterboxed 360x640 video: black bars y=[0..120) and [520..640);
    # Active center y=[120..520): LEFT half RED (230,20,20), RIGHT half BLUE (20,20,230)
    src_img = Image.new("RGB", (360, 640), (0, 0, 0))
    arr = np.array(src_img)
    arr[120:520, 0:180] = (230, 20, 20)
    arr[120:520, 180:360] = (20, 20, 230)
    src_png = tmp_path / "letterbox_lr.png"
    Image.fromarray(arr).save(src_png)

    stem = "mirror_title_vid"
    raw_mp4 = wf.INPUT_DIR / f"{stem}.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-loop", "1", "-t", "1.5", "-i", str(src_png),
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5:sample_rate=44100",
            "-r", "15", "-ac", "2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(raw_mp4),
        ],
        check=True, capture_output=True, timeout=30,
    )

    # Solid GREEN 40x40 logo placed on the RIGHT side (x=0.85, y=0.50)
    logo_buf = tmp_path / "logo.png"
    Image.new("RGBA", (40, 40), (0, 240, 0, 255)).save(logo_buf)
    logo_url = "data:image/png;base64," + base64.b64encode(logo_buf.read_bytes()).decode("ascii")

    # White Title Frame placed in the TOP letterbox bar (y=0.08, heightPct=0.10)
    title_clip = {
        "id": "txt_title_top",
        "kind": "title",
        "text": "TOP TITLE",
        "at": 0.0,
        "dur": 1.5,
        "pos": {"x": 0.5, "y": 0.08},
        "boxWidthPct": 0.9,
        "style": {"fontSize": 64, "color": "#000000", "outlineWidth": 0, "bold": True},
        "titleFrame": {"background": "#FFFFFF", "heightPct": 0.10, "hideSubtitles": False},
    }

    apply_res = wf._execute_apply_edits({
        "stem": stem,
        "target_version": "raw",
        "clips": [{"start": 0.0, "end": 1.5, "at": 0.0}],
        "text_clips": [title_clip],
        "overlay_clips": [{"id": "ovl_logo", "src": logo_url, "at": 0.0, "dur": 1.5, "pos": {"x": 0.85, "y": 0.50}, "scale": 1.0, "opacity": 1.0}],
    })
    assert apply_res["status"] == "ok"
    job_dir = wf.WORKSPACE / stem
    assert (job_dir / "studio_pre_overlay.mp4").is_file()

    # Export with mirror=True AND auto_crop_black_bars=True!
    exp = wf._execute_custom_export({
        "stem": stem,
        "resolution": "720p",
        "bitrate_kbps": 1500,
        "fps": "15",
        "format": "mp4",
        "export_srt": False,
        "timeline_applied": True,
        "timeline_source_version": "raw",
        "canvas_settings": {
            "aspect_ratio": "9:16",
            "mirror": True,
            "auto_crop_black_bars": True,
            "sub_cover_style": "solid_box",
        },
    })
    assert exp["status"] == "ok"
    out_img = _extract_frame_rgb(Path(exp["output_file"]), 0.5)
    w, h = out_img.size
    assert (w, h) == (720, 1280)

    # 1. Title Frame at top (y=0.08 -> ~y=102) MUST be bright WHITE (not cropped off!)
    # Sample inside left margin of white title box (x=0.10*w, y=0.08*h) away from black letters
    title_px = out_img.getpixel((int(w * 0.10), int(h * 0.08)))
    assert all(c > 210 for c in title_px), f"Title Frame was cropped or missing! pixel={title_px}"

    # 2. Logo overlay at (x=0.85, y=0.50) MUST stay on the RIGHT (bright GREEN, NOT mirrored to left!)
    logo_px = out_img.getpixel((int(w * 0.85), int(h * 0.50)))
    assert logo_px[1] > 180 and logo_px[0] < 70, f"Logo was mirrored away from right side! pixel={logo_px}"

    # 3. Underlying video footage MUST be mirrored: RED (originally left) is now on RIGHT (x=0.65), BLUE on LEFT (x=0.25)!
    left_vid_px = out_img.getpixel((int(w * 0.25), int(h * 0.50)))
    right_vid_px = out_img.getpixel((int(w * 0.65), int(h * 0.50)))
    assert left_vid_px[2] > 170 and left_vid_px[0] < 70, f"Expected mirrored BLUE on left, got {left_vid_px}"
    assert right_vid_px[0] > 170 and right_vid_px[2] < 70, f"Expected mirrored RED on right, got {right_vid_px}"

    # 4. Also verify pass-through re-apply on 'final' preserves pre_overlay_video!
    reapply = wf._execute_apply_edits({
        "stem": stem,
        "target_version": "final",
        "clips": [{"start": 0.0, "end": 1.5, "at": 0.0}],
    })
    assert reapply["status"] == "ok"
    manifest = json.loads((job_dir / "studio_timeline_render.json").read_text(encoding="utf-8"))
    assert manifest.get("pre_overlay_video") == "studio_pre_overlay.mp4"
    assert len(manifest.get("mapped_text_clips") or []) == 1


# =========================================================================
# P1 #12: Studio BS-RoFormer worker forces separation_mode="roformer"
# =========================================================================

def test_p1_12_studio_vocal_worker_forces_roformer_over_bypass(tmp_path):
    ws = tmp_path / "workspace"
    job = ws / "vid_bypass"
    job.mkdir(parents=True)
    _make_wav_dataurl(job / "original.wav", [(440.0, 0.5)])
    tasks = {"vid_bypass": {"status": "queued", "progress": 0, "message": ""}}
    seen_kwargs = {}

    @contextmanager
    def noop_gpu(_tag):
        yield

    def fake_sep(orig_wav_str, out_dir_str, **kw):
        seen_kwargs.update(kw)
        bs = Path(out_dir_str) / "bs_roformer"
        bs.mkdir(parents=True, exist_ok=True)
        v = bs / "original_(Vocals)_roformer.wav"
        i = bs / "original_(Instrumental)_roformer.wav"
        _make_wav_dataurl(v, [(440.0, 0.5)])
        _make_wav_dataurl(i, [(220.0, 0.5)])
        return str(v), str(i)

    import v1_gpu_gatekeeper
    import video_utils
    with patch.object(wf, "WORKSPACE", ws), \
         patch.object(wf, "_vocal_separation_tasks", tasks), \
         patch.object(v1_gpu_gatekeeper, "gpu_gatekeeper", side_effect=noop_gpu), \
         patch.object(video_utils, "separate_vocals_demucs", side_effect=fake_sep):
        wf._run_vocal_separation_worker("vid_bypass")

    assert seen_kwargs.get("separation_mode") == "roformer"
    assert tasks["vid_bypass"]["status"] == "completed"
    assert tasks["vid_bypass"]["has_separated"] is True


# =========================================================================
# Enhancement #20: FFmpeg Audio Filter Suite (Denoise, Highpass, Voice, LUFS)
# =========================================================================

def test_enhancement_20_audio_filter_chain_helpers():
    assert _normalize_audio_filters(None) is None
    assert _normalize_audio_filters({"denoise": "off", "highpass": False, "voice_enhance": False, "loudnorm": False}) is None
    chain = _build_audio_filter_chain({"denoise": "strong", "highpass": True, "voice_enhance": True, "loudnorm": True}, sample_rate=44100)
    assert chain == [
        "highpass=f=80",
        "afftdn=nr=22:nf=-20",
        "equalizer=f=3000:t=q:w=1.2:g=3.5",
        "acompressor=threshold=-20dB:ratio=3:attack=5:release=60",
        "loudnorm=I=-16:TP=-1.5:LRA=11",
        "aresample=44100",
    ]


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_enhancement_20_real_ffmpeg_audio_filter_suite_timeline_render(tmp_path):
    # Quiet 440Hz tone (-30dB approx) -> loudnorm should lift it towards -16 LUFS and keep 44100Hz & 2.0s!
    src = tmp_path / "quiet.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=160x120:r=25:d=2.0",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0:sample_rate=44100",
            "-af", "volume=0.04", "-ac", "2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-shortest", str(src),
        ],
        check=True, capture_output=True, timeout=30,
    )
    out = tmp_path / "enhanced.mp4"
    ok = wf._apply_timeline_edits_file(
        src,
        [{"start": 0.0, "end": 2.0, "at": 0.0}],
        out,
        workspace_dir=tmp_path,
        audio_filters={"denoise": "medium", "highpass": True, "voice_enhance": True, "loudnorm": True},
    )
    assert ok and out.is_file()
    info = _probe_json(out)
    a_stream = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert int(a_stream["sample_rate"]) == 44100, f"Expected 44100Hz after loudnorm, got {a_stream['sample_rate']}"
    assert abs(float(a_stream["duration"]) - 2.0) < 0.2

    rms_before = float(np.sqrt(np.mean(_decode_mono_f32(src) ** 2)))
    rms_after = float(np.sqrt(np.mean(_decode_mono_f32(out) ** 2)))
    assert rms_after > rms_before * 2.0, f"Loudnorm + voice enhance should boost quiet audio: before={rms_before:.4f}, after={rms_after:.4f}"


# =========================================================================
# Enhancement #21: Auto-Cut Silence custom noise_db / min_silence_sec & preview
# =========================================================================

@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_enhancement_21_detect_silences_custom_params_preview_and_silent_video(tmp_path, monkeypatch):
    for name, folder in (("WORKSPACE", "ws"), ("INPUT_DIR", "inp"), ("DOWNLOADS_DIR", "dl"), ("OUTPUT_DIR", "out")):
        d = tmp_path / folder
        d.mkdir()
        monkeypatch.setattr(wf, name, d)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *a, **kw: None)

    # Video with 1.5s tone -> 2.0s silence -> 1.5s tone (total 5.0s)
    wav_path = tmp_path / "speech_gap.wav"
    _make_wav_dataurl(wav_path, [(440.0, 1.5), (0.0, 2.0), (440.0, 1.5)])
    vid_path = wf.INPUT_DIR / "gap_vid.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=160x120:r=15:d=5.0",
            "-i", str(wav_path),
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(vid_path),
        ],
        check=True, capture_output=True, timeout=30,
    )

    res = asyncio.run(wf.api_timeline_detect_silences({
        "stem": "gap_vid", "version": "raw",
        "noise_db": -30.0, "min_silence_sec": 0.8, "preview": True,
    }))
    assert res["status"] == "ok"
    assert res["preview"] is True
    assert res["noise_db"] == -30.0
    assert res["min_silence_sec"] == 0.8
    assert res["silence_count"] == 1
    assert res["active_clip_count"] == 2
    assert 1.5 <= res["removed_seconds"] <= 2.2

    # Silent-only (no audio stream) video must return has_audio=False cleanly
    _make_silent_video(wf.INPUT_DIR / "no_audio.mp4", duration=2.0)
    res_no_aud = asyncio.run(wf.api_timeline_detect_silences({"stem": "no_audio", "version": "raw", "preview": True}))
    assert res_no_aud["has_audio"] is False
    assert res_no_aud["silence_count"] == 0

    # Non-finite / invalid params -> HTTP 400
    with pytest.raises(wf.HTTPException) as exc:
        asyncio.run(wf.api_timeline_detect_silences({"stem": "gap_vid", "version": "raw", "noise_db": float("nan")}))
    assert exc.value.status_code == 400


# =========================================================================
# Enhancement #22: Music/SFX srcStart offset trimming in FFmpeg
# =========================================================================

@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_enhancement_22_music_src_start_offset_plays_second_half_in_ffmpeg(tmp_path):
    silent_src = _make_silent_video(tmp_path / "silent_1s.mp4", duration=1.0)
    # 2s WAV: [0..1s] = 440Hz, [1..2s] = 880Hz
    music_url = _make_wav_dataurl(tmp_path / "two_tones.wav", [(440.0, 1.0), (880.0, 1.0)])
    out = tmp_path / "out_trimmed_music.mp4"

    ok = wf._apply_timeline_edits_file(
        silent_src,
        [{"start": 0.0, "end": 1.0, "at": 0.0}],
        out,
        audio_clips=[{"id": "mus_trim", "src": music_url, "at": 0.0, "dur": 1.0, "srcStart": 1.0, "volume": 1.0}],
        workspace_dir=tmp_path,
    )
    assert ok and out.is_file()
    samples = _decode_mono_f32(out, sr=44100)
    mid = samples[4410:-4410]
    hz = _dominant_freq_hz(mid, 44100)
    assert abs(hz - 880.0) < 25.0, f"Expected ~880Hz from srcStart=1.0, got {hz:.1f}Hz"


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_enhancement_20_direct_custom_export_applies_audio_filters(tmp_path, monkeypatch):
    for name, folder in (("WORKSPACE", "ws"), ("INPUT_DIR", "inp"), ("DOWNLOADS_DIR", "dl"), ("OUTPUT_DIR", "out"), ("THUMBNAILS_DIR", "th")):
        d = tmp_path / folder
        d.mkdir()
        monkeypatch.setattr(wf, name, d)
    monkeypatch.setattr(wf, "_assert_stem_not_in_active_pipeline", lambda *a: None)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *a, **kw: None)

    sr = 44100
    t = np.arange(int(sr * 1.5), dtype=np.float32) / sr
    # Heavy 45Hz wind rumble + soft 1000Hz tone
    sig = 0.45 * np.sin(2.0 * np.pi * 45.0 * t) + 0.15 * np.sin(2.0 * np.pi * 1000.0 * t)
    pcm = (np.clip(sig, -1.0, 1.0) * 32767.0).astype("<i2")
    wav_p = tmp_path / "rumble.wav"
    with wave.open(str(wav_p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())

    stem = "direct_af_vid"
    raw_mp4 = wf.INPUT_DIR / f"{stem}.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=navy:s=180x320:r=15:d=1.5",
            "-i", str(wav_p),
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(raw_mp4),
        ],
        check=True, capture_output=True, timeout=30,
    )

    exp_dry = wf._execute_custom_export({
        "stem": stem,
        "resolution": "720p",
        "bitrate_kbps": 1000,
        "fps": "15",
        "format": "mp4",
        "export_srt": False,
        "timeline_applied": False,
        "canvas_settings": {"aspect_ratio": "9:16", "auto_crop_black_bars": False},
    })
    assert exp_dry["status"] == "ok"
    dry_samples = _decode_mono_f32(Path(exp_dry["output_file"]), sr=sr)[4410:-4410]
    dry_spec = np.abs(np.fft.rfft(dry_samples))
    dry_freqs = np.fft.rfftfreq(len(dry_samples), d=1.0 / sr)
    dry_ratio = float(dry_spec[(dry_freqs >= 980) & (dry_freqs <= 1020)].max()) / max(
        1e-6, float(dry_spec[(dry_freqs >= 35) & (dry_freqs <= 55)].max())
    )

    exp = wf._execute_custom_export({
        "stem": stem,
        "resolution": "720p",
        "bitrate_kbps": 1000,
        "fps": "15",
        "format": "mp4",
        "export_srt": False,
        "timeline_applied": False,
        "audio_filters": {
            "denoise": "light",
            "highpass": True,
            "voice_enhance": True,
            "loudnorm": True,
        },
        "canvas_settings": {"aspect_ratio": "9:16", "auto_crop_black_bars": False},
    })
    assert exp["status"] == "ok"
    out_p = Path(exp["output_file"])
    durs = wf.probe_stream_durations(str(out_p))
    assert abs(durs["video"] - 1.5) < 0.25
    assert durs.get("audio") is not None and abs(durs["audio"] - durs["video"]) < 0.25

    # Verify highpass+voice_enhance substantially increased 1kHz-to-45Hz ratio vs unfiltered export
    samples = _decode_mono_f32(out_p, sr=sr)[4410:-4410]
    spec = np.abs(np.fft.rfft(samples))
    freqs = np.fft.rfftfreq(len(samples), d=1.0 / sr)
    p45 = float(spec[(freqs >= 35) & (freqs <= 55)].max())
    p1k = float(spec[(freqs >= 980) & (freqs <= 1020)].max())
    filt_ratio = p1k / max(1e-6, p45)
    assert filt_ratio > dry_ratio * 2.5, f"Expected 45Hz rumble attenuated vs dry: dry_ratio={dry_ratio:.2f}, filt_ratio={filt_ratio:.2f}"


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_p0_5_sub_pos_y_pct_default_and_silent_timeline_roundtrip(tmp_path, monkeypatch):
    for name, folder in (("WORKSPACE", "ws"), ("INPUT_DIR", "inp"), ("DOWNLOADS_DIR", "dl"), ("OUTPUT_DIR", "out"), ("THUMBNAILS_DIR", "th")):
        d = tmp_path / folder
        d.mkdir()
        monkeypatch.setattr(wf, name, d)
    monkeypatch.setattr(wf, "_assert_stem_not_in_active_pipeline", lambda *a: None)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *a, **kw: None)

    # 1. Check sub_pos_y_pct default consistency (0.82 -> int(round(1920 * 0.82)) = 1574)
    sub_dir = wf.WORKSPACE / "sub_default_check"
    sub_dir.mkdir()
    (sub_dir / "final.ass").write_text(
        "[Script Info]\nPlayResX: 1080\nPlayResY: 1920\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: TextStyle,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,2,0,5,10,10,10,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 1,0:00:00.00,0:00:01.00,TextStyle,,0,0,0,,Old\n",
        encoding="utf-8",
    )
    ass_path = wf.build_custom_ass_file(
        sub_dir,
        {
            "sub_cover_style": "solid_box",
            "_studio_translated_srt_snapshot": "1\n00:00:00,000 --> 00:00:01,000\nXin chao\n",
        },
        1080,
        1920,
    )
    assert ass_path is not None and ass_path.is_file()
    ass_text = ass_path.read_text(encoding="utf-8")
    assert r"\pos(540,1574)" in ass_text, f"Expected default sub_pos_y_pct=0.82 (y=1574), got:\n{ass_text}"

    # 2. Silent video timeline cut (no music) -> reload video-data -> custom export roundtrip
    stem = "silent_tl_roundtrip"
    _make_silent_video(wf.INPUT_DIR / f"{stem}.mp4", duration=2.0, size="180x320")
    apply_res = wf._execute_apply_edits({
        "stem": stem,
        "target_version": "raw",
        "clips": [{"start": 0.5, "end": 1.5, "at": 0.0}],
    })
    assert apply_res["status"] == "ok"

    vdata = wf._get_workflow_video_data_sync(stem)
    assert vdata["has_timeline_render"] is True
    assert vdata["final_video_url"], "Silent timeline-rendered final video must be discovered on reload"

    exp = wf._execute_custom_export({
        "stem": stem,
        "resolution": "720p",
        "bitrate_kbps": 1000,
        "fps": "15",
        "format": "mp4",
        "export_srt": False,
        "timeline_applied": True,
        "timeline_source_version": "raw",
        "canvas_settings": {"aspect_ratio": "9:16", "auto_crop_black_bars": False},
    })
    assert exp["status"] == "ok"
    durs = wf.probe_stream_durations(exp["output_file"])
    assert abs(durs["video"] - 1.0) < 0.25


# =========================================================================
# Review round deep regressions: alphamerge hang, silent+TTS, 8kHz/192kHz
# keepPitch=False, 5-way matrix + final audio reapply, negative silence_start
# =========================================================================

@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
@pytest.mark.parametrize("bg_type", ["color", "image", "video_motion", "blur"])
def test_p0_6_anti_reup_protect_top_thumb_alphamerge_does_not_hang_on_silent_video(tmp_path, monkeypatch, bg_type):
    for name, folder in (("WORKSPACE", "ws"), ("INPUT_DIR", "inp"), ("DOWNLOADS_DIR", "dl"), ("OUTPUT_DIR", "out"), ("THUMBNAILS_DIR", "th")):
        d = tmp_path / folder
        d.mkdir(exist_ok=True)
        monkeypatch.setattr(wf, name, d)
    monkeypatch.setattr(wf, "_assert_stem_not_in_active_pipeline", lambda *a: None)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *a, **kw: None)

    bg_img = tmp_path / "bg.jpg"
    Image.new("RGB", (360, 640), (240, 180, 20)).save(bg_img, format="JPEG")
    bg_vid = _make_silent_video(tmp_path / "motion.mp4", duration=0.5, size="360x640", color="teal")
    mask_png = tmp_path / "top_mask.png"
    Image.new("L", (720, 1280), 255).save(mask_png)
    monkeypatch.setattr(wf, "resolve_image_bg_path", lambda _: str(bg_img))
    monkeypatch.setattr(wf, "resolve_motion_bg_path", lambda _: str(bg_vid))
    monkeypatch.setattr(
        wf,
        "generate_smart_thumb_mask",
        lambda *_a, **_kw: {"mask_path": str(mask_png).replace("\\", "/"), "thumb_found": True},
    )

    stem = f"silent_mask_{bg_type}"
    _make_silent_video(wf.INPUT_DIR / f"{stem}.mp4", duration=1.0, size="180x320")

    t0 = time.monotonic()
    res = wf._execute_custom_export({
        "stem": stem,
        "resolution": "720p",
        "bitrate_kbps": 1000,
        "fps": "24",
        "format": "mp4",
        "export_srt": False,
        "use_anti_reup": True,
        "vocal_mode": "mute",
        "canvas_settings": {
            "aspect_ratio": "9:16",
            "bg_type": bg_type,
            "motion_bg_enabled": bg_type == "video_motion",
            "bg_color": "#f59e0b",
            "bg_image_file": "bg.jpg",
            "bg_motion_file": "motion.mp4",
            "auto_crop_black_bars": False,
            "protect_top_thumb": True,
            "video_scale": 1.0,
        },
    })
    elapsed = time.monotonic() - t0
    assert res["status"] == "ok"
    assert elapsed < 15.0, f"Anti-Reup alphamerge hung/slow ({elapsed:.1f}s) for {bg_type}"
    durs = wf.probe_stream_durations(res["output_file"])
    assert abs(durs["video"] - 1.0) < 0.25


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_p0_2_direct_export_silent_video_with_tts_mix_and_short_tts_timeline_padding(tmp_path, monkeypatch):
    for name, folder in (("WORKSPACE", "ws"), ("INPUT_DIR", "inp"), ("DOWNLOADS_DIR", "dl"), ("OUTPUT_DIR", "out"), ("THUMBNAILS_DIR", "th")):
        d = tmp_path / folder
        d.mkdir()
        monkeypatch.setattr(wf, name, d)
    monkeypatch.setattr(wf, "_assert_stem_not_in_active_pipeline", lambda *a: None)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *a, **kw: None)

    # 1. Direct export (timeline_applied=False) on silent video with tts_mix=True (shorter TTS padded cleanly)
    stem = "silent_tts_direct"
    raw = _make_silent_video(wf.INPUT_DIR / f"{stem}.mp4", duration=2.5, size="180x320")
    job_dir = wf.WORKSPACE / stem
    job_dir.mkdir(parents=True)
    _make_wav_dataurl(job_dir / "manual_tts_track.wav", [(600.0, 1.0)], sr=24000)

    exp = wf._execute_custom_export({
        "stem": stem,
        "resolution": "720p",
        "bitrate_kbps": 1000,
        "fps": "15",
        "format": "mp4",
        "export_srt": False,
        "timeline_applied": False,
        "tts_mix": True,
        "vocal_mode": "full",
        "canvas_settings": {"aspect_ratio": "9:16", "auto_crop_black_bars": False},
    })
    assert exp["status"] == "ok"
    durs = wf.probe_stream_durations(exp["output_file"])
    assert durs.get("audio") is not None
    assert abs(durs["video"] - 2.5) < 0.25 and abs(durs["audio"] - 2.5) < 0.25

    # 2. Timeline render on 4s silent video with 1.0s TTS across clips [0..1.0] + [2.5..4.0] -> exact 2.5s!
    raw4 = _make_silent_video(tmp_path / "silent4.mp4", duration=4.0, size="160x120")
    out_tl = tmp_path / "out_short_tts.mp4"
    ok = wf._apply_timeline_edits_file(
        raw4,
        [{"start": 0.0, "end": 1.0, "at": 0.0}, {"start": 2.5, "end": 4.0, "at": 1.0}],
        out_tl,
        workspace_dir=job_dir,
        tts_mix=True,
    )
    assert ok and out_tl.is_file()
    tl_durs = wf.probe_stream_durations(str(out_tl))
    assert abs(tl_durs["video"] - 2.5) < 0.2, f"Video truncated by short TTS: {tl_durs}"
    assert abs(tl_durs["audio"] - 2.5) < 0.2, f"Audio duration mismatch: {tl_durs}"
    assert raw.is_file()


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_p0_3_keep_pitch_false_extreme_speeds_8khz_and_192khz(tmp_path):
    # 1. 8kHz mono source at 0.25x speed -> exact 8.0s duration and ~110Hz pitch (not clamped at 4000Hz!)
    src8k = tmp_path / "src8k.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=navy:s=160x120:r=25:d=2.0",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0:sample_rate=8000",
            "-ac", "1", "-ar", "8000",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(src8k),
        ],
        check=True, capture_output=True, timeout=30,
    )
    out8k = tmp_path / "out8k.mp4"
    assert wf._apply_timeline_edits_file(
        src8k,
        [{"start": 0.0, "end": 2.0, "at": 0.0, "speed": 0.25, "keepPitch": False}],
        out8k,
        workspace_dir=tmp_path,
    )
    d8k = wf.probe_stream_durations(str(out8k))
    assert abs(d8k["video"] - 8.0) < 0.25, f"8kHz 0.25x video duration wrong: {d8k}"
    assert abs(d8k["audio"] - 8.0) < 0.25, f"8kHz 0.25x audio duration wrong: {d8k}"
    hz8k = _dominant_freq_hz(_decode_mono_f32(out8k, sr=44100)[8820:-8820], 44100)
    assert abs(hz8k - 110.0) < 15.0, f"Expected ~110Hz at 0.25x, got {hz8k:.1f}Hz"

    # 2. 192kHz PCM source at 4.0x speed + loudnorm -> encodes cleanly within AAC sample rate bounds
    src192k = tmp_path / "src192k.mkv"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=navy:s=160x120:r=25:d=2.0",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0:sample_rate=192000",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "pcm_s16le", "-shortest", str(src192k),
        ],
        check=True, capture_output=True, timeout=30,
    )
    out192k = tmp_path / "out192k.mp4"
    assert wf._apply_timeline_edits_file(
        src192k,
        [{"start": 0.0, "end": 2.0, "at": 0.0, "speed": 4.0, "keepPitch": False}],
        out192k,
        workspace_dir=tmp_path,
        audio_filters={"loudnorm": True},
    )
    info192 = _probe_json(out192k)
    a192 = next(s for s in info192["streams"] if s["codec_type"] == "audio")
    assert int(a192["sample_rate"]) <= 96000
    assert abs(float(a192["duration"]) - 0.5) < 0.2


@pytest.mark.skipif(not HAS_FFMPEG, reason="FFmpeg required")
def test_p0_8_reapply_final_audio_change_and_5way_matrix_preserves_title_and_logo(tmp_path, monkeypatch):
    for name, folder in (("WORKSPACE", "ws"), ("INPUT_DIR", "inp"), ("DOWNLOADS_DIR", "dl"), ("OUTPUT_DIR", "out"), ("THUMBNAILS_DIR", "th")):
        d = tmp_path / folder
        d.mkdir()
        monkeypatch.setattr(wf, name, d)
    monkeypatch.setattr(wf, "_assert_stem_not_in_active_pipeline", lambda *a: None)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *a, **kw: None)

    src_img = Image.new("RGB", (360, 640), (0, 0, 0))
    arr = np.array(src_img)
    arr[120:520, 0:180] = (230, 20, 20)
    arr[120:520, 180:360] = (20, 20, 230)
    src_png = tmp_path / "matrix_src.png"
    Image.fromarray(arr).save(src_png)

    stem = "matrix_reapply_vid"
    raw_mp4 = wf.INPUT_DIR / f"{stem}.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-loop", "1", "-t", "1.5", "-i", str(src_png),
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5:sample_rate=44100",
            "-r", "15", "-ac", "2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(raw_mp4),
        ],
        check=True, capture_output=True, timeout=30,
    )

    motion_bg = _make_silent_video(tmp_path / "motion_bg.mp4", duration=0.5, size="360x640", color="yellow")
    monkeypatch.setattr(wf, "resolve_motion_bg_path", lambda _: str(motion_bg))

    logo_p = tmp_path / "logo.png"
    Image.new("RGBA", (30, 30), (0, 240, 0, 255)).save(logo_p)
    logo_url = "data:image/png;base64," + base64.b64encode(logo_p.read_bytes()).decode("ascii")
    title_clip = {
        "id": "txt_title_matrix",
        "kind": "title",
        "text": "MATRIX",
        "at": 0.0,
        "dur": 1.5,
        "pos": {"x": 0.5, "y": 0.08},
        "boxWidthPct": 0.9,
        "style": {"fontSize": 64, "color": "#000000", "outlineWidth": 0, "bold": True},
        "titleFrame": {"background": "#FFFFFF", "heightPct": 0.10, "hideSubtitles": False},
    }

    wf._execute_apply_edits({
        "stem": stem,
        "target_version": "raw",
        "clips": [{"start": 0.0, "end": 1.5, "at": 0.0}],
        "text_clips": [title_clip],
        "overlay_clips": [{"id": "ov1", "src": logo_url, "at": 0.0, "dur": 1.5, "pos": {"x": 0.85, "y": 0.50}, "scale": 1.0, "opacity": 1.0}],
    })

    # Re-apply 1-clip final with vocal_mode="mute" (exact Export Modal flow!) -> must preserve pre_overlay_video!
    wf._execute_apply_edits({
        "stem": stem,
        "target_version": "final",
        "clips": [{"start": 0.0, "end": 1.5, "at": 0.0}],
        "vocal_mode": "mute",
    })
    job_dir = wf.WORKSPACE / stem
    manifest = json.loads((job_dir / "studio_timeline_render.json").read_text(encoding="utf-8"))
    assert manifest.get("pre_overlay_video") == "studio_pre_overlay.mp4"
    assert manifest.get("pre_overlay_size") == [360, 640]
    assert len(manifest.get("mapped_text_clips") or []) == 1
    assert len(manifest.get("mapped_overlay_clips") or []) == 1

    # Full 5-way matrix export: video_motion + mirror + auto_crop + deferred title & logo + mute (-an)
    t0 = time.monotonic()
    exp = wf._execute_custom_export({
        "stem": stem,
        "resolution": "720p",
        "bitrate_kbps": 1200,
        "fps": "15",
        "format": "mp4",
        "export_srt": False,
        "use_anti_reup": True,
        "timeline_applied": True,
        "timeline_source_version": "final",
        "vocal_mode": "mute",
        "canvas_settings": {
            "aspect_ratio": "9:16",
            "bg_type": "video_motion",
            "motion_bg_enabled": True,
            "mirror": True,
            "auto_crop_black_bars": True,
            "protect_top_thumb": False,
            "video_scale": 0.85,
        },
    })
    assert exp["status"] == "ok"
    assert time.monotonic() - t0 < 15.0
    out_img = _extract_frame_rgb(Path(exp["output_file"]), 0.5)
    w, h = out_img.size
    assert (w, h) == (720, 1280)
    # White title frame intact at top (not cropped or mirrored away)
    assert all(c > 210 for c in out_img.getpixel((int(w * 0.10), int(h * 0.08))))
    # Green logo upright on right side AND proportionally scaled (30px * 2 = 60px -> green at +20px from center too!)
    cx, cy = int(w * 0.85), int(h * 0.50)
    for dx in (0, 20):
        px = out_img.getpixel((cx + dx, cy))
        assert px[1] > 180 and px[0] < 70, f"Proportional logo missing at dx={dx}: {px}"


def test_enhancement_21_detect_silences_handles_negative_aac_priming_timestamps(tmp_path, monkeypatch):
    src = tmp_path / "dummy.mp4"
    src.write_bytes(b"0" * 100)
    monkeypatch.setattr(wf, "_resolve_timeline_source_video", lambda *_a: src)

    def fake_run(cmd, **_kw):
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({"streams": [{"codec_type": "audio"}], "format": {"duration": "5.0"}}),
                stderr="",
            )
        return subprocess.CompletedProcess(
            cmd, 0, stdout="",
            stderr=(
                "[silencedetect @ 0x1] silence_start: -0.000123\n"
                "[silencedetect @ 0x1] silence_end: 0.900 | silence_duration: 0.900123\n"
                "[silencedetect @ 0x1] silence_start: 2.500\n"
                "[silencedetect @ 0x1] silence_end: 4.000 | silence_duration: 1.500\n"
            ),
        )

    monkeypatch.setattr(wf.subprocess, "run", fake_run)
    res = asyncio.run(wf.api_timeline_detect_silences({
        "stem": "aac_priming", "version": "raw", "min_silence_sec": 0.65, "preview": True,
    }))
    assert res["silence_count"] == 2, f"Expected 2 silences despite negative start, got {res}"
    assert res["active_clip_count"] == 2
    assert res["silences"][0]["start"] < 0.2 and res["silences"][0]["end"] > 0.7
    assert res["silences"][1]["start"] > 2.4 and res["silences"][1]["end"] < 4.0

