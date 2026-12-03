"""Domain entities, enumerations, and the subscription state machine.

Every other module in :mod:`ledgerline` imports its data shapes from here, so the field
names, ordering, and defaults below are part of the package's public contract. Entities
hold data plus cheap structural validation only. Monetary fields are always
:class:`~ledgerline.money.Money` and default to zero; timestamps are aware UTC datetimes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from .errors import ValidationError
from .money import Money

VALID_INTERVALS: frozenset[str] = frozenset({"monthly", "yearly", "weekly"})


def _utc_now() -> datetime:
    """Return the current instant as an aware UTC datetime."""
    return datetime.now(timezone.utc)


def _check(condition: bool, message: str, **context: Any) -> None:
    """Raise a ValidationError carrying ``context`` when an invariant does not hold."""
    if not condition:
        raise ValidationError(message, context=context)


def _check_ids(entity: str, **fields: str) -> None:
    """Validate that each named field of ``entity`` holds a non-blank string."""
    for name, value in fields.items():
        _check(isinstance(value, str) and bool(value.strip()),
               f"{entity}.{name} must be a non-empty string", entity=entity, field=name)


class SubscriptionStatus(StrEnum):
    """Lifecycle states a subscription can occupy."""
    TRIALING = "trialing"
    ACTIVE = "active"
    PAST_DUE = "past_due"
    PAUSED = "paused"
    CANCELED = "canceled"
    EXPIRED = "expired"


class InvoiceStatus(StrEnum):
    """Lifecycle states an invoice can occupy."""
    DRAFT = "draft"
    OPEN = "open"
    PAID = "paid"
    VOID = "void"
    UNCOLLECTIBLE = "uncollectible"


class PricingModel(StrEnum):
    """Supported ways of turning a metered quantity into an amount."""
    FLAT = "flat"
    PER_UNIT = "per_unit"
    TIERED_GRADUATED = "tiered_graduated"
    TIERED_VOLUME = "tiered_volume"
    PACKAGE = "package"


class JobStatus(StrEnum):
    """Lifecycle states of a background job."""
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


_TIERED_MODELS = frozenset({PricingModel.TIERED_GRADUATED, PricingModel.TIERED_VOLUME})


@dataclass(frozen=True)
class Tier:
    """One band of a tiered price, bounded above by the inclusive unit count ``up_to``."""
    up_to: int | None
    unit_amount: Money
    flat_amount: Money | None = None

    def __post_init__(self) -> None:
        # up_to counts units rather than indexing them, so the smallest meaningful band is
        # `up_to=1`, covering the single first unit. Zero would be an empty band.
        _check(self.up_to is None or self.up_to >= 1, "Tier.up_to must be a positive unit count")


@dataclass(frozen=True)
class Price:
    """A validated rate card entry.

    For tiered models, bounds are strictly increasing, only the final tier is unbounded,
    and every tier amount uses the price currency.
    """
    id: str
    model: PricingModel
    currency: str
    unit_amount: Money | None = None
    tiers: tuple[Tier, ...] = ()
    package_size: int = 1

    def __post_init__(self) -> None:
        _check_ids("Price", id=self.id, currency=self.currency)
        _check(self.package_size >= 1, "Price.package_size must be at least 1", price_id=self.id)
        tiered = self.model in _TIERED_MODELS
        _check(not tiered or bool(self.tiers), "a tiered price requires tiers", price_id=self.id)
        _check(tiered or self.unit_amount is not None,
               "a non-tiered price requires a unit_amount", price_id=self.id)
        if tiered:
            _check(self.tiers[-1].up_to is None,
                   "a tier ladder must end with an unbounded tier", price_id=self.id)
            lower = 1  # first unit the current tier covers; up_to is inclusive
            for tier in self.tiers[:-1]:
                _check(tier.up_to is not None,
                       "only the last tier of a tiered price may be unbounded", price_id=self.id)
                # The band lower..up_to is up_to - lower + 1 units wide, and lower is already
                # the previous bound plus one, so a width that never goes negative is a bound
                # that is always strictly above the one before it.
                _check(tier.up_to - lower + 1 >= 0, "tier bounds must strictly increase",
                       price_id=self.id)
                lower = tier.up_to + 1
            _check(all(tier.unit_amount.currency == self.currency and
                       (tier.flat_amount is None or tier.flat_amount.currency == self.currency)
                       for tier in self.tiers),
                   "tier amounts must use the price currency", price_id=self.id)


@dataclass(frozen=True)
class Addon:
    """An optional subscription extra that may depend on other addons through ``requires``."""
    id: str
    name: str
    price_id: str
    requires: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _check_ids("Addon", id=self.id, name=self.name, price_id=self.price_id)


@dataclass(frozen=True)
class Plan:
    """A recurring plan billed on ``interval`` and optionally bundling addons."""
    id: str
    name: str
    price_id: str
    interval: str
    addon_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _check_ids("Plan", id=self.id, name=self.name, price_id=self.price_id)
        _check(self.interval in VALID_INTERVALS,
               "Plan.interval must be monthly, weekly, or yearly", plan_id=self.id)


@dataclass
class Customer:
    """A billable account; ``tz`` drives daily usage bucketing, ``tax_region`` drives tax."""
    id: str
    name: str
    email: str
    tz: str = "UTC"
    tax_region: str = "US-CA"
    tax_exempt: bool = False

    def __post_init__(self) -> None:
        _check_ids("Customer", id=self.id, name=self.name, email=self.email, tz=self.tz)
        _check("@" in self.email, "Customer.email must contain '@'", customer_id=self.id)


@dataclass
class Subscription:
    """A customer's plan enrolment and the half-open period currently being billed."""
    id: str
    customer_id: str
    plan_id: str
    status: SubscriptionStatus
    anchor: datetime
    period_start: datetime
    period_end: datetime
    addon_ids: list[str] = field(default_factory=list)
    created_at: datetime = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        _check_ids("Subscription", id=self.id, customer_id=self.customer_id, plan_id=self.plan_id)
        _check(self.period_end > self.period_start,
               "a subscription period must end after it starts", subscription_id=self.id)


