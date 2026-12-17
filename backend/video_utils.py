import os
import sys
import subprocess
from batch_control import run as run_batch_subprocess, stop_check as batch_stop_check
import time
import logging
from typing import Optional
from v1_integrity_errors import FrozenConfigError
try:
    from .v1_stage_metrics import stage
except ImportError:
    from v1_stage_metrics import stage
logger = logging.getLogger(__name__)
import io
if isinstance(sys.stdout, io.TextIOWrapper):
    try: sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception as _phase6_exc: logger.debug('Suppressed error in video_utils.module (sys.stdout.reconfigure): %s', type(_phase6_exc).__name__, exc_info=False)
if isinstance(sys.stderr, io.TextIOWrapper):
    try: sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception as _phase6_exc: logger.debug('Suppressed error in video_utils.module (sys.stderr.reconfigure): %s', type(_phase6_exc).__name__, exc_info=False)

# Windows flag to hide terminal windows
CREATE_NO_WINDOW = 0x08000000 if sys.platform == 'win32' else 0
import ffmpeg

def extract_audio_from_video(video_path, output_audio_path):
    """
    Trích xuất âm thanh từ video dưới dạng file .wav chất lượng cao (44.1kHz, Stereo)
    để vừa dùng cho Whisper (tự downsample), vừa dùng cho Demucs để nhạc nền trong vắt.
    """
    print(f"Extracting high-quality audio from {video_path}...")
    try:
        cmd = (
            ffmpeg
            .input(str(video_path))
            .output(str(output_audio_path), acodec='pcm_s16le', ac=2, ar='44100')
            .overwrite_output()
            .compile()
        )
        run_batch_subprocess(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
        return True
    except ffmpeg.Error as e:
        print("FFmpeg extract audio error:", e)
        return False

def v1_output_fps_cap(source_fps):
    """Return the capped output frame rate, or None to keep the source rate."""
    from config.env import env_float
    cap = env_float("V1_MAX_OUTPUT_FPS", 60.0)
    fps = float(source_fps or 0.0)
    if cap <= 0 or fps <= cap + 0.5:
        return None
    if cap >= 60 and abs(fps / 30 - round(fps / 30)) < 0.02 and abs(fps / 60 - round(fps / 60)) >= 0.02:
        return 30.0
    return float(cap)


def v1_output_size(width, height):
    """Scale sources above 1080p down to a 1080 short side (NVENC H.264 max 4096 px)."""
    from config.env import env_int
    short_cap = env_int("V1_MAX_OUTPUT_SHORT_SIDE", 1080)
    width, height = int(width), int(height)
    ratio = 1.0
    if short_cap > 0 and min(width, height) > short_cap:
        ratio = short_cap / min(width, height)
    if max(width, height) * ratio > 4096:
        ratio = 4096 / max(width, height)
    if ratio >= 1.0:
        return width, height
    return int(width * ratio) // 2 * 2, int(height * ratio) // 2 * 2


def separate_vocals_demucs(
    input_audio_path,
    output_dir,
    segment_seconds=None,
    timeout_seconds=None,
    separation_mode=None,
):
    """
    Tách vocal ra khỏi nhạc nền cho Tool V1.
    Ưu tiên sử dụng mô hình BS-RoFormer (SDR 12.97dB) để giữ nguyên 90-95% chất lượng nhạc nền,
    tự động fallback sang Demucs chất lượng cao (overlap 0.25, shifts 1) nếu cần.
    Hỗ trợ chế độ 'bypass' (giữ 100% âm thanh gốc) theo cấu hình.
    """
    import subprocess
    import sys
    import os
    import json
    import threading
    from ai.v1_model_policy import current_v1_model_policy

    # Resolve đường dẫn tuyệt đối để tránh lỗi ký tự đặc biệt và ".."
    input_audio_path = os.path.abspath(input_audio_path)
    output_dir = os.path.abspath(output_dir)

    if not os.path.exists(input_audio_path):
        raise FileNotFoundError(f"File audio không tồn tại để bóc tách vocal: {input_audio_path}")

    # Ưu tiên separation_mode truyền trực tiếp từ caller
    if separation_mode:
        sep_mode = str(separation_mode).strip().lower()
    else:
        try:
            from audio_settings import get_audio_settings
            audio_cfg = get_audio_settings()
            sep_mode = audio_cfg.get("separation_mode", "roformer")
        except Exception:
            sep_mode = "roformer"

        try:
            from job_config_service import get_frozen_config
            frozen = get_frozen_config(input_audio_path) or get_frozen_config(output_dir)
            if frozen and "separation_mode" in frozen.get("effective_config", {}):
                sep_mode = frozen["effective_config"]["separation_mode"]
        except Exception as _phase6_exc:
            logger.warning('Suppressed error in video_utils.separate_vocals_demucs (get_frozen_config): %s', type(_phase6_exc).__name__, exc_info=False)
            raise FrozenConfigError("Không xác minh được snapshot tách âm; chưa chạy job.") from _phase6_exc

        env_sep = os.getenv("V1_SEPARATOR_BACKEND", "").strip().lower()
        if env_sep:
            sep_mode = env_sep

    if sep_mode == "bypass":
        print(f"[SEPARATION] Chế độ Bypass: Giữ nguyên toàn bộ âm thanh gốc (bao gồm cả lời nói gốc). Không tách lời bằng AI.")
        try:
            from job_tracker import record_separator_info
            record_separator_info({
                "engine": "bypass",
                "model": "none",
                "status": "bypassed",
            })
        except Exception as _phase6_exc:
            logger.warning('Suppressed error in video_utils.separate_vocals_demucs (record_separator_info): %s', type(_phase6_exc).__name__, exc_info=False)
        return input_audio_path, input_audio_path

    import shared_state
    if getattr(shared_state, "stop_requested", False):
        raise RuntimeError("Tác vụ tách âm bị hủy: Lệnh dừng được yêu cầu.")

    scope_stop = batch_stop_check.get()
    has_explicit_timeout = timeout_seconds is not None and float(timeout_seconds) > 0
    total_timeout = float(timeout_seconds) if has_explicit_timeout else 900.0
    try:
        import soundfile as _sf
        _info = _sf.info(input_audio_path)
        if _info.duration > 0 and not has_explicit_timeout:
            total_timeout = max(total_timeout, float(_info.duration) * 2.5 + 120.0)
    except Exception as _phase6_exc:
        logger.warning('Suppressed error in video_utils.separate_vocals_demucs (_sf.info): %s', type(_phase6_exc).__name__, exc_info=False)

    policy = current_v1_model_policy()
    from v1_separator_lock import separator_gpu_lock

    class _SeparatorCancellation(RuntimeError):
        """A scoped cancellation signal; do not start a second GPU fallback."""

    class _SeparatorCleanupError(RuntimeError):
        """Fail closed when worker teardown cannot be verified."""

    def _check_separator_stop(*, before_launch=False):
        try:
            requested = (getattr(shared_state, "stop_requested", False)
                         or (scope_stop is not None and scope_stop()))
        except Exception as stop_exc:
            raise _SeparatorCancellation(
                "Tác vụ tách âm bị hủy: không xác minh được lệnh dừng."
            ) from stop_exc
        if requested:
            message = ("Tác vụ tách âm bị hủy trước khi khởi chạy worker."
                       if before_launch else "Tác vụ tách âm bị hủy theo yêu cầu dừng.")
            raise _SeparatorCancellation(message)

    def _run_cancellable_proc(cmd, t_limit):
        _check_separator_stop(before_launch=True)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
        proc_deadline = time.monotonic() + float(t_limit)
        stdout_chunks = []
        stderr_chunks = []

        def _terminate_worker_tree_impl():
            tree_error = None

            def taskkill_tree():
                command = ["taskkill", "/PID", str(proc.pid), "/T", "/F"]
                result = subprocess.run(
                    command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW, timeout=10, check=False,
                )
                if result.returncode != 0:
                    raise subprocess.CalledProcessError(result.returncode, command)

            if os.name == "nt" and proc.poll() is None:
                try:
                    taskkill_tree()
                except (OSError, subprocess.SubprocessError) as kill_exc:
                    tree_error = kill_exc
                    logger.warning("Could not taskkill separator process tree (%s)", type(kill_exc).__name__)
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    try:
                        taskkill_tree()
                        tree_error = None
                    except (OSError, subprocess.SubprocessError) as kill_exc:
                        tree_error = kill_exc
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=2.0)
            if tree_error is not None:
                # Reaping the launcher alone does not prove its descendants stopped.
                raise RuntimeError("Không xác nhận được taskkill /T cho cây worker.") from tree_error

        def _terminate_worker_tree():
            try:
                _terminate_worker_tree_impl()
            except Exception as cleanup_exc:
                raise _SeparatorCleanupError(
                    "Không xác minh được cây worker tách âm đã dừng; không chạy GPU fallback."
                ) from cleanup_exc

        def _drain(pipe, collector):
            try:
                for line in iter(pipe.readline, ''):
                    collector.append(line)
                    text = line.strip()
                    if text and any(marker in text.lower() for marker in (
                        "gpu:", "nguồn:", "đã nạp model", "bắt đầu suy luận",
                        "tách âm hoàn tất", "error", "warning",
                    )):
                        logger.info("[SEPARATOR_WORKER] %s", text[-1000:])
                pipe.close()
            except Exception as _phase6_exc:
                logger.warning('Suppressed error in video_utils._drain (iter): %s', type(_phase6_exc).__name__, exc_info=False)

        t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
        t_out.start()
        t_err.start()

        while True:
            ret = proc.poll()
            if ret is not None:
                t_out.join(timeout=2.0)
                t_err.join(timeout=2.0)
                return ret, "".join(stdout_chunks), "".join(stderr_chunks)

            try:
                _check_separator_stop()
            except BaseException:
                try:
                    _terminate_worker_tree()
                finally:
                    t_out.join(timeout=2.0)
                    t_err.join(timeout=2.0)
                raise

            if time.monotonic() >= proc_deadline:
                try:
                    _terminate_worker_tree()
                finally:
                    t_out.join(timeout=2.0)
                    t_err.join(timeout=2.0)
                detail = "".join(stderr_chunks[-8:]).strip()[-1200:]
                suffix = f" Chi tiết cuối: {detail}" if detail else ""
                raise TimeoutError(f"Tiến trình tách âm timeout sau {t_limit:.1f}s.{suffix}")

            time.sleep(0.3)

    # 1. THỬ TÁCH BẰNG BS-ROFORMER (Phương án B - Đỉnh cao chất lượng)
    if sep_mode in ("auto", "roformer"):
        roformer_py = policy.separator_python_path()
        worker_script = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "model_workers",
            "v1_separator_worker.py",
        )
        model_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "models",
            "v1",
            "source-separation",
        )
        model_name = policy.separator_model
        model_ckpt = os.path.join(model_dir, model_name)

        if not (roformer_py.is_file() and os.path.isfile(worker_script) and os.path.isfile(model_ckpt)):
            err_msg = (
                f"BS-RoFormer thiếu thành phần bắt buộc: "
                f"python={roformer_py.is_file()}, worker={os.path.isfile(worker_script)}, model={os.path.isfile(model_ckpt)}"
            )
            if sep_mode == "roformer":
                raise RuntimeError(err_msg)
            print(f"{err_msg}. Chuyển sang Demucs...")
        else:
            roformer_out_dir = os.path.join(output_dir, "bs_roformer")
            os.makedirs(roformer_out_dir, exist_ok=True)
            print(f"Bắt đầu tách âm thanh bằng BS-RoFormer ({model_name}) native FP16...")
            try:
                def _record_roformer_success(data):
                    v_path = data.get("vocals_path")
                    bg_path = data.get("background_path")
                    if v_path and bg_path and os.path.isfile(v_path) and os.path.isfile(bg_path):
                        print(f"BS-RoFormer tách thành công! Nhạc nền sạch: {bg_path}")
                        try:
                            from job_tracker import record_separator_info
                            record_separator_info({
                                "engine": "bs_roformer",
                                "engine_requested": sep_mode,
                                "model": model_name,
                                "device": data.get("device", "cuda"),
                                "device_name": data.get("device_name", ""),
                                "fp_mode": data.get("fp_mode", "fp32"),
                                "inference_time_s": data.get("inference_time_s"),
                                "total_time_s": data.get("total_time_s"),
                                "peak_vram_mb": data.get("peak_vram_mb"),
                                "vocals_path": v_path,
                                "bgm_path": bg_path,
                                "cache_hit": bool(data.get("warm_reused", False)),
                            })
                        except Exception as _phase6_exc:
                            logger.warning('Suppressed error in video_utils.separate_vocals_demucs (record_separator_info): %s', type(_phase6_exc).__name__, exc_info=False)
                        return v_path, bg_path
                    return None

                cmd_roformer = [
                    str(roformer_py),
                    worker_script,
                    "--input-audio", input_audio_path,
                    "--output-dir", roformer_out_dir,
                    "--model-dir", model_dir,
                    "--model-name", model_name,
                    "--use-fp16",
                ]
                _keep_warm_default = "0" if os.getenv("PYTEST_CURRENT_TEST") else "1"
                use_warm_sep = (
                    os.getenv("V1_SEPARATOR_KEEP_WARM", _keep_warm_default).strip().lower() not in ("0", "false", "no")
                    and isinstance(subprocess.Popen, type)
                )
                _check_separator_stop(before_launch=True)
                with separator_gpu_lock(timeout_seconds=total_timeout):
                    _check_separator_stop(before_launch=True)
                    if use_warm_sep:
                        try:
                            try:
                                from .ai.v1_separator_session import (
                                    close_session as _close_warm_sep_session,
                                    run_separator_request,
                                )
                            except ImportError:
                                from ai.v1_separator_session import (
                                    close_session as _close_warm_sep_session,
                                    run_separator_request,
                                )
                            warm_data = run_separator_request(
                                roformer_py,
                                worker_script,
                                {
                                    "input_audio": os.path.abspath(input_audio_path),
                                    "output_dir": os.path.abspath(roformer_out_dir),
                                    "model_dir": os.path.abspath(model_dir),
                                    "model_name": model_name,
                                },
                                timeout=total_timeout,
                                check_stop=lambda: _check_separator_stop(before_launch=False),
                                creationflags=CREATE_NO_WINDOW,
                            )
                            if warm_data.get("success"):
                                pair = _record_roformer_success(warm_data)
                                if pair is not None:
                                    return pair
                            else:
                                logger.warning(
                                    "BS-RoFormer warm worker failed (%s); falling back to one-shot worker",
                                    warm_data.get("error", "unknown"),
                                )
                        except (_SeparatorCancellation, _SeparatorCleanupError, TimeoutError):
                            raise
                        except Exception as warm_err:
                            try:
                                _close_warm_sep_session()
                            except Exception:
                                pass
                            logger.warning(
                                "BS-RoFormer warm session unavailable (%s); falling back to one-shot worker",
                                warm_err,
                            )
                    try:
                        try:
                            from .ai.v1_separator_session import ensure_windows_medium_integrity
                        except ImportError:
                            from ai.v1_separator_session import ensure_windows_medium_integrity
                        ensure_windows_medium_integrity(roformer_py)
                    except Exception:
                        pass
                    ret_code, stdout_str, stderr_str = _run_cancellable_proc(cmd_roformer, total_timeout)
                if ret_code == 0:
                    for line in reversed(stdout_str.strip().splitlines()):
                        line = line.strip()
                        if line.startswith("{") and line.endswith("}"):
                            try:
                                data = json.loads(line)
                                if data.get("success"):
                                    pair = _record_roformer_success(data)
                                    if pair is not None:
                                        return pair
                            except json.JSONDecodeError as _phase6_exc:
                                logger.warning('Suppressed error in video_utils.separate_vocals_demucs (json.loads): %s', type(_phase6_exc).__name__, exc_info=False)
                err_detail = stderr_str.strip() or f"exit code {ret_code}"
                if sep_mode == "roformer":
                    raise RuntimeError(f"BS-RoFormer worker thất bại: {err_detail}")
                print(f"BS-RoFormer gặp sự cố ({err_detail}), tự động fallback sang Demucs...")
            except (_SeparatorCancellation, _SeparatorCleanupError, TimeoutError):
                # An explicit local deadline/cancellation is not a recoverable model error.
                raise
            except Exception as r_err:
                if sep_mode == "roformer":
                    raise
                print(f"BS-RoFormer exception ({r_err}), tự động fallback sang Demucs...")

    # 2. FALLBACK SANG DEMUCS CHẤT LƯỢNG CAO (GPU CUDA BẮT BUỘC)
    print(f"Bắt đầu tách âm thanh bằng Demucs ({policy.demucs_model})...")
    venv_python = os.path.join(os.path.dirname(os.path.abspath(__file__)), "venv", "Scripts", "python.exe")
    if not os.path.exists(venv_python):
        venv_python = sys.executable

    # Kiểm tra CUDA trong chính venv chạy Demucs
    try:
        check_cuda = subprocess.run(
            [venv_python, "-c", "import torch; print(torch.cuda.is_available())"],
            capture_output=True, text=True, timeout=10, creationflags=CREATE_NO_WINDOW
        )
        has_cuda = check_cuda.stdout.strip().lower() == "true"
    except Exception:
        import torch
        has_cuda = torch.cuda.is_available()

    if not has_cuda:
        raise RuntimeError("GPU CUDA không khả dụng trên môi trường Demucs. Tách âm Demucs trên Tool V1 yêu cầu GPU, không chạy trên CPU.")

    model_name = policy.demucs_model
    device_args = ["-d", "cuda"]

    cmd = [
        venv_python, "-m", "demucs",
        input_audio_path,
        "-n", model_name,
        "--two-stems", "vocals",
        "--shifts", "1",
        "--overlap", "0.25",
        "-o", output_dir
    ]
    if segment_seconds is not None:
        segment_seconds = float(segment_seconds)
        if segment_seconds <= 0:
            raise ValueError("segment_seconds must be positive")
        cmd.extend(["--segment", "{:g}".format(segment_seconds)])
    cmd += device_args

    base_name = os.path.splitext(os.path.basename(input_audio_path))[0]
    demucs_out_dir = os.path.join(output_dir, model_name, base_name)
    vocals_path = os.path.join(demucs_out_dir, "vocals.wav")
    no_vocals_path = os.path.join(demucs_out_dir, "no_vocals.wav")

    # Dọn dẹp file cũ nếu có để tránh stale artifacts
    for old_f in (vocals_path, no_vocals_path):
        try:
            if os.path.isfile(old_f):
                os.remove(old_f)
        except Exception as _phase6_exc:
            logger.warning('Suppressed error in video_utils.separate_vocals_demucs (os.path.isfile): %s', type(_phase6_exc).__name__, exc_info=False)

    demucs_start_epoch = time.time()
    with separator_gpu_lock(timeout_seconds=total_timeout):
        if getattr(shared_state, "stop_requested", False):
            raise RuntimeError("Tác vụ tách âm bị hủy: Lệnh dừng được yêu cầu.")
        ret_code, stdout_str, stderr_str = _run_cancellable_proc(cmd, total_timeout)
        if ret_code != 0:
            raise RuntimeError(f"Demucs GPU thất bại (mã thoát {ret_code}): {stderr_str.strip()}")

    if os.path.exists(vocals_path) and os.path.exists(no_vocals_path):
        if os.path.getmtime(vocals_path) >= demucs_start_epoch - 2.0 and os.path.getmtime(no_vocals_path) >= demucs_start_epoch - 2.0:
            print(f"Demucs tách thành công! Vocals: {vocals_path}")
            try:
                from job_tracker import record_separator_info
                record_separator_info({
                    "engine": "demucs",
                    "engine_requested": sep_mode,
                    "model": model_name,
                    "device": "cuda",
                    "total_time_s": round(time.time() - demucs_start_epoch, 2),
                    "vocals_path": vocals_path,
                    "bgm_path": no_vocals_path,
                    "cache_hit": False,
                })
            except Exception as _phase6_exc:
                logger.warning('Suppressed error in video_utils.separate_vocals_demucs (record_separator_info): %s', type(_phase6_exc).__name__, exc_info=False)
            return vocals_path, no_vocals_path

    # Fallback kiểm tra trong output_dir nhưng bắt buộc file phải tạo sau demucs_start_epoch
    for root, dirs, files in os.walk(output_dir):
        if "vocals.wav" in files and "no_vocals.wav" in files:
            v_p = os.path.join(root, "vocals.wav")
            nv_p = os.path.join(root, "no_vocals.wav")
            if os.path.getmtime(v_p) >= demucs_start_epoch - 2.0 and os.path.getmtime(nv_p) >= demucs_start_epoch - 2.0:
                try:
                    from job_tracker import record_separator_info
                    record_separator_info({
                        "engine": "demucs",
                        "engine_requested": sep_mode,
                        "model": model_name,
                        "device": "cuda",
                        "total_time_s": round(time.time() - demucs_start_epoch, 2),
                        "vocals_path": v_p,
                        "bgm_path": nv_p,
                        "cache_hit": False,
                    })
                except Exception as _phase6_exc:
                    logger.warning('Suppressed error in video_utils.separate_vocals_demucs (record_separator_info): %s', type(_phase6_exc).__name__, exc_info=False)
                return v_p, nv_p

    raise RuntimeError(f"Demucs chạy xong nhưng không tìm thấy file output mới tại {demucs_out_dir}")

