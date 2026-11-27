"""Append usage, corrections, credits, and subscriptions."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from kiln.config import Settings
from kiln.errors import KilnError
from kiln.models import (
    CreditLedger,
    Customer,
    Outbox,
    PeriodClosure,
    Subscription,
    UsageLedger,
)
from kiln.plans import Catalog, Plan, cached_catalog, meter_for, plan_from_dict
from kiln.timeutil import iso, month_period, naive_utc, to_unix, utcnow

KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")


def _hash(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _check_key(value: str) -> None:
    if not KEY_RE.fullmatch(value):
        raise KilnError(
            "invalid_idempotency_key",
            422,
            "idempotency_key must be 1-80 characters of letters, numbers, and . _ : -",
        )


def _check_quantity(quantity: Decimal) -> Decimal:
    quantity = Decimal(quantity)
    if not quantity.is_finite() or quantity <= 0:
        raise KilnError("invalid_quantity", 422, "quantity must be greater than zero")
    exponent = quantity.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -6:
        raise KilnError("invalid_quantity", 422, "quantity supports at most 6 decimal places")
    if quantity > Decimal(1_000_000):
        raise KilnError("invalid_quantity", 422, "quantity exceeds 1000000 per event")
    return quantity


def usage_hash(
    *,
    idempotency_key: str,
    external_customer_id: str,
    event_name: str,
    occurred_at: str,
    quantity: str,
    model: str,
    tier: str,
    outcome: str | None,
) -> str:
    return _hash(
        {
            "idempotency_key": idempotency_key,
            "external_customer_id": external_customer_id,
            "event_name": event_name,
            "occurred_at": occurred_at,
            "quantity": quantity,
            "model": model,
            "tier": tier,
            "outcome": outcome,
        }
    )


_CORRECTION_META = {
    "corrects_idempotency_key",
    "replacement_idempotency_key",
    "replacement_quantity",
}


def ledger_payload(row: UsageLedger) -> dict:
    dimensions = dict(row.dimensions or {})
    payload = {
        "id": row.id,
        "idempotency_key": row.idempotency_key,
        "event_name": row.event_name,
        "meter_name": row.meter_name,
        "occurred_at": iso(row.occurred_at),
        "ingested_at": iso(row.ingested_at),
        "quantity": format(row.quantity, "f"),
        "dimensions": {
            key: value for key, value in dimensions.items() if key not in _CORRECTION_META
        },
        "origin": row.origin,
        "synthetic": row.synthetic,
        "late": row.late,
        "within_grace": row.within_grace,
        "disposition": row.disposition,
        "corrects_ledger_id": row.corrects_ledger_id,
        "correction_mode": row.correction_mode,
        "notes": row.notes,
    }
    if row.correction_mode:
        payload["original_idempotency_key"] = dimensions.get("corrects_idempotency_key")
        payload["replacement_idempotency_key"] = dimensions.get("replacement_idempotency_key")
        payload["replacement_quantity"] = dimensions.get("replacement_quantity")
    return payload


def _replay(row: UsageLedger) -> dict:
    return ledger_payload(row)


def get_customer(session: Session, external_id: str) -> Customer:
    customer = session.scalar(select(Customer).where(Customer.external_id == external_id))
    if customer is None:
        raise KilnError("unknown_customer", 404, f"no customer {external_id}")
    return customer


def _closed(session: Session, customer_id: int, occurred_at) -> bool:
    rows = session.scalars(
        select(PeriodClosure).where(PeriodClosure.customer_id == customer_id)
    ).all()
    for row in rows:
        if row.period_start <= occurred_at < row.period_end:
            return True
    return False


def classify_timing(
    session: Session,
    settings: Settings,
    *,
    customer_id: int,
    period_start,
    occurred_at,
    ingested_at,
):
    now = utcnow()
    occurred = naive_utc(occurred_at)
    ingested = naive_utc(ingested_at)
    if occurred > now + timedelta(seconds=settings.stripe_future_seconds):
        raise KilnError(
            "future_event",
            422,
            "occurred_at is more than 5 minutes ahead of the meter",
        )
    late = ingested - occurred > timedelta(hours=settings.late_after_hours)
    outside = occurred < now - timedelta(days=settings.stripe_past_days)
    if outside:
        disposition = "held_outside_window"
    elif _closed(session, customer_id, occurred):
        disposition = "post_close_adjustment"
    else:
        disposition = "billable"
    within_grace = True
    if occurred < period_start:
        within_grace = ingested - period_start <= timedelta(hours=settings.grace_hours)
    return occurred, ingested, late, within_grace, disposition


def subscribe_customer(
    session: Session,
    settings: Settings,
    *,
    external_id: str,
    name: str,
    email: str,
    plan_id: str,
    segment: str = "",
    city: str = "",
    cohort: str = "live",
    synthetic: bool = False,
    catalog: Catalog | None = None,
    gateway,
) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", external_id):
        raise KilnError("invalid_customer", 422, "external_id has unsupported characters")
    catalog = catalog or cached_catalog(settings.resolved_plans_path())
    try:
        plan: Plan = catalog.plan(plan_id)
    except KeyError as exc:
        raise KilnError("unknown_plan", 422, f"unknown plan {plan_id}") from exc
    existing = session.scalar(select(Customer).where(Customer.external_id == external_id))
    if existing is not None:
        raise KilnError("customer_exists", 409, f"{external_id} already exists")
    stripe_customer_id = gateway.ensure_customer(external_id=external_id, name=name, email=email)
    start, end = month_period()
    from kiln.plans import plan_to_dict

    now = utcnow()
    customer = Customer(
        external_id=external_id,
        name=name,
        email=email,
        segment=segment,
        city=city,
        cohort=cohort,
        plan_id=plan.id,
        stripe_customer_id=stripe_customer_id,
        synthetic=synthetic,
        alert_code="",
        usage_cents=0,
        amount_due_cents=0,
        created_at=now,
    )
    session.add(customer)
    session.flush()
    subscription = Subscription(
        customer_id=customer.id,
        plan_id=plan.id,
        plan_snapshot=plan_to_dict(plan),
        stripe_subscription_id=(
            f"sub_mock_{external_id}" if settings.stripe_mode == "mock" else ""
        ),
        status="active",
        period_start=start,
        period_end=end,
    )
    session.add(subscription)
    if plan.commit_credit_cents > 0:
        session.add(
            CreditLedger(
                customer_id=customer.id,
                idempotency_key=f"commit.{external_id}.{iso(start)}",
                kind="commit_grant",
                amount_cents=plan.commit_credit_cents,
                reason="Monthly outcome commit",
                period_start=start,
                synthetic=synthetic,
                created_at=now,
            )
        )
    session.commit()
    return {
        "external_id": customer.external_id,
        "name": customer.name,
        "plan_id": customer.plan_id,
        "stripe_customer_id": customer.stripe_customer_id,
        "stripe_subscription_id": subscription.stripe_subscription_id,
        "period_start": iso(start),
        "period_end": iso(end),
        "synthetic": customer.synthetic,
        "cohort": customer.cohort,
    }


def _active_subscription(session: Session, customer: Customer) -> Subscription:
    subscription = session.scalar(
        select(Subscription).where(Subscription.customer_id == customer.id)
    )
    if subscription is None or subscription.status != "active":
        raise KilnError(
            "no_active_subscription", 409, f"{customer.external_id} has no active subscription"
        )
    return subscription


def append_usage(
    session: Session,
    settings: Settings,
    *,
    customer: Customer,
    subscription: Subscription,
    idempotency_key: str,
    event_name: str,
    occurred_at,
    quantity: Decimal,
    model: str,
    tier: str,
    outcome: str | None,
    origin: str,
    synthetic: bool,
    ingested_at=None,
    notes: str = "",
    catalog: Catalog | None = None,
    commit: bool = True,
) -> tuple[dict, bool]:
    _check_key(idempotency_key)
    quantity = _check_quantity(quantity)
    catalog = catalog or cached_catalog(settings.resolved_plans_path())
    if model not in catalog.models:
        raise KilnError("unknown_model", 422, f"unknown model {model}")
    if tier != customer.plan_id:
        raise KilnError(
            "tier_mismatch",
            422,
            f"dimensions.tier is {tier} but the subscription is {customer.plan_id}",
        )
    try:
        meter_name = meter_for(event_name, outcome)
    except ValueError as exc:
        code = "outcome_required" if "outcome" in str(exc) else "invalid_event"
        raise KilnError(code, 422, str(exc)) from exc
    occurred_iso = iso(naive_utc(occurred_at))
    digest = usage_hash(
        idempotency_key=idempotency_key,
        external_customer_id=customer.external_id,
        event_name=event_name,
        occurred_at=occurred_iso,
        quantity=format(quantity, "f"),
        model=model,
        tier=tier,
        outcome=outcome,
    )
    existing = session.scalar(
        select(UsageLedger).where(UsageLedger.idempotency_key == idempotency_key)
    )
    if existing is not None:
        if existing.request_hash != digest:
            raise KilnError(
                "idempotency_conflict",
                409,
                "idempotency key was already used with a different payload",
            )
        return _replay(existing), True

    plan = plan_from_dict(
        subscription.plan_snapshot, subscription.plan_snapshot.get("currency", "usd")
    )
    if meter_name not in {meter.event_name for meter in plan.meters}:
        raise KilnError("unknown_meter", 422, f"plan does not price {meter_name}")

    ingested = utcnow() if ingested_at is None else naive_utc(ingested_at)
    occurred, ingested, late, within_grace, disposition = classify_timing(
        session,
        settings,
        customer_id=customer.id,
        period_start=subscription.period_start,
        occurred_at=occurred_at,
        ingested_at=ingested,
    )
    dimensions = {"model": model, "tier": tier, "outcome": outcome}
    row = UsageLedger(
        idempotency_key=idempotency_key,
        request_hash=digest,
        customer_id=customer.id,
        subscription_id=subscription.id,
        event_name=event_name,
        meter_name=meter_name,
        occurred_at=occurred,
        ingested_at=ingested,
        quantity=quantity,
        dimensions=dimensions,
        origin=origin,
        synthetic=synthetic,
        late=late,
        within_grace=within_grace,
        disposition=disposition,
        corrects_ledger_id=None,
        correction_mode="",
        notes=notes,
        response_json="",
    )
    session.add(row)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        if not commit:
            raise
        raced = session.scalar(
            select(UsageLedger).where(UsageLedger.idempotency_key == idempotency_key)
        )
        if raced is None:
            raise
        if raced.request_hash != digest:
            raise KilnError(
                "idempotency_conflict",
                409,
                "idempotency key was already used with a different payload",
            ) from None
        return _replay(raced), True

    if disposition != "held_outside_window":
        session.add(
            Outbox(
                ledger_id=row.id,
                kind="meter_event",
                identifier=idempotency_key,
                event_name=meter_name,
                stripe_customer_id=customer.stripe_customer_id,
                value=quantity,
                event_timestamp=to_unix(occurred),
                status="pending",
                attempts=0,
                deduped=False,
                last_error="",
                created_at=utcnow(),
                sent_at=None,
            )
        )
    if commit:
        session.commit()
    return ledger_payload(row), False


def record_usage(
    session: Session,
    settings: Settings,
    *,
    idempotency_key: str,
    external_customer_id: str,
    event_name: str,
    occurred_at,
    quantity: Decimal,
    model: str,
    tier: str,
    outcome: str | None,
    origin: str = "live",
    synthetic: bool = False,
    ingested_at=None,
    notes: str = "",
    catalog: Catalog | None = None,
) -> tuple[dict, bool]:
    customer = get_customer(session, external_customer_id)
    subscription = _active_subscription(session, customer)
    return append_usage(
        session,
        settings,
        customer=customer,
        subscription=subscription,
        idempotency_key=idempotency_key,
        event_name=event_name,
        occurred_at=occurred_at,
        quantity=quantity,
        model=model,
        tier=tier,
        outcome=outcome,
        origin=origin,
        synthetic=synthetic or customer.synthetic,
        ingested_at=ingested_at,
        notes=notes,
        catalog=catalog,
        commit=True,
    )


def correct_usage(
    session: Session,
    settings: Settings,
    *,
    original_key: str,
    idempotency_key: str,
    mode: str,
    reason: str,
    quantity: Decimal | None = None,
    catalog: Catalog | None = None,
) -> tuple[dict, bool]:
    _check_key(idempotency_key)
    if mode not in {"cancel", "replace"}:
        raise KilnError("invalid_correction", 422, "mode must be cancel or replace")
    if not reason.strip():
        raise KilnError("invalid_correction", 422, "a reason is required")
    if len(reason) > 500:
        raise KilnError("invalid_correction", 422, "reason is longer than 500 characters")
    if mode == "replace":
        if quantity is None:
            raise KilnError("invalid_correction", 422, "replace requires a quantity")
        quantity = _check_quantity(quantity)
    digest = _hash(
        {
            "idempotency_key": idempotency_key,
            "original_key": original_key,
            "mode": mode,
            "quantity": None if quantity is None else format(quantity, "f"),
            "reason": reason.strip(),
        }
    )
    existing = session.scalar(
        select(UsageLedger).where(UsageLedger.idempotency_key == idempotency_key)
    )
    if existing is not None:
        if existing.request_hash != digest:
            raise KilnError(
                "idempotency_conflict",
                409,
                "idempotency key was already used with a different payload",
            )
        return _replay(existing), True

    original = session.scalar(
        select(UsageLedger).where(UsageLedger.idempotency_key == original_key)
    )
    if original is None:
        raise KilnError("unknown_event", 404, f"no usage event {original_key}")
    if original.corrects_ledger_id is not None or original.quantity < 0:
        raise KilnError(
            "invalid_correction", 409, "corrections cannot be corrected; issue a new event"
        )
    prior = session.scalar(
        select(UsageLedger.id).where(UsageLedger.corrects_ledger_id == original.id)
    )
    if prior is not None:
        raise KilnError("already_corrected", 409, "that event already has a correction")

    customer = session.get(Customer, original.customer_id)
    subscription = session.get(Subscription, original.subscription_id)
    if customer is None or subscription is None:
        raise KilnError("unknown_customer", 404, "event is missing its customer")

    replacement_key = f"{idempotency_key}.replacement" if mode == "replace" else None
    replacement_quantity = (
        format(quantity, "f") if mode == "replace" and quantity is not None else None
    )
    void_dimensions = dict(original.dimensions or {})
    void_dimensions["corrects_idempotency_key"] = original.idempotency_key
    void_dimensions["replacement_idempotency_key"] = replacement_key
    void_dimensions["replacement_quantity"] = replacement_quantity
    void = UsageLedger(
        idempotency_key=idempotency_key,
        request_hash=digest,
        customer_id=original.customer_id,
        subscription_id=original.subscription_id,
        event_name=original.event_name,
        meter_name=original.meter_name,
        occurred_at=original.occurred_at,
        ingested_at=utcnow(),
        quantity=-original.quantity,
        dimensions=void_dimensions,
        origin="correction",
        synthetic=original.synthetic,
        late=False,
        within_grace=True,
        disposition=original.disposition,
        corrects_ledger_id=original.id,
        correction_mode=mode,
        notes=reason.strip(),
        response_json="",
    )
    session.add(void)
    session.flush()
    if original.disposition != "held_outside_window":
        session.add(
            Outbox(
                ledger_id=void.id,
                kind="adjustment",
                identifier=original.idempotency_key,
                event_name=original.meter_name,
                stripe_customer_id=customer.stripe_customer_id,
                value=None,
                event_timestamp=to_unix(original.occurred_at),
                status="pending",
                attempts=0,
                deduped=False,
                last_error="",
                created_at=utcnow(),
                sent_at=None,
            )
        )
    if mode == "replace" and quantity is not None:
        dims = original.dimensions or {}
        append_usage(
            session,
            settings,
            customer=customer,
            subscription=subscription,
            idempotency_key=replacement_key,
            event_name=original.event_name,
            occurred_at=original.occurred_at,
            quantity=quantity,
            model=dims.get("model", "apex-1"),
            tier=dims.get("tier", customer.plan_id),
            outcome=dims.get("outcome"),
            origin="replacement",
            synthetic=original.synthetic,
            ingested_at=utcnow(),
            notes=reason.strip(),
            catalog=catalog,
            commit=False,
        )
    session.commit()
    return ledger_payload(void), False


def credit_balances(session: Session, customer_id: int) -> tuple[int, int]:
    rows = session.scalars(
        select(CreditLedger).where(CreditLedger.customer_id == customer_id)
    ).all()
    commit = 0
    promo = 0
    for row in rows:
        if row.kind.startswith("commit"):
            commit += row.amount_cents
        elif row.kind.startswith("promo"):
            promo += row.amount_cents
    return commit, promo


def grant_credit(
    session: Session,
    *,
    external_customer_id: str,
    idempotency_key: str,
    amount_cents: int,
    reason: str,
    kind: str = "promo_grant",
    synthetic: bool = False,
) -> tuple[dict, bool]:
    _check_key(idempotency_key)
    if kind not in {"promo_grant", "commit_grant"}:
        raise KilnError("invalid_credit", 422, "kind must be promo_grant or commit_grant")
    if amount_cents <= 0:
        raise KilnError("invalid_credit", 422, "amount_cents must be positive")
    if not reason.strip():
        raise KilnError("invalid_credit", 422, "a reason is required")
    existing = session.scalar(
        select(CreditLedger).where(CreditLedger.idempotency_key == idempotency_key)
    )
    customer = get_customer(session, external_customer_id)
    subscription = _active_subscription(session, customer)
    payload = {
        "idempotency_key": idempotency_key,
        "external_customer_id": external_customer_id,
        "kind": kind,
        "amount_cents": amount_cents,
        "reason": reason.strip(),
        "period_start": iso(subscription.period_start),
    }
    if existing is not None:
        if (
            existing.customer_id != customer.id
            or existing.reason != reason.strip()
            or existing.amount_cents != amount_cents
            or existing.kind != kind
        ):
            raise KilnError(
                "idempotency_conflict",
                409,
                "idempotency key was already used with a different credit",
            )
        return payload, True
    session.add(
        CreditLedger(
            customer_id=customer.id,
            idempotency_key=idempotency_key,
            kind=kind,
            amount_cents=amount_cents,
            reason=reason.strip(),
            period_start=subscription.period_start,
            synthetic=synthetic or customer.synthetic,
            created_at=utcnow(),
        )
    )
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        return payload, True
    return payload, False


def close_period(session: Session, external_customer_id: str) -> dict:
    customer = get_customer(session, external_customer_id)
    subscription = _active_subscription(session, customer)
    existing = session.scalar(
        select(PeriodClosure).where(
            PeriodClosure.customer_id == customer.id,
            PeriodClosure.period_start == subscription.period_start,
        )
    )
    if existing is None:
        session.add(
            PeriodClosure(
                customer_id=customer.id,
                period_start=subscription.period_start,
                period_end=subscription.period_end,
                closed_at=utcnow(),
            )
        )
        session.commit()
    return {
        "external_customer_id": external_customer_id,
        "period_start": iso(subscription.period_start),
        "period_end": iso(subscription.period_end),
        "closed": True,
    }


def customer_summary(customer: Customer, subscription: Subscription | None = None) -> dict:
    return {
        "external_id": customer.external_id,
        "name": customer.name,
        "email": customer.email,
        "segment": customer.segment,
        "city": customer.city,
        "cohort": customer.cohort,
        "plan_id": customer.plan_id,
        "synthetic": customer.synthetic,
        "stripe_customer_id": customer.stripe_customer_id,
        "alert_code": customer.alert_code,
        "usage_cents": customer.usage_cents,
        "amount_due_cents": customer.amount_due_cents,
        "stripe_subscription_id": ""
        if subscription is None
        else subscription.stripe_subscription_id,
    }


__all__ = [
    "append_usage",
    "close_period",
    "correct_usage",
    "credit_balances",
    "customer_summary",
    "get_customer",
    "grant_credit",
    "record_usage",
    "subscribe_customer",
]
