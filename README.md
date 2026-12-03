# Kiln

[![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB)](pyproject.toml)
[![CI](https://github.com/subash-gtm-pm/kiln-ubp-metering/actions/workflows/ci.yml/badge.svg)](https://github.com/subash-gtm-pm/kiln-ubp-metering/actions/workflows/ci.yml)
[![Ruff](https://img.shields.io/badge/lint-ruff-D7FF64)](https://docs.astral.sh/ruff/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Kiln is the usage meter for **Aperture**, a fictional AI agent product. Aperture does not sell seats. It sells finished work: an API call, and an agent run that actually completed the job. Kiln records every one of those events, prices them, and pushes each billable quantity to Stripe Billing Meters exactly once.

Finance can see the invoice before Stripe closes it. Customers can see credits left and whether they have crossed 80% or 100% of their commit. A reconciliation job compares the ledger with Stripe's meter summaries and says when the two disagree.

The customers, prices, and events in the demo are **synthetic**. They are labeled in the database, in the API, and on the billing desk.

## The business problem

Seat prices hide the customer who runs a thousand agents and overcharge the customer who runs ten. They also make the bill impossible to explain: the invoice says "10 seats" while the value was "1,200 finished jobs."

Kiln's thesis is to charge for the outcome. Failed agent runs are still recorded, because success rate is part of the story, and on these plans they are priced at zero. A monthly commit is a floor, not a second copy of the usage charge. When usage is under the commit, the customer pays the commit. When usage is over it, they pay the usage. Prepaid commit credits burn down as value is delivered and expire at invoice time.

## Results at a glance

These numbers were measured in this environment on 27 November 2026. They are not targets.

| What | Result |
| --- | --- |
| Synthetic book, after `python -m kiln.bootstrap demo --reset` | Northwind Robotics $40.00 due (Starter, no alert). Helios Clinics $378.00 due (84% of a $450 commit, 80% alert). Lumen Freight $2,300.00 due (115% of a $2,000 commit, 100% alert). |
| Meter events pushed to the offline Stripe mock | 3,524 sent, 0 deduped, 0 remaining |
| Reconciliation | status `clean`, absolute quantity drift `0` |
| Ingest load test (`loadtest/latest.json`) | 2,000 accepted, 0 errors, concurrency 32, 8.0284 s, **249.12 requests/s**, p50 97.86 ms, **p95 250.52 ms**, p99 714.59 ms |
| Store under test | SQLite (WAL). Postgres is supported; it was not the measured store. |
| Tests | 27 passed, `pytest` wall time 6.53 s |

The load test measures `POST /v1/usage-events` into the ledger. The Stripe push is asynchronous and is not inside that latency. Stripe's own meter summaries are eventually consistent; the mock used here is synchronous, so a clean reconciliation means the ledger and the mock agree, not that a live Stripe account was called.

## Architecture

```mermaid
flowchart LR
  subgraph product [Aperture product]
    SDK[Usage client]
  end
  subgraph kiln [Kiln]
    API[FastAPI ingest]
    Ledger[(Append-only ledger)]
    Outbox[(Outbox)]
    Rater[Invoice preview]
    Desk[Billing desk]
  end
  subgraph stripe [Stripe Billing Meters]
    Mock[Offline mock or test mode]
  end
  SDK -->|idempotency key| API
  API --> Ledger
  API --> Outbox
  Outbox -->|meter event or cancel| Mock
  Ledger --> Rater
  Mock -->|event summaries| Rater
  Rater --> Desk
```

Ingest and the Stripe call are not the same transaction. The ledger row and the outbox row commit together. A worker then delivers the outbox row. If the process dies after Stripe accepts the event and before Kiln marks it sent, the retry uses the same identifier. Stripe dedupes that identifier for at least 24 hours, and the mock does the same. See [docs/architecture.md](docs/architecture.md).

```mermaid
sequenceDiagram
  participant P as Product
  participant K as Kiln API
  participant L as Ledger and outbox
  participant S as Stripe meters
  P->>K: POST /v1/usage-events
  K->>L: insert event and outbox row
  K-->>P: 201 and the event
  K->>S: meter event, same identifier
  S-->>K: accepted or duplicate
  K->>L: mark outbox sent
  Note over K,S: Later
  K->>S: list meter event summaries
  K->>K: compare with ledger quantity
```

## Quickstart

Requires Python 3.12.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
make demo
```

`make demo` deletes the local SQLite file, loads the synthetic book, flushes the outbox, reconciles, and serves the desk at [http://127.0.0.1:8741/](http://127.0.0.1:8741/).

Leave the server up with `make serve` if you already bootstrapped. Other targets:

| Command | What it does |
| --- | --- |
| `make test` | pytest |
| `make lint` | ruff check and format check |
| `make ci` | lint, then test |
| `make loadtest` | 2,000 ingest requests against a running server. Writes `loadtest/latest.json`. |
| `make stripe-setup` | In mock mode, writes meter and price ids locally. In live mode, creates Stripe **test** objects. Refuses `sk_live_` keys. |

Send one event:

```bash
curl -s -X POST http://127.0.0.1:8741/v1/usage-events \
  -H 'content-type: application/json' \
  -d '{
    "idempotency_key": "evt_demo_1",
    "external_customer_id": "cust_northwind",
    "event_name": "agent_execution",
    "occurred_at": "2026-11-20T15:00:00Z",
    "quantity": "1",
    "model": "apex-1",
    "tier": "starter",
    "outcome": "success"
  }'
```

The same body again returns `200` and `Idempotency-Replayed: true`. A different body with the same key returns `409`.

## Configuration

Copy `.env.example` to `.env`. Every variable is prefixed `KILN_`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `KILN_DATABASE_URL` | `sqlite:///./data/kiln.db` | SQLite file or `postgresql+psycopg://...` |
| `KILN_STRIPE_MODE` | `mock` | `mock` or `live` |
| `KILN_STRIPE_API_KEY` | empty | Required for live mode. Must start with `sk_test_`. |
| `KILN_STRIPE_WEBHOOK_SECRET` | `whsec_dev_change_me` | Verifies `Stripe-Signature`. |
| `KILN_LATE_AFTER_HOURS` | `2` | Flag an event late when ingestion is this far behind `occurred_at`. |
| `KILN_GRACE_HOURS` | `72` | Previous-period usage inside this window is marked within grace. It is still kept. |
| `KILN_STRIPE_PAST_DAYS` | `35` | Older events stay on the ledger and are not pushed. Stripe rejects them. |
| `KILN_STRIPE_FUTURE_SECONDS` | `300` | Events more than 5 minutes ahead are rejected. |
| `KILN_ADJUSTMENT_WINDOW_HOURS` | `24` | Stripe cancels a meter event only within 24 hours of receipt. |
| `KILN_OUTBOX_POLL_SECONDS` | `2` | Background flush interval. `0` disables it. |
| `KILN_OUTBOX_BATCH_LIMIT` | `200` | Rows claimed per flush. |
| `KILN_OUTBOX_MAX_ATTEMPTS` | `8` | Then the row is `failed` and reconciliation reports drift. |
| `KILN_PLANS_PATH` | `config/plans.yaml` | Pricing config for new subscriptions. |
| `KILN_LOG_LEVEL` | `info` | Python log level. |

`unit_amount_decimal` in the plan file is in cents, matching Stripe. `"0.2"` means $0.002. `"40"` means $0.40.

## Project tree

```
.
├── alembic/                  # migration 0001 creates the models and triggers
├── config/plans.yaml         # Starter, Growth, Scale
├── docs/                     # architecture, data dictionary, runbook, pricing, build guide
├── kiln/                     # application package
│   ├── api.py                # HTTP routes and the desk
│   ├── billing.py            # windows, preview, Stripe comparison
│   ├── gateway.py            # stripe-python live client and the offline mock
│   ├── ledger.py             # ingest, corrections, credits
│   ├── rating.py             # graduated, volume, per-unit, commit, promo
│   ├── seed.py               # synthetic generator
│   └── dashboard/            # billing desk
├── loadtest/latest.json      # last measured ingest run
├── scripts/load_test.py
├── scripts/setup_stripe.py
├── tests/
├── Dockerfile
├── docker-compose.yml
├── Makefile
└── pyproject.toml
```

## Tests

```bash
make ci
```

Coverage of behavior, not a percentage:

- Graduated and volume tier math, flat fees, half-up rounding, the three plan stories
- Idempotency replay and conflict
- Out-of-order ingest, late flag, 35-day hold, post-close adjustments
- Volume price rated on the period total, not on each event
- Exactly-once retry after a crash between Stripe accept and the outbox update
- Cancellation inside 24 hours, and a credit-note status after 24 hours
- Reconciliation drift when a meter event is dropped
- Webhook signatures, replay, and commit burn on `invoice.finalized`
- Append-only triggers on the usage and credit ledgers
- Promotional credit against a minimum true-up
- The full synthetic book reconciles clean

## Mock and live Stripe

| | Mock (default) | Live test mode |
| --- | --- | --- |
| Key | none | `sk_test_...` only. `sk_live_` will not start. |
| Meter events | rows in `mock_meter_events` | `stripe.billing.MeterEvent` |
| Dedupe | unique identifier | Stripe identifier uniqueness, at least 24 hours, plus the `Idempotency-Key` header |
| Cancel | same 24-hour window | `MeterEventAdjustment` type `cancel` |
| Summaries | sum of uncancelled events | `GET /v1/billing/meters/:id/event_summaries` |
| Invoice preview | rated locally from those summaries | also `Invoice.create_preview` when a subscription id exists |
| Webhooks | signed locally with the same scheme Stripe uses | Stripe signs them; Kiln calls `stripe.Webhook.construct_event` |

`scripts/setup_stripe.py` creates meters, products, and metered prices from `config/plans.yaml`. It does not attach those prices to a subscription for you. After you create a test subscription in Stripe, store its id on the Kiln subscription if you want the live invoice preview column filled in.

Kiln does not call the deprecated usage-record APIs.

## Deploy

Local SQLite is the demo. For a server:

1. Set `KILN_DATABASE_URL=postgresql+psycopg://kiln:kiln@postgres:5432/kiln` and `pip install -e ".[postgres]"`.
2. Run `alembic upgrade head` (or boot the app; startup calls the same schema create).
3. Run `python -m kiln.bootstrap demo` once to load synthetic data, or skip it and create real customers with `POST /v1/customers`.
4. Serve `uvicorn kiln.api:app --host 0.0.0.0 --port 8741`.
5. Point Stripe's webhook endpoint at `POST /webhooks/stripe` and set `KILN_STRIPE_WEBHOOK_SECRET` to that endpoint's `whsec_` secret.
6. Run `python scripts/setup_stripe.py` with `KILN_STRIPE_MODE=live` and a test key before you send live-mode meter events.

Docker, still on the mock, with a volume for the SQLite file:

```bash
docker compose up --build
```

Postgres is the `postgres` profile. It does not replace the app database until you set `KILN_DATABASE_URL`.

```bash
docker compose --profile postgres up -d postgres
```

The desk has no authentication. Do not put it on the public internet. See [SECURITY.md](SECURITY.md) and [docs/runbook.md](docs/runbook.md).

## Troubleshooting and FAQ

**The desk says the ledger is empty.** `make demo` was not run, or `KILN_DATABASE_URL` points somewhere else. The server and the bootstrap must share the URL.

**Reconciliation says `incomplete` or `pending_push`.** The outbox still has rows. `POST /v1/outbox/flush` or wait for the poller.

**Reconciliation says `drift`.** A meter event was accepted locally and is missing from the summary, or the summary has quantity the ledger did not send. The report lists the delta per meter. A `failed` outbox row is the usual cause.

**Reconciliation says `action_required`.** A correction arrived more than 24 hours after Stripe received the original event. Stripe will not cancel it. The ledger is already netted. Issue a credit note for the difference.

**An event older than 35 days never shows up in Stripe.** That is Stripe's meter window. Kiln keeps the event as `held_outside_window` and still includes it in the Kiln invoice. It will not match the Stripe column. That gap is labeled, not silent.

**Why did a one-call overage round to $0.00?** Sub-cent prices round half-up on the line. One API call at 0.2 cents rounds to 0 cents. Five calls at 0.2 cents are 1 cent. This matches per-line currency rounding. Put real volume on the meter before you read the dollars.

**Can I delete a bad event?** No. The usage ledger and the credit ledger reject updates and deletes. Post a correction. Cancel is full-event. Replace cancels and writes a new quantity.

**Are the demo companies real?** No. Northwind Robotics, Helios Clinics, and Lumen Freight are synthetic. The load-test customer is a separate `harness` cohort and is hidden from the desk's default list.

More in [docs/runbook.md](docs/runbook.md).

## Roadmap

- Daily rollup table so a customer with millions of events does not sum the raw ledger in the request.
- Stripe Billing Credit Grants as the wallet, once the commit should be visible inside Stripe's invoice rather than only on the Kiln preview.
- Meter dimensions as a Stripe price axis if a model should change the rate. Today model is stored and shown, and outcome chooses the meter.
- API keys on ingest. The desk is a local tool until then.
- A Postgres-measured load test next to the SQLite number. SQLite serializes writers; the p99 above includes that wait.

## Documentation

- [docs/architecture.md](docs/architecture.md)
- [docs/data-dictionary.md](docs/data-dictionary.md)
- [docs/pricing-models.md](docs/pricing-models.md)
- [docs/runbook.md](docs/runbook.md)
- [docs/BUILD_GUIDE.md](docs/BUILD_GUIDE.md) — how this was built, in order
- [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), [CHANGELOG.md](CHANGELOG.md)
