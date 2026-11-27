# Security

## Supported versions

| Version | Supported |
| --- | --- |
| 0.1.x | Yes |

## Reporting

Please report a vulnerability privately to the maintainer, Subash S. Do not open a public GitHub issue for a live key, a webhook secret, or a customer payload. The mock data in this repository is synthetic and contains no real customer information.

## What this project does on purpose

- The billing desk and the ingest API have **no authentication**. They are a local demo. Do not expose port 8741 to the internet.
- `KILN_STRIPE_MODE=live` refuses to start unless `KILN_STRIPE_API_KEY` starts with `sk_test_`. A live secret key is rejected so a mis-set environment cannot create live charges.
- Webhooks are verified with `stripe.Webhook.construct_event` and `KILN_STRIPE_WEBHOOK_SECRET`. A bad signature is HTTP 400 and writes nothing.
- The usage ledger and the credit ledger reject updates and deletes at the database.

## What you should set in any shared environment

- A webhook secret that is not the default `whsec_dev_change_me`.
- A database URL that is not a world-readable file.
- No `sk_live_` key in the environment, the shell history, or the image.

## What this project does not claim

The offline mock is not a security boundary. It will accept any event the API accepts. Network policy, auth, and Stripe's own test-mode limits are outside this repository.
