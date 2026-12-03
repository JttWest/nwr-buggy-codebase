"""Shared primitives: injectable clocks, stable hashing, and small iterable helpers."""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime, timedelta, timezone
from itertools import islice
from typing import Any, TypeVar

from .errors import ValidationError

T = TypeVar("T")

_FNV_OFFSET_BASIS_64 = 0xCBF29CE484222325
_FNV_PRIME_64 = 0x100000001B3
_UINT64_MASK = 0xFFFFFFFFFFFFFFFF
_NON_SLUG_CHARS = re.compile(r"[^a-z0-9]+")


class Clock:
    """Source of the current instant, injected so time-dependent code stays testable."""

    def now(self) -> datetime:
        """Return the current instant as a timezone-aware UTC datetime."""
        return datetime.now(timezone.utc)


class FixedClock(Clock):
    """Clock pinned to an instant the caller controls, for deterministic tests."""

    def __init__(self, at: datetime) -> None:
        self._at = at

    def now(self) -> datetime:
        """Return the pinned instant."""
        return self._at

    def advance(self, seconds: float) -> None:
        """Move the pinned instant forward by ``seconds``, which may be fractional."""
        self._at = self._at + timedelta(seconds=seconds)

    def set(self, at: datetime) -> None:
        """Replace the pinned instant with ``at``."""
        self._at = at


def stable_hash(value: str) -> str:
    """Return the FNV-1a 64-bit digest of ``value`` as 16 lowercase hex characters."""
    # Built-in hash() for str is salted per process by PYTHONHASHSEED, and these digests are
    # persisted (idempotency fingerprints, index shard keys), so the algorithm must be fixed.
    digest = _FNV_OFFSET_BASIS_64
    for byte in value.encode("utf-8"):
        digest = ((digest ^ byte) * _FNV_PRIME_64) & _UINT64_MASK
    return f"{digest:016x}"


def chunked(items: Iterable[T], size: int) -> Iterator[list[T]]:
    """Return an iterator of consecutive lists of at most ``size`` items.

    The source is consumed lazily and only the final chunk may be shorter than ``size``.

    Raises:
        ValidationError: If ``size`` is not positive.
    """
    require(size > 0, "chunk size must be positive", size=size)
    iterator = iter(items)
    return iter(lambda: list(islice(iterator, size)), [])


def deep_snapshot(value: Any) -> Any:
    """Return a copy of ``value`` whose nested containers are all freshly built.

    Every nested list, tuple and dict is rebuilt, so no container reachable from the result is
    shared with the argument and mutating the argument afterwards cannot change the snapshot,
    however deeply the mutation sits. Leaves are returned as they are: this snapshots the
    container spine, not the domain objects hanging off it.
    """
    if isinstance(value, dict):
        return {key: deep_snapshot(item) for key, item in value.items()}
    # Rows are copied as well as the sequence holding them, so a caller that keeps editing
    # a row it already handed over cannot reach the snapshot. copy.deepcopy is deliberately
    # avoided: it walks arbitrary object graphs and fires __deepcopy__ on domain objects that
    # belong to the caller, where only the container spine needs rebuilding.
    if isinstance(value, list):
        return [copy.copy(item) for item in value]
    if isinstance(value, tuple):
        return tuple(copy.copy(item) for item in value)
    return value


def coalesce(*values: T | None) -> T | None:
    """Return the first argument that is not ``None``, or ``None`` if every one is."""
    return next((value for value in values if value is not None), None)


def require(condition: bool, message: str, **context: Any) -> None:
    """Raise :class:`ValidationError` carrying ``context`` when ``condition`` is falsy."""
    if not condition:
        raise ValidationError(message, context=context)


def dedupe_preserving_order(items: Iterable[T], key: Callable[[T], Any]) -> list[T]:
    """Keep the first item seen for each distinct ``key(item)``, in encounter order."""
    first_seen: dict[Any, T] = {}
    for item in items:
        first_seen.setdefault(key(item), item)
    return list(first_seen.values())


def slugify(text: str) -> str:
    """Return a lowercase slug of ``text``, collapsing every other run of characters to '-'."""
    return _NON_SLUG_CHARS.sub("-", text.lower()).strip("-")
