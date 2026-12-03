"""Invoice assembly: line items, discount, tax, credit application and finalisation.

An invoice is produced in two steps. :meth:`InvoiceBuilder.build` prices the subscription's
plan, its resolved addons and every metered quantity into line items, then works out the
money fields that do not depend on the customer's credit balance::

    subtotal     = sum of the line amounts
    discount     = discount_rate x subtotal
    taxable_base = the taxable lines, less their own share of the discount
    tax          = the customer's tax rate x taxable_base

A discount therefore reduces the base tax is charged on rather than coming off after tax. It
is apportioned across the lines in proportion to their amounts, so a line that is not subject
to tax carries its own share of the discount away with it and the taxable base is reduced only
by the share belonging to the taxable lines.

:meth:`InvoiceBuilder.finalize` then draws on the credit grants and publishes the invoice with
``total = subtotal - discount + tax - credits_applied``, floored at zero: an invoice never
settles below nothing, so credit worth more than the invoice owes is drawn down only by what
is owed and the surplus stays on the grants for the next period.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from .catalog import Catalog
from .credits import CreditLedger
from .errors import NotFoundError, StateTransitionError
from .models import Customer, Invoice, InvoiceStatus, LineItem, Subscription
from .money import Money, percent_of, sum_money
from .pricing import compute_price
from .timeutil import ensure_aware
from .utils import Clock, require

logger = logging.getLogger(__name__)

ZERO_RATE = Decimal("0")


def _require_currency(price_currency: str, invoice_currency: str, price_id: str) -> None:
    """Reject a price denominated in a currency the invoice cannot carry."""
    require(price_currency == invoice_currency,
            "every price on an invoice must share the invoice currency",
            price_id=price_id, expected=invoice_currency, got=price_currency)


class TaxEngine:
    """Resolves the sales-tax rate that applies to a customer and charges it on a base."""

    def __init__(self, rules: dict[str, Decimal]) -> None:
        """Bind the engine to ``rules``, a map of region code to fractional rate.

        A region such as ``"US-CA"`` maps to a finite fractional rate such as
        ``Decimal("0.0875")``. Rates must lie in ``0..1``; an absent region is untaxed.
        """
        self._rules: dict[str, Decimal] = {}
        for region, rate in rules.items():
            normalized = Decimal(rate)
            require(normalized.is_finite() and ZERO_RATE <= normalized <= Decimal(1),
                    "tax rate must be finite and between 0 and 1",
                    region=region, rate=str(normalized))
            self._rules[region] = normalized

    def rate_for(self, customer: Customer) -> Decimal:
        """Return the fractional tax rate for ``customer``.

        A tax-exempt customer is zero-rated whatever the table says about their region, and
        a region the table does not list is zero-rated too.
        """
        if customer.tax_exempt:
            return ZERO_RATE
        return self._rules.get(customer.tax_region, ZERO_RATE)

    def tax_for(self, base: Money, customer: Customer) -> Money:
        """Return the tax due on ``base``, which is expected to be net of any discount.

        The result is rounded to a whole minor unit of ``base``'s currency and is zero for
        a zero-rated customer.
        """
        rate = self.rate_for(customer)
        if rate == ZERO_RATE:
            return Money.zero(base.currency)
        return percent_of(base, rate)


class InvoiceBuilder:
    """Turns a subscription plus one period of metered usage into a finalisable invoice."""

    def __init__(self, catalog: Catalog, credit_ledger: CreditLedger, tax_engine: TaxEngine,
                 clock: Clock | None = None,
                 untaxed_price_ids: Iterable[str] = ()) -> None:
        """Wire the builder to the catalog, credit ledger and tax table it prices against.

        ``untaxed_price_ids`` names the prices whose lines sales tax is not charged on; every
        other line this builder emits is taxable.
        """
        self._catalog = catalog
        self._credits = credit_ledger
        self._tax = tax_engine
        self._clock = clock or Clock()
        self._untaxed_price_ids = frozenset(untaxed_price_ids)

    def _is_taxable(self, price_id: str) -> bool:
        """Report whether a line priced by ``price_id`` is subject to sales tax."""
        return price_id not in self._untaxed_price_ids

    def build(self, subscription: Subscription, customer: Customer,
              usage_by_meter: dict[str, int], period: tuple[datetime, datetime],
              discount_rate: Decimal = ZERO_RATE) -> Invoice:
        """Assemble a DRAFT invoice for one billing period.

        Recurring plan and addon lines come first, then one line per metered quantity. The
        subtotal is the sum of every line amount, the taxable base is that subtotal less the
        discount, and tax is charged on the taxable base. Credit is untouched here;
        :meth:`finalize` draws on it.

        Args:
            subscription: Subscription being billed.
            customer: Owner of the subscription, supplying the tax region. Its id must match
                ``subscription.customer_id``.
            usage_by_meter: Total metered quantity per meter for the period.
            period: Half-open ``[start, end)`` bounds of the period being billed.
            discount_rate: Fraction of the subtotal to discount; ``0`` for no discount.

        Returns:
            A DRAFT invoice with every money field set except ``credits_applied`` and
            ``total``, which :meth:`finalize` fills in.

        Raises:
            ValidationError: If identities disagree, the period is not ordered, the discount
                rate is outside ``0..1``, or a price uses another currency.
        """
        start, end = ensure_aware(period[0]), ensure_aware(period[1])
        require(end > start, "an invoice period must end after it starts", sub_id=subscription.id)
        require(subscription.customer_id == customer.id,
                "subscription and invoice customer must match",
                subscription_id=subscription.id, subscription_customer=subscription.customer_id,
                customer_id=customer.id)
        plan = self._catalog.get_plan(subscription.plan_id)
        currency = self._catalog.get_price(plan.price_id).currency
        lines = self._base_lines(subscription, currency)
        lines.extend(self._usage_lines(usage_by_meter, currency))
        invoice = Invoice(
            id=f"inv_{uuid4().hex[:12]}",
            customer_id=customer.id,
            subscription_id=subscription.id,
            period_start=start,
            period_end=end,
            currency=currency,
            lines=lines,
            status=InvoiceStatus.DRAFT,
            created_at=self._clock.now(),
        )
        # Subtotal covers every line, taxable or not; the taxable base is narrowed below.
        invoice.subtotal = sum_money((line.amount for line in lines), currency)
        self._apply_discount(invoice, discount_rate)
        self._compute_tax(invoice, customer)
        logger.debug("built draft invoice %s with %d line(s)", invoice.id, len(lines))
        return invoice

    def _base_lines(self, subscription: Subscription, currency: str) -> list[LineItem]:
        """Price the subscription's plan and every addon it resolves to.

        The plan line comes first, then one line per addon in dependency-first order with
        the plan's bundled addons ahead of the subscription's own. Each recurring line
        bills a single unit for the period.
        """
        plan = self._catalog.get_plan(subscription.plan_id)
        plan_price = self._catalog.get_price(plan.price_id)
        _require_currency(plan_price.currency, currency, plan_price.id)
        plan_amount = compute_price(plan_price, 1)
        lines = [LineItem(description=f"{plan.name} ({plan.interval})", quantity=1,
                          unit_amount=plan_amount, amount=plan_amount, kind="plan",
                          taxable=self._is_taxable(plan_price.id))]
        requested = list(plan.addon_ids) + list(subscription.addon_ids)
        for addon_id in self._catalog.resolve_addons(requested):
            addon = self._catalog.get_addon(addon_id)
            price = self._catalog.get_price(addon.price_id)
            _require_currency(price.currency, currency, price.id)
            amount = compute_price(price, 1)
            lines.append(LineItem(description=addon.name, quantity=1, unit_amount=amount,
                                  amount=amount, kind="addon",
                                  taxable=self._is_taxable(price.id)))
        return lines

    def _usage_lines(self, usage_by_meter: dict[str, int], currency: str) -> list[LineItem]:
        """Price each meter's period total into a single line item.

        A meter is priced by the catalog price whose id is the meter name. A meter with no
        usage produces no line, and one the catalog does not price is skipped with a
        warning. Lines are emitted in meter-name order so two runs read identically. A
        tiered price has no single unit rate, so those lines carry a zero unit amount and
        rely on the extended ``amount``.
        """
        lines: list[LineItem] = []
        # Sorted by meter name so two runs over the same period print the same invoice.
        for meter, quantity in sorted(usage_by_meter.items()):
            if quantity <= 0:
                continue
            try:
                price = self._catalog.get_price(meter)
            except NotFoundError:
                logger.warning("no price registered for meter %r; its usage is not billed", meter)
                continue
            _require_currency(price.currency, currency, price.id)
            amount = compute_price(price, quantity)
            # A tiered price has no single unit rate to print, so the line carries a zero unit
            # amount and the extended `amount` is the figure that matters.
            unit = price.unit_amount if price.unit_amount is not None else Money.zero(currency)
            lines.append(LineItem(description=f"Usage - {meter}", quantity=quantity,
                                  unit_amount=unit, amount=amount, kind="usage",
                                  taxable=self._is_taxable(price.id)))
        return lines

    def _apply_discount(self, invoice: Invoice, discount_rate: Decimal) -> None:
        """Record the discount and the taxable base it leaves behind.

        The discount is ``discount_rate`` of the subtotal. A rate outside ``0..1`` is rejected.
        """
        rate = Decimal(discount_rate)
        require(ZERO_RATE <= rate <= Decimal(1), "discount rate must be between 0 and 1",
                invoice_id=invoice.id, rate=str(rate))
        invoice.discount = percent_of(invoice.subtotal, rate)
        exempt = sum_money((line.amount for line in invoice.lines if not line.taxable),
                           invoice.currency)
        # An untaxed line is still billed, so it leaves the discounted invoice carrying its own
        # share of the discount away with it; what is left is what tax is charged on.
        net = invoice.subtotal - invoice.discount
        invoice.taxable_base = net - exempt if exempt < net else Money.zero(invoice.currency)

    def _compute_tax(self, invoice: Invoice, customer: Customer) -> None:
        """Charge the customer's tax rate on the invoice's taxable base.

        Discounting an invoice lowers the tax owed on it in step, because the base has
        already had the discount taken out of it.
        """
        invoice.tax = self._tax.tax_for(invoice.taxable_base, customer)

    def finalize(self, invoice: Invoice, customer: Customer) -> Invoice:
        """Draw the customer's credit against the invoice and publish it as OPEN.

        The supplied customer's id must match ``invoice.customer_id``; credit can never be
        borrowed from another account. The payable total is
        ``subtotal - discount + tax - credits_applied`` floored at zero: only what the invoice
        actually owes is taken from the grants, and credit beyond that is left on them for the
        next period instead of pushing the invoice negative.

        Returns:
            The same invoice, now OPEN, with ``credits_applied`` and ``total`` set.

        Raises:
            StateTransitionError: If the invoice is not in DRAFT.
            ValidationError: If ``customer`` does not own the invoice.
        """
        if invoice.status is not InvoiceStatus.DRAFT:
            raise StateTransitionError(
                f"only a draft invoice can be finalized, not {invoice.status}",
                context={"invoice_id": invoice.id, "status": str(invoice.status)},
            )
        require(invoice.customer_id == customer.id,
                "invoice and credit customer must match",
                invoice_id=invoice.id, invoice_customer=invoice.customer_id,
                customer_id=customer.id)
        at = self._clock.now()
        payable = invoice.subtotal - invoice.discount + invoice.tax
        applied = Money.zero(invoice.currency)
        balance = self._credits.available(customer.id, at)
        # Both guards earn their place: a customer with no credit must not touch the ledger at
        # all, and an invoice that owes nothing must not consume a grant to settle zero.
        if balance.minor > 0 and payable.minor > 0:
            drawn, _ = self._credits.apply(customer.id, balance, at)
            # The invoice is only ever settled by what it owes; anything past that is surplus
            # and stays with the customer rather than pushing the total negative.
            applied = drawn if drawn < payable else payable
        invoice.credits_applied = applied
        invoice.total = payable - applied
        invoice.status = InvoiceStatus.OPEN
        logger.info("finalized invoice %s: total %s, credit %s", invoice.id, invoice.total, applied)
        return invoice
