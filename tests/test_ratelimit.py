"""Budget and refill tests for :mod:`ledgerline.ratelimit`."""

from __future__ import annotations

import unittest
from datetime import datetime

from ledgerline.errors import RateLimitedError, ValidationError
from ledgerline.ratelimit import RateLimiter, TokenBucket
from ledgerline.timeutil import UTC
from ledgerline.utils import FixedClock

T0 = datetime(2026, 5, 20, 12, 0, tzinfo=UTC)


class TokenBucketTest(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(T0)
        self.bucket = TokenBucket(rate_per_second=2.0, capacity=4, clock=self.clock)

    def test_a_bucket_starts_full_and_empties_one_token_at_a_time(self):
        self.assertEqual(self.bucket.tokens, 4.0)
        for _ in range(4):
            self.assertTrue(self.bucket.consume(1))
        self.assertFalse(self.bucket.consume(1))

    def test_a_rejected_attempt_leaves_the_balance_untouched(self):
        self.assertTrue(self.bucket.consume(4))
        self.assertFalse(self.bucket.consume(2))
        self.assertEqual(self.bucket.tokens, 0.0)
        self.clock.advance(1.0)
        self.assertTrue(self.bucket.consume(2))

    def test_elapsed_time_refills_up_to_the_capacity_and_no_further(self):
        self.bucket.consume(4)
        self.clock.advance(0.5)
        self.assertTrue(self.bucket.consume(1))
        self.clock.advance(60.0)
        self.assertTrue(self.bucket.consume(4))
        self.assertFalse(self.bucket.consume(1))

    def test_a_request_larger_than_the_capacity_never_fits(self):
        self.clock.advance(3600.0)
        self.assertFalse(self.bucket.consume(5))

    def test_bad_construction_and_bad_requests_are_refused(self):
        for kwargs in ({"rate_per_second": 0, "capacity": 1},
                       {"rate_per_second": 1, "capacity": 0}):
            with self.assertRaises(ValidationError):
                TokenBucket(**kwargs)
        for bad in (0, -1, 1.5, True):
            with self.assertRaises(ValidationError):
                self.bucket.consume(bad)


class RateLimiterTest(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(T0)
        self.limiter = RateLimiter(rate_per_second=1.0, capacity=2, clock=self.clock)

    def test_each_key_gets_its_own_budget(self):
        self.assertTrue(self.limiter.allow("tenant-a"))
        self.assertTrue(self.limiter.allow("tenant-a"))
        self.assertFalse(self.limiter.allow("tenant-a"))
        self.assertTrue(self.limiter.allow("tenant-b"))

    def test_check_raises_once_the_budget_is_gone(self):
        self.limiter.check("tenant-a")
        self.limiter.check("tenant-a")
        with self.assertRaises(RateLimitedError):
            self.limiter.check("tenant-a")

    def test_reset_hands_back_a_full_burst(self):
        self.limiter.allow("tenant-a")
        self.limiter.allow("tenant-a")
        self.limiter.reset("tenant-a")
        self.assertTrue(self.limiter.allow("tenant-a"))
        self.assertTrue(self.limiter.allow("tenant-a"))


if __name__ == "__main__":
    unittest.main()
