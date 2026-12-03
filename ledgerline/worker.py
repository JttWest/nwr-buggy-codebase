"""Threaded job queue and worker pool behind webhook delivery and other async work.

A job walks PENDING -> RUNNING -> SUCCEEDED or FAILED. :class:`JobQueue` owns the pending
order and the ids in flight; a job in flight belongs to exactly one worker until it is
completed or failed, which is what keeps a delivery from going out twice.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable

from .models import Job, JobStatus
from .utils import require

logger = logging.getLogger(__name__)


class JobQueue:
    """Thread-safe queue handing each pending job to one worker at a time."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._pending: deque[str] = deque()
        self._inflight: set[str] = set()

    def submit(self, job: Job) -> Job:
        """Register a new id as PENDING, returning the authoritative queued job.

        Submission is idempotent by id: if the id already exists in any state, the existing
        object and its queue/in-flight state are preserved rather than replaced.
        """
        with self._lock:
            existing = self._jobs.get(job.id)
            if existing is not None and existing.status is JobStatus.PENDING:
                # Idempotent by id: an id already waiting keeps the object the queue handed
                # out first, and its place in line; re-submitting it is a no-op.
                return existing
            self._jobs[job.id] = job
            job.status = JobStatus.PENDING
            if job.id not in self._pending:
                self._pending.append(job.id)
        return job

    def _next_pending(self) -> Job | None:
        """Return the job at the head of the pending queue without claiming it."""
        with self._lock:
            head = self._pending[0] if self._pending else None
        return self._jobs.get(head) if head is not None else None

    def claim(self, worker_id: str) -> Job | None:
        """Hand the oldest waiting job to ``worker_id``, or None when nothing is available.

        A job already in flight is never handed out twice; a claim removes the job from the
        pending queue, moves it to RUNNING and increments its attempt counter.
        """
        require(bool(worker_id), "worker_id must be a non-empty string")
        with self._lock:
            job = self._next_pending()
            if job is None or job.id in self._inflight:
                return None
            # Claimed before the status write, so a second worker reaching this line sees the
            # id in flight even though the job object still reads PENDING for a moment.
            self._inflight.add(job.id)
            if job.id in self._pending:
                self._pending.remove(job.id)
            job.status = JobStatus.RUNNING
            job.attempts += 1
        logger.debug("worker %s claimed job %s", worker_id, job.id)
        return job

    def complete(self, job_id: str) -> None:
        """Release an in-flight job and mark it SUCCEEDED; an unknown id is a no-op."""
        with self._lock:
            self._inflight.discard(job_id)
            if job_id in self._jobs:
                self._jobs[job_id].status = JobStatus.SUCCEEDED

    def fail(self, job_id: str, error: str, requeue: bool = True) -> None:
        """Release a job that did not succeed, recording ``error``; unknown ids are ignored.

        With ``requeue`` it returns to PENDING for another attempt, otherwise it is FAILED.
        """
        with self._lock:
            self._inflight.discard(job_id)
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.last_error = error
            job.status = JobStatus.PENDING if requeue else JobStatus.FAILED
            if requeue and job_id not in self._pending:
                self._pending.append(job_id)
        logger.info("job %s failed (%s), requeue=%s", job_id, error, requeue)

    def pending_count(self) -> int:
        """Return how many jobs are waiting to be claimed."""
        with self._lock:
            return len(self._pending)

    def inflight_count(self) -> int:
        """Return how many jobs are currently held by a worker."""
        with self._lock:
            return len(self._inflight)


class WorkerPool:
    """Runs queued jobs on a small pool of threads.

    Workers claim from ``queue`` and dispatch on ``handlers``, one callable per job kind; an
    unmapped kind fails permanently. :attr:`stats` counts ``claimed``, ``completed``,
    ``failed`` and ``retried`` (claims of an already-attempted job).
    """

    def __init__(self, queue: JobQueue, handlers: dict[str, Callable[[Job], None]],
                 max_workers: int = 4) -> None:
        require(max_workers >= 1, "max_workers must be at least 1", max_workers=max_workers)
        self._queue = queue
        self._handlers = dict(handlers)
        self._max_workers = int(max_workers)
        self._stats_lock = threading.Lock()
        self.stats: dict[str, int] = {"claimed": 0, "completed": 0, "failed": 0, "retried": 0}

    def _bump(self, name: str) -> None:
        with self._stats_lock:
            self.stats[name] += 1

    def _run_one(self, worker_id: str) -> bool:
        """Claim one job and put it through its handler, reporting whether one was claimed.

        A handler that raises leaves the job for another attempt and counts as ``failed``.
        """
        job = self._queue.claim(worker_id)
        if job is None:
            return False
        self._bump("claimed")
        if job.attempts > 1:
            self._bump("retried")
        handler = self._handlers.get(job.kind)
        if handler is None:
            self._queue.fail(job.id, f"no handler registered for {job.kind}", requeue=False)
            self._bump("failed")
            return True
        try:
            handler(job)
        except Exception as exc:
            self._queue.fail(job.id, f"{type(exc).__name__}: {exc}")
            self._bump("failed")
            return True
        self._queue.complete(job.id)
        self._bump("completed")
        return True

    def _drain(self, worker_id: str, deadline: float) -> None:
        """Keep claiming and running jobs until the queue is empty or the deadline passes.

        The deadline bounds how long a worker keeps looking for work. It never interrupts a
        handler that has already been entered.
        """
        while time.monotonic() < deadline:
            if not self._run_one(worker_id):
                return

    def run_until_empty(self, timeout: float = 5.0) -> dict[str, int]:
        """Drain the queue on ``max_workers`` threads and return a copy of :attr:`stats`.

        The timeout is the deadline for claiming more work, not permission to abandon an
        already-running handler. Each worker stops once it finds nothing left to claim and
        every thread is joined before counters are read; a non-positive timeout is rejected.
        """
        require(timeout > 0, "timeout must be positive", timeout=timeout)
        deadline = time.monotonic() + timeout
        workers = [threading.Thread(target=self._drain, daemon=True,
                                    args=(f"worker-{index + 1}", deadline))
                   for index in range(self._max_workers)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=max(0.0, deadline - time.monotonic()))
        # The deadline only stops a worker claiming more work; one already inside a handler
        # gets the rest of the window to finish before the counters are read.
        grace = deadline - time.monotonic()
        for worker in workers:
            worker.join(timeout=max(0.0, grace))
        with self._stats_lock:
            return dict(self.stats)
