"""Lifecycle tests for :mod:`ledgerline.subscription`."""

from __future__ import annotations

import unittest
from datetime import datetime

from ledgerline.catalog import Catalog
from ledgerline.errors import StateTransitionError
from ledgerline.models import Addon, Plan, Price, PricingModel, SubscriptionStatus
from ledgerline.money import Money
from ledgerline.store import Store
from ledgerline.subscription import SUBSCRIPTION_KIND, SubscriptionService
from ledgerline.timeutil import UTC
from ledgerline.utils import FixedClock

START = datetime(2026, 5, 1, tzinfo=UTC)
NOW = datetime(2026, 5, 1, 8, 0, tzinfo=UTC)
JUNE_1 = datetime(2026, 6, 1, tzinfo=UTC)
JULY_1 = datetime(2026, 7, 1, tzinfo=UTC)
MID_MAY = datetime(2026, 5, 15, tzinfo=UTC)


def _catalog() -> Catalog:
    catalog = Catalog()
    for price_id, minor in (("plan_basic", 3000), ("plan_pro", 9000), ("plan_year", 90000),
                            ("addon", 1000)):
        catalog.add_price(Price(id=price_id, model=PricingModel.FLAT, currency="USD",
                                unit_amount=Money(minor)))
    catalog.add_addon(Addon(id="extra_seats", name="Extra Seats", price_id="addon"))
    catalog.add_addon(Addon(id="sla", name="Uptime SLA", price_id="addon"))
    catalog.add_plan(Plan(id="basic", name="Basic", price_id="plan_basic", interval="monthly",
                          addon_ids=("extra_seats",)))
    catalog.add_plan(Plan(id="pro", name="Pro", price_id="plan_pro", interval="monthly",
                          addon_ids=("sla",)))
    catalog.add_plan(Plan(id="yearly", name="Annual", price_id="plan_year", interval="yearly"))
    return catalog


class SubscriptionServiceTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.service = SubscriptionService(self.store, _catalog(), clock=FixedClock(NOW))
        self.sub = self.service.create("cus_1", "basic", START)

    def test_create_anchors_the_first_monthly_period_and_saves_it(self):
        self.assertEqual(self.sub.status, SubscriptionStatus.ACTIVE)
        self.assertEqual((self.sub.anchor, self.sub.period_start, self.sub.period_end),
                         (START, START, JUNE_1))
        self.assertEqual(self.sub.addon_ids, ["extra_seats"])
        self.assertEqual(self.sub.created_at, NOW)
        self.assertIs(self.store.get(SUBSCRIPTION_KIND, self.sub.id), self.sub)

    def test_statuses_move_only_where_the_state_machine_allows(self):
        trial = self.service.create("cus_2", "basic", START, trial=True)
        self.assertEqual(trial.status, SubscriptionStatus.TRIALING)
        self.assertEqual(self.service.activate(trial).status, SubscriptionStatus.ACTIVE)
        self.assertEqual(self.service.mark_past_due(self.sub).status,
                         SubscriptionStatus.PAST_DUE)
        self.assertEqual(self.service.activate(self.sub).status, SubscriptionStatus.ACTIVE)
        with self.assertRaises(StateTransitionError):
            self.service.transition(self.sub, SubscriptionStatus.EXPIRED)
        self.assertEqual(self.sub.status, SubscriptionStatus.ACTIVE)

    def test_pause_closes_the_period_and_can_be_resumed(self):
        self.service.pause(self.sub, MID_MAY)
        self.assertEqual(self.sub.status, SubscriptionStatus.PAUSED)
        self.assertEqual((self.sub.period_start, self.sub.period_end), (START, MID_MAY))
        self.assertEqual(self.service.activate(self.sub).status, SubscriptionStatus.ACTIVE)

    def test_cancel_closes_the_period_and_bars_further_billing(self):
        self.service.cancel(self.sub, MID_MAY)
        self.assertEqual(self.sub.status, SubscriptionStatus.CANCELED)
        self.assertEqual(self.sub.period_end, MID_MAY)
        with self.assertRaises(StateTransitionError):
            self.service.change_plan(self.sub, "pro", MID_MAY)
        with self.assertRaises(StateTransitionError):
            self.service.advance_period(self.sub)

    def test_a_same_interval_plan_change_keeps_the_period(self):
        self.service.change_plan(self.sub, "pro", MID_MAY)
        self.assertEqual((self.sub.plan_id, self.sub.addon_ids), ("pro", ["sla"]))
        self.assertEqual((self.sub.anchor, self.sub.period_start, self.sub.period_end),
                         (START, START, JUNE_1))

    def test_changing_the_interval_re_anchors_the_cadence(self):
        self.service.change_plan(self.sub, "yearly", MID_MAY)
        self.assertEqual(self.sub.plan_id, "yearly")
        self.assertEqual((self.sub.anchor, self.sub.period_start, self.sub.period_end),
                         (MID_MAY, MID_MAY, datetime(2027, 5, 15, tzinfo=UTC)))

    def test_advance_period_rolls_onto_the_next_anchored_window(self):
        self.service.advance_period(self.sub)
        self.assertEqual((self.sub.period_start, self.sub.period_end), (JUNE_1, JULY_1))
        self.service.advance_period(self.sub)
        self.assertEqual((self.sub.period_start, self.sub.period_end),
                         (JULY_1, datetime(2026, 8, 1, tzinfo=UTC)))
