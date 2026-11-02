"""Application configuration, loaded from environment variables (and an optional backend/.env).

Mock and live modes are explicitly separated:
  * APP_MODE=mock (default) - all integrations are deterministic mock clients, data lives in
    data/fba_mock.db and every record is labelled data_source="mock".
  * APP_MODE=live - real SP-API / Ads API clients. There is NO fallback to mock data.

Live account mutations need three separate switches (see app/safety.py).
"""

from __future__ import annotations

import re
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


# Present only in the demo Docker image (see Dockerfile). Its existence forces the mock lock.
MOCK_LOCK_FILE = BACKEND_DIR / "MOCK_LOCK"
AMAZON_CREDENTIAL_FIELDS = (
    "sp_api_lwa_client_id", "sp_api_lwa_client_secret", "sp_api_refresh_token",
    "sp_api_seller_id", "ads_api_client_id", "ads_api_client_secret", "ads_api_refresh_token",
    "ads_api_profile_id", "agent_central_api_key")

SP_API_REGIONS = {"na": "https://sellingpartnerapi-na.amazon.com",
                  "eu": "https://sellingpartnerapi-eu.amazon.com",
                  "fe": "https://sellingpartnerapi-fe.amazon.com"}
SP_API_HOST_RE = re.compile(r"^https://(sandbox\.)?sellingpartnerapi-(na|eu|fe)\.amazon\.com/?$")


class AppMode(str, Enum):
    MOCK = "mock"
    LIVE = "live"


class AmazonProvider(str, Enum):
    """Which service live mode reads Amazon data through (ignored in mock mode)."""

    SP_API = "sp_api"                  # Amazon's Selling Partner API directly
    AGENT_CENTRAL = "agent_central"    # Agent Central's read-only REST API (no writes at all)