def mix_audio_pydub(
    original_audio_path,
    dubbing_audio_files,
    output_mixed_audio_path,
    original_volume_db=None,
    dubbing_volume_db=None,
    ducking_mode=None,
    strict=False,
    explicit=False,
    **kwargs,
):
    """
    Trộn âm thanh bằng PyDub. Điều chỉnh âm lượng nhạc nền và giọng đọc AI theo cấu hình mixer.
    """
    if strict and not dubbing_audio_files:
        raise ValueError("strict=True: Danh sách file lồng tiếng (dubbing_audio_files) rỗng.")

    try:
        from audio_settings import get_audio_settings
        _cfg = get_audio_settings()
        if not explicit and (original_volume_db is None or original_volume_db in (-2, -5)):
            original_volume_db = _cfg.get("bgm_volume_db", -2.0)
        if not explicit and (dubbing_volume_db is None or dubbing_volume_db == 1):
            dubbing_volume_db = _cfg.get("dubbing_volume_db", 1.0)
        if not ducking_mode:
            ducking_mode = _cfg.get("ducking_mode", "soft")
    except Exception:
        if original_volume_db is None: original_volume_db = -2.0
        if dubbing_volume_db is None: dubbing_volume_db = 1.0
        if not ducking_mode: ducking_mode = "soft"

    # Kiểm tra frozen config nếu chưa có ducking_mode cụ thể
    if not ducking_mode or not explicit:
        try:
            from job_config_service import get_frozen_config
            frozen = get_frozen_config(output_mixed_audio_path) or get_frozen_config(original_audio_path)
            if frozen and "ducking_mode" in frozen.get("effective_config", {}):
                ducking_mode = frozen["effective_config"]["ducking_mode"]
        except Exception as _phase6_exc:
            logger.warning('Suppressed error in video_utils.mix_audio_pydub (get_frozen_config): %s', type(_phase6_exc).__name__, exc_info=False)
            raise FrozenConfigError("Không xác minh được snapshot mixer; chưa hòa âm.") from _phase6_exc

    print(f"Mixing audio tracks using adaptive pydub (BGM={original_volume_db}dB, Dubbing={dubbing_volume_db}dB, Ducking={ducking_mode})...")
    original_popen = None
    try:
        import subprocess
        # Ngăn pydub nháy màn hình đen ffmpeg liên tục trên Windows
        original_popen = subprocess.Popen
        class PopenNoWindow(original_popen):
            def __init__(self, *args, **kwargs):
                if hasattr(subprocess, 'CREATE_NO_WINDOW'):
                    kwargs['creationflags'] = kwargs.get('creationflags', 0) | subprocess.CREATE_NO_WINDOW
                super().__init__(*args, **kwargs)
        subprocess.Popen = PopenNoWindow
        
        from v1_audio_mixer import mix_adaptive_audio
        result = mix_adaptive_audio(
            bgm_path=original_audio_path,
            dubbing_audio_files=dubbing_audio_files,
            output_path=output_mixed_audio_path,
            base_bgm_gain_db=original_volume_db,
            base_voice_gain_db=dubbing_volume_db,
            ducking_mode=ducking_mode,
        )
        try:
            from job_tracker import record_mixer_info
            record_mixer_info({
                "ducking_mode": ducking_mode,
                "bgm_volume_db": original_volume_db,
                "dubbing_volume_db": dubbing_volume_db,
            })
        except Exception as _phase6_exc:
            logger.warning('Suppressed error in video_utils.mix_audio_pydub (record_mixer_info): %s', type(_phase6_exc).__name__, exc_info=False)
        return result
    except Exception as e:
        # A background-only file must never masquerade as a successful dub.
        raise RuntimeError("Adaptive mix failed; dubbed audio was not published") from e
    finally:
        if original_popen is not None:
            subprocess.Popen = original_popen

