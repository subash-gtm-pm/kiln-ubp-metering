"""HTTP API and the customer billing desk."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import stripe
from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from kiln import __version__
from kiln.billing import preview_customer
from kiln.config import Settings
from kiln.db import init_db, make_engine, make_session_factory
from kiln.errors import KilnError
from kiln.gateway import build_gateway
from kiln.ledger import (
    correct_usage,
    customer_summary,
    get_customer,
    grant_credit,
    record_usage,
    subscribe_customer,
)
from kiln.models import Customer, Subscription, UsageLedger
from kiln.outbox import flush_outbox
from kiln.plans import cached_catalog
from kiln.reconcile import latest_reconciliation, reconcile_all
from kiln.timeutil import naive_utc
from kiln.webhooks import handle_event, parse_webhook

DASHBOARD = Path(__file__).resolve().parent / "dashboard"
templates = Jinja2Templates(directory=str(DASHBOARD / "templates"))
logger = logging.getLogger("kiln")


class CustomerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(min_length=3, max_length=200)
    plan_id: str
    segment: str = ""
    city: str = ""
    cohort: str = "live"
    synthetic: bool = False


class UsageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str
    external_customer_id: str
    event_name: str
    occurred_at: str
    quantity: Decimal = Decimal(1)
    model: str
    tier: str
    outcome: str | None = None


class CorrectionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str
    mode: str
    reason: str
    quantity: Decimal | None = None


class CreditIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str
    amount_cents: int
    reason: str
    kind: str = "promo_grant"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    settings.validate_runtime()
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))
    engine = make_engine(settings.database_url)
    factory = make_session_factory(engine)
    gateway = build_gateway(settings, factory)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db(engine)
        stop = asyncio.Event()

        async def poll() -> None:
            while not stop.is_set():
                try:
                    await asyncio.to_thread(_flush_once)
                except Exception:
                    logger.exception("outbox poll failed")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=settings.outbox_poll_seconds)
                except TimeoutError:
                    continue

        def _flush_once() -> None:
            session = factory()
            try:
                flush_outbox(session, gateway, settings)
            finally:
                session.close()

        task = None
        if settings.outbox_poll_seconds > 0:
            task = asyncio.create_task(poll())
        yield
        stop.set()
        if task is not None:
            await task

    app = FastAPI(
        title="Kiln",
        version=__version__,
        summary="Usage metering for outcome-based pricing.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = factory
    app.state.gateway = gateway

    def get_session():
        session = factory()
        try:
            yield session
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    if (DASHBOARD / "static").exists():
        app.mount("/static", StaticFiles(directory=DASHBOARD / "static"), name="static")

    @app.exception_handler(KilnError)
    def _kiln_error(_request: Request, exc: KilnError) -> JSONResponse:
        return JSONResponse(
            {"error": {"code": exc.code, "message": exc.message}},
            status_code=exc.status,
        )

    @app.middleware("http")
    async def mode_header(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Kiln-Mode"] = settings.stripe_mode
        response.headers["X-Kiln-Version"] = __version__
        return response

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "version": __version__, "stripe_mode": settings.stripe_mode}

    @app.get("/favicon.svg")
    def favicon() -> HTMLResponse:
        svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
        <rect width="32" height="32" rx="6" fill="#1A1613"/>
        <path d="M8 22 V14 a8 8 0 0 1 16 0 V22" fill="none" stroke="#FF6B35" stroke-width="2"/>
        <path d="M11 22 h10" stroke="#E7C27A" stroke-width="2"/>
        </svg>"""
        return HTMLResponse(svg, media_type="image/svg+xml")

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        return templates.TemplateResponse(
            request,
            "index.html",
            {"stripe_mode": settings.stripe_mode, "version": __version__},
        )

    @app.get("/v1/plans")
    def plans() -> dict:
        catalog = cached_catalog(settings.resolved_plans_path())
        return {
            "currency": catalog.currency,
            "models": [{"id": key, "label": label} for key, label in catalog.models.items()],
            "plans": [plan_public(plan) for plan in catalog.plans.values()],
        }

    @app.post("/v1/customers", status_code=201)
    def create_customer(body: CustomerIn, session: Session = Depends(get_session)) -> dict:
        if body.cohort not in {"story", "harness", "live"}:
            raise KilnError("invalid_customer", 422, "cohort must be story, harness, or live")
        return subscribe_customer(
            session,
            settings,
            external_id=body.external_id,
            name=body.name,
            email=body.email,
            plan_id=body.plan_id,
            segment=body.segment,
            city=body.city,
            cohort=body.cohort,
            synthetic=body.synthetic,
            gateway=gateway,
        )

    @app.get("/v1/customers")
    def list_customers(
        cohort: str | None = None,
        session: Session = Depends(get_session),
    ) -> dict:
        query = select(Customer).order_by(Customer.id)
        if cohort:
            query = query.where(Customer.cohort == cohort)
        rows = session.scalars(query).all()
        return {"customers": [customer_summary(row) for row in rows]}

    @app.get("/v1/customers/{external_id}")
    def read_customer(external_id: str, session: Session = Depends(get_session)) -> dict:
        customer = get_customer(session, external_id)
        subscription = session.scalar(
            select(Subscription).where(Subscription.customer_id == customer.id)
        )
        return customer_summary(customer, subscription)

    @app.post("/v1/usage-events")
    def post_usage(body: UsageIn, session: Session = Depends(get_session)) -> JSONResponse:
        payload, replayed = record_usage(
            session,
            settings,
            idempotency_key=body.idempotency_key,
            external_customer_id=body.external_customer_id,
            event_name=body.event_name,
            occurred_at=naive_utc(_parse_time(body.occurred_at)),
            quantity=body.quantity,
            model=body.model,
            tier=body.tier,
            outcome=body.outcome,
            origin="synthetic"
            if _customer_synthetic(session, body.external_customer_id)
            else "live",
            synthetic=_customer_synthetic(session, body.external_customer_id),
        )
        headers = {"Idempotency-Replayed": "true"} if replayed else {}
        return JSONResponse(payload, status_code=200 if replayed else 201, headers=headers)

    @app.post("/v1/usage-events/{idempotency_key}/corrections")
    def post_correction(
        idempotency_key: str,
        body: CorrectionIn,
        session: Session = Depends(get_session),
    ) -> JSONResponse:
        payload, replayed = correct_usage(
            session,
            settings,
            original_key=idempotency_key,
            idempotency_key=body.idempotency_key,
            mode=body.mode,
            reason=body.reason,
            quantity=body.quantity,
        )
        headers = {"Idempotency-Replayed": "true"} if replayed else {}
        return JSONResponse(payload, status_code=200 if replayed else 201, headers=headers)

    @app.post("/v1/customers/{external_id}/credits")
    def post_credit(
        external_id: str,
        body: CreditIn,
        session: Session = Depends(get_session),
    ) -> JSONResponse:
        customer = get_customer(session, external_id)
        payload, replayed = grant_credit(
            session,
            external_customer_id=external_id,
            idempotency_key=body.idempotency_key,
            amount_cents=body.amount_cents,
            reason=body.reason,
            kind=body.kind,
            synthetic=customer.synthetic,
        )
        headers = {"Idempotency-Replayed": "true"} if replayed else {}
        return JSONResponse(payload, status_code=200 if replayed else 201, headers=headers)

    @app.get("/v1/customers/{external_id}/billing")
    def billing(external_id: str, session: Session = Depends(get_session)) -> dict:
        customer = get_customer(session, external_id)
        catalog = cached_catalog(settings.resolved_plans_path())
        view = preview_customer(session, customer, gateway, catalog_models=catalog.models)
        session.commit()
        return view

    @app.get("/v1/customers/{external_id}/events")
    def events(
        external_id: str,
        limit: int = Query(default=30, ge=1, le=200),
        session: Session = Depends(get_session),
    ) -> dict:
        customer = get_customer(session, external_id)
        corrections = session.scalars(
            select(UsageLedger)
            .where(UsageLedger.customer_id == customer.id, UsageLedger.origin == "correction")
            .order_by(UsageLedger.id.desc())
            .limit(10)
        ).all()
        latest = session.scalars(
            select(UsageLedger)
            .where(UsageLedger.customer_id == customer.id, UsageLedger.origin != "correction")
            .order_by(UsageLedger.ingested_at.desc(), UsageLedger.id.desc())
            .limit(limit)
        ).all()
        from kiln.ledger import ledger_payload

        seen: set[int] = set()
        ordered = []
        for row in [*corrections, *latest]:
            if row.id in seen:
                continue
            seen.add(row.id)
            ordered.append(ledger_payload(row))
        return {"external_id": external_id, "synthetic": customer.synthetic, "events": ordered}

    @app.post("/v1/outbox/flush")
    def flush(session: Session = Depends(get_session)) -> dict:
        return flush_outbox(session, gateway, settings)

    @app.post("/v1/reconciliation")
    def reconcile(session: Session = Depends(get_session)) -> dict:
        return reconcile_all(session, settings, gateway)

    @app.get("/v1/reconciliation/latest")
    def reconcile_latest(session: Session = Depends(get_session)) -> dict:
        report = latest_reconciliation(session)
        if report is None:
            return {"status": "never_run", "customers": []}
        return report

    @app.post("/webhooks/stripe")
    async def stripe_webhook(request: Request, session: Session = Depends(get_session)) -> dict:
        payload = await request.body()
        signature = request.headers.get("stripe-signature")
        event = parse_webhook(payload, signature, settings.stripe_webhook_secret)
        return handle_event(session, settings, event, gateway)

    @app.post("/v1/admin/simulate-invoice")
    def simulate_invoice(external_id: str, session: Session = Depends(get_session)) -> dict:
        if settings.stripe_mode != "mock":
            raise KilnError("mock_only", 409, "invoice simulation is only available in mock mode")
        customer = get_customer(session, external_id)
        catalog = cached_catalog(settings.resolved_plans_path())
        view = preview_customer(session, customer, gateway, catalog_models=catalog.models)
        session.commit()
        event = {
            "id": f"evt_mock_{uuid4().hex}",
            "object": "event",
            "type": "invoice.finalized",
            "data": {
                "object": {
                    "id": f"in_mock_{uuid4().hex[:12]}",
                    "object": "invoice",
                    "customer": customer.stripe_customer_id,
                    "amount_due": view["invoice"]["amount_due_cents"],
                    "currency": "usd",
                    "status": "open",
                }
            },
        }
        body = json.dumps(event)
        header = stripe.WebhookSignature.generate_signature_header(
            body, settings.stripe_webhook_secret
        )
        parsed = parse_webhook(body.encode(), header, settings.stripe_webhook_secret)
        result = handle_event(session, settings, parsed, gateway)
        result["amount_due_cents"] = view["invoice"]["amount_due_cents"]
        return result

    return app


