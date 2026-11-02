"""ORM models. Every business record carries `data_source` ("mock" or "live")."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UTCDateTime, utcnow


class AppMeta(Base):
    __tablename__ = "app_meta"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(255))


# --- Catalog -------------------------------------------------------------------------------


class Product(Base):
    """A listing. Parents group size variations; children are the sellable SKUs."""

    __tablename__ = "products"
    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    asin: Mapped[str | None] = mapped_column(String(32))
    parent_sku: Mapped[str | None] = mapped_column(String(64), index=True)
    is_parent: Mapped[bool] = mapped_column(Boolean, default=False)
    variation_theme: Mapped[str | None] = mapped_column(String(32))
    title: Mapped[str | None] = mapped_column(String(500))
    brand: Mapped[str | None] = mapped_column(String(120))
    size: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32), default="active")
    listing_issues: Mapped[int] = mapped_column(Integer, default=0)
    current_price: Mapped[float | None] = mapped_column(Float)
    min_price: Mapped[float | None] = mapped_column(Float)
    max_price: Mapped[float | None] = mapped_column(Float)
    unit_cost: Mapped[float | None] = mapped_column(Float)
    fba_fee: Mapped[float | None] = mapped_column(Float)
    referral_fee_pct: Mapped[float | None] = mapped_column(Float)
    data_source: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


# --- Orders --------------------------------------------------------------------------------


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    amazon_order_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    purchase_date: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    status: Mapped[str] = mapped_column(String(32))
    fulfillment_channel: Mapped[str | None] = mapped_column(String(8))
    # The marketplace's order total (live: proceeds.grandTotal). NOT confirmed as revenue - see
    # reporting.order_summary. None = Amazon did not report it yet.
    order_total: Mapped[float | None] = mapped_column(Float)
    currency: Mapped[str | None] = mapped_column(String(3))
    ship_state: Mapped[str | None] = mapped_column(String(32))
    data_source: Mapped[str] = mapped_column(String(8))
    synced_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
    items: Mapped[list[OrderItem]] = relationship(
        back_populates="order", cascade="all, delete-orphan", lazy="selectin"
    )


class OrderItem(Base):
    __tablename__ = "order_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    sku: Mapped[str] = mapped_column(String(64), index=True)
    quantity: Mapped[int] = mapped_column(Integer)
    item_price: Mapped[float | None] = mapped_column(Float)  # line amount; None if unknown
    order: Mapped[Order] = relationship(back_populates="items")


# --- Inventory / pricing / health ----------------------------------------------------------


class InventorySnapshot(Base):
    __tablename__ = "inventory_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(64), index=True)
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    fulfillable: Mapped[int | None] = mapped_column(Integer)
    # Mock: inbound units. Live: ESTIMATED inbound = shipped + receiving (excludes "working");
    # never part of fulfillable stock. Components are in InventoryDetail.
    inbound: Mapped[int | None] = mapped_column(Integer)
    reserved: Mapped[int | None] = mapped_column(Integer)
    unfulfillable: Mapped[int | None] = mapped_column(Integer)
    data_source: Mapped[str] = mapped_column(String(8))


class InventoryDetail(Base):
    """Live FBA inventory components exactly as reported (None = not reported)."""

    __tablename__ = "inventory_details"
    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("inventory_snapshots.id", ondelete="CASCADE"), primary_key=True)
    inbound_working: Mapped[int | None] = mapped_column(Integer)
    inbound_shipped: Mapped[int | None] = mapped_column(Integer)
    inbound_receiving: Mapped[int | None] = mapped_column(Integer)
    researching: Mapped[int | None] = mapped_column(Integer)
    total_quantity: Mapped[int | None] = mapped_column(Integer)


class SyncState(Base):
    """Resumable progress for paginated live syncs (one row per sync, e.g. "sp_api:orders").

    The page data and this row are always written in the SAME transaction, so the checkpoint can
    never move past data that was not saved.
    """

    __tablename__ = "sync_state"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    watermark: Mapped[datetime | None] = mapped_column(UTCDateTime)      # fully synced up to
    window_start: Mapped[datetime | None] = mapped_column(UTCDateTime)   # open window, if any
    window_end: Mapped[datetime | None] = mapped_column(UTCDateTime)
    window_opened_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    page_token: Mapped[str | None] = mapped_column(Text)                 # never logged
    token_saved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    pages_done: Mapped[int] = mapped_column(Integer, default=0)
    records_in_window: Mapped[int] = mapped_column(Integer, default=0)
    restarts: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class PriceSnapshot(Base):
    __tablename__ = "price_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(64), index=True)
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    our_price: Mapped[float] = mapped_column(Float)
    buy_box_price: Mapped[float | None] = mapped_column(Float)
    lowest_competitor_price: Mapped[float | None] = mapped_column(Float)
    has_buy_box: Mapped[bool] = mapped_column(Boolean)
    offer_count: Mapped[int] = mapped_column(Integer)
    data_source: Mapped[str] = mapped_column(String(8))


class AccountHealthSnapshot(Base):
    __tablename__ = "account_health_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    account_health_rating: Mapped[int] = mapped_column(Integer)
    order_defect_rate: Mapped[float] = mapped_column(Float)
    negative_feedback_rate: Mapped[float] = mapped_column(Float)
    a_to_z_claim_rate: Mapped[float] = mapped_column(Float)
    chargeback_rate: Mapped[float] = mapped_column(Float)
    policy_violations: Mapped[int] = mapped_column(Integer)
    ip_complaints: Mapped[int] = mapped_column(Integer)
    listing_suppressions: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    data_source: Mapped[str] = mapped_column(String(8))


# --- Advertising ---------------------------------------------------------------------------


class PpcCampaign(Base):
    __tablename__ = "ppc_campaigns"
    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    campaign_type: Mapped[str] = mapped_column(String(8))  # SP / SB / SD
    targeting_type: Mapped[str] = mapped_column(String(16))  # auto / manual
    state: Mapped[str] = mapped_column(String(16))
    daily_budget: Mapped[float] = mapped_column(Float)
    data_source: Mapped[str] = mapped_column(String(8))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class PpcDailyMetric(Base):
    __tablename__ = "ppc_daily_metrics"
    __table_args__ = (UniqueConstraint("campaign_id", "date", name="uq_ppc_metric_day"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[str] = mapped_column(String(64), index=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    impressions: Mapped[int] = mapped_column(Integer)
    clicks: Mapped[int] = mapped_column(Integer)
    spend: Mapped[float] = mapped_column(Float)
    sales: Mapped[float] = mapped_column(Float)
    orders: Mapped[int] = mapped_column(Integer)
    data_source: Mapped[str] = mapped_column(String(8))


# --- Authentication ------------------------------------------------------------------------


class User(Base):
    """A dashboard/API user. Only an argon2id hash of the password is stored."""

    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # lower-case
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))  # viewer / operator / admin
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    password_changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Two-factor authentication: set when TOTP enrolment exists (not implemented yet). Live
    # account mutations require it, so they stay impossible until 2FA is built.
    mfa_enrolled_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class UserSession(Base):
    """Server-side session. The cookie holds a random token; only its SHA-256 is stored."""

    __tablename__ = "user_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)  # absolute limit
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(255))


class LoginThrottle(Base):
    """Failed-login counters per username and per client IP (applies to unknown names too)."""

    __tablename__ = "login_throttle"
    key: Mapped[str] = mapped_column(String(200), primary_key=True)  # "user:<name>" / "ip:<addr>"
    failures: Mapped[int] = mapped_column(Integer, default=0)
    window_started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime)


# --- Alerts, automation, audit -------------------------------------------------------------


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String(200), index=True)
    category: Mapped[str] = mapped_column(String(32))  # inventory / account_health / automation ...
    severity: Mapped[str] = mapped_column(String(16))  # info / warning / critical
    title: Mapped[str] = mapped_column(String(255))
    message: Mapped[str] = mapped_column(Text)
    entity_type: Mapped[str | None] = mapped_column(String(32))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="open")  # open/acknowledged/resolved
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    acknowledged_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    data_source: Mapped[str] = mapped_column(String(8))


class JobRun(Base):
    __tablename__ = "job_runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    job_name: Mapped[str] = mapped_column(String(64), index=True)
    trigger: Mapped[str] = mapped_column(String(16))  # manual / api / cli / scheduler / seed
    idempotency_key: Mapped[str | None] = mapped_column(String(128), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    # running / succeeded / failed / skipped_locked / skipped_duplicate
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error_type: Mapped[str | None] = mapped_column(String(128))
    error_message: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict | None] = mapped_column(JSON)
    mode: Mapped[str] = mapped_column(String(8))
    # Owner token of the job_locks row this run holds. A `running` run whose lock is gone,
    # expired or owned by someone else was abandoned (process killed) - see
    # JobRunner.recover_abandoned.
    lock_owner: Mapped[str | None] = mapped_column(String(64))


class ApiRateLimit(Base):
    """Shared token bucket for one rate-limited API operation (see SharedRateLimiter in
    app/integrations/sp_api/http.py). Every process using this database draws from it. Times are
    wall-clock epoch seconds; `version` makes each update a compare-and-set."""

    __tablename__ = "api_rate_limits"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)  # e.g. "sp_api:searchOrders"
    rate: Mapped[float] = mapped_column(Float)         # requests per second
    burst: Mapped[int] = mapped_column(Integer)
    tokens: Mapped[float] = mapped_column(Float)       # may be negative: reserved, still waiting
    updated_at: Mapped[float] = mapped_column(Float)
    blocked_until: Mapped[float | None] = mapped_column(Float)  # after a 429 / Retry-After
    version: Mapped[int] = mapped_column(Integer, default=0)


class JobLock(Base):
    """One row per running job (or per-SKU price change). The primary key makes concurrent
    acquisition impossible; the holder renews `expires_at` while it works (app/locks.py)."""

    __tablename__ = "job_locks"
    job_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64))
    acquired_at: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)


class EmergencyStop(Base):
    """The application-wide emergency stop (app/emergency_stop.py). Exactly one row (id 1),
    written only for a brand-new database or by migration 4 for one that predates the stop; a
    missing table or row, or an invalid row, counts as STOPPED and is never silently recreated.
    Kept, not rolled back, by a restore (app/backup.py)."""

    __tablename__ = "emergency_stop"
    id: Mapped[int] = mapped_column(primary_key=True)
    active: Mapped[bool] = mapped_column(Boolean)
    reason: Mapped[str | None] = mapped_column(Text)
    changed_by: Mapped[str] = mapped_column(String(64))
    changed_at: Mapped[datetime] = mapped_column(UTCDateTime)
    version: Mapped[int] = mapped_column(Integer, default=0)  # +1 per change


class PriceOperation(Base):
    """One real price change, from its durable intent to its outcome (app/operations.py).
    Holds only what is needed to recover and verify it: no credentials, no buyer data."""

    __tablename__ = "price_operations"
    id: Mapped[int] = mapped_column(primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    sku: Mapped[str] = mapped_column(String(64), index=True)
    action: Mapped[str] = mapped_column(String(32))          # set_price
    scope: Mapped[str] = mapped_column(String(16))           # pricing
    expected_before: Mapped[float | None] = mapped_column(Float)
    target: Mapped[float] = mapped_column(Float)
    actor: Mapped[str] = mapped_column(String(64))
    job_run_id: Mapped[int | None] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(String(8))
    # intent / blocked / not_sent / submitting / failed / uncertain / unconfirmed / confirmed /
    # applied / verified / mismatch / resolved_applied / resolved_not_applied
    state: Mapped[str] = mapped_column(String(24), index=True)
    claim_key: Mapped[str] = mapped_column(String(64))
    claim_owner: Mapped[str] = mapped_column(String(64))
    request_id: Mapped[str | None] = mapped_column(String(128))  # provider's id; not secret
    detail: Mapped[dict | None] = mapped_column(JSON)            # category / error type only
    outcome_audit_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    submit_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    response_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finalized_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    verified_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class NotificationOutbox(Base):
    """Durable queue of outbound notifications (app/outbox.py): written in the same transaction
    as the alert or decision it reports, delivered and retried afterwards."""

    __tablename__ = "notification_outbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    dedupe_key: Mapped[str] = mapped_column(String(200), index=True)
    alert_id: Mapped[int | None] = mapped_column(Integer)
    severity: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(255))
    message: Mapped[str] = mapped_column(Text)
    data: Mapped[dict | None] = mapped_column(JSON)
    # pending / sending / delivered / unconfigured (no webhook) / failed (gave up)
    status: Mapped[str] = mapped_column(String(16), index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    delivered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_error: Mapped[str | None] = mapped_column(String(200))
    data_source: Mapped[str] = mapped_column(String(8))


class AuditLog(Base):
    """Append-only record of every account-affecting decision, including refused ones."""

    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str | None] = mapped_column(String(32))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    mode: Mapped[str] = mapped_column(String(8))
    outcome: Mapped[str] = mapped_column(String(16))
    # proposed / applied / blocked / rejected / failed / unconfirmed / uncertain / succeeded /
    # no_change / mismatch / not_applied
    before: Mapped[dict | None] = mapped_column(JSON)
    after: Mapped[dict | None] = mapped_column(JSON)
    details: Mapped[dict | None] = mapped_column(JSON)
    job_run_id: Mapped[int | None] = mapped_column(Integer)
