"""Application configuration, loaded from environment variables (and an optional backend/.env).

Mock and live modes are explicitly separated:
  * APP_MODE=mock (default) - all integrations are deterministic mock clients, data lives in
    data/fba_mock.db and every record is labelled data_source="mock".
  * APP_MODE=live - real SP-API / Ads API clients. There is NO fallback to mock data.

Live account mutations need three separate switches (see app/safety.py).
"""

from __future__ import annotations

from enum import Enum
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent

# The exact phrase LIVE_MUTATIONS_ACK must contain before any live write is attempted.
LIVE_MUTATIONS_ACK_PHRASE = "I_UNDERSTAND_THIS_CHANGES_THE_LIVE_AMAZON_ACCOUNT"

# Domains that can change the seller account. Each must be individually allow-listed in live mode.
MUTATION_SCOPES = frozenset({"pricing", "ppc", "listings", "inventory"})


class AppMode(str, Enum):
    MOCK = "mock"
    LIVE = "live"


class Environment(str, Enum):
    """Deployment environment. Independent of APP_MODE (which picks mock vs live data)."""

    DEVELOPMENT = "development"  # local only, plain http on 127.0.0.1
    PRODUCTION = "production"    # hosted behind HTTPS: secure cookies forced, API docs off


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Mode -------------------------------------------------------------------------------
    app_mode: AppMode = AppMode.MOCK

    # --- Storage & logging ------------------------------------------------------------------
    database_url: str | None = None  # default: sqlite file per mode under data_dir
    data_dir: Path = BACKEND_DIR / "data"
    log_dir: Path = BACKEND_DIR / "logs"
    log_level: str = "INFO"

    # --- API --------------------------------------------------------------------------------
    environment: Environment = Environment.DEVELOPMENT
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    api_docs_enabled: bool | None = None  # None -> on in development, off in production

    # --- Authentication ---------------------------------------------------------------------
    session_idle_minutes: int = Field(default=30, ge=5, le=720)
    session_max_hours: int = Field(default=8, ge=1, le=72)
    session_cookie_secure: bool | None = None  # None -> True in production, False in development
    login_max_failures: int = Field(default=5, ge=3, le=20)
    login_window_minutes: int = Field(default=15, ge=1, le=1440)
    login_lockout_minutes: int = Field(default=15, ge=1, le=1440)
    password_min_length: int = Field(default=12, ge=12, le=128)

    # --- Live mutation safety (all three required, live mode only) --------------------------
    live_mutations_enabled: bool = False
    live_mutations_ack: str = ""
    live_mutation_scopes: str = ""  # comma separated subset of MUTATION_SCOPES

    # --- Business guardrails ----------------------------------------------------------------
    price_max_change_pct: float = Field(default=10.0, gt=0, le=50)
    inventory_lead_time_days: int = Field(default=30, ge=1)
    inventory_safety_days: int = Field(default=14, ge=0)
    inventory_target_cover_days: int = Field(default=60, ge=1)
    inventory_overstock_days: int = Field(default=150, ge=1)

    # --- Jobs -------------------------------------------------------------------------------
    job_max_attempts: int = Field(default=3, ge=1, le=10)
    job_retry_base_seconds: float = Field(default=2.0, ge=0)
    job_lock_ttl_seconds: int = Field(default=900, ge=30)

    # --- Notifications ----------------------------------------------------------------------
    notify_webhook_url: SecretStr | None = None

    # --- Mock mode --------------------------------------------------------------------------
    mock_seed: int = 42
    mock_auto_seed: bool = True  # populate the mock DB on API startup if it is empty

    # --- Amazon Selling Partner API (live mode) --------------------------------------------
    sp_api_lwa_client_id: SecretStr | None = None
    sp_api_lwa_client_secret: SecretStr | None = None
    sp_api_refresh_token: SecretStr | None = None
    sp_api_region: str = "na"
    sp_api_marketplace_id: str = "ATVPDKIKX0DER"  # amazon.com (USA)
    sp_api_seller_id: str | None = None

    # --- Amazon Advertising API (live mode) -------------------------------------------------
    ads_api_client_id: SecretStr | None = None
    ads_api_client_secret: SecretStr | None = None
    ads_api_refresh_token: SecretStr | None = None
    ads_api_profile_id: str | None = None
    ads_api_region: str = "na"

    @model_validator(mode="after")
    def _validate(self) -> "Settings":
        unknown = self.live_mutation_scope_set - MUTATION_SCOPES
        if unknown:
            raise ValueError(
                f"LIVE_MUTATION_SCOPES contains unknown scopes {sorted(unknown)}; "
                f"allowed: {sorted(MUTATION_SCOPES)}"
            )
        if self.environment is Environment.PRODUCTION:
            if self.session_cookie_secure is False:
                raise ValueError("SESSION_COOKIE_SECURE=false is not allowed in production")
            if any(o.startswith("http://") for o in self.cors_origin_list):
                raise ValueError("CORS_ORIGINS must all be https:// in production")
        db_name = self.resolved_database_url.rsplit("/", 1)[-1].lower()
        if self.app_mode is AppMode.LIVE and "mock" in db_name:
            raise ValueError("APP_MODE=live must not point DATABASE_URL at a mock database")
        return self

    # --- Derived ----------------------------------------------------------------------------
    @property
    def is_mock(self) -> bool:
        return self.app_mode is AppMode.MOCK

    @property
    def data_source(self) -> str:
        """Label stamped on every stored record."""
        return self.app_mode.value

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        db_file = (self.data_dir / f"fba_{self.app_mode.value}.db").resolve()
        return f"sqlite:///{db_file.as_posix()}"

    @property
    def live_mutation_scope_set(self) -> set[str]:
        return {s.strip().lower() for s in self.live_mutation_scopes.split(",") if s.strip()}

    @property
    def live_mutations_armed(self) -> bool:
        return (
            self.app_mode is AppMode.LIVE
            and self.live_mutations_enabled
            and self.live_mutations_ack == LIVE_MUTATIONS_ACK_PHRASE
        )

    @property
    def is_production(self) -> bool:
        return self.environment is Environment.PRODUCTION

    @property
    def cookie_secure(self) -> bool:
        return self.is_production if self.session_cookie_secure is None else self.session_cookie_secure

    @property
    def session_cookie_name(self) -> str:
        # The __Host- prefix makes browsers insist on Secure, Path=/ and no Domain attribute.
        return "__Host-fba_session" if self.cookie_secure else "fba_session"

    @property
    def docs_enabled(self) -> bool:
        return (not self.is_production) if self.api_docs_enabled is None else self.api_docs_enabled

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def mock_state_path(self) -> Path:
        return self.data_dir / "mock_marketplace_state.json"

    def public_summary(self) -> dict:
        """Non-secret configuration summary for the status endpoint. Never includes secrets."""
        return {
            "app_mode": self.app_mode.value,
            "environment": self.environment.value,
            "live_mutations_enabled": self.live_mutations_enabled,
            "live_mutations_armed": self.live_mutations_armed,
            "live_mutation_scopes": sorted(self.live_mutation_scope_set),
            "price_max_change_pct": self.price_max_change_pct,
            "sp_api_configured": all(
                [self.sp_api_lwa_client_id, self.sp_api_lwa_client_secret, self.sp_api_refresh_token]
            ),
            "ads_api_configured": all(
                [self.ads_api_client_id, self.ads_api_client_secret, self.ads_api_refresh_token,
                 self.ads_api_profile_id]
            ),
            "marketplace_id": self.sp_api_marketplace_id,
            "notifications_webhook_configured": self.notify_webhook_url is not None,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
