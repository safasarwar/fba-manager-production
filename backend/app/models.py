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
    asin: Mapped[str] = mapped_column(String(32))
    parent_sku: Mapped[str | None] = mapped_column(String(64), index=True)
    is_parent: Mapped[bool] = mapped_column(Boolean, default=False)
    variation_theme: Mapped[str | None] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(500))
    brand: Mapped[str] = mapped_column(String(120))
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
    fulfillment_channel: Mapped[str] = mapped_column(String(8), default="AFN")
    order_total: Mapped[float] = mapped_column(Float)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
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
    item_price: Mapped[float] = mapped_column(Float)
    order: Mapped[Order] = relationship(back_populates="items")


# --- Inventory / pricing / health ----------------------------------------------------------


class InventorySnapshot(Base):
    __tablename__ = "inventory_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(64), index=True)
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    fulfillable: Mapped[int] = mapped_column(Integer)
    inbound: Mapped[int] = mapped_column(Integer)
    reserved: Mapped[int] = mapped_column(Integer)
    unfulfillable: Mapped[int] = mapped_column(Integer)
    data_source: Mapped[str] = mapped_column(String(8))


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


class JobLock(Base):
    """One row per running job. The primary key makes concurrent acquisition impossible."""

    __tablename__ = "job_locks"
    job_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64))
    acquired_at: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)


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
    # proposed / applied / blocked / rejected / failed / unconfirmed / succeeded
    before: Mapped[dict | None] = mapped_column(JSON)
    after: Mapped[dict | None] = mapped_column(JSON)
    details: Mapped[dict | None] = mapped_column(JSON)
    job_run_id: Mapped[int | None] = mapped_column(Integer)
