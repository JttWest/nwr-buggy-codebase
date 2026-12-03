"""Mid-cycle proration: how much of a billing period is still ahead, and what it costs.

A plan change never re-anchors the billing period. The engine values the slice of the
current half-open period ``[start, end)`` that is still unconsumed at the moment of the
change, and settles the difference between the outgoing and incoming plans over that slice.
Fractions are :class:`decimal.Decimal`, amounts stay in integer minor units, and rounding
happens once, where the final amount is produced; intermediate factors and plan amounts are
not deliberately quantized first.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from .money import Money
from .timeutil import ensure_aware
from .utils import require

def _micros_between(start: datetime, end: datetime) -> int:
    """Return the whole microseconds from ``start`` to ``end``, signed and exact."""
    # timedelta floor division keeps this exact: a float seconds count would lose resolution
    # on a month-long period long before the microseconds mattered.
    return (ensure_aware(end) - ensure_aware(start)) // timedelta(microseconds=1)


def proration_factor(period_start: datetime, period_end: datetime, change_at: datetime) -> Decimal:
    """Return the fraction of a billing period still remaining at ``change_at``.

    The period is measured in microseconds rather than days, so a 28-day February and a
    31-day January both prorate exactly and a change mid-day is valued to the second.

    Args:
        period_start: Inclusive start of the half-open period.
        period_end: Exclusive end of the half-open period.
        change_at: Instant the plan change takes effect.

    Returns:
        A Decimal in ``[0, 1]`` at the active Decimal context's full precision: 1 when the
        change lands on or before the start, 0 when it lands on or after the end.

    Raises:
        ValidationError: If the period does not end after it starts.
    """
    total = _micros_between(period_start, period_end)
    require(total > 0, "a billing period must end after it starts")
    remaining = _micros_between(change_at, period_end)
    if remaining <= 0:
        return Decimal(0)
    if remaining >= total:
        return Decimal(1)
    return Decimal(remaining) / Decimal(total)


def prorate(amount: Money, factor: Decimal) -> Money:
    """Scale a full-period amount down to the fraction of the period it covers.

    Args:
        amount: Full-period amount, which may itself be negative.
        factor: Fraction of the period charged for, as :func:`proration_factor` returns.

    Returns:
        ``amount * factor`` rounded to a whole minor unit of ``amount``'s currency.

    Raises:
        ValidationError: If ``factor`` is negative or above 1.
    """
    require(Decimal(0) <= factor <= Decimal(1), "proration factor must be within [0, 1]")
    return amount * factor


def plan_change_delta(old_amount: Money, new_amount: Money,
                      period: tuple[datetime, datetime], change_at: datetime) -> Money:
    """Settle a mid-cycle plan change over the unconsumed remainder of the period.

    The customer has already been billed ``old_amount`` for the whole period, so only the
    remaining slice is re-valued. The full-period difference is prorated and rounded once,
    rather than rounding two plan shares independently before subtracting them.

    Args:
        old_amount: Full-period amount of the plan being left.
        new_amount: Full-period amount of the plan being joined.
        period: The half-open ``(start, end)`` bounds of the period being changed inside.
        change_at: Instant the new plan takes effect.

    Returns:
        A positive Money when the change costs more and the difference should be charged,
        and a negative Money when it costs less and the difference is owed back to the
        customer as a credit. Zero for a value-neutral change or one on the period end.

    Raises:
        ValidationError: If the period does not end after it starts.
        CurrencyMismatchError: If the two plan amounts use different currencies.
    """
    period_start, period_end = period
    factor = proration_factor(period_start, period_end, change_at)
    return prorate(new_amount - old_amount, factor)


def unused_time_credit(amount: Money, period: tuple[datetime, datetime],
                       change_at: datetime) -> Money:
    """Value the part of an already-billed amount the customer will not use.

    Args:
        amount: Full-period amount that was billed up front.
        period: The half-open ``(start, end)`` bounds of that period.
        change_at: Instant service on the billed plan stops.

    Returns:
        A non-negative Money covering ``[change_at, end)``, as an amount to hand back.

    Raises:
        ValidationError: If ``amount`` is negative or the period is not well formed.
    """
    require(not amount.is_negative(), "an already-billed amount cannot be negative")
    period_start, period_end = period
    factor = proration_factor(period_start, period_end, change_at)
    return prorate(amount, factor)
