# Build guide

This is the order Kiln was built, written so you can follow it on an empty directory. Each step says what was decided and the command that shows the step is real. You do not have to rebuild it. The repository already contains the result. The commands below are the ones that reproduce the checks.

You need Python 3.12. The walkthrough uses a virtual environment in `.venv`.

## 1. Name the product before the framework

Aperture is the fictional AI product. It sells finished agent runs, not seats. Kiln is the meter in front of the invoice. That sentence picks the boundaries:

- An event is either an API call or an agent execution with `success` or `failure`.
- Failure is stored and, on these plans, priced at zero. Hiding failures would make the success rate a lie.
- Stripe is where the money is collected. Kiln is where the quantity is trusted.

FastAPI was the HTTP layer because the ingest path is a JSON API and the same process can serve the desk. SQLite is the default database so `make demo` needs no other service. Postgres is the same SQLAlchemy models behind `KILN_DATABASE_URL`. The Stripe integration uses the current Billing Meters API (`MeterEvent`, not the deprecated usage records).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## 2. Write the price book before the database

`config/plans.yaml` is the contract a GTM engineer would edit. Prices use Stripe's `unit_amount_decimal`, which is in cents. That is the detail that makes $0.002 representable: it is the string `"0.2"`, not a float.

Three plans were chosen because they exercise different rules, not because three is a nice number:

- Starter is a graduated free allowance, then a simple overage.
- Growth is volume pricing (the whole total takes one tier) plus a monthly minimum.
- Scale is a $2,000 commit that burns down, then graduated overage.

The rating function in `kiln/rating.py` is pure. It does not touch the database. The tests in `tests/test_rating.py` were written against Stripe's published rules:

- Graduated: each band is priced on its own units, and a flat fee applies only if the band is entered.
- Volume: one tier, the one that contains the total, prices every unit.
- A zero quantity does not charge a flat fee.
- Half-up rounding happens per line, because a graduated price becomes one invoice line per tier.

```bash
pytest tests/test_rating.py -q
```

The synthetic story amounts are in `kiln/story.py` and locked by `test_portfolio_story_prices`. If you change a price, that test fails until you change the story on purpose. Northwind is $40.00, Helios is $378.00, Lumen is $2,300.00.

## 3. Make the ledger unable to forget

Usage and credits are inserts. A correction is a new row with a negative quantity, not an edit. `kiln/db.py` installs triggers:

- SQLite: `BEFORE UPDATE` and `BEFORE DELETE` call `RAISE(ABORT, ...)`.
- Postgres: a trigger function raises.

The first implementation stored the HTTP response back onto the ledger row after insert. The trigger rejected that update, and every ingest returned 500. The response is now rebuilt from the columns. That is the right shape anyway: an append-only table should not grow a mutable cache.

Quantities are strings, via a SQLAlchemy `TypeDecorator`. SQLite's `SUM()` on a numeric column returns a float. The aggregator adds `Decimal` values in Python instead.

```bash
pytest tests/test_ledger.py::test_append_only_ledger -q
```

Alembic revision `0001_initial` calls the same `create_all` and the same triggers. There is one schema source, the models, on purpose. A hand-written SQL copy would drift.

## 4. Idempotency, then the outbox

`POST /v1/usage-events` hashes the semantic body (key, customer, event, time, quantity, model, tier, outcome). The same key and the same hash return the original row and `Idempotency-Replayed: true`. The same key and a different hash return 409. The unique constraint is the backstop when two requests race; the loser catches `IntegrityError` and re-reads.

The Stripe call is not inside that transaction. The outbox row is. The worker in `kiln/outbox.py` sends, then marks `sent` in a later commit. The mock gateway commits its meter event in a different session, which is what makes the crash test honest: deliver once by hand, leave the outbox pending, flush, and assert there is still one mock row. Stripe dedupes on `identifier` for at least 24 hours. The live client also sends that value as the HTTP `Idempotency-Key`.

```bash
pytest tests/test_ledger.py::test_idempotency_replay_and_conflict \
  tests/test_ledger.py::test_exactly_once_when_stripe_accepted_and_the_outbox_did_not -q
```

## 5. Teach the clock

`occurred_at` is when the product did the work. `ingested_at` is when Kiln heard about it. Windows use the first one. That single rule is the whole out-of-order design: insert the later event first, and the sum still matches.

The other clock rules copy Stripe's meter constraints, so the mock and the live API fail in the same places:

- More than 5 minutes in the future: 422.
- Older than 35 days: keep the row, do not push, disposition `held_outside_window`.
- Cancel only within 24 hours of receipt. After that the outbox row becomes `held_expired` and reconciliation says `action_required`. The ledger is already corrected. Stripe still has the original event, so a human issues a credit note.

