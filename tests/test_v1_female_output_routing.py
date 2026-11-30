import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.ai import v1_auto_voice as av


class VoiceLockFemaleTests(unittest.TestCase):
    def test_auto_gender(self):
        self.assertTrue(av.voice_lock_is_female({"detected_gender": "female"}))
        self.assertFalse(av.voice_lock_is_female({"detected_gender": "male"}))
        self.assertFalse(av.voice_lock_is_female({"detected_gender": "dual", "voice_label": "Phân vai (Mai Nữ)"}))

    def test_manual_vieneu_uses_catalog_gender(self):
        base = {"detected_gender": "manual", "voice_source": "vieneu"}
        self.assertTrue(av.voice_lock_is_female({**base, "voice_id": "vieneu-trucly"}))
        self.assertFalse(av.voice_lock_is_female({**base, "voice_id": "vieneu-haidang"}))

    def test_manual_label_fallback(self):
        self.assertTrue(av.voice_lock_is_female({
            "detected_gender": "manual", "voice_source": "capcut",
            "voice_label": "CapCut · Mai (Nữ Chuẩn - Mặc định) (Chế độ thủ công)",
        }))
        self.assertFalse(av.voice_lock_is_female({
            "detected_gender": "manual", "voice_source": "other",
            "voice_label": "Vie-TTS · Minh Triết (Nam Miền Nam Tin tức 48k)",
        }))


class FemaleOutputDirTests(unittest.TestCase):
    def _job(self, root, gender, **extra):
        job = Path(root) / "job"
        job.mkdir(exist_ok=True)
        (job / av.VOICE_LOCK_FILENAME).write_text(
            json.dumps({"detected_gender": gender, **extra}, ensure_ascii=False), encoding="utf-8")
        return job

    def test_routing(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "ve"
            dest.mkdir()
            female = self._job(tmp, "female")
            with mock.patch.dict(os.environ, {"V1_FEMALE_OUTPUT_DIR": str(dest)}):
                self.assertEqual(av.female_output_dir_for_job(female), dest)
                male = self._job(tmp, "male")
                self.assertIsNone(av.female_output_dir_for_job(male))
            female = self._job(tmp, "female")
            with mock.patch.dict(os.environ, {"V1_FEMALE_OUTPUT_DIR": str(Path(tmp) / "missing")}):
                self.assertIsNone(av.female_output_dir_for_job(female))
            with mock.patch.dict(os.environ, {"V1_FEMALE_OUTPUT_DIR": ""}):
                self.assertIsNone(av.female_output_dir_for_job(female))

    def test_missing_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(av.female_output_dir_for_job(tmp))


if __name__ == "__main__":
    unittest.main()
