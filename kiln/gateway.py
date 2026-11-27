"""Stripe Billing Meters gateway.

Live mode calls stripe-python (test keys only). Mock mode stores meter events in
the same database so demo, tests, and CI never need a Stripe account. The mock
enforces the same identifier dedupe and 24-hour cancellation window.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from kiln.config import Settings
from kiln.errors import AdjustmentExpired, UnknownIdentifier
from kiln.models import MockMeterEvent
from kiln.timeutil import utcnow


@dataclass(frozen=True)
class DeliveryResult:
    deduped: bool
    stripe_id: str | None = None


class MockGateway:
    def __init__(self, session_factory: sessionmaker[Session], settings: Settings) -> None:
        self.session_factory = session_factory
        self.settings = settings

    def deliver(
        self,
        *,
        kind: str,
        identifier: str,
        event_name: str,
        stripe_customer_id: str,
        value: Decimal | None,
        timestamp: int,
    ) -> DeliveryResult:
        if kind == "meter_event":
            return self._create_event(
                identifier=identifier,
                event_name=event_name,
                stripe_customer_id=stripe_customer_id,
                value=value if value is not None else Decimal(0),
                timestamp=timestamp,
            )
        if kind == "adjustment":
            return self._cancel(identifier=identifier, event_name=event_name)
        raise ValueError(f"unknown outbox kind {kind}")

    def _create_event(
        self,
        *,
        identifier: str,
        event_name: str,
        stripe_customer_id: str,
        value: Decimal,
        timestamp: int,
    ) -> DeliveryResult:
        session = self.session_factory()
        try:
            existing = session.scalar(
                select(MockMeterEvent).where(MockMeterEvent.identifier == identifier)
            )
            if existing is not None:
                return DeliveryResult(deduped=True, stripe_id=f"mbev_mock_{existing.id}")
            row = MockMeterEvent(
                identifier=identifier,
                event_name=event_name,
                stripe_customer_id=stripe_customer_id,
                value=value,
                event_timestamp=timestamp,
                cancelled=False,
                received_at=utcnow(),
                payload={
                    "stripe_customer_id": stripe_customer_id,
                    "value": format(value, "f"),
                },
            )
            session.add(row)
            session.commit()
            return DeliveryResult(deduped=False, stripe_id=f"mbev_mock_{row.id}")
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _cancel(self, *, identifier: str, event_name: str) -> DeliveryResult:
        session = self.session_factory()
        try:
            existing = session.scalar(
                select(MockMeterEvent).where(
                    MockMeterEvent.identifier == identifier,
                    MockMeterEvent.event_name == event_name,
                )
            )
            if existing is None:
                raise UnknownIdentifier(
                    f"no meter event {identifier} for {event_name} yet; the outbox will retry"
                )
            if existing.cancelled:
                return DeliveryResult(deduped=True, stripe_id=f"mbev_mock_{existing.id}")
            window = timedelta(hours=self.settings.adjustment_window_hours)
            if existing.received_at < utcnow() - window:
                raise AdjustmentExpired(
                    "Stripe only cancels a meter event within 24 hours of receiving it. "
                    "Issue a credit note for this correction."
                )
            existing.cancelled = True
            session.commit()
            return DeliveryResult(deduped=False, stripe_id=f"mbev_mock_{existing.id}")
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def summaries(self, stripe_customer_id: str, start: int, end: int) -> dict[str, Decimal]:
        session = self.session_factory()
        try:
            rows = session.scalars(
                select(MockMeterEvent).where(
                    MockMeterEvent.stripe_customer_id == stripe_customer_id,
                    MockMeterEvent.event_timestamp >= start,
                    MockMeterEvent.event_timestamp < end,
                    MockMeterEvent.cancelled.is_(False),
                )
            ).all()
        finally:
            session.close()
        totals: dict[str, Decimal] = {}
        for row in rows:
            totals[row.event_name] = totals.get(row.event_name, Decimal(0)) + row.value
        return totals

    def invoice_preview(
        self, stripe_customer_id: str, stripe_subscription_id: str | None
    ) -> dict | None:
        del stripe_customer_id, stripe_subscription_id
        return None

    def ensure_customer(self, *, external_id: str, name: str, email: str) -> str:
        del name, email
        return f"cus_mock_{external_id}"


class LiveGateway:
    """Official stripe-python client. Test mode only; Settings refuses sk_live keys."""

    def __init__(self, settings: Settings) -> None:
        if not settings.stripe_api_key.startswith("sk_test_"):
            raise ValueError("LiveGateway requires an sk_test_ key")
        self.settings = settings
        import stripe

        self.stripe = stripe
        self.client = stripe.StripeClient(settings.stripe_api_key)

    def deliver(
        self,
        *,
        kind: str,
        identifier: str,
        event_name: str,
        stripe_customer_id: str,
        value: Decimal | None,
        timestamp: int,
    ) -> DeliveryResult:
        try:
            if kind == "meter_event":
                event = self.client.v1.billing.meter_events.create(
                    params={
                        "event_name": event_name,
                        "identifier": identifier,
                        "timestamp": timestamp,
                        "payload": {
                            "stripe_customer_id": stripe_customer_id,
                            "value": format(value if value is not None else Decimal(0), "f"),
                        },
                    },
                    options={"idempotency_key": identifier},
                )
                return DeliveryResult(
                    deduped=False, stripe_id=getattr(event, "identifier", identifier)
                )
            if kind == "adjustment":
                adjustment = self.client.v1.billing.meter_event_adjustments.create(
                    params={
                        "type": "cancel",
                        "event_name": event_name,
                        "cancel": {"identifier": identifier},
                    },
                    options={"idempotency_key": f"adj.{identifier}"[:255]},
                )
                return DeliveryResult(
                    deduped=False, stripe_id=getattr(adjustment, "identifier", identifier)
                )
            raise ValueError(f"unknown outbox kind {kind}")
        except self.stripe.InvalidRequestError as exc:
            text = str(exc).lower()
            code = (exc.code or "").lower()
            if code == "resource_already_exists" or ("identifier" in text and "already" in text):
                return DeliveryResult(deduped=True, stripe_id=identifier)
            if "24 hour" in text or "24-hour" in text:
                raise AdjustmentExpired(str(exc)) from exc
            if code == "resource_missing" or "no meter event" in text:
                raise UnknownIdentifier(str(exc)) from exc
            raise

    def summaries(self, stripe_customer_id: str, start: int, end: int) -> dict[str, Decimal]:
        totals: dict[str, Decimal] = {}
        meters = self.client.v1.billing.meters.list(params={"limit": 100})
        for meter in meters.auto_paging_iter():
            page = self.client.v1.billing.meters.event_summaries.list(
                meter.id,
                params={
                    "customer": stripe_customer_id,
                    "start_time": start,
                    "end_time": end,
                    "limit": 100,
                },
            )
            amount = Decimal(0)
            for summary in page.auto_paging_iter():
                amount += Decimal(str(summary.aggregated_value))
            if amount != 0:
                totals[meter.event_name] = amount
        return totals

    def invoice_preview(
        self, stripe_customer_id: str, stripe_subscription_id: str | None
    ) -> dict | None:
        if not stripe_subscription_id:
            return None
        try:
            preview = self.client.v1.invoices.create_preview(
                params={
                    "customer": stripe_customer_id,
                    "subscription": stripe_subscription_id,
                }
            )
        except self.stripe.StripeError as exc:
            return {"error": str(exc)}
        return {
            "id": getattr(preview, "id", None) or "upcoming",
            "amount_due_cents": int(preview.amount_due or 0),
            "subtotal_cents": int(preview.subtotal or 0),
            "currency": preview.currency,
        }

    def ensure_customer(self, *, external_id: str, name: str, email: str) -> str:
        created = self.client.v1.customers.create(
            params={
                "name": name,
                "email": email,
                "metadata": {"kiln_external_id": external_id, "synthetic": "false"},
            },
            options={"idempotency_key": f"kiln-customer-{external_id}"},
        )
        return created.id


def build_gateway(settings: Settings, session_factory: sessionmaker[Session]):
    if settings.stripe_mode == "live":
        return LiveGateway(settings)
    return MockGateway(session_factory, settings)
