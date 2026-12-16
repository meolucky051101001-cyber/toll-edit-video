"""Isolated regression checks for the SubExtract → Tool V1 handoff receiver.

Never loads models, never renders, never touches the live workspace: the Studio
module is replaced by a stub whose WORKSPACE points at a TemporaryDirectory, and
the path helpers are the real ones lifted from workflow_api.py / workflow_helpers.py source.
"""
import ast
import json
import os
import re
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import handoff_api as hf  # noqa: E402
import v1_ocr_geometry as geometry  # noqa: E402

TMP = tempfile.TemporaryDirectory(prefix="v1-handoff-tests-")
BASE = Path(TMP.name).resolve()
WORKSPACE = BASE / "workspace"
OUTPUT_DIR = BASE / "output"
SX_JOBS = BASE / "subextract-jobs"
for _directory in (WORKSPACE, OUTPUT_DIR, SX_JOBS):
    _directory.mkdir(parents=True, exist_ok=True)


def _studio_stub():
    """safe_stem/artifact_stem/resolve_job_dir/format_srt_timestamp thật, gốc workspace tạm."""
    nodes = []
    for source_name in ("workflow_helpers.py", "workflow_api.py"):
        source = (ROOT / "backend" / source_name).read_text(encoding="utf-8-sig")
        nodes.extend(ast.parse(source).body)
    namespace = {"Path": Path, "Any": __import__("typing").Any,
                 "Optional": __import__("typing").Optional,
                 "HTTPException": HTTPException, "WORKSPACE": WORKSPACE,
                 "re": __import__("re")}
    body = []
    for node in nodes:
        if isinstance(node, ast.Assign):
            names = [getattr(target, "id", "") for target in node.targets]
            if any(name.startswith("_STEM_") for name in names):
                body.append(node)
        if isinstance(node, ast.FunctionDef) and node.name in {
            "safe_stem", "artifact_stem", "resolve_job_dir", "format_srt_timestamp",
        }:
            node.decorator_list = []
            body.append(node)
    exec(compile(ast.Module(body=body, type_ignores=[]), "isolated-studio", "exec"), namespace)
    stub = types.SimpleNamespace(
        INPUT_DIR=BASE / "input",
        OUTPUT_DIR=OUTPUT_DIR,
        safe_stem=namespace["safe_stem"],
        artifact_stem=namespace["artifact_stem"],
        resolve_job_dir=namespace["resolve_job_dir"],
        format_srt_timestamp=namespace["format_srt_timestamp"],
        _wait_pipeline_free=lambda job_id: True,
    )
    stub.INPUT_DIR.mkdir(parents=True, exist_ok=True)

    def use_workspace(path: Path) -> Path:
        """Mỗi test một workspace để không kế thừa tệp (và hardlink) của test trước."""
        path.mkdir(parents=True, exist_ok=True)
        namespace["WORKSPACE"] = path
        stub.WORKSPACE = path
        stub.DOWNLOADS_DIR = path / "downloads"
        stub.DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
        return path

    stub.use_workspace = use_workspace
    use_workspace(WORKSPACE)
    return stub


STUDIO = _studio_stub()


def isolated_workspace(case: str) -> Path:
    return BASE / "ws" / re.sub(r"\W", "_", case)


def allowlisted_env(**extra):
    env = {
        "SUBEXTRACT_JOBS_DIR": str(SX_JOBS),
        "AUTODUB_WORKSPACE": str(WORKSPACE),
        "AUTODUB_OUTPUT_DIR": str(OUTPUT_DIR),
        "V1_HANDOFF_ALLOWED_DIRS": "",
    }
    env.update(extra)
    return patch.dict(os.environ, env, clear=False)


def write_video(directory: Path, name: str = "source.mp4") -> Path:
    path = directory / name
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 512)
    return path


def wait_render_queue_idle(timeout=10.0) -> bool:
    with hf._JOBS_LOCK:
        worker = hf._QUEUE_WORKER
    if worker is not None:
        worker.join(timeout)
        return not worker.is_alive()
    return True


def cue_payload(**overrides):
    payload = {
        "stem": "seed video",
        "source_video": "",
        "source_job_id": "sx0001",
        "video_width": 720,
        "video_height": 1280,
        "duration": 6.0,
        "target_lang": "vi",
        "cues": [
            {"start": 0.5, "end": 2.0, "text": "第一句", "trans": "câu một",
             "box": [0.0, 0.68, 1.0, 1.0]},
            {"start": 2.2, "end": 3.5, "text": "第二句", "trans": "câu hai",
             "box": {"x_pct": 0.02, "y_pct": 0.05, "max_x_pct": 0.62, "max_y_pct": 0.17}},
            {"start": 3.6, "end": 5.0, "text": "第三句", "trans": ""},
        ],
    }
    payload.update(overrides)
    return payload


