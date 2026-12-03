"""Backoff and attempt-count tests for :mod:`ledgerline.retry`."""

from __future__ import annotations

import unittest

from ledgerline.errors import PermanentError, RetryableError, ValidationError
from ledgerline.retry import RetryPolicy, compute_delay, is_retryable, retry_call


class Recorder:
    """A callable that fails a set number of times before succeeding."""

    def __init__(self, failures: int, error: Exception | None = None) -> None:
        self.failures = failures
        self.error = error if error is not None else RetryableError("transient")
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return "ok"


class RetryPolicyTest(unittest.TestCase):
    def test_the_delay_grows_from_the_base_and_stops_at_the_ceiling(self):
        policy = RetryPolicy(base_delay=0.5, multiplier=2.0, max_delay=3.0)
        self.assertEqual([compute_delay(policy, n) for n in (1, 2, 3, 4, 5)],
                         [0.5, 1.0, 2.0, 3.0, 3.0])
        with self.assertRaises(ValidationError):
            compute_delay(policy, 0)

    def test_an_invalid_policy_is_refused_at_construction(self):
        for kwargs in ({"max_attempts": 0}, {"max_attempts": -1}, {"base_delay": -1.0},
                       {"max_delay": float("inf")}, {"multiplier": 0.5},
                       {"multiplier": float("nan")}):
            with self.assertRaises(ValidationError):
                RetryPolicy(**kwargs)

    def test_only_the_listed_transient_types_are_worth_another_attempt(self):
        policy = RetryPolicy()
        self.assertTrue(is_retryable(RetryableError("x"), policy))
        self.assertFalse(is_retryable(PermanentError("x"), policy))
        self.assertFalse(is_retryable(ValueError("x"), policy))
        self.assertTrue(is_retryable(ValueError("x"), RetryPolicy(retry_on=(ValueError,))))


class RetryCallTest(unittest.TestCase):
    def setUp(self):
        self.slept: list[float] = []

    def test_max_attempts_counts_the_first_call_too(self):
        fn = Recorder(failures=2)
        self.assertEqual(retry_call(fn, RetryPolicy(max_attempts=3), sleep=self.slept.append),
                         "ok")
        self.assertEqual(fn.calls, 3)
        self.assertEqual(self.slept, [0.5, 1.0])

    def test_the_final_failure_propagates_unchanged_and_is_not_slept_on(self):
        fn = Recorder(failures=5)
        with self.assertRaises(RetryableError):
            retry_call(fn, RetryPolicy(max_attempts=3), sleep=self.slept.append)
        self.assertEqual(fn.calls, 3)
        self.assertEqual(len(self.slept), 2)

    def test_a_permanent_failure_is_surfaced_immediately(self):
        fn = Recorder(failures=1, error=PermanentError("no"))
        with self.assertRaises(PermanentError):
            retry_call(fn, RetryPolicy(max_attempts=4), sleep=self.slept.append)
        self.assertEqual((fn.calls, self.slept), (1, []))

    def test_a_single_attempt_policy_never_retries(self):
        fn = Recorder(failures=1)
        with self.assertRaises(RetryableError):
            retry_call(fn, RetryPolicy(max_attempts=1), sleep=self.slept.append)
        self.assertEqual((fn.calls, self.slept), (1, []))

    def test_the_on_retry_hook_sees_every_wait(self):
        seen: list[tuple[int, str, float]] = []
        retry_call(Recorder(failures=2), RetryPolicy(max_attempts=3),
                   sleep=self.slept.append,
                   on_retry=lambda n, exc, delay: seen.append((n, type(exc).__name__, delay)))
        self.assertEqual(seen, [(1, "RetryableError", 0.5), (2, "RetryableError", 1.0)])

    def test_a_first_call_that_succeeds_is_the_only_call(self):
        fn = Recorder(failures=0)
        self.assertEqual(retry_call(fn, sleep=self.slept.append), "ok")
        self.assertEqual((fn.calls, self.slept), (1, []))


if __name__ == "__main__":
    unittest.main()
