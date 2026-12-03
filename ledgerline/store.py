"""In-memory entity storage with secondary indexes, filtering, and pagination.

The store is partitioned by ``kind`` -- a logical collection name such as ``"subscription"``
or ``"credit_grant"`` -- and every record in a kind carries a unique, non-empty string
``id``. Two structures back each kind. ``_by_id`` maps an id to the record itself and answers
identity lookups; ``_index`` is a secondary index mapping a ``(field, value)`` pair to the
records published under it, so listing every grant held by one customer never has to walk
the whole collection. The two are written together on every save and must be unwound
together whenever a record leaves the store, or a listing will disagree with a lookup. A
third structure, ``_seq``, stamps each id with the position it first entered its kind at, so
an index-served listing can be put back into the kind's own order without that walk.

Ordering is stable end to end. Listings come back in the order records first entered the
kind, whatever the secondary index has done with them since, and records a caller's
``sort_key`` ranks equally keep that same relative order in both directions.

Records are held by reference rather than copied: pulling a record out, mutating it, and
saving it again is the normal update path, which is why :meth:`Store.save` republishes the
indexes instead of assuming a record's indexed fields never move.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .errors import NotFoundError
from .utils import require

logger = logging.getLogger(__name__)

INDEXED_FIELDS: tuple[str, ...] = (
    "customer_id",
    "subscription_id",
    "plan_id",
    "meter",
    "status",
)


@dataclass
class Page:
    """One window over a filtered listing.

    Attributes:
        items: The records inside the window.
        offset: Index the window starts at within the filtered set.
        limit: Window size that was requested.
        total: Size of the whole filtered set, independent of the window.
        has_more: Whether records remain after this window.
    """

    items: list[Any]
    offset: int
    limit: int
    total: int
    has_more: bool


class Store:
    """A kind-partitioned in-memory record store with equality filtering."""

    def __init__(self) -> None:
        """Create an empty store holding no kinds."""
        self._by_id: dict[str, dict[str, Any]] = {}
        self._index: dict[str, dict[tuple[str, Any], dict[str, Any]]] = {}
        self._seq: dict[str, dict[str, int]] = {}

    def save(self, kind: str, entity: Any) -> Any:
        """Insert or replace one record under ``kind`` and return it.

        Saving an id that is already present replaces the stored record and republishes the
        secondary index, so a record whose indexed field moved to a new value stops being
        reachable through the old one.

        Raises:
            ValidationError: If ``kind`` is blank or the record has no usable ``id``.
        """
        require(bool(kind and kind.strip()), "store kind must be a non-empty string", kind=kind)
        entity_id = getattr(entity, "id", None)
        require(isinstance(entity_id, str) and bool(entity_id),
                "a stored entity must carry a non-empty string id", kind=kind)
        self._by_id.setdefault(kind, {})[entity_id] = entity
        stamps = self._seq.setdefault(kind, {})
        # Keep the position a record was first given: re-saving an id updates it in place and
        # must not shuffle it to the end of a listing; a fresh id takes the next free slot.
        stamps[entity_id] = stamps.get(entity_id, len(stamps))
        self._reindex(kind, entity_id, entity)
        return entity

    def get(self, kind: str, entity_id: str) -> Any:
        """Fetch one record of ``kind`` by id, by reference.

        Raises:
            NotFoundError: If the kind is unknown or holds no record with that id.
        """
        records = self._by_id.get(kind, {})
        if entity_id not in records:
            raise NotFoundError(f"no {kind} with id {entity_id!r}",
                                context={"kind": kind, "id": entity_id})
        return records[entity_id]

    def delete(self, kind: str, entity_id: str) -> None:
        """Remove one record together with every secondary-index entry pointing at it.

        Afterwards the record is gone from identity lookups and from listings alike:
        :meth:`get` reports it missing and :meth:`list_by` stops returning it under every
        filter it used to match.

        Raises:
            NotFoundError: If the kind is unknown or holds no record with that id.
        """
        records = self._by_id.get(kind, {})
        if entity_id not in records:
            raise NotFoundError(f"no {kind} with id {entity_id!r}",
                                context={"kind": kind, "id": entity_id})
        record = records.pop(entity_id)
        self._seq.get(kind, {}).pop(entity_id, None)
        buckets = self._index.get(kind, {})
        # A record only lives in the buckets its own indexed fields name, and _reindex keeps
        # that set in step on every save, so there is no need to sweep the whole index.
        for name in INDEXED_FIELDS:
            value = getattr(record, name, None)
            if value is None:
                continue
            bucket = buckets.get((name, value))
            if bucket is not None:
                bucket.pop(entity_id, None)
                if not bucket:
                    del buckets[(name, value)]
        logger.debug("deleted %s %s", kind, entity_id)

    def list_by(self, kind: str, **filters: Any) -> list[Any]:
        """List the records of ``kind`` matching every filter, in insertion order.

        Filters are combined with AND and compared by equality against attributes the record
        actually defines, so a missing attribute does not match a requested ``None``. A falsy
        value such as ``False``, ``0`` or ``""`` narrows the result like any other value.
        Fields named in :data:`INDEXED_FIELDS` are served from the secondary index; listings
        still follow the kind's original insertion order after records move between buckets.

        Args:
            kind: Collection to list; an unknown kind yields an empty list.
            **filters: Attribute name mapped to the value that attribute must equal.

        Returns:
            The matching records.
        """
        candidates: dict[str, Any] | None = None
        scanned: dict[str, Any] = {}
        for name, value in filters.items():
            if name in INDEXED_FIELDS:
                bucket = self._index.get(kind, {}).get((name, value), {})
                if candidates is None:
                    candidates = dict(bucket)
                else:
                    candidates = {rid: rec for rid, rec in candidates.items() if rid in bucket}
            else:
                scanned[name] = value
        if candidates is None:
            pool = list(self._by_id.get(kind, {}).values())
        else:
            # Bucket order is rewritten whenever a record moves between values, so the
            # candidate set is put back into the kind's own order by insertion stamp rather
            # than by walking the whole collection the index exists to avoid.
            stamps = self._seq.get(kind, {})
            pool = [record for _, record in
                    sorted(candidates.items(), key=lambda item: stamps.get(item[0], -1))]
        return [record for record in pool
                if all(hasattr(record, name) and getattr(record, name) == value
                       for name, value in scanned.items())]

    def count(self, kind: str, **filters: Any) -> int:
        """Count the records of ``kind`` matching the same filters :meth:`list_by` takes."""
        return len(self.list_by(kind, **filters))

    def page(
        self,
        kind: str,
        offset: int,
        limit: int,
        sort_key: Callable[[Any], Any] | None = None,
        reverse: bool = False,
        **filters: Any,
    ) -> Page:
        """Return one window over a filtered, optionally sorted listing.

        The window holds the ``limit`` records that follow ``offset``, or fewer when the
        filtered set runs out. ``total`` and ``has_more`` describe the whole filtered set
        rather than the window, so a caller can size a pager before walking it.

        Args:
            kind: Collection to page over.
            offset: Number of matching records to skip.
            limit: Maximum number of records in the window.
            sort_key: Key function ordering the filtered set; insertion order when omitted.
            reverse: Whether to reverse the ordering.
            **filters: Same equality filters :meth:`list_by` accepts.

        Returns:
            A :class:`Page` describing the window and the filtered set behind it.

        Raises:
            ValidationError: If ``offset`` is negative or ``limit`` is not positive.
        """
        require(offset >= 0, "page offset must not be negative", offset=offset)
        require(limit > 0, "page limit must be positive", limit=limit)
        records = self.list_by(kind, **filters)
        if sort_key is not None:
            # sorted() is stable, so equal keys keep insertion order; reversing afterwards
            # keeps that relationship intact for a descending window too.
            records = sorted(records, key=sort_key)
            if reverse:
                records.reverse()
        elif reverse:
            records = list(reversed(records))
        total = len(records)
        window = records[offset:offset + limit]
        return Page(items=window, offset=offset, limit=limit, total=total,
                    has_more=offset + limit < total)

    def clear(self, kind: str | None = None) -> None:
        """Drop the records and indexes of one kind, or of the whole store when ``kind`` is None."""
        if kind is None:
            self._by_id.clear()
            self._index.clear()
            self._seq.clear()
            return
        self._by_id.pop(kind, None)
        self._index.pop(kind, None)
        self._seq.pop(kind, None)

    def _reindex(self, kind: str, entity_id: str, entity: Any) -> None:
        """Publish a record into the secondary index and retire its stale placements.

        Fields the record does not define, or holds as ``None``, are left out of the index;
        saving such a value also retires any prior placement for that field.
        """
        buckets = self._index.setdefault(kind, {})
        for name in INDEXED_FIELDS:
            value = getattr(entity, name, None)
            for key, bucket in buckets.items():
                if key[0] == name and (value is None or key[1] != value):
                    bucket.pop(entity_id, None)
            if value is not None:
                buckets.setdefault((name, value), {})[entity_id] = entity
