"""Compare the ledger with Stripe meter summaries and store the report."""

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from kiln.billing import preview_customer
from kiln.models import Customer, ReconciliationRun
from kiln.plans import cached_catalog
from kiln.timeutil import iso, utcnow


def reconcile_all(session: Session, settings, gateway) -> dict:
    catalog = cached_catalog(settings.resolved_plans_path())
    started = utcnow()
    customers = session.scalars(select(Customer).order_by(Customer.id)).all()
    items = []
    drift = Decimal(0)
    for customer in customers:
        view = preview_customer(session, customer, gateway, catalog_models=catalog.models)
        session.commit()
        ledger_qty = view["stripe"]["ledger_quantities"]
        stripe_lines = {
            line["event_name"]: Decimal(line["stripe_quantity"])
            for line in view["invoice"]["lines"]
        }
        meter_delta = {}
        for name, ledger_value in ledger_qty.items():
            delta = Decimal(ledger_value) - stripe_lines.get(name, Decimal(0))
            meter_delta[name] = format(delta, "f")
            drift += abs(delta)
        items.append(
            {
                "external_id": customer.external_id,
                "name": customer.name,
                "synthetic": customer.synthetic,
                "match": view["stripe"]["match"],
                "usage_cents": view["invoice"]["usage_subtotal_cents"],
                "stripe_usage_cents": view["stripe"]["usage_subtotal_cents"],
                "delta_cents": view["stripe"]["delta_cents"],
                "quantity_delta": meter_delta,
                "pending_outbox": view["stripe"]["pending_outbox"],
                "failed_outbox": view["stripe"]["failed_outbox"],
                "held_expired": view["stripe"]["held_expired"],
            }
        )
    statuses = {item["match"] for item in items}
    if "drift" in statuses:
        status = "drift"
    elif "action_required" in statuses:
        status = "action_required"
    elif "pending_push" in statuses:
        status = "incomplete"
    elif "explained_held" in statuses:
        status = "explained"
    else:
        status = "clean"
    finished = utcnow()
    report = {
        "status": status,
        "started_at": iso(started),
        "finished_at": iso(finished),
        "drift_quantity": format(drift, "f"),
        "customers": items,
    }
    session.add(
        ReconciliationRun(
            started_at=started,
            finished_at=finished,
            status=status,
            drift_quantity=format(drift, "f"),
            report=report,
        )
    )
    session.commit()
    return report


def latest_reconciliation(session: Session) -> dict | None:
    row = session.scalar(select(ReconciliationRun).order_by(ReconciliationRun.id.desc()))
    if row is None:
        return None
    return row.report
