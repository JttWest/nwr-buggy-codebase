"""Tax, credit-ledger, and invoice-assembly tests."""

from __future__ import annotations

import unittest
from datetime import datetime
from decimal import Decimal

from ledgerline.catalog import Catalog
from ledgerline.credits import CreditLedger
from ledgerline.errors import StateTransitionError
from ledgerline.invoice import InvoiceBuilder, TaxEngine
from ledgerline.models import (
    Addon, Customer, InvoiceStatus, Plan, Price, PricingModel, Subscription, SubscriptionStatus,
)
from ledgerline.money import Money
from ledgerline.store import Store
from ledgerline.timeutil import UTC
from ledgerline.utils import FixedClock

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
PERIOD = (datetime(2026, 5, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC))
JUNE_30 = datetime(2026, 6, 30, tzinfo=UTC)
JULY_1 = datetime(2026, 7, 1, tzinfo=UTC)


def _customer(**overrides) -> Customer:
    return Customer(**{"id": "cus_1", "name": "Northwind Ltd", "email": "ap@northwind.example",
                       "tax_region": "US-CA", **overrides})


class TaxEngineTest(unittest.TestCase):
    def test_the_rate_follows_the_region_and_the_exemption(self):
        engine = TaxEngine({"US-CA": Decimal("0.0875"), "US-OR": Decimal("0")})
        self.assertEqual(engine.rate_for(_customer()), Decimal("0.0875"))
        self.assertEqual(engine.rate_for(_customer(tax_region="US-OR")), Decimal("0"))
        self.assertEqual(engine.rate_for(_customer(tax_region="ZZ-99")), Decimal("0"))
        self.assertEqual(engine.rate_for(_customer(tax_exempt=True)), Decimal("0"))
        self.assertEqual(engine.tax_for(Money(10000), _customer()), Money(875))
        self.assertEqual(engine.tax_for(Money.zero(), _customer()), Money.zero())
        self.assertEqual(engine.tax_for(Money(10000), _customer(tax_exempt=True)), Money.zero())


class CreditLedgerTest(unittest.TestCase):
    def setUp(self):
        self.ledger = CreditLedger(Store(), clock=FixedClock(NOW))

    def test_a_grant_is_available_until_it_lapses(self):
        forever = self.ledger.grant("cus_1", Money(2500))
        self.assertEqual((forever.amount, forever.remaining), (Money(2500), Money(2500)))
        self.assertIsNone(forever.expires_at)
        self.assertEqual(self.ledger.available("cus_1", NOW), Money(2500))
        self.assertEqual(self.ledger.available("cus_other", NOW), Money.zero())
        lapsing = self.ledger.grant("cus_2", Money(500), expires_at=JUNE_30)
        self.assertEqual(self.ledger.available("cus_2", NOW), Money(500))
        self.assertEqual(self.ledger.available("cus_2", JULY_1), Money.zero())
        self.assertEqual(self.ledger.expire(NOW), Money.zero())
        self.assertEqual(self.ledger.expire(JULY_1), Money(500))
        self.assertEqual(lapsing.remaining, Money.zero())

    def test_apply_draws_the_soonest_expiring_grant_first(self):
        early = self.ledger.grant("cus_1", Money(500), expires_at=JUNE_30)
        late = self.ledger.grant("cus_1", Money(800),
                                 expires_at=datetime(2026, 12, 31, tzinfo=UTC))
        applied, draws = self.ledger.apply("cus_1", Money(900), NOW)
        self.assertEqual(applied, Money(900))
        self.assertEqual(draws, [(early.id, Money(500)), (late.id, Money(400))])
        self.assertEqual((early.remaining, late.remaining), (Money.zero(), Money(400)))
        self.assertEqual(self.ledger.available("cus_1", NOW), Money(400))


