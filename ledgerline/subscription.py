"""Subscription lifecycle: enrolment, status changes, plan moves, and period rollover.

:data:`~ledgerline.models.ALLOWED_TRANSITIONS` is the single source of truth for which status
moves are legal: CANCELED and EXPIRED are terminal, and a move to the status already held is
not a move at all. Billing periods are half-open ``[start, end)`` generated from the
subscription's anchor, so a pause or a plan change never drags the cadence off its day.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from .errors import StateTransitionError
from .models import Subscription, SubscriptionStatus, can_transition
from .store import Store
from .timeutil import billing_period, days_between, ensure_aware
from .utils import Clock

if TYPE_CHECKING:
    from .catalog import Catalog

logger = logging.getLogger(__name__)

SUBSCRIPTION_KIND = "subscription"
_TERMINAL_STATUSES = frozenset({SubscriptionStatus.CANCELED, SubscriptionStatus.EXPIRED})

# Shortest span each cadence can occupy, used to seed the period walk, so that a seeded
# index can never overshoot the period being looked for and the walk that follows still has
# to find it.
_SHORTEST_SPAN_DAYS = {"weekly": 7, "monthly": 28, "yearly": 365}


def _truncate_period(sub: Subscription, moment: datetime) -> None:
    """Close ``sub``'s current period at ``moment`` when it falls strictly inside it."""
    if ensure_aware(sub.period_start) < moment < ensure_aware(sub.period_end):
        sub.period_end = moment


