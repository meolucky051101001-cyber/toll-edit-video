"""Persist Telegram queue admissions before the caller acknowledges them."""
import asyncio
import logging
import multiprocessing
import os
import time
from pathlib import Path
from pipeline_v2.atomic_io import atomic_write_json
from v1_retry_policy import MAX_AUTOMATIC_RETRIES

def _resolve_snapshot_path() -> Path:
    ws = Path(os.getenv("AUTODUB_WORKSPACE", str(Path(__file__).resolve().parent.parent / "workspace")))
    bs = ws / "bot_system"
    target = bs / "telegram_queue.json"
    if target.exists() or bs.is_dir():
        return target
    return ws / "telegram_queue.json"

SNAPSHOT = _resolve_snapshot_path()

# One allowlist for snapshots, recovery, and network retry persistence. SDK
# objects stay in memory; execution choices and source identity survive restart.
PERSISTED_JOB_FIELDS = (
    "type", "url", "file_id", "filename", "chat_id", "voice_mode", "video_mode",
    "job_id", "job_overrides", "resume_state", "retry_count", "network_retry_count",
    "video_path", "voice", "execution_mode", "force_cloud", "cloud_gpu",
    "cloud_rollout_permit", "idempotency_key", "allow_cloud_fallback", "allow_no_speech",
)

class QueuePersistenceError(OSError):
    """The consumer snapshot could not be committed."""


class MonitoredQueue(asyncio.Queue):
    def __init__(self):
        super().__init__()
        self.active_job = None
        # Importing the bot in a spawned worker must not erase the real queue.

    def publish(self):
        if getattr(self, 'recovery_pending', False):
            return False
        if multiprocessing.current_process().name != "MainProcess":
            return False
        try:
            items = []
            jobs = list(self._queue)
            if self.active_job is not None:
                jobs.insert(0, self.active_job)
            for i, job in enumerate(jobs, 1):
                if isinstance(job, dict):
                    name = str(job.get("filename") or job.get("url") or "Video tiếp tục xử lý")
                    chat_id = None
                    update_obj = job.get("update")
                    if update_obj and hasattr(update_obj, "message") and update_obj.message:
                        chat_id = update_obj.message.chat_id
                    elif job.get("chat_id"):
                        chat_id = job.get("chat_id")
                    items.append({
                        **{field: job[field] for field in PERSISTED_JOB_FIELDS if field in job},
                        "position": i,
                        "telegram_position": job.get("pos", i),
                        "name": name,
                        "url": job.get("url", ""),
                        "type": job.get("type", "url"),
                        "source": "Telegram",
                        "chat_id": chat_id,
                        "file_id": job.get("file_id", ""),
                        "filename": job.get("filename", ""),
                        "video_path": job.get("video_path"),
                        "force_cloud": job.get("force_cloud", False),
                        "cloud_gpu": job.get("cloud_gpu"),
                        "voice": job.get("voice"),
                        "voice_mode": job.get("voice_mode", "auto"),
                        "video_mode": job.get("video_mode"),
                        "job_overrides": job.get("job_overrides"),
                        "resume_state": job.get("resume_state"),
                        "retry_count": job.get("retry_count", 0),
                        "network_retry_count": job.get("network_retry_count", 0),
                        "max_retries": MAX_AUTOMATIC_RETRIES,
                        "job_id": job.get("job_id"),
                        "in_progress": job is self.active_job,
                    })
                else:
                    items.append({
                        "position": i,
                        "telegram_position": i,
                        "name": str(job),
                        "url": str(job) if str(job).startswith("http") else "",
                        "source": "Telegram"
                    })
            active = items.pop(0) if self.active_job is not None else None
            atomic_write_json(SNAPSHOT, {"items": items, "active_job": active,
                                         "updated_at": time.time(), "pid": os.getpid()})
            return True
        except Exception:
            logging.getLogger(__name__).exception("Cannot publish queue snapshot")
            return False

    def put_nowait(self, item):
        if getattr(self, "recovery_pending", False):
            # Startup restores the already durable snapshot as a single batch.
            super().put_nowait(item)
            return
        self.put_many_nowait((item,))

    def requeue_nowait(self, failed_job, retry):
        """Publish the retry as pending without also publishing the failed attempt."""
        previous = self.active_job
        if self.active_job is failed_job:
            self.active_job = None
        try:
            self.put_many_nowait((retry,))
        except Exception:
            self.active_job = previous
            raise

    def put_many_nowait(self, items):
        """Publish one snapshot after enqueuing a complete submission."""
        size = self.qsize()
        try:
            for item in items:
                super().put_nowait(item)
            if not self.publish():
                raise QueuePersistenceError("Cannot persist Telegram queue")
        except Exception:
            # No await between append and rollback: a woken consumer cannot
            # claim these entries before their snapshot is committed.
            while self.qsize() > size:
                self._queue.pop()
                super().task_done()
            raise

    def remove_pending(self, target):
        from queue_control_service import identity
        retained = [j for j in self._queue if identity(j) != target]
        count = len(self._queue) - len(retained)
        self._queue.clear()
        self._queue.extend(retained)
        for _ in range(count):
            super().task_done()
        return count

    async def get(self):
        while True:
            try:
                return await super().get()
            except asyncio.QueueEmpty:
                # A delete may remove the last item immediately before claim.
                continue

    def get_nowait(self):
        from queue_control_service import apply_deletions, apply_reorders
        apply_deletions(self, SNAPSHOT)
        apply_reorders(self, SNAPSHOT)
        item = super().get_nowait()
        self.active_job = item
        self.publish()
        return item

    def task_done(self):
        super().task_done()
        self.active_job = None
        self.publish()

    def clear(self):
        """Xóa sạch hàng đợi hiện tại và cập nhật lại file JSON."""
        while not self.empty():
            try:
                super().get_nowait()
                super().task_done()
            except Exception:
                break
        self.publish()
