# Pricing models

Prices live in `config/plans.yaml`. A subscription copies the plan into `plan_snapshot` and keeps it. Changing the file changes the next subscription, not the current one.

`unit_amount_decimal` is in the minor currency unit, the same field Stripe uses. For USD, `"0.2"` is 0.2 cents, which is $0.002. `"40"` is $0.40. `"25"` is $0.25. The last tier sets `up_to: inf`.

Stripe documents the two tier modes on [Prices](https://docs.stripe.com/api/prices/create): graduated tiers apply each band's rate only to the units in that band; volume tiers price every unit at the single tier the total falls into. `up_to` is inclusive. A quantity that lands on the boundary stays in that tier.

## Rounding

Each tier line is `quantity * unit_amount_decimal + flat_amount_cents`, then rounded half-up to a cent (`Decimal` `ROUND_HALF_UP`). Graduated prices produce one line per band that the quantity actually enters, and the meter total is the sum of those cents. Volume and per-unit prices are one line and round once.

A quantity of zero does not charge a flat fee. A tier that the quantity does not enter does not charge its flat fee either.

Half-up examples locked in `tests/test_rating.py`:

| Input | Cents |
| --- | --- |
| 1 unit at 0.5 cents | 1 |
| 1 unit at 0.4 cents | 0 |
| 3 units at 0.5 cents | 2 |
| Graduated 1 unit at 0.5 plus 1 unit at 0.5 | 2 (each line rounds, then they add) |

Sub-cent prices need quantity. One API call at 0.2 cents rounds to 0 cents. 10,000 calls at 0.2 cents are exactly 2,000 cents.

## Worked tier example

Tiers, graduated:

| Up to | Unit (cents) | Flat (cents) |
| --- | --- | --- |
| 10 | 50 | 0 |
| 20 | 40 | 100 |
| inf | 30 | 0 |

25 units: `10*50 + (10*40 + 100) + 5*30 = 1150` cents.

The same tiers in volume mode:

| Quantity | Tier used | Cents |
| --- | --- | --- |
| 10 | first | 500 |
| 15 | second, including the $1.00 flat | 700 |
| 25 | open tier | 750 |

## The three Aperture plans

Failures are a meter on every plan, priced at 0. They show up in the ledger and on the desk. They do not add dollars.

### Starter

No minimum. Soft commit for alerts: $80. No prepaid wallet.

| Meter | Rule |
| --- | --- |
| API calls | First 5,000 at $0, then $0.002 graduated |
| Successful runs | First 100 at $0, then $0.40 graduated |
| Failures | $0 |

Synthetic Northwind Robotics, current month: 15,000 calls and 150 successes.

- Calls: 10,000 × $0.002 = $20.00
- Successes: 50 × $0.40 = $20.00
- Usage and amount due: **$40.00**
- Commit used: 40 / 80 = 50%. No alert.

### Growth

Minimum $99. Alert commit $450. No prepaid wallet. API calls use **volume** tiers, so the whole total takes the tier it lands in.

| Up to | Per call |
| --- | --- |
| 50,000 | $0.0015 |
| 500,000 | $0.0010 |
| inf | $0.0006 |

Successful runs are $0.25 each.

Synthetic Helios Clinics: 78,000 calls and 1,200 successes.

- 78,000 is inside the second tier, so every call is $0.001: **$78.00**
- 1,200 × $0.25 = **$300.00**
- Usage **$378.00**, which is above the $99 minimum, so true-up is $0 and amount due is **$378.00**
- 378 / 450 = 84%. Alert `commit_80`.

A smaller month of 100 successes and no calls is $25 of usage. Amount due is the $99 minimum. True-up is $74. A $10 promotional credit then makes amount due $89. That case is a unit test, not one of the three seeded companies.

### Scale

Minimum and prepaid commit are both $2,000. Alerts use that same $2,000.

API calls are free for the first 100,000, then $0.0005. The seeded company stays inside the free band.

Successful runs, graduated:

| Up to | Price |
| --- | --- |
| 1,000 | $0.80 |
| 10,000 | $0.50 |
| inf | $0.30 |

Synthetic Lumen Freight: 4,000 successes and 20,000 calls.

- Calls: $0
- Successes: `1000 * 0.80 + 3000 * 0.50 = $2,300`
- Amount due **$2,300**. True-up $0.
- Commit burn $2,000. Remaining $0. Alert `commit_100` because 2300 / 2000 = 115%.

If that customer had only the first 1,000 successes ($800), amount due would be the $2,000 commit, burn would show $800, and $1,200 of commit would remain until the invoice is finalized and the remainder expires.

## What "matches Stripe" means here

The meter lines use Stripe's tier rules and Stripe's minor-unit decimal prices. The side-by-side on the desk rates two quantities with that same function:

1. The ledger quantity.
2. The quantity in the meter-event summary.

When those quantities are equal, the usage dollars are equal. That is the check the offline demo can make without a Stripe account. It does not prove that a live Stripe invoice renderer was called. Live mode additionally calls `Invoice.create_preview` when the subscription has a Stripe id, and that number can lag because Stripe aggregates meter events asynchronously.

The commit true-up and the promotional credit are Kiln commercial lines. They are not encoded as a second meter. Putting the minimum in as a licensed price on top of full metered usage would charge `minimum + usage`, which is the wrong contract. The contract is `max(minimum, usage) - promo`.

## Dimensions

Every event carries `model` (`apex-mini`, `apex-1`, `apex-1-pro`), `tier` (the plan id, checked against the subscription), and `outcome` (`success` or `failure` on agent runs, absent on API calls). Outcome selects the meter. Model is reported on the desk and is not a price. Tier is an audit check, not a second price book: the price book is the subscription snapshot.
