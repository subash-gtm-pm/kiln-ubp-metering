"""Stripe's documented tier rules, and the Aperture price book."""

from decimal import Decimal

from kiln.plans import Tier, cached_catalog, load_catalog
from kiln.rating import build_invoice, rate_meter
from kiln.story import STORY


def _catalog():
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "config" / "plans.yaml"
    return load_catalog(str(path))


def _graduated(tiers, quantity):
    from kiln.plans import MeterPrice

    meter = MeterPrice(
        event_name="seats",
        display_name="Seats",
        description="",
        billing_scheme="tiered",
        tiers_mode="graduated",
        unit_amount_decimal=None,
        tiers=tuple(tiers),
    )
    return rate_meter(Decimal(quantity), meter)


def _volume(tiers, quantity):
    from kiln.plans import MeterPrice

    meter = MeterPrice(
        event_name="seats",
        display_name="Seats",
        description="",
        billing_scheme="tiered",
        tiers_mode="volume",
        unit_amount_decimal=None,
        tiers=tuple(tiers),
    )
    return rate_meter(Decimal(quantity), meter)


TIERS = (
    Tier(Decimal(10), Decimal(50), 0),
    Tier(Decimal(20), Decimal(40), 100),
    Tier(None, Decimal(30), 0),
)


def test_graduated_tiers_sum_each_band():
    # 10 * 50 + (10 * 40 + 100 flat) + 5 * 30 = 1150 cents.
    rated = _graduated(TIERS, 25)
    assert rated.amount_cents == 1150
    assert [line.amount_cents for line in rated.lines] == [500, 500, 150]


def test_volume_uses_the_tier_the_total_lands_in():
    assert _volume(TIERS, 10).amount_cents == 500
    assert _volume(TIERS, 15).amount_cents == 700
    assert _volume(TIERS, 25).amount_cents == 750


def test_zero_quantity_does_not_charge_flat_amount():
    assert _volume(TIERS, 0).amount_cents == 0
    assert _graduated(TIERS, 0).lines == ()


def test_half_up_rounds_each_graduated_line():
    # 0.5 + 0.5 rounds to 1 + 1, not to a single rounded 1.
    tiers = (Tier(Decimal(1), Decimal("0.5"), 0), Tier(None, Decimal("0.5"), 0))
    assert _graduated(tiers, 2).amount_cents == 2


def test_half_up_boundaries():
    from kiln.plans import MeterPrice

    meter = MeterPrice(
        event_name="units",
        display_name="Units",
        description="",
        billing_scheme="per_unit",
        tiers_mode=None,
        unit_amount_decimal=Decimal("0.5"),
        tiers=(),
    )
    assert rate_meter(Decimal(1), meter).amount_cents == 1
    assert rate_meter(Decimal("0.4") and Decimal(1), meter).amount_cents == 1
    cheap = MeterPrice(
        event_name="units",
        display_name="Units",
        description="",
        billing_scheme="per_unit",
        tiers_mode=None,
        unit_amount_decimal=Decimal("0.4"),
        tiers=(),
    )
    assert rate_meter(Decimal(1), cheap).amount_cents == 0
    three = MeterPrice(
        event_name="units",
        display_name="Units",
        description="",
        billing_scheme="per_unit",
        tiers_mode=None,
        unit_amount_decimal=Decimal("0.5"),
        tiers=(),
    )
    assert rate_meter(Decimal(3), three).amount_cents == 2


def test_exact_boundary_stays_in_the_lower_tier():
    assert _volume(TIERS, 10).lines[0].unit_amount_decimal == Decimal(50)
    assert _volume(TIERS, 11).lines[0].unit_amount_decimal == Decimal(40)


def test_portfolio_story_prices():
    catalog = _catalog()
    for story in STORY:
        plan = catalog.plan(story.plan_id)
        commit = plan.commit_credit_cents
        preview = build_invoice(
            plan,
            story.quantities,
            promo_balance_cents=0,
            commit_balance_cents=commit,
        )
        assert preview.usage_subtotal_cents == story.usage_cents
        assert preview.amount_due_cents == story.amount_due_cents
        assert preview.alert_code == story.alert


def test_minimum_true_up_and_promo_credit():
    catalog = _catalog()
    plan = catalog.plan("growth")
    # 100 successful runs * $0.25 = $25, under the $99 minimum.
    preview = build_invoice(
        plan,
        {"api_call": Decimal(0), "agent_outcome": Decimal(100), "agent_failure": Decimal(0)},
        promo_balance_cents=1000,
        commit_balance_cents=0,
    )
    assert preview.usage_subtotal_cents == 2500
    assert preview.true_up_cents == 7400
    assert preview.promo_applied_cents == 1000
    assert preview.amount_due_cents == 8900


def test_scale_commit_burn_down_display():
    catalog = _catalog()
    plan = catalog.plan("scale")
    under = build_invoice(
        plan,
        {"api_call": Decimal(0), "agent_outcome": Decimal(1000), "agent_failure": Decimal(0)},
        commit_balance_cents=200000,
    )
    # 1000 * $0.80 = $800, under the $2,000 commit.
    assert under.usage_subtotal_cents == 80000
    assert under.amount_due_cents == 200000
    assert under.commit_burn_cents == 80000
    assert under.commit_remaining_cents == 120000
    assert under.alert_code == "commit_80" or under.usage_subtotal_cents / 200000 == 0.4
    # 80000/200000 = 0.4, so no 80% alert. The assertion above is sloppy if the first
    # clause short-circuits on a wrong alert. Lock it:
    assert under.alert_code is None


def test_over_commit_does_not_also_charge_the_minimum():
    catalog = _catalog()
    plan = catalog.plan("scale")
    preview = build_invoice(
        plan,
        {"agent_outcome": Decimal(4000)},
        commit_balance_cents=200000,
    )
    assert preview.usage_subtotal_cents == 230000
    assert preview.true_up_cents == 0
    assert preview.amount_due_cents == 230000
    assert preview.commit_remaining_cents == 0
    assert preview.alert_code == "commit_100"


def test_catalog_round_trip_cache():
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "config" / "plans.yaml"
    assert cached_catalog(str(path)).plan("growth").name == "Growth"
