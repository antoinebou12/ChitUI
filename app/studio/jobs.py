"""Background jobs with progress. One runs at a time so the CPU and GPU are never shared."""
from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from loguru import logger

KEEP_FINISHED = 50


class Cancelled(Exception):
    pass


class Job:
    def __init__(self, kind: str):
        self.id = uuid.uuid4().hex
        self.kind = kind
        self.state = "queued"  # queued, running, done, failed, cancelled
        self.progress = 0.0
        self.message = "Waiting for the current job to finish"
        self.result: Any = None
        self.error: str | None = None
        self.created = time.time()
        self._cancel = threading.Event()

    def report(self, progress: float, message: str | None = None) -> None:
        """Called by the work itself; also the point where cancelling takes effect."""
        if self._cancel.is_set():
            raise Cancelled
        self.progress = round(min(max(progress, 0.0), 1.0), 3)
        if message:
            self.message = message

    @property
    def cancel_requested(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> None:
        self._cancel.set()
        if self.state == "queued":
            self.state = "cancelled"

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in
                ("id", "kind", "state", "progress", "message", "result", "error")}


class JobRunner:
    def __init__(self, expected_errors: tuple[type[Exception], ...] = ()):
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="studio")
        self._jobs: dict[str, Job] = {}
        self._expected = expected_errors

    def start(self, kind: str, work: Callable[[Job], Any]) -> Job:
        job = Job(kind)
        finished = [j for j in self._jobs.values() if j.state not in ("queued", "running")]
        for old in finished[:-KEEP_FINISHED]:
            self._jobs.pop(old.id, None)
        self._jobs[job.id] = job
        self._pool.submit(self._run, job, work)
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def _run(self, job: Job, work: Callable[[Job], Any]) -> None:
        if job.cancel_requested:
            return
        job.state, job.message = "running", "Starting"
        try:
            job.result = work(job)
            job.progress, job.state = 1.0, "done"
        except Cancelled:
            job.state = "cancelled"
        except self._expected as exc:
            job.error, job.state = str(exc), "failed"
        except Exception:
            logger.exception(f"Studio job {job.kind} failed")
            job.error, job.state = "Something went wrong. The server log has the details.", "failed"
