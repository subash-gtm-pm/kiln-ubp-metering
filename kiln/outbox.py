"""Outbox worker. Stripe is outside the ledger transaction, so retries are expected."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from kiln.config import Settings
from kiln.errors import AdjustmentExpired, UnknownIdentifier
from kiln.models import Outbox
from kiln.timeutil import utcnow


def flush_outbox(session: Session, gateway, settings: Settings) -> dict:
    rows = session.scalars(
        select(Outbox)
        .where(Outbox.status.in_(("pending", "sending")))
        .order_by(Outbox.id)
        .limit(settings.outbox_batch_limit)
    ).all()
    sent = 0
    deduped = 0
    retried = 0
    held = 0
    failed = 0
    for row in rows:
        try:
            result = gateway.deliver(
                kind=row.kind,
                identifier=row.identifier,
                event_name=row.event_name,
                stripe_customer_id=row.stripe_customer_id,
                value=row.value,
                timestamp=row.event_timestamp,
            )
        except UnknownIdentifier as exc:
            row.attempts += 1
            row.last_error = str(exc)[:400]
            row.status = "failed" if row.attempts >= settings.outbox_max_attempts else "pending"
            retried += 1
            continue
        except AdjustmentExpired as exc:
            row.status = "held_expired"
            row.last_error = str(exc)[:400]
            held += 1
            continue
        except Exception as exc:
            row.attempts += 1
            row.last_error = f"{type(exc).__name__}: {exc}"[:400]
            row.status = "failed" if row.attempts >= settings.outbox_max_attempts else "pending"
            failed += 1
            continue
        row.status = "sent"
        row.sent_at = utcnow()
        row.deduped = result.deduped
        row.last_error = ""
        sent += 1
        if result.deduped:
            deduped += 1
    session.commit()
    remaining = session.scalar(
        select(func.count()).select_from(Outbox).where(Outbox.status.in_(("pending", "sending")))
    )
    return {
        "processed": len(rows),
        "sent": sent,
        "deduped": deduped,
        "retried": retried,
        "held_expired": held,
        "failed": failed,
        "remaining": int(remaining or 0),
    }


def flush_all(session: Session, gateway, settings: Settings) -> dict:
    totals = {
        "processed": 0,
        "sent": 0,
        "deduped": 0,
        "retried": 0,
        "held_expired": 0,
        "failed": 0,
        "remaining": 0,
    }
    for _ in range(100):
        stats = flush_outbox(session, gateway, settings)
        for key in ("processed", "sent", "deduped", "retried", "held_expired", "failed"):
            totals[key] += stats[key]
        totals["remaining"] = stats["remaining"]
        if stats["remaining"] == 0 or stats["processed"] == 0:
            break
        if stats["sent"] == 0 and stats["held_expired"] == 0:
            break
    return totals
