"""Runtime settings. Environment variables use the KILN_ prefix."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[1]


def default_plans_path() -> str:
    return str(REPO_ROOT / "config" / "plans.yaml")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="KILN_",
        env_file=".env",
        extra="ignore",
    )

    database_url: str = "sqlite:///./data/kiln.db"
    stripe_mode: str = "mock"
    stripe_api_key: str = ""
    stripe_webhook_secret: str = "whsec_dev_change_me"
    late_after_hours: int = 2
    grace_hours: int = 72
    stripe_past_days: int = 35
    stripe_future_seconds: int = 300
    adjustment_window_hours: int = 24
    outbox_poll_seconds: float = 2
    outbox_batch_limit: int = 200
    outbox_max_attempts: int = 8
    plans_path: str = ""
    log_level: str = "info"

    def resolved_plans_path(self) -> str:
        return self.plans_path or default_plans_path()

    def validate_runtime(self) -> None:
        if self.stripe_mode not in {"mock", "live"}:
            raise ValueError("KILN_STRIPE_MODE must be mock or live")
        if self.stripe_mode == "live":
            if not self.stripe_api_key.startswith("sk_test_"):
                raise ValueError(
                    "Live mode only accepts a Stripe test key (sk_test_). "
                    "Kiln will not start with a live secret key."
                )
            if not self.stripe_webhook_secret.startswith("whsec_"):
                raise ValueError("KILN_STRIPE_WEBHOOK_SECRET must start with whsec_")
