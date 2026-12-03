"""Turning a metered quantity into money.

Every function here is pure: it reads a :class:`~ledgerline.models.Price` and a quantity and
returns a :class:`~ledgerline.money.Money` in that price's currency. Nothing is stored, no
clock is consulted, and no float ever takes part in the arithmetic.

The tier convention, shared by both tiered models: ``Price.tiers`` is ordered ascending by
``up_to``, and a tier's ``up_to`` is the INCLUSIVE upper bound of the unit range it covers,
so a tier with ``up_to=10`` covers units 1 through 10 and the tier after it picks up at unit
11. The final tier carries ``up_to=None``, meaning it is unbounded: it absorbs every unit
above the previous tier's bound, however many there are. A tier's optional ``flat_amount``
is a one-off charge added whenever that tier is used.
"""

from __future__ import annotations

import logging
from bisect import bisect_right
from collections.abc import Callable

from .errors import ValidationError
from .models import Price, PricingModel, Tier
from .money import Money
from .utils import require

logger = logging.getLogger(__name__)


def _check_quantity(price: Price, quantity: int) -> None:
    """Reject a quantity that is not a whole, non-negative count of units."""
    require(isinstance(quantity, int) and not isinstance(quantity, bool),
            "quantity must be an integer", price_id=price.id, quantity=repr(quantity))
    require(quantity >= 0, "quantity must not be negative", price_id=price.id, quantity=quantity)


def _unit_amount(price: Price) -> Money:
    """Return the price's per-unit amount, which must be present and in its currency."""
    amount = price.unit_amount
    if amount is None:
        raise ValidationError("price declares no unit_amount", context={"price_id": price.id})
    require(amount.currency == price.currency, "unit_amount currency does not match the price",
            price_id=price.id, expected=price.currency, got=amount.currency)
    return amount


def _require_tiers(price: Price) -> tuple[Tier, ...]:
    """Return the price's tier ladder, raising :class:`ValidationError` if it is empty."""
    if not price.tiers:
        raise ValidationError("a tiered price needs at least one tier",
                              context={"price_id": price.id})
    return price.tiers


def _tier_flat(tier: Tier, currency: str) -> Money:
    """Return the tier's one-off flat charge, or zero in ``currency`` when it has none."""
    if tier.flat_amount is None:
        return Money.zero(currency)
    return tier.flat_amount


def price_flat(price: Price, quantity: int) -> Money:
    """Charge one fixed amount for the period, whatever the metered quantity is.

    ``quantity`` is accepted for symmetry with the other models and deliberately unused: a
    flat fee is owed even for a period with no usage at all.

    Raises:
        ValidationError: If the quantity is negative or the price has no ``unit_amount``.
    """
    _check_quantity(price, quantity)
    return _unit_amount(price)


def price_per_unit(price: Price, quantity: int) -> Money:
    """Charge ``unit_amount`` for every metered unit, zero units costing nothing.

    Raises:
        ValidationError: If the quantity is negative or the price has no ``unit_amount``.
    """
    _check_quantity(price, quantity)
    return _unit_amount(price) * quantity


def price_graduated(price: Price, quantity: int) -> Money:
    """Charge each unit at the rate of the tier that unit falls into.

    The ladder is consumed bottom upwards, so a quantity reaching the second tier is still
    charged the first tier's rate for the units sitting in the first tier. Because ``up_to``
    is inclusive, a unit landing exactly on a boundary belongs to the lower tier: with tiers
    ``up_to=10`` at $1 and ``up_to=None`` at $2, ten units cost $10 and eleven cost $12. A
    tier that receives at least one unit also contributes its ``flat_amount`` once.

    Returns:
        The summed charge across every tier the quantity reaches; zero for no units.

    Raises:
        ValidationError: If the quantity is negative or the price carries no tiers.
    """
    _check_quantity(price, quantity)
    tiers = _require_tiers(price)
    total = Money.zero(price.currency)
    remaining = quantity
    lower = 1
    for tier in tiers:
        if remaining <= 0:
            break
        if tier.up_to is None:
            units = remaining
        else:
            # up_to is inclusive, so the band covers `lower` through up_to; it can bill
            # neither more units than it holds nor more than the caller metered.
            units = min(quantity, max(0, tier.up_to - lower + 1))
            lower = tier.up_to + 1
        if units <= 0:
            continue
        total = total + tier.unit_amount * units + _tier_flat(tier, price.currency)
        remaining -= units
    return total


