"""Exercise Studio in Chromium against the real API in an isolated temporary workspace.

Every browser request is intercepted and dispatched to FastAPI TestClient. No
HTTP server is started and no request reaches a running dashboard or real job.
Voice-catalog/config UI data and manual AI provider responses are controlled
fixtures; their browser orchestration is exercised. Import, project, thumbnail,
render, and export use production code, real files, and FFmpeg. Heavy AI
providers are not invoked.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "scratch" / "studio_backend_acceptance"
TOKEN = "isolated-studio-browser-acceptance"


def run():
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    report = {"ok": False, "transport": "in-process FastAPI TestClient; all browser traffic intercepted",
              "real_backend": True, "real_ffmpeg": True, "production_requests": 0,
              "checks": {}, "requests": [], "page_errors": [], "console_errors": [], "screenshots": []}
    with tempfile.TemporaryDirectory(prefix="studio_browser_acceptance_") as temporary:
        workspace = Path(temporary)
        environment = {"AUTODUB_WORKSPACE": workspace, "AUTODUB_INPUT_DIR": workspace / "input",
                       "AUTODUB_OUTPUT_DIR": workspace / "output", "AUTODUB_DATA_DIR": workspace / "data",
                       "AUTODUB_SHARED_WORKSPACE_DIR": workspace / "shared",
                       "AUTODUB_DELIVERY_DIR": workspace / "delivery", "SAVE_DIRECTORY": workspace / "downloads",
                       "TOOL_V1_CONTROL_DIR": workspace / "control", "AUTODUB_CONTROL_DIR": workspace / "control"}
        for key, value in environment.items():
            value.mkdir(parents=True, exist_ok=True)
            os.environ[key] = str(value)
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        sys.path.insert(0, str(ROOT / "backend"))
        # The runtime venv has the application dependencies; browser automation is
        # installed in its base Python. Append that location as a fallback only.
        base_packages = Path(sys.base_prefix) / "Lib" / "site-packages"
        if str(base_packages) not in sys.path:
            sys.path.append(str(base_packages))
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from playwright.sync_api import sync_playwright
        import workflow_api as wf

        for name, directory in (("WORKSPACE", "jobs"), ("INPUT_DIR", "input"), ("OUTPUT_DIR", "output"),
                                ("DOWNLOADS_DIR", "downloads"), ("THUMBNAILS_DIR", "thumbnails")):
            target = workspace / directory
            target.mkdir(exist_ok=True)
            setattr(wf, name, target)
        wf.get_current_control_token = lambda: TOKEN
        wf._delivered_output_dirs = lambda: [wf.OUTPUT_DIR]
        app = FastAPI()
        app.include_router(wf.router)
        fixture = workspace / "source_fixture.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=red:size=160x90:rate=24:duration=2",
            "-f", "lavfi", "-i", "color=blue:size=160x90:rate=24:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "2:a",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(fixture),
        ], check=True, timeout=30, capture_output=True)

        voice_fixture = wf.WORKSPACE / "fixture_voice.wav"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=880:duration=1", "-c:a", "pcm_s16le", str(voice_fixture)], check=True, timeout=30, capture_output=True)
        voice_data_url = "data:audio/wav;base64," + base64.b64encode(voice_fixture.read_bytes()).decode("ascii")

        with TestClient(app, base_url="http://127.0.0.1:8088") as client, sync_playwright() as pw:
            browser_paths = sorted((Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright").glob("chromium-*/chrome-win64/chrome.exe"))
            launch = {"headless": True}
            if browser_paths:
                launch["executable_path"] = str(browser_paths[-1])
            browser = pw.chromium.launch(**launch)
            context = browser.new_context(viewport={"width": 1352, "height": 1097}, locale="vi-VN", service_workers="block")
            page = context.new_page()
            page.on("pageerror", lambda exc: report["page_errors"].append(str(exc)))
            page.on("console", lambda message: report["console_errors"].append(message.text) if message.type == "error" else None)

            ai_requests = []
            faults = {}
            failed_jobs = set()
            report["injected_failures"] = []
            report["ai_provider_mode"] = "controlled HTTP job responses; no real ASR/translation/TTS weights"

            def intercept(route):
                request = route.request
                parsed = urlsplit(request.url)
                path = parsed.path
                query = "?" + parsed.query if parsed.query else ""
                if parsed.netloc not in {"127.0.0.1:8088", "localhost:8088"}:
                    route.fulfill(status=200, content_type="application/json", body="{}")
                    return
                headers = {key: value for key, value in request.headers.items()
                           if key.lower() not in {"host", "connection", "content-length", "accept-encoding"}}
                if request.method == "POST" and faults.get(path, 0):
                    faults[path] -= 1
                    report["injected_failures"].append(path)
                    route.fulfill(status=503, content_type="application/json", body=json.dumps({"detail": "Controlled temporary outage; retry acceptance"}))
                    return
                if path == "/api/canvas-settings":
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({
                        "aspect_ratio": "original", "enabled": False, "anti_reup_enabled": False, "mirror": False,
                        "auto_crop_black_bars": False, "sub_cover_style": "solid_box",
                        "motion_backgrounds": [], "image_backgrounds": [],
                    }))
                    return
                if path in {"/api/tts/voices", "/api/voice-auto"}:
                    body = {"female_voice_id": "vieneu-trucly", "male_voice_id": "vieneu-trucly", "effective_mode": "manual", "voices": [{"id": "vieneu-trucly", "label": "Trúc Ly", "source": "vieneu", "gender": "female"}]}
                    route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
                    return
                if path.startswith("/api/") and not path.startswith("/api/workflow/") and path != "/api/canvas-settings":
                    route.fulfill(status=200, content_type="application/json", body="{}")
                    return
                ai_endpoints = {"/api/workflow/manual/generate-cn": "cn", "/api/workflow/manual/translate": "translate", "/api/workflow/manual/generate-tts": "tts", "/api/workflow/manual/synthesize-cue": "cue"}
                if path in ai_endpoints and request.method == "POST":
                    kind = ai_endpoints[path]
                    ai_requests.append({"kind": kind, "payload": json.loads(request.post_data or "{}")})
                    result = {"job_id": "fixture-" + kind}
                    if kind == "tts":
                        target_track = wf.WORKSPACE / ai_requests[-1]["payload"]["stem"] / "manual_tts_track.wav"
                        target_track.write_bytes(voice_fixture.read_bytes())
                    if kind == "cue":
                        result = {"audio_url": "/api/workflow/stream-file?path=" + voice_fixture.as_posix(), "data_url": voice_data_url, "duration": 1.0, "voice": "Trúc Ly"}
                    route.fulfill(status=200, content_type="application/json", body=json.dumps(result))
                    return
                if path == "/api/workflow/manual/job-status" and parse_qs(parsed.query).get("job_id", [""])[0].startswith("fixture-"):
                    kind = parse_qs(parsed.query)["job_id"][0].removeprefix("fixture-")
                    if kind in failed_jobs:
                        failed_jobs.remove(kind)
                        route.fulfill(status=200, content_type="application/json", body=json.dumps({"status": "error", "error": "Controlled provider job failure"}))
                        return
                    text = "你好，世界" if kind == "cn" else "Xin chào thế giới"
                    result = {"subtitles": [{"index": 1, "start": 0.0, "end": 1.5, "text": text}]}
                    if kind == "tts":
                        result = {"track_url": "/api/workflow/stream-file?path=" + voice_fixture.as_posix()}
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"status": "done", "progress": 100, "result": result}))
                    return
                if path == "/api/workflow/stream-file":
                    media_path = Path(parse_qs(parsed.query).get("path", [""])[0])
                    if not media_path.is_relative_to(workspace):
                        route.fulfill(status=204, body="")
                        return
                if path == "/api/workflow/export-custom" and request.method == "POST":
                    export_request = json.loads(request.post_data or "{}")
                    if not Path(export_request.get("output_folder", "")).is_relative_to(workspace):
                        raise AssertionError("Acceptance export escaped temporary workspace")
                if path == "/api/workflow/import" and request.method == "POST":
                    # CDP omits selected file bytes from post_data_buffer. Bridge
                    # the exact fixture selected above into an actual multipart request.
                    upload_headers = {key: value for key, value in headers.items() if key.lower() != "content-type"}
                    with fixture.open("rb") as stream:
                        response = client.post(path, headers=upload_headers, files={"file": (fixture.name, stream, "video/mp4")})
                    report["multipart_transport"] = "selected fixture bytes bridged into real multipart TestClient request"
                else:
                    response = client.request(request.method, path + query, headers=headers, content=request.post_data_buffer)
                report["requests"].append({"method": request.method, "path": path, "status": response.status_code})
                content_headers = {key: value for key, value in response.headers.items()
                                   if key.lower() not in {"content-encoding", "transfer-encoding", "content-length"}}
                route.fulfill(status=response.status_code, headers=content_headers, body=response.content)

            context.route("**/*", intercept)

            def check(name, condition):
                report["checks"][name] = bool(condition)
                if not condition:
                    raise AssertionError(name)

            def screenshot(name):
                destination = ARTIFACTS / name
                page.screenshot(path=str(destination), full_page=True)
                report["screenshots"].append(str(destination))

            try:
                page.goto("http://127.0.0.1:8088/quy-trinh", wait_until="networkidle", timeout=30000)
                page.wait_for_function("typeof currentVideo !== 'undefined' && typeof splitCurrentClip === 'function'")
                check("styled_four_step_workflow", page.locator("button[data-studio-step]").count() == 4
                      and page.locator("#studioWorkspaceStyles").count() == 1)
                check("initial_empty_state_visible", page.locator("#studioEmptyState").is_visible())
                screenshot("empty-1352x1097.png")
                page.locator("#localVideoPicker").set_input_files(str(fixture))
                page.wait_for_function("currentVideo && !currentVideo.is_local && mainPlayer.readyState >= 1 && mainPlayer.duration > 3.8", timeout=30000)
                stem = page.evaluate("currentVideo.stem")
                check("durable_import_selected", (wf.INPUT_DIR / f"{stem}.mp4").is_file())
                check("no_blob_preview_source", not page.evaluate("mainPlayer.src.startsWith('blob:')"))
                page.wait_for_timeout(400)
                check("original_preview_matches_source_ratio", page.evaluate("Math.abs(studioCanvas.clientWidth / studioCanvas.clientHeight - mainPlayer.videoWidth / mainPlayer.videoHeight) < 0.03"))
                check("preview_video_fills_canvas", page.evaluate("mainPlayer.clientWidth >= studioCanvas.clientWidth - 2 && mainPlayer.clientWidth > 300"))
                check("core_actions_visible_in_simple_mode", all(page.locator('[data-studio-core="' + kind + '"]').is_visible() for kind in ["edit", "subtitles", "voice", "thumbnail", "title", "all"]))
                page.locator('[data-studio-core="all"]').click()
                check("complete_feature_catalog_accessible", page.locator("#studioFeatureCatalog [data-studio-panel]").count() == 11)
                for kind, target in {"edit": "tabClipProps", "subtitles": "tabSubtitleStyle", "voice": "tabSubtitleStyle", "thumbnail": "tabThumbnail", "text": "tabTextProps", "audio": "tabTextProps", "canvas": "tabFraming", "watermark": "tabWatermark", "autovoice": "tabVoicePicker", "batch": "tabBatchFolder", "title": "studioTitleQuick"}.items():
                    page.locator('#studioFeatureCatalog [data-studio-panel="' + kind + '"]').click()
                    check("tool_route_" + kind, page.locator("#" + target).is_visible() and not page.evaluate("document.body.classList.contains('studio-advanced-visible')"))
                    page.locator('[data-studio-core="all"]').click()
                page.locator("#studioContextClose").click()
                check("context_close_returns_to_clean_preview", not page.locator("#studioContextPanel").is_visible())
                page.evaluate("mainPlayer.pause(); mainPlayer.currentTime = 2")
                page.wait_for_function("Math.abs(mainPlayer.currentTime - 2) < 0.05")
                page.locator("#btnTimelineSplit").click()
                check("split_creates_two_clips", page.evaluate("videoClipsState.length") == 2)
                page.locator("#btnTimelineUndo").click()
                check("undo_restores_one_clip", page.evaluate("videoClipsState.length") == 1)
                page.locator("#btnTimelineRedo").click()
                check("redo_restores_two_clips", page.evaluate("videoClipsState.length") == 2)
                page.locator("#btnTimelineCopy").click()
                page.locator("#btnTimelinePaste").click()
                check("visible_copy_paste_adds_clip", page.evaluate("videoClipsState.length") == 3)
                page.locator("#btnTimelineUndo").click()
                page.locator("#btnTimelineDuplicate").click()
                check("one_click_duplicate_adds_clip", page.evaluate("videoClipsState.length") == 3)
                page.locator("#btnTimelineUndo").click()
                page.locator("#studioAdvancedToggle").click()
                page.locator("#btnTimelineMoveToHook").click()
                check("hook_reorders_second_clip_first", page.evaluate("videoClipsState[0].start") > 1.9)
                check("save_acknowledged", page.evaluate("saveTimelineProjectNow()"))
                saved = client.get("/api/workflow/timeline/project", params={"stem": stem, "source_version": "raw"}).json()
                check("server_saved_raw_project", saved.get("exists") and len(saved["project"]["tracks"][0]["clips"]) == 2)
                screenshot("editing-1352x1097.png")
                page.reload(wait_until="networkidle")
                page.wait_for_function("typeof videos !== 'undefined' && videos.length > 0")
                page.evaluate("async () => { await selectVideo(videos[0]); }")
                page.wait_for_function("videoClipsState.length === 2 && videoClipsState[0].start > 1.9", timeout=20000)
                check("reload_restores_reordered_project", True)
                # Editing text must not trigger timeline keyboard shortcuts.
                page.locator('[data-studio-core="subtitles"]').click()
                check("subtitle_creation_one_panel_away", page.locator("#studioSubtitlesRun").is_visible() and page.locator("#studioSubtitlesRun").is_enabled())
                textarea = page.locator("#subTextInputPanel")
                if textarea.count() == 0:
                    textarea = page.locator("textarea").first
                textarea.focus()
                count_before = page.evaluate("videoClipsState.length")
                page.keyboard.type("c ")
                check("typing_does_not_split_or_play", page.evaluate("videoClipsState.length") == count_before)
                page.locator('[data-studio-core="voice"]').click()
                check("voice_controls_accessible_without_advanced", page.locator("#studioQuickVoiceSelect").is_visible() and page.locator("#studioVoiceGenerate").is_visible() and page.locator("#studioVoiceCue").is_visible())
                check("selected_voice_visible", page.locator("#studioQuickVoiceSelect").input_value() == "vieneu-trucly")
                check("dubbing_enabled_after_subtitle_edit", page.locator("#studioVoiceGenerate").is_enabled())
                screenshot("core-voice-1352x1097.png")
                page.locator("#studioContextClose").click()
                page.evaluate("document.activeElement.blur(); canvasSettings.aspect_ratio='original'; exportConfig.resolution='720p'; exportConfig.bitrate_kbps=500;")
                page.evaluate("openExportModal()")
                page.locator("#exportOutputFolder").fill(str(wf.OUTPUT_DIR))
                page.locator("#chkExportAntiReup").evaluate("element => { element.checked = false; }")
                page.locator("#chkExportPrependThumb").evaluate("element => { element.checked = false; }")
                page.locator("#btnStartExport").click()
                page.wait_for_function("document.getElementById('exportSuccessResult').style.display === 'block'", timeout=60000)
                check("one_click_export_completed", True)
                exports = list(wf.OUTPUT_DIR.glob("CapCut_*.mp4"))
                check("real_export_file_exists", len(exports) == 1)
                output = exports[0]
                durations = wf.probe_stream_durations(str(output))
                report["output_duration"] = durations
                check("export_duration_matches_project", abs(durations["video"] - 4.0) < 0.2)
                capture = wf.cv2.VideoCapture(str(output))
                try:
                    success, frame = capture.read()
                    check("export_keeps_hook_reorder", success and float(frame[:, :, 0].mean()) > float(frame[:, :, 2].mean()) + 100)
                finally:
                    capture.release()
                raw_project = client.get("/api/workflow/timeline/project", params={"stem": stem, "source_version": "raw"}).json()
                check("render_preserves_raw_draft", raw_project.get("exists") and len(raw_project["project"]["tracks"][0]["clips"]) == 2
                      and raw_project["project"]["tracks"][0]["clips"][0]["start"] > 1.9)
                check("render_identity_is_final", page.evaluate("currentVideoVersion") == "final")
                page.evaluate("closeExportModal(); mainPlayer.pause(); mainPlayer.currentTime=1")
                page.wait_for_function("Math.abs(mainPlayer.currentTime-1)<0.05")
                page.locator("#btnTimelineSplit").click()
                check("final_edit_before_version_switch", page.evaluate("videoClipsState.length===2 && videoClipsState[0].start===0 && Math.abs(videoClipsState[0].end-1)<0.05"))
                check("final_version_button_enabled_after_render", page.locator("#btnVersionFinal").is_enabled())
                page.wait_for_function("mainPlayer.readyState>=1 && !_videoVersionSwitchPending")
                page.locator("#btnVersionRaw").click()
                page.wait_for_function("currentVideoVersion==='raw' && videoClipsState.length===2 && videoClipsState[0].start>1.9", timeout=15000)
                check("raw_switch_restores_own_draft", True)
                final_draft = client.get("/api/workflow/timeline/project", params={"stem": stem, "source_version": "final"}).json()
                check("version_switch_flushes_final_edit", final_draft.get("exists") and len(final_draft["project"]["tracks"][0]["clips"]) == 2
                      and abs(final_draft["project"]["tracks"][0]["clips"][0]["end"]-1) < 0.05)
                page.wait_for_function("mainPlayer.readyState>=1 && !_videoVersionSwitchPending")
                page.locator("#btnVersionFinal").click()
                page.wait_for_function("currentVideoVersion==='final' && videoClipsState.length===2 && Math.abs(videoClipsState[0].end-1)<0.05", timeout=15000)
                check("final_switch_restores_own_draft", True)
                for version in ("final", "raw"):
                    if page.evaluate("currentVideoVersion") != version:
                        page.wait_for_function("mainPlayer.readyState>=1 && !_videoVersionSwitchPending")
                        page.locator("#btnVersion" + version.capitalize()).click()
                    page.wait_for_function("mainPlayer.readyState>=2 && !_videoVersionSwitchPending && !_videoSelectionPending")
                    page.evaluate("mainPlayer.pause(); mainPlayer.currentTime=0")
                    page.wait_for_function("Math.abs(mainPlayer.currentTime)<0.05 && mainPlayer.readyState>=2")
                    page.locator('[data-studio-core="thumbnail"]').click()
                    with page.expect_response(lambda response: "/api/workflow/thumbnail/capture" in response.url) as capture_response:
                        page.locator("#btnThumbnailCapture").click()
                    response = capture_response.value
                    payload = json.loads(response.request.post_data)
                    check("thumbnail_" + version + "_uses_visible_source_at_zero", response.status == 200 and payload.get("video_version") == version and payload.get("timestamp_s") == 0)
                    thumbnail_response = client.get("/api/workflow/thumbnail/" + stem)
                    image_file = ARTIFACTS / ("thumbnail-" + version + ".jpg")
                    image_file.write_bytes(thumbnail_response.content)
                    image = wf.cv2.imread(str(image_file))
                    channel = 0 if version == "final" else 2
                    other = 2 if version == "final" else 0
                    check("thumbnail_" + version + "_matches_real_frame", image is not None and float(image[:, :, channel].mean()) > float(image[:, :, other].mean()) + 100)
                    page.locator("#studioContextClose").click()
                page.wait_for_function("mainPlayer.readyState>=1 && !_videoVersionSwitchPending")
                page.locator("#btnVersionFinal").click()
                page.wait_for_function("currentVideoVersion==='final' && mainPlayer.readyState>=2 && !_videoVersionSwitchPending")
                page.locator("#btnVersionRaw").click()
                page.wait_for_function("currentVideoVersion==='raw' && mainPlayer.readyState>=2 && !_videoVersionSwitchPending")
                page.evaluate("currentSubtitles=[];currentVideoData.chinese_subtitles=[];currentVideoData.vietnamese_subtitles=[];StudioCoreActions.sync()")
                page.locator('[data-studio-core="subtitles"]').click()
                page.locator("#studioSubtitlesRun").click()
                page.wait_for_function("currentSubtitles.length===1 && currentSubtitles[0].text==='Xin chào thế giới' && !_activeManualAction", timeout=15000)
                check("one_action_generates_then_translates", [item["kind"] for item in ai_requests] == ["cn", "translate"])
                check("translation_uses_generated_source_cues", ai_requests[1]["payload"]["chinese_subtitles"][0]["text"] == "你好，世界")
                page.locator('[data-studio-core="voice"]').click()
                page.locator("#studioVoiceGenerate").click()
                page.wait_for_function("manualTtsState.has_track && !_activeTtsAction", timeout=15000)
                check("one_action_dubbing_uses_selected_voice_and_text", ai_requests[-1]["kind"] == "tts" and ai_requests[-1]["payload"].get("voice_id") == "vieneu-trucly" and ai_requests[-1]["payload"]["subtitles"][0]["text"] == "Xin chào thế giới")
                page.locator("#studioVoiceCue").click()
                page.wait_for_function("getMusicTrack().clips.some(clip=>String(clip.name||'').startsWith('🎙️')) && !_activeTtsAction", timeout=15000)
                check("cue_dubbing_inserts_audio_on_timeline", ai_requests[-1]["kind"] == "cue" and ai_requests[-1]["payload"].get("voice_id") == "vieneu-trucly")
                check("cue_dubbing_embeds_exportable_audio", page.evaluate("getMusicTrack().clips.some(clip=>clip.src.startsWith('data:audio/wav;base64,'))"))
                # Exercise recovery through the actual browser handlers, not only happy paths.
                page.evaluate("async()=>{await saveTimelineProjectNow(true)}")
                faults["/api/workflow/timeline/project"] = -1
                saved = page.evaluate("async()=>{markTimelineProjectDirty();const ok=await saveTimelineProjectNow(true);return {ok,dirty:timelineProjectDirty,offline:!!readTimelineDraftOffline(currentVideo.stem,currentVideoVersion)}}")
                check("failed_project_save_keeps_dirty_offline_draft", not saved["ok"] and saved["dirty"] and saved["offline"])
                faults["/api/workflow/timeline/project"] = 0
                recovered = page.evaluate("async()=>{const ok=await saveTimelineProjectNow(true);return {ok,dirty:timelineProjectDirty,offline:!!readTimelineDraftOffline(currentVideo.stem,currentVideoVersion)}}")
                check("project_save_retry_clears_only_acknowledged_draft", recovered["ok"] and not recovered["dirty"] and not recovered["offline"])

                faults["/api/workflow/save-subtitles"] = -1
                saved = page.evaluate("async()=>{currentSubtitles[0].text='Nội dung giữ khi lưu lỗi';const ok=await saveUpdatedSubtitlesToServer();return {ok,text:currentSubtitles[0].text}}")
                check("subtitle_save_failure_preserves_edited_text", not saved["ok"] and saved["text"] == "Nội dung giữ khi lưu lỗi")
                faults["/api/workflow/save-subtitles"] = 0
                check("subtitle_save_retries_without_another_edit", page.evaluate("async()=>await flushPendingSubtitleSave()"))
                saved_cues = wf.parse_srt((wf.WORKSPACE / stem / "translated.srt").read_text(encoding="utf-8"))
                check("subtitle_retry_persists_exact_edited_payload", saved_cues[0]["text"] == "Nội dung giữ khi lưu lỗi")

                page.locator('[data-studio-core="subtitles"]').click()
                faults["/api/workflow/manual/translate"] = 1
                page.locator("#studioSubtitlesRun").click()
                page.wait_for_function("!_activeManualAction && !document.getElementById('studioSubtitlesRun').disabled")
                check("translation_start_failure_preserves_edit_and_unlocks", page.evaluate("currentSubtitles[0].text==='Nội dung giữ khi lưu lỗi'"))
                failed_jobs.add("translate")
                page.locator("#studioSubtitlesRun").click()
                page.wait_for_function("!_activeManualAction && !document.getElementById('studioSubtitlesRun').disabled")
                check("translation_job_failure_preserves_edit_and_unlocks", page.evaluate("currentSubtitles[0].text==='Nội dung giữ khi lưu lỗi'"))
                page.locator("#studioSubtitlesRun").click()
                page.wait_for_function("currentSubtitles[0].text==='Xin chào thế giới' && !_activeManualAction")
                check("translation_can_retry_after_start_and_job_failures", True)

                page.locator('[data-studio-core="thumbnail"]').click()
                before_thumbnail = page.evaluate("currentVideoData.thumbnail_url")
                faults["/api/workflow/thumbnail/capture"] = 1
                page.locator("#btnThumbnailCapture").click()
                page.wait_for_function("!_activeThumbnailAction && !document.getElementById('btnThumbnailCapture').disabled")
                check("thumbnail_failure_preserves_image_and_unlocks", page.evaluate("currentVideoData.thumbnail_url") == before_thumbnail)
                with page.expect_response(lambda response: "/api/workflow/thumbnail/capture" in response.url) as retried_capture:
                    page.locator("#btnThumbnailCapture").click()
                page.wait_for_function("!_activeThumbnailAction")
                check("thumbnail_can_retry_after_http_failure", retried_capture.value.status == 200)
                page.locator("#studioContextClose").click()

                page.evaluate("openExportModal()")
                faults["/api/workflow/export-custom"] = 1
                page.locator("#btnStartExport").click()
                page.wait_for_function("!_exportStarting && !_activeExportJobId && document.getElementById('exportProgressStatusText').innerText.includes('Lỗi')", timeout=30000)
                check("export_failure_unlocks_and_hides_success", page.locator("#btnStartExport").is_enabled() and not page.locator("#exportSuccessResult").is_visible())
                screenshot("recovery-export-error-1280x720.png")
                page.locator("#btnStartExport").click()
                page.wait_for_function("!_exportStarting && !_activeExportJobId && document.getElementById('exportSuccessResult').style.display==='block'", timeout=120000)
                check("export_can_retry_after_http_failure", page.locator("#exportSuccessResult").is_visible())
                check("retry_export_decodes_actual_cue_audio_asset", any((wf.WORKSPACE / stem / "audio_assets").glob("*.wav")))
                page.evaluate("closeExportModal()")
                report["ai_requests"] = ai_requests
                if page.locator("#studioContextClose").is_visible():
                    page.locator("#studioContextClose").click()
                if page.locator("#studioAdvancedToggle").get_attribute("aria-pressed") == "true":
                    page.locator("#studioAdvancedToggle").click()
                check("simple_mode_hides_advanced_sidebar", not page.locator("#sidebarPanel").is_visible())
                page.set_viewport_size({"width": 1280, "height": 720})
                page.wait_for_timeout(200)
                page.locator('[data-studio-core="voice"]').click()
                check("context_panel_keeps_preview_visible", page.evaluate("studioCanvas.getBoundingClientRect().right <= document.getElementById('studioContextPanel').getBoundingClientRect().left+1"))
                screenshot("core-voice-1280x720.png")
                page.locator('[data-studio-core="all"]').click()
                screenshot("core-tools-1280x720.png")
                page.locator("#studioContextClose").click()
                screenshot("accepted-1280x720.png")
                # Independent title frame: the exact area requested by the user.
                if page.evaluate("currentVideoVersion") != "raw":
                    page.wait_for_function("mainPlayer.readyState>=1 && !_videoVersionSwitchPending")
                    page.locator("#btnVersionRaw").click()
                page.wait_for_function("currentVideoVersion==='raw' && mainPlayer.readyState>=2 && !_videoVersionSwitchPending")
                page.evaluate("mainPlayer.pause();seekTimelineToRatio(0)")
                page.wait_for_function("getEditedTimelineTime()<0.05")
                original_cues = page.evaluate("JSON.stringify(currentSubtitles)")
                page.locator('[data-studio-core="subtitles"]').click()
                page.locator("#btnOpenTitleFrame").click()
                check("title_opens_from_subtitle_area_without_reusing_subtitle_editor", page.locator("#studioTitleQuick").is_visible() and not page.locator("#subTextInputPanel").is_visible())
                page.locator('[data-title-preset="white"]').click()
                page.locator("#titleFrameText").fill("TIÊU ĐỀ RIÊNG")
                for input_id, value in (("titleFrameStart", "0"), ("titleFrameDuration", "1.5"), ("titleFrameWidth", "90"), ("titleFrameHeight", "25")):
                    page.locator("#" + input_id).fill(value)
                page.wait_for_function("StudioTitleFrames.current()?.text==='TIÊU ĐỀ RIÊNG' && document.querySelector('.top-text-box')")
                check("title_white_frame_has_independent_text_and_size", page.evaluate("(()=>{const c=StudioTitleFrames.current();return c.titleFrame.background==='#FFFFFF' && c.style.color==='#000000' && Math.abs(c.boxWidthPct-.9)<.001 && c.titleFrame.heightPct===.25 && c.dur===1.5})()"))
                page.locator('[data-title-preset="black"]').click()
                page.wait_for_function("document.querySelector('.top-title-frame')?.style.background==='rgb(0, 0, 0)'")
                check("title_black_preset_uses_same_frame_and_keeps_text", page.evaluate("StudioTitleFrames.current().text==='TIÊU ĐỀ RIÊNG' && getTextTrack().clips.filter(c=>c.kind==='title').length===1 && StudioTitleFrames.current().style.color==='#FFFFFF'"))
                page.locator('[data-title-preset="white"]').click()
                check("title_edit_does_not_change_subtitles", page.evaluate("JSON.stringify(currentSubtitles)") == original_cues)
                screenshot("title-white-editor-1280x720.png")
                with page.expect_response(lambda response: "/api/workflow/manual/synthesize-cue" in response.url) as title_voice_response:
                    page.locator("#titleFrameSpeak").click()
                page.wait_for_function("!_activeTtsAction && !!StudioTitleFrames.current()?.titleVoice")
                voice_payload = json.loads(title_voice_response.value.request.post_data)
                check("title_voice_reads_title_not_subtitle", voice_payload["text"] == "TIÊU ĐỀ RIÊNG" and voice_payload["voice_id"] == "vieneu-trucly")
                title_id = page.evaluate("StudioTitleFrames.current().id")
                check("title_voice_is_linked_durable_and_placed_at_title_start", page.evaluate("(()=>{const c=StudioTitleFrames.current(),a=getMusicTrack().clips.find(a=>a.titleClipId===c.id);return a && a.src.startsWith('data:audio/') && a.at===c.at && a.dur<=c.dur})()"))
                check("title_hides_subtitle_only_inside_interval", page.evaluate("StudioTitleFrames.hidesSubtitlesAt(.2) && !StudioTitleFrames.hidesSubtitlesAt(2)"))
                check("title_frame_saves_successfully", page.evaluate("async()=>await saveTimelineProjectNow(true)"))
                project_response = client.get("/api/workflow/timeline/project", params={"stem": stem, "source_version": "raw"}).json()
                title_saved = next(clip for track in project_response["project"]["tracks"] if track["type"] == "text" for clip in track["clips"] if clip["id"] == title_id)
                check("title_geometry_and_voice_link_persist_in_project", title_saved["titleFrame"]["heightPct"] == .25 and title_saved["titleVoice"]["text"] == "TIÊU ĐỀ RIÊNG")
                page.reload(wait_until="networkidle")
                page.wait_for_function("typeof videos!=='undefined' && videos.length>0")
                page.evaluate("async()=>await selectVideo(videos[0])")
                page.wait_for_function("currentVideo && mainPlayer.readyState>=2")
                if page.evaluate("currentVideoVersion") != "raw":
                    page.locator("#btnVersionRaw").click()
                page.wait_for_function("currentVideoVersion==='raw' && mainPlayer.readyState>=2 && getTextTrack()?.clips.some(c=>c.kind==='title')")
                page.evaluate("StudioTitleFrames.open(getTextTrack().clips.find(c=>c.kind==='title').id)")
                check("title_reload_restores_frame_text_and_voice", page.evaluate("StudioTitleFrames.current().text==='TIÊU ĐỀ RIÊNG' && getMusicTrack().clips.some(a=>a.titleClipId===StudioTitleFrames.current().id)"))
                page.evaluate("mainPlayer.pause();seekTimelineToRatio(0);renderTextOverlayPreview()")
                page.wait_for_timeout(150)
                check("title_voice_does_not_create_broken_image_overlay", page.evaluate("!document.querySelector('#textOverlayPreviewLayer img')"))
                screenshot("title-frame-ready-1280x720.png")
                page.evaluate("openExportModal()")
                page.locator("#exportOutputFolder").fill(str(wf.OUTPUT_DIR))
                page.locator("#chkExportAntiReup").evaluate("element=>{element.checked=false}")
                page.locator("#chkExportPrependThumb").evaluate("element=>{element.checked=false}")
                page.locator("#btnStartExport").click()
                page.wait_for_function("!_exportStarting && !_activeExportJobId && document.getElementById('exportSuccessResult').style.display==='block'", timeout=120000)
                check("title_export_completes_with_real_backend", page.locator("#exportSuccessResult").is_visible())
                title_movie = wf.WORKSPACE / stem / ("final_" + stem + ".mp4")
                capture = wf.cv2.VideoCapture(str(title_movie))
                try:
                    capture.set(wf.cv2.CAP_PROP_POS_MSEC, 200)
                    ok, pixels = capture.read()
                    check("title_white_rectangle_is_present_in_actual_render", ok and float(pixels[int(pixels.shape[0]*.10),int(pixels.shape[1]*.12)].mean()) > 210)
                    capture.set(wf.cv2.CAP_PROP_POS_MSEC, 1800)
                    ok, pixels = capture.read()
                    check("title_rectangle_ends_at_requested_time", ok and float(pixels[int(pixels.shape[0]*.10),int(pixels.shape[1]*.12)].mean()) < 170)
                finally:
                    capture.release()
                page.evaluate("closeExportModal()")
                check("no_horizontal_page_overflow", page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
                check("no_page_javascript_exceptions", not report["page_errors"])
                report["output_duration"] = durations
                report["ok"] = True
            except Exception as exc:
                report["error"] = str(exc)
                report["traceback"] = traceback.format_exc()
                try:
                    report["state"] = page.evaluate("({stem:currentVideo?.stem,version:currentVideoVersion,duration:mainPlayer.duration,clips:videoClipsState,data:currentVideoData,selectionPending:_videoSelectionPending,versionPending:_videoVersionSwitchPending,applyPending:window._pendingSaveFreshAfterApply,loadedVersion:_timelineLoadedVersion,toast:document.querySelector('.toast')?.innerText})")
                    screenshot("failure.png")
                except Exception:
                    pass
            finally:
                report_path = ARTIFACTS / "report.json"
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                browser.close()
        print(json.dumps({"ok": report["ok"], "checks": report["checks"], "error": report.get("error"), "report": str(ARTIFACTS / "report.json")}, ensure_ascii=True))
        return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(run())
