# -*- coding: utf-8 -*-
"""Regression tests for bounded Studio video imports and subtitle alignment."""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND_DIR))

from studio_media_import import (  # noqa: E402
    MediaImportError,
    align_subtitle_texts,
    import_uploaded_video,
    probe_video,
)
from workflow_helpers import _compose_bilingual_srt  # noqa: E402
from workflow_api import _retime_subtitles_to_timeline  # noqa: E402


class _ChunkUpload:
    def __init__(self, filename: str, data: bytes):
        self.filename = filename
        self._data = data
        self._offset = 0
        self.read_sizes: list[int | None] = []

    async def read(self, size: int | None = None) -> bytes:
        self.read_sizes.append(size)
        if size is None:
            size = len(self._data)
        chunk = self._data[self._offset:self._offset + size]
        self._offset += len(chunk)
        return chunk


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required")
class TestStudioMediaImport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "source.mp4"
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=blue:s=16x16:r=2",
                "-t", "0.5", "-an", str(self.source),
            ],
            check=True,
            capture_output=True,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_import_streams_atomic_unique_and_browser_playable(self):
        upload = _ChunkUpload("holiday clip.mov", self.source.read_bytes())
        result = asyncio.run(import_uploaded_video(upload, self.root / "library", prefix="studio"))
        output = Path(result["path"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["filename"], output.name)
        self.assertTrue(output.is_file())
        self.assertEqual(output.suffix, ".mp4")
        self.assertTrue(result["size_bytes"] > 0)
        self.assertTrue(all(size == 1024 * 1024 for size in upload.read_sizes[:-1]))
        info = probe_video(output)
        self.assertEqual(info["video_codec"], "h264")
        self.assertGreater(info["duration_s"], 0)
        # UUID-backed names prevent overwriting a second upload with the same filename.
        second = _ChunkUpload("holiday clip.mov", self.source.read_bytes())
        second_result = asyncio.run(import_uploaded_video(second, self.root / "library", prefix="studio"))
        self.assertNotEqual(result["filename"], second_result["filename"])

    def test_invalid_video_is_rejected_and_staging_is_cleaned(self):
        upload = _ChunkUpload("fake.mp4", b"not a video")
        with self.assertRaises(MediaImportError):
            asyncio.run(import_uploaded_video(upload, self.root / "library"))
        library = self.root / "library"
        self.assertFalse(list(library.glob(".studio-*")))
        self.assertFalse(list(library.glob("*.mp4")))

    def test_non_video_extension_rejected_before_write(self):
        upload = _ChunkUpload("notes.txt", b"not a video")
        with self.assertRaises(MediaImportError):
            asyncio.run(import_uploaded_video(upload, self.root / "library"))
        self.assertFalse((self.root / "library").exists())


class TestTemporalSubtitleAlignment(unittest.TestCase):
    def test_split_and_merged_cues_match_by_time(self):
        original = [
            {"start": 0.0, "end": 2.0, "text": "first"},
            {"start": 2.0, "end": 4.0, "text": "second"},
        ]
        translated = [
            {"start": 0.0, "end": 1.0, "text": "mot"},
            {"start": 1.0, "end": 4.0, "text": "ghep"},
        ]
        self.assertEqual(align_subtitle_texts(translated, original), ["first", "first second"])
        repeated = [{"start": 0.0, "end": 4.0, "text": "merged"}]
        duplicate_source = [
            {"start": 0.0, "end": 2.0, "text": "no"},
            {"start": 2.0, "end": 4.0, "text": "no"},
        ]
        self.assertEqual(align_subtitle_texts(repeated, duplicate_source), ["no no"])

    def test_bilingual_composer_uses_overlap_for_mismatched_counts(self):
        original = [
            {"start": 0.0, "end": 2.0, "start_str": "00:00:00,000", "end_str": "00:00:02,000", "text": "first"},
            {"start": 2.0, "end": 4.0, "start_str": "00:00:02,000", "end_str": "00:00:04,000", "text": "second"},
        ]
        translated = [
            {"start": 0.0, "end": 1.0, "start_str": "00:00:00,000", "end_str": "00:00:01,000", "text": "mot"},
            {"start": 1.0, "end": 4.0, "start_str": "00:00:01,000", "end_str": "00:00:04,000", "text": "ghep"},
        ]
        rendered = _compose_bilingual_srt(original, translated)
        self.assertIn("mot\nfirst", rendered)
        self.assertIn("ghep\nfirst second", rendered)

    def test_timeline_retime_keeps_all_source_text_on_merged_translation(self):
        original = [
            {"start": 0.0, "end": 2.0, "text": "first"},
            {"start": 2.0, "end": 4.0, "text": "second"},
        ]
        translated = [{"start": 0.0, "end": 4.0, "text": "ghep"}]
        clips = [{"start": 0.0, "end": 4.0}]
        result = _retime_subtitles_to_timeline(translated, original, clips)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["original_text"], "first second")


if __name__ == "__main__":
    unittest.main()