class InvoiceBuilderTest(unittest.TestCase):
    def setUp(self):
        clock, catalog = FixedClock(NOW), Catalog()
        for price_id, minor in (("plan_basic", 3000), ("addon_seats", 1000)):
            catalog.add_price(Price(id=price_id, model=PricingModel.FLAT, currency="USD",
                                    unit_amount=Money(minor)))
        catalog.add_price(Price(id="api_calls", model=PricingModel.PER_UNIT, currency="USD",
                                unit_amount=Money(2)))
        catalog.add_addon(Addon(id="extra_seats", name="Extra Seats", price_id="addon_seats"))
        catalog.add_plan(Plan(id="basic", name="Basic", price_id="plan_basic",
                              interval="monthly", addon_ids=("extra_seats",)))
        self.credits = CreditLedger(Store(), clock=clock)
        self.builder = InvoiceBuilder(catalog, self.credits,
                                      TaxEngine({"US-CA": Decimal("0.10")}), clock=clock)
        self.subscription = Subscription(
            id="sub_1", customer_id="cus_1", plan_id="basic", status=SubscriptionStatus.ACTIVE,
            anchor=PERIOD[0], period_start=PERIOD[0], period_end=PERIOD[1],
            addon_ids=["extra_seats"])

    def _build(self, customer=None, usage=None, **kwargs):
        return self.builder.build(self.subscription, customer or _customer(),
                                  {"api_calls": 500} if usage is None else usage,
                                  PERIOD, **kwargs)

    def test_build_prices_the_plan_its_addon_and_the_metered_usage(self):
        invoice = self._build()
        self.assertEqual([line.kind for line in invoice.lines], ["plan", "addon", "usage"])
        self.assertEqual([line.description for line in invoice.lines],
                         ["Basic (monthly)", "Extra Seats", "Usage - api_calls"])
        self.assertEqual([line.amount for line in invoice.lines],
                         [Money(3000), Money(1000), Money(1000)])
        self.assertEqual((invoice.lines[2].quantity, invoice.lines[2].unit_amount),
                         (500, Money(2)))
        self.assertEqual(invoice.status, InvoiceStatus.DRAFT)
        self.assertEqual((invoice.currency, invoice.subtotal), ("USD", Money(5000)))
        self.assertEqual((invoice.discount, invoice.taxable_base, invoice.tax),
                         (Money.zero(), Money(5000), Money(500)))
        self.assertEqual((invoice.period_start, invoice.period_end), PERIOD)

    def test_a_meter_with_no_registered_price_is_not_billed(self):
        invoice = self._build(usage={"api_calls": 500, "mystery_meter": 99})
        self.assertEqual([line.kind for line in invoice.lines], ["plan", "addon", "usage"])
        self.assertEqual(invoice.subtotal, Money(5000))

    def test_a_discount_reduces_the_taxable_base(self):
        exempt = _customer(tax_exempt=True)
        invoice = self._build(customer=exempt, discount_rate=Decimal("0.10"))
        self.assertEqual((invoice.subtotal, invoice.discount), (Money(5000), Money(500)))
        self.assertEqual((invoice.taxable_base, invoice.tax), (Money(4500), Money.zero()))
        self.assertEqual(self.builder.finalize(invoice, exempt).total, Money(4500))

    def test_finalize_opens_the_invoice_and_totals_it_once(self):
        invoice = self.builder.finalize(self._build(), _customer())
        self.assertEqual(invoice.status, InvoiceStatus.OPEN)
        self.assertEqual((invoice.credits_applied, invoice.total), (Money.zero(), Money(5500)))
        with self.assertRaises(StateTransitionError):
            self.builder.finalize(invoice, _customer())

    def test_finalize_spends_credit_worth_less_than_the_invoice(self):
        self.credits.grant("cus_1", Money(1500))
        invoice = self.builder.finalize(self._build(), _customer())
        self.assertEqual((invoice.credits_applied, invoice.total), (Money(1500), Money(4000)))
        self.assertEqual(self.credits.available("cus_1", NOW), Money.zero())
