"""Storage, indexing, filtering, and paging tests for :mod:`ledgerline.store`."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from ledgerline.errors import NotFoundError, ValidationError
from ledgerline.models import Customer, Subscription, SubscriptionStatus
from ledgerline.store import Store
from ledgerline.timeutil import UTC

ANCHOR = datetime(2026, 5, 1, tzinfo=UTC)
KIND = "subscription"


def _sub(sub_id: str, customer_id: str,
         status: SubscriptionStatus = SubscriptionStatus.ACTIVE) -> Subscription:
    return Subscription(id=sub_id, customer_id=customer_id, plan_id="basic", status=status,
                        anchor=ANCHOR, period_start=ANCHOR, period_end=ANCHOR + timedelta(days=30))


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        for sub in (_sub("sub_1", "cus_a"), _sub("sub_2", "cus_b"),
                    _sub("sub_3", "cus_a", SubscriptionStatus.PAUSED), _sub("sub_4", "cus_a")):
            self.store.save(KIND, sub)

    def test_save_returns_the_record_and_get_hands_it_back(self):
        sub = self.store.save(KIND, _sub("sub_5", "cus_c"))
        self.assertIs(self.store.get(KIND, "sub_5"), sub)
        with self.assertRaises(NotFoundError):
            self.store.get(KIND, "sub_missing")
        with self.assertRaises(NotFoundError):
            self.store.get("nothing_of_this_kind", "sub_1")
        with self.assertRaises(ValidationError):
            self.store.save("", _sub("sub_6", "cus_c"))
        with self.assertRaises(ValidationError):
            self.store.save(KIND, object())
        self.store.delete(KIND, "sub_5")
        with self.assertRaises(NotFoundError):
            self.store.get(KIND, "sub_5")
        with self.assertRaises(NotFoundError):
            self.store.delete(KIND, "sub_5")

    def test_listing_without_filters_keeps_insertion_order(self):
        self.assertEqual([sub.id for sub in self.store.list_by(KIND)],
                         ["sub_1", "sub_2", "sub_3", "sub_4"])
        self.assertEqual(self.store.list_by("unknown_kind"), [])

    def test_indexed_filters_narrow_and_combine_with_and(self):
        self.assertEqual([sub.id for sub in self.store.list_by(KIND, customer_id="cus_a")],
                         ["sub_1", "sub_3", "sub_4"])
        self.assertEqual(self.store.count(KIND, customer_id="cus_b"), 1)
        self.assertEqual(self.store.count(KIND, customer_id="cus_missing"), 0)
        self.assertEqual([sub.id for sub in self.store.list_by(
            KIND, customer_id="cus_a", status=SubscriptionStatus.ACTIVE)], ["sub_1", "sub_4"])

    def test_an_unindexed_filter_is_matched_by_scanning(self):
        self.store.save("customer", Customer(id="cus_a", name="Northwind", email="a@x.com"))
        self.store.save("customer", Customer(id="cus_b", name="Contoso", email="b@x.com"))
        self.assertEqual([c.id for c in self.store.list_by("customer", name="Contoso")],
                         ["cus_b"])

    def test_saving_a_moved_record_republishes_its_index_entry(self):
        moved = self.store.get(KIND, "sub_2")
        moved.customer_id = "cus_a"
        self.store.save(KIND, moved)
        self.assertEqual(self.store.count(KIND, customer_id="cus_b"), 0)
        self.assertEqual(sorted(s.id for s in self.store.list_by(KIND, customer_id="cus_a")),
                         ["sub_1", "sub_2", "sub_3", "sub_4"])

    def test_a_window_larger_than_the_collection_holds_everything(self):
        page = self.store.page(KIND, offset=0, limit=10)
        self.assertEqual([sub.id for sub in page.items],
                         ["sub_1", "sub_2", "sub_3", "sub_4"])
        self.assertEqual((page.offset, page.limit, page.total), (0, 10, 4))
        self.assertFalse(page.has_more)
        skipped = self.store.page(KIND, offset=1, limit=10)
        self.assertEqual([sub.id for sub in skipped.items], ["sub_2", "sub_3", "sub_4"])
        self.assertEqual(skipped.total, 4)

    def test_paging_can_sort_and_filter_at_the_same_time(self):
        page = self.store.page(KIND, offset=0, limit=10, sort_key=lambda sub: sub.id,
                               reverse=True, customer_id="cus_a")
        self.assertEqual([sub.id for sub in page.items], ["sub_4", "sub_3", "sub_1"])
        self.assertEqual(page.total, 3)
        for bad in ({"offset": -1, "limit": 10}, {"offset": 0, "limit": 0}):
            with self.assertRaises(ValidationError):
                self.store.page(KIND, **bad)
        self.store.save("customer", Customer(id="cus_a", name="A", email="a@example.com"))
        self.store.clear(KIND)
        self.assertEqual(self.store.list_by(KIND), [])
        self.assertEqual(len(self.store.list_by("customer")), 1)
        self.store.clear()
        self.assertEqual(self.store.list_by("customer"), [])