Closing a period does not drop late usage. It marks `post_close_adjustment`. Grace is a flag, not a delete. Deleting late usage would underbill the customer who had a flaky network.

```bash
pytest tests/test_ledger.py::test_out_of_order_and_late_events_aggregate_on_occurred_at \
  tests/test_ledger.py::test_held_outside_stripe_window_is_not_pushed \
  tests/test_ledger.py::test_adjustment_past_24_hours_needs_a_credit_note \
  tests/test_ledger.py::test_post_close_adjustment_is_flagged -q
```

## 6. Rate the period, not the event

Volume pricing is not linear in a way you can sum per event. Two Growth batches of 40,000 calls are each inside the first tier if you price them alone. Together they are 80,000 calls and the second tier applies to all of them. `kiln/billing.py` sums quantity per meter for the subscription window, then calls `build_invoice` once.

The Stripe column does the same with the meter summary instead of the ledger. Equal quantities mean equal usage dollars. The commit true-up is added only on the Kiln side. Encoding the minimum as an extra licensed fee on top of full usage would charge the minimum plus the usage, which is a different product.

Promotional credits reduce amount due. Commit credits do not, because the commit is the floor the customer already owes. They drive the burn-down bar. `invoice.finalized` writes the burn and expires whatever remains. The webhook verifies `Stripe-Signature` with `stripe.Webhook.construct_event` before any of that runs. The mock simulator signs a payload with `WebhookSignature.generate_signature_header` and sends it through that same function.

```bash
pytest tests/test_ledger.py::test_volume_price_uses_the_period_total_not_each_event \
  tests/test_ledger.py::test_promo_credit_reduces_amount_due \
  tests/test_ledger.py::test_webhook_signature_and_credit_burn \
  tests/test_ledger.py::test_reconciliation_detects_a_dropped_meter_event -q
```

## 7. Seed a book you can recognize

`kiln/seed.py` spreads each story total across the hours of the current month so the events stay inside Stripe's 35-day window whenever you run it. The spread is deterministic (`random.Random(20261127)`) and the sum of the parts is the story total. One extra Helios outcome is inserted and then cancelled, so the net stays 1,200 and the desk has a correction to show. Insert order is shuffled. Aggregation does not care.

Every seeded row has `origin=synthetic` and `synthetic=true`. The customers are in cohort `story`. The load test uses cohort `harness` so it cannot change Northwind's bill.

```bash
python -m kiln.bootstrap demo --reset
```

You should see $40.00, $378.00, and $2,300.00, then `reconciliation clean` and drift `0`. The command exits non-zero if the drift is not zero.

## 8. Put a desk on top

The desk is server-rendered HTML plus one JavaScript file. It does not reimplement tier math. It fetches `/v1/customers/{id}/billing` and draws the invoice, the burn-down, the daily quantities, and the ledger. Math on the client would drift from `rating.py` the first time someone "fixed" a rounding bug in only one place.

The visual is a dark desk and a paper invoice. The Synthetic stamp is rotated so it cannot be missed in a screenshot. Alerts use words, not only color.

Open `http://127.0.0.1:8741/` after `make serve`.

## 9. Measure, and write down only the measurement

`scripts/load_test.py` creates a harness customer and posts 2,000 API-call events at concurrency 32. It records throughput and the p50, p95, and p99 of the ingest request. It does not include the outbox flush. The README quotes the file it writes, `loadtest/latest.json`.

```bash
# in another shell, with the server already up
python scripts/load_test.py
```

The SQLite p99 is allowed to be ugly. Writers queue. That number is why the roadmap says to measure Postgres separately rather than pretend the SQLite figure is a cluster SLO.

## 10. CI, image, and the live key guard

`.github/workflows/ci.yml` installs the package, runs ruff, and runs pytest on SQLite. No Stripe key is present there.

`Dockerfile` and `docker-compose.yml` boot the mock, run the bootstrap, and serve on 8741. The Postgres service is behind a profile so the default compose file stays offline.

`scripts/setup_stripe.py` is the only path that creates Stripe objects. `Settings.validate_runtime` refuses live mode unless the key starts with `sk_test_`. A live secret key should fail closed at startup, not after the first meter event.

```bash
make ci
```

## Decisions worth keeping

| Decision | Why |
| --- | --- |
| Snapshot the plan onto the subscription | Editing YAML must not reprice a month that already happened |
| Outcome picks the meter, model does not | Stripe prices a meter. A dimension that does not change price stays in the ledger |
| Negative rows instead of deletes | The audit trail is the correction |
| Mock enforces the 24-hour cancel window | A demo that always succeeds would teach the wrong operations story |
| Rebuild the HTTP body from columns | The append-only trigger made the cache impossible, which was the better design |
| Alert on usage divided by commit, not on the forecast | "80% of commit" means they have used it, not that a run-rate says they might |
