"""Period aggregation, invoice preview, and the Stripe quantity comparison."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from kiln.ledger import credit_balances
from kiln.models import AlertFiring, Customer, InvoiceRecord, Outbox, Subscription, UsageLedger
from kiln.money import format_cents
from kiln.plans import plan_from_dict
from kiln.rating import InvoicePreview, build_invoice
from kiln.timeutil import iso, to_unix, utcnow

ZERO = Decimal(0)


def _dec(value: Decimal) -> str:
    return format(value, "f")


def _invoice_dict(preview: InvoicePreview, stripe_preview: InvoicePreview) -> dict:
    stripe_lines = {line.event_name: line for line in stripe_preview.lines}
    lines = []
    for meter in preview.lines:
        mirrored = stripe_lines[meter.event_name]
        lines.append(
            {
                "event_name": meter.event_name,
                "display_name": meter.display_name,
                "description": meter.description,
                "billing_scheme": meter.billing_scheme,
                "tiers_mode": meter.tiers_mode,
                "quantity": _dec(meter.quantity),
                "stripe_quantity": _dec(mirrored.quantity),
                "amount_cents": meter.amount_cents,
                "stripe_amount_cents": mirrored.amount_cents,
                "negative": meter.negative,
                "components": [
                    {
                        "quantity": _dec(component.quantity),
                        "unit_amount_decimal": _dec(component.unit_amount_decimal),
                        "flat_amount_cents": component.flat_amount_cents,
                        "amount_cents": component.amount_cents,
                        "included": component.included,
                    }
                    for component in meter.lines
                ],
            }
        )
    return {
        "lines": lines,
        "usage_subtotal_cents": preview.usage_subtotal_cents,
        "minimum_commitment_cents": preview.minimum_commitment_cents,
        "true_up_cents": preview.true_up_cents,
        "promo_applied_cents": preview.promo_applied_cents,
        "amount_due_cents": preview.amount_due_cents,
        "commit_balance_cents": preview.commit_balance_cents,
        "commit_burn_cents": preview.commit_burn_cents,
        "commit_remaining_cents": preview.commit_remaining_cents,
        "commit_cents": preview.commit_cents,
        "commit_ratio": None if preview.commit_ratio is None else _dec(preview.commit_ratio),
        "alert_code": preview.alert_code,
        "warnings": list(preview.warnings),
    }


def alert_message(
    name: str, code: str | None, commit_ratio: Decimal | None, commit_cents: int
) -> str:
    if code is None or commit_ratio is None:
        return ""
    percent = (commit_ratio * Decimal(100)).quantize(Decimal("1"))
    money = format_cents(commit_cents)
    if code == "commit_100":
        return f"{name} is at {percent}% of its {money} commit. Overage invoices with this period."
    if code == "commit_80":
        return f"{name} has used {percent}% of its {money} commit."
    return ""


def scan_window(
    session: Session, customer_id: int, start: datetime, end: datetime
) -> tuple[list[UsageLedger], dict[str, Decimal], dict[str, Decimal], dict[str, Decimal]]:
    rows = session.scalars(
        select(UsageLedger)
        .where(
            UsageLedger.customer_id == customer_id,
            UsageLedger.occurred_at >= start,
            UsageLedger.occurred_at < end,
        )
        .order_by(UsageLedger.occurred_at, UsageLedger.id)
    ).all()
    commercial: dict[str, Decimal] = defaultdict(lambda: ZERO)
    stripe_expected: dict[str, Decimal] = defaultdict(lambda: ZERO)
    held: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for row in rows:
        if row.disposition == "held_outside_window":
            held[row.meter_name] += row.quantity
        else:
            stripe_expected[row.meter_name] += row.quantity
        commercial[row.meter_name] += row.quantity
    return list(rows), commercial, stripe_expected, held


def _outbox_counts(session: Session, stripe_customer_id: str) -> dict[str, int]:
    rows = session.execute(
        select(Outbox.status, func.count())
        .where(Outbox.stripe_customer_id == stripe_customer_id)
        .group_by(Outbox.status)
    ).all()
    counts = {status: int(count) for status, count in rows}
    return {
        "pending": counts.get("pending", 0) + counts.get("sending", 0),
        "failed": counts.get("failed", 0),
        "held_expired": counts.get("held_expired", 0),
    }


def _match_status(
    *,
    quantity_mismatch: bool,
    dollar_delta: int,
    held_nonzero: bool,
    pending: int,
    failed: int,
    held_expired: int,
) -> str:
    if pending and quantity_mismatch:
        return "pending_push"
    if failed or (quantity_mismatch and held_expired == 0):
        return "drift"
    if held_expired:
        return "action_required"
    if held_nonzero and dollar_delta != 0:
        return "explained_held"
    if quantity_mismatch or dollar_delta != 0:
        return "drift"
    return "match"


def _latest_invoice(session: Session, customer_id: int, period_start: datetime) -> dict | None:
    row = session.scalar(
        select(InvoiceRecord)
        .where(
            InvoiceRecord.customer_id == customer_id,
            InvoiceRecord.period_start == period_start,
        )
        .order_by(InvoiceRecord.id.desc())
    )
    if row is None:
        return None
    return {
        "stripe_event_id": row.stripe_event_id,
        "stripe_invoice_id": row.stripe_invoice_id,
        "event_type": row.event_type,
        "amount_due_cents": row.amount_due_cents,
        "status": row.status,
        "received_at": iso(row.received_at),
    }


def _record_alert(
    session: Session,
    customer: Customer,
    period_start: datetime,
    code: str | None,
    commit_ratio: Decimal | None,
) -> None:
    if code is None or commit_ratio is None:
        return
    existing = session.scalar(
        select(AlertFiring).where(
            AlertFiring.customer_id == customer.id,
            AlertFiring.period_start == period_start,
            AlertFiring.code == code,
        )
    )
    if existing is None:
        session.add(
            AlertFiring(
                customer_id=customer.id,
                period_start=period_start,
                code=code,
                ratio=_dec(commit_ratio),
                fired_at=utcnow(),
            )
        )


def preview_customer(
    session: Session, customer: Customer, gateway, *, catalog_models: dict[str, str]
) -> dict:
    subscription = session.scalar(
        select(Subscription).where(Subscription.customer_id == customer.id)
    )
    if subscription is None:
        raise RuntimeError(f"{customer.external_id} has no subscription")
    plan = plan_from_dict(
        subscription.plan_snapshot, subscription.plan_snapshot.get("currency", "usd")
    )
    rows, commercial, stripe_expected, held = scan_window(
        session, customer.id, subscription.period_start, subscription.period_end
    )
    commit_balance, promo_balance = credit_balances(session, customer.id)
    kiln = build_invoice(
        plan,
        commercial,
        promo_balance_cents=promo_balance,
        commit_balance_cents=commit_balance,
    )
    start = to_unix(subscription.period_start)
    end = to_unix(subscription.period_end)
    summaries = gateway.summaries(customer.stripe_customer_id, start, end)
    summary_qty = {meter.event_name: summaries.get(meter.event_name, ZERO) for meter in plan.meters}
    stripe_rated = build_invoice(plan, summary_qty, promo_balance_cents=0, commit_balance_cents=0)
    quantity_mismatch = any(
        stripe_expected.get(meter.event_name, ZERO) != summary_qty[meter.event_name]
        for meter in plan.meters
    )
    dollar_delta = kiln.usage_subtotal_cents - stripe_rated.usage_subtotal_cents
    counts = _outbox_counts(session, customer.stripe_customer_id)
    status = _match_status(
        quantity_mismatch=quantity_mismatch,
        dollar_delta=dollar_delta,
        held_nonzero=any(amount != 0 for amount in held.values()),
        pending=counts["pending"],
        failed=counts["failed"],
        held_expired=counts["held_expired"],
    )
    now = utcnow()
    total_seconds = Decimal(
        str((subscription.period_end - subscription.period_start).total_seconds())
    )
    gone = Decimal(str(max(0.0, (now - subscription.period_start).total_seconds())))
    elapsed = ZERO if total_seconds <= 0 else min(Decimal(1), gone / total_seconds)
    run_rate = None
    if elapsed >= Decimal("0.05") and kiln.usage_subtotal_cents:
        run_rate = int((Decimal(kiln.usage_subtotal_cents) / elapsed).quantize(Decimal("1")))
    elif elapsed >= Decimal("0.05"):
        run_rate = 0

    daily: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    mix: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    for row in rows:
        daily[row.occurred_at.date().isoformat()][row.meter_name] += row.quantity
        model = (row.dimensions or {}).get("model") or "unknown"
        mix[model][row.meter_name] += row.quantity

    customer.alert_code = kiln.alert_code or ""
    customer.usage_cents = kiln.usage_subtotal_cents
    customer.amount_due_cents = kiln.amount_due_cents
    _record_alert(session, customer, subscription.period_start, kiln.alert_code, kiln.commit_ratio)

    live = gateway.invoice_preview(customer.stripe_customer_id, subscription.stripe_subscription_id)
    message = alert_message(customer.name, kiln.alert_code, kiln.commit_ratio, kiln.commit_cents)
    invoice = _invoice_dict(kiln, stripe_rated)
    return {
        "customer": {
            "external_id": customer.external_id,
            "name": customer.name,
            "email": customer.email,
            "segment": customer.segment,
            "city": customer.city,
            "cohort": customer.cohort,
            "plan_id": plan.id,
            "plan_name": plan.name,
            "plan_tagline": plan.tagline,
            "synthetic": customer.synthetic,
            "stripe_customer_id": customer.stripe_customer_id,
            "stripe_subscription_id": subscription.stripe_subscription_id,
        },
        "period": {
            "start": iso(subscription.period_start),
            "end": iso(subscription.period_end),
            "elapsed_ratio": _dec(elapsed.quantize(Decimal("0.0001"))),
        },
        "invoice": invoice,
        "stripe": {
            "match": status,
            "usage_subtotal_cents": stripe_rated.usage_subtotal_cents,
            "delta_cents": dollar_delta,
            "pending_outbox": counts["pending"],
            "failed_outbox": counts["failed"],
            "held_expired": counts["held_expired"],
            "held_quantities": {key: _dec(value) for key, value in held.items() if value != 0},
            "ledger_quantities": {
                meter.event_name: _dec(stripe_expected.get(meter.event_name, ZERO))
                for meter in plan.meters
            },
            "live_invoice": live,
        },
        "allowances": [
            {
                "event_name": item.event_name,
                "display_name": item.display_name,
                "included": _dec(item.included),
                "used": _dec(item.used),
                "remaining": _dec(item.remaining),
            }
            for item in kiln.allowances
        ],
        "daily": [
            {
                "date": day,
                "quantities": {name: _dec(qty) for name, qty in sorted(quantities.items())},
            }
            for day, quantities in sorted(daily.items())
        ],
        "model_mix": [
            {
                "model": model,
                "label": catalog_models.get(model, model),
                "quantities": {name: _dec(qty) for name, qty in sorted(quantities.items())},
            }
            for model, quantities in sorted(mix.items())
        ],
        "run_rate_cents": run_rate,
        "alert": None
        if kiln.alert_code is None
        else {
            "code": kiln.alert_code,
            "ratio": _dec(kiln.commit_ratio or ZERO),
            "message": message,
        },
        "latest_invoice": _latest_invoice(session, customer.id, subscription.period_start),
        "synthetic": customer.synthetic,
    }
