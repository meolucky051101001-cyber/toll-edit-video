import asyncio
import os
import tempfile
import unittest
import wave
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backend.ai import v1_pronoun_policy as pp
from backend.ai import v1_voice_cache, vieneu_tts_service
from backend.ai import voice_cloning

CATALOG = [
    {"param": "BV075_streaming", "label": "CapCut · Thanh Niên Tự Tin (Nam Trẻ)"},
    {"param": "BV562_streaming", "label": "CapCut · Mai (Nữ Chuẩn - Mặc định)"},
    {"param": "BV999_streaming", "label": "CapCut · Việt Méo (Hài Hước)"},
]


class NormalizeMaleAddressTests(unittest.TestCase):
    def test_replaced(self):
        cases = {
            "Giấy thơm, nghe tên đã biết kết quả, nếu cậu thắng": "Giấy thơm, nghe tên đã biết kết quả, nếu bạn thắng",
            "Cậu vào được sao chó lại không được": "Bạn vào được sao chó lại không được",
            "Các cậu nhớ theo dõi nhé": "Các bạn nhớ theo dõi nhé",
            "Thấy cậu ấy còn mấy sợi tóc": "Thấy bạn ấy còn mấy sợi tóc",
            "Hanako-kun, cậu đang làm gì mình thế": "Hanako-kun, bạn đang làm gì mình thế",
            "con trai cậu": "con trai bạn",
            "CẬU": "BẠN",
        }
        for src, expected in cases.items():
            with self.subTest(src=src):
                self.assertEqual(pp.normalize_male_address(src), expected)

    def test_nfd_input(self):
        import unicodedata
        self.assertEqual(pp.normalize_male_address(unicodedata.normalize("NFD", "nếu cậu thắng")), "nếu bạn thắng")

    def test_kept(self):
        for text in (
            "Cậu nhóc này đáng yêu thật đấy", "Vãn Phong là cậu bé đặc biệt nhất nhà mình",
            "Rất nể cậu ta.", "cậu chủ", "cậu út", "Câu này khó", "cây cầu",
        ):
            with self.subTest(text=text):
                self.assertEqual(pp.normalize_male_address(text), text)


class VoiceGenderTests(unittest.TestCase):
    def test_vieneu_uses_metadata(self):
        self.assertEqual(pp.voice_gender("vieneu", "Hải Đăng"), "male")
        self.assertEqual(pp.voice_gender("vieneu", "Trúc Ly"), "female")
        self.assertEqual(pp.voice_gender("vieneu", "Minh Triết"), "male")

    def test_capcut_uses_catalog_label(self):
        with mock.patch.object(pp, "_catalog_entries", return_value=CATALOG):
            self.assertEqual(pp.voice_gender("capcut", "BV075_streaming"), "male")
            self.assertEqual(pp.voice_gender("capcut", "BV562_streaming"), "female")
            self.assertIsNone(pp.voice_gender("capcut", "BV999_streaming"))
            self.assertIsNone(pp.voice_gender("capcut", "unknown"))


class ApplyPolicyTests(unittest.TestCase):
    def test_policy(self):
        text = "nếu cậu thắng"
        self.assertEqual(pp.apply_voice_address_policy(text, "vieneu", "Hải Đăng"), "nếu bạn thắng")
        self.assertEqual(pp.apply_voice_address_policy(text, "vieneu", "Trúc Ly"), text)
        with mock.patch.dict(os.environ, {"V1_MALE_VOICE_USE_BAN": "0"}):
            self.assertEqual(pp.apply_voice_address_policy(text, "vieneu", "Hải Đăng"), text)


class GenerateSingleTtsTests(unittest.TestCase):
    def test_cached_and_fresh_audio_keep_technical_display_text(self):
        original = "GPU RTX4070 8GB"
        cue = SimpleNamespace(index=1, start=timedelta(), end=timedelta(seconds=8), content=original)

        async def synthesize(text, output, **kwargs):
            with wave.open(str(output), "wb") as audio:
                audio.setparams((1, 2, 8000, 0, "NONE", ""))
                audio.writeframes(b"\x80\x03" * 8000)

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(v1_voice_cache, "GLOBAL_CACHE_DIR", Path(tmp) / "cache"), \
                mock.patch.object(vieneu_tts_service, "generate_tts_vieneu", side_effect=synthesize) as provider:
            for subdir in ("one", "two"):
                result, = asyncio.run(voice_cloning.generate_dubbing_audio(
                    [cue], str(Path(tmp) / subdir), "vieneu", "vieneu-trucly", video_duration=8))
                self.assertEqual(result["display_text"], original)
                self.assertEqual(result["content"], original)
                self.assertEqual(result["spoken_text"], "G P U R T X 40 70 8 ghi")
                self.assertEqual(cue.content, original)
            provider.assert_awaited_once()
            self.assertEqual(provider.await_args.args[0], result["spoken_text"])

    def _run(self, voice):
        spoken = []

        async def fake_vieneu(text, output_path, voice=None, **_kw):
            spoken.append(text)
            Path(output_path).write_bytes(b"x" * 400)

        seg = SimpleNamespace(index=1, start=timedelta(), content="Nếu cậu thắng thì cậu bé vui")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("backend.ai.vieneu_tts_service.generate_tts_vieneu", fake_vieneu), \
                mock.patch.object(voice_cloning, "fit_audio_file",
                                  mock.AsyncMock(return_value=(None, 1.0, 1.0))):
            result = asyncio.run(voice_cloning.generate_single_tts(seg, tmp, "vieneu", voice, "", 3.0))
        return spoken[0], result["content"]

    def test_male_voice_gets_ban(self):
        spoken, content = self._run("Hải Đăng")
        self.assertEqual(spoken, "Nếu bạn thắng thì cậu bé vui")
        self.assertEqual(content, spoken)

    def test_female_voice_keeps_cau(self):
        spoken, content = self._run("Trúc Ly")
        self.assertEqual(spoken, "Nếu cậu thắng thì cậu bé vui")
        self.assertEqual(content, spoken)


class VoiceCacheKeyTests(unittest.TestCase):
    def test_key_matches_spoken_text(self):
        from ai.v1_voice_cache import voice_cache_key

        def seg(text):
            return SimpleNamespace(start=timedelta(0), end=timedelta(seconds=2), content=text)

        self.assertEqual(
            voice_cache_key(seg("nếu cậu thắng"), "vieneu", "Hải Đăng"),
            voice_cache_key(seg("nếu bạn thắng"), "vieneu", "Hải Đăng"),
        )
        self.assertNotEqual(
            voice_cache_key(seg("nếu cậu thắng"), "vieneu", "Trúc Ly"),
            voice_cache_key(seg("nếu bạn thắng"), "vieneu", "Trúc Ly"),
        )


if __name__ == "__main__":
    unittest.main()
