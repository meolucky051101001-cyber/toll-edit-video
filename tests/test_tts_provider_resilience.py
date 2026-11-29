import json
import re
import sys
import tempfile
import types
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from backend.ai import v1_auto_voice, vieneu_tts_service, voice_cloning
import voice_selection

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
ENGINE_VIENEU_VOICES = (
    "Adam bựa", "Trúc Ly", "Thiện Minh", "Mai Anh", "Hải Đăng", "Thùy Dung",
    "Thiền Tâm Đức", "Ngọc Huyền", "Quang Sơn", "Ngọc Trân", "Minh Đức", "Phạm Tuyên",
    "Thái Sơn", "Xuân Vĩnh", "Thanh Bình", "Ngọc Linh", "Đoan Trang", "Thục Đoan",
    "Minh Triết", "Mỹ Duyên", "Quỳnh Anh", "Đức Trí", "Kim Thanh", "Adam", "Quốc Tuấn",
)


class EdgeTTSRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_transient_failures_are_retried_with_a_fresh_client(self):
        attempts = []

        class FakeCommunicate:
            def __init__(self, *_args, **_kwargs):
                pass

            async def save(self, output_path):
                attempts.append(output_path)
                if len(attempts) < 3:
                    raise RuntimeError("temporary provider failure")
                Path(output_path).write_bytes(b"a" * 256)

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            voice_cloning.edge_tts, "Communicate", FakeCommunicate
        ):
            output = Path(directory) / "speech.mp3"
            await voice_cloning.generate_tts_edge(
                "Xin chao", str(output), attempts=3, retry_delays=(0, 0)
            )

        self.assertEqual(len(attempts), 3)

    async def test_terminal_failure_removes_partial_audio(self):
        class FailingCommunicate:
            def __init__(self, *_args, **_kwargs):
                pass

            async def save(self, output_path):
                Path(output_path).write_bytes(b"partial")
                raise RuntimeError("offline")

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            voice_cloning.edge_tts, "Communicate", FailingCommunicate
        ):
            output = Path(directory) / "speech.mp3"
            with self.assertRaisesRegex(RuntimeError, "failed after 2 attempts"):
                await voice_cloning.generate_tts_edge(
                    "Xin chao", str(output), attempts=2, retry_delays=(0,)
                )
            self.assertFalse(output.exists())


class CapCutTTSRetryTests(unittest.TestCase):
    def test_transient_task_failure_is_retried(self):
        calls = []

        def fake_once(*_args, **_kwargs):
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("temporary CapCut failure")
            return True

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            voice_cloning, "_run_capcut_tts_once", side_effect=fake_once
        ):
            result = voice_cloning._run_capcut_tts(
                "Xin chao",
                str(Path(directory) / "speech.mp3"),
                attempts=3,
                retry_delays=(0, 0),
            )

        self.assertTrue(result)
        self.assertEqual(len(calls), 3)

    def test_capcut_rate_limit_3100_continues_polling_same_task(self):
        clock = [0.0]
        client = mock.Mock()
        client.create_tts_task.return_value = {"ret": "0", "data": {"tasks": [{"id": "t1", "token": "tok"}]}}
        client.query_tts_task.side_effect = [
            {"ret": "3100", "errmsg": "task rate limit", "data": {}},
            {"ret": "0", "data": {"tasks": [{"status": "queueing"}]}},
            {
                "ret": "0",
                "data": {
                    "tasks": [
                        {
                            "status": "succeed",
                            "payload": json.dumps({"audio_subtitles": [{"speech_url": "https://example.test/a.mp3"}]}),
                        }
                    ]
                },
            },
        ]
        resp = mock.Mock()
        resp.content = b"x" * 256
        client.session.get.return_value = resp
        module = types.SimpleNamespace(CapCutClient=lambda: client)

        def sleep(seconds):
            clock[0] += seconds

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            sys.modules, {"capcut_tts_api": module}
        ), mock.patch.object(voice_cloning, "_shared_capcut_client", None), mock.patch(
            "time.monotonic", side_effect=lambda: clock[0]
        ), mock.patch("time.sleep", side_effect=sleep):
            out = Path(directory) / "speech.mp3"
            ok = voice_cloning._run_capcut_tts_once("Xin chao", str(out), poll_interval=1.0)
            self.assertTrue(ok)
            self.assertEqual(out.read_bytes(), b"x" * 256)

        self.assertEqual(client.create_tts_task.call_count, 1)
        self.assertEqual(client.query_tts_task.call_count, 3)


