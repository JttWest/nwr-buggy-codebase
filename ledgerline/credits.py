"""Customer credit grants and the rules for spending them down.

A grant is prepaid or goodwill money held against a customer. :meth:`CreditLedger.apply`
draws on the grants when an invoice is finalised and leaves whatever it does not draw; a
grant whose ``expires_at`` is on or before the instant asked about is already gone.
"""

from __future__ import annotations

import logging
from datetime import datetime
from uuid import uuid4

from .errors import CurrencyMismatchError
from .models import CreditGrant
from .money import Money, sum_money
from .store import Store
from .timeutil import ensure_aware
from .utils import Clock, require

logger = logging.getLogger(__name__)

GRANT_KIND = "credit_grant"

CreditDraw = tuple[str, Money]


def _is_expired(grant: CreditGrant, at: datetime) -> bool:
    """Report whether ``grant`` has lapsed by the aware instant ``at``."""
    # Expiry is inclusive of its own instant: a grant expiring at midnight is already gone
    # at midnight, matching the half-open convention every window in this package uses.
    return grant.expires_at is not None and ensure_aware(grant.expires_at) <= at


class CreditLedger:
    """Issues credit grants for customers and spends them against their invoices."""

    def __init__(self, store: Store, clock: Clock | None = None) -> None:
        """Bind the ledger to a ``store`` of grants and an injectable ``clock``."""
        self._store = store
        self._clock = clock or Clock()

    def grant(self, customer_id: str, amount: Money,
              expires_at: datetime | None = None) -> CreditGrant:
        """Issue a credit grant, saved with ``remaining`` equal to its face ``amount``.

        An ``expires_at`` of ``None`` means the credit never lapses; a negative ``amount``
        raises :class:`~ledgerline.errors.ValidationError`.
        """
        require(not amount.is_negative(), "a credit grant cannot be negative", amount=str(amount))
        record = CreditGrant(
            id=f"cg_{uuid4().hex[:12]}", customer_id=customer_id, amount=amount,
            remaining=amount, created_at=self._clock.now(),
            expires_at=ensure_aware(expires_at) if expires_at is not None else None,
        )
        self._store.save(GRANT_KIND, record)
        logger.info("issued credit grant %s of %s to %s", record.id, amount, customer_id)
        return record

    def _live_grants(self, customer_id: str, at: datetime) -> list[CreditGrant]:
        """Return the customer's unexpired grants that still carry a positive balance."""
        moment = ensure_aware(at)
        return [grant for grant in self._store.list_by(GRANT_KIND, customer_id=customer_id)
                if not _is_expired(grant, moment) and grant.remaining.minor > 0]

    def available(self, customer_id: str, at: datetime) -> Money:
        """Total credit the customer can still spend at ``at``.

        Grants lapsed by ``at``, and grants already drained to zero, contribute nothing;
        the result is zero USD when no live credit is held.
        """
        grants = self._live_grants(customer_id, at)
        currency = grants[0].remaining.currency if grants else "USD"
        return sum_money((grant.remaining for grant in grants), currency)

    def apply(self, customer_id: str, amount: Money,
              at: datetime) -> tuple[Money, list[CreditDraw]]:
        """Spend up to ``amount`` of the customer's live credit.

        Grants are consumed nearest-expiry-first, so credit about to lapse is used before
        credit that keeps its value and grants that never expire go last. Grants already
        lapsed at ``at`` are skipped, no grant is driven below zero, and the draw stops as
        soon as ``amount`` is covered.

        Returns:
            The total applied and the per-grant draws as ``(grant_id, used)``, in the order
            the grants were consumed. A negative ``amount`` is rejected.

        Raises:
            CurrencyMismatchError: If any live grant uses another currency. This is checked
                before any grant is mutated, so a failed application is atomic.
        """
        require(not amount.is_negative(), "cannot apply negative credit", customer_id=customer_id)
        # Sorting on (never-expires, when) puts the soonest lapse first and pushes the
        # perpetual grants, which cannot be lost, to the back of the queue.
        grants = sorted(self._live_grants(customer_id, at),
                        key=lambda grant: (grant.expires_at is None,
                                           ensure_aware(grant.expires_at or grant.created_at)))
        # A customer's grants are all issued in their billing currency, so the first live
        # grant settles the question for the whole set. Checking here rather than inside the
        # draw loop is what keeps a refused application atomic.
        if grants and grants[0].remaining.currency != amount.currency:
            raise CurrencyMismatchError(
                f"credit currency does not match requested {amount.currency}",
                context={"customer_id": customer_id, "grant_ids": [grants[0].id]},
            )
        applied = Money.zero(amount.currency)
        draws: list[CreditDraw] = []
        outstanding = amount
        for grant in grants:
            if outstanding.minor <= 0:
                break
            used = grant.remaining if grant.remaining < outstanding else outstanding
            grant.remaining = grant.remaining - used
            self._store.save(GRANT_KIND, grant)
            draws.append((grant.id, used))
            applied = applied + used
            outstanding = outstanding - used
        return applied, draws

    def expire(self, at: datetime) -> Money:
        """Zero every grant lapsed by ``at`` and return what was written off, zero if none."""
        moment = ensure_aware(at)
        forfeited: Money | None = None
        for grant in self._store.list_by(GRANT_KIND):
            if not _is_expired(grant, moment) or grant.remaining.minor <= 0:
                continue
            lost = grant.remaining
            grant.remaining = Money.zero(lost.currency)
            self._store.save(GRANT_KIND, grant)
            forfeited = lost if forfeited is None else forfeited + lost
            logger.info("credit grant %s lapsed with %s unused", grant.id, lost)
        return forfeited if forfeited is not None else Money.zero()
