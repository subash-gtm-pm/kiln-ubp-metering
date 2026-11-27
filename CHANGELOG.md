# Changelog

## 0.1.0 — 2026-11-27

First release of Kiln, the usage meter for Aperture's outcome-based prices.

- Append-only usage and credit ledgers, with idempotent ingest and corrections.
- Outbox delivery to Stripe Billing Meters, or to an offline mock with the same identifier dedupe and 24-hour cancel window.
- Graduated, volume, and per-unit rating, commit true-up, prepaid commit burn-down, promotional credits, and 80/100 commit alerts.
- Invoice preview next to meter-summary quantities, and a reconciliation report.
- Signed `invoice.finalized` handling that burns and expires credits.
- Synthetic book for Starter, Growth, and Scale, a billing desk, a load test, Dockerfile, and GitHub Actions.
