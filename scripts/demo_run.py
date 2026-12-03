"""End-to-end ledgerline walkthrough, run from the repo root as ``python3 scripts/demo_run.py``.

Builds a catalog, enrols a customer, ingests and aggregates usage, bills and credits it, then
signs an ``invoice.finalized`` webhook and drains it through the worker pool.
"""

from __future__ import annotations

import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledgerline.catalog import Catalog
from ledgerline.credits import CreditLedger
from ledgerline.invoice import InvoiceBuilder, TaxEngine
from ledgerline.models import Addon, Customer, Job, Plan, Price, PricingModel, Tier, UsageEvent
from ledgerline.money import Money
from ledgerline.ratelimit import RateLimiter
from ledgerline.store import Store
from ledgerline.subscription import SubscriptionService
from ledgerline.timeutil import UTC, parse_ts
from ledgerline.usage import USAGE_KIND, UsageIngestor, aggregate_by_meter
from ledgerline.utils import FixedClock
from ledgerline.webhooks import WEBHOOK_JOB_KIND, WebhookDispatcher, verify_signature
from ledgerline.worker import JobQueue, WorkerPool

CLOCK = FixedClock(datetime(2026, 5, 20, 20, 0, tzinfo=UTC))
USAGE = [("2026-05-18T09:15:00Z", 1200), ("2026-05-19T02:40:00Z", 800),
         ("2026-05-19T14:05:00Z", 950), ("2026-05-20T06:20:00Z", 700),
         ("2026-05-20T17:45:00Z", 550)]


def build_catalog() -> Catalog:
    """Register the plan price, the graduated usage price, and one addon."""
    catalog = Catalog()
    catalog.add_price(Price(id="plan_pro", model=PricingModel.FLAT, currency="USD",
                            unit_amount=Money.from_str("49.00")))
    catalog.add_price(Price(id="addon_support", model=PricingModel.FLAT, currency="USD",
                            unit_amount=Money.from_str("12.00")))
    catalog.add_price(Price(id="api_calls", model=PricingModel.TIERED_GRADUATED, currency="USD",
                            tiers=(Tier(up_to=100_000, unit_amount=Money(2)),
                                   Tier(up_to=None, unit_amount=Money(1)))))
    catalog.add_addon(Addon(id="priority_support", name="Priority Support",
                            price_id="addon_support"))
    catalog.add_plan(Plan(id="pro", name="Pro", price_id="plan_pro", interval="monthly",
                          addon_ids=("priority_support",)))
    return catalog


def main() -> int:
    """Drive one billing cycle from empty stores to a finalized invoice."""
    catalog, store = build_catalog(), Store()
    print(f"catalog problems: {catalog.validate() or 'none'}")
    customer = store.save("customer", Customer(id="cus_demo", name="Northwind Ltd",
                                               email="ap@northwind.example", tax_region="US-CA"))
    sub = SubscriptionService(store, catalog, clock=CLOCK).create(
        customer.id, "pro", parse_ts("2026-05-01T00:00:00Z"))
    period = (sub.period_start, sub.period_end)
    print(f"subscription {sub.id} [{sub.status}] addons={sub.addon_ids} "
          f"period {period[0].date()} -> {period[1].date()}")

    events = [UsageEvent(id=f"evt_{i}", subscription_id=sub.id, meter="api_calls", quantity=qty,
                         ts=parse_ts(ts), idempotency_key=f"demo-{i}")
              for i, (ts, qty) in enumerate(USAGE)]
    result = UsageIngestor(store, clock=CLOCK).ingest(events + [events[0]])
    print(f"ingest: accepted={result.accepted} duplicates={result.duplicates} "
          f"rejected={result.rejected}")
    totals = aggregate_by_meter(store.list_by(USAGE_KIND, subscription_id=sub.id), *period)
    print(f"usage totals: {totals}")

    credits = CreditLedger(store, clock=CLOCK)
    grant = credits.grant(customer.id, Money.from_str("25.00"),
                          expires_at=parse_ts("2026-12-31T00:00:00Z"))
    print(f"granted {grant.amount} as {grant.id}")

    builder = InvoiceBuilder(catalog, credits, TaxEngine({"US-CA": Decimal("0.0875")}), CLOCK)
    invoice = builder.finalize(builder.build(sub, customer, totals, period), customer)
    store.save("invoice", invoice)

    print(f"\ninvoice {invoice.id} [{invoice.status}] in {invoice.currency}")
    for line in invoice.lines:
        print(f"  {line.kind:<6} {line.description:<26} x{line.quantity:<6} "
              f"{str(line.amount):>11}")
    for label, amount in (("subtotal", invoice.subtotal), ("tax", invoice.tax),
                          ("credits", -invoice.credits_applied), ("total", invoice.total)):
        print(f"  {label:>50} {str(amount):>11}")
    print(f"credit remaining: {credits.available(customer.id, CLOCK.now())}")

    print(f"\nwebhook: {notify(invoice.id, str(invoice.total))}")
    return 0


def notify(invoice_id: str, total: str) -> str:
    """Sign one ``invoice.finalized`` event and drain it through the worker pool."""
    secret, delivered = "whsec_demo", []

    def transport(event_type: str, body: bytes, headers: dict) -> int:
        """Stand in for the receiving endpoint: verify the signature, then accept."""
        signature = headers["X-Ledgerline-Signature"]
        if not verify_signature(secret, body, signature, now=int(CLOCK.now().timestamp())):
            return 400
        delivered.append(event_type)
        return 202

    queue = JobQueue()
    dispatcher = WebhookDispatcher(secret, queue, clock=CLOCK,
                                   limiter=RateLimiter(rate_per_second=50, capacity=10,
                                                       clock=CLOCK))
    job = dispatcher.enqueue("invoice.finalized", {"invoice_id": invoice_id, "total": total})
    handlers = {WEBHOOK_JOB_KIND: lambda queued: dispatcher.deliver_with_retry(queued, transport)}
    stats = WorkerPool(queue, handlers, max_workers=2).run_until_empty(timeout=2.0)
    return (f"job {job.id} {job.status} after {job.attempts} attempt(s); "
            f"delivered={delivered}; pool={stats}")


if __name__ == "__main__":
    raise SystemExit(main())
