"""Bootstrap the local book and print the desk URL."""

from __future__ import annotations

import argparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from kiln import __version__
from kiln.config import Settings
from kiln.db import init_db, make_engine, make_session_factory, sqlite_file
from kiln.gateway import build_gateway
from kiln.models import Base, Customer
from kiln.money import format_cents
from kiln.outbox import flush_all
from kiln.reconcile import reconcile_all
from kiln.seed import seed_book


def wipe_database(settings: Settings) -> None:
    path = sqlite_file(settings.database_url)
    if path is not None:
        for candidate in (
            path,
            path.with_name(path.name + "-wal"),
            path.with_name(path.name + "-shm"),
        ):
            if candidate.exists():
                candidate.unlink()
        return
    engine = make_engine(settings.database_url)
    Base.metadata.drop_all(engine)
    engine.dispose()


def prepare(settings: Settings, *, reset: bool) -> dict:
    settings.validate_runtime()
    if reset:
        wipe_database(settings)
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    gateway = build_gateway(settings, factory)
    session: Session = factory()
    try:
        existing = session.scalar(select(Customer.id).where(Customer.cohort == "story"))
        if existing is None:
            seeded = seed_book(session, settings, gateway)
        else:
            seeded = {
                "synthetic": True,
                "seeded": False,
                "customers": _story_rows(session, settings, gateway),
            }
        flushed = flush_all(session, gateway, settings)
        report = reconcile_all(session, settings, gateway)
    finally:
        session.close()
    engine.dispose()
    return {"seed": seeded, "outbox": flushed, "reconciliation": report}


def _story_rows(session: Session, settings: Settings, gateway) -> list[dict]:
    from kiln.billing import preview_customer
    from kiln.plans import cached_catalog

    catalog = cached_catalog(settings.resolved_plans_path())
    rows = session.scalars(
        select(Customer).where(Customer.cohort == "story").order_by(Customer.id)
    ).all()
    summary = []
    for customer in rows:
        view = preview_customer(session, customer, gateway, catalog_models=catalog.models)
        summary.append(
            {
                "external_id": customer.external_id,
                "name": customer.name,
                "plan_id": customer.plan_id,
                "usage_cents": view["invoice"]["usage_subtotal_cents"],
                "amount_due_cents": view["invoice"]["amount_due_cents"],
                "alert": None if view["alert"] is None else view["alert"]["code"],
                "commit_remaining_cents": view["invoice"]["commit_remaining_cents"],
            }
        )
    session.commit()
    return summary


def _print_report(result: dict, settings: Settings) -> None:
    print(f"Kiln {__version__}  stripe={settings.stripe_mode}  synthetic book")
    print("SYNTHETIC DATA — fictional Aperture customers, not a live ledger.")
    for customer in result["seed"].get("customers", []):
        alert = customer["alert"] or "ok"
        print(
            f"  {customer['name']:<22} {customer['plan_id']:<8} "
            f"usage {format_cents(customer['usage_cents']):>10}  "
            f"due {format_cents(customer['amount_due_cents']):>10}  "
            f"credits left {format_cents(customer['commit_remaining_cents']):>10}  {alert}"
        )
    recon = result["reconciliation"]
    print(
        f"outbox sent {result['outbox']['sent']}  deduped {result['outbox']['deduped']}  "
        f"remaining {result['outbox']['remaining']}"
    )
    print(f"reconciliation {recon['status']}  absolute quantity drift {recon['drift_quantity']}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="kiln")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo", help="Reset or load the synthetic book, flush, and reconcile")
    demo.add_argument("--reset", action="store_true", help="Delete the local database first")
    args = parser.parse_args()
    settings = Settings()
    if args.command == "demo":
        result = prepare(settings, reset=args.reset)
        _print_report(result, settings)
        if result["reconciliation"]["status"] != "clean":
            raise SystemExit(f"reconciliation status is {result['reconciliation']['status']}")


if __name__ == "__main__":
    main()
