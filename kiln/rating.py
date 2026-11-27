"""Stripe-compatible rating.

unit_amount_decimal is in minor units (cents), same as Stripe's unit_amount_decimal.
Graduated tiers are rounded half-up per tier line, because Stripe invoices one line
per tier. Volume and per-unit prices are one line and round once.
A zero quantity does not charge a tier's flat fee.

See docs/pricing-models.md and https://docs.stripe.com/api/prices/create
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from kiln.money import ratio
from kiln.plans import MeterPrice, Plan, Tier

ZERO = Decimal(0)
ONE_CENT = Decimal(1)


def money_round(amount: Decimal) -> int:
    return int(amount.quantize(ONE_CENT, rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class RatedLine:
    quantity: Decimal
    unit_amount_decimal: Decimal
    flat_amount_cents: int
    amount_cents: int
    included: bool


@dataclass(frozen=True)
class RatedMeter:
    event_name: str
    display_name: str
    description: str
    billing_scheme: str
    tiers_mode: str | None
    quantity: Decimal
    amount_cents: int
    lines: tuple[RatedLine, ...]
    negative: bool = False


@dataclass(frozen=True)
class Allowance:
    event_name: str
    display_name: str
    included: Decimal
    used: Decimal
    remaining: Decimal


@dataclass(frozen=True)
class InvoicePreview:
    lines: tuple[RatedMeter, ...]
    usage_subtotal_cents: int
    minimum_commitment_cents: int
    true_up_cents: int
    promo_applied_cents: int
    amount_due_cents: int
    commit_balance_cents: int
    commit_burn_cents: int
    commit_remaining_cents: int
    commit_cents: int
    commit_ratio: Decimal | None
    alert_code: str | None
    allowances: tuple[Allowance, ...]
    warnings: tuple[str, ...]


def _line(quantity: Decimal, unit: Decimal, flat: int) -> RatedLine:
    amount = money_round(quantity * unit + Decimal(flat))
    return RatedLine(
        quantity=quantity,
        unit_amount_decimal=unit,
        flat_amount_cents=flat,
        amount_cents=amount,
        included=unit == 0 and flat == 0,
    )


def _rate_graduated(quantity: Decimal, tiers: tuple[Tier, ...]) -> tuple[RatedLine, ...]:
    remaining = quantity
    previous = ZERO
    lines: list[RatedLine] = []
    for tier in tiers:
        if tier.up_to is None:
            span = remaining
        else:
            span = tier.up_to - previous
        used = remaining if remaining < span else span
        if used > 0:
            lines.append(_line(used, tier.unit_amount_decimal, tier.flat_amount_cents))
            remaining -= used
        if tier.up_to is not None:
            previous = tier.up_to
        if remaining == 0:
            break
    return tuple(lines)


def _rate_volume(quantity: Decimal, tiers: tuple[Tier, ...]) -> tuple[RatedLine, ...]:
    chosen = tiers[-1]
    for tier in tiers:
        if tier.up_to is None or quantity <= tier.up_to:
            chosen = tier
            break
    return (_line(quantity, chosen.unit_amount_decimal, chosen.flat_amount_cents),)


def rate_meter(quantity: Decimal, meter: MeterPrice) -> RatedMeter:
    if quantity < 0:
        return RatedMeter(
            event_name=meter.event_name,
            display_name=meter.display_name,
            description=meter.description,
            billing_scheme=meter.billing_scheme,
            tiers_mode=meter.tiers_mode,
            quantity=quantity,
            amount_cents=0,
            lines=(),
            negative=True,
        )
    if quantity == 0:
        lines: tuple[RatedLine, ...] = ()
    elif meter.billing_scheme == "per_unit":
        lines = (_line(quantity, meter.unit_amount_decimal or ZERO, 0),)
    elif meter.tiers_mode == "volume":
        lines = _rate_volume(quantity, meter.tiers)
    else:
        lines = _rate_graduated(quantity, meter.tiers)
    return RatedMeter(
        event_name=meter.event_name,
        display_name=meter.display_name,
        description=meter.description,
        billing_scheme=meter.billing_scheme,
        tiers_mode=meter.tiers_mode,
        quantity=quantity,
        amount_cents=sum(line.amount_cents for line in lines),
        lines=lines,
    )


def allowances_for(plan: Plan, quantities: dict[str, Decimal]) -> tuple[Allowance, ...]:
    found: list[Allowance] = []
    for meter in plan.meters:
        if meter.billing_scheme != "tiered" or not meter.tiers:
            continue
        first = meter.tiers[0]
        if first.up_to is None or first.unit_amount_decimal != 0 or first.flat_amount_cents != 0:
            continue
        quantity = quantities.get(meter.event_name, ZERO)
        used = quantity if quantity < first.up_to else first.up_to
        if used < 0:
            used = ZERO
        found.append(
            Allowance(
                event_name=meter.event_name,
                display_name=meter.display_name,
                included=first.up_to,
                used=used,
                remaining=first.up_to - used,
            )
        )
    return tuple(found)


def alert_for(usage_cents: int, commit_cents: int) -> tuple[Decimal | None, str | None]:
    commit_ratio = ratio(usage_cents, commit_cents)
    if commit_ratio is None:
        return None, None
    if commit_ratio >= 1:
        return commit_ratio, "commit_100"
    if commit_ratio >= Decimal("0.8"):
        return commit_ratio, "commit_80"
    return commit_ratio, None


def build_invoice(
    plan: Plan,
    quantities: dict[str, Decimal],
    *,
    promo_balance_cents: int = 0,
    commit_balance_cents: int = 0,
) -> InvoicePreview:
    warnings: list[str] = []
    rated: list[RatedMeter] = []
    for meter in plan.meters:
        quantity = quantities.get(meter.event_name, ZERO)
        line = rate_meter(quantity, meter)
        if line.negative:
            warnings.append(f"{meter.event_name} quantity is negative and was not rated")
        rated.append(line)
    usage = sum(line.amount_cents for line in rated)
    before_promo = usage if usage > plan.minimum_commitment_cents else plan.minimum_commitment_cents
    true_up = before_promo - usage
    promo_applied = min(max(promo_balance_cents, 0), before_promo)
    amount_due = before_promo - promo_applied
    burn = min(max(commit_balance_cents, 0), max(usage, 0))
    remaining = max(commit_balance_cents, 0) - burn
    commit_ratio, alert = alert_for(usage, plan.alert_commit_cents)
    return InvoicePreview(
        lines=tuple(rated),
        usage_subtotal_cents=usage,
        minimum_commitment_cents=plan.minimum_commitment_cents,
        true_up_cents=true_up,
        promo_applied_cents=promo_applied,
        amount_due_cents=amount_due,
        commit_balance_cents=commit_balance_cents,
        commit_burn_cents=burn,
        commit_remaining_cents=remaining,
        commit_cents=plan.alert_commit_cents,
        commit_ratio=commit_ratio,
        alert_code=alert,
        allowances=allowances_for(plan, quantities),
        warnings=tuple(warnings),
    )
