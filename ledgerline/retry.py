"""Retry policy and driver for transient failures such as webhook delivery.

Delays follow exponential backoff and are handed to an injectable ``sleep`` callable.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypeVar

from .errors import PermanentError, RetryableError
from .utils import require

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass
class RetryPolicy:
    """Backoff configuration for :func:`retry_call`.

    Attributes:
        max_attempts: Total number of calls to make, including the first; 1 disables retrying.
        base_delay: Delay in seconds before the second call.
        max_delay: Ceiling applied to every computed delay.
        multiplier: Factor the delay grows by after each failed attempt.
        retry_on: Exception types that are worth attempting again.

    ``max_attempts`` is a positive integer, delays are finite and non-negative, and the
    multiplier is finite and at least one. Invalid policies raise ValidationError at creation.
    """

    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 30.0
    multiplier: float = 2.0
    retry_on: tuple[type[Exception], ...] = field(default_factory=lambda: (RetryableError,))

    def __post_init__(self) -> None:
        require(isinstance(self.max_attempts, int) and not isinstance(self.max_attempts, bool) and
                self.max_attempts >= 1, "max_attempts must be a positive integer",
                max_attempts=self.max_attempts)
        require(math.isfinite(self.base_delay) and self.base_delay >= 0,
                "base_delay must be finite and non-negative", base_delay=self.base_delay)
        require(math.isfinite(self.max_delay) and self.max_delay >= 0,
                "max_delay must be finite and non-negative", max_delay=self.max_delay)
        require(math.isfinite(self.multiplier) and self.multiplier >= 1,
                "multiplier must be finite and at least 1", multiplier=self.multiplier)


def compute_delay(policy: RetryPolicy, attempt: int) -> float:
    """Return the seconds to wait after the ``attempt``-th call has failed.

    The delay is ``base_delay * multiplier ** (attempt - 1)`` capped at ``policy.max_delay``,
    so the wait after the first failure is exactly ``base_delay``.

    Args:
        policy: Policy supplying the base delay, multiplier and cap.
        attempt: 1-based index of the call that just failed; must be at least 1.
    """
    require(attempt >= 1, "attempt must be at least 1", attempt=attempt)
    # attempt is 1-based and names the call that just failed, so the first wait is exactly
    # base_delay rather than base_delay * multiplier.
    delay = policy.base_delay * (policy.multiplier ** (attempt - 1))
    return max(0.0, min(delay, policy.max_delay))


def is_retryable(exc: BaseException, policy: RetryPolicy) -> bool:
    """Report whether ``exc`` is one of the transient failures ``policy`` allows retrying.

    An exception qualifies when it is an instance of one of the types listed in
    ``policy.retry_on``; everything else, including permanent failures and rejected input, is
    surfaced to the caller immediately.
    """
    # PermanentError wins even if a caller lists it in retry_on: the name is the contract.
    if isinstance(exc, PermanentError):
        return False
    return isinstance(exc, tuple(policy.retry_on))


def retry_call(
    fn: Callable[[], T],
    policy: RetryPolicy | None = None,
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Callable[[int, BaseException, float], None] | None = None,
) -> T:
    """Call ``fn`` until it succeeds, the attempts run out, or a non-retryable error escapes.

    ``policy.max_attempts`` counts TOTAL calls rather than extra ones: with the default of 3
    the function is invoked at most three times. The exception from the final attempt
    propagates unchanged.

    Args:
        fn: Zero-argument callable to invoke.
        policy: Backoff configuration; a default :class:`RetryPolicy` is used when omitted.
        sleep: Callable used to wait between attempts, injected for tests.
        on_retry: Optional hook receiving ``(attempt, exception, delay)`` before each wait.

    Returns:
        Whatever ``fn`` returns on its first successful call.

    Raises:
        Exception: The first non-retryable exception, or the one from the final attempt.
    """
    active = policy if policy is not None else RetryPolicy()
    require(active.max_attempts >= 1, "max_attempts must be at least 1",
            max_attempts=active.max_attempts)
    for attempt in range(1, active.max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            if attempt >= active.max_attempts or not is_retryable(exc, active):
                raise
            delay = compute_delay(active, attempt)
            logger.debug("attempt %d failed (%s), waiting %.3fs", attempt,
                         type(exc).__name__, delay)
            if on_retry is not None:
                on_retry(attempt, exc, delay)
            sleep(delay)
    raise RuntimeError("retry loop completed without a result")
