"""Live, read-only SP-API sync jobs (used only when APP_MODE=live; mock mode never calls these).

Recovery model (details in docs/SP_API_SYNC_RECOVERY.md):

ORDERS - incremental, resumable.
  * Time windows on lastUpdatedTime: [watermark - overlap, now - 3 min]. The window end is fixed
    when the window opens, so updates made while paging fall into the next window.
  * Each page's orders AND the checkpoint (next pagination token) are committed in ONE
    transaction. A crash, DB error or bad page leaves the checkpoint on the last fully saved
    page; nothing is skipped and re-reading a page is harmless (upsert by order id).
  * The watermark only advances when the last page of a window has been saved.
  * Expired/invalid pagination token (docs: expires after 24 h) -> the window restarts from its
    first page (idempotent), at most once per run; tokens older than 23 h are not used at all.
  * Rate-limit budget exhausted / page cap -> SyncPaused: status "partial", resumes next run.

LISTINGS and FBA INVENTORY - all-or-nothing snapshots.
  * All pages are fetched and validated first; only then is anything written (one transaction).
    An interrupted, malformed, looping or incomplete snapshot saves nothing and the next run
    starts again from page 1. (Inventory tokens expire after 30 s, so resuming is not possible.)

Every run: any rejected record -> require_clean() -> "suspect", nothing from that page saved.

CANCELLATION (watchdog timeout, scheduler stop, lost lock): ctx.checkpoint() runs before every
page request and before a snapshot's write phase, and every commit is checked too. Orders keep
every page committed before the cancellation (with its checkpoint); a cancelled snapshot saves
nothing.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.db import utcnow
from app.integrations.sp_api.http import SpApiRateLimited, SpApiRequestError
from app.integrations.sp_api.mapping import (
    InventoryRecord,
    ListingRecord,
    MappedPage,
    OrderRecord,
    require_clean,
)
from app.jobs.inventory_alerts import raise_inventory_alerts
from app.jobs.progress import SyncPaused
from app.jobs.runner import JobContext
from app.jobs.sanity import SuspectDataError, require_nonempty
from app.models import InventoryDetail, InventorySnapshot, Order, OrderItem, Product, SyncState
from app.services.alerts import resolve_cleared, upsert_alert

ORDERS_KEY = "sp_api:orders"
ORDER_BACKFILL_DAYS = 60
ORDER_WINDOW_OVERLAP = timedelta(minutes=15)
ORDER_WINDOW_END_LAG = timedelta(minutes=3)       # docs: lastUpdatedBefore >= 2 min before now
ORDER_TOKEN_MAX_AGE = timedelta(hours=23)         # docs: paginationToken expires after 24 h
ORDER_MAX_PAGES_PER_RUN = 50
ORDER_BEHIND_ALERT_AFTER = timedelta(hours=6)

LISTINGS_MAX_SKUS = 1000                          # documented searchListingsItems ceiling
SNAPSHOT_MAX_PAGES = 200


def _note_page(page: MappedPage, totals: dict) -> None:
    totals["warnings"] = totals.get("warnings", 0) + len(page.warnings)
    totals["personal_data_discarded"] = (totals.get("personal_data_discarded", 0)
                                         + page.personal_data_discarded)


def _personal_data_alert(ctx: JobContext, what: str, count: int) -> None:
    if count:
        upsert_alert(ctx.session, dedupe_key=f"sp_api:personal_data:{what}", category="automation",
                     severity="critical", title=f"{what}: unexpected buyer/recipient data",
                     message=f"{count} record(s) arrived with buyer/recipient blocks. They were "
                             "discarded unread; check that only FULFILLMENT,PROCEEDS is requested.",
                     data_source=ctx.settings.data_source)


def _check_token(token: str | None, seen: set[str], what: str) -> None:
    if token and token in seen:
        raise SuspectDataError(f"{what}: Amazon returned a pagination token that was already "
                               "used (pagination loop). Nothing from this run was saved.")


# --- orders --------------------------------------------------------------------------------


def _save_orders(s, records: list[OrderRecord], ds: str, now: datetime) -> tuple[int, int]:
    existing = {o.amazon_order_id: o for o in s.scalars(
        select(Order).where(Order.amazon_order_id.in_([r.order_id for r in records])))}
    created = updated = 0
    for r in records:
        lines = [OrderItem(sku=ln.seller_sku, quantity=ln.quantity,
                           item_price=float(ln.unit_price * ln.quantity)
                           if ln.unit_price is not None else None) for ln in r.lines]
        total = float(r.order_total) if r.order_total is not None else None
        o = existing.get(r.order_id)
        if o is None:
            s.add(Order(amazon_order_id=r.order_id, purchase_date=r.created_at, status=r.status,
                        fulfillment_channel=r.fulfillment_channel, order_total=total,
                        currency=r.currency, ship_state=None,  # never stored for live orders
                        data_source=ds, synced_at=now, items=lines))
            created += 1
        else:
            o.status, o.fulfillment_channel = r.status, r.fulfillment_channel
            o.order_total, o.currency, o.synced_at = total, r.currency, now
            o.items = lines  # replace lines (delete-orphan): re-reading a page is idempotent
            updated += 1
    s.flush()
    return created, updated


def _restart_window(state: SyncState) -> None:
    state.page_token, state.token_saved_at = None, None
    state.pages_done, state.records_in_window = 0, 0
    state.restarts += 1


def live_sync_orders(ctx: JobContext) -> dict:
    s, ds, reader = ctx.session, ctx.settings.data_source, ctx.clients.sp_api_reader()
    now = utcnow()
    state = s.get(SyncState, ORDERS_KEY)
    if state is None:
        state = SyncState(key=ORDERS_KEY, pages_done=0, records_in_window=0, restarts=0)
        s.add(state)
    first_sync = state.watermark is None
    run = {"complete": False, "pages_this_run": 0, "created": 0, "updated": 0,
           "restarts_this_run": 0}

    if state.window_end is None:
        start = (state.watermark - ORDER_WINDOW_OVERLAP if state.watermark
                 else now - timedelta(days=ORDER_BACKFILL_DAYS))
        end = now - ORDER_WINDOW_END_LAG
        if end <= start:
            s.commit()
            return {**run, "complete": True, "note": "no new time range to sync yet"}
        state.window_start, state.window_end, state.window_opened_at = start, end, now
        state.page_token, state.token_saved_at = None, None
        state.pages_done, state.records_in_window = 0, 0
        s.commit()
    elif state.page_token and state.token_saved_at and now - state.token_saved_at > ORDER_TOKEN_MAX_AGE:
        ctx.log.warning("orders: saved pagination token is older than 23 h; restarting window")
        _restart_window(state)
        run["restarts_this_run"] += 1
        s.commit()

    def progress() -> dict:
        return {**run, "window_start": state.window_start.isoformat(),
                "window_end": state.window_end.isoformat(), "pages_in_window": state.pages_done,
                "orders_in_window": state.records_in_window}

    seen: set[str] = set()
    restarted = False
    while True:
        ctx.checkpoint()  # before every page request: stop here if cancelled
        if run["pages_this_run"] >= ORDER_MAX_PAGES_PER_RUN:
            raise SyncPaused(f"page cap of {ORDER_MAX_PAGES_PER_RUN} reached", progress())
        token = state.page_token
        try:
            page = reader.orders_page(state.window_start, state.window_end, token)
        except SpApiRateLimited as e:
            _orders_behind_alert(ctx, state, now)
            s.commit()
            raise SyncPaused(f"rate limit: {e}", progress()) from None
        except SpApiRequestError:
            if token and not restarted:  # most likely an expired/invalid pagination token
                ctx.log.warning("orders: pagination token rejected; restarting window from page 1")
                _restart_window(state)
                run["restarts_this_run"] += 1
                restarted = True
                s.commit()
                continue
            raise
        run["pages_this_run"] += 1
        _note_page(page, run)
        require_clean(page, "Orders")
        if token:
            seen.add(token)
        _check_token(page.next_token, seen | ({token} if token else set()), "Orders")

        created, updated = _save_orders(s, page.records, ds, now)
        run["created"] += created
        run["updated"] += updated
        state.records_in_window += len(page.records)
        state.pages_done += 1
        _personal_data_alert(ctx, "Orders", page.personal_data_discarded)

        if page.next_token:
            state.page_token, state.token_saved_at = page.next_token, utcnow()
            s.commit()  # page data + checkpoint together
            continue

        if first_sync:
            known = s.scalar(select(func.count()).select_from(Order))
            require_nonempty("Orders", state.records_in_window, known=known - created, live=True)
        state.watermark = state.window_end
        state.window_start = state.window_end = state.window_opened_at = None
        state.page_token = state.token_saved_at = None
        result = {**run, "complete": True, "watermark": state.watermark.isoformat(),
                  "pages_in_window": state.pages_done, "orders_in_window": state.records_in_window}
        resolve_cleared(s, key_prefix="sync:orders_behind", active_keys=set())
        s.commit()
        return result


def _orders_behind_alert(ctx: JobContext, state: SyncState, now: datetime) -> None:
    if state.window_opened_at and now - state.window_opened_at > ORDER_BEHIND_ALERT_AFTER:
        upsert_alert(ctx.session, dedupe_key="sync:orders_behind", category="automation",
                     severity="warning", title="Order sync is behind",
                     message=f"The current order window has been open since "
                             f"{state.window_opened_at:%Y-%m-%d %H:%M} UTC ({state.pages_done} "
                             "page(s) saved). Order data after that point is incomplete.",
                     data_source=ctx.settings.data_source)


# --- listings (atomic snapshot) ------------------------------------------------------------


def _size_value(rec: ListingRecord) -> str | None:
    for name, value in rec.variation_values.items():
        if "size" in name.lower() and value:
            return value
    return None


def live_sync_catalog(ctx: JobContext) -> dict:
    s, ds, reader = ctx.session, ctx.settings.data_source, ctx.clients.sp_api_reader()
    totals: dict = {}
    records: dict[str, ListingRecord] = {}
    seen: set[str] = set()
    token, pages, reported = None, 0, None
    while True:
        ctx.checkpoint()  # before every page request: stop here if cancelled
        page = reader.listings_page(token)
        pages += 1
        _note_page(page, totals)
        require_clean(page, "Listings")
        if page.total_reported is not None:
            reported = page.total_reported
        for r in page.records:  # a SKU seen twice (updated while paging) keeps the newest
            if r.sku not in records or r.updated_at >= records[r.sku].updated_at:
                records[r.sku] = r
        if (reported or 0) > LISTINGS_MAX_SKUS or len(records) > LISTINGS_MAX_SKUS:
            raise SuspectDataError(
                f"Listings: more than {LISTINGS_MAX_SKUS} SKUs; searchListingsItems cannot page "
                "through them all (a Reports API sync is needed). Nothing was saved.")
        if not page.next_token:
            break
        if token:
            seen.add(token)
        _check_token(page.next_token, seen | ({token} if token else set()), "Listings")
        if pages >= SNAPSHOT_MAX_PAGES:
            raise SuspectDataError("Listings: page limit reached. Nothing was saved.")
        token = page.next_token

    ctx.checkpoint()  # all pages fetched: do not start writing if cancelled meanwhile
    known = s.scalar(select(func.count()).select_from(Product))
    require_nonempty("Listings", len(records), known=known, live=True)
    if reported is not None and reported != len(records):
        raise SuspectDataError(f"Listings: Amazon reported {reported} results but {len(records)} "
                               "unique SKUs were received. Nothing was saved.")

    existing = {p.sku: p for p in s.scalars(select(Product))}
    created = 0
    active: set[str] = set()
    for r in records.values():
        p = existing.get(r.sku)
        if p is None:
            p = Product(sku=r.sku, data_source=ds)
            s.add(p)
            created += 1
        # Only fields Amazon reports; costs, fees and floor/ceiling prices are never touched.
        p.asin, p.title, p.status = r.asin, r.title, r.status
        p.parent_sku, p.is_parent, p.variation_theme = r.parent_sku, r.is_parent, r.variation_theme
        p.size = _size_value(r)
        p.listing_issues = sum(r.issue_counts.values())
        p.current_price = float(r.price) if r.price is not None else None
        errors = r.issue_counts.get("ERROR", 0)
        if r.status in ("suppressed", "unknown") or errors:
            key = f"listing:{r.sku}"
            active.add(key)
            upsert_alert(
                s, dedupe_key=key, category="listing",
                severity="critical" if r.status == "suppressed" else "warning",
                title=f"Listing {r.sku} is {r.status}"
                      + (f" with {errors} error issue(s)" if errors else ""),
                message=(f"Amazon statuses: {', '.join(r.amazon_statuses) or 'none'}; "
                         f"issues: {r.issue_counts or 'none'}."),
                entity_type="product", entity_id=r.sku, data_source=ds)
    resolved = resolve_cleared(s, key_prefix="listing:", active_keys=active)
    _personal_data_alert(ctx, "Listings", totals.get("personal_data_discarded", 0))
    return {"complete": True, "pages": pages, "items": len(records), "created": created,
            "updated": len(records) - created, "listing_alerts": len(active),
            "resolved_alerts": resolved, "warnings": totals.get("warnings", 0)}


# --- FBA inventory (atomic snapshot) -------------------------------------------------------


def estimated_inbound(r: InventoryRecord) -> int | None:
    """Shipped + receiving only ("working" shipments can still change or be cancelled).
    Unknown if either stage is unreported. Never added to fulfillable stock."""
    if r.inbound_shipped is None or r.inbound_receiving is None:
        return None
    return r.inbound_shipped + r.inbound_receiving


def live_sync_inventory(ctx: JobContext) -> dict:
    s, ds, reader = ctx.session, ctx.settings.data_source, ctx.clients.sp_api_reader()
    now = utcnow()
    totals: dict = {}
    records: dict[str, InventoryRecord] = {}
    seen: set[str] = set()
    token, pages = None, 0
    while True:
        ctx.checkpoint()  # before every page request: stop here if cancelled
        page = reader.inventory_page(token)
        pages += 1
        _note_page(page, totals)
        require_clean(page, "FBA inventory")
        for r in page.records:
            if r.seller_sku in records:
                raise SuspectDataError(f"FBA inventory: SKU {r.seller_sku} appeared on two pages. "
                                       "Nothing was saved.")
            records[r.seller_sku] = r
        if not page.next_token:
            break
        if token:
            seen.add(token)
        _check_token(page.next_token, seen | ({token} if token else set()), "FBA inventory")
        if pages >= SNAPSHOT_MAX_PAGES:
            raise SuspectDataError("FBA inventory: page limit reached. Nothing was saved.")
        token = page.next_token

    ctx.checkpoint()  # all pages fetched: do not start writing if cancelled meanwhile
    sellable = s.scalar(select(func.count()).select_from(Product).where(
        Product.is_parent.is_(False)))
    require_nonempty("FBA inventory", len(records), known=sellable, live=True)

    for r in records.values():
        snap = InventorySnapshot(sku=r.seller_sku, captured_at=now, fulfillable=r.fulfillable,
                                 inbound=estimated_inbound(r), reserved=r.reserved,
                                 unfulfillable=r.unfulfillable, data_source=ds)
        s.add(snap)
        s.flush()
        s.add(InventoryDetail(snapshot_id=snap.id, inbound_working=r.inbound_working,
                              inbound_shipped=r.inbound_shipped,
                              inbound_receiving=r.inbound_receiving, researching=r.researching,
                              total_quantity=r.total))
    s.flush()
    alerts, resolved = raise_inventory_alerts(s, ctx.settings, now)
    return {"complete": True, "pages": pages, "skus": len(records), "alerts": alerts,
            "resolved_alerts": resolved, "warnings": totals.get("warnings", 0)}
