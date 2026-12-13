"""Test API lưu/đọc project.json timeline (P6.1: autosave + khôi phục sau crash)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BASE_DIR = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BASE_DIR))

import workflow_api
import main as main_app
from main import app
from fastapi.testclient import TestClient


class TestTimelineProjectApi(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name)
        patcher = patch.object(workflow_api, "WORKSPACE", self.workspace)
        patcher.start()
        self.addCleanup(patcher.stop)
        # POST qua middleware kiểm soát token (giống test_dashboard_hardening)
        self.client = TestClient(app, headers={"X-Local-Control-Token": main_app.LOCAL_TOKEN})

    def test_get_missing_returns_exists_false(self):
        res = self.client.get("/api/workflow/timeline/project", params={"stem": "chua_co"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["exists"], False)

    def test_concurrent_tab_cannot_overwrite_newer_autosave(self):
        url = "/api/workflow/timeline/project"
        params = {"stem": "same", "source_version": "raw"}
        def save(clip, revision):
            project = {"tracks": [{"type": "video", "clips": [{"id": clip, "start": 0, "end": 2}]}]}
            return self.client.post(url, json={**params, "project": project, "expected_revision": revision})

        first = save("first", "").json()
        base = self.client.get(url, params=params).json()["revision"]
        self.assertEqual(base, first["revision"])
        second = save("second", base)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(save("stale", base).status_code, 409)
        self.assertEqual(save("stale", "").status_code, 409)
        latest = self.client.get(url, params=params).json()
        self.assertEqual(latest["revision"], second.json()["revision"])
        self.assertEqual(latest["project"]["tracks"][0]["clips"][0]["id"], "second")

    def test_save_and_roundtrip_with_stem_containing_space(self):
        project = {
            "version": 1,
            "fps": 30,
            "canvas": {"w": 1080, "h": 1920},
            "tracks": [{
                "id": "v1", "type": "video",
                "clips": [{"id": "c1", "start": 0.0, "end": 5.0, "at": 0.0, "speed": 2}],
            }],
        }
        res = self.client.post(
            "/api/workflow/timeline/project",
            json={"stem": "vid one", "project": project},
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["saved"])
        self.assertTrue(body["saved_at"])
        self.assertEqual(Path(body["path"]), self.workspace / "vid one" / "project.json")

        saved = json.loads((self.workspace / "vid one" / "project.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["tracks"][0]["clips"][0]["speed"], 2)
        self.assertEqual(saved["stem"], "vid one")

        res2 = self.client.get("/api/workflow/timeline/project", params={"stem": "vid one"})
        self.assertEqual(res2.status_code, 200)
        data = res2.json()
        self.assertEqual(data["exists"], True)
        self.assertEqual(data["project"]["tracks"][0]["clips"][0]["id"], "c1")

    def test_legacy_clean_dir_still_readable_and_writable(self):
        # Studio cũ chỉ tạo workspace/<artifact_stem>; chưa có thư mục pipeline
        legacy_dir = self.workspace / "vid_one"
        legacy_dir.mkdir()
        legacy_project = {"version": 1, "tracks": [{"id": "v1", "type": "video", "clips": [{"id": "old", "start": 0, "end": 2}]}]}
        (legacy_dir / "project.json").write_text(json.dumps(legacy_project), encoding="utf-8")

        res = self.client.get("/api/workflow/timeline/project", params={"stem": "vid one"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["project"]["tracks"][0]["clips"][0]["id"], "old")

        project = {"version": 1, "tracks": [{"id": "v1", "type": "video", "clips": [{"id": "c9", "start": 0, "end": 3}]}]}
        res2 = self.client.post("/api/workflow/timeline/project", json={"stem": "vid one", "project": project})
        self.assertEqual(res2.status_code, 200)
        saved = json.loads((legacy_dir / "project.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["tracks"][0]["clips"][0]["id"], "c9")
        self.assertFalse((self.workspace / "vid one").exists())

    def test_save_and_get_reject_traversal_stem(self):
        project = {"version": 1, "tracks": [{"id": "v1", "clips": [{"id": "c1", "start": 0, "end": 1}]}]}
        res = self.client.post(
            "/api/workflow/timeline/project",
            json={"stem": "../evil", "project": project},
        )
        self.assertEqual(res.status_code, 400)
        res2 = self.client.get("/api/workflow/timeline/project", params={"stem": "../evil"})
        self.assertEqual(res2.status_code, 400)
        self.assertFalse((self.workspace.parent / "evil" / "project.json").exists())

    def test_save_is_atomic_no_tmp_file_left(self):
        project = {"version": 1, "tracks": [{"id": "v1", "clips": [{"id": "c1", "start": 0, "end": 1}]}]}
        res = self.client.post("/api/workflow/timeline/project", json={"stem": "atom", "project": project})
        self.assertEqual(res.status_code, 200)
        self.assertFalse((self.workspace / "atom" / "project.json.tmp").exists())
        self.assertTrue((self.workspace / "atom" / "project.json").is_file())

    def test_save_rejects_invalid_payload(self):
        res = self.client.post("/api/workflow/timeline/project", json={"stem": "x", "project": {"foo": 1}})
        self.assertEqual(res.status_code, 400)
        res2 = self.client.post("/api/workflow/timeline/project", json={"stem": "", "project": {"tracks": [1]}})
        self.assertEqual(res2.status_code, 400)

    def test_get_corrupt_json_returns_exists_false(self):
        d = self.workspace / "broken"
        d.mkdir()
        (d / "project.json").write_text("{khong phai json", encoding="utf-8")
        res = self.client.get("/api/workflow/timeline/project", params={"stem": "broken"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["exists"], False)


if __name__ == "__main__":
    unittest.main()
