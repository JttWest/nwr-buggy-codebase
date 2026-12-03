"""Token-bucket rate limiting for webhook delivery and per-tenant ingest budgets.

Buckets read the current instant from an injected :class:`~ledgerline.utils.Clock`.
"""

from __future__ import annotations

import logging
from datetime import datetime

from .errors import RateLimitedError
from .timeutil import seconds_between
from .utils import Clock, require

logger = logging.getLogger(__name__)


class TokenBucket:
    """A single bucket that accrues ``rate_per_second`` tokens up to ``capacity``.

    The bucket starts full. Each attempt first credits the tokens earned since the previous
    refill, clamped to ``capacity``, then takes the request or reports it over budget.

    Args:
        rate_per_second: Tokens granted per second of elapsed time; must be positive.
        capacity: Maximum tokens held at once, which is also the burst size.
        clock: Clock supplying the current instant; defaults to a wall-clock UTC clock.
    """

    def __init__(self, rate_per_second: float, capacity: int, clock: Clock | None = None) -> None:
        require(rate_per_second > 0, "rate_per_second must be positive", rate=rate_per_second)
        require(capacity > 0, "capacity must be positive", capacity=capacity)
        self._rate = float(rate_per_second)
        self._capacity = int(capacity)
        self._clock = clock if clock is not None else Clock()
        self._tokens = float(capacity)
        self._last_refill: datetime = self._clock.now()

    def consume(self, tokens: int = 1) -> bool:
        """Refill for elapsed time, then try to take ``tokens`` from the bucket.

        Args:
            tokens: Whole number of tokens the caller wants; must be a positive integer.

        Returns:
            ``True`` when the tokens were taken, ``False`` when the balance is too low; a
            rejected attempt leaves the balance untouched. A clock reading older than the last
            one earns nothing and cannot move the refill watermark backward.
        """
        require(isinstance(tokens, int) and not isinstance(tokens, bool) and tokens > 0,
                "token request must be a positive integer", tokens=tokens)
        now = self._clock.now()
        # A reading that has gone backwards must not mint tokens out of negative elapsed time.
        elapsed = max(0.0, seconds_between(self._last_refill, now))
        self._last_refill = now
        # Clamped to capacity, so an idle bucket banks at most one burst rather than letting
        # an hour of quiet turn into an hour of traffic.
        self._tokens = min(float(self._capacity), self._tokens + elapsed * self._rate)
        if self._tokens < tokens:
            logger.debug("token bucket short: have %.3f, wanted %d", self._tokens, tokens)
            return False
        self._tokens -= tokens
        return True

    @property
    def tokens(self) -> float:
        """Return the balance recorded by the most recent :meth:`consume` call."""
        return self._tokens


class RateLimiter:
    """Keyed collection of token buckets, one per caller identity.

    Args:
        rate_per_second: Tokens per second granted to every key.
        capacity: Burst size granted to every key.
        clock: Clock shared by all buckets; defaults to a wall-clock UTC clock.
    """

    def __init__(self, rate_per_second: float, capacity: int, clock: Clock | None = None) -> None:
        require(rate_per_second > 0, "rate_per_second must be positive", rate=rate_per_second)
        require(capacity > 0, "capacity must be positive", capacity=capacity)
        self._rate = float(rate_per_second)
        self._capacity = int(capacity)
        self._clock = clock if clock is not None else Clock()
        self._buckets: dict[str, TokenBucket] = {}

    def _bucket_for(self, key: str) -> TokenBucket:
        """Return the bucket for ``key``, creating a full one on first use."""
        # Buckets are created on first sight and share the limiter's clock, so a key that has
        # never been seen starts with a full allowance rather than an empty one.
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = TokenBucket(self._rate, self._capacity, clock=self._clock)
            self._buckets[key] = bucket
        return bucket

    def allow(self, key: str) -> bool:
        """Take one token from ``key``'s bucket, reporting whether it fitted in the budget."""
        return self._bucket_for(key).consume(1)

    def check(self, key: str) -> None:
        """Take one token from ``key``'s bucket.

        Raises:
            RateLimitedError: If no token is available for ``key``.
        """
        if not self.allow(key):
            raise RateLimitedError(
                "rate limit exceeded",
                context={"key": key, "rate_per_second": self._rate, "capacity": self._capacity},
            )

    def reset(self, key: str) -> None:
        """Forget ``key``'s bucket so its next call starts from a full burst allowance."""
        self._buckets.pop(key, None)
