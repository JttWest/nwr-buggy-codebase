"""End-to-end billing run plus the calendar and proration helpers behind it."""

from __future__ import annotations

import unittest
from datetime import datetime
from decimal import Decimal

from ledgerline import __version__
from ledgerline.catalog import Catalog
from ledgerline.credits import CreditLedger
from ledgerline.errors import NotFoundError
from ledgerline.invoice import InvoiceBuilder, TaxEngine
from ledgerline.models import Addon, Customer, InvoiceStatus, Plan, Price, PricingModel, Tier
from ledgerline.models import UsageEvent
from ledgerline.money import Money
from ledgerline.proration import plan_change_delta, proration_factor, prorate, unused_time_credit
from ledgerline.store import Store
from ledgerline.subscription import SubscriptionService
from ledgerline.timeutil import (
    UTC, billing_period, days_between, days_in_month, ensure_aware, format_ts, parse_ts,
    period_contains,
)
from ledgerline.usage import USAGE_KIND, UsageIngestor, aggregate_by_meter
from ledgerline.utils import FixedClock, chunked, coalesce, slugify, stable_hash

AT = datetime(2026, 5, 20, 20, 0, tzinfo=UTC)
USAGE = (("2026-05-18T09:15:00Z", 1200), ("2026-05-19T02:40:00Z", 800),
         ("2026-05-19T14:05:00Z", 950), ("2026-05-20T06:20:00Z", 700),
         ("2026-05-20T17:45:00Z", 550))


class BillingRunTest(unittest.TestCase):
    """One full cycle: catalog, enrolment, ingestion, invoice, credit."""

    def setUp(self):
        self.clock, self.store, self.catalog = FixedClock(AT), Store(), Catalog()
        for price_id, text in (("plan_pro", "49.00"), ("addon_support", "12.00")):
            self.catalog.add_price(Price(id=price_id, model=PricingModel.FLAT, currency="USD",
                                         unit_amount=Money.from_str(text)))
        self.catalog.add_price(Price(id="api_calls", model=PricingModel.TIERED_GRADUATED,
                                     currency="USD",
                                     tiers=(Tier(up_to=100_000, unit_amount=Money(2)),
                                            Tier(up_to=None, unit_amount=Money(1)))))
        self.catalog.add_addon(Addon(id="priority_support", name="Priority Support",
                                     price_id="addon_support"))
        self.catalog.add_plan(Plan(id="pro", name="Pro", price_id="plan_pro",
                                   interval="monthly", addon_ids=("priority_support",)))
        self.customer = self.store.save("customer", Customer(
            id="cus_demo", name="Northwind Ltd", email="ap@northwind.example"))

    def test_the_package_exports_a_version_and_a_consistent_catalog(self):
        self.assertEqual(__version__, "0.7.2")
        self.assertEqual(self.catalog.validate(), [])
        self.assertEqual(self.catalog.plan_addons("pro"), ["priority_support"])
        with self.assertRaises(NotFoundError):
            self.catalog.get_price("nope")

    def test_a_full_cycle_produces_a_finalized_invoice(self):
        sub = SubscriptionService(self.store, self.catalog, clock=self.clock).create(
            self.customer.id, "pro", parse_ts("2026-05-01T00:00:00Z"))
        period = (sub.period_start, sub.period_end)
        self.assertEqual(period, (datetime(2026, 5, 1, tzinfo=UTC),
                                  datetime(2026, 6, 1, tzinfo=UTC)))
        events = [UsageEvent(id=f"smoke_evt_{i}", subscription_id=sub.id, meter="api_calls",
                             quantity=quantity, ts=parse_ts(moment),
                             idempotency_key=f"smoke-{i}")
                  for i, (moment, quantity) in enumerate(USAGE)]
        result = UsageIngestor(self.store, clock=self.clock).ingest([*events, events[0]])
        self.assertEqual((result.accepted, result.duplicates, result.rejected), (5, 1, 0))
        totals = aggregate_by_meter(
            self.store.list_by(USAGE_KIND, subscription_id=sub.id), *period)
        self.assertEqual(totals, {"api_calls": 4200})

        credits = CreditLedger(self.store, clock=self.clock)
        credits.grant(self.customer.id, Money.from_str("25.00"),
                      expires_at=parse_ts("2026-12-31T00:00:00Z"))
        builder = InvoiceBuilder(self.catalog, credits,
                                 TaxEngine({"US-CA": Decimal("0.0875")}), clock=self.clock)
        invoice = builder.finalize(builder.build(sub, self.customer, totals, period),
                                   self.customer)
        self.assertEqual(invoice.status, InvoiceStatus.OPEN)
        self.assertEqual([line.amount for line in invoice.lines],
                         [Money(4900), Money(1200), Money(8400)])
        self.assertEqual((invoice.subtotal, invoice.taxable_base), (Money(14500), Money(14500)))
        self.assertEqual((invoice.tax, invoice.credits_applied), (Money(1269), Money(2500)))
        self.assertEqual(invoice.total, Money(13269))
        self.assertEqual(credits.available(self.customer.id, AT), Money.zero())


class TimeAndProrationTest(unittest.TestCase):
    PERIOD = (datetime(2026, 5, 1, tzinfo=UTC), datetime(2026, 5, 31, tzinfo=UTC))
    MIDPOINT = datetime(2026, 5, 16, tzinfo=UTC)

    def test_timestamps_and_half_open_billing_periods(self):
        moment = parse_ts("2026-05-20T09:30:00Z")
        self.assertEqual(moment, datetime(2026, 5, 20, 9, 30, tzinfo=UTC))
        self.assertEqual(format_ts(moment), "2026-05-20T09:30:00Z")
        self.assertEqual(ensure_aware(datetime(2026, 5, 20, 9, 30)), moment)
        self.assertEqual((days_in_month(2026, 2), days_in_month(2024, 2)), (28, 29))
        self.assertEqual(days_between(*self.PERIOD), 30)
        month = billing_period(self.PERIOD[0], "monthly", 0)
        self.assertEqual(month, (self.PERIOD[0], datetime(2026, 6, 1, tzinfo=UTC)))
        self.assertEqual(billing_period(self.PERIOD[0], "weekly", 0),
                         (self.PERIOD[0], datetime(2026, 5, 8, tzinfo=UTC)))
        self.assertTrue(period_contains(month, self.MIDPOINT))
        self.assertFalse(period_contains(month, month[1]))

    def test_proration_values_the_unconsumed_remainder(self):
        self.assertEqual(proration_factor(*self.PERIOD, self.MIDPOINT), Decimal("0.5"))
        self.assertEqual(proration_factor(*self.PERIOD, self.PERIOD[0]), Decimal(1))
        self.assertEqual(proration_factor(*self.PERIOD, self.PERIOD[1]), Decimal(0))
        self.assertEqual(prorate(Money(4000), Decimal("0.5")), Money(2000))
        self.assertEqual(unused_time_credit(Money(4000), self.PERIOD, self.MIDPOINT),
                         Money(2000))
        self.assertEqual(plan_change_delta(Money(4000), Money(10000), self.PERIOD,
                                           self.MIDPOINT), Money(3000))

    def test_small_utility_helpers(self):
        self.assertEqual(list(chunked(range(7), 3)), [[0, 1, 2], [3, 4, 5], [6]])
        self.assertEqual(coalesce(None, None, "fallback"), "fallback")
        self.assertIsNone(coalesce(None, None))
        self.assertEqual(slugify("Pro Plan -- 2026!"), "pro-plan-2026")
        self.assertEqual(stable_hash("ledgerline"), "4b0eaee7ce4f532e")
