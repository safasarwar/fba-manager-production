"""API response/request schemas."""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class ProductOut(ORM):
    sku: str
    asin: str | None
    parent_sku: str | None
    is_parent: bool
    variation_theme: str | None
    title: str | None
    brand: str | None
    size: str | None
    status: str
    listing_issues: int
    current_price: float | None
    min_price: float | None
    max_price: float | None
    unit_cost: float | None
    fba_fee: float | None
    referral_fee_pct: float | None
    data_source: str


class ProductGroupOut(BaseModel):
    parent: ProductOut | None
    children: list[ProductOut]


class OrderItemOut(ORM):
    sku: str
    quantity: int
    item_price: float | None


class OrderOut(ORM):
    amazon_order_id: str
    purchase_date: datetime
    status: str
    fulfillment_channel: str | None
    order_total: float | None  # live: proceeds.grandTotal, not confirmed as revenue
    currency: str | None
    ship_state: str | None
    data_source: str
    items: list[OrderItemOut]


class ReplenishmentOut(BaseModel):
    sku: str
    title: str
    size: str | None
    parent_sku: str | None
    fulfillable: int | None
    inbound: int | None
    reserved: int | None
    unfulfillable: int | None
    units_sold_30d: int
    daily_velocity: float
    days_of_cover: float | None
    reorder_point: int
    recommended_order_qty: int | None
    status: str
    captured_at: datetime
    data_source: str
    inbound_basis: str
    reorder_triggered: bool | None
    order_up_to_qty: int | None  # target stock level, not an order quantity
    recommendation_note: str


class PricingRowOut(BaseModel):
    sku: str
    title: str | None
    size: str | None
    current_price: float | None
    min_price: float | None
    max_price: float | None
    buy_box_price: float | None
    lowest_competitor_price: float | None
    has_buy_box: bool | None
    offer_count: int | None
    unit_margin: float | None
    margin_pct: float | None
    captured_at: datetime | None
    data_source: str


class PriceChangeIn(BaseModel):
    new_price: float = Field(gt=0)
    reason: str = Field(min_length=3, max_length=500)
    dry_run: bool = True  # safe default: propose only


class PriceChangeOut(BaseModel):
    sku: str
    outcome: str
    old_price: float | None
    new_price: float
    message: str
    audit_id: int
    request_id: str | None
    is_mock: bool
    health_gate: dict | None = None  # account-health gate state (app/health_gate.py)
    emergency_stop: dict | None = None  # stop state seen by a dry run (app/emergency_stop.py)


class PriceOperationOut(BaseModel):
    """What the dashboard needs to see about one price change - nothing more: no actor, reason,
    provider request id, claim tokens or buyer data."""
    operation_id: str
    sku: str
    state: str
    unresolved: bool          # uncertain / unconfirmed / mismatch: the SKU refuses changes
    previous_price: float | None
    requested_price: float
    observed_price: float | None   # from a verified read-back (verified / mismatch)
    category: str | None
    created_at: datetime
    submit_started_at: datetime | None
    response_at: datetime | None
    verified_at: datetime | None
    finalized_at: datetime | None
    next_step: str


class PriceResolveIn(BaseModel):
    applied: bool       # True: the requested price IS live (checked in Seller Central)
    reason: str = Field(min_length=3, max_length=500)


class EmergencyStopIn(BaseModel):
    active: bool
    reason: str = Field(min_length=3, max_length=500)


class EmergencyStopOut(BaseModel):
    active: bool       # effective: also True when the state could not be read
    readable: bool
    reason: str | None
    changed_by: str | None
    changed_at: str | None
    version: int | None
    error: str | None


class AccountHealthOut(ORM):
    captured_at: datetime
    account_health_rating: int
    order_defect_rate: float
    negative_feedback_rate: float
    a_to_z_claim_rate: float
    chargeback_rate: float
    policy_violations: int
    ip_complaints: int
    listing_suppressions: int
    status: str
    data_source: str


class AlertOut(ORM):
    id: int
    dedupe_key: str      # the condition, e.g. "pricing:uncertain:<SKU>" (no secrets)
    category: str
    severity: str
    title: str
    message: str
    entity_type: str | None
    entity_id: str | None
    status: str
    created_at: datetime
    last_seen_at: datetime
    acknowledged_at: datetime | None
    resolved_at: datetime | None
    data_source: str


class JobRunOut(ORM):
    id: int
    job_name: str
    trigger: str
    idempotency_key: str | None
    status: str
    attempts: int
    started_at: datetime
    finished_at: datetime | None
    duration_ms: int | None
    error_type: str | None
    error_message: str | None
    result: dict | None
    mode: str


class JobOut(BaseModel):
    name: str
    description: str
    interval_minutes: int | None
    mutates_account: bool
    last_run: JobRunOut | None


class AuditOut(ORM):
    id: int
    ts: datetime
    actor: str
    action: str
    entity_type: str | None
    entity_id: str | None
    mode: str
    outcome: str
    before: dict | None
    after: dict | None
    details: dict | None
    job_run_id: int | None


class PpcMetricDayOut(ORM):
    campaign_id: str
    date: date
    impressions: int
    clicks: int
    spend: float
    sales: float
    orders: int
