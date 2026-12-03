"""Exception hierarchy for the ledgerline billing engine."""

from __future__ import annotations

from typing import Any


class LedgerlineError(Exception):
    """Base class for every ledgerline error: a ``message`` plus a ``context`` detail map."""

    def __init__(self, message: str = "", *, context: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.context: dict[str, Any] = dict(context) if context is not None else {}


class ValidationError(LedgerlineError):
    """Raised when caller input is malformed or violates an invariant; never retryable."""


class NotFoundError(LedgerlineError):
    """Raised when a lookup by id finds no matching entity."""


class CurrencyMismatchError(LedgerlineError):
    """Raised when amounts denominated in different currencies are combined."""


class CycleError(LedgerlineError):
    """Raised when addon dependencies form a cycle and cannot be ordered."""


class StateTransitionError(LedgerlineError):
    """Raised when a subscription is moved to a status it is not allowed to reach."""


class DuplicateEventError(LedgerlineError):
    """Raised when an event reuses an idempotency key that was already accepted."""


class RateLimitedError(LedgerlineError):
    """Raised when a caller exceeds the rate budget allotted to its key."""


class RetryableError(LedgerlineError):
    """Raised for transient failures that are safe to attempt again."""


class PermanentError(LedgerlineError):
    """Raised for failures that must never be retried."""
