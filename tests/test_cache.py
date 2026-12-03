"""Expiry, eviction, and snapshot tests for :mod:`ledgerline.cache`."""

from __future__ import annotations

import unittest

from ledgerline.cache import LRUCache, TTLCache
from ledgerline.errors import ValidationError


class FakeClock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TTLCacheTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.cache = TTLCache(ttl_seconds=10, clock=self.clock)

    def test_a_value_is_served_until_its_deadline_and_not_after(self):
        self.cache.put("k", "v")
        self.clock.advance(9)
        self.assertEqual(self.cache.get("k"), "v")
        self.clock.advance(1)
        self.assertIsNone(self.cache.get("k"))
        self.assertEqual(self.cache.get("k", "fallback"), "fallback")

    def test_a_missing_key_returns_the_default(self):
        self.assertIsNone(self.cache.get("absent"))
        self.assertEqual(self.cache.get("absent", 7), 7)

    def test_entries_are_shallow_snapshots_in_both_directions(self):
        original = {"rate": 1}
        self.cache.put("k", original)
        original["rate"] = 2
        self.assertEqual(self.cache.get("k"), {"rate": 1})
        handed_back = self.cache.get("k")
        handed_back["rate"] = 3
        self.assertEqual(self.cache.get("k"), {"rate": 1})

    def test_invalidate_and_clear_drop_entries(self):
        self.cache.put("a", 1)
        self.cache.put("b", 2)
        self.cache.invalidate("a")
        self.cache.invalidate("never-present")
        self.assertIsNone(self.cache.get("a"))
        self.assertEqual(self.cache.get("b"), 2)
        self.cache.clear()
        self.assertEqual(len(self.cache), 0)

    def test_stats_count_hits_misses_and_expiries(self):
        self.cache.put("k", "v")
        self.cache.get("k")
        self.cache.get("absent")
        self.clock.advance(11)
        self.cache.get("k")
        stats = self.cache.stats()
        self.assertEqual((stats["hits"], stats["misses"], stats["expired"], stats["size"]),
                         (1, 2, 1, 0))

    def test_a_non_positive_ttl_is_refused(self):
        for bad in (0, -1):
            with self.assertRaises(ValidationError):
                TTLCache(ttl_seconds=bad)


class LRUCacheTest(unittest.TestCase):
    def test_the_least_recently_used_entry_is_discarded_first(self):
        cache = LRUCache(capacity=2)
        cache.put("a", 1)
        cache.put("b", 2)
        self.assertEqual(cache.get("a"), 1)      # "a" is now the most recently used
        cache.put("c", 3)
        self.assertIsNone(cache.get("b"))
        self.assertEqual((cache.get("a"), cache.get("c")), (1, 3))
        self.assertEqual(len(cache), 2)

    def test_overwriting_a_key_refreshes_it_without_growing_the_cache(self):
        cache = LRUCache(capacity=2)
        cache.put("a", 1)
        cache.put("b", 2)
        cache.put("a", 10)
        self.assertEqual((len(cache), cache.get("a")), (2, 10))
        cache.put("c", 3)
        self.assertIsNone(cache.get("b"))

    def test_keys_are_reported_least_recently_used_first(self):
        cache = LRUCache(capacity=3)
        for key, value in (("a", 1), ("b", 2), ("c", 3)):
            cache.put(key, value)
        cache.get("a")
        self.assertEqual(cache.keys(), ["b", "c", "a"])

    def test_invalidate_and_clear_drop_entries(self):
        cache = LRUCache(capacity=3)
        cache.put("a", 1)
        cache.invalidate("a")
        cache.invalidate("never-present")
        self.assertIsNone(cache.get("a"))
        cache.put("b", 2)
        cache.clear()
        self.assertEqual(len(cache), 0)

    def test_a_non_positive_capacity_is_refused(self):
        with self.assertRaises(ValidationError):
            LRUCache(capacity=0)


if __name__ == "__main__":
    unittest.main()
