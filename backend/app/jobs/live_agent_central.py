"""Live, read-only sync jobs for AMAZON_PROVIDER=agent_central (APP_MODE=live only).

Every job:
  * starts with the key check against GET /v1/account - on EVERY run, so a key whose
    configuration changed since the last run is noticed (rules: agent_central/reader.py
    check_account). A refusal raises a critical alert outside the run's transaction and no data
    is requested; the non-secret check summary is part of every result ("key_check");
  * reads EVERYTHING first, validates it, and only then writes, in one transaction. A rejected
    record makes the run "suspect"; an incomplete read (offset limit, "more rows possible") is
    recorded as "partial" with NOTHING saved and an alert - an incomplete snapshot never replaces
    a complete one;
  * returns, in its job result, the documented SOURCE dates of the rows (`source`) separately
    from the RETRIEVAL times (`retrieval`). The freshness panel shows both; a retrieval time is
    never presented as the age of Amazon's data (services/freshness.py).

What each job reads (all GET; nothing is ever written to Amazon or Agent Central):
  listings  /v1/catalog/listings          SKU, ASIN, title; "active listings" -> status active
  inventory /v1/inventory                 fulfillable, reserved, inbound stages per SKU
  orders    /v1/orders, /v1/order-items   by PURCHASE date: the last ORDER_REREAD_DAYS are read
                                          again on every run to pick up status changes (there is
                                          no last-updated filter)
  pricing   /v1/inventory/offer-listings  live, one call per ASIN: own price, Buy Box, offers
Account health and PPC are not offered through this provider; their jobs refuse explicitly.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import func, select

from app.db import utcnow
from app.integrations.agent_central.mapping import NO_SOURCE_TIME, AcOrder, ReadResult
from app.integrations.agent_central.reader import (
    ACCOUNT_HEALTH_UNSUPPORTED,
    AgentCentralAdvertisingApi,
    AgentCentralKeyUnverified,
    AgentCentralReader,
)
from app.integrations.base import LiveIntegrationNotImplemented, ProviderCapabilityUnsupported
from app.integrations.sp_api.mapping import MalformedRecordsError, RejectedRecord, require_clean
from app.jobs.inventory_alerts import raise_inventory_alerts
from app.jobs.progress import SyncPaused
from app.jobs.runner import JobContext
from app.jobs.sanity import require_nonempty
from app.models import InventoryDetail, InventorySnapshot, Order, OrderItem, PriceSnapshot, Product
from app.services.alerts import resolve_cleared, upsert_alert

KEY_ALERT = "agent_central:key_unverified"
EXCLUDED_ORDERS_ALERT = "agent_central:orders_excluded"
INCOMPLETE_ALERT = "agent_central:incomplete:"

ORDER_BACKFILL_DAYS = 60     # first sync
ORDER_REREAD_DAYS = 30       # every later sync re-reads this many days of purchases
ORDER_CHUNK_DAYS = 7         # one read per week of purchases keeps each under the offset limit
ITEM_DATE_MARGIN = timedelta(days=1)  # order-item dates are dates of unknown time zone basis


# --- shared --------------------------------------------------------------------------------


def _alert_now(ctx: JobContext, key: str, severity: str, title: str, message: str) -> None:
    """An alert that must survive the run's rollback (a refused or incomplete run)."""
    with ctx.session_factory() as s:
        upsert_alert(s, dedupe_key=key, category="automation", severity=severity, title=title,
                     message=message[:2000], data_source=ctx.settings.data_source)
        s.commit()


def _reader(ctx: JobContext) -> AgentCentralReader:
    """The reader, after a fresh key check (every run, never a cached approval)."""
    reader = ctx.clients.agent_central_reader()
    ctx.checkpoint()
    try:
        reader.verify_key()
    except AgentCentralKeyUnverified as e:
        _alert_now(ctx, KEY_ALERT, "critical", "Agent Central key not verified as read-only",
                   f"{e} No Agent Central sync runs until /v1/account shows a key with no "
                   "Amazon-write or state-side-effect tools (see the reasons above).")
        raise
    with ctx.session_factory() as s:
        resolve_cleared(s, key_prefix=KEY_ALERT, active_keys=set())
        s.commit()
    return reader


PAGING_NOTE = ("offset pagination is not snapshot-stable (vendor): rows can be skipped "
               "without any sign when the data changes during a multi-page read")


