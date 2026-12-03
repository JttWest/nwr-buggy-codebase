"""ledgerline: a usage-metered subscription billing engine.

Ingests metered usage, prices it against tiered plans, prorates mid-cycle plan changes,
applies credit grants and tax, assembles invoices, and delivers signed webhooks. Stdlib
only; storage is the in-memory :class:`Store`.
"""

from __future__ import annotations

from .cache import LRUCache, TTLCache
from .catalog import Catalog
from .credits import CreditLedger
from .errors import (
    CurrencyMismatchError, CycleError, DuplicateEventError, LedgerlineError, NotFoundError,
    PermanentError, RateLimitedError, RetryableError, StateTransitionError, ValidationError,
)
from .invoice import InvoiceBuilder, TaxEngine
from .money import Money
from .ratelimit import RateLimiter, TokenBucket
from .retry import RetryPolicy, retry_call
from .store import Store
from .subscription import SubscriptionService
from .usage import UsageIngestor
from .webhooks import WebhookDispatcher, sign_payload, verify_signature
from .worker import JobQueue, WorkerPool

__version__ = "0.7.2"

__all__ = [
    "Catalog", "CreditLedger", "CurrencyMismatchError", "CycleError", "DuplicateEventError",
    "InvoiceBuilder", "JobQueue", "LRUCache", "LedgerlineError", "Money", "NotFoundError",
    "PermanentError", "RateLimitedError", "RateLimiter", "RetryPolicy", "RetryableError",
    "StateTransitionError", "Store", "SubscriptionService", "TTLCache", "TaxEngine",
    "TokenBucket", "UsageIngestor", "ValidationError", "WebhookDispatcher", "WorkerPool",
    "__version__", "retry_call", "sign_payload", "verify_signature",
]