@dataclass(frozen=True)
class UsageEvent:
    """A single metered usage record, de-duplicated on ``idempotency_key`` at ingest."""
    id: str
    subscription_id: str
    meter: str
    quantity: int
    ts: datetime
    idempotency_key: str

    def __post_init__(self) -> None:
        _check_ids("UsageEvent", id=self.id, subscription_id=self.subscription_id,
                   meter=self.meter, idempotency_key=self.idempotency_key)
        _check(self.quantity > 0, "UsageEvent.quantity must be positive", event_id=self.id)


@dataclass
class LineItem:
    """One printed invoice line; ``amount`` is the extended total for ``quantity`` units."""
    description: str
    quantity: int
    unit_amount: Money = field(default_factory=Money.zero)
    amount: Money = field(default_factory=Money.zero)
    taxable: bool = True
    kind: str = "usage"

    def __post_init__(self) -> None:
        _check_ids("LineItem", description=self.description, kind=self.kind)
        _check(self.quantity >= 0, "LineItem.quantity must not be negative", kind=self.kind)


@dataclass
class Invoice:
    """An assembled bill for one subscription period together with its money totals."""
    id: str
    customer_id: str
    subscription_id: str
    period_start: datetime
    period_end: datetime
    currency: str
    lines: list[LineItem] = field(default_factory=list)
    status: InvoiceStatus = InvoiceStatus.DRAFT
    subtotal: Money = field(default_factory=Money.zero)
    discount: Money = field(default_factory=Money.zero)
    taxable_base: Money = field(default_factory=Money.zero)
    tax: Money = field(default_factory=Money.zero)
    credits_applied: Money = field(default_factory=Money.zero)
    total: Money = field(default_factory=Money.zero)
    created_at: datetime = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        _check_ids("Invoice", id=self.id, customer_id=self.customer_id, currency=self.currency)


@dataclass
class CreditGrant:
    """Prepaid or goodwill credit; ``remaining`` shrinks as the ledger consumes the grant."""
    id: str
    customer_id: str
    amount: Money = field(default_factory=Money.zero)
    remaining: Money = field(default_factory=Money.zero)
    expires_at: datetime | None = None
    created_at: datetime = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        _check_ids("CreditGrant", id=self.id, customer_id=self.customer_id)
        _check(not self.amount.is_negative() and not self.remaining.is_negative(),
               "credit grant balances must not be negative", grant_id=self.id)


@dataclass
class Job:
    """A unit of background work handed to the worker pool."""
    id: str
    kind: str
    payload: dict = field(default_factory=dict)
    status: JobStatus = JobStatus.PENDING
    attempts: int = 0
    last_error: str | None = None

    def __post_init__(self) -> None:
        _check_ids("Job", id=self.id, kind=self.kind)
        _check(self.attempts >= 0, "Job.attempts must not be negative", job_id=self.id)


_S = SubscriptionStatus

ALLOWED_TRANSITIONS: dict[SubscriptionStatus, frozenset[SubscriptionStatus]] = {
    _S.TRIALING: frozenset({_S.ACTIVE, _S.CANCELED, _S.EXPIRED}),
    _S.ACTIVE: frozenset({_S.PAST_DUE, _S.PAUSED, _S.CANCELED}),
    _S.PAST_DUE: frozenset({_S.ACTIVE, _S.CANCELED, _S.EXPIRED}),
    _S.PAUSED: frozenset({_S.ACTIVE, _S.CANCELED}),
    _S.CANCELED: frozenset(),
    _S.EXPIRED: frozenset(),
}


def can_transition(current: SubscriptionStatus, target: SubscriptionStatus) -> bool:
    """Report whether a subscription may move from ``current`` to ``target``.

    Args:
        current: Status the subscription holds now.
        target: Status being requested.

    Returns:
        True when ``ALLOWED_TRANSITIONS`` permits the move. False for unknown statuses, for
        the terminal CANCELED and EXPIRED states, and for a no-op move to the same status.
    """
    return target in ALLOWED_TRANSITIONS.get(current, frozenset())