def _paging(pages: int, multi: bool | None = None) -> dict:
    multi = pages > 1 if multi is None else multi
    return {"pages": pages, "possibly_incomplete": multi, "note": PAGING_NOTE if multi else None}


def _require_complete(ctx: JobContext, what: str, *reads: ReadResult) -> None:
    for r in reads:
        if not r.complete:
            _alert_now(ctx, INCOMPLETE_ALERT + what, "warning",
                       f"Agent Central {what}: incomplete read",
                       f"The provider could not return every row ({r.incomplete_reason}). "
                       "Nothing from this run was saved; the previous data is kept.")
            raise SyncPaused(f"{what}: incomplete read ({r.incomplete_reason}); nothing saved",
                             {"complete": False, "saved": 0,
                              "incomplete_reason": r.incomplete_reason, "pages": r.pages})


def _clear_incomplete(ctx: JobContext, what: str) -> None:
    resolve_cleared(ctx.session, key_prefix=INCOMPLETE_ALERT + what, active_keys=set())


def _result(read: ReadResult, reader: AgentCentralReader, **extra) -> dict:
    return {"complete": True, "provider": "agent_central", "pages": read.pages,
            "paging": _paging(read.pages),
            "source": (read.source or NO_SOURCE_TIME).to_dict(), "retrieval": read.retrieval(),
            "key_check": reader.last_check.summary if reader.last_check else None,
            "warnings": len(read.warnings), **extra}


# --- listings ------------------------------------------------------------------------------


def live_sync_catalog(ctx: JobContext) -> dict:
    s, ds = ctx.session, ctx.settings.data_source
    reader = _reader(ctx)
    r = reader.listings(checkpoint=ctx.checkpoint)
    require_clean(r, "Agent Central listings")
    _require_complete(ctx, "listings", r)
    ctx.checkpoint()  # all pages fetched: do not start writing if cancelled meanwhile
    existing = {p.sku: p for p in s.scalars(select(Product))}
    require_nonempty("Listings", len(r.records), known=len(existing), live=True)

    created = 0
    for x in r.records:
        p = existing.get(x.sku)
        if p is None:
            p = Product(sku=x.sku, data_source=ds)
            s.add(p)
            created += 1
        # Documented fields only. Brand, variations, listing issues and the price are not
        # touched: the endpoint has no brand, variation or issue data, and its price has no
        # currency. Costs, fees and floor/ceiling prices are seller-maintained.
        p.asin, p.title = x.asin, x.title
        p.status = "active"  # the endpoint returns "latest active listings" only
    listed = {x.sku for x in r.records}
    active_alerts: set[str] = set()
    for p in existing.values():
        if p.sku in listed or p.is_parent:
            continue
        p.status = "unknown"  # no longer among the active listings: inactive or suppressed?
        key = f"listing:{p.sku}"
        active_alerts.add(key)
        upsert_alert(s, dedupe_key=key, category="listing", severity="warning",
                     title=f"Listing {p.sku} is not among the active listings",
                     message="Agent Central no longer reports it as active. It may be inactive "
                             "or suppressed; check Seller Central (status unknown).",
                     entity_type="product", entity_id=p.sku, data_source=ds)
    resolved = resolve_cleared(s, key_prefix="listing:", active_keys=active_alerts)
    _clear_incomplete(ctx, "listings")
    return _result(r, reader, items=len(r.records), created=created, updated=len(r.records) - created,
                   not_active=len(active_alerts), resolved_alerts=resolved,
                   not_provided=["brand", "variations", "listing issues",
                                 "price (no currency documented)"])


# --- FBA inventory -------------------------------------------------------------------------


def live_sync_inventory(ctx: JobContext) -> dict:
    s, ds = ctx.session, ctx.settings.data_source
    now = utcnow()
    reader = _reader(ctx)
    r = reader.inventory(checkpoint=ctx.checkpoint)
    require_clean(r, "Agent Central FBA inventory")
    _require_complete(ctx, "inventory", r)
    ctx.checkpoint()
    sellable = s.scalar(select(func.count()).select_from(Product).where(
        Product.is_parent.is_(False)))
    require_nonempty("FBA inventory", len(r.records), known=sellable, live=True)
    for x in r.records:
        # Shipped + receiving only, as for SP-API ("working" shipments can still change); unknown
        # if either is unreported. Unfulfillable/researching are not in the schema: unknown.
        inbound = (x.inbound_shipped + x.inbound_receiving
                   if x.inbound_shipped is not None and x.inbound_receiving is not None else None)
        snap = InventorySnapshot(sku=x.sku, captured_at=now, fulfillable=x.fulfillable,
                                 inbound=inbound, reserved=x.reserved, unfulfillable=None,
                                 data_source=ds)
        s.add(snap)
        s.flush()
        s.add(InventoryDetail(snapshot_id=snap.id, inbound_working=x.inbound_working,
                              inbound_shipped=x.inbound_shipped,
                              inbound_receiving=x.inbound_receiving, researching=None,
                              total_quantity=None))
    s.flush()
    alerts, resolved = raise_inventory_alerts(s, ctx.settings, now)
    _clear_incomplete(ctx, "inventory")
    return _result(r, reader, skus=len(r.records), alerts=alerts, resolved_alerts=resolved,
                   not_provided=["unfulfillable", "researching", "total"])