class SubscriptionService:
    """Creates subscriptions and drives them through their lifecycle."""

    def __init__(self, store: Store, catalog: Catalog, clock: Clock | None = None) -> None:
        """Bind the service to the store holding subscriptions, a catalog, and a clock."""
        self._store = store
        self._catalog = catalog
        self._clock = clock or Clock()

    def create(self, customer_id: str, plan_id: str, at: datetime,
               trial: bool = False) -> Subscription:
        """Enrol a customer on a plan with its bundled addons and save the subscription.

        The first period runs one plan interval from ``at``, which also anchors the cadence,
        and ``trial`` opens the subscription in TRIALING rather than ACTIVE.

        Raises:
            NotFoundError: If the plan is not in the catalog.
            ValidationError: If ``customer_id`` is blank.
        """
        plan = self._catalog.get_plan(plan_id)
        anchor = ensure_aware(at)
        period_start, period_end = billing_period(anchor, plan.interval, 0)
        subscription = Subscription(
            id=f"sub_{uuid4().hex[:12]}", customer_id=customer_id, plan_id=plan.id,
            status=SubscriptionStatus.TRIALING if trial else SubscriptionStatus.ACTIVE,
            anchor=anchor, period_start=period_start, period_end=period_end,
            addon_ids=list(self._catalog.plan_addons(plan.id)), created_at=self._clock.now())
        self._store.save(SUBSCRIPTION_KIND, subscription)
        logger.info("created subscription %s on plan %s", subscription.id, plan.id)
        return subscription

    def transition(self, sub: Subscription, new_status: SubscriptionStatus) -> Subscription:
        """Move ``sub`` to ``new_status`` in place and persist it.

        Raises:
            StateTransitionError: If ALLOWED_TRANSITIONS forbids the move, which covers
                terminal CANCELED and EXPIRED states and no-op moves alike.
        """
        if not can_transition(sub.status, new_status):
            raise StateTransitionError(
                f"cannot move subscription from {sub.status} to {new_status}",
                context={"subscription_id": sub.id, "to": str(new_status)})
        logger.info("subscription %s moves %s -> %s", sub.id, sub.status, new_status)
        sub.status = new_status
        self._store.save(SUBSCRIPTION_KIND, sub)
        return sub

    def activate(self, sub: Subscription) -> Subscription:
        """Return a trialing, paused, or past-due subscription to ACTIVE via a transition."""
        return self.transition(sub, SubscriptionStatus.ACTIVE)

    def mark_past_due(self, sub: Subscription) -> Subscription:
        """Flag a subscription whose invoice went unpaid as PAST_DUE via a transition."""
        return self.transition(sub, SubscriptionStatus.PAST_DUE)

    def pause(self, sub: Subscription, at: datetime) -> Subscription:
        """Suspend billing from ``at``, closing the period there but leaving the anchor.

        A rejected transition leaves every field, including the period bounds, unchanged.

        Raises:
            StateTransitionError: If the current status may not reach PAUSED.
        """
        if not can_transition(sub.status, SubscriptionStatus.PAUSED):
            raise StateTransitionError(
                f"cannot move subscription from {sub.status} to {SubscriptionStatus.PAUSED}",
                context={"subscription_id": sub.id, "to": str(SubscriptionStatus.PAUSED)})
        moment = ensure_aware(at)
        _truncate_period(sub, moment)
        self.transition(sub, SubscriptionStatus.PAUSED)
        logger.info("subscription %s paused at %s", sub.id, moment)
        return sub

    def cancel(self, sub: Subscription, at: datetime) -> Subscription:
        """End a subscription at ``at``, closing its period and entering terminal CANCELED.

        A rejected transition leaves every field, including the period bounds, unchanged.

        Raises:
            StateTransitionError: If the subscription already sits in a terminal state.
        """
        if not can_transition(sub.status, SubscriptionStatus.CANCELED):
            raise StateTransitionError(
                f"cannot move subscription from {sub.status} to {SubscriptionStatus.CANCELED}",
                context={"subscription_id": sub.id, "to": str(SubscriptionStatus.CANCELED)})
        moment = ensure_aware(at)
        _truncate_period(sub, moment)
        self.transition(sub, SubscriptionStatus.CANCELED)
        logger.info("subscription %s canceled at %s", sub.id, moment)
        return sub

    def change_plan(self, sub: Subscription, new_plan_id: str, at: datetime) -> Subscription:
        """Move a subscription onto a different plan as of ``at``.

        A same-interval move keeps the current period so proration can value its remainder; a
        change of interval re-anchors on ``at``. Addons added on top of the old plan are kept.

        Raises:
            NotFoundError: If either plan is missing from the catalog.
            StateTransitionError: If the subscription is in a terminal state.
        """
        if sub.status in _TERMINAL_STATUSES:
            raise StateTransitionError(f"cannot change the plan of a {sub.status} subscription",
                                       context={"subscription_id": sub.id})
        new_plan = self._catalog.get_plan(new_plan_id)
        old_plan = self._catalog.get_plan(sub.plan_id)
        moment = ensure_aware(at)
        # The plan's own bundle rather than its expansion: an addon the customer asked
        # for is kept even when the old plan happened to pull it in as a requirement.
        bundled = set(old_plan.addon_ids)
        kept = [addon for addon in sub.addon_ids if addon not in bundled]
        incoming = self._catalog.plan_addons(new_plan.id)
        sub.addon_ids = [addon for addon in incoming if addon not in kept] + kept
        sub.plan_id = new_plan.id
        if new_plan.interval != old_plan.interval:
            sub.anchor = moment
            sub.period_start, sub.period_end = billing_period(moment, new_plan.interval, 0)
        self._store.save(SUBSCRIPTION_KIND, sub)
        logger.info("subscription %s moved to plan %s at %s", sub.id, new_plan.id, moment)
        return sub

    def advance_period(self, sub: Subscription) -> Subscription:
        """Roll a subscription onto the first anchored period after the current one.

        The search is seeded from the time already elapsed so a long-lived subscription does
        not re-walk every period it has ever had, then stepped forward until the first period
        starting after the current one is reached.

        Raises:
            NotFoundError: If the subscription's plan is missing from the catalog.
            StateTransitionError: If the subscription is in a terminal state.
        """
        if sub.status in _TERMINAL_STATUSES:
            raise StateTransitionError(f"cannot advance a {sub.status} subscription",
                                       context={"subscription_id": sub.id})
        plan = self._catalog.get_plan(sub.plan_id)
        current_start = ensure_aware(sub.period_start)
        elapsed_days = max(0, days_between(sub.anchor, current_start))
        index = elapsed_days // _SHORTEST_SPAN_DAYS[plan.interval]
        start, end = billing_period(sub.anchor, plan.interval, index)
        while start <= current_start:
            index += 1
            start, end = billing_period(sub.anchor, plan.interval, index)
        sub.period_start, sub.period_end = start, end
        self._store.save(SUBSCRIPTION_KIND, sub)
        logger.debug("subscription %s advanced to period %d [%s, %s)", sub.id, index, start, end)
        return sub
