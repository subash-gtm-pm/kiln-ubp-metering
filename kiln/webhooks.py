"""Stripe webhook intake. Signature verification uses stripe.Webhook.construct_event."""

from __future__ import annotations

import stripe
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from kiln.config import Settings
from kiln.errors import KilnError
from kiln.ledger import close_period, credit_balances
from kiln.models import CreditLedger, Customer, InvoiceRecord
from kiln.timeutil import iso, utcnow


def parse_webhook(payload: bytes, signature: str | None, secret: str):
    try:
        return stripe.Webhook.construct_event(payload, signature, secret)
    except Exception as exc:
        raise KilnError("invalid_signature", 400, "Webhook signature verification failed") from exc


def _field(obj, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _invoice_dict(obj) -> dict:
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if isinstance(obj, dict):
        return obj
    return {"id": _field(obj, "id")}


def handle_event(session: Session, settings: Settings, event, gateway) -> dict:
    event_id = _field(event, "id")
    event_type = _field(event, "type")
    if not event_id or not event_type:
        raise KilnError("invalid_event", 400, "webhook event is missing id or type")
    existing = session.scalar(
        select(InvoiceRecord).where(InvoiceRecord.stripe_event_id == event_id)
    )
    if existing is not None:
        return {"received": True, "duplicate": True, "type": event_type}

    data = _field(event, "data")
    invoice = _field(data, "object") if data is not None else None
    stripe_customer = _field(invoice, "customer") if invoice is not None else None
    customer = None
    if isinstance(stripe_customer, str):
        customer = session.scalar(
            select(Customer).where(Customer.stripe_customer_id == stripe_customer)
        )
    amount = int(_field(invoice, "amount_due", 0) or 0)
    status = str(_field(invoice, "status", "") or "")
    invoice_id = str(_field(invoice, "id", "") or "")
    period_start = None
    if customer is not None and customer.subscription is not None:
        period_start = customer.subscription.period_start

    burned = False
    if event_type == "invoice.finalized" and customer is not None:
        burned = _burn_credits(session, settings, customer, gateway)
        close_period(session, customer.external_id)

    record = InvoiceRecord(
        stripe_event_id=event_id,
        stripe_invoice_id=invoice_id,
        customer_id=None if customer is None else customer.id,
        event_type=event_type,
        amount_due_cents=amount,
        status=status,
        period_start=period_start,
        payload=_invoice_dict(invoice) if invoice is not None else {"type": event_type},
        received_at=utcnow(),
    )
    session.add(record)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        return {"received": True, "duplicate": True, "type": event_type}
    return {
        "received": True,
        "duplicate": False,
        "type": event_type,
        "customer": None if customer is None else customer.external_id,
        "credits_burned": burned,
    }


def _burn_credits(session: Session, settings: Settings, customer: Customer, gateway) -> bool:
    """Write the period's credit burn and expire unused commit. Idempotent per period."""
    from kiln.billing import preview_customer
    from kiln.plans import cached_catalog

    catalog = cached_catalog(settings.resolved_plans_path())
    view = preview_customer(session, customer, gateway, catalog_models=catalog.models)
    subscription = customer.subscription
    if subscription is None:
        return False
    period = subscription.period_start
    invoice = view["invoice"]
    wrote = False
    entries = []
    burn = int(invoice["commit_burn_cents"])
    remaining = int(invoice["commit_remaining_cents"])
    promo = int(invoice["promo_applied_cents"])
    if burn:
        entries.append(
            (
                f"commit_burn.{customer.external_id}.{iso(period)}",
                "commit_burn",
                -burn,
                "Commit drawdown",
            )
        )
    if remaining:
        entries.append(
            (
                f"commit_expiry.{customer.external_id}.{iso(period)}",
                "commit_expiry",
                -remaining,
                "Unused commit expired at invoice finalization",
            )
        )
    if promo:
        entries.append(
            (
                f"promo_burn.{customer.external_id}.{iso(period)}",
                "promo_burn",
                -promo,
                "Promotional credit applied",
            )
        )
    for key, kind, amount, reason in entries:
        exists = session.scalar(select(CreditLedger).where(CreditLedger.idempotency_key == key))
        if exists is not None:
            continue
        session.add(
            CreditLedger(
                customer_id=customer.id,
                idempotency_key=key,
                kind=kind,
                amount_cents=amount,
                reason=reason,
                period_start=period,
                synthetic=customer.synthetic,
                created_at=utcnow(),
            )
        )
        wrote = True
    # Touch balances so a later reader sees the rows flushed in this transaction.
    session.flush()
    credit_balances(session, customer.id)
    return wrote