# --- orders --------------------------------------------------------------------------------


def _chunks(start: date, end: date) -> list[tuple[date, date]]:
    out, a = [], start
    while a <= end:
        b = min(a + timedelta(days=ORDER_CHUNK_DAYS - 1), end)
        out.append((a, b))
        a = b + timedelta(days=1)
    return out


def live_sync_orders(ctx: JobContext) -> dict:
    s, ds = ctx.session, ctx.settings.data_source
    now = utcnow()
    reader = _reader(ctx)
    today = now.date()
    first_sync = s.scalar(select(func.count()).select_from(Order)) == 0
    start = today - timedelta(days=ORDER_BACKFILL_DAYS if first_sync else ORDER_REREAD_DAYS)

    orders: dict[str, AcOrder] = {}
    lines: dict[str, dict] = {}       # order id -> {order item id: item}
    excluded: dict[str, int] = {}
    pages = 0
    multi_page = False
    first_read = None
    for a, b in _chunks(start, today):
        o = reader.orders(a, b, checkpoint=ctx.checkpoint)
        i = reader.order_items(a - ITEM_DATE_MARGIN, b + ITEM_DATE_MARGIN,
                               checkpoint=ctx.checkpoint)
        require_clean(o, "Agent Central orders")
        require_clean(i, "Agent Central order items")
        _require_complete(ctx, "orders", o, i)
        first_read = first_read or o
        pages += o.pages + i.pages
        multi_page = multi_page or o.pages > 1 or i.pages > 1
        kept, other = reader.amazon_orders(o.records)
        for channel, n in other.items():
            excluded[channel] = excluded.get(channel, 0) + n
        for rec in kept:
            orders[rec.order_id] = rec  # chunks do not overlap: an order appears once
        for item in i.records:  # items of orders outside this window are not needed
            lines.setdefault(item.order_id, {})[item.order_item_id] = item
    missing = [oid for oid in orders if oid not in lines]
    if missing:
        raise MalformedRecordsError("Agent Central orders", [
            RejectedRecord("order", oid, ("no order items returned for this order",))
            for oid in missing])

    ctx.checkpoint()
    known = s.scalar(select(func.count()).select_from(Order).where(
        Order.purchase_date >= datetime.combine(start, time.min, tzinfo=UTC)))
    require_nonempty("Orders", len(orders), known=known, live=first_sync)
    existing = {x.amazon_order_id: x for x in s.scalars(
        select(Order).where(Order.amazon_order_id.in_(list(orders))))} if orders else {}
    created = updated = 0
    for oid, rec in orders.items():
        # The meaning of item_price_amount (unit or line?) is undocumented: not stored as our
        # line amount. Quantities drive sales velocity.
        items = [OrderItem(sku=it.seller_sku, quantity=it.quantity, item_price=None)
                 for it in lines[oid].values()]
        total = float(rec.order_total) if rec.order_total is not None else None
        row = existing.get(oid)
        if row is None:
            s.add(Order(amazon_order_id=oid, purchase_date=rec.purchase_date, status=rec.status,
                        fulfillment_channel=rec.fulfillment_channel, order_total=total,
                        currency=rec.currency, ship_state=None, data_source=ds, synced_at=now,
                        items=items))
            created += 1
        else:
            row.status, row.fulfillment_channel = rec.status, rec.fulfillment_channel
            row.order_total, row.currency, row.synced_at = total, rec.currency, now
            row.items = items  # replace lines: re-reading the window is idempotent
            updated += 1
    s.flush()
    if excluded:  # never a silent exclusion: say what was left out and why
        listing = ", ".join(f"'{c}': {n}" for c, n in sorted(excluded.items()))
        upsert_alert(s, dedupe_key=EXCLUDED_ORDERS_ALERT, category="automation",
                     severity="warning",
                     title=f"Agent Central orders: {sum(excluded.values())} order(s) from other "
                           "sales channels not stored",
                     message=f"Purchased {start.isoformat()} to {today.isoformat()}, by sales "
                             f"channel: {listing}. Only '{reader.amazon_sales_channel}' "
                             "(AGENT_CENTRAL_AMAZON_SALES_CHANNEL, an unconfirmed assumption) is "
                             "stored. If amazon.com orders are among these, the setting is "
                             "wrong.",
                     data_source=ds)
    else:
        resolve_cleared(s, key_prefix=EXCLUDED_ORDERS_ALERT, active_keys=set())
    _clear_incomplete(ctx, "orders")
    return _result(first_read or ReadResult(), reader, pages=pages,
                   paging=_paging(pages, multi_page), window_start=start.isoformat(),
                   window_end=today.isoformat(), date_basis="purchase_date (UTC dates)",
                   orders=len(orders), created=created, updated=updated,
                   amazon_sales_channel=reader.amazon_sales_channel,
                   excluded_other_channels=sum(excluded.values()),
                   excluded_by_channel=excluded,
                   not_provided=["last-updated time (status changes are found by re-reading the "
                                 f"last {ORDER_REREAD_DAYS} days)", "item line amounts"])


