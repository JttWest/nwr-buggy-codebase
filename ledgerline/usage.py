"""Metered usage ingestion, de-duplication, and windowed aggregation.

Usage events arrive out of order and producers re-deliver them freely, so ingestion is
idempotent on :attr:`~ledgerline.models.UsageEvent.idempotency_key` and refuses events too
late to belong to an open billing period. Every window here is half-open -- ``[start, end)``
-- so an event whose timestamp equals a window's upper bound belongs to the next window and
is counted exactly once across a run of adjacent windows.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from .models import UsageEvent
from .timeutil import day_windows, ensure_aware, seconds_between
from .utils import Clock, require

if TYPE_CHECKING:
    from .store import Store

logger = logging.getLogger(__name__)

MAX_LATENESS_HOURS = 72
USAGE_KIND = "usage_event"


@dataclass
class IngestResult:
    """Counters describing the outcome of one :meth:`UsageIngestor.ingest` call.

    Attributes:
        accepted: Events written to the store.
        duplicates: Events skipped for an idempotency key that was already accepted.
        rejected: Events refused for a bad quantity or a timestamp outside the window.
        errors: One line per rejected event, in encounter order.
    """

    accepted: int = 0
    duplicates: int = 0
    rejected: int = 0
    errors: list[str] = field(default_factory=list)


class UsageIngestor:
    """Validates, de-duplicates, and persists metered usage events.

    Attributes:
        _seen_keys: Idempotency keys known to be accepted. The store remains the durable
            source across ingestor recreation, so a fresh instance hydrates this set from what
            the store already holds rather than starting from nothing; the set then avoids
            repeating that scan.
        _scanned: Subscriptions this instance has already hydrated from the store. Hydration
            is per subscription, because a batch may carry several and each one's history has
            to be read before its keys can be judged.
    """

    _seen_keys: set[str]
    _scanned: set[str]

    def __init__(self, store: Store, clock: Clock | None = None) -> None:
        """Bind the ingestor to the store it writes to and the clock it dates events by.

        Args:
            store: Backing store that accepted events are written to under ``USAGE_KIND``.
            clock: Time source placing the lateness window; defaults to the system clock.
        """
        self._store = store
        self._clock = clock if clock is not None else Clock()
        self._seen_keys = set()
        self._scanned = set()
        self._lock = threading.RLock()

    def ingest(self, events: Iterable[UsageEvent]) -> IngestResult:
        """Validate, de-duplicate, and persist a batch of usage events.

        An event is rejected when its quantity is not positive, or when its timestamp is
        more than ``MAX_LATENESS_HOURS`` behind the clock -- by then its period has been
        invoiced. A timestamp ahead of the clock is accepted, because producer clocks drift
        forward and the event simply falls into a later period. Survivors whose idempotency
        key was already accepted count as duplicates and never reach the store. A successful
        store write makes the key visible before the event counts as accepted; failed writes
        do not poison retries. Concurrent calls on one ingestor serialize that decision.

        Args:
            events: Events to ingest, consumed once and in encounter order.

        Returns:
            An :class:`IngestResult` whose counters add up to the events read.
        """
        result = IngestResult()
        now = ensure_aware(self._clock.now())
        cutoff = now - timedelta(hours=MAX_LATENESS_HOURS)
        for event in events:
            if event.quantity <= 0:
                result.rejected += 1
                result.errors.append(f"{event.id}: quantity must be positive")
                continue
            # Lateness is counted in hours behind the clock: an event exactly
            # MAX_LATENESS_HOURS old is still inside the open period, so only a strictly later
            # arrival is refused.
            if seconds_between(event.ts, now) // 3600 > MAX_LATENESS_HOURS:
                result.rejected += 1
                result.errors.append(f"{event.id}: timestamp older than {MAX_LATENESS_HOURS}h")
                continue
            with self._lock:
                if self._is_duplicate(event, cutoff):
                    result.duplicates += 1
                    continue
                self._store.save(USAGE_KIND, event)
                self._seen_keys.add(event.idempotency_key)
            result.accepted += 1
        logger.debug("usage ingest: accepted=%d duplicates=%d rejected=%d",
                     result.accepted, result.duplicates, result.rejected)
        return result

    def _is_duplicate(self, event: UsageEvent, cutoff: datetime) -> bool:
        """Report whether an event carrying this idempotency key was already accepted.

        The first event seen for a subscription hydrates this instance from the store, so a
        key accepted before the ingestor existed is still recognised. Only history inside the
        lateness window is adopted: anything older is refused before it reaches this check.
        """
        if event.idempotency_key in self._seen_keys:
            return True
        if not self._scanned:
            self._scanned.add(event.subscription_id)
            self._seen_keys.update(
                stored.idempotency_key
                for stored in self._store.list_by(USAGE_KIND,
                                                  subscription_id=event.subscription_id)
                if ensure_aware(stored.ts) >= cutoff)
        return event.idempotency_key in self._seen_keys


def aggregate_window(events: Iterable[UsageEvent], meter: str, start: datetime,
                     end: datetime) -> int:
    """Total the quantity reported for one meter inside the half-open window.

    Args:
        events: Events to scan; other meters and events outside the window are ignored.
        meter: Meter name to total.
        start: Inclusive lower bound of the window.
        end: Exclusive upper bound; an event on ``end`` belongs to the following window.

    Returns:
        The summed quantity, or 0 when nothing matches.
    """
    lower, upper = ensure_aware(start), ensure_aware(end)
    total = 0
    for event in events:
        if event.meter != meter:
            continue
        moment = ensure_aware(event.ts)
        if lower <= moment < upper:
            total += event.quantity
    return total


def aggregate_by_meter(events: Iterable[UsageEvent], start: datetime,
                       end: datetime) -> dict[str, int]:
    """Total every meter appearing in a batch over the half-open window ``[start, end)``.

    Args:
        events: Events to scan; materialised because they are walked once per meter.
        start: Inclusive lower bound of the window.
        end: Exclusive upper bound of the window.

    Returns:
        Meter name mapped to its summed quantity, in first-seen order; a meter with no
        usage in the window is omitted rather than reported as zero.
    """
    # Materialised once: the source may be a generator and it is walked once per meter below.
    materialised = list(events)
    meters = list(dict.fromkeys(event.meter for event in materialised))
    totals: dict[str, int] = {}
    for meter in meters:
        quantity = aggregate_window(materialised, meter, start, end)
        if quantity > 0:
            totals[meter] = quantity
    return totals


def bucket_daily(events: Iterable[UsageEvent], tz_name: str, start: datetime,
                 end: datetime) -> dict[date, int]:
    """Bucket usage of every meter into the customer's local calendar days.

    Day boundaries come from :func:`~ledgerline.timeutil.day_windows`, so they sit at local
    midnight in ``tz_name``; a day inside ``[start, end)`` with no usage is present as 0.

    Args:
        events: Events to bucket; timestamps outside ``[start, end)`` are ignored.
        tz_name: IANA timezone whose calendar days define the buckets.
        start: Inclusive lower bound of the range.
        end: Exclusive upper bound of the range.

    Returns:
        The local date a window opens on, mapped to the summed quantity of every meter.

    Raises:
        ValidationError: If ``tz_name`` is not a known IANA timezone.
    """
    # Read the timestamps up front: the windows below scan them repeatedly and the caller may
    # be handing over a generator.
    readings = [(ensure_aware(event.ts), event.quantity) for event in events]
    buckets: dict[date, int] = {}
    for lower, upper in day_windows(start, end, tz_name):
        day = lower.date()
        inside = sum(qty for moment, qty in readings if lower <= moment < upper)
        buckets[day] = buckets.get(day, 0) + inside
    return buckets


def top_meters(totals: dict[str, int], limit: int) -> list[tuple[str, int]]:
    """Rank the meters of an :func:`aggregate_by_meter` mapping, keeping at most ``limit``.

    Args:
        totals: Meter name mapped to a total usage quantity.
        limit: Maximum number of meters to return; a smaller mapping yields fewer.

    Returns:
        ``(meter, total)`` pairs by descending total, ties broken by meter name.

    Raises:
        ValidationError: If ``limit`` is negative.
    """
    require(limit >= 0, "limit must not be negative", limit=limit)
    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    return ranked[:limit]
