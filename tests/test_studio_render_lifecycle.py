"""Regression tests for Studio timeline validation, publication, and cancel races."""
import asyncio
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

BASE_DIR = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BASE_DIR))

import workflow_api as wf  # noqa: E402


def _probe(duration=5.0):
    return subprocess.CompletedProcess(
        ["ffprobe"], 0,
        json.dumps({
            "streams": [{"codec_type": "video", "width": 1280, "height": 720}],
            "format": {"duration": str(duration)},
        }),
        "",
    )


class TestTimelineClipValidation(unittest.TestCase):
    def test_nan_clip_effect_is_rejected_before_ffmpeg(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "source.mp4"
            source.write_bytes(b"source")
            with patch.object(wf.subprocess, "run", return_value=_probe()), \
                 patch.object(wf, "_run_ffmpeg_ctl") as render:
                with self.assertRaisesRegex(ValueError, "hữu hạn"):
                    wf._apply_timeline_edits_file(
                        source, [{"start": 0, "end": 2, "volume": float("nan")}],
                        Path(td) / "final.mp4",
                    )
            render.assert_not_called()

    def test_empty_out_of_source_clips_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "source.mp4"
            source.write_bytes(b"source")
            with patch.object(wf.subprocess, "run", return_value=_probe(4)), \
                 patch.object(wf, "_run_ffmpeg_ctl") as render:
                with self.assertRaisesRegex(ValueError, "Không có đoạn clip"):
                    wf._apply_timeline_edits_file(
                        source, [{"start": 4, "end": 10}], Path(td) / "final.mp4",
                    )
            render.assert_not_called()

    def test_source_end_is_clamped_and_repeated_renders_preserve_raw_video(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "raw.mp4"
            output = root / "final.mp4"
            original = b"original raw video bytes" * 128
            source.write_bytes(original)
            commands = []

            def fake_ffmpeg(cmd, job_ctl=None, timeout=900):
                commands.append(cmd)
                Path(cmd[-1]).write_bytes(b"rendered video" * 256)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(wf.subprocess, "run", return_value=_probe(4)), \
                 patch.object(wf, "_run_ffmpeg_ctl", side_effect=fake_ffmpeg):
                for _ in range(2):
                    self.assertTrue(wf._apply_timeline_edits_file(
                        source, [{"start": 1, "end": 9}], output,
                    ))

            self.assertEqual(source.read_bytes(), original)
            self.assertTrue(output.is_file())
            self.assertEqual(len(commands), 2)
            for cmd in commands:
                graph = cmd[cmd.index("-filter_complex") + 1]
                self.assertIn("trim=start=1.000:end=4.000", graph)

    def test_atomic_publish_failure_keeps_previous_final_and_staging_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "source.mp4"
            output = root / "final.mp4"
            prior = b"last known good output" * 128
            source.write_bytes(b"source")
            output.write_bytes(prior)

            def fake_ffmpeg(cmd, job_ctl=None, timeout=900):
                Path(cmd[-1]).write_bytes(b"new staged render" * 256)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(wf.subprocess, "run", return_value=_probe()), \
                 patch.object(wf, "_run_ffmpeg_ctl", side_effect=fake_ffmpeg), \
                 patch.object(wf, "atomic_replace_file", side_effect=OSError("locked")):
                self.assertFalse(wf._apply_timeline_edits_file(
                    source, [{"start": 0, "end": 3}], output,
                ))

            self.assertEqual(output.read_bytes(), prior)
            self.assertTrue((root / "_temp_edit_final.mp4").is_file())


class TestTimelineRenderCancellation(unittest.TestCase):
    def test_worker_does_not_restart_cancelled_job_before_init(self):
        job = {
            "status": "cancelled", "cancel_requested": True,
            "stem": "already-cancelled", "created_at": time.time(),
        }
        active = {"already-cancelled": "queued-id"}
        with patch.object(wf, "_TIMELINE_RENDER_JOBS", {"queued-id": job}), \
             patch.object(wf, "_TIMELINE_RENDER_ACTIVE_STEMS", active), \
             patch.object(wf, "_execute_apply_edits") as execute:
            wf._timeline_render_worker("queued-id", {"stem": "already-cancelled", "clips": [{"start": 0, "end": 1}]})

        self.assertEqual(job["status"], "cancelled")
        execute.assert_not_called()
        self.assertNotIn("already-cancelled", active)

    def test_cancel_kills_process_registered_by_ffmpeg_runner(self):
        killed = threading.Event()
        waiting_for_cancel = threading.Event()

        class _Stderr:
            def __iter__(self):
                waiting_for_cancel.set()
                killed.wait(timeout=2)
                return iter(())

        class _Process:
            def __init__(self):
                self.stderr = _Stderr()
                self.returncode = None
                self.kill_calls = 0

            def kill(self):
                self.kill_calls += 1
                self.returncode = -9
                killed.set()

            def wait(self, timeout=None):
                if not killed.is_set():
                    self.returncode = 0
                return self.returncode

        proc = _Process()
        job_lock = threading.RLock()
        ctl = {"cancelled": False, "proc": None, "total_dur": 1, "_lock": job_lock}
        job = {"status": "running", "job_ctl": ctl, "_lock": job_lock, "stem": "race"}
        result = {}

        with patch.object(wf, "_TIMELINE_RENDER_JOBS", {"race-id": job}), \
             patch.object(wf.subprocess, "Popen", return_value=proc):
            thread = threading.Thread(
                target=lambda: result.setdefault("ffmpeg", wf._run_ffmpeg_ctl(["ffmpeg"], ctl)),
                daemon=True,
            )
            thread.start()
            self.assertTrue(waiting_for_cancel.wait(timeout=2), "runner did not start reading stderr")
            response = asyncio.run(wf.api_timeline_render_cancel({"job_id": "race-id"}))
            thread.join(timeout=2)

        self.assertFalse(thread.is_alive())
        self.assertTrue(response["cancelled"])
        self.assertEqual(proc.kill_calls, 1)
        self.assertEqual(result["ffmpeg"].returncode, 99)
        self.assertIs(ctl["proc"], proc)

    def test_cancel_of_completed_job_is_idempotent_and_does_not_mutate_status(self):
        job = {"status": "done", "stem": "done", "_lock": threading.RLock()}
        with patch.object(wf, "_TIMELINE_RENDER_JOBS", {"done-id": job}):
            response = asyncio.run(wf.api_timeline_render_cancel({"job_id": "done-id"}))
        self.assertFalse(response["cancelled"])
        self.assertEqual(job["status"], "done")

    def test_async_render_rejects_duplicate_stem_until_cancelled_queue_releases_it(self):
        jobs, active = {}, {}
        class _Thread:
            def __init__(self, target, args, daemon):
                self.target, self.args = target, args
            def start(self):
                pass

        with patch.object(wf, "_TIMELINE_RENDER_JOBS", jobs), \
             patch.object(wf, "_TIMELINE_RENDER_ACTIVE_STEMS", active), \
             patch.object(wf, "_TIMELINE_RENDER_LOCK", threading.Lock()), \
             patch.object(wf.threading, "Thread", _Thread):
            first = asyncio.run(wf.api_apply_timeline_edits_async({
                "stem": "same-stem", "clips": [{"start": 0, "end": 1}],
            }))
            with self.assertRaises(wf.HTTPException) as caught:
                asyncio.run(wf.api_apply_timeline_edits_async({
                    "stem": "same-stem", "clips": [{"start": 0, "end": 1}],
                }))
            self.assertEqual(caught.exception.status_code, 409)
            asyncio.run(wf.api_timeline_render_cancel({"job_id": first["job_id"]}))
            self.assertNotIn("same-stem", active)
            second = asyncio.run(wf.api_apply_timeline_edits_async({
                "stem": "same-stem", "clips": [{"start": 0, "end": 1}],
            }))
            self.assertNotEqual(first["job_id"], second["job_id"])


if __name__ == "__main__":
    unittest.main()