class VieNeuFallbackAndSnapshotTests(unittest.TestCase):
    def test_haidang_and_trucly_fallback_to_capcut_mai(self):
        called_voices = []

        def fake_capcut(_text, output_path, voice="BV562_streaming"):
            called_voices.append(voice)
            Path(output_path).write_bytes(b"m" * 256)
            return True

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            vieneu_tts_service, "is_vieneu_package_available", return_value=False
        ), mock.patch.object(voice_cloning, "_run_capcut_tts", side_effect=fake_capcut):
            for voice in ("Hải Đăng", "Trúc Ly", "vieneu-haidang", "vieneu-trucly"):
                out = Path(directory) / f"{len(called_voices)}.mp3"
                vieneu_tts_service.generate_tts_vieneu_sync("Xin chào", out, voice=voice)

        self.assertEqual(called_voices, ["BV562_streaming"] * 4)

    def test_locked_voice_keeps_vieneu_snapshot_only_when_runtime_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            lock_path = Path(directory) / v1_auto_voice.VOICE_LOCK_FILENAME
            lock_path.write_text(
                json.dumps(
                    {
                        "voice_id": "vieneu-trucly",
                        "voice_source": "vieneu",
                        "voice_param": "Trúc Ly",
                        "voice_mode": "auto",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(vieneu_tts_service, "is_vieneu_package_available", return_value=True):
                kept = v1_auto_voice.get_locked_voice(directory)
            self.assertIsNotNone(kept)
            self.assertEqual(kept["voice_id"], "vieneu-trucly")

            with mock.patch.object(vieneu_tts_service, "is_vieneu_package_available", return_value=False):
                dropped = v1_auto_voice.get_locked_voice(directory)
            self.assertIsNone(dropped)


class VieNeuVoiceCatalogTests(unittest.TestCase):
    @staticmethod
    def _default_vieneu():
        return [v for v in voice_selection.DEFAULT_CATALOG if v["source"] == "vieneu"]

    def test_default_catalog_lists_every_engine_voice_once(self):
        self.assertCountEqual([v["param"] for v in self._default_vieneu()], ENGINE_VIENEU_VOICES)
        ids = [v["id"] for v in voice_selection.DEFAULT_CATALOG]
        self.assertEqual(len(ids), len(set(ids)))

    def test_curated_voices_match_default_catalog(self):
        curated = {v["id"]: v["param"] for v in vieneu_tts_service.VIENEU_CURATED_VOICES}
        default = {v["id"]: v["param"] for v in self._default_vieneu()}
        self.assertEqual(curated, default)

    def test_every_voice_falls_back_to_capcut_mai(self):
        self.assertEqual(vieneu_tts_service.CAPCUT_BACKUP_VOICE, "BV562_streaming")
        for voice in vieneu_tts_service.VIENEU_CURATED_VOICES:
            with self.subTest(voice=voice["id"]):
                self.assertEqual(voice["fallback_capcut"], "BV562_streaming")

    def test_metadata_lookup_resolves_each_voice_exactly(self):
        for voice in vieneu_tts_service.VIENEU_CURATED_VOICES:
            with self.subTest(voice=voice["id"]):
                for key in (voice["id"], voice["param"]):
                    self.assertEqual(vieneu_tts_service.get_vieneu_voice_metadata(key)["id"], voice["id"])

    def test_dashboard_static_voice_lists_include_every_voice(self):
        html = (BACKEND_DIR / "templates" / "dashboard.html").read_text(encoding="utf-8")
        for voice in self._default_vieneu():
            with self.subTest(voice=voice["id"]):
                self.assertGreaterEqual(html.count(f"id: '{voice['id']}'"), 2)

    def test_workflow_voice_counts_match_default_catalog(self):
        html = (BACKEND_DIR / "templates" / "workflow.html").read_text(encoding="utf-8")
        counts = Counter(v["source"] for v in voice_selection.DEFAULT_CATALOG)
        total = len(voice_selection.DEFAULT_CATALOG)
        expected = {
            r"Tất cả \((\d+)\)": total,
            r"<b>(\d+) giọng</b>": total,
            r"CapCut \((\d+)\)": counts["capcut"],
            r"Vie-TTS 48k \((\d+)\)": counts["vieneu"],
            r"Edge \((\d+)\)": counts["edge"],
        }
        for pattern, value in expected.items():
            with self.subTest(pattern=pattern):
                found = re.findall(pattern, html)
                self.assertTrue(found)
                self.assertEqual({int(n) for n in found}, {value})


if __name__ == "__main__":
    unittest.main()
