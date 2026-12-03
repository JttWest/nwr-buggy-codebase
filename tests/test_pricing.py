"""Pricing-model tests for :mod:`ledgerline.pricing`."""

from __future__ import annotations

import unittest

from ledgerline.errors import ValidationError
from ledgerline.models import Price, PricingModel, Tier
from ledgerline.money import Money
from ledgerline.pricing import compute_price, explain_price

FLAT = Price(id="plan_pro", model=PricingModel.FLAT, currency="USD",
             unit_amount=Money.from_str("49.00"))
PER_UNIT = Price(id="api_calls", model=PricingModel.PER_UNIT, currency="USD",
                 unit_amount=Money(25))
GRADUATED = Price(id="storage_gb", model=PricingModel.TIERED_GRADUATED, currency="USD",
                  tiers=(Tier(up_to=1000, unit_amount=Money(2)),
                         Tier(up_to=None, unit_amount=Money(1))))
VOLUME = Price(id="seats", model=PricingModel.TIERED_VOLUME, currency="USD",
               tiers=(Tier(up_to=100, unit_amount=Money(500), flat_amount=Money(1000)),
                      Tier(up_to=1000, unit_amount=Money(300)),
                      Tier(up_to=None, unit_amount=Money(100))))
PACKAGE = Price(id="emails", model=PricingModel.PACKAGE, currency="USD",
                unit_amount=Money(200), package_size=100)


class PricingTest(unittest.TestCase):
    def test_flat_and_per_unit(self):
        self.assertEqual(compute_price(FLAT, 0), Money(4900))
        self.assertEqual(compute_price(FLAT, 7), Money(4900))
        self.assertEqual(compute_price(PER_UNIT, 40), Money(1000))
        self.assertEqual(compute_price(PER_UNIT, 1), Money(25))
        self.assertEqual(compute_price(PER_UNIT, 0), Money.zero())

    def test_graduated_prices_usage_inside_the_opening_band(self):
        self.assertEqual(compute_price(GRADUATED, 600), Money(1200))
        self.assertEqual(compute_price(GRADUATED, 1), Money(2))
        self.assertEqual(compute_price(GRADUATED, 0), Money.zero())

    def test_volume_applies_one_rate_plus_the_tiers_flat_charge(self):
        self.assertEqual(compute_price(VOLUME, 40), Money(21000))
        self.assertEqual(compute_price(VOLUME, 250), Money(75000))
        self.assertEqual(compute_price(VOLUME, 0), Money.zero())

    def test_a_partial_package_bills_as_a_whole_one(self):
        self.assertEqual(compute_price(PACKAGE, 250), Money(600))
        self.assertEqual(compute_price(PACKAGE, 1), Money(200))
        self.assertEqual(compute_price(PACKAGE, 0), Money.zero())

    def test_bad_quantities_are_rejected(self):
        with self.assertRaises(ValidationError):
            compute_price(PER_UNIT, -1)
        with self.assertRaises(ValidationError):
            compute_price(GRADUATED, 2.5)

    def test_explain_price_breaks_the_charge_down(self):
        self.assertEqual(explain_price(PER_UNIT, 40), [
            "per_unit pricing of 40 unit(s) on price api_calls",
            "  40 unit(s) at 0.25 USD each",
            "total: 10.00 USD"])
        ladder = explain_price(GRADUATED, 600)
        self.assertEqual(ladder[1], "  units 1 through 1000 at 0.02 USD each")
        self.assertEqual(ladder[2], "  units 1001 and above at 0.01 USD each")
        self.assertEqual(ladder[-1], "total: 12.00 USD")
        self.assertEqual(explain_price(PACKAGE, 250)[1],
                         "  3 package(s) of 100 unit(s) at 2.00 USD each")
