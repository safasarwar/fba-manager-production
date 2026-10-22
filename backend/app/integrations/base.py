"""Integration contracts shared by mock and live clients.

Services and jobs depend only on these Protocols, never on a concrete client, so swapping
mock -> live changes no business logic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Protocol

# --- Errors --------------------------------------------------------------------------------


class IntegrationError(Exception):
    """Base class for integration failures."""


class TransientIntegrationError(IntegrationError):
    """Safe to retry (throttling, timeouts, 5xx). Only raised for idempotent reads.

    job_retry=False means the client already retried within its wait budget; the job runner must
    not start another round of retries in the same run (the scheduler retries next interval).
    """

    job_retry = True


class PermanentIntegrationError(IntegrationError):
    """Retrying will not help (auth failure, validation error, 4xx)."""


class IntegrationNotConfigured(PermanentIntegrationError):
    """Required credentials/configuration are missing."""


class LiveIntegrationNotImplemented(PermanentIntegrationError):
    """The live endpoint is not built yet. No data is returned - never substitute mock data."""


# --- DTOs ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class CatalogItem:
    sku: str
    asin: str
    title: str
    brand: str
    parent_sku: str | None
    is_parent: bool
    variation_theme: str | None
    size: str | None
    status: str
    listing_issues: int
    price: float | None
    min_price: float | None = None
    max_price: float | None = None
    unit_cost: float | None = None
    fba_fee: float | None = None
    referral_fee_pct: float | None = None


@dataclass(frozen=True)
class OrderItemDTO:
    sku: str
    quantity: int
    item_price: float


@dataclass(frozen=True)
class OrderDTO:
    amazon_order_id: str
    purchase_date: datetime
    status: str
    order_total: float
    ship_state: str | None
    items: list[OrderItemDTO] = field(default_factory=list)
    fulfillment_channel: str = "AFN"
    currency: str = "USD"


@dataclass(frozen=True)
class InventoryDTO:
    sku: str
    fulfillable: int
    inbound: int
    reserved: int
    unfulfillable: int


@dataclass(frozen=True)
class PriceQuoteDTO:
    sku: str
    our_price: float
    buy_box_price: float | None
    lowest_competitor_price: float | None
    has_buy_box: bool
    offer_count: int


@dataclass(frozen=True)
class AccountHealthDTO:
    account_health_rating: int
    order_defect_rate: float
    negative_feedback_rate: float
    a_to_z_claim_rate: float
    chargeback_rate: float
    policy_violations: int
    ip_complaints: int
    listing_suppressions: int


@dataclass(frozen=True)
class CampaignDTO:
    campaign_id: str
    name: str
    campaign_type: str
    targeting_type: str
    state: str
    daily_budget: float


@dataclass(frozen=True)
class CampaignMetricDTO:
    campaign_id: str
    date: date
    impressions: int
    clicks: int
    spend: float
    sales: float
    orders: int


@dataclass(frozen=True)
class MutationResult:
    """Outcome of a write. Callers may only report success when `confirmed` is True."""

    confirmed: bool
    request_id: str | None
    message: str
    is_mock: bool


# --- Client contracts ----------------------------------------------------------------------


class SellingPartnerApi(Protocol):
    is_mock: bool

    def list_catalog(self) -> list[CatalogItem]: ...
    def list_orders(self, since: datetime, until: datetime) -> list[OrderDTO]: ...
    def get_inventory(self) -> list[InventoryDTO]: ...
    def get_pricing(self, skus: list[str]) -> list[PriceQuoteDTO]: ...
    def get_account_health(self) -> AccountHealthDTO: ...
    def update_price(self, sku: str, new_price: float) -> MutationResult: ...


class AdvertisingApi(Protocol):
    is_mock: bool

    def list_campaigns(self) -> list[CampaignDTO]: ...
    def get_campaign_metrics(self, start: date, end: date) -> list[CampaignMetricDTO]: ...