def clean_stale_temp_files(max_age_hours: float = 24.0) -> int:
    """
    Dọn dẹp các tệp tạm thời tồn đọng quá max_age_hours trong temp_subs và các thư mục cache.
    Trả về số lượng file đã dọn dẹp.
    """
    cleaned = 0
    now = time.time()
    max_age_sec = max_age_hours * 3600.0

    # 1. Quét dọn temp_subs
    base_dir = os.path.dirname(os.path.abspath(__file__))
    temp_subs_dir = os.path.join(base_dir, "temp_subs")
    if os.path.isdir(temp_subs_dir):
        try:
            for item in os.listdir(temp_subs_dir):
                item_path = os.path.join(temp_subs_dir, item)
                if os.path.isfile(item_path):
                    try:
                        if (now - os.path.getmtime(item_path)) > max_age_sec:
                            os.remove(item_path)
                            cleaned += 1
                    except OSError as _phase6_exc:
                        logger.warning('Suppressed error in video_utils.clean_stale_temp_files (os.path.getmtime): %s', type(_phase6_exc).__name__, exc_info=False)
        except Exception as _phase6_exc:
            logger.warning('Suppressed error in video_utils.clean_stale_temp_files (os.listdir): %s', type(_phase6_exc).__name__, exc_info=False)

    # 2. Quét dọn .v1_ocr_cache trong các ổ đĩa và workspace phổ biến
    candidate_cache_dirs = [
        r"D:\workspace\downloads\.v1_ocr_cache",
        r"D:\video phôi\.v1_ocr_cache",
        os.path.join(base_dir, "workspace", ".v1_ocr_cache"),
    ]
    for c_dir in candidate_cache_dirs:
        if os.path.isdir(c_dir):
            try:
                for item in os.listdir(c_dir):
                    item_path = os.path.join(c_dir, item)
                    if os.path.isfile(item_path):
                        try:
                            if (now - os.path.getmtime(item_path)) > max_age_sec:
                                os.remove(item_path)
                                cleaned += 1
                        except OSError as _phase6_exc:
                            logger.warning('Suppressed error in video_utils.clean_stale_temp_files (os.path.getmtime): %s', type(_phase6_exc).__name__, exc_info=False)
            except Exception as _phase6_exc:
                logger.warning('Suppressed error in video_utils.clean_stale_temp_files (os.listdir): %s', type(_phase6_exc).__name__, exc_info=False)

    if cleaned > 0:
        logger.info(f"[CLEANUP] Đã dọn dẹp {cleaned} tệp tạm cũ (> {max_age_hours}h).")
    return cleaned


