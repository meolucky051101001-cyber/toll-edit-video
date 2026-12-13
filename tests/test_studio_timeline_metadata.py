"""Regression coverage for ASS/ToolV1 blur timeline retiming."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BASE_DIR = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BASE_DIR))

from studio_timeline_metadata import retime_ass_dialogues, retime_blur_metadata  # noqa: E402
import workflow_api as wf  # noqa: E402


def _dialogues(text):
    return [line for line in text.splitlines() if line.startswith("Dialogue:")]


class TestAssTimelineRetiming(unittest.TestCase):
    def test_split_merge_across_clips_preserves_fields_and_commas(self):
        source = (
            "[Script Info]\r\nTitle: untouched\r\n[Events]\r\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\r\n"
            "Dialogue: 0,0:00:20.00,0:00:25.00,BgStyle,n,001,002,003,e,First, with commas\r\n"
            "Dialogue: 1,0:00:40.00,0:00:41.00,TextStyle,n,0,0,0,,keep this style\r\n"
            "Dialogue: 0,0:00:50.00,0:00:51.00,BgStyle,n,0,0,0,,outside cuts\r\n"
        )
        clips = [
            {"start": 20, "end": 22, "trans": {"type": "fade", "dur": 0.5}},
            {"start": 24, "end": 26, "speed": 2},
        ]

        result = retime_ass_dialogues(source, clips, style_filter={"BgStyle"}, remap_blur=False)
        rows = _dialogues(result)
        self.assertIn("[Script Info]\r\nTitle: untouched\r\n[Events]\r\n", result)
        self.assertEqual(len(rows), 3)
        self.assertIn("Dialogue: 0,0:00:00.00,0:00:02.00,BgStyle,n,001,002,003,e,First, with commas", rows[0])
        self.assertIn("Dialogue: 0,0:00:01.50,0:00:02.00,BgStyle,n,001,002,003,e,First, with commas", rows[1])
        self.assertIn("Dialogue: 1,0:00:40.00,0:00:41.00,TextStyle,n,0,0,0,,keep this style", rows[2])
        self.assertNotIn("outside cuts", result)
        self.assertTrue(result.endswith("\r\n"))

    def test_reordered_clips_map_events_in_output_order(self):
        source = "Dialogue: 0,0:00:10.00,0:00:11.00,BgStyle,,0,0,0,,B\nDialogue: 0,0:00:40.00,0:00:41.00,BgStyle,,0,0,0,,A\n"
        clips = [{"start": 40, "end": 42}, {"start": 10, "end": 12}]
        rows = _dialogues(retime_ass_dialogues(source, clips, remap_blur=False))
        self.assertEqual(len(rows), 2)
        by_text = {row.rsplit(",", 1)[-1]: row for row in rows}
        self.assertIn("0:00:00.00,0:00:01.00", by_text["A"])
        self.assertIn("0:00:02.00,0:00:03.00", by_text["B"])

    def test_freeze_extends_initial_source_caption_from_output_base(self):
        source = "Dialogue: 0,0:00:19.00,0:00:21.00,BgStyle,,0,0,0,,caption\n"
        clips = [{"start": 20, "end": 22, "speed": 2, "freeze": 1}]
        rows = _dialogues(retime_ass_dialogues(source, clips, remap_blur=False))
        self.assertEqual(len(rows), 1)
        self.assertIn("0:00:00.00,0:00:01.50", rows[0])

    def test_reverse_maps_source_intervals_backwards_and_holds_head(self):
        source = (
            "Dialogue: 0,0:00:20.00,0:00:22.00,BgStyle,,0,0,0,,middle\n"
            "Dialogue: 0,0:00:24.00,0:00:25.00,BgStyle,,0,0,0,,reverse-head\n"
        )
        clips = [{"start": 20, "end": 25, "speed": 2, "freeze": 1, "reverse": True}]
        rows = _dialogues(retime_ass_dialogues(source, clips, remap_blur=False))
        self.assertEqual(len(rows), 2)
        self.assertIn("0:00:02.50,0:00:03.50", rows[0])
        self.assertIn("0:00:00.00,0:00:01.50", rows[1])

    def test_toolv1_blur_boxes_and_text_boxes_are_retimed_and_other_fields_survive(self):
        marker = "; ToolV1BlurData: "
        original = {
            "version": 5,
            "settings": {"sub_blur_radius": 16, "custom": "keep"},
            "boxes": [{"x_pct": 0.1, "max_x_pct": 0.9, "y_pct": 0.1, "max_y_pct": 0.2, "start": 20, "end": 21}],
            "text_boxes": [{"x_pct": 0.2, "max_x_pct": 0.8, "y_pct": 0.3, "max_y_pct": 0.4, "start": 22, "end": 23}],
            "other": [1, 2],
        }
        content = "[Script Info]\n" + marker + json.dumps(original, separators=(",", ":")) + "\n[Events]\n"
        clips = [{"start": 20, "end": 24, "speed": 2, "freeze": 1}]

        result = retime_ass_dialogues(content, clips, style_filter={"BgStyle"})
        data = json.loads(next(line for line in result.splitlines() if line.startswith(marker))[len(marker):])
        self.assertEqual(data["version"], 5)
        self.assertEqual(data["settings"], original["settings"])
        self.assertEqual(data["other"], [1, 2])
        self.assertEqual((data["boxes"][0]["start"], data["boxes"][0]["end"]), (0.0, 1.5))
        self.assertEqual((data["text_boxes"][0]["start"], data["text_boxes"][0]["end"]), (2.0, 2.5))

    def test_blur_interval_splits_at_reordered_source_clips(self):
        marker = "; ToolV1BlurData: "
        content = marker + json.dumps({"version": 6, "boxes": [{"start": 20, "end": 25}], "text_boxes": []})
        clips = [{"start": 20, "end": 22}, {"start": 24, "end": 26}]
        result = retime_blur_metadata(content, clips)
        data = json.loads(result[len(marker):])
        self.assertEqual([(b["start"], b["end"]) for b in data["boxes"]], [(0.0, 2.0), (2.0, 3.0)])

    def test_invalid_mapping_and_blur_marker_fail_loudly(self):
        with self.assertRaises(ValueError):
            retime_ass_dialogues("Dialogue: 0,not-a-time,0:00:01.00,BgStyle,,0,0,0,,x", [{"start": 0, "end": 1}])
        with self.assertRaises(ValueError):
            retime_ass_dialogues("; ToolV1BlurData: {bad json}", [{"start": 0, "end": 1}])
        with self.assertRaises(ValueError):
            retime_ass_dialogues("", [{"start": 1, "end": 1}])


class TestTimelineRenderManifest(unittest.TestCase):
    def test_manifest_records_actual_source_clipped_segments(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            workspace, input_dir, downloads, thumbs = (root / name for name in ("workspace", "input", "downloads", "thumbs"))
            for directory in (workspace, input_dir, downloads, thumbs):
                directory.mkdir()
            source = input_dir / "manifest_case.mp4"
            original = b"raw source" * 128
            source.write_bytes(original)
            probe = subprocess.CompletedProcess(
                ["ffprobe"], 0,
                json.dumps({
                    "streams": [{"codec_type": "video", "width": 640, "height": 360}],
                    "format": {"duration": "4"},
                }),
                "",
            )

            def fake_subprocess(cmd, **kwargs):
                return probe if cmd and cmd[0] == "ffprobe" else subprocess.CompletedProcess(cmd, 0, "", "")

            def fake_ffmpeg(cmd, job_ctl=None, timeout=900):
                Path(cmd[-1]).write_bytes(b"rendered" * 256)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            payload = {
                "stem": "manifest_case",
                "target_version": "raw",
                "clips": [{"start": 1, "end": 9, "speed": 2}],
            }
            with patch.object(wf, "WORKSPACE", workspace), \
                 patch.object(wf, "INPUT_DIR", input_dir), \
                 patch.object(wf, "DOWNLOADS_DIR", downloads), \
                 patch.object(wf, "THUMBNAILS_DIR", thumbs), \
                 patch.object(wf, "_find_delivered_dubbed_video", return_value=None), \
                 patch.object(wf, "_assert_stem_not_in_active_pipeline"), \
                 patch.object(wf.subprocess, "run", side_effect=fake_subprocess), \
                 patch.object(wf, "_run_ffmpeg_ctl", side_effect=fake_ffmpeg):
                result = wf._execute_apply_edits(payload)

            self.assertEqual(result["status"], "ok")
            self.assertEqual(source.read_bytes(), original)
            manifest = json.loads((workspace / "manifest_case" / "studio_timeline_render.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["target_version"], "raw")
            self.assertEqual(manifest["clips"][0]["start"], 1)
            self.assertEqual(manifest["clips"][0]["end"], 4.0)
            self.assertEqual(manifest["clips"][0]["speed"], 2)


if __name__ == "__main__":
    unittest.main()
