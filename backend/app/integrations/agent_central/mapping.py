"""Map validated Agent Central rows to our own record types.

The OpenAPI document marks NO row field as required and every field as nullable (R1, R2), so the
minimum each record needs is OUR rule, applied here at the application boundary:
  * a row without its business key (SKU, order id, order-item id) or with a value of the wrong
    type (a price as a string, a fractional or negative quantity, an unparseable date) becomes a
    RejectedRecord. Reasons name the field and the problem, never the value.
  * Callers apply the existing policy: any rejection makes the run "suspect" and nothing from
    that read is saved (require_clean).
  * Unknown extra fields are ignored (the API is beta: "shapes may evolve within v1").

Timestamps are kept apart (R7):
  * source date  - a row's documented `snapshot_date` (a DATE, precision one day). Summarised as
                   SourceDates. Null stays unknown; it is never filled from anything else.
  * retrieval    - our receipt time and `meta.generated_at` (AcResponse). Never freshness.
  * Live reads (offer listings) carry no time at all, so their observation time is unknown.

Money stays exact: amounts arrive as Decimal (parsed without floating point) with their
documented currency field. Amounts in any currency other than the marketplace's are rejected,
never converted or assumed. Fee amounts are kept as amounts - never turned into percentages.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Generic, TypeVar

from app.integrations.sp_api.mapping import RejectedRecord

T = TypeVar("T")

# Amazon's Orders API (v0) OrderStatus values - the vocabulary our orders table uses. The OpenAPI
# document gives `order_status` no enum (R3), so ASSUMPTION (vendor to confirm): Agent Central
# passes Amazon's raw values through. Any other value is rejected, never mapped by guesswork
# (an unknown status could hide a cancellation).
ORDER_STATUSES = frozenset({"Pending", "PendingAvailability", "Unshipped", "PartiallyShipped",
                            "Shipped", "InvoiceUnconfirmed", "Canceled", "Unfulfillable"})
FULFILLMENT_CHANNELS = frozenset({"AFN", "MFN"})
# /v1/orders is "channel-complete ... including explicit Non-Amazon/MCF channels" (R3). Only
# orders sold on the marketplace itself are stored; the value that marks them is configured
# (AGENT_CENTRAL_AMAZON_SALES_CHANNEL; an ASSUMPTION until the vendor documents it).


def code_value(v: str) -> str:
    """An undocumented enum-like value, safe to show in a reason or alert (letters, digits and
    a few separators only, at most 40 characters). Used for codes, never for free text."""
    return "".join(ch for ch in v if ch.isalnum() or ch in " ._-/")[:40] or "?"


@dataclass(frozen=True)
class SourceDates:
    """The documented source dates of the rows behind a result. Precision: one day."""

    basis: str | None          # the row field the dates come from; None = none documented
    oldest: date | None = None
    newest: date | None = None
    rows_without_date: int = 0
    note: str | None = None

    def to_dict(self) -> dict:
        return {"basis": self.basis, "precision": "date" if self.basis else None,
                "oldest": self.oldest.isoformat() if self.oldest else None,
                "newest": self.newest.isoformat() if self.newest else None,
                "rows_without_date": self.rows_without_date, "note": self.note}


def source_dates(basis: str, dates: list[date | None]) -> SourceDates:
    known = [d for d in dates if d is not None]
    return SourceDates(basis, min(known) if known else None, max(known) if known else None,
                       len(dates) - len(known))


NO_SOURCE_TIME = SourceDates(None, note="live read: the provider reports no observation time")


@dataclass
class ReadResult(Generic[T]):
    """A whole paged read. `complete` is False when the provider could not give every row
    (offset limit, "more rows possible", or a full page without paging information)."""

    records: list[T] = field(default_factory=list)
    rejected: list[RejectedRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    complete: bool = True
    incomplete_reason: str | None = None
    pages: int = 0
    retrieved_at: datetime | None = None     # our receipt time of the first page
    generated_at: str | None = None          # meta.generated_at of the first page (undocumented)
    source: SourceDates | None = None

    def retrieval(self) -> dict:
        return {"retrieved_at": self.retrieved_at.isoformat() if self.retrieved_at else None,
                "provider_generated_at": self.generated_at}


# --- row validation ------------------------------------------------------------------------


class Row:
    """Reads one raw row by documented field name, collecting reasons instead of raising."""

    def __init__(self, raw, kind: str, key_field: str, index: int):
        self.raw = raw if isinstance(raw, dict) else {}
        self.kind = kind
        self.reasons: list[str] = [] if isinstance(raw, dict) else ["row is not an object"]
        key = self.raw.get(key_field)
        self.key = key.strip()[:64] if isinstance(key, str) and key.strip() else f"#{index}"

    def _bad(self, name: str, why: str) -> None:
        self.reasons.append(f"{name}: {why}")

    def required_text(self, name: str, max_len: int = 64) -> str | None:
        v = self.text(name, max_len)
        if v is None and not any(r.startswith(f"{name}:") for r in self.reasons):
            self._bad(name, "missing")
        return v

    def text(self, name: str, max_len: int = 500) -> str | None:
        v = self.raw.get(name)
        if v is None:
            return None
        if not isinstance(v, str):
            self._bad(name, "must be a string")
            return None
        v = v.strip()
        if len(v) > max_len:
            self._bad(name, f"longer than {max_len} characters")
            return None
        return v or None

    def number(self, name: str) -> Decimal | None:
        v = self.raw.get(name)
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, Decimal)) or (
                isinstance(v, Decimal) and not v.is_finite()):
            self._bad(name, "must be a number")
            return None
        return Decimal(v)

    def amount(self, name: str) -> Decimal | None:
        v = self.number(name)
        if v is not None and v < 0:
            self._bad(name, "is negative")
            return None
        return v

    def count(self, name: str) -> int | None:
        v = self.number(name)
        if v is None:
            return None
        if v != v.to_integral_value() or v < 0:
            self._bad(name, "must be a whole number >= 0")
            return None
        return int(v)

    def flag(self, name: str) -> bool | None:
        v = self.raw.get(name)
        if v is None or isinstance(v, bool):
            return v
        self._bad(name, "must be true or false")
        return None

    def day(self, name: str) -> date | None:
        v = self.raw.get(name)
        if v is None:
            return None
        try:
            if not isinstance(v, str) or len(v) != 10:
                raise ValueError
            return date.fromisoformat(v)
        except ValueError:
            self._bad(name, "must be a YYYY-MM-DD date")
            return None

    def moment(self, name: str) -> datetime | None:
        v = self.raw.get(name)
        if v is None:
            return None
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00")) if isinstance(v, str) else None
        except ValueError:
            dt = None
        if dt is None or dt.tzinfo is None:
            self._bad(name, "must be a date-time with a time zone")
            return None
        return dt

    def currency(self, name: str, expected: str, *, needed: bool) -> str | None:
        v = self.text(name, 8)
        if v is None:
            if needed:
                self._bad(name, "missing for an amount")
            return None
        if v != expected:
            self._bad(name, f"{v[:3]} is not {expected}")
            return None
        return v

    def rejected(self) -> RejectedRecord | None:
        return RejectedRecord(self.kind, self.key, tuple(self.reasons[:10])) if self.reasons \
            else None


# --- records -------------------------------------------------------------------------------


@dataclass(frozen=True)
class AcListing:
    """/v1/catalog/listings: "Latest active listings". Its `price` has no currency field (R2),
    so it is not used: prices come from the live offer read, which states its currency."""

    sku: str
    asin: str | None
    title: str | None
    fulfillment_channel: str | None
    quantity: int | None
    snapshot_date: date | None


@dataclass(frozen=True)
class AcInventory:
    """/v1/inventory. There is NO unfulfillable or researching quantity in the schema (R8):
    those stay unknown (None), never 0."""

    sku: str
    asin: str | None
    fnsku: str | None
    condition: str | None
    fulfillable: int | None
    inbound_working: int | None
    inbound_shipped: int | None
    inbound_receiving: int | None
    reserved: int | None
    snapshot_date: date | None


@dataclass(frozen=True)
class AcOrder:
    """/v1/orders. Filtered by purchase date only; there is no last-updated time (R3)."""

    order_id: str
    purchase_date: datetime
    status: str
    fulfillment_channel: str | None
    sales_channel: str
    order_total: Decimal | None
    currency: str | None


@dataclass(frozen=True)
class AcOrderItem:
    """/v1/order-items. Whether `item_price_amount` is a unit or a line amount is undocumented,
    so it is kept here but not stored as our line amount."""

    order_item_id: str
    order_id: str
    seller_sku: str
    asin: str | None
    quantity: int
    item_price_amount: Decimal | None
    item_price_currency: str | None
    purchase_date: date | None


@dataclass(frozen=True)
class AcOfferRow:
    asin: str | None
    is_yours: bool | None
    buy_box_winner: bool | None
    listing_price: Decimal | None
    landed_price: Decimal | None
    currency: str | None
    total_offer_count: int | None


@dataclass(frozen=True)
class AcOfferSummary:
    """Derived by us from one live /v1/inventory/offer-listings read (no row time: observation
    time unknown). lowest_competitor = min landed price over rows with is_yours false."""

    asin: str
    our_price: Decimal
    currency: str
    buy_box_price: Decimal | None
    lowest_competitor_price: Decimal | None
    has_buy_box: bool
    offer_count: int


@dataclass(frozen=True)
class AcFeeEstimate:
    """/v1/finance/product-fee-estimates (view=current). All amounts per unit, in `currency`.
    The referral fee is an AMOUNT estimated for `your_price` / `sales_price`; it is not turned
    into a percentage (no documented calculation)."""

    sku: str
    asin: str | None
    fnsku: str | None
    currency: str | None
    estimated_fee_total: Decimal | None
    referral_fee_per_unit: Decimal | None
    fulfillment_fee_per_unit: Decimal | None
    your_price: Decimal | None
    sales_price: Decimal | None
    snapshot_date: date | None


# --- mappers: raw row -> record | RejectedRecord ---------------------------------------------


def map_listing(raw, i: int, *, currency: str) -> AcListing | RejectedRecord:
    r = Row(raw, "listing", "sku", i)
    rec = AcListing(sku=r.required_text("sku"), asin=r.text("asin", 32),
                    title=r.text("item_name"), fulfillment_channel=r.text("fulfillment_channel", 16),
                    quantity=r.count("quantity"), snapshot_date=r.day("snapshot_date"))
    r.number("price")  # type-checked only: no currency is documented for it
    return r.rejected() or rec


def map_inventory(raw, i: int, *, currency: str) -> AcInventory | RejectedRecord:
    r = Row(raw, "inventory", "sku", i)
    rec = AcInventory(
        sku=r.required_text("sku"), asin=r.text("asin", 32), fnsku=r.text("fnsku", 32),
        condition=r.text("condition", 64), fulfillable=r.count("fulfillable_quantity"),
        inbound_working=r.count("inbound_working_quantity"),
        inbound_shipped=r.count("inbound_shipped_quantity"),
        inbound_receiving=r.count("inbound_receiving_quantity"),
        reserved=r.count("reserved_quantity"), snapshot_date=r.day("snapshot_date"))
    return r.rejected() or rec


def map_order(raw, i: int, *, currency: str) -> AcOrder | RejectedRecord:
    r = Row(raw, "order", "order_id", i)
    order_id = r.required_text("order_id")
    purchased = r.moment("purchase_date")
    if purchased is None and "purchase_date" not in " ".join(r.reasons):
        r._bad("purchase_date", "missing")
    status = r.required_text("order_status", 32)
    if status is not None and status not in ORDER_STATUSES:
        r._bad("order_status", f"undocumented value '{code_value(status)}'")
    channel = r.text("fulfillment_channel", 16)
    if channel is not None and channel not in FULFILLMENT_CHANNELS:
        r._bad("fulfillment_channel", f"undocumented value '{code_value(channel)}'")
    sales_channel = r.required_text("sales_channel", 64)
    total = r.amount("order_total_amount")
    cur = r.currency("order_total_currency", currency, needed=total is not None)
    return r.rejected() or AcOrder(order_id, purchased, status, channel, sales_channel, total, cur)


def map_order_item(raw, i: int, *, currency: str) -> AcOrderItem | RejectedRecord:
    r = Row(raw, "order_item", "order_item_id", i)
    item_id, order_id = r.required_text("order_item_id"), r.required_text("order_id")
    sku = r.required_text("seller_sku")
    qty = r.count("quantity_ordered")
    if qty is None and not any(x.startswith("quantity_ordered:") for x in r.reasons):
        r._bad("quantity_ordered", "missing")
    price = r.amount("item_price_amount")
    cur = r.currency("item_price_currency", currency, needed=price is not None)
    return r.rejected() or AcOrderItem(item_id, order_id, sku, r.text("asin", 32), qty, price,
                                       cur, r.day("purchase_date"))


def map_offer_row(raw, i: int, *, currency: str) -> AcOfferRow | RejectedRecord:
    r = Row(raw, "offer", "asin", i)
    rec = AcOfferRow(asin=r.text("asin", 32), is_yours=r.flag("is_yours"),
                     buy_box_winner=r.flag("buy_box_winner"),
                     listing_price=r.amount("listing_price"),
                     landed_price=r.amount("landed_price"),
                     currency=None, total_offer_count=r.count("total_offer_count"))
    priced = rec.listing_price is not None or rec.landed_price is not None
    cur = r.currency("currency_code", currency, needed=priced)
    rejected = r.rejected()
    return rejected or AcOfferRow(**{**rec.__dict__, "currency": cur})


def map_fee_estimate(raw, i: int, *, currency: str) -> AcFeeEstimate | RejectedRecord:
    r = Row(raw, "fee_estimate", "sku", i)
    rec = dict(sku=r.required_text("sku"), asin=r.text("asin", 32), fnsku=r.text("fnsku", 32),
               estimated_fee_total=r.amount("estimated_fee_total"),
               referral_fee_per_unit=r.amount("estimated_referral_fee_per_unit"),
               fulfillment_fee_per_unit=r.amount("expected_fulfillment_fee_per_unit"),
               your_price=r.amount("your_price"), sales_price=r.amount("sales_price"),
               snapshot_date=r.day("snapshot_date"))
    amounts = any(rec[k] is not None for k in ("estimated_fee_total", "referral_fee_per_unit",
                                                "fulfillment_fee_per_unit", "your_price",
                                                "sales_price"))
    cur = r.currency("currency", currency, needed=amounts)
    return r.rejected() or AcFeeEstimate(currency=cur, **rec)


def summarize_offers(asin: str, rows: list[AcOfferRow],
                     warnings: list[str]) -> AcOfferSummary | None:
    """Our own offer, the Buy Box and competitors from one live read. Anything ambiguous or
    missing gives None (no quote) plus a warning - never a guessed value."""
    ours = [r for r in rows if r.is_yours is True]
    if len(ours) != 1:
        warnings.append(f"{asin}: {'no' if not ours else 'more than one'} own offer in the live "
                        "offer listings; no price quote")
        return None
    own = ours[0]
    if own.listing_price is None or own.currency is None:
        warnings.append(f"{asin}: own offer has no listing price; no price quote")
        return None
    if own.buy_box_winner is None:
        warnings.append(f"{asin}: Buy Box ownership not reported; no price quote")
        return None
    counts = {r.total_offer_count for r in rows if r.total_offer_count is not None}
    if len(counts) != 1:
        warnings.append(f"{asin}: total offer count {'missing' if not counts else 'inconsistent'}"
                        "; no price quote")
        return None
    winners = [r for r in rows if r.buy_box_winner is True]
    buy_box = winners[0].landed_price if len(winners) == 1 else None
    if len(winners) > 1:
        warnings.append(f"{asin}: several Buy Box winners reported; Buy Box price unknown")
    competitors = [r.landed_price for r in rows
                   if r.is_yours is False and r.landed_price is not None]
    return AcOfferSummary(asin=asin, our_price=own.listing_price, currency=own.currency,
                          buy_box_price=buy_box,
                          lowest_competitor_price=min(competitors) if competitors else None,
                          has_buy_box=own.buy_box_winner, offer_count=counts.pop())