# --- pricing (live per-ASIN read) ----------------------------------------------------------


def live_sync_pricing(ctx: JobContext) -> dict:
    s, ds = ctx.session, ctx.settings.data_source
    now = utcnow()
    reader = _reader(ctx)
    products = {p.sku: p for p in s.scalars(select(Product).where(
        Product.is_parent.is_(False), Product.asin.is_not(None)))}
    warnings: list[str] = []
    rejected: list[RejectedRecord] = []
    summaries = reader.price_quotes({sku: p.asin for sku, p in products.items()}, warnings,
                                    rejected, checkpoint=ctx.checkpoint)
    if rejected:
        raise MalformedRecordsError("Agent Central offer listings", rejected)
    ctx.checkpoint()
    require_nonempty("Pricing", len(summaries), known=len(products), live=True)

    active: set[str] = set()
    for sku in products.keys() - summaries.keys():  # no quote: an existing alert stays as it is
        active.add(f"pricing:buybox:{sku}")
    for sku, q in summaries.items():
        our = float(q.our_price)
        bb = float(q.buy_box_price) if q.buy_box_price is not None else None
        s.add(PriceSnapshot(sku=sku, captured_at=now, our_price=our, buy_box_price=bb,
                            lowest_competitor_price=float(q.lowest_competitor_price)
                            if q.lowest_competitor_price is not None else None,
                            has_buy_box=q.has_buy_box, offer_count=q.offer_count, data_source=ds))
        products[sku].current_price = our  # the live listing price Amazon shows for our offer
        if not q.has_buy_box:
            key = f"pricing:buybox:{sku}"
            active.add(key)
            upsert_alert(s, dedupe_key=key, category="pricing", severity="warning",
                         title=f"{sku}: Buy Box not held",
                         message=f"Our price ${our:.2f} vs Buy Box "
                                 f"{'unknown' if bb is None else f'${bb:.2f}'} "
                                 f"({q.offer_count} offers). Review only - no price was changed.",
                         entity_type="product", entity_id=sku, data_source=ds)
    resolved = resolve_cleared(s, key_prefix="pricing:buybox:", active_keys=active)
    return {"complete": True, "provider": "agent_central", "quotes": len(summaries),
            "unquoted": len(products) - len(summaries), "buy_box_lost": sum(
                1 for q in summaries.values() if not q.has_buy_box),
            "resolved_alerts": resolved, "warnings": len(warnings),
            "warning_samples": warnings[:5], "source": NO_SOURCE_TIME.to_dict(),
            "key_check": reader.last_check.summary if reader.last_check else None,
            "retrieval": {"retrieved_at": now.isoformat(), "provider_generated_at": None}}


# --- not offered through this provider -----------------------------------------------------


def live_check_account_health(ctx: JobContext) -> dict:
    raise ProviderCapabilityUnsupported(ACCOUNT_HEALTH_UNSUPPORTED)


def live_sync_ppc(ctx: JobContext) -> dict:
    raise LiveIntegrationNotImplemented(AgentCentralAdvertisingApi.REASON)
