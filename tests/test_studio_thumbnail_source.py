"""Thumbnail capture source, frame, validation, and stale-selection regressions."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import cv2
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
import workflow_api as wf  # noqa: E402


@pytest.fixture
def thumbnail_workspace(tmp_path, monkeypatch):
    paths = {}
    for name in ("WORKSPACE", "INPUT_DIR", "DOWNLOADS_DIR", "OUTPUT_DIR", "THUMBNAILS_DIR"):
        directory = tmp_path / name.lower()
        directory.mkdir()
        paths[name] = directory
        monkeypatch.setattr(wf, name, directory)
    job = paths["WORKSPACE"] / "clip one"
    job.mkdir()
    monkeypatch.setattr(wf, "resolve_job_dir", lambda stem: paths["WORKSPACE"] / stem)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *args, **kwargs: None)
    monkeypatch.setattr(wf, "_delivered_output_dirs", lambda: [paths["OUTPUT_DIR"]])
    paths["job"] = job
    return paths


@pytest.fixture
def capture_client():
    app = FastAPI()
    app.include_router(wf.router)
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("timestamp", ["nan", "inf", "-inf", "invalid", None, [], {}, True])
def test_route_rejects_invalid_timestamp_before_capture(capture_client, monkeypatch, timestamp):
    capture = Mock()
    monkeypatch.setattr(wf, "_capture_thumbnail_sync", capture)
    response = capture_client.post("/api/workflow/thumbnail/capture", json={
        "stem": "clip one", "timestamp_s": timestamp, "video_version": "raw",
    })
    assert response.status_code == 400
    capture.assert_not_called()


@pytest.mark.parametrize("version", ["", "preview", "../raw", None, 0, []])
def test_route_rejects_invalid_explicit_version(capture_client, monkeypatch, version):
    capture = Mock()
    monkeypatch.setattr(wf, "_capture_thumbnail_sync", capture)
    response = capture_client.post("/api/workflow/thumbnail/capture", json={
        "stem": "clip one", "timestamp_s": 0, "video_version": version,
    })
    assert response.status_code == 400
    capture.assert_not_called()


def test_route_preserves_zero_and_legacy_defaults(capture_client, monkeypatch):
    capture = Mock(return_value={"status": "ok"})
    monkeypatch.setattr(wf, "_capture_thumbnail_sync", capture)
    assert capture_client.post("/api/workflow/thumbnail/capture", json={
        "stem": "clip one", "timestamp_s": 0, "video_version": "raw",
    }).status_code == 200
    capture.assert_called_once_with("clip one", 0.0, "raw")
    capture.reset_mock()
    assert capture_client.post("/api/workflow/thumbnail/capture", json={"stem": "clip one"}).status_code == 200
    capture.assert_called_once_with("clip one", 1.0, None)


@pytest.mark.parametrize("timestamp", [float("nan"), float("inf"), float("-inf")])
def test_sync_helper_rejects_nonfinite_values_before_resolving(monkeypatch, timestamp):
    resolver = Mock()
    monkeypatch.setattr(wf, "_find_video_for_stem", resolver)
    with pytest.raises(HTTPException) as error:
        wf._capture_thumbnail_sync("clip one", timestamp, "raw")
    assert error.value.status_code == 400
    resolver.assert_not_called()


def test_explicit_raw_follows_preview_source_order_without_final_fallback(thumbnail_workspace, monkeypatch):
    paths = thumbnail_workspace
    final = paths["job"] / "final_clip one.mp4"
    final.write_bytes(b"final" * 512)
    delivered = Mock(return_value=final)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", delivered)
    candidates = [paths["INPUT_DIR"] / "clip one.mp4", paths["DOWNLOADS_DIR"] / "clip one.mp4",
                  paths["job"] / "step1_extracted.mp4"]
    for candidate in candidates:
        candidate.write_bytes(b"raw")
    for candidate in candidates:
        assert wf._find_video_for_stem("clip one", "raw") == candidate
        candidate.unlink()
    assert wf._find_video_for_stem("clip one", "raw") is None
    delivered.assert_not_called()


def test_explicit_final_never_captures_raw_or_similarly_named_video(thumbnail_workspace):
    paths = thumbnail_workspace
    (paths["INPUT_DIR"] / "clip one.mp4").write_bytes(b"raw" * 512)
    (paths["OUTPUT_DIR"] / "Dubbed_clip_one_other.mp4").write_bytes(b"other" * 512)
    with pytest.raises(HTTPException) as error:
        wf._capture_thumbnail_sync("clip one", 0, "final")
    assert error.value.status_code == 404


def test_final_prefers_job_render_then_delivered_and_legacy_remains_delivered_first(thumbnail_workspace, monkeypatch):
    paths = thumbnail_workspace
    final = paths["job"] / "final_clip one.mp4"
    delivered = paths["OUTPUT_DIR"] / "Dubbed_clip one.mp4"
    for candidate in (final, delivered, paths["INPUT_DIR"] / "clip one.mp4"):
        candidate.write_bytes(b"media" * 512)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *args, **kwargs: delivered)
    monkeypatch.setattr(wf, "_valid_final_video", lambda path: True)
    assert wf._find_video_for_stem("clip one", "final") == final
    assert wf._find_video_for_stem("clip one") == delivered
    final.unlink()
    assert wf._find_video_for_stem("clip one", "final") == delivered


def test_failed_capture_cannot_reuse_previous_thumbnail(thumbnail_workspace, monkeypatch):
    paths = thumbnail_workspace
    (paths["INPUT_DIR"] / "clip one.mp4").write_bytes(b"source")
    thumbnail = paths["THUMBNAILS_DIR"] / "clip_one.jpg"
    prior = b"prior thumbnail" * 128
    thumbnail.write_bytes(prior)
    monkeypatch.setattr(wf, "_clamp_thumbnail_timestamp", lambda path, timestamp: timestamp)
    monkeypatch.setattr(wf.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, b"", b""))
    with pytest.raises(HTTPException) as error:
        wf._capture_thumbnail_sync("clip one", 0, "raw")
    assert error.value.status_code == 500
    assert thumbnail.read_bytes() == prior
    assert not list(paths["THUMBNAILS_DIR"].glob(".capture_*"))


@pytest.mark.parametrize("stream,container,expected", [
    ({"duration": "2", "avg_frame_rate": "10/1"}, "5", 1.9),
    ({"duration": "N/A", "avg_frame_rate": "0/0"}, "2", 1.96),
    ({"duration": "nan", "avg_frame_rate": "N/A"}, "2", 1.96),
    ({"duration": "0.02", "avg_frame_rate": "25/1"}, "2", 0),
    ({"duration": "N/A"}, "N/A", 200),
])
def test_duration_clamp_handles_stream_metadata(monkeypatch, stream, container, expected):
    metadata = {"streams": [stream], "format": {"duration": container}}
    monkeypatch.setattr(wf.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(
        args, 0, json.dumps(metadata), ""))
    assert wf._clamp_thumbnail_timestamp(Path("unused.mp4"), 200) == pytest.approx(expected)
    assert wf._clamp_thumbnail_timestamp(Path("unused.mp4"), 0) == 0


@pytest.fixture(scope="module")
def colored_videos(tmp_path_factory):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg/ffprobe required for real thumbnail frame validation")
    root = tmp_path_factory.mktemp("thumbnail-colors")
    raw = root / "raw.mp4"
    final = root / "final.mp4"
    common = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    subprocess.run(common + [
        "-f", "lavfi", "-i", "color=c=red:s=320x240:r=10:d=0.5",
        "-f", "lavfi", "-i", "color=c=lime:s=320x240:r=10:d=1.5",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(raw),
    ], check=True, capture_output=True, timeout=20)
    subprocess.run(common + [
        "-f", "lavfi", "-i", "color=c=blue:s=320x240:r=10:d=2",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(final),
    ], check=True, capture_output=True, timeout=20)
    return raw, final


@pytest.mark.parametrize("version,timestamp,color", [
    ("raw", 0, "red"), ("raw", 1.0, "green"), ("final", 0, "blue"),
    (None, 0, "blue"), ("raw", 200, "green"), ("raw", -1, "red"),
])
def test_real_ffmpeg_captures_selected_source_and_frame(thumbnail_workspace, colored_videos, monkeypatch, version, timestamp, color):
    paths = thumbnail_workspace
    raw, final = colored_videos
    shutil.copyfile(raw, paths["INPUT_DIR"] / "clip one.mp4")
    final_copy = paths["job"] / "final_clip one.mp4"
    shutil.copyfile(final, final_copy)
    monkeypatch.setattr(wf, "_find_delivered_dubbed_video", lambda *args, **kwargs: final_copy)
    result = asyncio.run(wf.api_capture_thumbnail({
        "stem": "clip one", "timestamp_s": timestamp,
        **({"video_version": version} if version is not None else {}),
    }))
    assert result["status"] == "ok"
    image_path = paths["THUMBNAILS_DIR"] / "clip_one.jpg"
    image = cv2.imread(str(image_path))
    assert image is not None
    bgr = image.mean(axis=(0, 1))
    dominant = {"blue": 0, "green": 1, "red": 2}[color]
    assert bgr[dominant] > 150, bgr
    assert all(bgr[dominant] > bgr[i] + 100 for i in range(3) if i != dominant), bgr
    assert (paths["job"] / "thumbnail.jpg").read_bytes() == image_path.read_bytes()
    assert result["video_version"] == version
    if timestamp <= 0:
        assert result["timestamp_s"] == 0
    elif timestamp > 2:
        assert 1.8 <= result["timestamp_s"] < 2
    assert not list(paths["THUMBNAILS_DIR"].glob(".capture_*"))


def test_small_zero_frame_thumbnail_is_served_without_recapturing(thumbnail_workspace, colored_videos):
    paths = thumbnail_workspace
    paths["job"].rmdir()
    raw, _ = colored_videos
    source = paths["INPUT_DIR"] / "clip one.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw),
                    "-vf", "scale=32:32", "-c:v", "libx264", str(source)],
                   check=True, capture_output=True, timeout=20)
    wf._capture_thumbnail_sync("clip one", 0, "raw")
    thumbnail = paths["THUMBNAILS_DIR"] / "clip_one.jpg"
    before = thumbnail.read_bytes()
    assert 0 < len(before) < 500
    assert wf._ensure_thumbnail_file("clip one").read_bytes() == before
    image = cv2.imread(str(thumbnail))
    assert image[:, :, 2].mean() > image[:, :, 1].mean() + 100


@pytest.mark.skipif(not shutil.which("node"), reason="Node required for actual thumbnail JavaScript regression harness")
def test_actual_frontend_thumbnail_functions_guard_selection_and_zero():
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(process.argv[1], 'utf8');
const functions = html.slice(html.indexOf('    let _activeThumbnailAction = null;'), html.indexOf('    async function executePrependThumbnailToVideo() {'));
const guard = html.slice(html.indexOf('    function studioActionIsCurrent(action) {'), html.indexOf('    function waitForStudioActionPoll('));
assert.ok(functions.length > 1000 && guard.includes('selectionSeq'));
const requests = [], toasts = [], blobCallbacks = [], images = [];
let uiUpdates = 0;
const canvasContext = {fillRect() {}, createLinearGradient() { return {addColorStop() {}}; }};
const context = vm.createContext({
  console, Number, Math, Promise,
  currentVideo: {stem:'clip one'}, currentVideoVersion:'raw', _selectVideoSeq:1,
  _videoSelectionPending:false, mainPlayer:{currentTime:0},
  thumbEditState:{framing_mode:'bg_only',text:''},
  document:{getElementById() {return {src:'', complete:true};}, createElement() {return {getContext() {return canvasContext;}, toBlob(callback) {blobCallbacks.push(callback);}};}},
  Image:class { constructor() {images.push(this);} },
  FormData:class { constructor() {this.values = new Map();} append(k,v) {this.values.set(k,v);} },
  hasLoadedStudioMedia() {return true;}, studioJsonHeaders() {return {};}, studioAuthHeaders() {return {};},
  formatTime(value) {return String(value);}, showToast(message) {toasts.push(message);},
  updateThumbnailTabUI() {uiUpdates++;}, renderMediaList() {uiUpdates++;},
  fetch(url, options) {return new Promise(resolve => requests.push({url, options, resolve}));},
});
vm.runInContext(guard + functions, context);
function select(stem='other') {context.currentVideo={stem}; context._selectVideoSeq++;}
function reply(request, ok=true) {request.resolve({ok, async json() {return {status:ok?'ok':'error', thumbnail_url:'/thumb/original.jpg',timestamp_s:0};}});}
function reset() {requests.length=0; blobCallbacks.length=0; images.length=0; toasts.length=0; uiUpdates=0; context.currentVideo={stem:'clip one'}; context._selectVideoSeq++; context.thumbEditState={framing_mode:'bg_only',text:''};}
(async () => {
  for (const version of ['raw','final']) {
    reset(); context.currentVideoVersion=version;
    const done=context.captureThumbnailFromVideo();
    const body=JSON.parse(requests[0].options.body);
    assert.equal(body.timestamp_s,0); assert.equal(body.video_version,version); assert.equal(body.stem,'clip one');
    reply(requests[0]); await done;
    assert.equal(context.currentVideo.thumbnail_url,'/thumb/original.jpg'); assert.equal(uiUpdates,2);
  }
  for (const sameStem of [false,true]) {
    reset(); const done=context.captureThumbnailFromVideo(); const toastCount=toasts.length;
    select(sameStem?'clip one':'other'); reply(requests[0]); await done;
    assert.equal(context.currentVideo.thumbnail_url,undefined); assert.equal(uiUpdates,0); assert.equal(toasts.length,toastCount);
  }
  reset(); const input={files:[{name:'photo.jpg'}],value:'photo.jpg'};
  const upload=context.handleThumbnailFileUpload(input);
  assert.equal(requests[0].options.body.values.get('stem'),'clip one'); assert.equal(input.value,'');
  const uploadToasts=toasts.length; select(); reply(requests[0]); await upload;
  assert.equal(context.currentVideo.thumbnail_url,undefined); assert.equal(uiUpdates,0); assert.equal(toasts.length,uploadToasts);
  reset(); const saveBeforeBlob=context.saveEditedThumbnailWithText(); select(); blobCallbacks[0]({}); await saveBeforeBlob;
  assert.equal(requests.length,0); assert.equal(context.currentVideo.thumbnail_url,undefined);
  reset(); const save=context.saveEditedThumbnailWithText(); blobCallbacks[0]({}); await new Promise(setImmediate);
  assert.equal(requests[0].options.body.values.get('stem'),'clip one');
  select(); reply(requests[0]); await save;
  assert.equal(context.currentVideo.thumbnail_url,undefined); assert.equal(uiUpdates,0);
  reset(); context.thumbEditState.bg_image_url='/background.jpg';
  const saveBeforeBackground=context.saveEditedThumbnailWithText(); select(); images[0].onload(); await saveBeforeBackground;
  assert.equal(requests.length,0); assert.equal(blobCallbacks.length,0);
  console.log('thumbnail frontend: explicit raw/final + zero + 6 stale selection scenarios passed');
})().catch(error => {console.error(error);process.exitCode=1;});
"""
    result = subprocess.run(["node", "-e", script, str(ROOT / "backend" / "templates" / "workflow.html")],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "stale selection scenarios passed" in result.stdout
