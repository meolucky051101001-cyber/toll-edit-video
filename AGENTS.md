# Tool V1 — ghi chú vận hành cho agent

## Runtime (từ 2026-11-22)
- `backend\venv` và `backend\model_venv` dùng Python 3.12.10 standalone tại `%LOCALAPPDATA%\Programs\Python\Python312` (không còn dùng Python trong cache Codex). `backend\model_venv_separator` và `backend\venv_py310` dùng Python 3.10. `%LOCALAPPDATA%\py.ini` giữ `py` mặc định là 3.10.
- Backup `.env`/`pyvenv.cfg` trước khi đổi: `D:\workspace\_env_backups_20261122\`.
- Nếu thư mục repo gắn `Mandatory Label\Low Mandatory Level:(OI)(CI)(NW)` cho sandbox, khi tạo/cài mới venv dưới `backend\` phải đặt lại `icacls <venv> /setintegritylevel "(OI)(CI)M"` và `/T` trên `Scripts\` (nếu không `python.exe` bị hạ xuống Low IL → chặn ghi `D:\workspace` và treo vòng lặp `tempfile.mkstemp` tới 450s; `v1_separator_session` đã có bước tự phát hiện & sửa trước khi spawn).

## Dịch vụ (Scheduled Tasks)
- `AutoDubV1-telegram`, `AutoDubV1-scriptbot`, `AutoDubV1-dashboard` (supervisor `background_service.py`), `AutoDub-control` (8090), `AutoDubV1-ops-watchdog`, `AutoDubV1-telebot-downloader`, `AutoDubV1-cloud-node` (8089, thuộc phạm vi Cloud — không restart khi làm việc local).
- Supervisor nạp `.env` lúc khởi động và truyền xuống bot con → đổi `.env` phải restart cả supervisor:
  `backend\venv\Scripts\python.exe -B backend\v1_shutdown.py --scope processing --mode restart` (+ `--scope downloader`), rồi `Start-ScheduledTask` từng task. `--scope all --mode restart --include-downloader` cho toàn bộ (không gồm cloud node). Luôn `--preview` trước.
- Chỉ deploy/restart khi rảnh: `D:\workspace\control\v1.json` có `busy=false`, `queue=0`; `D:\workspace\bot_system\telegram_queue.json` rỗng. Không pull code khi service đang chạy job (lệch phiên bản module → ImportError/TypeError).

## Kiểm tra
- Sức khỏe: `backend\venv\Scripts\python.exe -B scripts\verify_runtime_health.py --timeout 30` (kỳ vọng PASS, preflight 27/27).
- CI chỉ chạy danh sách test trong `.github/workflows/python-quality.yml`. Suite đầy đủ local (2026-11-22) có 13 test fail sẵn trên `main` (cloud cache/telemetry, port 8090 bận, một số test V1 cũ ngoài CI) — so sánh với baseline trước khi kết luận regression. Test trong git worktree thiếu venv/model nên có thêm fail giả.
- Lint: `python -m ruff check .`

## Quan sát hiệu năng
- Thời gian từng stage: `D:\workspace\bot_system\manifests\*.manifest.json` (`stages.*.duration_s`, `metrics`); log `app.log` (`v1.performance`), `D:\workspace\bot_system\service_logs\`, `ops_health.json`.
- RAM là nút thắt chính: cùng video 54s, OCR mất 196s khi RAM trống ~0.4–1.8 GB nhưng 58s khi trống ~3 GB. Keep-warm ASR/tách âm/OCR tự tắt khi RAM < 2000/2000/1500 MB.

## Biến cấu hình mới (2026-11-22)
- `V1_SPEECH_MAX_FOLLOW_DELAY_S` (mặc định 0.5, `0` = tắt): khi một câu TTS không vừa khung đọc, cho câu kế tiếp lùi tối đa chừng này giây (nén ≤ 1.5x) thay vì fail job.
- `V1_FROZEN_CONFIG_RETENTION_DAYS` (mặc định 14, `0` = giữ hết): mỗi lần đóng băng cấu hình job sẽ xóa snapshot cũ hơn số ngày này khỏi `D:\workspace\control\job_frozen_configs.json`.

## Xuất hình & OCR (2026-11-30)
- Render giới hạn đầu ra: cạnh ngắn tối đa 1080 px (`V1_MAX_OUTPUT_SHORT_SIDE`, `0` = giữ gốc) và tối đa 60 fps (`V1_MAX_OUTPUT_FPS`; 90/150 fps → 30). Video 4K/120fps xuất 1080x1920/60fps; nguồn ≤1080p và ≤60 fps giữ nguyên.
- OCR: lượt lấy mẫu đầu giải mã tuần tự thay vì seek từng mẫu (`V1_OCR_SEQUENTIAL_MAX_SKIP_S`, mặc định 12s, `0` = luôn seek; khung hình trùng khớp với seek); độ mịn dò biên chữ theo thời gian (`V1_OCR_SOURCE_MIN_GAP_S` 0.0667s ≈ 2 khung ở 30fps, 4 ở 60fps, 8 ở 120fps).
- Chống nhiễu chữ bao bì & nhảy phụ đề 2 band: `speech_similarity` trong `ocr_utils.py` chỉ khớp lời thoại trong cửa sổ `±2s` quanh `sample_time` và lọc nhãn ngắn lệch tâm song song với phụ đề chính; `_ass_segment_events` trong `ass_utils.py` giữ phụ đề Việt cố định trên band chính khi có track phụ song song thay vì nhảy qua lại.

## Giọng đọc (VieNeu / CapCut)
- Auto Voice (`D:\workspace\control\v1_auto_voice.json`): Nam = `vieneu-haidang`, Nữ = `vieneu-trucly`; giọng thủ công mặc định (`voice_selection.json`) = `vieneu-trucly`. Mọi giọng VieNeu lỗi thì dự phòng CapCut Mai (`CAPCUT_BACKUP_VOICE` trong `ai/vieneu_tts_service.py`). Job đã đóng băng giữ giọng cũ (manifest + `job_frozen_configs.json` + `telegram_queue.json`); muốn chạy lại với giọng mới phải đặt lại 3 chỗ đó và xóa `voice_lock.json` của job.
- Runtime VieNeu nằm trong `backend\venv` (`vieneu==3.8.5`, `sea-g2p`, `kaldi-native-fbank`, `gradio` để `pip check` sạch). `v1_voice_worker.py` phải `import torch` trước ctranslate2, nếu không worker chết `cudnnGetLibConfig error 127` (exit 3221226505).
- Thêm/bớt giọng phải sửa đồng bộ: `D:\workspace\control\voice_catalog.json` (danh mục chạy thật, đọc lại mỗi request), `voice_selection.DEFAULT_CATALOG`, `ai/vieneu_tts_service.VIENEU_CURATED_VOICES`, 2 danh sách tĩnh trong `templates/dashboard.html`, số đếm trong `templates/workflow.html`; `tests/test_tts_provider_resilience.py` bắt lệch. Mẫu nghe thử mỗi giọng: `control\voice_checks\<id>.mp3|wav` + `control\voice_previews\<id>.mp4` (14s, ghép audio vào `sample_test_video.mp4`).
- CapCut poll có thể trả `ret=3100 task rate limit` (data rỗng): `_run_capcut_tts_once` backoff và poll tiếp cùng task thay vì tạo task mới.
- VieNeu tách mệnh đề theo dấu câu rồi sinh batch một lượt bằng `infer_batch`: `, ; :` nghỉ 0.30s (`V1_VIENEU_COMMA_PAUSE_S`), `. ! ? …` nghỉ 0.40s (`V1_VIENEU_SENTENCE_PAUSE_S`); `V1_VIENEU_PUNCT_PAUSES=0` để tắt. Khóa cache giọng VieNeu đã kèm cấu hình này.
- Video khóa giọng nữ (auto nữ, hoặc thủ công/fallback với giọng nữ) tự xuất vào `D:\Vẽ` (`V1_FEMALE_OUTPUT_DIR`, rỗng = tắt; thư mục không tồn tại thì về `AUTODUB_OUTPUT_DIR`); nam/dual vẫn `D:\banve`; delivery path chỉ định riêng luôn ưu tiên.
- Giọng nam đổi xưng hô "cậu" thành "bạn" ngay trước TTS (cả phụ đề), giữ "cậu bé/cậu nhóc/cậu ta/cậu chủ/cậu út/cậu ruột..."; `V1_MALE_VOICE_USE_BAN=0` để tắt; module `ai/v1_pronoun_policy.py`.
