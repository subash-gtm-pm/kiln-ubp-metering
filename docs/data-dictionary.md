# Data dictionary

SQLite and Postgres share these tables. Quantities are stored as decimal strings so a sum cannot silently become a float. Timestamps are naive UTC. Money that a customer pays is an integer number of cents.

`usage_ledger` and `credit_ledger` have triggers that abort `UPDATE` and `DELETE`. Everything else may be updated: outbox status, the customer snapshot, mock meter events, invoice records.

## customers

| Column | Type | Meaning |
| --- | --- | --- |
| id | integer pk | Internal id |
| external_id | text unique | Id the product sends, such as `cust_northwind` |
| name, email | text | Display and a contact |
| segment, city | text | Desk copy. Not used in rating |
| cohort | text | `story`, `harness`, or `live`. The desk lists `story` by default |
| plan_id | text | Plan id, must match `dimensions.tier` on events |
| stripe_customer_id | text unique | `cus_mock_...` or a real `cus_` |
| synthetic | bool | True for seeded and load-test customers |
| alert_code | text | Cache: `commit_80`, `commit_100`, or empty. Recomputed when billing is read |
| usage_cents, amount_due_cents | int | Same cache |
| created_at | datetime | |

## subscriptions

| Column | Type | Meaning |
| --- | --- | --- |
| customer_id | fk unique | One active subscription in this version |
| plan_id | text | Copied from the plan at subscribe time |
| plan_snapshot | json | Full price book. Editing YAML does not reprice this row |
| stripe_subscription_id | text | `sub_mock_...` or a real id. Live invoice preview needs it |
| status | text | `active` is the only state ingest accepts |
| period_start, period_end | datetime | Half-open window `[start, end)`. The demo uses the current calendar month |

## usage_ledger

Append-only.

| Column | Type | Meaning |
| --- | --- | --- |
| idempotency_key | text unique | Caller's key, or the correction key |
| request_hash | text | SHA-256 of the canonical payload |
| customer_id, subscription_id | fk | |
| event_name | text | `api_call` or `agent_execution` |
| meter_name | text | `api_call`, `agent_outcome`, or `agent_failure` |
| occurred_at | datetime | When the usage happened. Windows use this |
| ingested_at | datetime | When Kiln accepted it |
| quantity | decimal string | Positive on an original event. Negative on a cancel row |
| dimensions | json | `model`, `tier`, `outcome`. Corrections also stash the original key |
| origin | text | `live`, `synthetic`, `correction`, `replacement` |
| synthetic | bool | |
| late | bool | Ingestion lagged `occurred_at` by more than the configured hours |
| within_grace | bool | False when previous-period usage arrived after the grace window |
| disposition | text | `billable`, `post_close_adjustment`, or `held_outside_window` |
| corrects_ledger_id | int null | Set on a correction row |
| correction_mode | text | `cancel` or `replace` |
| notes | text | Reason, or `synthetic` |
| response_json | text | Unused. Replay is rebuilt from the columns so the row is never updated |

Meter choice:

| event_name | outcome | meter |
| --- | --- | --- |
| api_call | must be null | api_call |
| agent_execution | success | agent_outcome |
| agent_execution | failure | agent_failure |

## outbox

| Column | Type | Meaning |
| --- | --- | --- |
| ledger_id | fk | The row that caused the push |
| kind | text | `meter_event` or `adjustment` |
| identifier | text | Meter-event id to create, or the original id to cancel |
| event_name | text | Stripe meter event name, which is the meter name |
| stripe_customer_id | text | Payload field Stripe maps to the customer |
| value | decimal null | Present for meter events. Null for cancellations |
| event_timestamp | int | Unix seconds. Must be minute-safe; month boundaries are |
| status | text | `pending`, `sending`, `sent`, `failed`, `held_expired` |
| attempts | int | Incremented on retryable failure |
| deduped | bool | True when Stripe or the mock already had this identifier |
| last_error | text | Last failure, truncated |
| created_at, sent_at | datetime | |

## credit_ledger

Append-only. Balance is the sum of `amount_cents`. Grants are positive. Burns and expiries are negative.

| kind | Meaning |
| --- | --- |
| commit_grant | Plan commit, written at subscribe |
| commit_burn | Consumed by usage at `invoice.finalized` |
| commit_expiry | Unused commit expired at finalize |
| promo_grant | Goodwill |
| promo_burn | Promo applied at finalize |

`idempotency_key` is unique. Period burns use `commit_burn.{external_id}.{period_start}`.

## invoices

One row per Stripe event id. Not a second ledger of usage. `amount_due_cents` is whatever the webhook carried. A replay of the same event id returns duplicate and writes nothing.

## period_closures

`(customer_id, period_start)` unique. Presence means events in that window are `post_close_adjustment` if they arrive later.

## reconciliation_runs

One JSON report per run: status, per-customer match, quantity deltas, and the absolute drift. Status is `clean`, `explained`, `incomplete`, `action_required`, or `drift`.

## alert_firings

`(customer_id, period_start, code)` unique. Written the first time a billing read sees `commit_80` or `commit_100`. The desk also computes the alert live, so a firing is an audit row, not the source of the banner.

## stripe_resources

Ids created by `scripts/setup_stripe.py`. Keys look like `meter:api_call` and `price:scale:agent_outcome`.

## mock_meter_events

Present only as the stand-in for Stripe. `identifier` is unique. `cancelled` is set by an adjustment inside the 24-hour window. `received_at` is when the mock accepted the event, which is what the 24-hour rule measures. Summaries sum `value` where `cancelled` is false and `event_timestamp` is in `[start, end)`.
