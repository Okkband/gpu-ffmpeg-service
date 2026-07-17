"""异步 job 管理：线程池执行、状态查询、取消、过期清理。

job 目录结构：DATA_DIR/jobs/<job_id>/
  - in_*     下载/解析后的输入文件
  - out/*    产物（经 /v1/files/<job_id>/<name> 下载）
  - job.json 最终状态快照（进程重启后仍可查已完成 job）
"""

import json
import logging
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import config

logger = logging.getLogger(__name__)

JOBS_DIR = os.path.join(config.DATA_DIR, "jobs")
UPLOADS_DIR = os.path.join(config.DATA_DIR, "uploads")


@dataclass
class Job:
    job_id: str
    op: str
    params: dict
    status: str = "queued"            # queued | running | succeeded | failed | cancelled
    error: str = ""
    result: Optional[dict] = None
    progress: float = 0.0             # 0~1，长编码任务按已处理媒体时间估算
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)

    @property
    def dir(self) -> str:
        return os.path.join(JOBS_DIR, self.job_id)

    @property
    def out_dir(self) -> str:
        return os.path.join(self.dir, "out")

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id, "op": self.op, "status": self.status,
            "progress": round(self.progress, 4), "error": self.error,
            "result": self.result, "created_at": self.created_at,
            "started_at": self.started_at, "finished_at": self.finished_at,
        }


class JobManager:
    def __init__(self):
        os.makedirs(JOBS_DIR, exist_ok=True)
        os.makedirs(UPLOADS_DIR, exist_ok=True)
        self._jobs: dict = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=config.MAX_CONCURRENT_JOBS,
                                        thread_name_prefix="ffjob")
        self._reaper = threading.Thread(target=self._cleanup_loop, daemon=True)
        self._reaper.start()

    # -------------------------------------------------- submit / query
    def submit(self, op: str, params: dict, handler: Callable, callback_url: str = "") -> Job:
        job = Job(job_id=uuid.uuid4().hex[:16], op=op, params=params)
        os.makedirs(job.out_dir, exist_ok=True)
        with self._lock:
            self._jobs[job.job_id] = job

        def _run():
            job.started_at = time.time()
            job.status = "running"
            try:
                job.result = handler(job)
                job.status = "succeeded"
                job.progress = 1.0
            except Exception as e:  # noqa: BLE001 —— job 边界必须兜住一切异常转为 failed
                from .ffmpeg_utils import JobCancelled
                job.status = "cancelled" if isinstance(e, JobCancelled) else "failed"
                job.error = str(e)[:2000]
                logger.warning("[job %s/%s] %s: %s", job.job_id, job.op, job.status, job.error)
            finally:
                job.finished_at = time.time()
                self._persist(job)
                self._cleanup_inputs(job)
                if callback_url:
                    self._callback(callback_url, job)

        self._pool.submit(_run)
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            job = self._jobs.get(job_id)
        if job:
            return job
        # 进程重启后从 job.json 恢复只读快照
        snap = os.path.join(JOBS_DIR, job_id, "job.json")
        if os.path.exists(snap):
            try:
                with open(snap, encoding="utf-8") as f:
                    d = json.load(f)
                job = Job(job_id=d["job_id"], op=d.get("op", ""), params={})
                job.status = d.get("status", "failed")
                job.error = d.get("error", "")
                job.result = d.get("result")
                job.progress = d.get("progress", 0.0)
                job.created_at = d.get("created_at", 0)
                job.started_at = d.get("started_at")
                job.finished_at = d.get("finished_at")
                return job
            except Exception:
                return None
        return None

    def cancel_or_delete(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
        if job and job.status in ("queued", "running"):
            job.cancel_event.set()
            return True
        d = os.path.join(JOBS_DIR, job_id)
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)
            with self._lock:
                self._jobs.pop(job_id, None)
            return True
        return False

    def wait(self, job: Job, timeout: float) -> Job:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and job.status in ("queued", "running"):
            time.sleep(0.2)
        return job

    # -------------------------------------------------- internals
    def _persist(self, job: Job):
        try:
            with open(os.path.join(job.dir, "job.json"), "w", encoding="utf-8") as f:
                json.dump(job.to_dict(), f, ensure_ascii=False)
        except Exception as e:
            logger.warning("persist job %s failed: %s", job.job_id, e)

    @staticmethod
    def _cleanup_inputs(job: Job):
        """job 结束即删输入/中间文件（in_*、norm_* 等），只保留 out/ 与 job.json，省磁盘。"""
        try:
            for name in os.listdir(job.dir):
                p = os.path.join(job.dir, name)
                if name not in ("out", "job.json"):
                    (shutil.rmtree if os.path.isdir(p) else os.remove)(p)
        except Exception:
            pass

    @staticmethod
    def _callback(url: str, job: Job):
        try:
            import requests
            requests.post(url, json=job.to_dict(), timeout=15)
        except Exception as e:
            logger.warning("[job %s] callback %s failed: %s", job.job_id, url, e)

    def _cleanup_loop(self):
        while True:
            time.sleep(600)
            cutoff = time.time() - config.RETENTION_SECONDS
            for base in (JOBS_DIR, UPLOADS_DIR):
                try:
                    for name in os.listdir(base):
                        p = os.path.join(base, name)
                        try:
                            if os.path.getmtime(p) < cutoff:
                                with self._lock:
                                    j = self._jobs.get(name)
                                    if j and j.status in ("queued", "running"):
                                        continue
                                    self._jobs.pop(name, None)
                                shutil.rmtree(p, ignore_errors=True)
                        except FileNotFoundError:
                            continue
                except Exception as e:
                    logger.warning("cleanup loop error: %s", e)


manager = JobManager()
