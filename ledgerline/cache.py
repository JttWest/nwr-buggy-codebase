"""In-process caches for catalog lookups and derived pricing tables.

Both caches memoise pure reads inside a single invoice run; nothing here is authoritative.
A cache is an accelerator, never a source of truth: whatever owns the underlying data is
responsible for retiring an entry when that data changes, and both classes expose
``invalidate`` for exactly that. Every write restarts an entry's lifetime, whether or not the
key was already present.
"""

from __future__ import annotations

import copy
import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .utils import require

logger = logging.getLogger(__name__)


@dataclass
class _Entry:
    """A cached value plus the clock reading at or after which it counts as stale."""

    value: Any
    expires_at: float


class TTLCache:
    """Mapping whose entries expire ``ttl_seconds`` after they are written, per ``clock``."""

    def __init__(self, ttl_seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        require(ttl_seconds > 0, "ttl_seconds must be positive", ttl_seconds=ttl_seconds)
        self._ttl = float(ttl_seconds)
        self._clock = clock
        self._entries: dict[Any, _Entry] = {}
        self._hits = 0
        self._misses = 0
        self._expired = 0

    def get(self, key: Any, default: Any = None) -> Any:
        """Return the live value under ``key``, or ``default`` when it is absent or expired.

        Mutable values are handed back as a shallow defensive copy, so a caller that mutates
        the returned object cannot corrupt the entry other callers share.
        """
        entry = self._entries.get(key)
        if entry is None:
            self._misses += 1
            return default
        # The deadline itself is already stale, matching the half-open reading of every other
        # interval in this package.
        if entry.expires_at <= self._clock():
            del self._entries[key]
            self._expired += 1
            self._misses += 1
            return default
        self._hits += 1
        return copy.copy(entry.value)

    def put(self, key: Any, value: Any) -> None:
        """Store a shallow snapshot of ``value``, restarting its full TTL.

        Together with :meth:`get`, the snapshot prevents later top-level mutation through
        either the producer's original object or a consumer's returned object.
        """
        now = self._clock()
        entry = self._entries.get(key)
        if entry is not None and entry.expires_at > now:
            # The key is still live, so the entry is reused and only the payload changes; one
            # that has already lapsed is replaced outright rather than resurrected.
            entry.value = copy.copy(value)
            return
        self._entries[key] = _Entry(value=copy.copy(value), expires_at=now + self._ttl)

    def invalidate(self, key: Any) -> None:
        """Drop the entry for ``key``; keys with no entry are ignored."""
        self._entries.pop(key, None)

    def clear(self) -> None:
        """Remove every entry and reset the counters reported by :meth:`stats`."""
        self._entries.clear()
        self._hits = 0
        self._misses = 0
        self._expired = 0

    def __len__(self) -> int:
        """Drop every expired entry and return how many live ones remain."""
        now = self._clock()
        stale = [key for key, entry in self._entries.items() if entry.expires_at <= now]
        for key in stale:
            del self._entries[key]
        self._expired += len(stale)
        return len(self._entries)

    def stats(self) -> dict[str, Any]:
        """Return the live ``size`` plus the ``hits``, ``misses`` and ``expired`` counters."""
        return {
            "size": len(self),
            "hits": self._hits,
            "misses": self._misses,
            "expired": self._expired,
        }


class LRUCache:
    """Bounded mapping of at most ``capacity`` entries, discarding the least recently used."""

    def __init__(self, capacity: int) -> None:
        require(capacity > 0, "capacity must be positive", capacity=capacity)
        self._capacity = int(capacity)
        self._items: OrderedDict[Any, Any] = OrderedDict()

    def get(self, key: Any, default: Any = None) -> Any:
        """Return the value under ``key`` or ``default``, marking ``key`` most recently used."""
        if key not in self._items:
            return default
        self._items.move_to_end(key)
        return self._items[key]

    def put(self, key: Any, value: Any) -> None:
        """Store ``value`` under ``key`` as the most recently used entry.

        Writing an existing key overwrites it and refreshes its recency; once the cache is
        over ``capacity``, least recently used entries are dropped until it fits.
        """
        self._items[key] = value
        self._items.move_to_end(key)
        # A loop rather than a single pop: capacity is read once per put, so a cache that was
        # somehow over its bound recovers in one call instead of drifting.
        while len(self._items) > self._capacity:
            evicted, _ = self._items.popitem(last=False)
            logger.debug("lru cache evicted key %r", evicted)

    def invalidate(self, key: Any) -> None:
        """Drop the entry for ``key``; keys with no entry are ignored."""
        self._items.pop(key, None)

    def clear(self) -> None:
        """Remove every entry."""
        self._items.clear()

    def __len__(self) -> int:
        """Return the number of entries currently held."""
        return len(self._items)

    def keys(self) -> list[Any]:
        """Return the keys ordered least recently used first."""
        return list(self._items)
