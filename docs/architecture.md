# Architecture

Kiln is a metering service. It is not a Stripe clone and it is not a tutorial app wrapped around one endpoint. The product decision is that Aperture charges for outcomes. The engineering consequence is an append-only ledger, a rating step that uses Stripe's tier rules, and a push to Stripe Billing Meters that can be retried without double billing.

## Pieces

| Piece | Module | Job |
| --- | --- | --- |
| HTTP API | `kiln/api.py` | Ingest, corrections, credits, preview, webhooks, desk |
| Ledger | `kiln/ledger.py` | Customers, subscriptions, events, corrections, credit grants |
| Rating | `kiln/rating.py` | Graduated, volume, per-unit, minimum, promo, commit burn display |
| Plans | `kiln/plans.py` | YAML config and the snapshot stored on a subscription |
| Outbox | `kiln/outbox.py` | Deliver pending rows, retry, stop after 8 attempts |
| Gateway | `kiln/gateway.py` | `stripe-python` or the offline mock |
| Billing view | `kiln/billing.py` | One customer's window, daily series, Stripe comparison |
| Reconciliation | `kiln/reconcile.py` | The same comparison for every customer, stored |
| Webhooks | `kiln/webhooks.py` | Signature check, invoice events, credit burn |
| Seed | `kiln/seed.py` | Synthetic current-month book |

## Why an outbox

The ledger commit and the Stripe call cannot share a transaction. Stripe is another system. The sequence is:

1. Validate the event. Reject the future, unknown customers, and a tier that does not match the subscription.
2. Insert the ledger row and, unless the event is outside Stripe's 35-day window, an outbox row. Commit.
3. The worker sends a meter event whose `identifier` is the idempotency key.
4. On success, or on Stripe's duplicate-identifier response, mark the outbox row sent and commit.
5. On a missing original event (the cancel arrived first), leave the adjustment pending and retry.
6. On a cancel older than 24 hours, mark `held_expired` and stop. Do not keep retrying a call Stripe will reject.

The mock commits the meter event in its own session before the worker marks the outbox sent. A crash in between is the case `tests/test_ledger.py` calls exactly-once. The second flush dedupes. The summary stays at one.

Stripe's identifier uniqueness is a rolling window of at least 24 hours. It is not a forever guarantee. Kiln's outbox is the durable record of what was sent. Do not requeue a `sent` row. If you must replay something older than 24 hours, reconcile first.

## Late and out-of-order events

Aggregation groups by `occurred_at`, never by insert order. Two events ingested backwards produce the same period total as two events ingested in order.

An event is `late` when `ingested_at - occurred_at` is greater than `KILN_LATE_AFTER_HOURS` (default 2). That flag does not change the price.

An event more than 5 minutes in the future is rejected. Stripe would reject it too.

An event older than 35 days is stored as `held_outside_window` and has no outbox row. The Kiln invoice still includes it. The Stripe column does not. Reconciliation does not call that drift; the held quantity is reported on its own.

Closing a period (`invoice.finalized` in the webhook, or `close_period`) does not delete usage. A later event whose `occurred_at` falls in that window is `post_close_adjustment`. It is still summed into that window and still pushed if Stripe will take the timestamp. Grace (`KILN_GRACE_HOURS`, default 72) is a review flag for previous-period usage. Kiln does not drop usage because it missed a grace window. Dropping it would underbill.

## Rating versus Stripe

Stripe meters sum quantities, then the price on the subscription rates the sum. Kiln does the same. Rating each event on its own and adding the dollars is wrong for volume tiers: three separate batches can each fall in a cheap tier while the total falls in a different one. The test `test_volume_price_uses_the_period_total_not_each_event` locks this with 40,000 + 40,000 calls.

The invoice preview has two money columns:

- **Kiln** rates ledger quantity, then applies the commit true-up and any promotional credit.
- **Stripe** rates the meter-event summary with the same price and stops there. The true-up is not a Stripe meter price. It is labeled as a Kiln line so a difference of "the minimum" is not mistaken for drift.

Quantity drift is a different number: ledger quantity that should have been pushed, minus the summary. Held events are not in the "should have been pushed" side.

## Credits

Two wallets, both append-only:

- **Commit grant.** Funded by the plan's `commit_credit_cents` at subscribe time. It does not reduce the invoice a second time. The customer pays `max(minimum, usage) - promo`. The grant is the burn-down bar: how much of the commit the usage has consumed. Unused commit expires when `invoice.finalized` arrives.
- **Promotional grant.** A goodwill credit. It reduces amount due, and not below zero. It burns on finalize.

Both burns use idempotency keys that include the customer and the period, so a second webhook does not burn twice.

## Idempotency

The idempotency key is unique on `usage_ledger`. The fingerprint is a canonical JSON hash of the semantic fields, not the raw bytes, so whitespace does not matter and a changed quantity does. Replay returns the same body with `Idempotency-Replayed: true`. The response is rebuilt from the row. It is not stored back onto the ledger, because the ledger cannot be updated.

## Desk

`GET /` is a single page. It reads `/v1/customers?cohort=story`, the billing payload, recent ledger rows, and the latest reconciliation report. Math stays on the server. The page renders it.

## What is deliberately absent

No login. No tax. No multi-currency. Model does not change the price. There is no daily rollup; the preview sums the customer's rows in process. That is fine for the synthetic book (about 3,500 events) and is the first item on the roadmap for a larger tenant.
