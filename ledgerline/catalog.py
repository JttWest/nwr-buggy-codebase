"""Rate-card storage and addon dependency resolution.

The catalog is the in-memory source of truth for the definitions a billing run reads:
prices, plans, and the optional addons a plan bundles. It performs no money arithmetic. It
stores definitions, hands them back by id, and answers structural questions about them --
chiefly the order addons apply in when one addon requires another.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TypeVar

from .cache import LRUCache
from .errors import CycleError, NotFoundError
from .models import Addon, Plan, Price

logger = logging.getLogger(__name__)

T = TypeVar("T")


def _fetch(table: dict[str, T], kind: str, entity_id: str) -> T:
    """Return ``table[entity_id]``, or raise :class:`NotFoundError` naming ``kind``."""
    try:
        return table[entity_id]
    except KeyError:
        raise NotFoundError(f"unknown {kind}: {entity_id!r}",
                            context={"kind": kind, "id": entity_id}) from None


class Catalog:
    """A registry of prices, plans, and addons, each keyed by its own id.

    Resolving a price and resolving a plan's addon order are the hottest reads on a billing
    run -- every line item performs at least one -- so both are memoised in small bounded
    caches. The memos are accelerators and never authorities: the three registries below stay
    the source of truth, and registering an id again retires whatever the memos were holding
    that depends on it, so a corrected definition takes effect on the very next read rather
    than at some later eviction.
    """

    PRICE_MEMO_CAPACITY = 64
    ADDON_ORDER_MEMO_CAPACITY = 32

    def __init__(self) -> None:
        """Create an empty catalog with cold memos."""
        self._prices: dict[str, Price] = {}
        self._plans: dict[str, Plan] = {}
        self._addons: dict[str, Addon] = {}
        self._price_memo: LRUCache = LRUCache(self.PRICE_MEMO_CAPACITY)
        self._plan_addon_memo: LRUCache = LRUCache(self.ADDON_ORDER_MEMO_CAPACITY)

    def add_price(self, price: Price) -> Price:
        """Register ``price``, replacing any earlier one with the same id, and return it."""
        self._prices[price.id] = price
        self._price_memo.invalidate(price.id)
        logger.debug("catalog registered price %s (%s)", price.id, price.model)
        return price

    def add_plan(self, plan: Plan) -> Plan:
        """Register ``plan``, replacing any earlier one with the same id, and return it."""
        self._plans[plan.id] = plan
        self._plan_addon_memo.invalidate(plan.id)
        logger.debug("catalog registered plan %s on interval %s", plan.id, plan.interval)
        return plan

    def add_addon(self, addon: Addon) -> Addon:
        """Register ``addon``, replacing any earlier one with the same id, and return it."""
        self._addons[addon.id] = addon
        # A plan's memoised order is only as fresh as the addons that plan carries, so the
        # new definition retires the memo of every plan this addon takes part in.
        for plan in self._plans.values():
            if addon.id in plan.addon_ids:
                self._plan_addon_memo.invalidate(plan.id)
        logger.debug("catalog registered addon %s requiring %s", addon.id, addon.requires)
        return addon

    def get_price(self, price_id: str) -> Price:
        """Return the registered price, or raise :class:`NotFoundError`.

        Repeat lookups of the same id are served from the memo. Only resolved prices are
        memoised, so an id registered after a failed lookup resolves normally.
        """
        memoised = self._price_memo.get(price_id)
        if memoised is not None:
            return memoised
        price = _fetch(self._prices, "price", price_id)
        self._price_memo.put(price_id, price)
        return price

    def get_plan(self, plan_id: str) -> Plan:
        """Return the registered plan, or raise :class:`NotFoundError`."""
        return _fetch(self._plans, "plan", plan_id)

    def get_addon(self, addon_id: str) -> Addon:
        """Return the registered addon, or raise :class:`NotFoundError`."""
        return _fetch(self._addons, "addon", addon_id)

    def resolve_addons(self, addon_ids: Sequence[str]) -> list[str]:
        """Order addons so that every requirement comes before the addon that needs it.

        The requested ids are expanded with everything they require, transitively, and the
        result is de-duplicated so each addon appears exactly once, after all of the addons
        it depends on. Two requested addons sharing a requirement is ordinary and is not a
        cycle: the shared requirement is emitted once, ahead of both of them.

        Args:
            addon_ids: Addon ids to resolve, in the caller's preferred order.

        Returns:
            The dependency-first ordering, including every transitive requirement.

        Raises:
            NotFoundError: If an id, or something it requires, is not registered.
            CycleError: If the requirement graph contains a cycle.
        """
        ordered: list[str] = []
        resolved: set[str] = set()
        visiting: set[str] = set()

        def walk(addon_id: str) -> None:
            if addon_id in visiting:
                raise CycleError(f"addon dependency cycle at {addon_id!r}",
                                 context={"addon_id": addon_id, "open": sorted(visiting)})
            if addon_id in resolved:
                return
            visiting.add(addon_id)
            for required_id in self.get_addon(addon_id).requires:
                walk(required_id)
            visiting.discard(addon_id)
            resolved.add(addon_id)
            ordered.append(addon_id)

        for requested_id in dict.fromkeys(addon_ids):
            walk(requested_id)
        return ordered

    def plan_addons(self, plan_id: str) -> list[str]:
        """Return the plan's bundled addons, expanded and ordered dependency-first.

        The resolved order is memoised per plan and handed back as a fresh list each time.

        Raises:
            NotFoundError: If the plan or one of its addons is not registered.
            CycleError: If the requirement graph contains a cycle.
        """
        memoised = self._plan_addon_memo.get(plan_id)
        if memoised is not None:
            return list(memoised)
        order = self.resolve_addons(self.get_plan(plan_id).addon_ids)
        self._plan_addon_memo.put(plan_id, tuple(order))
        return order

    def validate(self) -> list[str]:
        """Report every reference in the catalog that points at something missing.

        Plan price ids, plan addon ids, addon price ids, and addon requirement ids are all
        checked against what is registered.

        Returns:
            Problem descriptions, sorted for stable output and empty when the catalog is
            internally consistent.
        """
        problems: list[str] = []
        for plan in self._plans.values():
            if plan.price_id not in self._prices:
                problems.append(f"plan {plan.id!r} references unknown price {plan.price_id!r}")
            for addon_id in plan.addon_ids:
                if addon_id not in self._addons:
                    problems.append(f"plan {plan.id!r} references unknown addon {addon_id!r}")
        for addon in self._addons.values():
            if addon.price_id not in self._prices:
                problems.append(f"addon {addon.id!r} references unknown price {addon.price_id!r}")
            for required_id in addon.requires:
                if required_id not in self._addons:
                    problems.append(f"addon {addon.id!r} requires unknown addon {required_id!r}")
        return sorted(problems)
