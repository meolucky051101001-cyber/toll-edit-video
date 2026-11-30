import json
import os
import re
import sys
import tempfile
import types
import unittest
from collections import Counter
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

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


class VieNeuPunctuationPauseTests(unittest.TestCase):
    SR = 16000

    def _clause(self, tail_s=0.30, lead_s=0.10, tone_s=0.5):
        t = np.arange(int(tone_s * self.SR)) / self.SR
        tone = (0.5 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
        return np.concatenate([
            np.zeros(int(lead_s * self.SR), np.float32), tone, np.zeros(int(tail_s * self.SR), np.float32),
        ])

    def _silent_runs(self, audio):
        loud = np.flatnonzero(np.abs(audio) > 1e-4)
        gaps = np.diff(loud)
        return [int(g - 1) / self.SR for g in gaps if g > 100]

    def test_split_commas(self):
        self.assertEqual(
            vieneu_tts_service.split_punctuation_clauses("Cây cán bột, thước cân bằng, dao rọc giấy"),
            [("Cây cán bột,", "minor"), ("thước cân bằng,", "minor"), ("dao rọc giấy", None)],
        )

    def test_split_keeps_decimals_and_merges_short_leading_clause(self):
        self.assertEqual(
            vieneu_tts_service.split_punctuation_clauses("Ừ, được rồi. Giá chỉ 4.200,5 nghìn thôi nhé!"),
            [("Ừ, được rồi.", "sentence"), ("Giá chỉ 4.200,5 nghìn thôi nhé!", None)],
        )

    def test_split_sentence_gap(self):
        clauses = vieneu_tts_service.split_punctuation_clauses("Đây là phương pháp gì? Đây là phương pháp cờ lê trượt")
        self.assertEqual(len(clauses), 2)
        self.assertEqual(clauses[0][1], "sentence")

    def test_split_single_clause_cases(self):
        for text in ("Xin chào các bạn", "Xin chào các bạn.", "Bút chấm bi, nước"):
            with self.subTest(text=text):
                self.assertEqual(vieneu_tts_service.split_punctuation_clauses(text), [(text, None)])

    def test_join_inserts_target_pauses_and_keeps_outer_edges(self):
        wavs = [self._clause(), self._clause(), self._clause()]
        out = vieneu_tts_service.join_clauses_with_pauses(wavs, ["minor", "sentence"], self.SR)
        self.assertEqual(out.dtype, np.float32)
        runs = self._silent_runs(out)
        self.assertEqual(len(runs), 2)
        self.assertAlmostEqual(runs[0], 0.30, delta=0.011)
        self.assertAlmostEqual(runs[1], 0.40, delta=0.011)
        loud = np.flatnonzero(np.abs(out) > 1e-4)
        self.assertAlmostEqual(loud[0] / self.SR, 0.10, delta=0.002)
        self.assertAlmostEqual((out.size - 1 - loud[-1]) / self.SR, 0.30, delta=0.002)

    def test_join_adds_zeros_when_clauses_have_no_silence(self):
        wavs = [self._clause(tail_s=0, lead_s=0), self._clause(tail_s=0, lead_s=0)]
        runs = self._silent_runs(vieneu_tts_service.join_clauses_with_pauses(wavs, ["minor"], self.SR))
        self.assertEqual(len(runs), 1)
        self.assertAlmostEqual(runs[0], 0.30, delta=0.011)

    def test_join_respects_comma_pause_env(self):
        wavs = [self._clause(), self._clause()]
        with mock.patch.dict(os.environ, {"V1_VIENEU_COMMA_PAUSE_S": "0.2"}):
            runs = self._silent_runs(vieneu_tts_service.join_clauses_with_pauses(wavs, ["minor"], self.SR))
        self.assertAlmostEqual(runs[0], 0.20, delta=0.011)

    def _fake_engine(self, batch_error=None):
        saved = []
        engine = SimpleNamespace(sample_rate=48000)
        engine.infer = mock.Mock(return_value=np.zeros(4800, np.float32))
        if batch_error:
            engine.infer_batch = mock.Mock(side_effect=batch_error)
        else:
            engine.infer_batch = mock.Mock(side_effect=lambda texts, **kw: [np.full(4800, 0.1, np.float32) for _ in texts])
        engine.save = lambda audio, path: saved.append((np.asarray(audio), path))
        engine.saved = saved
        return engine

    def _run_generate(self, engine, text, env=None):
        with tempfile.TemporaryDirectory() as tmp,                 mock.patch.dict(os.environ, env or {}),                 mock.patch.object(vieneu_tts_service, "is_vieneu_package_available", return_value=True),                 mock.patch.object(vieneu_tts_service, "get_vieneu_tts_instance", return_value=engine):
            return vieneu_tts_service.generate_tts_vieneu_sync(text, Path(tmp) / "out.wav", voice="vieneu-trucly")

    def test_generate_uses_infer_batch_for_punctuated_text(self):
        engine = self._fake_engine()
        self._run_generate(engine, "Cây cán bột, thước cân bằng, dao rọc giấy")
        engine.infer.assert_not_called()
        engine.infer_batch.assert_called_once()
        args, kwargs = engine.infer_batch.call_args
        self.assertEqual(args[0], ["Cây cán bột,", "thước cân bằng,", "dao rọc giấy"])
        self.assertEqual(kwargs["voice"], "Trúc Ly")
        self.assertEqual(len(engine.saved), 1)
        self.assertGreater(engine.saved[0][0].size, 3 * 4800)

    def test_generate_uses_infer_without_punctuation_or_when_disabled(self):
        engine = self._fake_engine()
        self._run_generate(engine, "Xin chào các bạn")
        engine.infer.assert_called_once()
        engine.infer_batch.assert_not_called()

        engine = self._fake_engine()
        self._run_generate(engine, "Cây cán bột, thước cân bằng, dao rọc giấy", {"V1_VIENEU_PUNCT_PAUSES": "0"})
        engine.infer_batch.assert_not_called()
        self.assertEqual(engine.infer.call_args.args[0], "Cây cán bột, thước cân bằng, dao rọc giấy")

    def test_generate_falls_back_to_capcut_when_infer_batch_fails(self):
        engine = self._fake_engine(batch_error=RuntimeError("boom"))
        with mock.patch.object(voice_cloning, "_run_capcut_tts") as capcut:
            self._run_generate(engine, "Cây cán bột, thước cân bằng, dao rọc giấy")
        capcut.assert_called_once()
        self.assertEqual(capcut.call_args.kwargs["voice"], "BV562_streaming")

    def test_voice_cache_key_tracks_vieneu_pause_config_only(self):
        from ai.v1_voice_cache import voice_cache_key

        seg = SimpleNamespace(start=timedelta(0), end=timedelta(seconds=2), content="Cây cán bột, thước cân bằng")

        def key(source, pause):
            with mock.patch.dict(os.environ, {"V1_VIENEU_COMMA_PAUSE_S": pause}):
                return voice_cache_key(seg, source, "Trúc Ly")

        self.assertNotEqual(key("vieneu", "0.30"), key("vieneu", "0.20"))
        self.assertEqual(key("capcut", "0.30"), key("capcut", "0.20"))


if __name__ == "__main__":
    unittest.main()
