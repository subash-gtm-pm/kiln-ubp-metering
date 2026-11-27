# Contributing

Kiln is a portfolio project. Small, tested changes are welcome.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

## Before you open a pull request

```bash
make ci
```

That runs ruff and pytest. CI runs the same commands on Python 3.12. Do not skip the hook by weakening a test. If a price change moves Northwind, Helios, or Lumen, update `kiln/story.py`, `tests/test_rating.py`, and the figures in `README.md` and `docs/pricing-models.md` in the same change. Those figures are measured from the rater, not rounded for the page.

## What to change where

| Change | Where |
| --- | --- |
| A new price or tier | `config/plans.yaml`. Existing subscriptions keep their snapshot. |
| Tier math | `kiln/rating.py` and `tests/test_rating.py`. Read `docs/pricing-models.md` first. Stripe's minor-unit decimals are easy to get wrong by 100×. |
| Ingest rules | `kiln/ledger.py` |
| Stripe payload | `kiln/gateway.py`. Keep the mock's dedupe and 24-hour cancel behavior aligned with the live client. |
| Desk copy | `kiln/dashboard/static/app.js`. Do not recompute prices in the browser. |

## Pull requests

Use the template. Say which command you ran and what it printed. If you measured the load test again, replace `loadtest/latest.json` and the README row together, and say the date. Do not leave a stale p95 next to a new JSON file.

Do not commit `.env`, a SQLite file, or a Stripe key. The mock is the default for a reason.

## Code style

Python 3.12, ruff format, line length 100. Type the public functions. Prefer `Decimal` for quantities and `int` cents for money a customer pays.
