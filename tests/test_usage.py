"""Ingestion and aggregation tests for :mod:`ledgerline.usage`."""

from __future__ import annotations

import unittest
from datetime import date, datetime

from ledgerline.models import UsageEvent
from ledgerline.store import Store
from ledgerline.timeutil import UTC
from ledgerline.usage import (
    USAGE_KIND, UsageIngestor, aggregate_by_meter, aggregate_window, bucket_daily, top_meters,
)
from ledgerline.utils import FixedClock

NOW = datetime(2026, 5, 20, 20, 0, tzinfo=UTC)
RANGE = (datetime(2026, 5, 18, tzinfo=UTC), datetime(2026, 5, 21, tzinfo=UTC))
EVENTS = (("api_calls", datetime(2026, 5, 18, 9, 15, tzinfo=UTC), 1200),
          ("api_calls", datetime(2026, 5, 19, 2, 40, tzinfo=UTC), 800),
          ("api_calls", datetime(2026, 5, 19, 14, 5, tzinfo=UTC), 950),
          ("storage_gb", datetime(2026, 5, 20, 6, 20, tzinfo=UTC), 700))


def _events(prefix: str) -> list[UsageEvent]:
    """Build the shared batch with idempotency keys unique to one test."""
    return [UsageEvent(id=f"{prefix}_evt_{i}", subscription_id="sub_1", meter=meter,
                       quantity=quantity, ts=moment, idempotency_key=f"{prefix}-{i}")
            for i, (meter, moment, quantity) in enumerate(EVENTS)]


class UsageTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.ingestor = UsageIngestor(self.store, clock=FixedClock(NOW))

    def test_fresh_events_are_accepted_and_persisted(self):
        result = self.ingestor.ingest(_events("accept"))
        self.assertEqual((result.accepted, result.duplicates, result.rejected), (4, 0, 0))
        self.assertEqual(result.errors, [])
        self.assertEqual([e.meter for e in self.store.list_by(USAGE_KIND,
                                                              subscription_id="sub_1")],
                         ["api_calls", "api_calls", "api_calls", "storage_gb"])

    def test_redelivered_events_count_as_duplicates(self):
        batch = _events("dupe")
        self.assertEqual(self.ingestor.ingest(batch).accepted, 4)
        again = self.ingestor.ingest(batch)
        self.assertEqual((again.accepted, again.duplicates, again.rejected), (0, 4, 0))
        self.assertEqual(self.store.count(USAGE_KIND, subscription_id="sub_1"), 4)

    def test_events_older_than_the_lateness_window_are_rejected(self):
        stale = UsageEvent(id="late_evt", subscription_id="sub_1", meter="api_calls", quantity=5,
                           ts=datetime(2026, 5, 10, tzinfo=UTC), idempotency_key="late-1")
        result = self.ingestor.ingest([stale, *_events("late")])
        self.assertEqual((result.accepted, result.duplicates, result.rejected), (4, 0, 1))
        self.assertIn("older than 72h", result.errors[0])
        self.assertEqual(self.store.count(USAGE_KIND, subscription_id="sub_1"), 4)

    def test_aggregation_over_half_open_windows(self):
        events = _events("agg")
        day = (datetime(2026, 5, 19, tzinfo=UTC), datetime(2026, 5, 20, tzinfo=UTC))
        self.assertEqual(aggregate_window(events, "api_calls", *day), 1750)
        self.assertEqual(aggregate_window(events, "storage_gb", *day), 0)
        totals = aggregate_by_meter(events, *RANGE)
        self.assertEqual(totals, {"api_calls": 2950, "storage_gb": 700})
        self.assertEqual(list(totals), ["api_calls", "storage_gb"])
        self.assertEqual(aggregate_by_meter(events, datetime(2026, 4, 1, tzinfo=UTC),
                                            datetime(2026, 4, 2, tzinfo=UTC)), {})

    def test_bucket_daily_and_top_meters(self):
        self.assertEqual(bucket_daily(_events("bucket"), "UTC", *RANGE),
                         {date(2026, 5, 18): 1200, date(2026, 5, 19): 1750,
                          date(2026, 5, 20): 700})
        totals = {"api_calls": 2950, "storage_gb": 700, "emails": 700}
        self.assertEqual(top_meters(totals, 2), [("api_calls", 2950), ("emails", 700)])
        self.assertEqual(len(top_meters(totals, 10)), 3)
        self.assertEqual(top_meters(totals, 0), [])
