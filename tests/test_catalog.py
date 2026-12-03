"""Registration, memoisation, and addon dependency tests for :mod:`ledgerline.catalog`."""

from __future__ import annotations

import unittest

from ledgerline.catalog import Catalog
from ledgerline.errors import CycleError, NotFoundError
from ledgerline.models import Addon, Plan, Price, PricingModel, Tier
from ledgerline.money import Money


def _flat(price_id: str, minor: int) -> Price:
    return Price(id=price_id, model=PricingModel.FLAT, currency="USD",
                 unit_amount=Money(minor))


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.catalog = Catalog()
        for price_id, minor in (("plan_basic", 3000), ("addon", 1000)):
            self.catalog.add_price(_flat(price_id, minor))
        # A linear requirement chain: reporting needs export, export needs storage.
        self.catalog.add_addon(Addon(id="storage", name="Storage", price_id="addon"))
        self.catalog.add_addon(Addon(id="export", name="Export", price_id="addon",
                                     requires=("storage",)))
        self.catalog.add_addon(Addon(id="reporting", name="Reporting", price_id="addon",
                                     requires=("export",)))
        self.catalog.add_plan(Plan(id="basic", name="Basic", price_id="plan_basic",
                                   interval="monthly", addon_ids=("reporting",)))

    def test_lookups_return_what_was_registered_and_report_what_was_not(self):
        self.assertEqual(self.catalog.get_price("plan_basic").unit_amount, Money(3000))
        self.assertEqual(self.catalog.get_plan("basic").interval, "monthly")
        self.assertEqual(self.catalog.get_addon("storage").name, "Storage")
        for missing in (self.catalog.get_price, self.catalog.get_plan, self.catalog.get_addon):
            with self.assertRaises(NotFoundError):
                missing("nope")

    def test_re_registering_a_price_takes_effect_on_the_next_lookup(self):
        self.assertEqual(self.catalog.get_price("plan_basic").unit_amount, Money(3000))
        self.catalog.add_price(_flat("plan_basic", 4500))
        self.assertEqual(self.catalog.get_price("plan_basic").unit_amount, Money(4500))

    def test_a_repeated_lookup_returns_the_same_registered_object(self):
        first = self.catalog.get_price("addon")
        self.assertIs(self.catalog.get_price("addon"), first)

    def test_requirements_come_before_the_addons_that_need_them(self):
        self.assertEqual(self.catalog.resolve_addons(["reporting"]),
                         ["storage", "export", "reporting"])
        self.assertEqual(self.catalog.plan_addons("basic"),
                         ["storage", "export", "reporting"])
        self.assertEqual(self.catalog.resolve_addons([]), [])

    def test_the_resolved_order_is_a_fresh_list_each_time(self):
        first = self.catalog.plan_addons("basic")
        first.append("tampered")
        self.assertEqual(self.catalog.plan_addons("basic"),
                         ["storage", "export", "reporting"])

    def test_re_registering_a_plan_changes_the_order_it_resolves_to(self):
        self.assertEqual(self.catalog.plan_addons("basic"),
                         ["storage", "export", "reporting"])
        self.catalog.add_plan(Plan(id="basic", name="Basic", price_id="plan_basic",
                                   interval="monthly", addon_ids=("storage",)))
        self.assertEqual(self.catalog.plan_addons("basic"), ["storage"])

    def test_a_requirement_cycle_is_refused(self):
        self.catalog.add_addon(Addon(id="left", name="Left", price_id="addon",
                                     requires=("right",)))
        self.catalog.add_addon(Addon(id="right", name="Right", price_id="addon",
                                     requires=("left",)))
        with self.assertRaises(CycleError):
            self.catalog.resolve_addons(["left"])

    def test_validate_reports_every_dangling_reference(self):
        self.assertEqual(self.catalog.validate(), [])
        self.catalog.add_plan(Plan(id="ghost", name="Ghost", price_id="missing_price",
                                   interval="monthly", addon_ids=("missing_addon",)))
        self.catalog.add_addon(Addon(id="orphan", name="Orphan", price_id="gone",
                                     requires=("also_gone",)))
        self.assertEqual(self.catalog.validate(), [
            "addon 'orphan' references unknown price 'gone'",
            "addon 'orphan' requires unknown addon 'also_gone'",
            "plan 'ghost' references unknown addon 'missing_addon'",
            "plan 'ghost' references unknown price 'missing_price'",
        ])

    def test_a_tier_ladder_must_be_well_formed(self):
        ladder = Price(id="tiered", model=PricingModel.TIERED_GRADUATED, currency="USD",
                       tiers=(Tier(up_to=100, unit_amount=Money(5)),
                              Tier(up_to=1000, unit_amount=Money(3)),
                              Tier(up_to=None, unit_amount=Money(1))))
        self.assertIs(self.catalog.add_price(ladder), ladder)
        self.assertEqual(len(self.catalog.get_price("tiered").tiers), 3)


if __name__ == "__main__":
    unittest.main()
