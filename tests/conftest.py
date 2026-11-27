from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kiln.api import create_app
from kiln.config import Settings

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{tmp_path}/kiln.db",
        stripe_mode="mock",
        stripe_api_key="",
        stripe_webhook_secret="whsec_test_secret",
        outbox_poll_seconds=0,
        plans_path=str(REPO / "config" / "plans.yaml"),
        late_after_hours=2,
        grace_hours=72,
        stripe_past_days=35,
        adjustment_window_hours=24,
    )


@pytest.fixture
def client(settings):
    application = create_app(settings)
    with TestClient(application) as test_client:
        yield test_client