class Environment(str, Enum):
    """Deployment environment. Independent of APP_MODE (which picks mock vs live data)."""

    DEVELOPMENT = "development"  # local only, plain http on 127.0.0.1
    PRODUCTION = "production"    # hosted behind HTTPS: secure cookies forced, API docs off


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # A refused configuration must not echo its values (e.g. an Amazon token) into the
        # startup error and the platform logs: keep the message, drop the input.
        hide_input_in_errors=True,
    )

    # --- Mode -------------------------------------------------------------------------------
    app_mode: AppMode = AppMode.MOCK

    # --- Storage & logging ------------------------------------------------------------------
    database_url: str | None = None  # default: sqlite file per mode under data_dir
    data_dir: Path = BACKEND_DIR / "data"
    log_dir: Path = BACKEND_DIR / "logs"
    log_level: str = "INFO"
    # File name inside log_dir. Each process that rotates its own file needs its own name: the
    # supervisor gives the scheduler fba-scheduler.log (RotatingFileHandler is per process).
    log_file: str = Field(default="fba.log", pattern=r"^[A-Za-z0-9._-]+\.log$")

    # --- API --------------------------------------------------------------------------------
    environment: Environment = Environment.DEVELOPMENT
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    api_docs_enabled: bool | None = None  # None -> on in development, off in production
    # Host header allow-list (TrustedHostMiddleware). Required in production.
    allowed_hosts: str = ""
    # Header carrying the real client IP, set (and overwritten) by the hosting proxy, e.g.
    # "Fly-Client-IP" on Fly.io. Only name a header the proxy always overwrites; never a
    # client-controlled one like X-Forwarded-For. None -> the direct peer address.
    client_ip_header: str | None = None
    dashboard_dist: Path = BACKEND_DIR.parent / "dashboard" / "dist"

    # --- Demo safety & data protection ------------------------------------------------------
    # Mock lock: refuse live mode, live mutations and Amazon credentials. Also enforced by the
    # MOCK_LOCK file baked into the demo Docker image, which no environment variable can undo.
    mock_lock: bool = False
    backup_dir: Path | None = None  # default: <data_dir>/backups
    backup_keep: int = Field(default=14, ge=1, le=365)
    # Optional first-start accounts (host secrets). Created only if the user does not exist yet;
    # never reset or overwritten on later starts. No defaults exist in code.
    bootstrap_admin_username: str | None = None
    bootstrap_admin_password: SecretStr | None = None
    bootstrap_viewer_username: str | None = None
    bootstrap_viewer_password: SecretStr | None = None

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
    # Sum of the absolute % moves of one SKU's applied price changes in any rolling 24 h,
    # including the requested one (stops a ladder of small steps and oscillation).
    price_max_daily_change_pct: float = Field(default=20.0, gt=0, le=100)
    # A price change whose outcome is uncertain (it may have been sent) and that is still not
    # verified after this many minutes escalates to a critical alert (services/pricing.py).
    price_unconfirmed_alert_minutes: int = Field(default=30, ge=1, le=1440)
    # Live mode ALWAYS requires a write provider with idempotency-key support; this also
    # requires it in mock mode (e.g. to rehearse a live configuration).
    require_provider_idempotency: bool = False
    inventory_lead_time_days: int = Field(default=30, ge=1)
    inventory_safety_days: int = Field(default=14, ge=0)
    inventory_target_cover_days: int = Field(default=60, ge=1)
    inventory_overstock_days: int = Field(default=150, ge=1)

    # --- Jobs -------------------------------------------------------------------------------
    job_max_attempts: int = Field(default=3, ge=1, le=10)
    job_retry_base_seconds: float = Field(default=2.0, ge=0)
    # A running job (and the active scheduler) renews its lock every TTL/3, so this only bounds
    # how long a crashed process blocks the next run before recovery: 3 minutes.
    job_lock_ttl_seconds: int = Field(default=180, ge=5)
    # Supervised deployment (python -m app.supervisor): also run the interval scheduler next to
    # the web server. Off by default; a live-mode scheduler additionally needs the second flag.
    scheduler_enabled: bool = False
    scheduler_allow_live: bool = False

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
    # Optional override, e.g. Amazon's sandbox https://sandbox.sellingpartnerapi-na.amazon.com
    # (sandbox calls are protocol tests only - they say nothing about the real account).
    sp_api_endpoint: str | None = None
    sp_api_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    sp_api_max_retries: int = Field(default=4, ge=0, le=8)      # bounded retries per request
    sp_api_max_wait_seconds: float = Field(default=120.0, ge=0, le=600)  # rate-limit wait budget

    # --- Amazon Advertising API (live mode) -------------------------------------------------
    ads_api_client_id: SecretStr | None = None
    ads_api_client_secret: SecretStr | None = None
    ads_api_refresh_token: SecretStr | None = None
    ads_api_profile_id: str | None = None
    ads_api_region: str = "na"

    # --- Agent Central read-only REST API (live mode, AMAZON_PROVIDER=agent_central) ---------
    # The base URL is fixed (the OpenAPI document's only server), so the key cannot be sent
    # anywhere else. The key comes from a platform secret only and is never shown or logged.
    amazon_provider: AmazonProvider = AmazonProvider.SP_API
    agent_central_api_key: SecretStr | None = None
    agent_central_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    agent_central_max_retries: int = Field(default=3, ge=0, le=6)   # bounded retries per request
    agent_central_max_wait_seconds: float = Field(default=120.0, ge=0, le=600)
    # OUR CHOICE, not vendor-documented: after `quota_exceeded` (no documented reset time) every
    # process stops sending for this long.
    agent_central_quota_block_seconds: float = Field(default=900.0, ge=60, le=3600)
    # ASSUMPTION, not vendor-documented: the /v1/orders `sales_channel` value of orders sold on
    # amazon.com. Orders with any other value are NOT stored, and are counted per channel in the
    # sync result and in an alert - never dropped silently.
    agent_central_amazon_sales_channel: str = Field(default="Amazon.com", min_length=1,
                                                    max_length=64)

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
            if not self.allowed_host_list:
                raise ValueError("ALLOWED_HOSTS must be set in production (e.g. myapp.fly.dev)")
        if self.mock_locked:
            if self.app_mode is not AppMode.MOCK:
                raise ValueError("This build is mock-locked: APP_MODE must be 'mock'")
            if self.live_mutations_enabled or self.live_mutations_ack or self.live_mutation_scopes:
                raise ValueError("This build is mock-locked: live-mutation settings are not allowed")
            if any(getattr(self, f) for f in AMAZON_CREDENTIAL_FIELDS):
                raise ValueError("This build is mock-locked: Amazon credentials must not be "
                                 "configured (SP_API_* / ADS_API_* / AGENT_CENTRAL_* settings "
                                 "are set)")
            if self.amazon_provider is not AmazonProvider.SP_API:
                raise ValueError("This build is mock-locked: AMAZON_PROVIDER must not be set")
        for role in ("admin", "viewer"):
            user = getattr(self, f"bootstrap_{role}_username")
            pw = getattr(self, f"bootstrap_{role}_password")
            if bool(user) != bool(pw):
                raise ValueError(f"BOOTSTRAP_{role.upper()}_USERNAME and "
                                 f"BOOTSTRAP_{role.upper()}_PASSWORD must be set together")
        if self.sp_api_region not in SP_API_REGIONS:
            raise ValueError(f"SP_API_REGION must be one of {sorted(SP_API_REGIONS)}")
        if self.sp_api_endpoint is not None and not SP_API_HOST_RE.match(self.sp_api_endpoint):
            raise ValueError("SP_API_ENDPOINT must be an https://[sandbox.]sellingpartnerapi-"
                             "<na|eu|fe>.amazon.com URL (the access token is sent there)")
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
    def uses_agent_central(self) -> bool:
        return self.app_mode is AppMode.LIVE and self.amazon_provider is AmazonProvider.AGENT_CENTRAL

    @property
    def provider_label(self) -> str:
        """Where the data shown comes from: "mock", "sp_api" or "agent_central"."""
        return "mock" if self.is_mock else self.amazon_provider.value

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
    def sp_api_base_url(self) -> str:
        return (self.sp_api_endpoint or SP_API_REGIONS[self.sp_api_region]).rstrip("/")

    @property
    def mock_locked(self) -> bool:
        return self.mock_lock or MOCK_LOCK_FILE.exists()

    @property
    def allowed_host_list(self) -> list[str]:
        return [h.strip() for h in self.allowed_hosts.split(",") if h.strip()]

    @property
    def resolved_backup_dir(self) -> Path:
        return self.backup_dir or (self.data_dir / "backups")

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
    def provider_idempotency_required(self) -> bool:
        return self.require_provider_idempotency or not self.is_mock

    @property
    def mock_state_path(self) -> Path:
        return self.data_dir / "mock_marketplace_state.json"

    def public_summary(self) -> dict:
        """Non-secret configuration summary for the status endpoint. Never includes secrets."""
        return {
            "app_mode": self.app_mode.value,
            "environment": self.environment.value,
            "mock_locked": self.mock_locked,
            "live_mutations_enabled": self.live_mutations_enabled,
            "live_mutations_armed": self.live_mutations_armed,
            "live_mutation_scopes": sorted(self.live_mutation_scope_set),
            "price_max_change_pct": self.price_max_change_pct,
            "price_max_daily_change_pct": self.price_max_daily_change_pct,
            "price_unconfirmed_alert_minutes": self.price_unconfirmed_alert_minutes,
            "provider_idempotency_required": self.provider_idempotency_required,
            "sp_api_configured": all(
                [self.sp_api_lwa_client_id, self.sp_api_lwa_client_secret, self.sp_api_refresh_token]
            ),
            "ads_api_configured": all(
                [self.ads_api_client_id, self.ads_api_client_secret, self.ads_api_refresh_token,
                 self.ads_api_profile_id]
            ),
            "amazon_provider": self.provider_label,
            # Agent Central is a read-only provider: it never offers a write path (no price or
            # advertising change can be sent through it).
            "provider_read_only": self.uses_agent_central,
            "agent_central_configured": self.agent_central_api_key is not None,
            "marketplace_id": self.sp_api_marketplace_id,
            "notifications_webhook_configured": self.notify_webhook_url is not None,
            "scheduler_enabled": self.scheduler_enabled,
            "scheduler_allow_live": self.scheduler_allow_live,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
