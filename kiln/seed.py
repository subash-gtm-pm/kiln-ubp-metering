"""Synthetic Aperture book. Every row is labelled synthetic."""

from __future__ import annotations

import random
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from kiln.billing import preview_customer
from kiln.config import Settings
from kiln.ledger import append_usage, correct_usage, subscribe_customer
from kiln.models import Customer, Subscription
from kiln.plans import cached_catalog
from kiln.story import STORY, SYNTHETIC_SEED
from kiln.timeutil import hours_between, month_period, utcnow


def spread(total: int, buckets: int, rng: random.Random) -> list[int]:
    if total < 0 or buckets <= 0:
        raise ValueError("spread needs a non-negative total and at least one bucket")
    if total == 0:
        return [0] * buckets
    weights = [rng.randrange(1, 101) for _ in range(buckets)]
    weight_sum = sum(weights)
    parts = [total * weight // weight_sum for weight in weights]
    remainder = total - sum(parts)
    order = sorted(range(buckets), key=lambda index: (-weights[index], index))
    for index in range(remainder):
        parts[order[index % buckets]] += 1
    if sum(parts) != total or any(part < 0 for part in parts):
        raise RuntimeError("spread failed to conserve quantity")
    return parts


def _external(meter_name: str) -> tuple[str, str | None]:
    if meter_name == "api_call":
        return "api_call", None
    if meter_name == "agent_outcome":
        return "agent_execution", "success"
    if meter_name == "agent_failure":
        return "agent_execution", "failure"
    raise ValueError(meter_name)


def seed_book(session: Session, settings: Settings, gateway) -> dict:
    """Insert the labelled synthetic book for the current calendar month."""
    catalog = cached_catalog(settings.resolved_plans_path())
    now = utcnow()
    period_start, period_end = month_period(now)
    bucket_count = max(1, hours_between(period_start, min(now, period_end)))
    rng = random.Random(SYNTHETIC_SEED)
    for story in STORY:
        subscribe_customer(
            session,
            settings,
            external_id=story.external_id,
            name=story.name,
            email=story.email,
            plan_id=story.plan_id,
            segment=story.segment,
            city=story.city,
            cohort="story",
            synthetic=True,
            catalog=catalog,
            gateway=gateway,
        )
    customers = {
        story.external_id: session.scalar(
            select(Customer).where(Customer.external_id == story.external_id)
        )
        for story in STORY
    }
    specs: list[dict] = []
    for story in STORY:
        customer = customers[story.external_id]
        assert customer is not None
        for meter_name, quantity in story.quantities.items():
            event_name, outcome = _external(meter_name)
            parts = spread(int(quantity), bucket_count, rng)
            for index, part in enumerate(parts):
                if part == 0:
                    continue
                occurred = period_start + timedelta(hours=index)
                ingested = occurred
                if index % 8 == 0:
                    ingested = min(now, occurred + timedelta(hours=3))
                model = ("apex-mini", "apex-1", "apex-1-pro")[index % 3]
                specs.append(
                    {
                        "customer": customer,
                        "idempotency_key": f"syn.{story.external_id}.{meter_name}.{index}",
                        "event_name": event_name,
                        "occurred_at": occurred,
                        "ingested_at": ingested,
                        "quantity": part,
                        "model": model,
                        "outcome": outcome,
                        "notes": "synthetic",
                    }
                )
        if story.external_id == "cust_helios":
            specs.append(
                {
                    "customer": customer,
                    "idempotency_key": "syn.cust_helios.agent_outcome.void",
                    "event_name": "agent_execution",
                    "occurred_at": period_start + timedelta(hours=4),
                    "ingested_at": period_start + timedelta(hours=4),
                    "quantity": 10,
                    "model": "apex-1",
                    "outcome": "success",
                    "notes": "synthetic event later cancelled",
                }
            )
    rng.shuffle(specs)
    for index, spec in enumerate(specs, start=1):
        customer = spec["customer"]
        subscription = session.scalar(
            select(Subscription).where(Subscription.customer_id == customer.id)
        )
        assert subscription is not None
        append_usage(
            session,
            settings,
            customer=customer,
            subscription=subscription,
            idempotency_key=spec["idempotency_key"],
            event_name=spec["event_name"],
            occurred_at=spec["occurred_at"],
            quantity=spec["quantity"],  # type: ignore[arg-type]
            model=spec["model"],
            tier=customer.plan_id,
            outcome=spec["outcome"],
            origin="synthetic",
            synthetic=True,
            ingested_at=spec["ingested_at"],
            notes=spec["notes"],
            catalog=catalog,
            commit=False,
        )
        if index % 400 == 0:
            session.commit()
    session.commit()
    correct_usage(
        session,
        settings,
        original_key="syn.cust_helios.agent_outcome.void",
        idempotency_key="syn.cust_helios.agent_outcome.void.cancel",
        mode="cancel",
        reason="Synthetic correction: duplicate agent run counted twice",
        catalog=catalog,
    )
    checked = []
    for story in STORY:
        customer = session.scalar(select(Customer).where(Customer.external_id == story.external_id))
        assert customer is not None
        view = preview_customer(session, customer, gateway, catalog_models=catalog.models)
        usage = view["invoice"]["usage_subtotal_cents"]
        due = view["invoice"]["amount_due_cents"]
        alert = None if view["alert"] is None else view["alert"]["code"]
        if usage != story.usage_cents or due != story.amount_due_cents or alert != story.alert:
            raise RuntimeError(
                f"{story.external_id} rated usage {usage} due {due} alert {alert}, "
                f"expected {story.usage_cents} / {story.amount_due_cents} / {story.alert}"
            )
        checked.append(
            {
                "external_id": story.external_id,
                "name": story.name,
                "plan_id": story.plan_id,
                "usage_cents": usage,
                "amount_due_cents": due,
                "alert": alert,
                "commit_remaining_cents": view["invoice"]["commit_remaining_cents"],
            }
        )
    session.commit()
    return {
        "synthetic": True,
        "label": "SYNTHETIC — not real customers or usage",
        "period_start": period_start.isoformat() + "Z",
        "period_end": period_end.isoformat() + "Z",
        "events": len(specs),
        "customers": checked,
    }


def seed_if_empty(factory: sessionmaker[Session], settings: Settings, gateway) -> dict:
    session = factory()
    try:
        existing = session.scalar(select(Customer.id).where(Customer.cohort == "story"))
        if existing is not None:
            return {"synthetic": True, "seeded": False}
        return seed_book(session, settings, gateway)
    finally:
        session.close()
