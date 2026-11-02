"""Built-in jobs. All of them are READ-ONLY with respect to the Amazon account (a job that ever
changes it must go through the guarded client, app/mutation_gate.py, like every other caller).

Each job pulls from an integration client (mock or live, chosen by APP_MODE), upserts into the
local database, and raises / resolves alerts. Re-running a job is safe (idempotent upserts).
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta

from sqlalchemy import func, insert, select, update

from app import outbox
from app.auth.service import purge_auth_records
from app.db import utcnow
from app.jobs.runner import JobContext, JobDefinition
from app.jobs.sanity import require_nonempty
from app.models import (
    AccountHealthSnapshot,
    InventorySnapshot,
    Order,
    OrderItem,
    PpcCampaign,
    PpcDailyMetric,
    PriceSnapshot,
    Product,
)
from app.notifications import Notifier
from app.services.alerts import resolve_cleared, upsert_alert
from app.jobs.inventory_alerts import raise_inventory_alerts

ORDER_BACKFILL_DAYS = 60     # first sync
ORDER_LOOKBACK_DAYS = 3      # later syncs re-read recent orders to pick up status changes
PPC_LOOKBACK_DAYS = 30
PPC_HIGH_ACOS_PCT = 40.0
PPC_HIGH_ACOS_MIN_SPEND = 50.0


def _live(name: str):
    from app.jobs import live_sp_api  # live-only module; imported lazily
    return getattr(live_sp_api, name)


def _agent_central(name: str):
    from app.jobs import live_agent_central  # AMAZON_PROVIDER=agent_central only
    return getattr(live_agent_central, name)


def _live_sync(ctx: JobContext, name: str) -> dict:
    """The live sync for the configured provider. Never falls back to another provider."""
    return (_agent_central(name) if ctx.settings.uses_agent_central else _live(name))(ctx)


def sync_catalog(ctx: JobContext) -> dict:
    if not ctx.settings.is_mock:
        return _live_sync(ctx, "live_sync_catalog")
    s, ds = ctx.session, ctx.settings.data_source
    items = ctx.clients.sp_api().list_catalog()
    existing = {p.sku: p for p in s.scalars(select(Product))}
    require_nonempty("Catalog", len(items), known=len(existing), live=not ctx.settings.is_mock)
    created = 0
    for it in items:
        p = existing.get(it.sku)
        if p is None:
            p = Product(sku=it.sku, data_source=ds)
            s.add(p)
            created += 1
        p.asin, p.title, p.brand, p.parent_sku = it.asin, it.title, it.brand, it.parent_sku
        p.is_parent, p.variation_theme, p.size = it.is_parent, it.variation_theme, it.size
        p.status, p.listing_issues, p.current_price = it.status, it.listing_issues, it.price
        p.min_price, p.max_price, p.unit_cost = it.min_price, it.max_price, it.unit_cost
        p.fba_fee, p.referral_fee_pct = it.fba_fee, it.referral_fee_pct

    active: set[str] = set()
    for it in items:
        if it.status == "suppressed" or it.listing_issues > 0:
            key = f"listing:{it.sku}"
            active.add(key)
            upsert_alert(
                s, dedupe_key=key, category="listing",
                severity="critical" if it.status == "suppressed" else "warning",
                title=f"Listing {it.sku} is {it.status}",
                message=f"{it.listing_issues} listing issue(s) reported for {it.sku}.",
                entity_type="product", entity_id=it.sku, data_source=ds)
    resolved = resolve_cleared(s, key_prefix="listing:", active_keys=active)
    return {"items": len(items), "created": created, "updated": len(items) - created,
            "listing_alerts": len(active), "resolved_alerts": resolved}


def sync_orders(ctx: JobContext) -> dict:
    if not ctx.settings.is_mock:
        return _live_sync(ctx, "live_sync_orders")
    s, ds = ctx.session, ctx.settings.data_source
    now = utcnow()
    latest = s.scalar(select(func.max(Order.purchase_date)))
    since = (now - timedelta(days=ORDER_BACKFILL_DAYS) if latest is None
             else latest - timedelta(days=ORDER_LOOKBACK_DAYS))
    dtos = ctx.clients.sp_api().list_orders(since, now)
    # The window overlaps orders we already hold, so an empty answer contradicts known data.
    known = s.scalar(select(func.count()).select_from(Order).where(Order.purchase_date >= since))
    require_nonempty("Orders", len(dtos), known=known, live=not ctx.settings.is_mock)
    # Bulk statements instead of per-row ORM objects: order volumes can be large.
    existing = {r.amazon_order_id: r for r in s.execute(
        select(Order.id, Order.amazon_order_id, Order.status, Order.order_total)
        .where(Order.purchase_date >= since - timedelta(days=1)))}
    new_orders: dict[str, dict] = {}
    new_items: dict[str, list] = {}
    updates: list[dict] = []
    for d in dtos:
        e = existing.get(d.amazon_order_id)
        if e is None:
            new_orders[d.amazon_order_id] = dict(
                amazon_order_id=d.amazon_order_id, purchase_date=d.purchase_date,
                status=d.status, fulfillment_channel=d.fulfillment_channel,
                order_total=d.order_total, currency=d.currency, ship_state=d.ship_state,
                data_source=ds, synced_at=now)
            new_items[d.amazon_order_id] = d.items
        elif e.status != d.status or e.order_total != d.order_total:
            updates.append({"id": e.id, "status": d.status, "order_total": d.order_total,
                            "synced_at": now})
    if new_orders:
        ids = s.execute(insert(Order).returning(Order.id, Order.amazon_order_id,
                                                sort_by_parameter_order=True),
                        list(new_orders.values())).all()
        s.execute(insert(OrderItem), [
            {"order_id": oid, "sku": i.sku, "quantity": i.quantity, "item_price": i.item_price}
            for oid, aid in ids for i in new_items[aid]])
    if updates:
        s.execute(update(Order), updates)
    return {"window_start": since.isoformat(), "fetched": len(dtos), "created": len(new_orders),
            "updated": len(updates)}


def sync_inventory(ctx: JobContext) -> dict:
    if not ctx.settings.is_mock:
        return _live_sync(ctx, "live_sync_inventory")
    s, ds = ctx.session, ctx.settings.data_source
    now = utcnow()
    rows = ctx.clients.sp_api().get_inventory()
    sellable = s.scalar(select(func.count()).select_from(Product).where(
        Product.is_parent.is_(False)))
    require_nonempty("FBA inventory", len(rows), known=sellable, live=not ctx.settings.is_mock)
    for r in rows:
        s.add(InventorySnapshot(sku=r.sku, captured_at=now, fulfillable=r.fulfillable,
                                inbound=r.inbound, reserved=r.reserved,
                                unfulfillable=r.unfulfillable, data_source=ds))
    s.flush()
    alerts, resolved = raise_inventory_alerts(s, ctx.settings, now)
    return {"skus": len(rows), "alerts": alerts, "resolved_alerts": resolved}


def sync_pricing(ctx: JobContext) -> dict:
    if ctx.settings.uses_agent_central:
        return _agent_central("live_sync_pricing")(ctx)
    s, ds = ctx.session, ctx.settings.data_source
    now = utcnow()
    skus = list(s.scalars(select(Product.sku).where(Product.is_parent.is_(False))))
    quotes = ctx.clients.sp_api().get_pricing(skus)
    require_nonempty("Pricing", len(quotes), known=len(skus), live=False)  # no SKUs -> nothing asked
    active: set[str] = set()
    for q in quotes:
        s.add(PriceSnapshot(sku=q.sku, captured_at=now, our_price=q.our_price,
                            buy_box_price=q.buy_box_price,
                            lowest_competitor_price=q.lowest_competitor_price,
                            has_buy_box=q.has_buy_box, offer_count=q.offer_count, data_source=ds))
        if not q.has_buy_box:
            key = f"pricing:buybox:{q.sku}"
            active.add(key)
            upsert_alert(s, dedupe_key=key, category="pricing", severity="warning",
                         title=f"{q.sku}: Buy Box not held",
                         message=f"Our price ${q.our_price:.2f} vs Buy Box ${q.buy_box_price:.2f} "
                                 f"({q.offer_count} offers). Review only - no price was changed.",
                         entity_type="product", entity_id=q.sku, data_source=ds)
    resolved = resolve_cleared(s, key_prefix="pricing:buybox:", active_keys=active)
    return {"quotes": len(quotes), "buy_box_lost": len(active), "resolved_alerts": resolved}


def check_account_health(ctx: JobContext) -> dict:
    if ctx.settings.uses_agent_central:  # unsupported there: refuses, never estimates
        return _agent_central("live_check_account_health")(ctx)
    s, ds = ctx.session, ctx.settings.data_source
    h = ctx.clients.sp_api().get_account_health()
    if h.account_health_rating < 200 or h.order_defect_rate >= 0.01:
        status = "critical"
    elif h.account_health_rating < 250 or h.order_defect_rate >= 0.0075:
        status = "at_risk"
    else:
        status = "healthy"
    s.add(AccountHealthSnapshot(captured_at=utcnow(), status=status, data_source=ds,
                                **asdict(h)))
    checks = [
        ("rating", status != "healthy", "critical" if status == "critical" else "warning",
         "Account health is " + status,
         f"Account Health Rating {h.account_health_rating}, ODR {h.order_defect_rate:.2%}."),
        ("policy", h.policy_violations > 0, "warning", "Policy violations reported",
         f"{h.policy_violations} policy violation(s) need review."),
        ("ip", h.ip_complaints > 0, "critical", "IP complaints reported",
         f"{h.ip_complaints} intellectual-property complaint(s)."),
        ("suppressed", h.listing_suppressions > 0, "warning", "Suppressed listings",
         f"{h.listing_suppressions} listing(s) suppressed."),
    ]
    active: set[str] = set()
    for code, triggered, sev, title, msg in checks:
        if triggered:
            key = f"account_health:{code}"
            active.add(key)
            upsert_alert(s, dedupe_key=key, category="account_health", severity=sev,
                         title=title, message=msg, data_source=ds)
    resolve_cleared(s, key_prefix="account_health:", active_keys=active)
    return {"status": status, "rating": h.account_health_rating, "alerts": len(active)}


def sync_ppc(ctx: JobContext) -> dict:
    if ctx.settings.uses_agent_central:  # not built for this provider: refuses
        return _agent_central("live_sync_ppc")(ctx)
    s, ds = ctx.session, ctx.settings.data_source
    api = ctx.clients.ads_api()
    campaigns = api.list_campaigns()
    existing = {c.campaign_id: c for c in s.scalars(select(PpcCampaign))}
    # A live account may genuinely have no campaigns yet, so only contradictions are suspect.
    require_nonempty("PPC campaigns", len(campaigns), known=len(existing), live=False)
    for c in campaigns:
        row = existing.get(c.campaign_id) or PpcCampaign(campaign_id=c.campaign_id, data_source=ds)
        if c.campaign_id not in existing:
            s.add(row)
        row.name, row.campaign_type, row.targeting_type = c.name, c.campaign_type, c.targeting_type
        row.state, row.daily_budget = c.state, c.daily_budget

    today = utcnow().date()
    start = today - timedelta(days=PPC_LOOKBACK_DAYS)
    metrics = api.get_campaign_metrics(start, today)
    enabled = sum(1 for c in campaigns if c.state == "enabled")
    require_nonempty("PPC metrics", len(metrics), known=enabled, live=False)
    have = {(m.campaign_id, m.date): m for m in s.scalars(
        select(PpcDailyMetric).where(PpcDailyMetric.date >= start))}
    totals: dict[str, list[float]] = {}
    for m in metrics:
        row = have.get((m.campaign_id, m.date))
        if row is None:
            row = PpcDailyMetric(campaign_id=m.campaign_id, date=m.date, data_source=ds)
            s.add(row)
        row.impressions, row.clicks, row.spend = m.impressions, m.clicks, m.spend
        row.sales, row.orders = m.sales, m.orders
        t = totals.setdefault(m.campaign_id, [0.0, 0.0])
        t[0] += m.spend
        t[1] += m.sales

    active: set[str] = set()
    names = {c.campaign_id: c.name for c in campaigns}
    for cid, (spend, sales) in totals.items():
        acos = spend / sales * 100 if sales else None
        if spend >= PPC_HIGH_ACOS_MIN_SPEND and (acos is None or acos > PPC_HIGH_ACOS_PCT):
            key = f"ppc:high_acos:{cid}"
            active.add(key)
            upsert_alert(s, dedupe_key=key, category="ppc", severity="warning",
                         title=f"High ACoS: {names.get(cid, cid)}",
                         message=(f"{PPC_LOOKBACK_DAYS}-day spend ${spend:.2f}, sales ${sales:.2f}, "
                                  f"ACoS {'n/a' if acos is None else f'{acos:.1f}%'}. "
                                  "Analysis only - no campaign was changed."),
                         entity_type="campaign", entity_id=cid, data_source=ds)
    resolved = resolve_cleared(s, key_prefix="ppc:high_acos:", active_keys=active)
    return {"campaigns": len(campaigns), "metric_rows": len(metrics),
            "high_acos_alerts": len(active), "resolved_alerts": resolved}


def reconcile_price_changes(ctx: JobContext) -> dict:
    """Verify uncertain price changes by reading prices back (never resends anything); escalate
    ones unverified past PRICE_UNCONFIRMED_ALERT_MINUTES. See services/pricing.py."""
    from app.services import pricing
    notifier = Notifier(ctx.settings)
    # First classify operations whose process died (not_sent / uncertain / applied).
    recovered = pricing.recover_interrupted_operations(ctx.session_factory, ctx.settings,
                                                       notifier=notifier)
    counts, queued = pricing.reconcile_price_changes(
        ctx.session, ctx.settings, ctx.clients.sp_api, checkpoint=ctx.checkpoint,
        job_run_id=ctx.run_id)
    if queued:
        outbox.deliver_pending(ctx.session_factory, notifier, ids=queued)
    return {**counts, "recovered": recovered}


def deliver_notifications(ctx: JobContext) -> dict:
    """Retry queued notifications whose webhook delivery has not succeeded (app/outbox.py)."""
    return outbox.deliver_pending(ctx.session_factory, Notifier(ctx.settings), limit=50)


def cleanup_auth(ctx: JobContext) -> dict:
    """Housekeeping only (local tables, never Amazon): bounded, safe to repeat."""
    return purge_auth_records(ctx.session, ctx.settings, utcnow())


# Watchdog limits (JobRunner): a run is cancelled after max_runtime_seconds, or after
# stall_seconds without progress. Progress = each attempt start, each ctx.checkpoint() (the live
# syncs call it before every Amazon page) and each commit. Mock runs of every job finish in
# about a second.
#  * Live SP-API syncs keep the default stall limit, stall_budget_seconds(): the longest ONE page
#    request may legitimately take with the client's rate-limit wait and retries (about 18.5 min
#    with the default SP_API_* settings). Their 1 h maximum is far above a normal run: orders read
#    at most 50 pages per run (in practice the 20-request burst, then the run pauses because the
#    next slot is beyond SP_API_MAX_WAIT_SECONDS); listings and inventory snapshots read at most
#    200 pages at 5 and 2 requests/s (well under 2 minutes without retries).
#  * Pricing, account health and PPC have no live SP-API integration yet (live mode refuses at
#    once), so their work is local: 5 min without progress or 15 min in total is already
#    abnormal. With AMAZON_PROVIDER=agent_central, pricing makes one live read per ASIN and
#    checkpoints before each; a single read held up for more than 5 min by throttling and
#    retries is cancelled by the watchdog, and the run saves nothing (pricing is all-or-nothing).
#    The other Agent Central syncs keep the default stall limit, which is longer than one read's
#    worst case. Account health and PPC refuse at once there. Revisit these limits together with
#    their live integrations.
#  * cleanup_auth only deletes bounded batches (1000 rows) in the local database.
LOCAL_ONLY = dict(max_runtime_seconds=900, stall_seconds=300)

JOBS: dict[str, JobDefinition] = {
    j.name: j
    for j in [
        JobDefinition("sync_catalog", "Pull listings + variations, flag listing issues",
                      sync_catalog, interval_minutes=360, max_runtime_seconds=3600),
        JobDefinition("sync_orders", "Pull new/updated orders", sync_orders, interval_minutes=30,
                      max_runtime_seconds=3600),
        JobDefinition("sync_inventory", "Snapshot FBA inventory, replenishment alerts",
                      sync_inventory, interval_minutes=60, max_runtime_seconds=3600),
        JobDefinition("sync_pricing", "Snapshot prices + Buy Box status", sync_pricing,
                      interval_minutes=60, **LOCAL_ONLY),
        JobDefinition("check_account_health", "Snapshot account health metrics",
                      check_account_health, interval_minutes=360, **LOCAL_ONLY),
        JobDefinition("sync_ppc", "Pull campaigns + daily metrics, ACoS alerts", sync_ppc,
                      interval_minutes=360, **LOCAL_ONLY),
        JobDefinition("cleanup_auth", "Delete expired sessions and stale login throttles",
                      cleanup_auth, interval_minutes=60, max_runtime_seconds=600,
                      stall_seconds=300),
        JobDefinition("reconcile_price_changes",
                      "Verify uncertain price changes by reading prices back (never resends)",
                      reconcile_price_changes, interval_minutes=15, **LOCAL_ONLY),
        JobDefinition("deliver_notifications", "Retry queued webhook notifications",
                      deliver_notifications, interval_minutes=15, **LOCAL_ONLY),
    ]
}

# Order matters: catalog before inventory/pricing, orders before inventory (velocity).
SEED_ORDER = ["sync_catalog", "sync_orders", "sync_inventory", "sync_pricing",
              "check_account_health", "sync_ppc", "cleanup_auth", "reconcile_price_changes",
              "deliver_notifications"]