def _parse_time(value: str):
    from datetime import datetime

    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise KilnError("invalid_time", 422, "occurred_at must be an ISO-8601 timestamp") from exc
    return parsed


def _customer_synthetic(session: Session, external_id: str) -> bool:
    customer = session.scalar(select(Customer).where(Customer.external_id == external_id))
    return bool(customer and customer.synthetic)


def plan_public(plan) -> dict:
    meters = []
    for meter in plan.meters:
        item = {
            "event_name": meter.event_name,
            "display_name": meter.display_name,
            "description": meter.description,
            "billing_scheme": meter.billing_scheme,
            "tiers_mode": meter.tiers_mode,
        }
        if meter.billing_scheme == "per_unit":
            item["unit_amount_decimal"] = format(meter.unit_amount_decimal, "f")
        else:
            item["tiers"] = [
                {
                    "up_to": "inf" if tier.up_to is None else format(tier.up_to, "f"),
                    "unit_amount_decimal": format(tier.unit_amount_decimal, "f"),
                    "flat_amount_cents": tier.flat_amount_cents,
                }
                for tier in meter.tiers
            ]
        meters.append(item)
    return {
        "id": plan.id,
        "name": plan.name,
        "tagline": plan.tagline,
        "minimum_commitment_cents": plan.minimum_commitment_cents,
        "alert_commit_cents": plan.alert_commit_cents,
        "commit_credit_cents": plan.commit_credit_cents,
        "meters": meters,
    }


app = create_app()
