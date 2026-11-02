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


class MutationOutcomeUnknown(IntegrationError):
    """A write may have reached the marketplace, but its result is unknown (timeout or connection
    lost after sending). Never retried: the outcome is established by reconciliation."""


class IntegrationNotConfigured(PermanentIntegrationError):
    """Required credentials/configuration are missing."""


class LiveIntegrationNotImplemented(PermanentIntegrationError):
    """The live endpoint is not built yet. No data is returned - never substitute mock data."""


class ProviderCapabilityUnsupported(PermanentIntegrationError):
    """The configured provider does not offer this data at all (e.g. account health through
    Agent Central). Nothing is returned, estimated or derived from other data."""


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
    # When the price was read from the marketplace (not when a cached copy was served). Only a
    # quote with a known observation time after a change was submitted can verify that change;
    # None = unknown age, which never counts as evidence (services/pricing.py).
    observed_at: datetime | None = None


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
    """LEGACY outcome of a write (kept for older clients and test doubles). It is normalized to
    a WriteResult: confirmed=True -> "confirmed", False -> "accepted". Neither proves anything."""

    confirmed: bool
    request_id: str | None
    message: str
    is_mock: bool


# What a provider may say about a write it received. NONE of these proves that the marketplace
# now shows the requested value; only a fresh read-back can (services/pricing.py):
#   accepted          - taken for processing (Amazon applies listing changes asynchronously)
#   confirmed         - the provider reports it as done
#   duplicate_blocked - this idempotency key was seen before; nothing NEW was sent. The earlier
#                       submission's outcome is not known from this answer -> uncertain
#   partial           - a batch partly succeeded (we send one SKU per call) -> uncertain
#   rejected          - refused. Only with mutation_ruled_out=True (the provider's contract says
#                       nothing changed) is it a failure; otherwise it is uncertain
WRITE_RESULT_KINDS = frozenset({"accepted", "confirmed", "duplicate_blocked", "partial",
                                "rejected"})


@dataclass(frozen=True)
class WriteResult:
    kind: str
    request_id: str | None = None
    message: str = ""
    is_mock: bool = False
    mutation_ruled_out: bool = False      # meaningful for "rejected" only

    def __post_init__(self):
        if self.kind not in WRITE_RESULT_KINDS:
            raise ValueError(f"unknown write result kind {self.kind!r}")


def normalize_write_result(result) -> WriteResult:
    """Accept a WriteResult or a legacy MutationResult; anything else is not an answer we can
    interpret (the caller treats that as an unknown outcome)."""
    if isinstance(result, WriteResult):
        return result
    if isinstance(result, MutationResult):
        return WriteResult(kind="confirmed" if result.confirmed else "accepted",
                           request_id=result.request_id, message=result.message,
                           is_mock=result.is_mock)
    raise TypeError(f"the integration returned {type(result).__name__}, not a write result")


@dataclass(frozen=True)
class ProviderPricePreview:
    """A provider's dry run of one price change: what it would change. Sends nothing."""

    sku: str
    marketplace_id: str
    current_price: float | None      # the provider's current value for the SKU
    proposed_price: float
    warnings: tuple[str, ...] = ()
    blocking: bool = False           # the provider says it would refuse the change


# --- Client contracts ----------------------------------------------------------------------

# Every contract method is either a read or a mutation. Mutations reach the marketplace only
# through a guarded wrapper (app/integrations/factory.py -> app/mutation_gate.py); a test fails
# if a contract gains a method that is in neither set.
READ_METHODS = frozenset({"list_catalog", "list_orders", "get_inventory", "get_pricing",
                          "get_account_health", "list_campaigns", "get_campaign_metrics",
                          "preview_price"})
MUTATING_METHODS = frozenset({"update_price"})

# Write-contract capabilities a client declares as class attributes (absent = False):
#   supports_idempotency - update_price accepts idempotency_key and the provider refuses to
#                          apply the same key twice (retention unknown unless documented)
#   supports_preview     - preview_price() is a provider-side dry run that sends nothing
# Live mode requires supports_idempotency (services/pricing.py refuses the write otherwise).


class SellingPartnerApi(Protocol):
    is_mock: bool

    def list_catalog(self) -> list[CatalogItem]: ...
    def list_orders(self, since: datetime, until: datetime) -> list[OrderDTO]: ...
    def get_inventory(self) -> list[InventoryDTO]: ...
    def get_pricing(self, skus: list[str]) -> list[PriceQuoteDTO]: ...
    def get_account_health(self) -> AccountHealthDTO: ...
    def preview_price(self, sku: str, new_price: float) -> ProviderPricePreview: ...
    def update_price(self, sku: str, new_price: float, *,
                     idempotency_key: str | None = None) -> WriteResult | MutationResult: ...


class AdvertisingApi(Protocol):
    is_mock: bool

    def list_campaigns(self) -> list[CampaignDTO]: ...
    def get_campaign_metrics(self, start: date, end: date) -> list[CampaignMetricDTO]: ...
