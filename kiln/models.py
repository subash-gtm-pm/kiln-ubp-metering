"""SQLAlchemy models.

usage_ledger and credit_ledger are append-only. Database triggers reject
UPDATE and DELETE. Corrections are new rows.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator


class DecimalStr(TypeDecorator[Decimal]):
    """Exact decimal storage. SQLite SUM() would coerce a numeric column to float."""

    impl = String(40)
    cache_ok = True

    def process_bind_param(self, value: Decimal | str | None, dialect: object) -> str | None:
        if value is None:
            return None
        return format(Decimal(value), "f")

    def process_result_value(self, value: str | None, dialect: object) -> Decimal | None:
        if value is None:
            return None
        return Decimal(value)


class Base(DeclarativeBase):
    pass


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(primary_key=True)
    external_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(200))
    segment: Mapped[str] = mapped_column(String(120), default="")
    city: Mapped[str] = mapped_column(String(120), default="")
    cohort: Mapped[str] = mapped_column(String(20), default="live", index=True)
    plan_id: Mapped[str] = mapped_column(String(40))
    stripe_customer_id: Mapped[str] = mapped_column(String(80), unique=True)
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False)
    alert_code: Mapped[str] = mapped_column(String(40), default="")
    usage_cents: Mapped[int] = mapped_column(Integer, default=0)
    amount_due_cents: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime)

    subscription: Mapped["Subscription | None"] = relationship(
        back_populates="customer", uselist=False
    )


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), unique=True)
    plan_id: Mapped[str] = mapped_column(String(40))
    plan_snapshot: Mapped[dict] = mapped_column(JSON)
    stripe_subscription_id: Mapped[str] = mapped_column(String(80), default="")
    status: Mapped[str] = mapped_column(String(20), default="active")
    period_start: Mapped[datetime] = mapped_column(DateTime)
    period_end: Mapped[datetime] = mapped_column(DateTime)

    customer: Mapped[Customer] = relationship(back_populates="subscription")


class UsageLedger(Base):
    __tablename__ = "usage_ledger"
    __table_args__ = (
        Index("ix_usage_customer_occurred", "customer_id", "occurred_at"),
        Index("ix_usage_customer_ingested", "customer_id", "ingested_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(120), unique=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    subscription_id: Mapped[int] = mapped_column(ForeignKey("subscriptions.id"))
    event_name: Mapped[str] = mapped_column(String(40))
    meter_name: Mapped[str] = mapped_column(String(40))
    occurred_at: Mapped[datetime] = mapped_column(DateTime)
    ingested_at: Mapped[datetime] = mapped_column(DateTime)
    quantity: Mapped[Decimal] = mapped_column(DecimalStr())
    dimensions: Mapped[dict] = mapped_column(JSON)
    origin: Mapped[str] = mapped_column(String(20))
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False)
    late: Mapped[bool] = mapped_column(Boolean, default=False)
    within_grace: Mapped[bool] = mapped_column(Boolean, default=True)
    disposition: Mapped[str] = mapped_column(String(40))
    corrects_ledger_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    correction_mode: Mapped[str] = mapped_column(String(20), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    response_json: Mapped[str] = mapped_column(Text, default="")


class Outbox(Base):
    __tablename__ = "outbox"
    __table_args__ = (Index("ix_outbox_status_id", "status", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int] = mapped_column(ForeignKey("usage_ledger.id"))
    kind: Mapped[str] = mapped_column(String(20))
    identifier: Mapped[str] = mapped_column(String(120), index=True)
    event_name: Mapped[str] = mapped_column(String(40))
    stripe_customer_id: Mapped[str] = mapped_column(String(80))
    value: Mapped[Decimal | None] = mapped_column(DecimalStr(), nullable=True)
    event_timestamp: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(30), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    deduped: Mapped[bool] = mapped_column(Boolean, default=False)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CreditLedger(Base):
    __tablename__ = "credit_ledger"

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    kind: Mapped[str] = mapped_column(String(30))
    amount_cents: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(Text, default="")
    period_start: Mapped[datetime] = mapped_column(DateTime)
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class InvoiceRecord(Base):
    __tablename__ = "invoices"

    id: Mapped[int] = mapped_column(primary_key=True)
    stripe_event_id: Mapped[str] = mapped_column(String(120), unique=True)
    stripe_invoice_id: Mapped[str] = mapped_column(String(80), default="")
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"), nullable=True)
    event_type: Mapped[str] = mapped_column(String(80))
    amount_due_cents: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(30), default="")
    period_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    payload: Mapped[dict] = mapped_column(JSON)
    received_at: Mapped[datetime] = mapped_column(DateTime)


class PeriodClosure(Base):
    __tablename__ = "period_closures"
    __table_args__ = (UniqueConstraint("customer_id", "period_start", name="uq_period_close"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    period_start: Mapped[datetime] = mapped_column(DateTime)
    period_end: Mapped[datetime] = mapped_column(DateTime)
    closed_at: Mapped[datetime] = mapped_column(DateTime)


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    finished_at: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(40))
    drift_quantity: Mapped[str] = mapped_column(String(40), default="0")
    report: Mapped[dict] = mapped_column(JSON)


class AlertFiring(Base):
    __tablename__ = "alert_firings"
    __table_args__ = (UniqueConstraint("customer_id", "period_start", "code", name="uq_alert"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"))
    period_start: Mapped[datetime] = mapped_column(DateTime)
    code: Mapped[str] = mapped_column(String(40))
    ratio: Mapped[str] = mapped_column(String(20))
    fired_at: Mapped[datetime] = mapped_column(DateTime)


class StripeResource(Base):
    __tablename__ = "stripe_resources"

    id: Mapped[int] = mapped_column(primary_key=True)
    resource_key: Mapped[str] = mapped_column(String(160), unique=True)
    stripe_id: Mapped[str] = mapped_column(String(120))
    payload: Mapped[dict] = mapped_column(JSON)


class MockMeterEvent(Base):
    """Offline stand-in for Stripe Billing Meter events. Not used in live mode."""

    __tablename__ = "mock_meter_events"
    __table_args__ = (
        Index("ix_mock_meter_window", "stripe_customer_id", "event_name", "event_timestamp"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    identifier: Mapped[str] = mapped_column(String(120), unique=True)
    event_name: Mapped[str] = mapped_column(String(40))
    stripe_customer_id: Mapped[str] = mapped_column(String(80))
    value: Mapped[Decimal] = mapped_column(DecimalStr())
    event_timestamp: Mapped[int] = mapped_column(Integer)
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)
    received_at: Mapped[datetime] = mapped_column(DateTime)
    payload: Mapped[dict] = mapped_column(JSON)
