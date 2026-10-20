"""Strict response models for the SP-API read operations used in Phase 2.

Built from Amazon's published schemas (developer-docs.amazon, checked Oct 2026):
  * Listings Items API v2021-08-01 searchListingsItems
  * Orders API v2026-01-01 searchOrders
  * FBA Inventory API v1 getInventorySummaries

IMPORTANT: these models follow the *documentation*. They have not been checked against real
Amazon responses yet, and documented schemas are not proof of compatibility.

Rules:
  * Fields the docs mark as required are required here; enum-like values (statuses) are kept as
    plain strings so an unknown value is handled by the mapper instead of crashing parsing.
  * Unknown extra fields are ignored (extra="ignore"), which also means buyer/recipient blocks
    are dropped at parse time. There are deliberately NO models for buyer or recipient data.
  * Money amounts are documented as decimal strings; they are parsed to Decimal exactly.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, str_strip_whitespace=True)


def _decimal(value) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("amount must be a decimal string")
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("amount is not a valid decimal") from None
    if not d.is_finite():
        raise ValueError("amount must be finite")
    return d


class Money(_Model):
    amount: Decimal
    currency_code: str = Field(alias="currencyCode", min_length=3, max_length=3)

    @field_validator("amount", mode="before")
    @classmethod
    def _amount(cls, value):
        return _decimal(value)


class Pagination(_Model):
    next_token: str | None = Field(default=None, alias="nextToken")


# --- Listings Items API v2021-08-01 --------------------------------------------------------


class ListingSummary(_Model):
    marketplace_id: str = Field(alias="marketplaceId", min_length=1)
    product_type: str = Field(alias="productType", min_length=1)
    status: list[str]                                    # documented: BUYABLE, DISCOVERABLE
    created_date: AwareDatetime = Field(alias="createdDate")
    last_updated_date: AwareDatetime = Field(alias="lastUpdatedDate")
    asin: str | None = None
    condition_type: str | None = Field(default=None, alias="conditionType")
    fn_sku: str | None = Field(default=None, alias="fnSku")
    item_name: str | None = Field(default=None, alias="itemName")


class EnforcementAction(_Model):
    action: str


class Exemption(_Model):
    status: str                                           # EXEMPT, EXEMPT_UNTIL_EXPIRY_DATE, NOT_EXEMPT


class Enforcements(_Model):
    actions: list[EnforcementAction]
    exemption: Exemption


class ListingIssue(_Model):
    code: str
    message: str
    severity: str                                         # ERROR, WARNING, INFO
    categories: list[str]
    attribute_names: list[str] | None = Field(default=None, alias="attributeNames")
    enforcements: Enforcements | None = None


class ListingOffer(_Model):
    marketplace_id: str = Field(alias="marketplaceId")
    offer_type: str = Field(alias="offerType")            # B2C, B2B
    price: Money


class VariationTheme(_Model):
    attributes: list[str]
    theme: str


class ListingRelationship(_Model):
    type: str                                             # VARIATION, PACKAGE_HIERARCHY
    child_skus: list[str] | None = Field(default=None, alias="childSkus")
    parent_skus: list[str] | None = Field(default=None, alias="parentSkus")
    variation_theme: VariationTheme | None = Field(default=None, alias="variationTheme")


class ListingRelationshipsByMarketplace(_Model):
    marketplace_id: str = Field(alias="marketplaceId")
    relationships: list[ListingRelationship]


class FulfillmentAvailability(_Model):
    fulfillment_channel_code: str = Field(alias="fulfillmentChannelCode")
    quantity: int | None = Field(default=None, ge=0)


class ListingItem(_Model):
    sku: str = Field(min_length=1)
    summaries: list[ListingSummary] | None = None
    issues: list[ListingIssue] | None = None
    offers: list[ListingOffer] | None = None
    relationships: list[ListingRelationshipsByMarketplace] | None = None
    fulfillment_availability: list[FulfillmentAvailability] | None = Field(
        default=None, alias="fulfillmentAvailability")
    attributes: dict | None = None                         # product-type specific, free-form


# --- Orders API v2026-01-01 ----------------------------------------------------------------


class SalesChannel(_Model):
    channel_name: str = Field(alias="channelName")
    marketplace_id: str | None = Field(default=None, alias="marketplaceId")


class OrderFulfillment(_Model):
    fulfillment_status: str = Field(alias="fulfillmentStatus")
    fulfilled_by: str | None = Field(default=None, alias="fulfilledBy")  # AMAZON, MERCHANT


class OrderProceeds(_Model):
    grand_total: Money | None = Field(default=None, alias="grandTotal")


class ItemPrice(_Model):
    unit_price: Money | None = Field(default=None, alias="unitPrice")


class ItemProduct(_Model):
    asin: str | None = None
    title: str | None = None
    seller_sku: str | None = Field(default=None, alias="sellerSku")
    price: ItemPrice | None = None


class OrderItem(_Model):
    order_item_id: str = Field(alias="orderItemId", min_length=1)
    quantity_ordered: int = Field(alias="quantityOrdered", ge=0)
    product: ItemProduct


class Order(_Model):
    """Deliberately has no buyer / recipient / payment / tax fields."""

    order_id: str = Field(alias="orderId", min_length=1)
    created_time: AwareDatetime = Field(alias="createdTime")
    last_updated_time: AwareDatetime = Field(alias="lastUpdatedTime")
    sales_channel: SalesChannel = Field(alias="salesChannel")
    order_items: list[OrderItem] = Field(alias="orderItems")
    fulfillment: OrderFulfillment | None = None
    proceeds: OrderProceeds | None = None


# --- FBA Inventory API v1 ------------------------------------------------------------------


class ReservedQuantity(_Model):
    total_reserved_quantity: int | None = Field(default=None, alias="totalReservedQuantity", ge=0)


class UnfulfillableQuantity(_Model):
    total_unfulfillable_quantity: int | None = Field(
        default=None, alias="totalUnfulfillableQuantity", ge=0)


class ResearchingQuantity(_Model):
    total_researching_quantity: int | None = Field(
        default=None, alias="totalResearchingQuantity", ge=0)


class InventoryDetails(_Model):
    fulfillable_quantity: int | None = Field(default=None, alias="fulfillableQuantity", ge=0)
    inbound_working_quantity: int | None = Field(default=None, alias="inboundWorkingQuantity", ge=0)
    inbound_shipped_quantity: int | None = Field(default=None, alias="inboundShippedQuantity", ge=0)
    inbound_receiving_quantity: int | None = Field(
        default=None, alias="inboundReceivingQuantity", ge=0)
    reserved_quantity: ReservedQuantity | None = Field(default=None, alias="reservedQuantity")
    unfulfillable_quantity: UnfulfillableQuantity | None = Field(
        default=None, alias="unfulfillableQuantity")
    researching_quantity: ResearchingQuantity | None = Field(
        default=None, alias="researchingQuantity")


class InventorySummary(_Model):
    seller_sku: str | None = Field(default=None, alias="sellerSku")
    asin: str | None = None
    fn_sku: str | None = Field(default=None, alias="fnSku")
    condition: str | None = None
    product_name: str | None = Field(default=None, alias="productName")
    total_quantity: int | None = Field(default=None, alias="totalQuantity", ge=0)
    last_updated_time: AwareDatetime | None = Field(default=None, alias="lastUpdatedTime")
    inventory_details: InventoryDetails | None = Field(default=None, alias="inventoryDetails")
