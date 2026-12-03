"""Exact-arithmetic tests for :mod:`ledgerline.money`."""

from __future__ import annotations

import unittest
from decimal import Decimal

from ledgerline.errors import CurrencyMismatchError, ValidationError
from ledgerline.money import Money, percent_of, quantize, round_minor, sum_money


class MoneyTest(unittest.TestCase):
    def test_rounding_helpers(self):
        self.assertEqual(round_minor(Decimal("2.4")), 2)
        self.assertEqual(round_minor(Decimal("2.6")), 3)
        self.assertEqual(round_minor(Decimal("-3.7")), -4)
        self.assertEqual(quantize(Decimal("1.2345"), 2), Decimal("1.23"))
        self.assertEqual(quantize(Decimal("1.2367"), 2), Decimal("1.24"))

    def test_construction_conversion_and_formatting(self):
        self.assertEqual(Money.zero("EUR"), Money(0, "EUR"))
        self.assertEqual(Money.from_decimal(Decimal("19.99")), Money(1999))
        self.assertEqual(Money.from_str(" 12.34 "), Money(1234))
        self.assertEqual(Money(1999).to_decimal(), Decimal("19.99"))
        self.assertEqual(Money(500, "JPY").to_decimal(), Decimal(500))
        self.assertEqual(str(Money(1234)), "12.34 USD")
        self.assertEqual(str(Money(-5, "EUR")), "-0.05 EUR")
        self.assertEqual(str(Money(500, "JPY")), "500 JPY")

    def test_bad_input_is_rejected(self):
        for build in (lambda: Money(100, "GBP"), lambda: Money.from_str("twelve"),
                      lambda: Money.from_str("Infinity"), lambda: quantize(Decimal(1), -1),
                      lambda: Money(1000).allocate([0, 0])):
            with self.assertRaises(ValidationError):
                build()
        with self.assertRaises(CurrencyMismatchError):
            Money(100, "USD") + Money(100, "EUR")

    def test_arithmetic_and_comparison(self):
        self.assertEqual(Money(1000) + Money(250), Money(1250))
        self.assertEqual(Money(1000) - Money(250), Money(750))
        self.assertEqual(-Money(750), Money(-750))
        self.assertEqual(abs(Money(-750)), Money(750))
        self.assertEqual(Money(299) * 4, Money(1196))
        self.assertEqual(Money(1200) * Decimal("0.25"), Money(300))
        self.assertLess(Money(100), Money(200))
        self.assertLessEqual(Money(200), Money(200))
        self.assertNotEqual(Money(100, "USD"), Money(100, "EUR"))
        self.assertEqual(len({Money(100), Money(100), Money(200)}), 2)
        self.assertTrue(Money.zero().is_zero())
        self.assertTrue(Money(-1).is_negative())

    def test_allocate_floor_sum_and_percent(self):
        self.assertEqual(Money(1000).allocate([1, 1, 1, 1]), [Money(250)] * 4)
        self.assertEqual(Money(900).allocate([2, 1]), [Money(600), Money(300)])
        self.assertEqual(Money(1234).floor_to(10), Money(1230))
        self.assertEqual(Money(-1234).floor_to(100), Money(-1200))
        self.assertEqual(sum_money([Money(100), Money(250), Money(5)]), Money(355))
        self.assertEqual(sum_money([], "EUR"), Money.zero("EUR"))
        self.assertEqual(percent_of(Money(10000), Decimal("0.0875")), Money(875))
        self.assertEqual(percent_of(Money(6000), Decimal(0)), Money.zero())
