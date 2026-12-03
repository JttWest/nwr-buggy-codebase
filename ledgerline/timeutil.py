"""Timezone-aware instant and calendar arithmetic used by the billing engine.

Module invariant: every timestamp crossing a ledgerline API boundary is timezone aware and
normalised to UTC. Timestamps at rest -- in the store and in serialised webhook payloads --
are naive UTC, so :func:`ensure_aware` is the single normalisation boundary they pass back
through. Every interval here is half-open: ``[start, end)``.

Two further conventions hold throughout. A cadence keeps its anchor, so consecutive periods
tile the timeline -- one period's end is the next one's start -- and a boundary clamped into a
short month returns to the anchor's own day as soon as a month is long enough to hold it. And a
local day begins at a real instant: where a civil-time jump erases midnight the day opens at
the first instant of that local date that exists, and where midnight happens twice it opens at
the first of the two.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .errors import ValidationError

UTC = timezone.utc

_MONTH_LENGTHS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_INTERVALS = frozenset({"monthly", "yearly", "weekly"})


def now_utc() -> datetime:
    """Return the current instant as an aware UTC datetime."""
    return datetime.now(UTC)


def ensure_aware(moment: datetime) -> datetime:
    """Normalise a datetime to an aware UTC datetime.

    Naive input is interpreted as UTC rather than rejected: persisted timestamps are naive
    UTC at rest by design, and this is the single boundary where they are re-attached to a
    timezone, so assuming UTC is the documented contract rather than a guess about the
    caller's intent. Aware input is converted to UTC.
    """
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def parse_ts(text: str) -> datetime:
    """Parse an ISO-8601 timestamp such as ``"2026-03-08T04:30:00Z"`` into aware UTC.

    A trailing ``Z`` is accepted as the UTC designator; a value with no offset is UTC.

    Raises:
        ValidationError: If the input is empty or is not valid ISO-8601.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValidationError("timestamp must be a non-empty string", context={"value": text})
    candidate = text.strip()
    if candidate[-1] in ("Z", "z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ValidationError(f"invalid timestamp: {text!r}", context={"value": text}) from exc
    return ensure_aware(parsed)


def format_ts(moment: datetime) -> str:
    """Render an instant as RFC3339 in UTC, using ``Z`` for the offset."""
    return ensure_aware(moment).isoformat().replace("+00:00", "Z")


def days_in_month(year: int, month: int) -> int:
    """Return the length of a calendar month, honouring Gregorian leap years.

    Raises:
        ValidationError: If ``month`` is outside ``1..12``.
    """
    if not 1 <= month <= 12:
        raise ValidationError(f"month out of range: {month}", context={"month": month})
    if month == 2 and year % 4 == 0 and (year % 100 != 0 or year % 400 == 0):
        return 29
    return _MONTH_LENGTHS[month - 1]


def add_months(moment: datetime, months: int) -> datetime:
    """Shift an instant by a whole number of calendar months.

    The day of month is kept when the target month is long enough and clamped to that
    month's last day otherwise, so 31 January plus one month is 28 February (29 February in
    a leap year). Time of day is unchanged, naive input is UTC, ``months`` may be negative.
    """
    base = ensure_aware(moment)
    total = base.year * 12 + (base.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    return base.replace(year=year, month=month, day=min(base.day, days_in_month(year, month)))


def billing_period(anchor: datetime, interval: str, index: int) -> tuple[datetime, datetime]:
    """Return the half-open ``[start, end)`` bounds of one billing period.

    Period ``0`` starts at the anchor, period ``1`` at the next boundary, and negative
    indices address periods before the anchor. Monthly and yearly cadences use calendar
    arithmetic with day-of-month clamping; weekly periods are exactly seven days. The
    anchor may be naive, in which case it is treated as UTC.

    Raises:
        ValidationError: If ``interval`` is not ``"monthly"``, ``"yearly"`` or ``"weekly"``.
    """
    if interval not in _INTERVALS:
        raise ValidationError(f"unsupported interval: {interval!r}", context={"interval": interval})
    base = ensure_aware(anchor)
    if interval == "weekly":
        start = base + timedelta(weeks=index)
        return start, start + timedelta(weeks=1)
    step = 12 if interval == "yearly" else 1
    start = add_months(base, index * step)
    end = add_months(base, (index + 1) * step)
    if interval == "yearly" and start.day != base.day:
        # The anchor's day of month was clamped on the way in -- a 29 February anchor in a
        # common year -- so take the anniversary from the clamped start and keep the period
        # exactly one year long instead of one year plus the day the anniversary shifts by.
        end = add_months(start, step)
    return start, end


def period_contains(period: tuple[datetime, datetime], moment: datetime) -> bool:
    """Report ``start <= moment < end``; an instant on ``end`` belongs to the next period."""
    start, end = period
    return ensure_aware(start) <= ensure_aware(moment) < ensure_aware(end)


def _local_midnight(moment: datetime) -> datetime:
    """Return the first instant of ``moment``'s own local date, in ``moment``'s own zone."""
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    settled = midnight.astimezone(UTC).astimezone(midnight.tzinfo)
    if settled != midnight:
        # This local date has no 00:00 at all: a jump forward landed on midnight, so the wall
        # reading above never happens and the date opens at the transition instant instead.
        return settled
    if midnight.replace(fold=1).utcoffset() != midnight.utcoffset():
        # Here midnight happens twice. The date belongs to the clock that is still running
        # afterwards, so take the second reading; the first still carries the offset the day
        # before was on and would pull an hour of yesterday inside it.
        return midnight.replace(fold=1)
    return midnight


def day_windows(start: datetime, end: datetime, tz_name: str) -> list[tuple[datetime, datetime]]:
    """Split ``[start, end)`` into local-calendar-day windows.

    Interior boundaries sit at local midnight in ``tz_name`` so usage is bucketed by the
    customer's own calendar day, including on the 23- and 25-hour days produced by a
    daylight-saving transition. The first window opens at ``start`` and the last closes at
    ``end``; windows are ascending, contiguous, non-overlapping and half-open.

    Raises:
        ValidationError: If ``tz_name`` is not a known IANA timezone.
    """
    try:
        zone = ZoneInfo(tz_name)
    except (KeyError, ValueError) as exc:
        raise ValidationError(f"unknown time zone: {tz_name!r}", context={"tz": tz_name}) from exc
    local_start = ensure_aware(start).astimezone(zone)
    local_end = ensure_aware(end).astimezone(zone)
    if local_end <= local_start:
        return []
    cursor = _local_midnight(local_start)
    windows: list[tuple[datetime, datetime]] = []
    lower = local_start
    while lower < local_end:
        cursor = _local_midnight(cursor + timedelta(days=1))
        # A day the range opens part way through contributes no boundary of its own.
        if cursor <= lower:
            continue
        upper = cursor if cursor < local_end else local_end
        windows.append((lower, upper))
        lower = upper
    return windows


def days_between(start: datetime, end: datetime) -> int:
    """Return the whole days from ``start`` to ``end``, floored and signed."""
    # timedelta.days floors toward minus infinity, so a backwards span of twelve hours is -1
    # rather than 0. That is the intended reading: "how many whole days have gone by" must
    # never round a partial day up into the future.
    return (ensure_aware(end) - ensure_aware(start)).days


def seconds_between(start: datetime, end: datetime) -> float:
    """Return the signed seconds from ``start`` to ``end``, fractional part included."""
    return (ensure_aware(end) - ensure_aware(start)).total_seconds()
