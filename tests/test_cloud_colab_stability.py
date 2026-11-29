"""Regressions for Colab GPU allocation 412/503 resilience, warm handoff, and transfer retries."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from backend.cloud import colab_bridge
from backend.cloud.cloud_config import DEFAULT_CONFIG
from backend.cloud.cloud_contract import CloudErrorCode, GPU_CHECK_TASK, get_error_remediation
from backend.cloud.cloud_job_store import CloudJobStore
from backend.cloud.cloud_orchestrator import CloudOrchestrator
from tests.test_cloud_phase5_quality_export import (
    _Phase5Adapter,
    _enqueue_and_claim,
    _make_sample_video,
)

COLAB_412_MSG = (
    "[colab] Creating session 'cjob25c219d7a1'...\n"
    "[colab] Allocation refused (precondition failed). This can mean too many active sessions, "
    "or a temporary usage or capacity limit for the requested runtime. Run `colab stop` to free up "
    "a session, wait and retry, or try a different accelerator."
)


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    out_dir = tmp_path / "deliverables"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyTestSecretKey_1234567890")
    monkeypatch.setenv("AUTODUB_OUTPUT_DIR", str(out_dir))
    monkeypatch.setitem(DEFAULT_CONFIG, "results_dir", str(tmp_path / "results"))
    monkeypatch.setitem(DEFAULT_CONFIG, "warm_session_keepalive_seconds", 0)
    monkeypatch.setitem(DEFAULT_CONFIG, "warm_session_handoff_seconds", 60)
    monkeypatch.setitem(DEFAULT_CONFIG, "cloud_provision_wait_poll_seconds", 0.05)
    monkeypatch.setitem(DEFAULT_CONFIG, "cloud_provision_peer_reprobe_seconds", 30.0)
    monkeypatch.setitem(DEFAULT_CONFIG, "cloud_provision_capacity_wait_seconds", 10.0)
    monkeypatch.setitem(DEFAULT_CONFIG, "cloud_provision_retry_delays_seconds", [0.01, 0.01])
    monkeypatch.setitem(DEFAULT_CONFIG, "cloud_budget_probe_retry_delays_seconds", [0.0, 0.0])
    monkeypatch.setitem(DEFAULT_CONFIG, "cloud_download_retry_delays_seconds", [0.0, 0.0])
    return out_dir


def test_412_allocation_refused_classified_with_zero_cu_billing_on_gpu_check(tmp_path: Path):
    class Refusing412Adapter(_Phase5Adapter):
        def create_session(self, session_name, gpu="T4"):
            return False, COLAB_412_MSG

    store = CloudJobStore(tmp_path / "jobs.db", rollout_controlled=False)
    adapter = Refusing412Adapter()
    orch = CloudOrchestrator(store=store, adapter=adapter, enable_warm_session_reuse=True)
    job = store.enqueue("", video_name="Thử T4", task_type=GPU_CHECK_TASK, gpu_type="T4")
    claimed = store.claim_job(job.job_id, "gpu-412")
    assert claimed is not None

    assert orch.process_job(claimed, owner_id="gpu-412") is False

    saved = store.get_job(job.job_id)
    assert saved is not None
    assert saved.state == "failed"
    assert saved.error_code == CloudErrorCode.GPU_ALLOCATION_REFUSED.value
    assert saved.cleanup_status == "verified"
    assert saved.cu_actual == 0.0
    assert adapter.sessions_stopped == []
    ledger = store.list_cost_ledger(job_id=job.job_id)
    assert ledger and ledger[0]["cu_observed"] == 0.0
    remediation = get_error_remediation(saved.error_code)
    assert remediation and "/concurrency 1" in remediation


def test_412_with_active_peer_waits_and_reuses_warm_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_env(tmp_path, monkeypatch)
    v1 = _make_sample_video(tmp_path / "in", "clip1.mp4")
    v2 = _make_sample_video(tmp_path / "in", "clip2.mp4")

    store = CloudJobStore(tmp_path / "jobs.db", rollout_controlled=False)
    store.set_concurrency_limit(2)

    job1_running = threading.Event()
    job2_waiting = threading.Event()
    release_job1 = threading.Event()

    class SingleSlotColabAdapter(_Phase5Adapter):
        def __init__(self):
            super().__init__()
            self._lock = threading.Lock()
            self.active_vms: set[str] = set()
            self.create_calls: list[str] = []

        def get_sessions_status(self):
            with self._lock:
                rows = [{"name": s, "is_active": True} for s in sorted(self.active_vms)]
            return {"ok": True, "sessions": rows, "error": ""}

        def create_session(self, session_name, gpu="T4"):
            with self._lock:
                self.create_calls.append(session_name)
                if len(self.active_vms) >= 1:
                    job2_waiting.set()
                    return False, COLAB_412_MSG
                self.active_vms.add(session_name)
                self.created_sessions.append(session_name)
                return True, "created"

        def exec_argv(self, session_name, argv, *, cwd="/content", env_vars=None, timeout=None, cancel_check=None):
            if "full_pipeline.py" in argv and not release_job1.is_set():
                job1_running.set()
                release_job1.wait(timeout=5.0)
            return super().exec_argv(session_name, argv, cwd=cwd, env_vars=env_vars, timeout=timeout)

        def stop_session(self, session_name):
            with self._lock:
                self.active_vms.discard(session_name)
            return super().stop_session(session_name)

        def verify_session_stopped(self, session_name):
            self.stop_session(session_name)
            return {"verified_stopped": True, "cleanup_status": "verified", "attempts": 1, "error": None}

    adapter = SingleSlotColabAdapter()
    orch = CloudOrchestrator(
        store=store,
        adapter=adapter,
        allowed_roots=[tmp_path],
        enable_warm_session_reuse=True,
    )

    j1 = _enqueue_and_claim(store, v1, owner_id="w1")
    j2 = _enqueue_and_claim(store, v2, owner_id="w1")

    results: dict[str, bool] = {}

    def run_j1():
        results["j1"] = orch.process_job(j1, owner_id="w1")

    def run_j2():
        assert job1_running.wait(timeout=5.0)
        results["j2"] = orch.process_job(j2, owner_id="w1")

    t1 = threading.Thread(target=run_j1)
    t2 = threading.Thread(target=run_j2)
    t1.start()
    t2.start()

    assert job2_waiting.wait(timeout=5.0), "Job 2 did not encounter the expected 412 refusal"
    time.sleep(0.1)
    release_job1.set()

    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert results == {"j1": True, "j2": True}
    s1 = store.get_job(j1.job_id)
    s2 = store.get_job(j2.job_id)
    assert s1 is not None and s1.state == "completed"
    assert s2 is not None and s2.state == "completed"
    assert s2.session_name == s1.session_name
    assert len(adapter.created_sessions) == 1
    assert adapter.active_vms == set()
    l2 = store.list_cost_ledger(job_id=j2.job_id)
    assert l2 and l2[0]["cleanup_verified"] == 1


def test_412_waiting_jobs_skip_redundant_assigns_and_cancel_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_env(tmp_path, monkeypatch)
    v1 = _make_sample_video(tmp_path / "in", "a.mp4")
    v2 = _make_sample_video(tmp_path / "in", "b.mp4")
    v3 = _make_sample_video(tmp_path / "in", "c.mp4")

    store = CloudJobStore(tmp_path / "jobs.db", rollout_controlled=False)
    store.set_concurrency_limit(3)

    job1_running = threading.Event()
    job2_refused = threading.Event()
    release_job1 = threading.Event()

    class OneSlotAdapter(_Phase5Adapter):
        def __init__(self):
            super().__init__()
            self._lock = threading.Lock()
            self.active_vms: set[str] = set()
            self.refusal_count = 0

        def get_sessions_status(self):
            with self._lock:
                rows = [{"name": s, "is_active": True} for s in sorted(self.active_vms)]
            return {"ok": True, "sessions": rows, "error": ""}

        def create_session(self, session_name, gpu="T4"):
            with self._lock:
                if len(self.active_vms) >= 1:
                    self.refusal_count += 1
                    job2_refused.set()
                    return False, COLAB_412_MSG
                self.active_vms.add(session_name)
                self.created_sessions.append(session_name)
                return True, "created"

        def exec_argv(self, session_name, argv, *, cwd="/content", env_vars=None, timeout=None, cancel_check=None):
            if "full_pipeline.py" in argv and not release_job1.is_set():
                job1_running.set()
                release_job1.wait(timeout=5.0)
            return super().exec_argv(session_name, argv, cwd=cwd, env_vars=env_vars, timeout=timeout)

        def stop_session(self, session_name):
            with self._lock:
                self.active_vms.discard(session_name)
            return super().stop_session(session_name)

        def verify_session_stopped(self, session_name):
            self.stop_session(session_name)
            return {"verified_stopped": True, "cleanup_status": "verified", "attempts": 1, "error": None}

    adapter = OneSlotAdapter()
    orch = CloudOrchestrator(store=store, adapter=adapter, allowed_roots=[tmp_path], enable_warm_session_reuse=True)
    j1 = _enqueue_and_claim(store, v1, owner_id="w1")
    j2 = _enqueue_and_claim(store, v2, owner_id="w1")
    j3 = _enqueue_and_claim(store, v3, owner_id="w1")

    results: dict[str, bool] = {}

    def run_job(tag, job, wait_ev=None):
        if wait_ev is not None:
            assert wait_ev.wait(timeout=5.0)
        results[tag] = orch.process_job(job, owner_id="w1")

    t1 = threading.Thread(target=run_job, args=("j1", j1))
    t2 = threading.Thread(target=run_job, args=("j2", j2, job1_running))
    t3 = threading.Thread(target=run_job, args=("j3", j3, job2_refused))
    t1.start()
    t2.start()
    t3.start()

    assert job2_refused.wait(timeout=5.0)
    time.sleep(0.15)
    assert adapter.refusal_count == 1, "Job 3 should have joined cooldown wait instead of hammering /tun/m/assign"

    store.request_cancel(j2.job_id, reason="stop waiting j2")
    store.request_cancel(j3.job_id, reason="stop waiting j3")
    t2.join(timeout=5.0)
    t3.join(timeout=5.0)
    release_job1.set()
    t1.join(timeout=5.0)

    assert results == {"j1": True, "j2": False, "j3": False}
    for jid in (j2.job_id, j3.job_id):
        saved = store.get_job(jid)
        assert saved is not None and saved.state == "cancelled"
        assert saved.cu_actual == 0.0
        assert saved.cleanup_status == "verified"
    assert store.get_job(j1.job_id).state == "completed"


@pytest.mark.parametrize("succeed_on_attempt", [3, 99])
def test_standalone_503_retries_bounded_then_recovers_or_fails_zero_cu(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    succeed_on_attempt: int,
):
    _setup_env(tmp_path, monkeypatch)
    src = _make_sample_video(tmp_path / "in", "retry503.mp4")
    store = CloudJobStore(tmp_path / "jobs.db", rollout_controlled=False)

    class Flaky503Adapter(_Phase5Adapter):
        def __init__(self):
            super().__init__()
            self.attempts = 0

        def create_session(self, session_name, gpu="T4"):
            self.attempts += 1
            if self.attempts < succeed_on_attempt:
                return False, "Hết máy GPU T4 trên Colab (503 Server Error)."
            return super().create_session(session_name, gpu=gpu)

    adapter = Flaky503Adapter()
    orch = CloudOrchestrator(store=store, adapter=adapter, allowed_roots=[tmp_path])
    job = _enqueue_and_claim(store, src, owner_id="w1")
    ok = orch.process_job(job, owner_id="w1")

    saved = store.get_job(job.job_id)
    assert saved is not None
    assert adapter.attempts == 3
    if succeed_on_attempt == 3:
        assert ok is True
        assert saved.state == "completed"
    else:
        assert ok is False
        assert saved.state == "failed"
        assert saved.error_code == CloudErrorCode.PROVIDER_503.value
        assert saved.cu_actual == 0.0
        assert saved.cleanup_status == "verified"
        assert adapter.sessions_stopped == []


def test_budget_check_retries_transient_usage_error_and_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_env(tmp_path, monkeypatch)
    src = _make_sample_video(tmp_path / "in", "budget_retry.mp4")
    store = CloudJobStore(tmp_path / "jobs.db", rollout_controlled=False)

    class FlakyUsageAdapter(_Phase5Adapter):
        def __init__(self):
            super().__init__()
            self.usage_calls = 0

        def get_usage(self):
            self.usage_calls += 1
            if self.usage_calls == 1:
                return {"ok": False, "error": "Timeout sau 30 giây."}
            if self.usage_calls == 2:
                raise RuntimeError("transient WSL pipe drop")
            return {"ok": True, "balance": 367.28, "usage_rate": 0.0, "active_assignments": 0}

    adapter = FlakyUsageAdapter()
    orch = CloudOrchestrator(store=store, adapter=adapter, allowed_roots=[tmp_path])
    job = _enqueue_and_claim(store, src, owner_id="w1")

    assert orch.process_job(job, owner_id="w1") is True
    assert adapter.usage_calls >= 3
    assert store.get_job(job.job_id).state == "completed"


def test_orchestrator_download_retries_transient_502_and_skips_404(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_env(tmp_path, monkeypatch)
    src = _make_sample_video(tmp_path / "in", "dl_retry.mp4")
    store = CloudJobStore(tmp_path / "jobs.db", rollout_controlled=False)

    class FlakyDownloadAdapter(_Phase5Adapter):
        def __init__(self, fail_message: str, succeed_after: int):
            super().__init__()
            self.fail_message = fail_message
            self.succeed_after = succeed_after
            self.video_dl_calls = 0

        def download_file(self, session_name, remote_filename, local_dir):
            if remote_filename == "output_video.mp4":
                self.video_dl_calls += 1
                if self.video_dl_calls <= self.succeed_after:
                    return False, self.fail_message
            return super().download_file(session_name, remote_filename, local_dir)

    adapter_ok = FlakyDownloadAdapter("502 Bad Gateway", succeed_after=2)
    orch_ok = CloudOrchestrator(store=store, adapter=adapter_ok, allowed_roots=[tmp_path])
    job_ok = _enqueue_and_claim(store, src, owner_id="w1")
    assert orch_ok.process_job(job_ok, owner_id="w1") is True
    assert adapter_ok.video_dl_calls == 3

    adapter_404 = FlakyDownloadAdapter("[colab] Download failed: File or directory not found", succeed_after=5)
    orch_404 = CloudOrchestrator(store=store, adapter=adapter_404, allowed_roots=[tmp_path])
    job_404 = _enqueue_and_claim(store, src, owner_id="w1")
    assert orch_404.process_job(job_404, owner_id="w1") is False
    assert adapter_404.video_dl_calls == 1


@pytest.mark.parametrize("corrupt_part", [False, True])
def test_colab_bridge_download_video_recovers_by_verified_parts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corrupt_part: bool,
):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    original = bytes(range(41))
    (runtime / "output_video.mp4").write_bytes(original)
    dest_dir = tmp_path / "local_out"
    downloads: list[str] = []

    def fake_download(argv, **_kwargs):
        remote_name = argv[-2].removeprefix("content/")
        target = Path(argv[-1])
        downloads.append(remote_name)
        if remote_name == "output_video.mp4":
            return 1, "", "413 Payload Too Large"
        data = (runtime / remote_name).read_bytes()
        if corrupt_part and remote_name.endswith("_2"):
            data = bytes([data[0] ^ 1]) + data[1:]
        target.write_bytes(data)
        return 0, "", ""

    def fake_exec(_session_name, argv, **_kwargs):
        checked = colab_bridge._validate_argv(argv)
        result = subprocess.run(
            [sys.executable, *checked[1:]],
            cwd=runtime,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.returncode == 0, result.stdout + result.stderr

    monkeypatch.setattr(colab_bridge, "_DOWNLOAD_CHUNK_BYTES", 8)
    monkeypatch.setattr(colab_bridge, "to_wsl_path", str)
    monkeypatch.setattr(colab_bridge, "_wait_interruptible", lambda *_a, **_k: False)
    monkeypatch.setattr(colab_bridge, "_run_wsl_colab_argv", fake_download)
    monkeypatch.setattr(colab_bridge, "exec_argv", fake_exec)

    ok, detail = colab_bridge.download_file("cjob_dlparts", "output_video.mp4", dest_dir)

    assert downloads[0] == "output_video.mp4"
    assert len(downloads) == 7  # 1 failed direct + 6 chunks (8+8+8+8+8+1)
    assert not list(runtime.glob(".autodub_dl_*"))
    assert ok is not corrupt_part
    if corrupt_part:
        assert "SHA256" in detail
        assert not (dest_dir / "output_video.mp4").exists()
    else:
        assert Path(detail).read_bytes() == original


def test_run_argv_monitored_retries_launch_drops_and_backs_off_poll_failures(monkeypatch: pytest.MonkeyPatch):
    waits: list[float] = []
    launch_tries = {"n": 0}
    poll_tries = {"n": 0}

    monkeypatch.setattr(colab_bridge, "_wait_interruptible", lambda seconds, **_k: waits.append(seconds) or False)

    def fake_run(_args, *, stdin_text, **_kwargs):
        if "AUTODUB_LAUNCH_JSON:" in stdin_text:
            launch_tries["n"] += 1
            if launch_tries["n"] <= 3:
                return 1, "", "RuntimeError: Connection was lost."
            return 0, 'AUTODUB_LAUNCH_JSON:{"launched": true, "sup_pid": 99}', ""
        poll_tries["n"] += 1
        if poll_tries["n"] <= 3:
            return 1, "", "502 Bad Gateway"
        return 0, "AUTODUB_POLL_JSON:" + json.dumps({"done": True, "returncode": 0, "log_tail": "ok"}), ""

    monkeypatch.setattr(colab_bridge, "_run_wsl_colab_argv", fake_run)

    ok, output = colab_bridge.run_argv_monitored(
        "cjoblaunchretry",
        ["tar", "-xzf", "/content/cloud_bundle.tar.gz"],
        timeout=180,
        poll_interval_seconds=2.0,
        max_poll_interval_seconds=30.0,
    )

    assert ok is True
    assert output == "ok"
    assert launch_tries["n"] == 4
    assert poll_tries["n"] == 4
    # Launch backoffs: 2.0, 4.0, 6.0; then initial poll wait 2.0, then poll-failure backoffs 2.0, 3.0, 4.5
    assert waits == pytest.approx([2.0, 4.0, 6.0, 2.0, 2.0, 3.0, 4.5])


def test_cloud_default_female_male_voices_are_trucly_and_haidang(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from backend.cloud.cloud_security import ALLOWED_VOICES, validate_voice
    from backend.cloud.cloud_telegram_bot import resolve_voice_choice
    from backend.cloud.gpu_scripts import full_pipeline

    assert "vieneu-trucly" in ALLOWED_VOICES
    assert "vieneu-haidang" in ALLOWED_VOICES
    assert validate_voice("vieneu-trucly") == "vieneu-trucly"
    assert validate_voice("vieneu-haidang") == "vieneu-haidang"
    assert resolve_voice_choice("trucly") == "vieneu-trucly"
    assert resolve_voice_choice("nu") == "vieneu-trucly"
    assert resolve_voice_choice("haidang") == "vieneu-haidang"
    assert resolve_voice_choice("nam") == "vieneu-haidang"

    assert full_pipeline.VOICE_FEMALE_PARAM == "vieneu-trucly"
    assert full_pipeline.VOICE_MALE_PARAM == "vieneu-haidang"
    assert full_pipeline.DEFAULT_V1_RUNTIME_PROFILE["auto_voice"]["female_voice_id"] == "vieneu-trucly"
    assert full_pipeline.DEFAULT_V1_RUNTIME_PROFILE["auto_voice"]["male_voice_id"] == "vieneu-haidang"

    monkeypatch.setenv("AUTODUB_WORKSPACE", str(tmp_path / "empty_ws"))
    orch = CloudOrchestrator(store=CloudJobStore(tmp_path / "jobs.db", rollout_controlled=False))
    profile = orch._build_v1_runtime_profile()
    assert profile["auto_voice"]["female_voice_id"] == "vieneu-trucly"
    assert profile["auto_voice"]["male_voice_id"] == "vieneu-haidang"

    manual_f = full_pipeline.resolve_cloud_voice_choice(
        "vieneu-trucly", [], lock_path=tmp_path / "manual_f.json"
    )
    manual_m = full_pipeline.resolve_cloud_voice_choice(
        "vieneu-haidang", [], lock_path=tmp_path / "manual_m.json"
    )
    assert manual_f["detected_gender"] == "female"
    assert manual_m["detected_gender"] == "male"

    repo_root = Path(__file__).resolve().parents[1]
    html = (repo_root / "backend" / "templates" / "cloud_dashboard.html").read_text(encoding="utf-8")
    assert 'value="vieneu-trucly"' in html
    assert 'value="vieneu-haidang"' in html
    reqs = (repo_root / "backend" / "cloud" / "gpu_scripts" / "requirements_cloud.txt").read_text(encoding="utf-8")
    assert "vieneu==3.8.5" in reqs
    assert "transformers==4.57.6" in reqs
    assert "safetensors==0.8.0" in reqs
    manifest = json.loads(
        (repo_root / "backend" / "cloud" / "gpu_scripts" / "cloud_env_manifest.json").read_text(encoding="utf-8")
    )
    pinned = {item["package"]: item["version"] for item in manifest["pinned_packages"]}
    assert pinned["vieneu"] == "3.8.5"
    assert pinned["transformers"] == "4.57.6"
    assert pinned["safetensors"] == "0.8.0"


@pytest.mark.parametrize(("voice_id", "expected_param"), [("vieneu-trucly", "Trúc Ly"), ("vieneu-haidang", "Hải Đăng")])
def test_cloud_step5_synthesizes_and_resynthesizes_with_vieneu(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    voice_id: str,
    expected_param: str,
):
    from backend.cloud.gpu_scripts import full_pipeline

    vieneu_calls: list[tuple[str, str]] = []
    released = {"count": 0}

    def fake_vieneu(text, voice_param, out_file, *, max_retries=2):
        vieneu_calls.append((text, voice_param))
        Path(out_file).write_bytes(b"ID3" + b"\x00" * 300)
        return True

    def fake_validate(path, **_kw):
        return 0.6 if "_r1" in str(path) else 2.2

    monkeypatch.setattr(full_pipeline, "generate_vieneu_tts_single", fake_vieneu)
    monkeypatch.setattr(full_pipeline, "_release_cloud_vieneu_tts", lambda: released.__setitem__("count", released["count"] + 1))
    monkeypatch.setattr(full_pipeline, "_trim_tts_silence_in_process", lambda p: p)
    monkeypatch.setattr(full_pipeline, "validate_tts_audio_file", fake_validate)
    monkeypatch.setattr(full_pipeline, "_shorten_translation_for_timing", lambda *_a, **_k: "Câu đã rút gọn")
    monkeypatch.setattr(
        full_pipeline,
        "generate_single_tts",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("Edge TTS must not be called for VieNeu voice")),
    )
    monkeypatch.setattr(
        full_pipeline,
        "generate_capcut_tts_single",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("CapCut TTS must not be called for VieNeu voice")),
    )

    segments = [
        {"id": 1, "start": 0.0, "end": 1.0, "text": "第一句", "translated_text": "Câu đầu tiên hơi dài cần rút gọn"},
        {"id": 2, "start": 1.1, "end": 5.0, "text": "第二句", "translated_text": "Câu thứ hai vừa đủ"},
    ]
    summary = full_pipeline.step5_generate_tts(
        segments,
        voice_id,
        str(tmp_path / f"tts_{voice_id}"),
        video_duration=6.0,
    )

    assert summary["tts_engine"] == "vieneu_tts"
    assert summary["tts_voice"] == voice_id
    assert summary["verified_count"] == 2
    assert summary["fallback_used"] is False
    assert all(seg["tts_engine_used"] == "vieneu_tts" for seg in segments)
    assert released["count"] == 1
    assert ("Câu đầu tiên hơi dài cần rút gọn", expected_param) in vieneu_calls
    assert ("Câu đã rút gọn", expected_param) in vieneu_calls
    assert ("Câu thứ hai vừa đủ", expected_param) in vieneu_calls