def _srt_style(font_name, font_color, font_weight):
    """Use an opaque contrasting outline without changing the chosen text color."""
    import re
    color = str(font_color or '').strip()
    if re.fullmatch(r'#[0-9a-fA-F]{6}', color):
        color = '&H00' + color[5:7] + color[3:5] + color[1:3]
    match = re.fullmatch(r'&H([0-9a-fA-F]{6}|[0-9a-fA-F]{8})&?', color, re.I)
    value = match.group(1).zfill(8).upper() if match else '00000000'
    blue, green, red = (int(value[i:i + 2], 16) / 255 for i in (2, 4, 6))
    def linear(c):
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    luminance = .2126 * linear(red) + .7152 * linear(green) + .0722 * linear(blue)
    outline = '&H00000000' if luminance > .179 else '&H00FFFFFF'
    name = re.sub(r"[,:'\\\[\]\r\n]", ' ', str(font_name or 'Arial'))
    bold = -1 if font_weight > 1 else 0
    return (f'FontName={name},FontSize=14,PrimaryColour=&H{value},'
            f'OutlineColour={outline},BackColour=&H80000000,Bold={bold},'
            'Outline=0.7,Shadow=0.3,MarginV=40,BorderStyle=1')


@stage("render")
def process_video(
    video_path,
    srt_path,
    mixed_audio_path,
    output_video_path,
    font_name="Arial",
    font_color="&H00000000",
    font_weight=2,
    main_y_pct=0.75,
    delogo=True,
    timeout_seconds=None,
    metrics: Optional[dict] = None,
    **kwargs,
):
    """
    Dùng ffmpeg để chèn hardsub, xóa sạch watermark gốc và ghép âm thanh mới.
    """
    import shared_state
    if getattr(shared_state, 'stop_requested', False):
        print("Lệnh /stop đã được yêu cầu. Hủy render video.")
        return False

    video_path = os.fspath(video_path)
    srt_path = os.fspath(srt_path)
    mixed_audio_path = os.fspath(mixed_audio_path)
    output_video_path = os.fspath(output_video_path)

    render_deadline = None
    if timeout_seconds is not None:
        timeout_seconds = float(timeout_seconds)
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        render_deadline = time.monotonic() + timeout_seconds

    print("Processing final video with styled subtitles, auto-delogo and hardware encoder...")
    
    # Tự động dọn dẹp các tệp tạm cũ trước khi xử lý
    try:
        clean_stale_temp_files(max_age_hours=24.0)
    except Exception as _phase6_exc:
        logger.warning('Suppressed error in video_utils.process_video (clean_stale_temp_files): %s', type(_phase6_exc).__name__, exc_info=False)

    # Tạo bản copy an toàn ASCII ở thư mục temp_subs để FFmpeg filter subtitles không bị dính ký tự Unicode
    import shutil
    import uuid
    base_dir = os.path.dirname(os.path.abspath(__file__))
    temp_subs_dir = os.path.join(base_dir, "temp_subs")
    try:
        os.makedirs(temp_subs_dir, exist_ok=True)
    except Exception:
        temp_subs_dir = base_dir

    is_ass = srt_path.lower().endswith('.ass')
    unique_sub_name = f"temp_burn_{int(time.time())}_{uuid.uuid4().hex[:6]}" + (".ass" if is_ass else ".srt")
    safe_sub_path = os.path.join(temp_subs_dir, unique_sub_name)
    filter_script_path = None
    try:
        shutil.copy2(srt_path, safe_sub_path)
        srt_to_use = safe_sub_path
    except Exception:
        srt_to_use = srt_path
        
    srt_escaped = srt_to_use.replace('\\', '/').replace(':', '\\:').replace("'", "'\\\\\\''")
    
    style_str = _srt_style(font_name, font_color, font_weight)
        
    try:
        filter_parts = []
        try:
            from .v1_media_streams import probe_main_video, validate_video_output
        except ImportError:
            from v1_media_streams import probe_main_video, validate_video_output
        source_video = probe_main_video(video_path)
        original_w, original_h = source_video.width, source_video.height
        w, h = original_w, original_h
        if w <= 0 or h <= 0:
            raise ValueError("Invalid video dimensions")
        logger.info("V1 render size source=%dx%d output=%dx%d stream=%s cover_excluded=%s fps=%.6f",
                    original_w, original_h, w, h, source_video.index, source_video.has_cover, source_video.fps)
        
        # Xử lý tỷ lệ khung hình theo yêu cầu người dùng:
        # 1. Video đã có kích thước dọc 9:16 sẵn (|ratio - 9/16| <= 0.035): Giữ nguyên kích thước gốc,
        #    không chỉnh sửa gì cả (chỉ hạ kích thước nếu vượt trần phần cứng NVENC 4096px).
        # 2. Video không phải tỷ lệ 9:16 (ngang 16:9, 4:3, vuông 1:1, dọc 3:4/4:5): Lúc render tự động chuyển về khung dọc 9:16 (1080x1920)
        #    kết hợp nền mờ Blur Background giữ trọn vẹn chi tiết video gốc ở giữa.
        #    Đồng thời burn phụ đề trực tiếp lên foreground [v2] ở độ phân giải gốc để khớp 100% tọa độ che OCR tiếng Trung.
        orig_w, orig_h = w, h
        is_already_9_16 = abs((orig_w / orig_h) - (9.0 / 16.0)) <= 0.035
        output_fps = v1_output_fps_cap(source_video.fps)
        if output_fps:
            logger.info("V1 output fps capped %.3f -> %g", source_video.fps, output_fps)

        # Chuẩn bị subtitle filter (hỗ trợ solid_box, adaptive_box, localized_blur và frosted_blur)
        cover_style = str(kwargs.get("subtitle_cover_style") or os.getenv("V1_SUBTITLE_COVER_STYLE", "")).strip().lower()
        if not cover_style:
            try:
                import canvas_settings
                cover_style = str(canvas_settings.get_canvas_settings().get("sub_cover_style", "solid_box")).strip().lower()
            except Exception:
                cover_style = "solid_box"
        if cover_style not in ("solid_box", "frosted_blur", "adaptive_box", "localized_blur"):
            cover_style = "solid_box"

        base_sub_filter = f"subtitles='{srt_escaped}'" if is_ass else f"subtitles='{srt_escaped}':force_style='{style_str}'"

        # ASS carries the same source geometry/style as the text it describes.
        # This also protects legacy entrypoints that do not pass explicit boxes.
        from subtitle_blur import (read_ass_blur_metadata, build_localized_blur_filter,
                                   resolve_blur_settings, combine_blur_boxes)
        blur_meta = None
        if is_ass:
            with open(srt_to_use, "r", encoding="utf-8-sig") as blur_ass:
                blur_meta = read_ass_blur_metadata(blur_ass.read())
        if blur_meta is not None:
            cover_style = "localized_blur"
        if cover_style == "localized_blur":
            if "localized_blur_boxes" in kwargs:
                source_blur_boxes = kwargs["localized_blur_boxes"]
            elif blur_meta is not None:
                source_blur_boxes = blur_meta["boxes"]
            else:
                raise ValueError("Thiếu vùng phụ đề nguồn; hãy tạo lại ASS trước khi làm mờ")
            source_blur_boxes = combine_blur_boxes(
                source_blur_boxes, blur_meta.get("text_boxes", []) if blur_meta else [])
            source_blur_settings = resolve_blur_settings(
                kwargs.get("subtitle_blur_settings") or
                (blur_meta["settings"] if blur_meta is not None else None))

        last_blur_metrics = {}
        gpu_blur_w, gpu_blur_h = orig_w, orig_h
        gpu_pre_vf = ""
        gpu_post_vf = ""

        def _record_render_metrics(blur_path, enc_args, encode_seconds):
            if metrics is None:
                return
            encode_seconds = max(0.0, float(encode_seconds))
            encoder_name = str(enc_args[0])
            preset = None
            try:
                preset = enc_args[enc_args.index("-preset") + 1]
            except (ValueError, IndexError):
                pass
            render_metrics = dict(last_blur_metrics)
            render_metrics.update(
                blur_path=blur_path,
                encoder=f"{encoder_name} preset={preset}" if preset else encoder_name,
                encode_seconds=round(encode_seconds, 3),
            )
            source_duration = float(getattr(source_video, "duration", 0.0) or 0.0)
            if source_duration > 0 and encode_seconds > 0:
                render_metrics["realtime_factor"] = round(source_duration / encode_seconds, 3)
            effective_fps = float(output_fps or getattr(source_video, "fps", 0.0) or 0.0)
            if effective_fps > 0 and source_duration > 0 and encode_seconds > 0:
                render_metrics["render_fps"] = round(
                    effective_fps * source_duration / encode_seconds,
                    3,
                )
            if output_fps:
                render_metrics["output_fps"] = output_fps
            metrics.update(render_metrics)

        def _build_sub_filter(fw: int, fh: int, extra_post_blur: str = "") -> str:
            post_blur = (extra_post_blur + ",") if extra_post_blur else ""
            if cover_style == "localized_blur":
                blur_metrics = {}
                blur_filter = build_localized_blur_filter(
                    source_blur_boxes, fw, fh, source_blur_settings, metrics=blur_metrics)
                last_blur_metrics.clear()
                last_blur_metrics.update(blur_metrics)
                logger.info("V1 localized blur plan size=%dx%d metrics=%s", fw, fh, blur_metrics)
                return (blur_filter + "," if blur_filter else "") + post_blur + base_sub_filter
            elif cover_style == "frosted_blur" and 0.15 <= float(main_y_pct or 0.75) <= 0.96:
                band_y = max(0, int(fh * max(0.0, float(main_y_pct) - 0.04)) // 2 * 2)
                band_h = max(24, min(fh - band_y, int(fh * 0.14)) // 2 * 2)
                return (
                    f"split[sub_main][sub_band];"
                    f"[sub_band]crop={fw}:{band_h}:0:{band_y},boxblur=16:3[sub_blurred];"
                    f"[sub_main][sub_blurred]overlay=0:{band_y},{post_blur}{base_sub_filter}"
                )
            return post_blur + base_sub_filter

        def _build_delogo_filters(dw: int, dh: int):
            raw_delogo = kwargs.get("delogo_mode", delogo)
            if raw_delogo is False or raw_delogo is None:
                delogo_mode = "off"
            elif raw_delogo is True:
                delogo_mode = "corners"
            else:
                mode_s = str(raw_delogo).strip().lower()
                delogo_mode = mode_s if mode_s in ("off", "smart", "corners") else ("corners" if mode_s in ("1", "true", "on") else "off")
            if delogo_mode == "off" or dw <= 0 or dh <= 0:
                return []
            if delogo_mode == "smart":
                smart_filters = []
                for box in (kwargs.get("delogo_boxes") or [])[:4]:
                    if not isinstance(box, dict):
                        continue
                    try:
                        bx1 = max(2, min(dw - 12, int(round(float(box["x_pct"]) * dw)) - 2))
                        by1 = max(2, min(dh - 12, int(round(float(box["y_pct"]) * dh)) - 2))
                        bx2 = max(bx1 + 10, min(dw - 2, int(round(float(box["max_x_pct"]) * dw)) + 2))
                        by2 = max(by1 + 10, min(dh - 2, int(round(float(box["max_y_pct"]) * dh)) + 2))
                        bw = bx2 - bx1
                        bh = by2 - by1
                        if bw >= 8 and bh >= 8 and bx1 + bw <= dw - 1 and by1 + bh <= dh - 1:
                            smart_filters.append(f"delogo=x={bx1}:y={by1}:w={bw}:h={bh}")
                    except (TypeError, ValueError, KeyError):
                        continue
                return smart_filters
            try:
                br_w = max(int(dw * 0.19), 10)
                br_h = max(int(dh * 0.065), 10)
                br_x = dw - br_w - int(dw * 0.01)
                br_y = dh - br_h - int(dh * 0.01)

                bl_w = max(int(dw * 0.38), 10)
                bl_h = max(int(dh * 0.065), 10)
                bl_x = int(dw * 0.01)
                bl_y = dh - bl_h - int(dh * 0.01)

                tl_w = max(int(dw * 0.20), 10)
                tl_h = max(int(dh * 0.055), 10)
                tl_x = int(dw * 0.01)
                tl_y = int(dh * 0.01)

                tr_w = max(int(dw * 0.32), 10)
                tr_h = max(int(dh * 0.055), 10)
                tr_x = dw - tr_w - int(dw * 0.01)
                tr_y = int(dh * 0.01)

                return [
                    f"delogo=x={br_x}:y={br_y}:w={br_w}:h={br_h}",
                    f"delogo=x={bl_x}:y={bl_y}:w={bl_w}:h={bl_h}",
                    f"delogo=x={tl_x}:y={tl_y}:w={tl_w}:h={tl_h}",
                    f"delogo=x={tr_x}:y={tr_y}:w={tr_w}:h={tr_h}",
                ]
            except Exception as d_err:
                logger.warning("Không thể cấu hình delogo (%s)", d_err)
                return []

        tail_pad_filter = ""
        tail_pad_seconds = 0.0
        try:
            src_dur_v = float(getattr(source_video, "duration", 0.0) or 0.0)
            if mixed_audio_path and os.path.isfile(mixed_audio_path) and src_dur_v > 0.0:
                mix_dur_v = 0.0
                if str(mixed_audio_path).lower().endswith(".wav"):
                    import wave
                    with wave.open(str(mixed_audio_path), "rb") as wf:
                        fr = wf.getframerate()
                        if fr > 0:
                            mix_dur_v = float(wf.getnframes()) / float(fr)
                else:
                    import soundfile as sf
                    mix_dur_v = float(sf.info(str(mixed_audio_path)).duration)
                if 0.08 < (mix_dur_v - src_dur_v) <= 4.0:
                    tail_pad_seconds = round(mix_dur_v - src_dur_v + 0.04, 3)
                    tail_pad_filter = f"tpad=stop_mode=clone:stop_duration={tail_pad_seconds:.3f}"
        except Exception:
            tail_pad_filter = ""
            tail_pad_seconds = 0.0

        if not is_already_9_16:
            pre_w, pre_h = v1_output_size(orig_w, orig_h)
            pre_scale = [f"scale={pre_w}:{pre_h}"] if (pre_w, pre_h) != (orig_w, orig_h) else []
            if pre_scale:
                logger.info("V1 output size capped before 9:16 canvas: %dx%d -> %dx%d", orig_w, orig_h, pre_w, pre_h)
            delogo_filters = _build_delogo_filters(pre_w, pre_h)
            pre_items = ["format=yuv420p"] + pre_scale + delogo_filters
            pre_split = ",".join(pre_items) + ","
            sub_filter = _build_sub_filter(pre_w, pre_h, extra_post_blur=tail_pad_filter)
            bg_tpad = (tail_pad_filter + ",") if tail_pad_filter else ""
            wm_part_landscape = ""
            # Tích hợp Watermark bản quyền nếu bật trong cài đặt Canvas
            try:
                import canvas_settings, workflow_api
                c_set = canvas_settings.get_canvas_settings()
                if c_set.get("watermark_enabled") and c_set.get("watermark_text"):
                    wm_part_landscape = workflow_api.build_watermark_filter(c_set, 1080, 1920) or ""
            except Exception as _wme:
                logger.warning("Không thể lồng watermark vào video chuyển 9:16: %s", _wme)
            blur_bg_filter = (
                f"{pre_split}split[v1][v2];"
                # Bắt buộc ép format=yuv420p trước khi split/crop/boxblur vì NVDEC (-hwaccel cuda)
                # giải mã ra khung nv12 (interleaved UV); nếu crop+boxblur trực tiếp trên nv12 sẽ
                # làm lệch stride kênh UV khiến nửa bên phải (x >= 540) bị lỗi màu xanh lá cây (U=0, V=0).
                f"[v1]{bg_tpad}scale=360:640:force_original_aspect_ratio=increase:flags=bilinear,crop=360:640,"
                "boxblur=8:3,scale=1080:1920:flags=bilinear[bg];"
                f"[v2]{sub_filter},scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p{wm_part_landscape}"
            )
            gpu_blur_w, gpu_blur_h = pre_w, pre_h
            gpu_pre_vf = ",".join(pre_items)
            fg_post_sub = ((tail_pad_filter + ",") if tail_pad_filter else "") + base_sub_filter
            gpu_post_vf = (
                f"split[v1][v2];"
                f"[v1]{bg_tpad}scale=360:640:force_original_aspect_ratio=increase:flags=bilinear,crop=360:640,"
                f"boxblur=8:3,scale=1080:1920:flags=bilinear[bg];"
                f"[v2]{fg_post_sub},scale=1080:1920:force_original_aspect_ratio=decrease:flags=lanczos[fg];"
                f"[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p{wm_part_landscape}"
            )
            filter_complex = blur_bg_filter
            w, h = 1080, 1920
            logger.info("Chuyển đổi video không phải 9:16 sang khung dọc 9:16 với nền mờ: %dx%d -> 1080x1920", orig_w, orig_h)
        else:
            filter_parts = []
            target_w, target_h = v1_output_size(w, h)
            if (target_w, target_h) != (w, h):
                filter_parts.append(f"scale={target_w}:{target_h}")
                w, h = target_w, target_h
                logger.info("V1 output size capped: scaled %dx%d -> %dx%d", orig_w, orig_h, w, h)
            else:
                logger.info("Video dọc 9:16 giữ nguyên kích thước gốc: %dx%d", w, h)

            delogo_filters = _build_delogo_filters(w, h)
            if delogo_filters:
                filter_parts.extend(delogo_filters)

            gpu_blur_w, gpu_blur_h = w, h
            gpu_pre_vf = ",".join(filter_parts)

            sub_filter = _build_sub_filter(w, h, extra_post_blur=tail_pad_filter)
            if ("split[" in sub_filter or tail_pad_filter) and "format=yuv420p" not in filter_parts:
                filter_parts.append("format=yuv420p")
            filter_parts.append(sub_filter)
            filter_parts.append("format=yuv420p")

            wm_part_vertical = ""
            # Tích hợp Watermark bản quyền nếu bật trong cài đặt Canvas
            try:
                import canvas_settings, workflow_api
                c_set = canvas_settings.get_canvas_settings()
                if c_set.get("watermark_enabled") and c_set.get("watermark_text"):
                    wm_part = workflow_api.build_watermark_filter(c_set, w, h).lstrip(",")
                    if wm_part:
                        wm_part_vertical = wm_part
                        filter_parts.append(wm_part)
            except Exception as _wme:
                logger.warning("Không thể lồng watermark vào video dọc 9:16: %s", _wme)

            gpu_post_parts = []
            if tail_pad_filter:
                gpu_post_parts.append(tail_pad_filter)
            gpu_post_parts.append(base_sub_filter)
            gpu_post_parts.append("format=yuv420p")
            if wm_part_vertical:
                gpu_post_parts.append(wm_part_vertical)
            gpu_post_vf = ",".join(gpu_post_parts)

            filter_complex = ",".join(filter_parts)
        if output_fps:
            filter_complex = f"fps={output_fps:g}," + filter_complex
        
        video_bitrate_kbps = 8000
        maxrate_kbps = 12000
        bufsize_kbps = 16000
        try:
            src_dur = float(getattr(source_video, "duration", 0.0) or 0.0)
            if os.path.isfile(video_path) and os.path.getsize(video_path) > 100000 and src_dur > 1.0:
                src_kbps = int((os.path.getsize(video_path) * 8.0 / 1000.0) / src_dur)
                video_bitrate_kbps = min(8000, max(2500, int(src_kbps * 1.25)))
                maxrate_kbps = min(12000, max(4000, int(video_bitrate_kbps * 1.5)))
                bufsize_kbps = maxrate_kbps * 2
        except OSError:
            pass
        b_v = f"{video_bitrate_kbps}k"
        max_v = f"{maxrate_kbps}k"
        buf_v = f"{bufsize_kbps}k"
        filter_threads = '4' if (w * h <= 1920 * 1080) else '2'

        # NVIDIA encoding only. No MediaFoundation/software CPU fallback.
        nvenc_preset = os.getenv("V1_NVENC_PRESET", "p3").strip().lower() or "p3"
        primary_nvenc = ['h264_nvenc', '-preset', nvenc_preset]
        if nvenc_preset in ('p4', 'p5', 'p6', 'p7'):
            primary_nvenc += ['-tune', 'hq']
        primary_nvenc += ['-rc', 'vbr', '-cq', '20', '-b:v', b_v, '-maxrate', max_v, '-bufsize', buf_v, '-spatial-aq', '1']
        encoders_to_try = [
            primary_nvenc,
            ['h264_nvenc', '-preset', 'fast', '-b:v', b_v],
        ]
        
        # GPU CUDA Localized Blur Fast-Path: eliminates O(N_slots) CPU split=N bottlenecks
        if (
            cover_style == "localized_blur"
            and int(last_blur_metrics.get("slots", 0) or 0) >= 2
            and os.path.isfile(video_path)
            and os.path.getsize(video_path) > 20000
        ):
            try:
                from v1_gpu_subtitle_blur import (
                    gpu_localized_blur_available,
                    render_video_with_gpu_localized_blur,
                )
                if gpu_localized_blur_available():
                    for gpu_enc_args in encoders_to_try:
                        gpu_started = time.monotonic()
                        gpu_ok, gpu_reason = render_video_with_gpu_localized_blur(
                            video_path=video_path,
                            mixed_audio_path=mixed_audio_path,
                            output_video_path=output_video_path,
                            source_video=source_video,
                            blur_boxes=source_blur_boxes,
                            blur_settings=source_blur_settings,
                            blur_width=gpu_blur_w,
                            blur_height=gpu_blur_h,
                            output_width=w,
                            output_height=h,
                            pre_blur_vf=gpu_pre_vf,
                            post_blur_vf=gpu_post_vf,
                            enc_args=gpu_enc_args,
                            filter_threads=filter_threads,
                            tail_pad_seconds=tail_pad_seconds,
                            deadline=render_deadline,
                            output_fps=output_fps,
                        )
                        if gpu_ok:
                            _record_render_metrics(
                                "gpu_frame_pipe", gpu_enc_args, time.monotonic() - gpu_started
                            )
                            print(f"Render video thành công bằng GPU CUDA Blur + encoder: {gpu_enc_args[0]}")
                            return True
                        logger.warning("GPU CUDA localized blur attempt failed (%s)", gpu_reason)
                        if not any(tok in gpu_reason.lower() for tok in ("spatial-aq", "unsupported", "invalid param")):
                            break
            except RuntimeError as _gpu_stop_exc:
                if "stop requested" in str(_gpu_stop_exc).lower():
                    raise
                logger.warning("GPU CUDA localized blur fallback to FFmpeg CPU graph: %s", _gpu_stop_exc)
            except subprocess.TimeoutExpired:
                print("Đã hết thời gian render trong bước GPU CUDA localized blur.")
                return False
            except Exception as _gpu_blur_exc:
                logger.warning("GPU CUDA localized blur fallback to FFmpeg CPU graph: %s", _gpu_blur_exc)

        # Preserve exact observations even on long videos. A filter script avoids
        # Windows command-line limits without broadening regions or filling gaps.
        filter_args = ["-vf", filter_complex]
        if len(filter_complex) > 8000:
            filter_script_path = safe_sub_path + ".filters.txt"
            with open(filter_script_path, "w", encoding="utf-8") as stream:
                stream.write(filter_complex)
            filter_args = ["-/filter:v", filter_script_path]

        for enc_idx, enc_args in enumerate(encoders_to_try):
            encoder_name = enc_args[0]
            encoder_started = time.monotonic()
            logger.info("V1 render start encoder=%s", encoder_name)
            # Su dung GPU NVDEC phan cung de decode truc tiep tren VRAM GPU, giam tai CPU va tang toc gap 3-4x
            hw_args = ['-hwaccel', 'cuda'] if enc_idx == 0 else []
            cmd = [
                'ffmpeg',
                '-loglevel', 'warning',
                '-nostats',
                '-y',
            ] + hw_args + [
                # Bound 4K decoder/filter frame pools: auto threading can
                # allocate >10 GB and push a 16 GB machine into paging.
                '-threads', '4',
                '-filter_threads', filter_threads,
                '-i', video_path,
                '-i', mixed_audio_path,
            ] + filter_args + [
                '-map', source_video.input_map,
                '-map', '1:a:0',
                '-sn', '-dn',
                '-c:v', encoder_name
            ] + enc_args[1:] + [
                '-pix_fmt', 'yuv420p',
                '-fps_mode', 'passthrough',
                '-c:a', 'aac',
                '-b:a', '192k',
                '-movflags', '+faststart',
                '-map_metadata', '-1',
                '-fflags', '+bitexact',
                '-shortest',
                # Default shortest buffering can retain seconds of raw 4K60
                # frames; audio is continuous, so a one-second window suffices.
                '-shortest_buf_duration', '1',
                output_video_path
            ]
            
            try:
                command_timeout = None
                if render_deadline is not None:
                    command_timeout = render_deadline - time.monotonic()
                    if command_timeout <= 0:
                        print("Đã hết thời gian render trước khi thử encoder tiếp theo.")
                        break
                proc = run_batch_subprocess(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    creationflags=CREATE_NO_WINDOW,
                    encoding='utf-8',
                    errors='ignore',
                    timeout=command_timeout,
                )
                if proc.returncode == 0 and os.path.exists(output_video_path) and os.path.getsize(output_video_path) > 10000:
                    validate_kwargs = {"require_audio": True, "expected_size": (w, h), "expected_fps": output_fps}
                    if tail_pad_seconds > 0.0:
                        validate_kwargs["allowed_tail_pad"] = tail_pad_seconds
                    validate_video_output(output_video_path, source_video, **validate_kwargs)
                    encode_seconds = time.monotonic() - encoder_started
                    _record_render_metrics(
                        "ffmpeg_filtergraph" if cover_style == "localized_blur" else "none",
                        enc_args,
                        encode_seconds,
                    )
                    logger.info("V1 render complete encoder=%s seconds=%.2f bytes=%d",
                                encoder_name, encode_seconds,
                                os.path.getsize(output_video_path))
                    print(f"Render video thành công bằng encoder: {encoder_name}")
                    return True
                else:
                    error_text = proc.stderr or "FFmpeg did not produce a valid output file."
                    error_file = output_video_path + f".render-{enc_args[2]}-error.log"
                    try:
                        from pathlib import Path
                        Path(error_file).write_text(error_text, encoding='utf-8')
                    except OSError:
                        logger.exception("Unable to save full FFmpeg diagnostic")
                    logger.warning("V1 render fallback encoder=%s seconds=%.2f exit=%s reason=%s",
                                   encoder_name, time.monotonic()-encoder_started,
                                   proc.returncode, error_text[:6000])
                    print(f"Encoder {encoder_name} không thành công ({proc.returncode}). Chi tiết: {error_file}")
                    lower_error = error_text.lower()
                    can_retry = (any(token in lower_error for token in ('spatial-aq', 'unsupported', 'invalid param', 'hwaccel', 'cuda', 'cuvid'))
                                 and not any(token in lower_error for token in (
                                     'error reinitializing filters', 'failed to inject frame',
                                     'error initializing filter', 'no capable devices',
                                     'cannot load nvcuda', 'out of memory')))
                    if not can_retry:
                        break
            except subprocess.TimeoutExpired as enc_err:
                print(f"Encoder {encoder_name} vượt quá deadline render ({enc_err}).")
                break
            except Exception as enc_err:
                logger.exception("V1 render failed; retain job checkpoint, GPU-only policy remains active")
                print(f"Encoder {encoder_name} gặp ngoại lệ ({enc_err}); không chuyển sang CPU.")
                break
                
        return False
    except Exception as e:
        import traceback
        traceback.print_exc()
        print("FFmpeg process video error:", e)
        return False
    finally:
        if filter_script_path and os.path.exists(filter_script_path):
            try:
                os.remove(filter_script_path)
            except OSError:
                logger.warning("Unable to remove render filter script")
        if os.path.exists(safe_sub_path):
            try: os.remove(safe_sub_path)
            except Exception as _phase6_exc: logger.warning('Suppressed error in video_utils.process_video (os.remove): %s', type(_phase6_exc).__name__, exc_info=False)
