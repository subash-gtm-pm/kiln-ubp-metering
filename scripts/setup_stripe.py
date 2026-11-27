"""Create Stripe Billing Meters, products, and prices from config/plans.yaml.

Mock mode writes the catalog into the local database.
Live mode calls the official Stripe API and refuses any key that is not sk_test_.
"""

from __future__ import annotations

import sys

from sqlalchemy import select

from kiln.config import Settings
from kiln.db import init_db, make_engine, make_session_factory
from kiln.models import StripeResource
from kiln.plans import METER_NAMES, cached_catalog


def upsert(session, key: str, stripe_id: str, payload: dict) -> None:
    row = session.scalar(select(StripeResource).where(StripeResource.resource_key == key))
    if row is None:
        session.add(StripeResource(resource_key=key, stripe_id=stripe_id, payload=payload))
    else:
        row.stripe_id = stripe_id
        row.payload = payload


def provision_mock(session, catalog) -> list[str]:
    lines = ["Mock catalog. Nothing was sent to Stripe."]
    for event_name in METER_NAMES:
        meter_id = f"mtr_mock_{event_name}"
        product_id = f"prod_mock_{event_name}"
        upsert(session, f"meter:{event_name}", meter_id, {"event_name": event_name})
        upsert(session, f"product:{event_name}", product_id, {"event_name": event_name})
        lines.append(f"meter {event_name} -> {meter_id}")
    for plan in catalog.plans.values():
        for meter in plan.meters:
            price_id = f"price_mock_{plan.id}_{meter.event_name}"
            upsert(
                session,
                f"price:{plan.id}:{meter.event_name}",
                price_id,
                {"billing_scheme": meter.billing_scheme, "tiers_mode": meter.tiers_mode},
            )
            lines.append(f"price {plan.id} {meter.event_name} -> {price_id}")
    session.commit()
    return lines


def _price_params(plan, meter, product_id: str, meter_id: str) -> dict:
    params: dict = {
        "product": product_id,
        "currency": plan.currency,
        "metadata": {"kiln_key": f"price:{plan.id}:{meter.event_name}"},
        "recurring": {"interval": "month", "usage_type": "metered", "meter": meter_id},
    }
    if meter.billing_scheme == "per_unit":
        params["billing_scheme"] = "per_unit"
        params["unit_amount_decimal"] = format(meter.unit_amount_decimal, "f")
        return params
    params["billing_scheme"] = "tiered"
    params["tiers_mode"] = meter.tiers_mode
    tiers = []
    for tier in meter.tiers:
        item = {"unit_amount_decimal": format(tier.unit_amount_decimal, "f")}
        if tier.flat_amount_cents:
            item["flat_amount"] = tier.flat_amount_cents
        item["up_to"] = "inf" if tier.up_to is None else int(tier.up_to)
        tiers.append(item)
    params["tiers"] = tiers
    return params


def provision_live(client, session, catalog) -> list[str]:
    lines = ["Creating Stripe test-mode meters, products, and prices."]
    existing_meters = {}
    for meter in client.v1.billing.meters.list(params={"limit": 100}).auto_paging_iter():
        existing_meters[meter.event_name] = meter.id
    meter_ids = {}
    product_ids = {}
    for event_name in METER_NAMES:
        display = next(
            meter.display_name
            for plan in catalog.plans.values()
            for meter in plan.meters
            if meter.event_name == event_name
        )
        meter_id = existing_meters.get(event_name)
        if meter_id is None:
            created = client.v1.billing.meters.create(
                params={
                    "display_name": display,
                    "event_name": event_name,
                    "default_aggregation": {"formula": "sum"},
                    "customer_mapping": {
                        "event_payload_key": "stripe_customer_id",
                        "type": "by_id",
                    },
                    "value_settings": {"event_payload_key": "value"},
                }
            )
            meter_id = created.id
            lines.append(f"created meter {event_name} {meter_id}")
        else:
            lines.append(f"reused meter {event_name} {meter_id}")
        meter_ids[event_name] = meter_id
        upsert(session, f"meter:{event_name}", meter_id, {"event_name": event_name})

        product_key = f"product:{event_name}"
        stored = session.scalar(
            select(StripeResource).where(StripeResource.resource_key == product_key)
        )
        product_id = stored.stripe_id if stored else None
        if product_id is None:
            product = client.v1.products.create(
                params={"name": f"Aperture {display}", "metadata": {"kiln_key": product_key}}
            )
            product_id = product.id
            lines.append(f"created product {product_id}")
        product_ids[event_name] = product_id
        upsert(session, product_key, product_id, {"event_name": event_name})

    for plan in catalog.plans.values():
        for meter in plan.meters:
            price_key = f"price:{plan.id}:{meter.event_name}"
            stored = session.scalar(
                select(StripeResource).where(StripeResource.resource_key == price_key)
            )
            if stored is not None:
                lines.append(f"reused {price_key} {stored.stripe_id}")
                continue
            created = client.v1.prices.create(
                params=_price_params(
                    plan, meter, product_ids[meter.event_name], meter_ids[meter.event_name]
                )
            )
            upsert(session, price_key, created.id, {"plan": plan.id, "meter": meter.event_name})
            lines.append(f"created {price_key} {created.id}")
    session.commit()
    lines.append("Subscription items are not attached automatically. Create a test subscription")
    lines.append("on these metered prices, then set stripe_subscription_id on the Kiln customer.")
    return lines


def main() -> None:
    settings = Settings()
    try:
        settings.validate_runtime()
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    catalog = cached_catalog(settings.resolved_plans_path())
    session = factory()
    try:
        if settings.stripe_mode != "live":
            lines = provision_mock(session, catalog)
        else:
            import stripe

            client = stripe.StripeClient(settings.stripe_api_key)
            lines = provision_live(client, session, catalog)
    finally:
        session.close()
        engine.dispose()
    print("\n".join(lines))


if __name__ == "__main__":
    sys.exit(main())
