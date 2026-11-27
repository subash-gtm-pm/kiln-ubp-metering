"""Synthetic book of business. Figures here are locked by tests/test_rating.py."""

from dataclasses import dataclass
from decimal import Decimal

# Stable generator seed so a reset demo reprints the same shape of traffic.
SYNTHETIC_SEED = 20261127


@dataclass(frozen=True)
class StoryCustomer:
    external_id: str
    name: str
    email: str
    segment: str
    city: str
    plan_id: str
    quantities: dict[str, Decimal]
    usage_cents: int
    amount_due_cents: int
    alert: str | None


def _q(**values: int) -> dict[str, Decimal]:
    return {key: Decimal(amount) for key, amount in values.items()}


STORY: tuple[StoryCustomer, ...] = (
    StoryCustomer(
        external_id="cust_northwind",
        name="Northwind Robotics",
        email="ap@northwind.example",
        segment="Industrial automation",
        city="Chicago",
        plan_id="starter",
        quantities=_q(api_call=15000, agent_outcome=150, agent_failure=30),
        usage_cents=4000,
        amount_due_cents=4000,
        alert=None,
    ),
    StoryCustomer(
        external_id="cust_helios",
        name="Helios Clinics",
        email="finance@helios.example",
        segment="Outpatient network",
        city="Phoenix",
        plan_id="growth",
        quantities=_q(api_call=78000, agent_outcome=1200, agent_failure=200),
        usage_cents=37800,
        amount_due_cents=37800,
        alert="commit_80",
    ),
    StoryCustomer(
        external_id="cust_lumen",
        name="Lumen Freight",
        email="billing@lumen.example",
        segment="Logistics",
        city="Savannah",
        plan_id="scale",
        quantities=_q(api_call=20000, agent_outcome=4000, agent_failure=400),
        usage_cents=230000,
        amount_due_cents=230000,
        alert="commit_100",
    ),
)

STORY_BY_ID = {item.external_id: item for item in STORY}
