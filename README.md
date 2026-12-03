# ledgerline

`ledgerline` is a usage-metered subscription billing engine written as a plain Python
library. It ingests metered usage events, prices them against flat, per-unit, packaged and
tiered plans, prorates mid-cycle plan changes, applies credit grants and sales tax, assembles
invoices, and delivers signed webhooks through a small threaded job runner.

No web framework, no database, no network. The package is **stdlib only** and targets
**Python 3.11+**. Storage is the in-memory `Store`; money is always an integer count of minor
units (`Money`), never a float, with `decimal.Decimal` for rates and factors.

## Module map

| Module | What it holds |
|---|---|
| `errors.py` | Exception hierarchy; every error carries an optional `context` dict |
| `utils.py` | Injectable `Clock`/`FixedClock`, `stable_hash`, `deep_snapshot`, small iterable helpers |
| `money.py` | `Money`, `round_minor`, `quantize`, `sum_money`, `percent_of` |
| `timeutil.py` | Aware-UTC parsing, calendar math, billing periods, local day windows |
| `models.py` | Enums, dataclass entities, and `ALLOWED_TRANSITIONS` for subscriptions |
| `catalog.py` | `Catalog`: prices, plans, addons, addon dependency resolution, memoised lookups |
| `pricing.py` | Flat, per-unit, graduated, volume and package pricing; `explain_price` |
| `usage.py` | `UsageIngestor` and the windowed aggregation helpers |
| `proration.py` | Remaining-fraction proration and plan-change deltas |
| `credits.py` | `CreditLedger`: grant, query, spend and expire credit |
| `invoice.py` | `TaxEngine` and `InvoiceBuilder` (build, discount, tax, finalize) |
| `subscription.py` | `SubscriptionService`: create, transition, pause, cancel, change plan |
| `store.py` | `Store` with secondary indexes, filtering and `Page` pagination |
| `cache.py` | `TTLCache` and `LRUCache`; the catalog memoises its hot reads through them |
| `ratelimit.py` | `TokenBucket` and keyed `RateLimiter`, used to cap webhook enqueues |
| `retry.py` | `RetryPolicy`, exponential `compute_delay`, `retry_call`; drives webhook redelivery |
| `webhooks.py` | HMAC-SHA256 envelope signing, verification, `WebhookDispatcher` and its retry loop |
| `worker.py` | `JobQueue` and the threaded `WorkerPool` |

## Quickstart

```python
from decimal import Decimal
from ledgerline import Catalog, CreditLedger, InvoiceBuilder, Money, Store, TaxEngine

catalog, store = Catalog(), Store()
builder = InvoiceBuilder(catalog, CreditLedger(store),
                         TaxEngine({"US-CA": Decimal("0.0875")}))
print(Money.from_str("49.00"))  # 49.00 USD
```

A full cycle -- catalog, customer, subscription, usage ingest, aggregation, invoice, credit,
then a signed webhook drained through the worker pool -- is in `scripts/demo_run.py`, runnable
with `python3 scripts/demo_run.py`.

## Running the tests

```
python3 -m unittest discover -s tests -t .
```

The suite also runs under `pytest`, because every test is a `unittest.TestCase`.

## Known limitations

- Storage is in-memory only: nothing survives process exit and `Store` cannot be shared
  across processes. There is no snapshot or serialisation layer.
- One currency per invoice; FX conversion is out of scope and mixing currencies raises
  `CurrencyMismatchError`.
- Tax is a flat rate looked up by region string -- no nexus logic, line-level tax
  categories, compound or inclusive tax, and no VAT/GST reverse charge.
- Discounts are a single whole-invoice rate; coupons and per-line promotions are not modelled.
- The job runner is in-process threads with no persistence or dead-letter queue, so queued
  work is lost on restart.
- Invoices are never collected: there is no payment gateway, and nothing advances an invoice
  past `OPEN` unless the caller does it.
