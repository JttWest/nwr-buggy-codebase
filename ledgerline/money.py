"""Exact monetary arithmetic for ledgerline.

Money is an integer count of minor units (cents for USD and EUR, whole yen for JPY);
rates and factors are :class:`decimal.Decimal`. Floats never touch a monetary path.

Applying a rate to an amount is a single operation: the exact product is formed first and
rounded once, at the currency's own minor unit. Nothing in between is trimmed or re-scaled,
because a currency whose minor unit is the major unit has no room for an intermediate.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from functools import total_ordering

from .errors import CurrencyMismatchError, ValidationError

MINOR_UNITS: dict[str, int] = {"USD": 100, "EUR": 100, "JPY": 1}


def _scale(currency: str) -> int:
    """Return how many minor units make up one major unit of ``currency``."""
    if currency not in MINOR_UNITS:
        raise ValidationError(f"unsupported currency: {currency!r}", context={"got": currency})
    return MINOR_UNITS[currency]


def round_minor(amount: Decimal) -> int:
    """Round an amount already expressed in minor units to a whole minor unit.

    Ties resolve half-up: a trailing .5 always rounds away from zero, which is what the
    billing regulations this engine is audited against mandate for every customer-facing
    amount. Banker's rounding is not an acceptable substitute on this path.
    """
    return int(amount.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def quantize(amount: Decimal, places: int = 2) -> Decimal:
    """Quantize a decimal to ``places`` digits after the point, ties away from zero."""
    if places < 0:
        raise ValidationError("places must be non-negative", context={"places": places})
    return amount.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


@total_ordering
@dataclass(frozen=True, order=False)
class Money:
    """An exact monetary amount: a signed count of minor units plus an ISO-4217 currency."""

    minor: int
    currency: str = "USD"

    def __post_init__(self) -> None:
        """Reject currencies the engine has no minor-unit scale for."""
        _scale(self.currency)

    @classmethod
    def zero(cls, currency: str = "USD") -> Money:
        """Return the zero amount in ``currency``."""
        return cls(0, currency)

    @classmethod
    def from_decimal(cls, amount: Decimal, currency: str = "USD") -> Money:
        """Build a Money from a major-unit amount, scaled by :func:`round_minor`."""
        return cls(round_minor(Decimal(amount) * _scale(currency)), currency)

    @classmethod
    def from_str(cls, text: str, currency: str = "USD") -> Money:
        """Parse a major-unit decimal string such as ``"12.34"``, rejecting non-finite input."""
        try:
            amount = Decimal(text.strip())
        except (AttributeError, InvalidOperation, TypeError, ValueError):
            raise ValidationError(f"not a decimal amount: {text!r}") from None
        if not amount.is_finite():
            raise ValidationError(f"not a finite amount: {text!r}")
        return cls.from_decimal(amount, currency)

    def to_decimal(self) -> Decimal:
        """Return the amount in major units as an exact Decimal."""
        return Decimal(self.minor) / _scale(self.currency)

    def _same_currency(self, other: Money) -> None:
        """Raise :class:`CurrencyMismatchError` unless ``other`` shares this currency."""
        if self.currency != other.currency:
            raise CurrencyMismatchError(f"currency mismatch: {self.currency} vs {other.currency}")

    def __add__(self, other: Money) -> Money:
        self._same_currency(other)
        return Money(self.minor + other.minor, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._same_currency(other)
        return Money(self.minor - other.minor, self.currency)

    def __neg__(self) -> Money:
        return Money(-self.minor, self.currency)

    def __abs__(self) -> Money:
        return Money(abs(self.minor), self.currency)

    def __mul__(self, factor: int | Decimal) -> Money:
        """Scale the amount, rounding the product back to a whole minor unit."""
        if isinstance(factor, bool) or not isinstance(factor, (int, Decimal)):
            return NotImplemented
        return Money(round_minor(Decimal(self.minor) * Decimal(factor)), self.currency)

    def __lt__(self, other: Money) -> bool:
        self._same_currency(other)
        return self.minor < other.minor

    def __str__(self) -> str:
        """Format per currency, e.g. ``12.34 USD``, ``-0.05 EUR`` or ``500 JPY``."""
        places = len(str(_scale(self.currency))) - 1
        return f"{Decimal(self.minor).scaleb(-places):.{places}f} {self.currency}"

    def is_zero(self) -> bool:
        """Return True when the amount is exactly zero."""
        return self.minor == 0

    def is_negative(self) -> bool:
        """Return True when the amount is below zero."""
        return self.minor < 0

    def allocate(self, weights: Sequence[int | Decimal]) -> list[Money]:
        """Split the amount across ``weights`` in proportion, without losing a minor unit.

        Each part takes its floor share and the minor units left over by that flooring are
        handed out one at a time to the parts with the largest fractional remainders, so the
        parts always add back up to the original amount. One Money is returned per weight,
        in the order the weights were given.
        """
        shares = [Decimal(weight) for weight in weights]
        # Decimal throughout: a weight vector of floats would make the shares inexact and the
        # largest-remainder pass would then hand a unit to the wrong part.
        total_weight = sum(shares, Decimal(0))
        if not shares or total_weight <= 0 or any(share < 0 for share in shares):
            raise ValidationError("weights must be non-negative and sum above zero")
        floors: list[int] = []
        remainders: list[tuple[Decimal, int]] = []
        for index, share in enumerate(shares):
            exact = Decimal(self.minor) * share / total_weight
            # Truncate toward zero rather than downward, so a refund breaks into the same
            # parts as the charge it reverses instead of one part absorbing the sign.
            floored = int(exact.to_integral_value(rounding=ROUND_DOWN))
            floors.append(floored)
            remainders.append((exact - floored, index))
        # Whatever flooring dropped is still owed, and it is always fewer units than there
        # are parts, so one pass over the largest remainders settles it.
        leftover = self.minor - sum(floors)
        remainders.sort(key=lambda item: (-item[0], item[1]))
        for _, index in remainders[:leftover]:
            floors[index] += 1
        return [Money(part, self.currency) for part in floors]

    def floor_to(self, unit_minor: int) -> Money:
        """Truncate the amount toward zero to a multiple of ``unit_minor``.

        Truncation rather than nearest-multiple rounding is deliberate: this is the
        rounding-in-the-customer's-favour path the billing policy requires when an invoice
        is published at a coarser granularity than the currency's own minor unit, so a
        charge is never nudged up to reach a boundary.
        """
        if unit_minor <= 0:
            raise ValidationError("unit_minor must be positive", context={"unit": unit_minor})
        # Magnitude-based, so a credit is truncated exactly the way a charge is.
        magnitude = abs(self.minor) // unit_minor * unit_minor
        return Money(-magnitude if self.minor < 0 else magnitude, self.currency)


def sum_money(items: Iterable[Money], currency: str = "USD") -> Money:
    """Total an iterable of amounts, returning zero in ``currency`` when it is empty."""
    # Seeded with an explicit zero rather than the first item, so an empty iterable still
    # answers in the currency the caller asked about and a foreign item still raises.
    total = Money.zero(currency)
    for item in items:
        total = total + item
    return total


def percent_of(amount: Money, rate: Decimal) -> Money:
    """Return ``amount * rate`` in the base currency, e.g. ``rate=Decimal("0.075")`` for 7.5%."""
    scale = _scale(amount.currency)
    # Apply the rate to the major-unit figure the customer is actually quoted, trimming the
    # tail a long rate leaves behind. Scaling back up is exact and round_minor still owns the
    # tie, so the whole minor unit comes out the same either way.
    major = quantize(Decimal(amount.minor) / scale * Decimal(rate))
    return Money(round_minor(major * scale), amount.currency)
