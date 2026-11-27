# Runbook

Kiln's demo has one process and a SQLite file. These are the failures that show up once events are moving.

## Healthy

`GET /health` returns `stripe_mode` and the version. After a fresh `make demo` the bootstrap printout says `reconciliation clean` and `absolute quantity drift 0`. The desk at `/` shows three synthetic customers and a stamp.

## Outbox stuck

Symptom: billing says `pending_push`, or `POST /v1/reconciliation` returns `incomplete`.

Look at `outbox` where `status` in (`pending`, `sending`, `failed`).

- `pending` with `last_error` containing "no meter event": a cancel was attempted before the original event was delivered. Flush again. The worker orders by id, and a later flush picks up the cancel after the event lands.
- `failed` after 8 attempts: read `last_error`. Fix the cause (bad customer id, Stripe 401, meter not created). There is no automatic revive from `failed`. Insert is not how you retry; a human decides whether the usage is already on the ledger and whether Stripe already has it. Requeue only by updating the outbox row back to `pending` if you are sure the identifier was not accepted. If it was accepted, set the row to `sent` instead. The ledger row stays either way.
- Poller disabled: `KILN_OUTBOX_POLL_SECONDS=0`. Call `POST /v1/outbox/flush` or run the bootstrap flush.

The background poller logs `outbox poll failed` and keeps going. One bad row does not stop the batch; it is counted as retried, held, or failed.

## Drift

`reconciliation.status` of `drift` means some meter's ledger quantity (events we intended to push) differs from the summary.

1. Read `quantity_delta` for that customer.
2. Compare `outbox.status` counts with `failed_outbox` on the billing payload.
3. If a mock event was deleted or a live summary has not caught up, wait and run again. Live Stripe summaries are eventually consistent. The mock is not, so mock drift is real.
4. Do not "fix" drift by editing `usage_ledger`. The trigger will abort the update. Post a correction or push the missing outbox row.

`explained_held` means quantity that Stripe would accept matches, and the dollar gap is usage older than 35 days that Kiln still bills. `action_required` means a cancel lost the 24-hour window. The ledger is already netted. Stripe still has the original. Issue a credit note for that amount. Kiln will not keep calling the adjustment API.

## Webhooks

`POST /webhooks/stripe` returns 400 when `Stripe-Signature` is missing, stale, or signed with the wrong secret. Stripe will retry. Fix the secret rather than disabling verification.

Handled types:

| Type | Effect |
| --- | --- |
| invoice.finalized | Burn commit and promo for that period, expire unused commit, close the period, store the event |
| invoice.paid | Store the event |
| invoice.payment_failed | Store the event |
| anything else | Stored if it is an invoice-shaped event, ignored as a billing mutation |

The same `event.id` is a no-op the second time. A new event id for a period that was already finalized does not burn twice; the credit keys are per period.

`POST /v1/admin/simulate-invoice?external_id=cust_lumen` exists only in mock mode. It builds an `invoice.finalized` payload, signs it, and runs it through `stripe.Webhook.construct_event`. Use it to show the burn. It closes the period.

## Late usage

Late is a flag. The dollars use `occurred_at`. If finance asks why yesterday's file changed today's invoice, look for `late=1` or `disposition=post_close_adjustment`.

Previous-period usage inside `KILN_GRACE_HOURS` is `within_grace=1`. Outside it, the flag is false and the row is still billed. If the period was closed, the disposition says so.

## SQLite

`database is locked`: another writer is mid-transaction. The connection sets `busy_timeout` to 8 seconds. The ingest load test's p99 includes that wait. For more writers, point `KILN_DATABASE_URL` at Postgres and install the `postgres` extra. Run `alembic upgrade head` against that URL.

WAL files sit next to the database (`kiln.db-wal`, `kiln.db-shm`). `make demo` deletes them. Do not delete them while the server is running.

## Stripe test mode

Startup refuses a key that does not start with `sk_test_` when `KILN_STRIPE_MODE=live`. That includes empty keys and `sk_live_` keys.

`python scripts/setup_stripe.py` lists meters by `event_name` and reuses one that already exists, so a second run does not create a second meter. Prices are reused only if this database already stored the id. A fresh database can create a second price on an existing product. Read the printed ids before attaching them to a subscription.

Meter event timestamps have to fall in the last 35 days. The seed uses the current calendar month for that reason. Do not seed January while the clock says November and expect Stripe, in live mode, to accept it. The mock will also hold those rows if they are older than 35 days.

## Desk checks

- 80% banner is gold. 100% banner is the stronger warning. A customer over 100% does not also show the 80% banner.
- The Synthetic stamp is the cohort from the generator. A `live` cohort customer does not get the stamp.
- "Month-end run rate" is `usage / fraction of period elapsed`. It is an estimate. It is not the amount due.

## Restore

There is no point-in-time tool. Copy the SQLite file, or dump Postgres. Because the ledger is append-only, a backup plus the outbox is enough to know what was pushed: `sent` rows were acknowledged, `pending` rows were not.
