"""Run V1 voice generation in an isolated worker process."""
import asyncio
import json
import os
import subprocess
import tempfile
from pathlib import Path
import srt


def _build_worker_env(base_env, *, api_key, gemini_api_key=None, voice_source, tts_workers,
                      max_natural_speed, script_mode):
    """Pass Gemini and voice-provider credentials through separate variables."""
    worker_env = dict(base_env, PYTHONIOENCODING='utf-8')
    if tts_workers is not None:
        worker_env['V1_TTS_WORKERS'] = str(tts_workers)
    from v1_speech_guard import natural_speed_limit
    worker_env['V1_MAX_NATURAL_SPEED'] = str(natural_speed_limit(max_natural_speed))

    if api_key and voice_source == "fpt":
        worker_env['VOICE_API_KEY'] = str(api_key)
        worker_env['FPT_API_KEY'] = str(api_key)

    resolved_gemini_key = gemini_api_key or (api_key if voice_source != "fpt" else "")
    if resolved_gemini_key:
        worker_env['GEMINI_API_KEY'] = str(resolved_gemini_key)

    if script_mode:
        worker_env['V1_SCRIPT_MODE'] = str(script_mode)
    return worker_env


async def generate_dubbing_audio_isolated(segments, output_folder, voice_source='edge', voice_param='vi-VN-HoaiMyNeural', api_key='', video_duration=None, segment_voices=None, *, gemini_api_key=None, tts_workers=None, max_natural_speed=None, timeout_s=1800, script_mode="default"):
    from .v1_translation_meaning import ensure_translation_speech_integrity
    ensure_translation_speech_integrity(segments)
    from .translation import _contains_cjk
    if any(_contains_cjk(s.content) for s in segments):
        raise RuntimeError("Phụ đề chứa ký tự CJK tiếng Trung chưa được dịch (Fail-Closed).")
    try:
        from ..batch_control import run, stop_check
        from .. import shared_state
    except ImportError:
        from batch_control import run, stop_check
        import shared_state
    backend = Path(__file__).resolve().parents[1]
    from v1_speech_guard import coalesce_tiny_same_voice_cues, SpeechTimingError, natural_speed_limit
    for s in segments:
        info = (segment_voices or {}).get(str(s.index))
        if info:
            s.voice_source, s.voice_param = info['source'], info['param']
            s.gender = info.get('gender', 'unknown')
    coalesce_tiny_same_voice_cues(segments)
    def work():
        with tempfile.TemporaryDirectory(prefix='v1-voice-') as folder:
            request = Path(folder)/'input.srt'
            result = Path(folder)/'result.json'
            seg_voices_file = Path(folder)/'segment_voices.json'
            # OCR attaches geometry to Subtitle objects. srt.compose's default
            # cloning rejects those extra fields and also renumbers cue IDs.
            # Voice needs only timing/text; leave original OCR objects untouched.
            voice_segments = [srt.Subtitle(s.index, s.start, s.end, s.content,
                                          proprietary=s.proprietary) for s in segments]
            request.write_text(srt.compose(voice_segments, reindex=False), encoding='utf-8')

            # Map segment voices if provided or present on segment objects
            final_segment_voices = dict(segment_voices or {})
            for s in segments:
                s_idx = str(getattr(s, "index", ""))
                if s_idx and s_idx not in final_segment_voices:
                    s_src = getattr(s, "voice_source", None)
                    s_prm = getattr(s, "voice_param", None)
                    if s_src and s_prm:
                        final_segment_voices[s_idx] = {"source": s_src, "param": str(s_prm)}

            if final_segment_voices:
                seg_voices_file.write_text(json.dumps(final_segment_voices, ensure_ascii=False), encoding='utf-8')

            worker_env = _build_worker_env(
                os.environ,
                api_key=api_key,
                gemini_api_key=gemini_api_key,
                voice_source=voice_source,
                tts_workers=tts_workers,
                max_natural_speed=max_natural_speed,
                script_mode=script_mode,
            )
            cmd = [
                str(backend/'venv/Scripts/python.exe'), str(backend/'model_workers/v1_voice_worker.py'),
                str(request), str(result), str(Path(output_folder).resolve()), voice_source, voice_param
            ]
            if video_duration is not None:
                cmd.append(str(video_duration))
            else:
                cmd.append("")
            if final_segment_voices:
                cmd.append(str(seg_voices_file))
            try:
                run(cmd,
                    timeout=timeout_s, check=True, cwd=str(backend),
                    env=worker_env,
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'NORMAL_PRIORITY_CLASS',0),
                    stdout=subprocess.DEVNULL)
            except subprocess.CalledProcessError as e:
                if result.is_file():
                    error = json.loads(result.read_text(encoding='utf-8'))
                    if isinstance(error, dict) and error.get('error'):
                        if error.get('retryable'):
                            raise ConnectionError(error['error']) from e
                        raise SpeechTimingError(error['error']) from e
                raise RuntimeError(f"Voice worker subprocess failed with exit code {e.returncode}") from e
            except subprocess.TimeoutExpired as e:
                raise RuntimeError(f"Voice worker subprocess timed out after {e.timeout}s") from e

            if not result.is_file():
                raise RuntimeError("Voice worker subprocess failed to produce result file")
            try:
                data = json.loads(result.read_text(encoding='utf-8'))
            except Exception as e:
                raise RuntimeError(f"Voice worker output could not be parsed: {e}") from e
            if not isinstance(data, list):
                raise RuntimeError(f"Voice worker returned invalid data type: {type(data)}")

            # Apply only the display channel, including any approved condensation.
            by_index = {s.index: s for s in segments}
            seen = set()
            for dub in data:
                if isinstance(dub, dict):
                    if "duration" not in dub:
                        dub["duration"] = dub.get("actual_audio_duration", 0.0)
                    d_idx = dub.get("index")
                    if d_idx not in by_index or d_idx in seen or dub.get("error"):
                        raise SpeechTimingError("Voice worker returned duplicate, failed or unknown cue")
                    seen.add(d_idx)
            if seen and seen != by_index.keys():
                raise SpeechTimingError("Voice worker returned incomplete speech")
            for dub in data:
                if isinstance(dub, dict) and dub.get("display_text"):
                    by_index[dub["index"]].content = dub["display_text"]

            return data
    cancelled = __import__('threading').Event()
    inherited = stop_check.get()
    token = stop_check.set(lambda: cancelled.is_set() or bool(shared_state.stop_requested) or bool(inherited and inherited()))
    task = asyncio.create_task(asyncio.to_thread(work))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if task.done() and not task.cancelled():
            try:
                task.result()
            except BaseException:
                pass
        raise
    finally:
        stop_check.reset(token)
