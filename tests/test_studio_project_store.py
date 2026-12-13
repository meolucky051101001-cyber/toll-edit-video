"""Focused tests for Studio project durability and source isolation."""
import json
import math
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BASE_DIR))

from studio_project_store import (  # noqa: E402
    ProjectValidationError,
    load_project,
    save_project,
    validate_project,
)


def project(marker="one"):
    return {
        "version": 1,
        "fps": 30,
        "canvas": {"w": 1080, "h": 1920},
        "tracks": [
            {
                "id": "v1",
                "type": "video",
                "clips": [{"id": marker, "start": 0.0, "end": 2.0, "at": 0.0, "speed": 1}],
            },
            {"id": "t1", "type": "text", "clips": []},
        ],
    }


class TestStudioProjectStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.job = Path(self.tmp.name) / "same-stem"

    def test_atomic_save_backup_and_malformed_recovery(self):
        save_project(self.job, project("first"), stem="same-stem", saved_at="2026-01-01T00:00:00")
        save_project(self.job, project("second"), stem="same-stem", saved_at="2026-01-01T00:00:01")
        self.assertEqual(load_project(self.job)["tracks"][0]["clips"][0]["id"], "second")
        backup = self.job / "project.json.bak"
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8"))["tracks"][0]["clips"][0]["id"], "first")
        (self.job / "project.json").write_text("{broken", encoding="utf-8")
        recovered = load_project(self.job)
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered["tracks"][0]["clips"][0]["id"], "first")

    def test_invalid_save_does_not_overwrite_last_good(self):
        save_project(self.job, project("good"), stem="same-stem")
        with self.assertRaises(ProjectValidationError):
            save_project(self.job, {"tracks": [{"id": "v1", "clips": [{"start": math.nan}]}]}, stem="same-stem")
        self.assertEqual(load_project(self.job)["tracks"][0]["clips"][0]["id"], "good")

    def test_finite_timing_size_and_metadata_timestamp(self):
        payload = project("metadata")
        payload["created_at_ms"] = 1_800_000_000_000
        payload["asset_blob"] = "x" * 1024
        validate_project(payload)
        for bad in (math.nan, math.inf, -math.inf):
            broken = project("bad")
            broken["tracks"][0]["clips"][0]["start"] = bad
            with self.assertRaises(ProjectValidationError):
                validate_project(broken)
        oversized = project("large")
        oversized["asset_blob"] = "x" * 1024
        with self.assertRaises(ProjectValidationError):
            validate_project(oversized, max_bytes=512)

    def test_raw_final_and_input_projects_are_isolated(self):
        save_project(self.job, project("raw"), stem="same-stem", source_version="raw")
        save_project(self.job, project("final"), stem="same-stem", source_version="final")
        self.assertEqual((self.job / "project.raw.json").is_file(), True)
        self.assertEqual((self.job / "project.final.json").is_file(), True)
        self.assertEqual(load_project(self.job, source_version="raw")["tracks"][0]["clips"][0]["id"], "raw")
        self.assertEqual(load_project(self.job, source_version="final")["tracks"][0]["clips"][0]["id"], "final")
        save_project(self.job, project("input"), stem="same-stem", source_version="input")
        self.assertEqual(load_project(self.job, source_version="input")["tracks"][0]["clips"][0]["id"], "input")
        self.assertEqual(load_project(self.job, source_version="final")["tracks"][0]["clips"][0]["id"], "final")

    def test_input_alias_is_canonical_raw_for_browser_restore(self):
        save_project(self.job, project("alias"), source_version="input")
        restored = load_project(self.job, source_version="raw")
        self.assertEqual(restored["source_version"], "raw")
        self.assertEqual(restored["tracks"][0]["clips"][0]["id"], "alias")

    def test_source_duration_survives_save_load_and_invalid_save(self):
        save_project(self.job, project("raw"), source_version="raw", source_duration=60.0)
        save_project(self.job, project("final"), source_version="final", source_duration=30.0)
        self.assertEqual(load_project(self.job, source_version="raw")["source_duration"], 60.0)
        self.assertEqual(load_project(self.job, source_version="final")["source_duration"], 30.0)
        for duration in (True, -1, 0, math.nan, math.inf, "60"):
            with self.assertRaises(ProjectValidationError):
                save_project(self.job, project("bad"), source_version="raw", source_duration=duration)
        self.assertEqual(load_project(self.job, source_version="raw")["source_duration"], 60.0)

    def test_normal_media_asset_project_over_four_mib_is_supported(self):
        payload = project("music")
        payload["tracks"].append({"id": "a1", "type": "audio", "clips": [{
            "id": "music", "at": 0, "dur": 2,
            "dataUrl": "data:audio/mpeg;base64," + "A" * (5 * 1024 * 1024),
        }]})
        save_project(self.job, payload, source_version="raw")
        restored = load_project(self.job, source_version="raw")
        self.assertEqual(len(restored["tracks"][-1]["clips"][0]["dataUrl"]), 5 * 1024 * 1024 + 23)

    def test_malformed_clip_never_overwrites_saved_draft(self):
        save_project(self.job, project("good"), source_version="raw")
        for bad_clip in ("broken", {"start": "0", "end": 2}, {"start": 2, "end": 1}, {"at": True}):
            payload = project("bad")
            payload["tracks"][0]["clips"] = [bad_clip]
            with self.assertRaises(ProjectValidationError):
                save_project(self.job, payload, source_version="raw")
        self.assertEqual(load_project(self.job, source_version="raw")["tracks"][0]["clips"][0]["id"], "good")

    def test_concurrent_writes_leave_valid_json_and_no_temps(self):
        def save(i):
            return save_project(self.job, project(str(i)), stem="same-stem")["saved_at"]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(save, range(24)))
        data = load_project(self.job)
        self.assertIn(data["tracks"][0]["clips"][0]["id"], {str(i) for i in range(24)})
        self.assertEqual(list(self.job.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