class HelperTests(unittest.TestCase):
    def test_clamp_box_accepts_list_and_dict_and_sorts_edges(self):
        self.assertEqual(hf._clamp_box([0.1, 0.7, 0.9, 0.95]), [0.1, 0.7, 0.9, 0.95])
        self.assertEqual(
            hf._clamp_box({"x_pct": 0.9, "max_x_pct": 0.1, "y_pct": 0.95, "max_y_pct": 0.7}),
            [0.1, 0.7, 0.9, 0.95],
        )

    def test_clamp_box_clamps_out_of_range_and_keeps_min_size(self):
        self.assertEqual(hf._clamp_box([-2.0, 5.0, 9.0, -1.0]), [0.0, 0.0, 1.0, 1.0])
        self.assertEqual(hf._clamp_box([0.5, 0.9, 0.5, 0.9]), [0.5, 0.9, 0.505, 0.905])

    def test_clamp_box_rejects_garbage(self):
        for raw in (None, [0.1, 0.2, 0.3], {"x_pct": 0.1}, "not-a-box", 12, [0.1, None, 0.4, 0.6]):
            self.assertIsNone(hf._clamp_box(raw), raw)

    def test_normalize_cues_renumbers_and_coerces_times(self):
        cues = hf._normalize_cues([
            {"start": -3, "end": 1.0, "text": "  a  "},
            {"start": 5.0, "end": 5.0, "text": "", "trans": "  chỉ có bản dịch  "},
            {"start": 9.0, "end": 8.0, "trans": "dịch", "translation": "bỏ"},
            "rác",
            {"start": 20, "end": 21},
        ])
        self.assertEqual([c["index"] for c in cues], [1, 2, 3])
        self.assertEqual(cues[0]["start"], 0.0)
        self.assertEqual(cues[1]["text"], "")
        self.assertEqual(cues[1]["trans"], "chỉ có bản dịch")
        self.assertGreater(cues[2]["end"], cues[2]["start"])
        self.assertEqual(cues[2]["text"], "")

    def test_normalize_cues_rejects_empty_and_oversize(self):
        with self.assertRaises(HTTPException):
            hf._normalize_cues([])
        with self.assertRaises(HTTPException):
            hf._normalize_cues([{"start": 0, "end": 1, "text": ""}])
        with patch.object(hf, "_MAX_CUES", 2):
            with self.assertRaises(HTTPException):
                hf._normalize_cues([{"start": i, "end": i + 1, "text": "x"} for i in range(3)])

    def test_band_box_and_main_y_prefers_request_then_median(self):
        self.assertEqual(hf._band_box(0.84), [0.04, 0.795, 0.96, 0.885])
        cues = hf._normalize_cues(cue_payload()["cues"])
        self.assertAlmostEqual(hf._main_y_pct(cues, None), 0.84, places=3)
        self.assertEqual(hf._main_y_pct(cues, 0.5), 0.5)
        self.assertEqual(hf._main_y_pct([{"box": None}], "abc"), hf._FALLBACK_MAIN_Y)

    def test_srt_text_uses_studio_timestamp_and_skips_missing_field(self):
        with patch.object(hf, "_wf", lambda: STUDIO):
            cues = hf._normalize_cues(cue_payload()["cues"])
            original = hf._srt_text(cues, "text")
            translated = hf._srt_text(cues, "trans")
        self.assertIn("00:00:00,500 --> 00:00:02,000", original)
        self.assertEqual(original.count("-->"), 3)
        self.assertEqual(translated.count("-->"), 2)
        self.assertNotIn("第三句", translated)

    def test_source_video_must_be_absolute_existing_video_inside_allowlist(self):
        inside = write_video(SX_JOBS, "ok.mp4")
        outside = write_video(BASE, "outside.mp4")
        with allowlisted_env(), patch.object(hf, "_wf", lambda: STUDIO):
            self.assertEqual(hf._resolve_source_video(inside), inside.resolve())
            with self.assertRaises(HTTPException) as ctx:
                hf._resolve_source_video(outside)
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("được phép", str(ctx.exception.detail))
            for raw, code in (("", 400), ("relative/source.mp4", 400),
                              (str(SX_JOBS / "khongco.mp4"), 404), (str(inside.parent), 404)):
                with self.assertRaises(HTTPException) as ctx:
                    hf._resolve_source_video(raw)
                self.assertEqual(ctx.exception.status_code, code, raw)
        outside.unlink(missing_ok=True)

    def test_link_prefers_existing_then_hardlink_then_copy_then_pointer(self):
        source = write_video(SX_JOBS, "video.mp4")
        target = WORKSPACE / "linked.mp4"
        self.assertEqual(hf._link_into_job_dir(source, target), "hardlink")
        self.assertEqual(target.stat().st_size, source.stat().st_size)
        self.assertEqual(hf._link_into_job_dir(source, target), "existing")
        target.unlink()
        with patch("os.link", side_effect=OSError(17, "cross device")):
            self.assertEqual(hf._link_into_job_dir(source, target), "copy")
        target.unlink()
        with patch("os.link", side_effect=OSError(17, "cross device")), \
                patch("disk_guard.ensure_free_space", side_effect=RuntimeError("hết ô")), \
                patch("shutil.copy2") as copied:
            self.assertEqual(hf._link_into_job_dir(source, target), "pointer")
            copied.assert_not_called()
        target.unlink(missing_ok=True)

    def test_attach_geometry_passes_strict_mask_validation(self):
        import srt
        segment = srt.Subtitle(index=1, start=__import__("datetime").timedelta(seconds=1),
                               end=__import__("datetime").timedelta(seconds=3), content="câu một")
        hf._attach_geometry(segment, [0.02, 0.05, 0.62, 0.17], 0.84)
        self.assertTrue(geometry.valid_box(segment.best_block))
        self.assertEqual(segment.ocr_mask_status, "located")
        self.assertEqual(segment.y_pct, 0.05)
        with patch.dict(os.environ, {"V1_STRICT_OCR_GEOMETRY": "1"}):
            geometry.validate_mask_geometry([segment, segment, segment])
        bad = srt.Subtitle(index=2, start=__import__("datetime").timedelta(seconds=3),
                           end=__import__("datetime").timedelta(seconds=5), content="khác")
        hf._attach_geometry(bad, None, 0.84)
        self.assertTrue(geometry.valid_box(bad.best_block))
        self.assertEqual([bad.best_block["y_pct"], bad.best_block["max_y_pct"]], [0.795, 0.885])

    def test_run_propagates_ffmpeg_failure_and_clears_process(self):
        import shutil as _shutil
        if not _shutil.which("ffmpeg"):
            self.skipTest("không có ffmpeg trên PATH")
        hf._register("procjob0001", "seed")
        with self.assertRaises(RuntimeError):
            hf._run(["ffmpeg", "-v", "error", "-i", str(SX_JOBS / "khong-ton-tai.mp4"), "out.wav"],
                    timeout=30, job_id="procjob0001")
        with hf._JOBS_LOCK:
            self.assertIsNone(hf._HANDOFF_JOBS["procjob0001"]["proc"])


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.workspace = STUDIO.use_workspace(isolated_workspace(self.id()))
        self.video = write_video(SX_JOBS, "clip.mp4")
        patcher_allow = allowlisted_env()
        patcher_allow.start()
        self.addCleanup(patcher_allow.stop)
        patcher_wf = patch.object(hf, "_wf", lambda: STUDIO)
        patcher_wf.start()
        self.addCleanup(patcher_wf.stop)

    def test_import_writes_srt_files_and_handoff_metadata(self):
        result = hf._import_job(cue_payload(source_video=str(self.video)))
        self.assertRegex(result["stem"], r"^subextract_[0-9a-f]{32}$")
        job_dir = self.workspace / result["stem"]
        self.assertEqual(Path(result["job_dir"]), job_dir)
        self.assertFalse((self.workspace / "seed video").exists())
        self.assertEqual(result["cue_count"], 3)
        self.assertEqual(result["translated_count"], 2)
        self.assertEqual(result["video_link"], "hardlink")
        self.assertEqual(result["main_y_pct"], 0.84)
        meta = json.loads((job_dir / "handoff.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["source"], "subextract")
        self.assertEqual(meta["source_job_id"], "sx0001")
        self.assertEqual(meta["stem"], result["stem"])
        self.assertEqual(meta["counts"], {"cues": 3, "translated": 2, "with_box": 3})
        self.assertEqual(meta["cues"][1]["box"], [0.02, 0.05, 0.62, 0.17])
        self.assertEqual(meta["cues"][2]["box"], [0.04, 0.795, 0.96, 0.885])
        self.assertEqual((job_dir / f"{result['stem']}.mp4").stat().st_nlink >= 2, True)
        self.assertIn("第一句", (job_dir / "original.srt").read_text(encoding="utf-8"))
        self.assertNotIn("第三句", (job_dir / "translated.srt").read_text(encoding="utf-8"))

    def test_import_probes_video_when_metadata_missing(self):
        with patch.object(hf, "_probe_video", return_value=(1080, 1920, 42.5)):
            result = hf._import_job(cue_payload(source_video=str(self.video),
                                                video_width=0, video_height=0, duration=0))
        self.assertEqual((result["width"], result["height"], result["duration"]), (1080, 1920, 42.5))

    def test_import_rejects_traversal_stem_and_unknown_video(self):
        with self.assertRaises(HTTPException) as ctx:
            hf._import_job(cue_payload(source_video=str(self.video), stem="..\\..\\escape"))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertFalse((BASE / "escape").exists())
        with self.assertRaises(HTTPException) as ctx:
            hf._import_job(cue_payload(source_video=str(BASE / "nope.mp4")))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_import_copies_video_when_hardlink_impossible(self):
        with patch("os.link", side_effect=OSError(17, "cross device")):
            result = hf._import_job(cue_payload(source_video=str(self.video), stem="seed-copy"))
        self.assertEqual(result["video_link"], "copy")
        stem = result["stem"]
        self.assertTrue((self.workspace / stem / f"{stem}.mp4").is_file())

    def test_import_isolates_repeated_basename_without_touching_studio_artifacts(self):
        sibling = SX_JOBS / "other-job"
        sibling.mkdir(exist_ok=True)
        second_video = write_video(sibling, self.video.name)
        second_video.write_bytes(second_video.read_bytes() + b"different content")
        studio_job = self.workspace / self.video.stem
        studio_job.mkdir()
        existing_srt = studio_job / "original.srt"
        existing_srt.write_text("studio artifact", encoding="utf-8")

        with patch.object(STUDIO, "resolve_job_dir", side_effect=AssertionError("legacy lookup")):
            first, second, repeated = (
                hf._import_job(cue_payload(stem=self.video.stem, source_video=str(source),
                                           cues=[{"start": 0, "end": 1, "text": text}]))
                for source, text in [(self.video, "first"), (second_video, "second"),
                                     (self.video, "repeated")]
            )

        self.assertEqual(len({result["stem"] for result in (first, second, repeated)}), 3)
        for result, source, text in [(first, self.video, "first"), (second, second_video, "second"),
                                     (repeated, self.video, "repeated")]:
            self.assertRegex(result["stem"], r"^subextract_[0-9a-f]{32}$")
            job_dir = self.workspace / result["stem"]
            self.assertEqual(Path(result["job_dir"]), job_dir)
            self.assertIn(text, (job_dir / "original.srt").read_text(encoding="utf-8"))
            self.assertEqual(Path(result["video"]).read_bytes(), source.read_bytes())
        self.assertEqual(existing_srt.read_text(encoding="utf-8"), "studio artifact")
        self.assertFalse((studio_job / "handoff.json").exists())


class EndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app = FastAPI()
        app.include_router(hf.router)
        cls.client = TestClient(app)

    def setUp(self):
        self.assertTrue(wait_render_queue_idle())
        self.workspace = STUDIO.use_workspace(isolated_workspace(self.id()))
        with hf._JOBS_LOCK:
            self.assertFalse(hf._RENDER_QUEUE)
            hf._HANDOFF_JOBS.clear()
        self.video = write_video(SX_JOBS, "clip.mp4")
        patcher_allow = allowlisted_env()
        patcher_allow.start()
        self.addCleanup(patcher_allow.stop)
        patcher_wf = patch.object(hf, "_wf", lambda: STUDIO)
        patcher_wf.start()
        self.addCleanup(patcher_wf.stop)
        # Không bao giờ để render thật chạy trong test: chỉ ghi nhận lời gọi.
        calls = []
        self.calls = calls

        def recorder(job_id, stem, payload):
            calls.append({"job_id": job_id, "stem": stem, "payload": payload})
            return {"delivered": str(OUTPUT_DIR / f"Dubbed_{stem}.mp4")}

        patcher_render = patch.object(hf, "_execute_render", side_effect=recorder)
        patcher_render.start()
        self.addCleanup(patcher_render.stop)
        patcher_ownership = patch.object(hf, "_render_ownership", nullcontext)
        self.render_ownership = hf._render_ownership
        patcher_ownership.start()
        self.addCleanup(patcher_ownership.stop)
        self.addCleanup(lambda: self.assertTrue(wait_render_queue_idle()))

    def _import(self, **overrides):
        payload = cue_payload(source_video=str(self.video))
        payload.update(overrides)
        response = self.client.post("/api/handoff/import", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["stem"]

    def _enqueue(self, stem, **overrides):
        response = self.client.post("/api/handoff/render", json={"stem": stem, **overrides})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "queued")
        self.assertEqual(body["stem"], stem)
        self.assertTrue(body["job_id"])
        return body

    def _status(self, job_id):
        response = self.client.get("/api/handoff/status", params={"job_id": job_id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _await_status(self, job_id, wanted, timeout=5.0):
        deadline = time.monotonic() + timeout
        while True:
            body = self._status(job_id)
            if body["status"] in wanted:
                return body
            if time.monotonic() >= deadline:
                self.fail(f"Job {job_id} did not reach {wanted!r}: {body!r}")
            time.sleep(0.02)

    def test_render_requires_import_and_reports_job_id(self):
        missing = self.client.post("/api/handoff/render", json={"stem": "subextract_" + "0" * 32})
        self.assertEqual(missing.status_code, 404)
        imported = self.client.post("/api/handoff/import",
                                    json=cue_payload(source_video=str(self.video)))
        self.assertEqual(imported.status_code, 200)
        started = self.client.post("/api/handoff/render",
                                   json={"stem": imported.json()["stem"], "voice_id": "edge-x"})
        self.assertEqual(started.status_code, 200)
        job_id = started.json()["job_id"]
        body = self._await_status(job_id, {"done", "error", "cancelled"})
        self.assertEqual(body["status"], "done")
        self.assertEqual(body["progress"], 100)
        self.assertNotIn("proc", body)
        self.assertEqual(self.calls[-1]["stem"], imported.json()["stem"])
        self.assertEqual(self.calls[-1]["payload"]["voice_id"], "edge-x")
        self.assertTrue((self.workspace / imported.json()["stem"] / "handoff.json").is_file())

    def test_cancel_stops_worker_and_marks_job_cancelled(self):
        imported = self.client.post("/api/handoff/import",
                                    json=cue_payload(source_video=str(self.video),
                                                     stem="seed-cancel")).json()

        def wait_for_cancel(job_id, stem, payload):
            hf._update(job_id, status="running", progress=30, stage="Đang render...")
            while True:
                hf._check_cancel(job_id)
                time.sleep(0.02)

        with patch.object(hf, "_execute_render", side_effect=wait_for_cancel):
            job_id = self.client.post("/api/handoff/render",
                                      json={"stem": imported["stem"]}).json()["job_id"]
            self.assertEqual(self._await_status(job_id, {"running"})["status"], "running")
            canceled = self.client.post("/api/handoff/cancel", json={"job_id": job_id})
            self.assertEqual(canceled.json()["status"], "cancelling")
            with hf._JOBS_LOCK:
                self.assertTrue(hf._HANDOFF_JOBS[job_id]["cancel_requested"])
            body = self._await_status(job_id, {"cancelled", "error"})
        self.assertEqual(body["status"], "cancelled")
        self.assertIn("bản giao theo yêu cầu", body["stage"])
        self.assertTrue(wait_render_queue_idle())

    def test_status_and_cancel_reject_unknown_job(self):
        self.assertEqual(self.client.get("/api/handoff/status?job_id=khongco").status_code, 404)
        self.assertEqual(self.client.post("/api/handoff/cancel", json={"job_id": "khongco"}).status_code, 404)

    def test_busy_render_queues_in_order_and_cancel_only_removes_target(self):
        stems = [self._import() for _ in range(3)]
        entered = threading.Event()
        release = threading.Event()
        called = []

        def render(job_id, stem, payload):
            called.append(stem)
            if stem == stems[0]:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test did not release first job")
            return {"stem": stem}

        with patch.object(hf, "_execute_render", side_effect=render):
            try:
                first = self._enqueue(stems[0])["job_id"]
                self.assertTrue(entered.wait(3))
                second = self._enqueue(stems[1])["job_id"]
                third = self._enqueue(stems[2])["job_id"]
                self.assertEqual(self._status(first)["status"], "running")
                self.assertEqual(self._status(second)["queue_position"], 1)
                self.assertEqual(self._status(third)["queue_position"], 2)
                with patch.object(hf, "_MAX_PENDING", 2):
                    full = self.client.post("/api/handoff/render", json={"stem": self._import()})
                self.assertEqual(full.status_code, 429)
                duplicate = self.client.post("/api/handoff/render", json={"stem": stems[1]})
                self.assertEqual(duplicate.status_code, 409)
                cancelled = self.client.post("/api/handoff/cancel", json={"job_id": second})
                self.assertEqual(cancelled.json()["status"], "cancelled")
                self.assertEqual(self._status(second)["status"], "cancelled")
                self.assertEqual(self._status(third)["queue_position"], 1)
                self.assertEqual(called, [stems[0]])
            finally:
                release.set()
                self.assertTrue(wait_render_queue_idle())
        self.assertEqual(called, [stems[0], stems[2]])
        self.assertEqual(self._status(third)["status"], "done")
        self.assertNotIn("queue_position", self._status(third))

    def test_worker_waits_for_studio_and_batch_lease(self):
        stem = self._import()
        studio = threading.Semaphore(0)
        unverifiable = threading.Event()
        status_ready = threading.Event()
        lease_attempt = threading.Event()
        batch_released = threading.Event()
        owned = set()

        class Busy(RuntimeError):
            pass

        def claim(job_id, *, exclusive):
            self.assertTrue(exclusive)
            lease_attempt.set()
            if not batch_released.is_set():
                raise Busy()
            self.assertFalse(owned)
            owned.add(job_id)

        def read_status(*, strict):
            from v1_integrity_errors import JobStateReadError
            self.assertTrue(strict)
            if not status_ready.is_set():
                unverifiable.set()
                raise JobStateReadError("Lease owner has not published active status")
            return {"active": False}

        tracker = types.SimpleNamespace(
            _LOCK=threading.Lock(), JobAlreadyRunningError=Busy,
            get_status=read_status,
            _claim_batch_lock_unlocked=claim, release_batch=owned.remove,
        )

        def render(job_id, stem, payload):
            self.assertEqual(owned, {job_id})
            self.assertFalse(studio.acquire(blocking=False))
            return {"stem": stem}

        with patch.dict(sys.modules, {"job_tracker": tracker}), patch.object(
            STUDIO, "_TIMELINE_RENDER_SEM", studio, create=True
        ), patch.object(hf, "_render_ownership", self.render_ownership), patch.object(
            hf, "_execute_render", side_effect=render
        ):
            studio_opened = False
            try:
                job_id = self._enqueue(stem)["job_id"]
                self.assertTrue(unverifiable.wait(3))
                self.assertEqual(self._status(job_id)["queue_position"], 1)
                self.assertFalse(lease_attempt.is_set())
                status_ready.set()
                studio.release()
                studio_opened = True
                self.assertTrue(lease_attempt.wait(3))
                self.assertEqual(self._status(job_id)["status"], "queued")
                batch_released.set()
                self.assertEqual(self._await_status(job_id, {"done", "error"})["status"], "done")
            finally:
                if not studio_opened:
                    studio.release()
                status_ready.set()
                batch_released.set()
                self.assertTrue(wait_render_queue_idle())
        self.assertFalse(owned)
        self.assertTrue(studio.acquire(blocking=False))

    def test_worker_reports_done_and_error_states(self):
        imported = self.client.post("/api/handoff/import",
                                    json=cue_payload(source_video=str(self.video),
                                                     stem="seed-worker")).json()

        def fake_render(job_id, stem, payload):
            hf._update(job_id, status="running", progress=50, stage="Đang render...")
            return {"delivered": str(OUTPUT_DIR / f"Dubbed_{stem}.mp4"), "voiced_count": 2}

        with patch.object(hf, "_execute_render", side_effect=fake_render):
            job_id = self.client.post("/api/handoff/render", json={"stem": imported["stem"]}).json()["job_id"]
            body = self._await_status(job_id, {"done"})
        self.assertEqual(body["status"], "done")
        self.assertEqual(body["progress"], 100)
        self.assertTrue(body["result"]["delivered"].endswith(f"Dubbed_{imported['stem']}.mp4"))
        self.assertTrue(wait_render_queue_idle())

        def boom(job_id, stem, payload):
            raise RuntimeError("FFmpeg lỗi")

        with patch.object(hf, "_execute_render", side_effect=boom):
            job_id = self.client.post("/api/handoff/render", json={"stem": imported["stem"]}).json()["job_id"]
            body = self._await_status(job_id, {"error"})
        self.assertEqual(body["status"], "error")
        self.assertIn("FFmpeg", body["error"])
        self.assertTrue(wait_render_queue_idle())

    def test_info_exposes_temp_workspace_and_defaults(self):
        with patch.object(hf, "_resolve_voice", return_value=("edge", "vi-VN-HoaiMyNeural", "edge/Hoài My")):
            body = self.client.get("/api/handoff/info").json()
        self.assertEqual(Path(body["workspace"]), self.workspace)
        self.assertEqual(Path(body["output_dir"]), OUTPUT_DIR)
        self.assertIn(str(SX_JOBS.resolve()), body["allowed_source_dirs"])
        self.assertEqual(body["defaults"], {"original_volume_db": -14.0, "dubbing_volume_db": 1.0})
        self.assertEqual(body["voice"]["param"], "vi-VN-HoaiMyNeural")

    def test_import_endpoint_rejects_outside_source(self):
        outside = write_video(BASE, "camera.mp4")
        self.addCleanup(outside.unlink, missing_ok=True)
        response = self.client.post("/api/handoff/import", json=cue_payload(source_video=str(outside)))
        self.assertEqual(response.status_code, 400)

    def test_persisted_status_recovers_after_memory_reset_and_marks_interrupted_active(self):
        imported = self.client.post(
            "/api/handoff/import",
            json=cue_payload(source_video=str(self.video), stem="seed-persist"),
        ).json()
        stem = imported["stem"]
        with patch.object(
            hf,
            "_execute_render",
            return_value={"delivered": str(OUTPUT_DIR / f"Dubbed_{stem}.mp4"), "voiced_count": 2},
        ):
            job_id = self._enqueue(stem)["job_id"]
            done_body = self._await_status(job_id, {"done"})
            self.assertEqual(done_body["status"], "done")
            self.assertTrue(wait_render_queue_idle())

        with hf._JOBS_LOCK:
            hf._HANDOFF_JOBS.clear()
        recovered = self._status(job_id)
        self.assertEqual(recovered["status"], "done")
        self.assertEqual(recovered["progress"], 100)

        interrupted_id = "deadbeef1234"
        status_file = self.workspace / stem / "handoff_status.json"
        status_file.write_text(
            json.dumps({
                "job_id": interrupted_id,
                "stem": stem,
                "status": "running",
                "progress": 42,
                "stage": "Đang tạo giọng...",
            }),
            encoding="utf-8",
        )
        recovered_err = self._status(interrupted_id)
        self.assertEqual(recovered_err["status"], "error")
        self.assertIn("khởi động lại", recovered_err["error"])

class RenderPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app = FastAPI()
        app.include_router(hf.router)
        cls.client = TestClient(app)

    def setUp(self):
        self.assertTrue(wait_render_queue_idle())
        self.workspace = STUDIO.use_workspace(isolated_workspace(self.id()))
        with hf._JOBS_LOCK:
            hf._HANDOFF_JOBS.clear()
        self.video = write_video(SX_JOBS, "clip.mp4")
        patcher_allow = allowlisted_env()
        patcher_allow.start()
        self.addCleanup(patcher_allow.stop)
        patcher_wf = patch.object(hf, "_wf", lambda: STUDIO)
        patcher_wf.start()
        self.addCleanup(patcher_wf.stop)

    def test_delivered_filename_and_isolated_render_pipeline(self):
        stem = "subextract_" + "a1b2c3d4" + "0" * 24
        name = hf._delivered_filename(
            stem,
            {"source_filename": r"D:\banve\如何养一只小肥鱼教程:test.mp4"},
            {},
        )
        self.assertEqual(name, "Dubbed_如何养一只小肥鱼教程_test_a1b2c3d4.mp4")
        self.assertEqual(hf._delivered_filename(stem, {}, {}), f"Dubbed_{stem}.mp4")

        imported = self.client.post(
            "/api/handoff/import",
            json={
                "source_video": str(self.video),
                "source_filename": "tutorial_video.mp4",
                "target_lang": "vi",
                "cues": [
                    {"start": 0.0, "end": 1.5, "text": "你好", "trans": "Xin chào", "box": [0.1, 0.78, 0.9, 0.88]},
                    {"start": 1.6, "end": 3.0, "text": "纯中文", "trans": "纯中文", "box": [0.1, 0.78, 0.9, 0.88]},
                ],
            },
        ).json()
        job_stem = imported["stem"]
        job_dir = self.workspace / job_stem
        no_vocals = job_dir / "separated_audio" / "no_vocals.wav"
        mix_calls = []
        tts_calls = []

        def fake_run(cmd, timeout=900, job_id=""):
            Path(cmd[-1]).parent.mkdir(parents=True, exist_ok=True)
            Path(cmd[-1]).write_bytes(b"RIFF" + b"\x00" * 128)

        def fake_sep(wav, sep_dir, *, sep_mode, job_id):
            sep_dir.mkdir(parents=True, exist_ok=True)
            voc = sep_dir / "vocals.wav"
            voc.write_bytes(b"RIFF" + b"\x00" * 64)
            no_vocals.write_bytes(b"RIFF" + b"\x00" * 64)
            return str(voc), str(no_vocals)

        async def fake_tts(segs, out_dir, **kw):
            tts_calls.append(([s.content for s in segs], kw["voice_source"], kw["voice_param"]))
            out = Path(out_dir) / "seg_1.mp3"
            out.write_bytes(b"ID3" + b"\x00" * 128)
            return [{"index": segs[0].index, "path": str(out), "error": None}]

        def fake_mix(bg_wav, dubbing, mixed_path, **kw):
            mix_calls.append((Path(bg_wav), kw["original_volume_db"], kw["dubbing_volume_db"]))
            Path(mixed_path).write_bytes(b"RIFF" + b"\x00" * 256)

        def fake_process_video(video_path, ass_path, mixed_path, out_path, **kw):
            Path(out_path).write_bytes(b"\x00" * 16384)
            return out_path

        job_id = "unitrender01"
        with hf._JOBS_LOCK:
            hf._register_locked(job_id, job_stem)

        import ai.v1_voice_isolated as iso_mod
        import v1_gpu_gatekeeper as gate_mod
        import video_utils as vu_mod

        with patch.object(hf, "_run", side_effect=fake_run), patch.object(
            hf, "_has_audio_stream", return_value=True
        ), patch.object(
            hf, "_probe_video", return_value=(1080, 1920, 4.0)
        ), patch.object(
            hf, "_run_vocal_separation", side_effect=fake_sep
        ), patch.object(
            hf, "_check_residual_speech", return_value=False
        ), patch.object(
            hf, "_resolve_voice", return_value=("vieneu", "Chi Mai", "VieNeu / Chí Mai")
        ), patch.object(
            hf, "_load_audio_settings",
            return_value={
                "bgm_volume_db": -2.0,
                "dubbing_volume_db": 1.0,
                "separation_mode": "roformer",
                "ducking_mode": "soft",
                "script_mode": "default",
            },
        ), patch.object(
            iso_mod, "generate_dubbing_audio_isolated", side_effect=fake_tts
        ), patch.object(
            vu_mod, "mix_audio_pydub", side_effect=fake_mix
        ), patch.object(
            vu_mod, "process_video", side_effect=fake_process_video
        ), patch.object(
            gate_mod, "gpu_gatekeeper", side_effect=lambda *a, **k: nullcontext()
        ):
            res = hf._execute_render(
                job_id,
                job_stem,
                {"stem": job_stem, "voice_id": "vieneu:Chi Mai", "audio_filter_mode": "roformer"},
            )
            mute_res = hf._execute_render(
                job_id,
                job_stem,
                {"stem": job_stem, "voice_id": "vieneu:Chi Mai", "audio_filter_mode": "mute"},
            )

        self.assertEqual(tts_calls[0][0], ["Xin chào"])
        self.assertEqual(tts_calls[0][1], "vieneu")
        self.assertEqual(mix_calls[0], (no_vocals, -2.0, 1.0))
        self.assertTrue(mix_calls[1][0].name == "bgm_muted.wav")
        self.assertEqual(mix_calls[1][1], -60.0)
        self.assertTrue(res["separation_applied"])
        self.assertEqual(res["voiced_count"], 1)
        self.assertEqual(res["studio_url"], f"/quy-trinh?stem={job_stem}")
        self.assertTrue(res["output_name"].startswith("Dubbed_tutorial_video_"))
        self.assertTrue(Path(mute_res["delivered"]).is_file())


class WorkflowStudioHandoffTests(unittest.TestCase):
    def test_studio_discovers_streams_builds_ass_and_blocks_active_handoff(self):
        import workflow_api as wf

        with tempfile.TemporaryDirectory(prefix="wf-sx-studio-") as tmp_dir:
            tmp_root = Path(tmp_dir).resolve()
            ws = tmp_root / "workspace"
            inp = tmp_root / "input"
            out = tmp_root / "output"
            dl = tmp_root / "downloads"
            sx_root = tmp_root / "subextract_jobs"
            outside = tmp_root / "outside_secret.mp4"
            for d in (ws, inp, out, dl, sx_root):
                d.mkdir(parents=True, exist_ok=True)
            outside.write_bytes(b"\x00" * 2048)

            stem_ptr = "subextract_" + ("a1" * 16)
            stem_link = "subextract_" + ("b2" * 16)
            job_ptr = ws / stem_ptr
            job_link = ws / stem_link
            job_ptr.mkdir(parents=True, exist_ok=True)
            job_link.mkdir(parents=True, exist_ok=True)

            ptr_video = sx_root / "job_ptr" / "source.mp4"
            ptr_video.parent.mkdir(parents=True, exist_ok=True)
            ptr_video.write_bytes(b"\x00" * 2048)
            link_video = job_link / f"{stem_link}.mp4"
            link_video.write_bytes(b"\x00" * 2048)

            cues = [
                {
                    "index": 1,
                    "start": 0.2,
                    "end": 1.6,
                    "text": "你好",
                    "trans": "Xin chào gốc",
                    "box": [0.15, 0.78, 0.85, 0.90],
                }
            ]
            (job_ptr / "handoff.json").write_text(
                json.dumps(
                    {
                        "source_filename": "demo_clip.mp4",
                        "video": str(ptr_video),
                        "video_original": str(ptr_video),
                        "width": 1080,
                        "height": 1920,
                        "main_y_pct": 0.84,
                        "cues": cues,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (job_ptr / "original.srt").write_text(
                "1\n00:00:00,200 --> 00:00:01,600\n你好\n",
                encoding="utf-8",
            )
            (job_ptr / "translated.srt").write_text(
                "1\n00:00:00,200 --> 00:00:01,600\nXin chào đã sửa\n",
                encoding="utf-8",
            )

            delivered_name = f"Dubbed_demo_clip_{stem_ptr[len('subextract_'):][:8]}.mp4"
            delivered_path = out / delivered_name
            delivered_path.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 16384)
            (job_ptr / "handoff_result.json").write_text(
                json.dumps({"output_name": delivered_name, "delivered": str(delivered_path)}),
                encoding="utf-8",
            )

            (job_link / "handoff.json").write_text(
                json.dumps(
                    {
                        "source_filename": "linked_clip.mp4",
                        "video": str(link_video),
                        "width": 1080,
                        "height": 1920,
                        "main_y_pct": 0.84,
                        "cues": cues,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            with patch.object(wf, "WORKSPACE", ws), patch.object(wf, "INPUT_DIR", inp), patch.object(
                wf, "OUTPUT_DIR", out
            ), patch.object(wf, "DOWNLOADS_DIR", dl), patch.object(
                wf, "_delivered_output_dirs", return_value=[out]
            ), patch.dict(
                os.environ, {"SUBEXTRACT_JOBS_DIR": str(sx_root)}
            ):
                self.assertTrue(wf.is_safe_stream_path(ptr_video))
                self.assertFalse(wf.is_safe_stream_path(outside))

                items = {v["stem"]: v for v in wf._collect_workflow_videos()}
                self.assertIn(stem_ptr, items)
                self.assertIn(stem_link, items)
                self.assertEqual(items[stem_ptr]["source"], "subextract")
                self.assertEqual(items[stem_ptr]["filename"], "demo_clip.mp4")
                self.assertTrue(items[stem_ptr]["is_subextract"])

                self.assertEqual(wf._find_raw_video_for_stem(stem_ptr, job_dir=job_ptr), ptr_video)
                self.assertEqual(wf._find_video_for_stem(stem_ptr, video_version="raw"), ptr_video)
                self.assertEqual(wf._find_delivered_dubbed_video(stem_ptr, defer=True), delivered_path)

                (job_ptr / "handoff_result.json").unlink()
                self.assertEqual(wf._find_delivered_dubbed_video(stem_ptr, defer=True), delivered_path)

                blur_ass = wf.build_custom_ass_file(
                    job_ptr,
                    {"sub_cover_style": "localized_blur", "sub_blur_radius": 18},
                    tw=1080,
                    th=1920,
                )
                self.assertIsNotNone(blur_ass)
                self.assertTrue((job_ptr / "blur_source.ass").is_file())
                self.assertIn("Xin chào đã sửa", blur_ass.read_text(encoding="utf-8"))

                (job_ptr / "blur_source.ass").unlink()
                solid_ass = wf.build_custom_ass_file(
                    job_ptr,
                    {"sub_cover_style": "solid_box"},
                    tw=1080,
                    th=1920,
                )
                self.assertIsNotNone(solid_ass)
                self.assertTrue(solid_ass.is_file())

                with patch.object(hf, "is_stem_active", return_value=True):
                    with self.assertRaises(HTTPException) as ctx:
                        wf._assert_stem_not_in_active_pipeline(stem_ptr)
                    self.assertEqual(ctx.exception.status_code, 409)
                with patch.object(hf, "is_stem_active", return_value=False):
                    wf._assert_stem_not_in_active_pipeline(stem_ptr)


class SourceSafetyTests(unittest.TestCase):
    def test_router_is_mounted_without_touching_orchestrator(self):
        source = (ROOT / "backend" / "main.py").read_text(encoding="utf-8-sig")
        self.assertIn("from handoff_api import router as handoff_router", source)
        self.assertIn("app.include_router(handoff_router)", source)
        orchestrator = (ROOT / "backend" / "v1_orchestrator.py").read_text(encoding="utf-8-sig")
        self.assertNotIn("handoff", orchestrator)


if __name__ == "__main__":
    unittest.main(verbosity=2)
