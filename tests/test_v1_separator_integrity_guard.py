"""Regression tests for V1 separator Windows Low-Integrity hang prevention."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from backend.ai import v1_separator_session as sep_session
from backend.model_workers import v1_separator_worker as sep_worker


class TestV1SeparatorIntegrityGuard(unittest.TestCase):
    def setUp(self):
        sep_session._INTEGRITY_VERIFIED.clear()

    def tearDown(self):
        sep_session._INTEGRITY_VERIFIED.clear()

    def test_worker_fails_fast_without_mkstemp_spin_when_output_dir_unwritable(self):
        """Worker must return exit code 14 immediately instead of spinning in tempfile.mkstemp."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            input_wav = root / "input.wav"
            input_wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
            out_dir = root / "bs_roformer"
            model_dir = root / "models"

            def deny_probe_open(path, flags, mode=0o777):
                raise PermissionError(13, "Permission denied", str(path))

            with patch.object(sep_worker.os, "open", side_effect=deny_probe_open), patch.object(
                tempfile,
                "mkstemp",
                side_effect=AssertionError("tempfile.mkstemp must never be called on unwritable dir"),
            ):
                payload, exit_code, state = sep_worker._execute_separation_request(
                    input_audio=str(input_wav),
                    output_dir=str(out_dir),
                    model_dir=str(model_dir),
                    model_name="model_bs_roformer_ep_317_sdr_12.9755.ckpt",
                    cached_state={"marker": 1},
                    keep_warm=True,
                )

            self.assertEqual(exit_code, 14)
            self.assertFalse(payload["success"])
            self.assertFalse(payload["retryable"])
            self.assertIn("Mandatory Integrity Level", payload["error"])
            self.assertEqual(state, {"marker": 1})

    def test_verify_output_dir_writable_cleans_up_probe_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            err = sep_worker._verify_output_dir_writable(tmpdir)
            self.assertIsNone(err)
            self.assertEqual(list(Path(tmpdir).iterdir()), [])

    def test_ensure_windows_medium_integrity_repairs_low_mandatory_label(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            venv_dir = Path(tmpdir) / "model_venv_separator"
            scripts_dir = venv_dir / "Scripts"
            scripts_dir.mkdir(parents=True)
            (venv_dir / "pyvenv.cfg").write_text("version = 3.12.10\n", encoding="utf-8")
            py_exe = scripts_dir / "python.exe"
            pyw_exe = scripts_dir / "pythonw.exe"
            py_exe.write_bytes(b"MZ")
            pyw_exe.write_bytes(b"MZ")

            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(list(cmd))
                if len(cmd) == 2 and cmd[0] == "icacls":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=f"{cmd[1]} BUILTIN\\Administrators:(I)(F)\nMandatory Label\\Low Mandatory Level:(I)(NW)\n",
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="Successfully processed 1 files", stderr="")

            with patch.object(sep_session.subprocess, "run", side_effect=fake_run):
                repaired = sep_session.ensure_windows_medium_integrity(py_exe, force=True)

            self.assertTrue(repaired)
            self.assertEqual(calls[0], ["icacls", str(py_exe.resolve())])
            self.assertIn(["icacls", str(venv_dir), "/setintegritylevel", "(OI)(CI)M"], calls)
            self.assertIn(["icacls", str(py_exe.resolve()), "/setintegritylevel", "M"], calls)
            self.assertIn(["icacls", str(pyw_exe), "/setintegritylevel", "M"], calls)

            # Cached after successful repair when force=False (even on Windows outside pytest)
            calls.clear()
            with patch.object(sep_session.os, "name", "nt"), patch.dict(
                os.environ, {"PYTEST_CURRENT_TEST": ""}, clear=False
            ), patch.object(sep_session.os, "getenv", return_value=""), patch.object(
                sep_session.subprocess, "run", side_effect=fake_run
            ):
                second = sep_session.ensure_windows_medium_integrity(py_exe, force=False)
            self.assertFalse(second)
            self.assertEqual(calls, [])

    def test_ensure_windows_medium_integrity_skips_clean_executable(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            py_exe = Path(tmpdir) / "python.exe"
            py_exe.write_bytes(b"MZ")
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(list(cmd))
                return SimpleNamespace(
                    returncode=0,
                    stdout=f"{cmd[1]} BUILTIN\\Administrators:(I)(F)\nMandatory Label\\Medium Mandatory Level:(I)(NW)\n",
                    stderr="",
                )

            with patch.object(sep_session.subprocess, "run", side_effect=fake_run):
                repaired = sep_session.ensure_windows_medium_integrity(py_exe, force=True)

            self.assertFalse(repaired)
            self.assertEqual(len(calls), 1)
            self.assertEqual(subprocess.list2cmdline(calls[0][:1]), "icacls")


if __name__ == "__main__":
    unittest.main()