def price_volume(price: Price, quantity: int) -> Money:
    """Charge every unit at the rate of the single tier the whole quantity falls into.

    Unlike graduated pricing the ladder is not walked: one rate applies to the whole
    quantity, that of the lowest tier whose inclusive ``up_to`` the quantity does not
    exceed. A quantity larger than every bounded tier belongs to the unbounded final tier
    and is priced at that tier's rate. The chosen tier's ``flat_amount`` is added once.

    Returns:
        ``unit_amount * quantity`` at the chosen tier's rate plus that tier's flat charge;
        zero for no units.

    Raises:
        ValidationError: If the quantity is negative or the price carries no tiers.
    """
    _check_quantity(price, quantity)
    tiers = _require_tiers(price)
    if quantity == 0:
        return Money.zero(price.currency)
    # Bands ascend and up_to is inclusive, so the quantity belongs to the first band whose
    # bound it does not outgrow; an index past the last bound means every bounded band was
    # outgrown and the unbounded tier takes it.
    bounds = [tier.up_to for tier in tiers if tier.up_to is not None]
    chosen = tiers[min(bisect_right(bounds, quantity), len(tiers) - 1)]
    return chosen.unit_amount * quantity + _tier_flat(chosen, price.currency)


def price_package(price: Price, quantity: int) -> Money:
    """Charge ``unit_amount`` per package of ``package_size`` units, part packages included.

    The result is ``ceil(quantity / package_size) * unit_amount``, so a partial package
    bills as a whole one: at a package size of 100 units for $2, 250 units cost $6.

    Raises:
        ValidationError: If the quantity is negative or the price has no ``unit_amount``.
    """
    _check_quantity(price, quantity)
    size = price.package_size
    require(size >= 1, "package_size must be at least 1", price_id=price.id, size=size)
    # Integer ceiling division: -(-a // b) stays exact for every quantity, where float
    # division would need rounding, and a part package must always bill as a whole one.
    packages = -(-quantity // size)
    return _unit_amount(price) * packages


_HANDLERS: dict[PricingModel, Callable[[Price, int], Money]] = {
    PricingModel.FLAT: price_flat,
    PricingModel.PER_UNIT: price_per_unit,
    PricingModel.TIERED_GRADUATED: price_graduated,
    PricingModel.TIERED_VOLUME: price_volume,
    PricingModel.PACKAGE: price_package,
}


def compute_price(price: Price, quantity: int) -> Money:
    """Price ``quantity`` using whichever model the price declares.

    Raises:
        ValidationError: If the price declares a model this module cannot handle, or the
            selected model rejects the inputs.
    """
    handler = _HANDLERS.get(price.model)
    if handler is None:
        raise ValidationError(f"unsupported pricing model: {price.model!r}",
                              context={"price_id": price.id, "model": str(price.model)})
    amount = handler(price, quantity)
    logger.debug("priced %s unit(s) on %s (%s) at %s", quantity, price.id, price.model, amount)
    return amount


def explain_price(price: Price, quantity: int) -> list[str]:
    """Describe how ``quantity`` is priced, as lines fit for an invoice note or support tool.

    The lines are a header naming the model, price, and quantity; then one line per tier, or
    one describing the units or packages; then a total agreeing with :func:`compute_price`.

    Raises:
        ValidationError: If the price and quantity cannot be priced at all.
    """
    total = compute_price(price, quantity)
    lines = [f"{price.model} pricing of {quantity} unit(s) on price {price.id}"]
    if price.model in (PricingModel.TIERED_GRADUATED, PricingModel.TIERED_VOLUME):
        # Every band of the ladder is printed, including ones this quantity never reaches: the
        # breakdown is the rate card the charge was computed against, not a receipt, and
        # support needs to see the bands either side of where the customer landed.
        lower = 1
        for tier in price.tiers:
            bound = "and above" if tier.up_to is None else f"through {tier.up_to}"
            line = f"  units {lower} {bound} at {tier.unit_amount} each"
            if tier.flat_amount is not None:
                line = f"{line} plus {tier.flat_amount} flat"
            lines.append(line)
            if tier.up_to is not None:
                lower = tier.up_to + 1
    elif price.model is PricingModel.PACKAGE:
        packages = -(-quantity // price.package_size)
        lines.append(f"  {packages} package(s) of {price.package_size} unit(s) "
                     f"at {price.unit_amount} each")
    elif price.model is PricingModel.PER_UNIT:
        lines.append(f"  {quantity} unit(s) at {price.unit_amount} each")
    else:
        lines.append(f"  flat charge of {price.unit_amount} for the period")
    lines.append(f"total: {total}")
    return lines
