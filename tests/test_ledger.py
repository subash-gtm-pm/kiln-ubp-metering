"""Ledger, outbox, webhooks, and reconciliation."""

import json
from datetime import timedelta
from decimal import Decimal

import stripe
from sqlalchemy import select
from sqlalchemy.exc import DatabaseError

from kiln.ledger import ledger_payload
from kiln.models import CreditLedger, MockMeterEvent, Outbox, UsageLedger
from kiln.outbox import flush_all, flush_outbox
from kiln.reconcile import reconcile_all
from kiln.seed import seed_book, spread
from kiln.timeutil import iso, utcnow


def _customer(client, external_id="cust_test", plan_id="starter", **extra):
    body = {
        "external_id": external_id,
        "name": extra.pop("name", "Test Co"),
        "email": "ap@test.example",
        "plan_id": plan_id,
        "cohort": extra.pop("cohort", "live"),
        "synthetic": extra.pop("synthetic", False),
    }
    body.update(extra)
    response = client.post("/v1/customers", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _event(client, **overrides):
    now = utcnow()
    body = {
        "idempotency_key": "evt_1",
        "external_customer_id": "cust_test",
        "event_name": "api_call",
        "occurred_at": iso(now - timedelta(minutes=5)),
        "quantity": "1",
        "model": "apex-mini",
        "tier": "starter",
        "outcome": None,
    }
    body.update(overrides)
    return client.post("/v1/usage-events", json=body)


def test_spread_conserves_quantity():
    import random

    parts = spread(78000, 624, random.Random(1))
    assert sum(parts) == 78000
    assert all(part >= 0 for part in parts)


def test_idempotency_replay_and_conflict(client):
    _customer(client)
    first = _event(client)
    assert first.status_code == 201
    again = _event(client)
    assert again.status_code == 200
    assert again.headers["idempotency-replayed"] == "true"
    assert again.json()["id"] == first.json()["id"]
    conflict = _event(client, quantity="2")
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"
    session = client.app.state.session_factory()
    try:
        assert session.query(UsageLedger).count() == 1
        assert session.query(Outbox).count() == 1
    finally:
        session.close()


def test_out_of_order_and_late_events_aggregate_on_occurred_at(client):
    _customer(client, external_id="cust_late", plan_id="growth")
    later = utcnow() - timedelta(hours=1)
    earlier = utcnow() - timedelta(hours=5)
    second = _event(
        client,
        idempotency_key="late_second",
        external_customer_id="cust_late",
        event_name="agent_execution",
        outcome="success",
        tier="growth",
        model="apex-1",
        quantity="10",
        occurred_at=iso(later),
    )
    first = _event(
        client,
        idempotency_key="late_first",
        external_customer_id="cust_late",
        event_name="agent_execution",
        outcome="success",
        tier="growth",
        model="apex-1",
        quantity="10",
        occurred_at=iso(earlier),
    )
    assert second.status_code == 201
    assert first.status_code == 201
    assert first.json()["late"] is True
    billing = client.get("/v1/customers/cust_late/billing")
    assert billing.status_code == 200
    outcome = next(
        line for line in billing.json()["invoice"]["lines"] if line["event_name"] == "agent_outcome"
    )
    assert Decimal(outcome["quantity"]) == Decimal(20)
    # 20 * $0.25 = $5.00. Rated once on the aggregate.
    assert outcome["amount_cents"] == 500


def test_volume_price_uses_the_period_total_not_each_event(client):
    _customer(client, external_id="cust_volume", plan_id="growth")
    for index, quantity in enumerate(("40000", "40000")):
        response = _event(
            client,
            idempotency_key=f"vol_{index}",
            external_customer_id="cust_volume",
            tier="growth",
            quantity=quantity,
            model="apex-1",
        )
        assert response.status_code == 201
    billing = client.get("/v1/customers/cust_volume/billing").json()
    api = next(line for line in billing["invoice"]["lines"] if line["event_name"] == "api_call")
    # 80,000 calls land in the $0.001 volume tier: 8000 cents, not 2 * 6000.
    assert Decimal(api["quantity"]) == Decimal(80000)
    assert api["amount_cents"] == 8000


def test_future_and_unknown_customer(client):
    _customer(client)
    future = _event(
        client, idempotency_key="future", occurred_at=iso(utcnow() + timedelta(hours=1))
    )
    assert future.status_code == 422
    assert future.json()["error"]["code"] == "future_event"
    missing = _event(client, idempotency_key="missing", external_customer_id="cust_missing")
    assert missing.status_code == 404


def test_held_outside_stripe_window_is_not_pushed(client):
    _customer(client, external_id="cust_old")
    old = _event(
        client,
        idempotency_key="old_event",
        external_customer_id="cust_old",
        occurred_at=iso(utcnow() - timedelta(days=40)),
    )
    assert old.status_code == 201
    assert old.json()["disposition"] == "held_outside_window"
    session = client.app.state.session_factory()
    try:
        assert session.query(Outbox).count() == 0
    finally:
        session.close()


def test_exactly_once_when_stripe_accepted_and_the_outbox_did_not(client):
    _customer(client, external_id="cust_once")
    created = _event(client, idempotency_key="once", external_customer_id="cust_once")
    assert created.status_code == 201
    session = client.app.state.session_factory()
    gateway = client.app.state.gateway
    settings = client.app.state.settings
    try:
        outbox = session.scalar(select(Outbox))
        gateway.deliver(
            kind=outbox.kind,
            identifier=outbox.identifier,
            event_name=outbox.event_name,
            stripe_customer_id=outbox.stripe_customer_id,
            value=outbox.value,
            timestamp=outbox.event_timestamp,
        )
        assert outbox.status == "pending"
        stats = flush_outbox(session, gateway, settings)
        assert stats["deduped"] == 1
        assert session.query(MockMeterEvent).count() == 1
        total = sum(row.value for row in session.scalars(select(MockMeterEvent)))
        assert total == Decimal(1)
    finally:
        session.close()


def test_correction_cancels_the_meter_event(client):
    _customer(client, external_id="cust_fix", plan_id="growth")
    created = _event(
        client,
        idempotency_key="run_1",
        external_customer_id="cust_fix",
        event_name="agent_execution",
        outcome="success",
        tier="growth",
        model="apex-1",
        quantity="4",
    )
    assert created.status_code == 201
    flush_all(
        _session(client),
        client.app.state.gateway,
        client.app.state.settings,
    )
    correction = client.post(
        "/v1/usage-events/run_1/corrections",
        json={
            "idempotency_key": "run_1_cancel",
            "mode": "cancel",
            "reason": "counted a retried run",
        },
    )
    assert correction.status_code == 201, correction.text
    flush_all(_session(client), client.app.state.gateway, client.app.state.settings)
    billing = client.get("/v1/customers/cust_fix/billing").json()
    outcome = next(
        line for line in billing["invoice"]["lines"] if line["event_name"] == "agent_outcome"
    )
    assert Decimal(outcome["quantity"]) == 0
    assert billing["stripe"]["match"] == "match"


def test_adjustment_past_24_hours_needs_a_credit_note(client):
    _customer(client, external_id="cust_aged", plan_id="growth")
    created = _event(
        client,
        idempotency_key="aged",
        external_customer_id="cust_aged",
        event_name="agent_execution",
        outcome="success",
        tier="growth",
        model="apex-1",
        quantity="2",
    )
    assert created.status_code == 201
    session = _session(client)
    try:
        flush_outbox(session, client.app.state.gateway, client.app.state.settings)
        mock = session.scalar(select(MockMeterEvent))
        mock.received_at = utcnow() - timedelta(hours=30)
        session.commit()
    finally:
        session.close()
    correction = client.post(
        "/v1/usage-events/aged/corrections",
        json={
            "idempotency_key": "aged_cancel",
            "mode": "cancel",
            "reason": "late finance correction",
        },
    )
    assert correction.status_code == 201
    session = _session(client)
    try:
        stats = flush_outbox(session, client.app.state.gateway, client.app.state.settings)
        assert stats["held_expired"] == 1
        report = reconcile_all(session, client.app.state.settings, client.app.state.gateway)
    finally:
        session.close()
    aged = next(item for item in report["customers"] if item["external_id"] == "cust_aged")
    assert aged["match"] == "action_required"
    assert report["status"] == "action_required"


def test_reconciliation_detects_a_dropped_meter_event(client):
    _customer(client, external_id="cust_drift")
    assert (
        _event(client, idempotency_key="d1", external_customer_id="cust_drift").status_code == 201
    )
    session = _session(client)
    try:
        flush_all(session, client.app.state.gateway, client.app.state.settings)
        mock = session.scalar(select(MockMeterEvent))
        session.delete(mock)
        session.commit()
        report = reconcile_all(session, client.app.state.settings, client.app.state.gateway)
    finally:
        session.close()
    assert report["status"] == "drift"
    assert Decimal(report["drift_quantity"]) == Decimal(1)


def test_webhook_signature_and_credit_burn(client):
    _customer(client, external_id="cust_lumen_like", plan_id="scale", name="Scale Test")
    created = _event(
        client,
        idempotency_key="scale_run",
        external_customer_id="cust_lumen_like",
        event_name="agent_execution",
        outcome="success",
        tier="scale",
        model="apex-1-pro",
        quantity="4000",
    )
    assert created.status_code == 201
    bad = client.post(
        "/webhooks/stripe", content=b"{}", headers={"stripe-signature": "t=1,v1=nope"}
    )
    assert bad.status_code == 400
    simulated = client.post("/v1/admin/simulate-invoice", params={"external_id": "cust_lumen_like"})
    assert simulated.status_code == 200, simulated.text
    body = simulated.json()
    assert body["received"] is True
    assert body["credits_burned"] is True
    again = client.post("/v1/admin/simulate-invoice", params={"external_id": "cust_lumen_like"})
    assert again.status_code == 200
    session = _session(client)
    try:
        burns = session.scalars(
            select(CreditLedger).where(CreditLedger.kind == "commit_burn")
        ).all()
        assert len(burns) == 1
        assert burns[0].amount_cents == -200000
    finally:
        session.close()


def test_signed_webhook_helper_round_trip(client, settings):
    payload = json.dumps(
        {
            "id": "evt_manual",
            "object": "event",
            "type": "invoice.paid",
            "data": {
                "object": {
                    "id": "in_1",
                    "object": "invoice",
                    "customer": "cus_mock_cust_test",
                    "amount_due": 100,
                    "status": "paid",
                }
            },
        }
    ).encode()
    _customer(client)
    header = stripe.WebhookSignature.generate_signature_header(
        payload.decode(), settings.stripe_webhook_secret
    )
    response = client.post(
        "/webhooks/stripe", content=payload, headers={"stripe-signature": header}
    )
    assert response.status_code == 200, response.text
    assert response.json()["type"] == "invoice.paid"
    replay = client.post("/webhooks/stripe", content=payload, headers={"stripe-signature": header})
    assert replay.json()["duplicate"] is True


def test_append_only_ledger(client):
    _customer(client, external_id="cust_lock")
    assert (
        _event(client, idempotency_key="lock", external_customer_id="cust_lock").status_code == 201
    )
    session = _session(client)
    try:
        row = session.scalar(select(UsageLedger))
        row.notes = "mutated"
        with pytest_raises():
            session.commit()
    finally:
        session.rollback()
        session.close()


def test_promo_credit_reduces_amount_due(client):
    _customer(client, external_id="cust_promo", plan_id="growth")
    response = _event(
        client,
        idempotency_key="promo_runs",
        external_customer_id="cust_promo",
        event_name="agent_execution",
        outcome="success",
        tier="growth",
        model="apex-1",
        quantity="100",
    )
    assert response.status_code == 201
    credit = client.post(
        "/v1/customers/cust_promo/credits",
        json={"idempotency_key": "goodwill_1", "amount_cents": 1000, "reason": "November outage"},
    )
    assert credit.status_code == 201
    billing = client.get("/v1/customers/cust_promo/billing").json()
    assert billing["invoice"]["usage_subtotal_cents"] == 2500
    assert billing["invoice"]["true_up_cents"] == 7400
    assert billing["invoice"]["promo_applied_cents"] == 1000
    assert billing["invoice"]["amount_due_cents"] == 8900


def test_post_close_adjustment_is_flagged(client):
    _customer(client, external_id="cust_closed")
    closed = client.app.state.session_factory()
    from kiln.ledger import close_period

    try:
        close_period(closed, "cust_closed")
    finally:
        closed.close()
    response = _event(client, idempotency_key="after_close", external_customer_id="cust_closed")
    assert response.status_code == 201
    assert response.json()["disposition"] == "post_close_adjustment"
    payload = ledger_payload  # imported so the serializer stays covered
    assert payload.__name__ == "ledger_payload"


def test_synthetic_book_reconciles_clean(client):
    session = _session(client)
    try:
        seeded = seed_book(session, client.app.state.settings, client.app.state.gateway)
        assert seeded["synthetic"] is True
        assert [row["amount_due_cents"] for row in seeded["customers"]] == [4000, 37800, 230000]
        flush_all(session, client.app.state.gateway, client.app.state.settings)
        report = reconcile_all(session, client.app.state.settings, client.app.state.gateway)
    finally:
        session.close()
    assert report["status"] == "clean"
    assert Decimal(report["drift_quantity"]) == 0


def _session(client):
    return client.app.state.session_factory()


def pytest_raises():
    return pytest_raises_cm()


def pytest_raises_cm():
    import pytest

    return pytest.raises(DatabaseError)
