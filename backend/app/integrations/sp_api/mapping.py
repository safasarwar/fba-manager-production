"""Map validated SP-API pages to our own record types.

Malformed data policy (explicit, never silent):
  * PAGE level - a body without the documented top-level structure (or with an `errors` array)
    raises SpApiUnexpectedResponse: the whole page is refused and nothing from it may be saved.
  * RECORD level - each record is validated on its own. An invalid record becomes a
    RejectedRecord (kind, key, reasons). Reasons describe the schema problem only - never field
    values - so they are safe to log and to show in alerts.
  * A MappedPage with any rejections is NOT clean. Callers must either call
    require_clean(), which raises MalformedRecordsError (a SuspectDataError, so the job is
    recorded as "suspect", never "succeeded"), or surface the rejections explicitly.
  * Warnings (e.g. a missing optional variation value) keep the record but are reported.

Personal data: the models have no buyer/recipient fields, so such blocks are dropped at parse
time. The mapper only *counts* how many records carried them (personal_data_discarded) so an
unexpected exposure is visible - the values themselves are never read, stored or logged.

Schema assumptions are listed in docs/SP_API_SCHEMA_ASSUMPTIONS.md.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Generic, TypeVar

from pydantic import BaseModel, ValidationError

from app.integrations.sp_api.http import SpApiUnexpectedResponse
from app.integrations.sp_api.models import (
    InventorySummary,
    ListingItem,
    Order,
)
from app.jobs.sanity import SuspectDataError

T = TypeVar("T")

PERSONAL_DATA_KEYS = frozenset({"buyer", "recipient"})

# Phase 2 targets the US store only. Amounts in any other currency are rejected, never converted
# or assumed to be USD.
MARKETPLACE_CURRENCY = {"ATVPDKIKX0DER": "USD"}


def currency_for(marketplace_id: str) -> str:
    try:
        return MARKETPLACE_CURRENCY[marketplace_id]
    except KeyError:
        raise ValueError(f"No currency configured for marketplace {marketplace_id}; only the US "
                         "marketplace is supported in this phase") from None


@dataclass(frozen=True)
class RejectedRecord:
    kind: str
    key: str          # SKU / order id when it could be read, else "#<index>"
    reasons: tuple[str, ...]


@dataclass
class MappedPage(Generic[T]):
    records: list[T] = field(default_factory=list)
    rejected: list[RejectedRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    next_token: str | None = None
    personal_data_discarded: int = 0
    total_reported: int | None = None  # e.g. listings numberOfResults

    @property
    def clean(self) -> bool:
        return not self.rejected


class MalformedRecordsError(SuspectDataError):
    """Some records failed validation. Nothing from the batch should be treated as a full sync."""

    def __init__(self, what: str, rejected: list[RejectedRecord]):
        self.rejected = rejected
        sample = "; ".join(f"{r.key}: {', '.join(r.reasons)}" for r in rejected[:5])
        more = f" (+{len(rejected) - 5} more)" if len(rejected) > 5 else ""
        super().__init__(f"{what}: {len(rejected)} record(s) failed validation - {sample}{more}. "
                         "Nothing was saved.")


def require_clean(page: MappedPage, what: str) -> None:
    if page.rejected:
        raise MalformedRecordsError(what, page.rejected)


# --- records -------------------------------------------------------------------------------


@dataclass(frozen=True)
class ListingRecord:
    sku: str
    marketplace_id: str
    product_type: str
    asin: str | None
    title: str | None
    condition: str | None
    fn_sku: str | None
    amazon_statuses: tuple[str, ...]      # raw documented values, e.g. ("BUYABLE", "DISCOVERABLE")
    status: str                           # active / inactive / suppressed / unknown
    issue_counts: dict[str, int]          # by severity: ERROR / WARNING / INFO / other
    price: Decimal | None                 # B2C offer in this marketplace
    currency: str | None
    parent_sku: str | None
    child_skus: tuple[str, ...]
    is_parent: bool
    variation_theme: str | None
    variation_values: dict[str, str | None]  # theme attribute -> value (None if not found)
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class OrderLineRecord:
    order_item_id: str
    seller_sku: str
    asin: str | None
    quantity: int
    unit_price: Decimal | None
    currency: str | None


@dataclass(frozen=True)
class OrderRecord:
    """No buyer, recipient, address or ship-to fields - by design."""

    order_id: str
    created_at: datetime
    updated_at: datetime
    marketplace_id: str | None
    status: str                    # our vocabulary: Pending, Unshipped, Shipped, Canceled, ...
    amazon_status: str
    fulfillment_channel: str | None   # AFN (Amazon) / MFN (merchant) / None if not reported
    order_total: Decimal | None
    currency: str | None
    lines: tuple[OrderLineRecord, ...]


@dataclass(frozen=True)
class InventoryRecord:
    """Inbound components are kept separate: they are different stages, not one number."""

    seller_sku: str
    asin: str | None
    fn_sku: str | None
    condition: str | None
    fulfillable: int | None
    inbound_working: int | None      # shipment planned/created, not yet shipped to Amazon
    inbound_shipped: int | None      # shipped with tracking, in transit to Amazon
    inbound_receiving: int | None    # arrived, being received at the fulfillment center
    reserved: int | None
    unfulfillable: int | None
    researching: int | None
    total: int | None
    updated_at: datetime | None


# --- shared helpers ------------------------------------------------------------------------


def _reasons(e: ValidationError) -> tuple[str, ...]:
    # loc + message only; pydantic's "input" (the raw value) is deliberately not included.
    return tuple(f"{'.'.join(str(p) for p in err['loc']) or 'record'}: {err['msg']}"
                 for err in e.errors(include_url=False, include_input=False))[:10]


def _key(raw, field_name: str, index: int) -> str:
    if isinstance(raw, dict) and isinstance(raw.get(field_name), str) and raw[field_name]:
        return raw[field_name][:64]
    return f"#{index}"


def _top_list(body: dict, path: tuple[str, ...], what: str) -> list:
    if not isinstance(body, dict):
        raise SpApiUnexpectedResponse(f"{what}: response is not a JSON object. Nothing was saved.")
    if body.get("errors"):
        raise SpApiUnexpectedResponse(f"{what}: response contains an 'errors' array alongside "
                                      "data. Nothing was saved.")
    node = body
    for p in path:
        node = node.get(p) if isinstance(node, dict) else None
    if not isinstance(node, list):
        raise SpApiUnexpectedResponse(
            f"{what}: response has no '{'.'.join(path)}' list. Nothing was saved.")
    return node


def _next_token(body: dict) -> str | None:
    pag = body.get("pagination")
    token = pag.get("nextToken") if isinstance(pag, dict) else None
    return token if isinstance(token, str) and token else None


def _map_page(raw_records: list, model: type[BaseModel], key_field: str, kind: str,
              mapper: Callable[[BaseModel, MappedPage], T | RejectedRecord],
              page: MappedPage) -> MappedPage:
    seen: set[str] = set()
    for i, raw in enumerate(raw_records):
        key = _key(raw, key_field, i)
        if isinstance(raw, dict) and PERSONAL_DATA_KEYS & raw.keys():
            page.personal_data_discarded += 1  # counted only; values never touched
        try:
            parsed = model.model_validate(raw)
        except ValidationError as e:
            page.rejected.append(RejectedRecord(kind, key, _reasons(e)))
            continue
        if key in seen:
            page.rejected.append(RejectedRecord(kind, key, ("duplicate record in the same page",)))
            continue
        seen.add(key)
        result = mapper(parsed, page)
        if isinstance(result, RejectedRecord):
            page.rejected.append(result)
        else:
            page.records.append(result)
    return page


# --- listings ------------------------------------------------------------------------------

KNOWN_LISTING_STATUSES = frozenset({"BUYABLE", "DISCOVERABLE"})
SUPPRESSING_ACTIONS = frozenset({"LISTING_SUPPRESSED"})


def listing_status(statuses: list[str], issues: list | None) -> str:
    """Documented fields only: summaries.status and issues[].enforcements.

    suppressed - an issue enforces LISTING_SUPPRESSED and the listing is NOT_EXEMPT
    active     - BUYABLE is present
    inactive   - only documented values, none of them BUYABLE (e.g. DISCOVERABLE or empty)
    unknown    - an undocumented status value and not BUYABLE (never assumed active)
    """
    for issue in issues or []:
        enf = issue.enforcements
        if enf and enf.exemption.status == "NOT_EXEMPT" and any(
                a.action in SUPPRESSING_ACTIONS for a in enf.actions):
            return "suppressed"
    upper = {s.upper() for s in statuses}
    if "BUYABLE" in upper:
        return "active"
    if upper - KNOWN_LISTING_STATUSES:
        return "unknown"
    return "inactive"


def _variation_value(attributes: dict | None, name: str, marketplace_id: str) -> str | None:
    """Look up a theme attribute's value in the free-form `attributes` object.

    ASSUMPTION (product-type specific, not in the Listings schema): attribute values are lists
    of objects with a string "value" and optionally "marketplace_id". Anything else -> None.
    """
    values = (attributes or {}).get(name)
    if not isinstance(values, list):
        return None
    for entry in values:
        if not isinstance(entry, dict):
            continue
        mp = entry.get("marketplace_id")
        if mp not in (None, marketplace_id):
            continue
        value = entry.get("value")
        if isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value).strip():
            return str(value).strip()[:120]
    return None


def _map_listing(item: ListingItem, page: MappedPage, marketplace_id: str, currency: str):
    summary = next((s for s in item.summaries or [] if s.marketplace_id == marketplace_id), None)
    if summary is None:
        return RejectedRecord("listing", item.sku,
                              (f"no summary for marketplace {marketplace_id} "
                               "(was includedData=summaries requested?)",))
    offer = next((o for o in item.offers or []
                  if o.marketplace_id == marketplace_id and o.offer_type == "B2C"), None)
    if offer is not None and offer.price.amount < 0:
        return RejectedRecord("listing", item.sku, ("offer price is negative",))
    if offer is not None and offer.price.currency_code != currency:
        return RejectedRecord("listing", item.sku, (
            f"offer currency {offer.price.currency_code[:3]} is not {currency}",))

    counts: dict[str, int] = {}
    for issue in item.issues or []:
        sev = issue.severity if issue.severity in ("ERROR", "WARNING", "INFO") else "other"
        counts[sev] = counts.get(sev, 0) + 1

    parent_sku, children, theme, theme_attrs = None, [], None, []
    rel_group = next((r for r in item.relationships or [] if r.marketplace_id == marketplace_id),
                     None)
    for rel in (rel_group.relationships if rel_group else []):
        if rel.type != "VARIATION":
            continue  # PACKAGE_HIERARCHY is not a size variation
        if rel.parent_skus:
            if len(set(rel.parent_skus)) > 1:
                page.warnings.append(f"{item.sku}: several variation parents listed; "
                                     "parent left unset")
            else:
                parent_sku = rel.parent_skus[0]
        children.extend(rel.child_skus or [])
        if rel.variation_theme:
            theme, theme_attrs = rel.variation_theme.theme, rel.variation_theme.attributes

    values: dict[str, str | None] = {}
    if theme_attrs and not children:  # values belong to the child, not the parent
        for name in theme_attrs:
            values[name] = _variation_value(item.attributes, name, marketplace_id)
            if values[name] is None:
                page.warnings.append(f"{item.sku}: variation attribute '{name}' has no value")

    return ListingRecord(
        sku=item.sku, marketplace_id=marketplace_id, product_type=summary.product_type,
        asin=summary.asin, title=summary.item_name, condition=summary.condition_type,
        fn_sku=summary.fn_sku, amazon_statuses=tuple(summary.status),
        status=listing_status(summary.status, item.issues), issue_counts=counts,
        price=offer.price.amount if offer else None,
        currency=offer.price.currency_code if offer else None,
        parent_sku=parent_sku, child_skus=tuple(dict.fromkeys(children)),
        is_parent=bool(children), variation_theme=theme, variation_values=values,
        created_at=summary.created_date, updated_at=summary.last_updated_date)


def parse_listings_page(body: dict, *, marketplace_id: str) -> MappedPage[ListingRecord]:
    raw = _top_list(body, ("items",), "searchListingsItems")
    currency = currency_for(marketplace_id)
    page: MappedPage[ListingRecord] = MappedPage(next_token=_next_token(body))
    return _map_page(raw, ListingItem, "sku", "listing",
                     lambda m, p: _map_listing(m, p, marketplace_id, currency), page)


# --- orders --------------------------------------------------------------------------------

ORDER_STATUS = {  # documented FulfillmentStatus values -> our existing vocabulary
    "PENDING_AVAILABILITY": "PendingAvailability",
    "PENDING": "Pending",
    "UNSHIPPED": "Unshipped",
    "PARTIALLY_SHIPPED": "PartiallyShipped",
    "SHIPPED": "Shipped",
    "CANCELLED": "Canceled",
    "UNFULFILLABLE": "Unfulfillable",
}
FULFILLED_BY = {"AMAZON": "AFN", "MERCHANT": "MFN"}


def _map_order(order: Order, page: MappedPage, marketplace_id: str, currency: str):
    reasons: list[str] = []
    if order.fulfillment is None:
        reasons.append("fulfillment missing (was includedData=FULFILLMENT requested?)")
        amazon_status = ""
    else:
        amazon_status = order.fulfillment.fulfillment_status
        if amazon_status not in ORDER_STATUS:
            # Unknown status could hide a cancellation: refuse rather than guess revenue.
            reasons.append(f"unknown fulfillmentStatus '{amazon_status[:40]}'")
    mp = order.sales_channel.marketplace_id
    if mp is not None and mp != marketplace_id:
        reasons.append(f"order belongs to marketplace {mp[:20]}, expected {marketplace_id}")

    lines: list[OrderLineRecord] = []
    for i, item in enumerate(order.order_items):
        if not item.product.seller_sku:
            reasons.append(f"orderItems.{i}: no product.sellerSku")
            continue
        price = item.product.price.unit_price if item.product.price else None
        if price is not None and price.amount < 0:
            reasons.append(f"orderItems.{i}: negative unit price")
            continue
        if price is not None and price.currency_code != currency:
            reasons.append(f"orderItems.{i}: currency {price.currency_code[:3]} is not {currency}")
            continue
        lines.append(OrderLineRecord(item.order_item_id, item.product.seller_sku,
                                     item.product.asin, item.quantity_ordered,
                                     price.amount if price else None,
                                     price.currency_code if price else None))
    if not order.order_items:
        reasons.append("order has no orderItems")

    total = order.proceeds.grand_total if order.proceeds else None
    if total is not None and total.amount < 0:
        reasons.append("proceeds.grandTotal is negative")
    if total is not None and total.currency_code != currency:
        reasons.append(f"proceeds.grandTotal currency {total.currency_code[:3]} is not {currency}")
    if reasons:
        return RejectedRecord("order", order.order_id, tuple(reasons))

    fulfilled_by = order.fulfillment.fulfilled_by if order.fulfillment else None
    channel = FULFILLED_BY.get(fulfilled_by) if fulfilled_by else None
    if fulfilled_by and channel is None:
        page.warnings.append(f"{order.order_id}: unknown fulfilledBy '{fulfilled_by[:20]}'")
    if total is None:
        page.warnings.append(f"{order.order_id}: no proceeds.grandTotal (order total unknown)")
    return OrderRecord(
        order_id=order.order_id, created_at=order.created_time, updated_at=order.last_updated_time,
        marketplace_id=mp, status=ORDER_STATUS[amazon_status], amazon_status=amazon_status,
        fulfillment_channel=channel, order_total=total.amount if total else None,
        currency=total.currency_code if total else None, lines=tuple(lines))


def parse_orders_page(body: dict, *, marketplace_id: str) -> MappedPage[OrderRecord]:
    raw = _top_list(body, ("orders",), "searchOrders")
    currency = currency_for(marketplace_id)
    page: MappedPage[OrderRecord] = MappedPage(next_token=_next_token(body))
    return _map_page(raw, Order, "orderId", "order",
                     lambda m, p: _map_order(m, p, marketplace_id, currency), page)


# --- FBA inventory -------------------------------------------------------------------------


def _map_inventory(s: InventorySummary, page: MappedPage):
    if not s.seller_sku:
        return RejectedRecord("inventory", s.fn_sku or s.asin or "?", ("no sellerSku",))
    d = s.inventory_details
    if d is None:
        return RejectedRecord("inventory", s.seller_sku,
                              ("inventoryDetails missing (was details=true requested?)",))
    if d.fulfillable_quantity is None:
        page.warnings.append(f"{s.seller_sku}: fulfillableQuantity not reported")
    return InventoryRecord(
        seller_sku=s.seller_sku, asin=s.asin, fn_sku=s.fn_sku, condition=s.condition,
        fulfillable=d.fulfillable_quantity, inbound_working=d.inbound_working_quantity,
        inbound_shipped=d.inbound_shipped_quantity,
        inbound_receiving=d.inbound_receiving_quantity,
        reserved=d.reserved_quantity.total_reserved_quantity if d.reserved_quantity else None,
        unfulfillable=(d.unfulfillable_quantity.total_unfulfillable_quantity
                       if d.unfulfillable_quantity else None),
        researching=(d.researching_quantity.total_researching_quantity
                     if d.researching_quantity else None),
        total=s.total_quantity, updated_at=s.last_updated_time)


def parse_inventory_page(body: dict) -> MappedPage[InventoryRecord]:
    raw = _top_list(body, ("payload", "inventorySummaries"), "getInventorySummaries")
    page: MappedPage[InventoryRecord] = MappedPage(next_token=_next_token(body))
    return _map_page(raw, InventorySummary, "sellerSku", "inventory", _map_inventory, page)
