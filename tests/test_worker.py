"""Queue and worker-pool tests for :mod:`ledgerline.worker`."""

from __future__ import annotations

import threading
import unittest

from ledgerline.errors import ValidationError
from ledgerline.models import Job, JobStatus
from ledgerline.worker import JobQueue, WorkerPool


def _job(job_id: str, kind: str = "demo") -> Job:
    return Job(id=job_id, kind=kind)


class JobQueueTest(unittest.TestCase):
    def setUp(self):
        self.queue = JobQueue()

    def test_jobs_are_handed_out_oldest_first(self):
        self.queue.submit(_job("job_1"))
        self.queue.submit(_job("job_2"))
        self.assertEqual(self.queue.pending_count(), 2)
        self.assertEqual(self.queue.claim("w1").id, "job_1")
        self.assertEqual(self.queue.claim("w2").id, "job_2")
        self.assertIsNone(self.queue.claim("w3"))
        self.assertEqual((self.queue.pending_count(), self.queue.inflight_count()), (0, 2))

    def test_claiming_marks_the_job_running_and_counts_the_attempt(self):
        submitted = self.queue.submit(_job("job_1"))
        self.assertEqual((submitted.status, submitted.attempts), (JobStatus.PENDING, 0))
        claimed = self.queue.claim("w1")
        self.assertIs(claimed, submitted)
        self.assertEqual((claimed.status, claimed.attempts), (JobStatus.RUNNING, 1))

    def test_completing_releases_the_job(self):
        self.queue.submit(_job("job_1"))
        self.queue.claim("w1")
        self.queue.complete("job_1")
        self.assertEqual(self.queue.inflight_count(), 0)
        self.assertIsNone(self.queue.claim("w2"))
        self.queue.complete("never_submitted")

    def test_a_failure_can_requeue_the_job_or_retire_it(self):
        self.queue.submit(_job("job_1"))
        self.queue.claim("w1")
        self.queue.fail("job_1", "boom")
        self.assertEqual(self.queue.pending_count(), 1)
        again = self.queue.claim("w2")
        self.assertEqual(again.attempts, 2)
        self.queue.fail("job_1", "boom again", requeue=False)
        self.assertEqual(again.status, JobStatus.FAILED)
        self.assertEqual((self.queue.pending_count(), self.queue.inflight_count()), (0, 0))
        self.queue.fail("never_submitted", "ignored")

    def test_resubmitting_a_pending_id_keeps_the_original_job(self):
        first = self.queue.submit(_job("job_1"))
        again = self.queue.submit(_job("job_1"))
        self.assertIs(again, first)
        self.assertEqual(self.queue.pending_count(), 1)

    def test_a_worker_id_is_required(self):
        with self.assertRaises(ValidationError):
            self.queue.claim("")


class WorkerPoolTest(unittest.TestCase):
    def setUp(self):
        self.queue = JobQueue()
        self.handled: list[str] = []
        self.guard = threading.Lock()

    def _record(self, job: Job) -> None:
        with self.guard:
            self.handled.append(job.id)

    def test_the_pool_drains_every_queued_job_once(self):
        for index in range(6):
            self.queue.submit(_job(f"job_{index}"))
        pool = WorkerPool(self.queue, {"demo": self._record}, max_workers=3)
        stats = pool.run_until_empty(timeout=5.0)
        self.assertEqual(sorted(self.handled), [f"job_{i}" for i in range(6)])
        self.assertEqual((stats["claimed"], stats["completed"], stats["failed"]), (6, 6, 0))
        self.assertEqual((self.queue.pending_count(), self.queue.inflight_count()), (0, 0))

    def test_a_job_with_no_handler_fails_permanently(self):
        self.queue.submit(_job("job_1", kind="unmapped"))
        stats = WorkerPool(self.queue, {}, max_workers=1).run_until_empty(timeout=5.0)
        self.assertEqual((stats["claimed"], stats["failed"], stats["completed"]), (1, 1, 0))
        self.assertEqual(self.queue.pending_count(), 0)

    def test_a_handler_that_raises_is_counted_and_the_job_comes_back(self):
        attempts: list[int] = []

        def flaky(job: Job) -> None:
            attempts.append(job.attempts)
            if len(attempts) == 1:
                raise RuntimeError("transient")

        self.queue.submit(_job("job_1"))
        stats = WorkerPool(self.queue, {"demo": flaky}, max_workers=1).run_until_empty(
            timeout=5.0)
        self.assertEqual(attempts, [1, 2])
        self.assertEqual((stats["failed"], stats["completed"], stats["retried"]), (1, 1, 1))

    def test_an_empty_queue_drains_immediately(self):
        stats = WorkerPool(self.queue, {"demo": self._record}).run_until_empty(timeout=5.0)
        self.assertEqual(stats, {"claimed": 0, "completed": 0, "failed": 0, "retried": 0})

    def test_bad_configuration_is_refused(self):
        with self.assertRaises(ValidationError):
            WorkerPool(self.queue, {}, max_workers=0)
        with self.assertRaises(ValidationError):
            WorkerPool(self.queue, {}).run_until_empty(timeout=0)


if __name__ == "__main__":
    unittest.main()
