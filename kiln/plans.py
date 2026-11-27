"""Plan config. Prices are snapshotted onto a subscription at creation."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

import yaml

METER_NAMES = ("api_call", "agent_outcome", "agent_failure")
EXTERNAL_EVENTS = ("api_call", "agent_execution")
MODELS = ("apex-mini", "apex-1", "apex-1-pro")


@dataclass(frozen=True)
class Tier:
    up_to: Decimal | None
    unit_amount_decimal: Decimal
    flat_amount_cents: int = 0


@dataclass(frozen=True)
class MeterPrice:
    event_name: str
    display_name: str
    description: str
    billing_scheme: str
    tiers_mode: str | None
    unit_amount_decimal: Decimal | None
    tiers: tuple[Tier, ...]


@dataclass(frozen=True)
class Plan:
    id: str
    name: str
    tagline: str
    currency: str
    minimum_commitment_cents: int
    alert_commit_cents: int
    commit_credit_cents: int
    meters: tuple[MeterPrice, ...]

    def meter(self, event_name: str) -> MeterPrice:
        for item in self.meters:
            if item.event_name == event_name:
                return item
        raise KeyError(event_name)


@dataclass(frozen=True)
class Catalog:
    currency: str
    models: dict[str, str]
    plans: dict[str, Plan]

    def plan(self, plan_id: str) -> Plan:
        try:
            return self.plans[plan_id]
        except KeyError as exc:
            raise KeyError(f"unknown plan {plan_id}") from exc


def _parse_up_to(value: object) -> Decimal | None:
    if value is None or value == "inf":
        return None
    return Decimal(str(value))


def _tier_from_dict(raw: dict) -> Tier:
    return Tier(
        up_to=_parse_up_to(raw.get("up_to")),
        unit_amount_decimal=Decimal(str(raw["unit_amount_decimal"])),
        flat_amount_cents=int(raw.get("flat_amount_cents", 0)),
    )


def _validate_tiers(tiers: tuple[Tier, ...], scheme: str) -> None:
    if scheme == "per_unit":
        return
    if not tiers:
        raise ValueError("tiered price needs tiers")
    previous: Decimal | None = Decimal(0)
    for index, tier in enumerate(tiers):
        last = index == len(tiers) - 1
        if tier.unit_amount_decimal < 0 or tier.flat_amount_cents < 0:
            raise ValueError("tier prices cannot be negative")
        if last:
            if tier.up_to is not None:
                raise ValueError("the last tier must set up_to to inf")
            continue
        if tier.up_to is None:
            raise ValueError("only the last tier may be open-ended")
        if previous is not None and tier.up_to <= previous:
            raise ValueError("tier up_to values must increase")
        previous = tier.up_to


def meter_from_dict(raw: dict) -> MeterPrice:
    scheme = raw["billing_scheme"]
    if scheme not in {"per_unit", "tiered"}:
        raise ValueError(f"unsupported billing_scheme {scheme}")
    tiers_mode = raw.get("tiers_mode")
    tiers = tuple(_tier_from_dict(item) for item in raw.get("tiers", []))
    unit = raw.get("unit_amount_decimal")
    if scheme == "per_unit":
        if unit is None:
            raise ValueError(f"{raw['event_name']} needs unit_amount_decimal")
        if tiers_mode not in {None, "per_unit"}:
            raise ValueError("per_unit prices do not use tiers_mode")
        tiers_mode = None
        tiers = ()
    else:
        if tiers_mode not in {"graduated", "volume"}:
            raise ValueError("tiered prices need tiers_mode graduated or volume")
        _validate_tiers(tiers, scheme)
    return MeterPrice(
        event_name=raw["event_name"],
        display_name=raw["display_name"],
        description=raw.get("description", ""),
        billing_scheme=scheme,
        tiers_mode=tiers_mode,
        unit_amount_decimal=None if unit is None else Decimal(str(unit)),
        tiers=tiers,
    )


def plan_from_dict(raw: dict, currency: str) -> Plan:
    meters = tuple(meter_from_dict(item) for item in raw["meters"])
    names = tuple(meter.event_name for meter in meters)
    if names != METER_NAMES:
        raise ValueError(f"plan {raw['id']} must define meters {METER_NAMES} in that order")
    minimum = int(raw["minimum_commitment_cents"])
    commit = int(raw["alert_commit_cents"])
    credit = int(raw["commit_credit_cents"])
    if min(minimum, commit, credit) < 0:
        raise ValueError("plan money fields cannot be negative")
    return Plan(
        id=raw["id"],
        name=raw["name"],
        tagline=raw.get("tagline", ""),
        currency=currency,
        minimum_commitment_cents=minimum,
        alert_commit_cents=commit,
        commit_credit_cents=credit,
        meters=meters,
    )


def plan_to_dict(plan: Plan) -> dict:
    def tier_dict(tier: Tier) -> dict:
        up_to: object
        if tier.up_to is None:
            up_to = "inf"
        elif tier.up_to == tier.up_to.to_integral_value():
            up_to = int(tier.up_to)
        else:
            up_to = format(tier.up_to, "f")
        return {
            "up_to": up_to,
            "unit_amount_decimal": format(tier.unit_amount_decimal, "f"),
            "flat_amount_cents": tier.flat_amount_cents,
        }

    meters = []
    for meter in plan.meters:
        item: dict = {
            "event_name": meter.event_name,
            "display_name": meter.display_name,
            "description": meter.description,
            "billing_scheme": meter.billing_scheme,
        }
        if meter.billing_scheme == "per_unit":
            item["unit_amount_decimal"] = format(meter.unit_amount_decimal or Decimal(0), "f")
        else:
            item["tiers_mode"] = meter.tiers_mode
            item["tiers"] = [tier_dict(tier) for tier in meter.tiers]
        meters.append(item)
    return {
        "id": plan.id,
        "name": plan.name,
        "tagline": plan.tagline,
        "currency": plan.currency,
        "minimum_commitment_cents": plan.minimum_commitment_cents,
        "alert_commit_cents": plan.alert_commit_cents,
        "commit_credit_cents": plan.commit_credit_cents,
        "meters": meters,
    }


def meter_for(event_name: str, outcome: str | None) -> str:
    if event_name == "api_call":
        if outcome is not None:
            raise ValueError("api_call does not take an outcome")
        return "api_call"
    if event_name == "agent_execution":
        if outcome == "success":
            return "agent_outcome"
        if outcome == "failure":
            return "agent_failure"
        raise ValueError("agent_execution requires outcome success or failure")
    raise ValueError(f"unknown event_name {event_name}")


def load_catalog(path: str) -> Catalog:
    document = yaml.safe_load(Path(path).read_text())
    currency = document.get("currency", "usd")
    models = {item["id"]: item["label"] for item in document["models"]}
    if tuple(models) != MODELS:
        raise ValueError(f"models must be {MODELS}")
    plans = {}
    for raw in document["plans"]:
        plan = plan_from_dict(raw, currency)
        if plan.id in plans:
            raise ValueError(f"duplicate plan {plan.id}")
        plans[plan.id] = plan
    required = {"starter", "growth", "scale"}
    if required - set(plans):
        raise ValueError(f"missing plans {required - set(plans)}")
    return Catalog(currency=currency, models=models, plans=plans)


@lru_cache(maxsize=4)
def cached_catalog(path: str) -> Catalog:
    return load_catalog(path)
