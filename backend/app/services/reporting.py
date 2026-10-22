"""Read-only aggregations for the dashboard."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import utcnow
from app.models import (
    AccountHealthSnapshot,
    Alert,
    JobRun,
    Order,
    OrderItem,
    PpcCampaign,
    PpcDailyMetric,
    Product,
)
from app.services.inventory import compute_replenishment


ORDER_TOTAL_NOTE = ("Live order totals are Amazon's proceeds.grandTotal. They are not confirmed "
                    "as revenue (tax/shipping treatment unverified) and are excluded from "
                    "financial KPIs.")


def order_summary(session: Session, days: int, now: datetime | None = None,
                  live: bool = False) -> dict:
    """Daily orders/units/revenue (UTC days), computed with GROUP BY instead of loading orders.

    live=True: "revenue" is None (not confirmed). The reported order totals are returned
    separately as "order_total" with a note, and orders without a total are counted."""
    now = now or utcnow()
    since = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    day = func.date(Order.purchase_date)  # stored as naive UTC, so this is the UTC calendar day
    in_window = Order.purchase_date >= since
    kept = in_window & (Order.status != "Canceled")
    per_day = {str(d): (n, rev) for d, n, rev in session.execute(
        select(day, func.count(), func.coalesce(func.sum(Order.order_total), 0.0))
        .where(kept).group_by(day))}
    units = {str(d): int(u) for d, u in session.execute(
        select(day, func.coalesce(func.sum(OrderItem.quantity), 0))
        .join(OrderItem, OrderItem.order_id == Order.id).where(kept).group_by(day))}
    status_counts = dict(session.execute(
        select(Order.status, func.count()).where(in_window).group_by(Order.status)).all())
    series = []
    for i in range(days):
        d = (since + timedelta(days=i)).date().isoformat()
        n, rev = per_day.get(d, (0, 0.0))
        series.append({"date": d, "orders": n, "units": units.get(d, 0), "revenue": round(rev, 2)})
    if live:
        missing = session.scalar(select(func.count()).select_from(Order).where(
            kept, Order.order_total.is_(None)))
        for row in series:
            row["order_total"], row["revenue"] = row["revenue"], None
        return {
            "days": days,
            "orders": sum(r["orders"] for r in series),
            "units": sum(r["units"] for r in series),
            "revenue": None,
            "order_total": round(sum(r["order_total"] for r in series), 2),
            "orders_without_total": missing,
            "order_total_note": ORDER_TOTAL_NOTE,
            "status_counts": status_counts,
            "daily": series,
        }
    return {
        "days": days,
        "orders": sum(r["orders"] for r in series),
        "units": sum(r["units"] for r in series),
        "revenue": round(sum(r["revenue"] for r in series), 2),
        "status_counts": status_counts,
        "daily": series,
    }


def ppc_summary(session: Session, days: int, now: datetime | None = None) -> dict:
    today = (now or utcnow()).date()
    since = today - timedelta(days=days)
    campaigns = {c.campaign_id: c for c in session.scalars(select(PpcCampaign))}
    metrics = session.scalars(select(PpcDailyMetric).where(PpcDailyMetric.date >= since)).all()
    agg: dict[str, dict] = {
        cid: {"impressions": 0, "clicks": 0, "spend": 0.0, "sales": 0.0, "orders": 0}
        for cid in campaigns
    }
    for m in metrics:
        a = agg.setdefault(m.campaign_id, {"impressions": 0, "clicks": 0, "spend": 0.0,
                                           "sales": 0.0, "orders": 0})
        a["impressions"] += m.impressions
        a["clicks"] += m.clicks
        a["spend"] += m.spend
        a["sales"] += m.sales
        a["orders"] += m.orders

    def ratios(a: dict) -> dict:
        return {
            **a,
            "spend": round(a["spend"], 2),
            "sales": round(a["sales"], 2),
            "acos": round(a["spend"] / a["sales"] * 100, 1) if a["sales"] else None,
            "roas": round(a["sales"] / a["spend"], 2) if a["spend"] else None,
            "ctr": round(a["clicks"] / a["impressions"] * 100, 2) if a["impressions"] else None,
            "cpc": round(a["spend"] / a["clicks"], 2) if a["clicks"] else None,
            "cvr": round(a["orders"] / a["clicks"] * 100, 1) if a["clicks"] else None,
        }

    rows = []
    for cid, a in agg.items():
        c = campaigns.get(cid)
        rows.append({
            "campaign_id": cid,
            "name": c.name if c else cid,
            "campaign_type": c.campaign_type if c else None,
            "targeting_type": c.targeting_type if c else None,
            "state": c.state if c else None,
            "daily_budget": c.daily_budget if c else None,
            "data_source": c.data_source if c else None,
            **ratios(a),
        })
    totals = {k: sum(a[k] for a in agg.values())
              for k in ("impressions", "clicks", "spend", "sales", "orders")}
    return {"days": days, "totals": ratios(totals),
            "campaigns": sorted(rows, key=lambda r: -r["spend"])}


def alert_counts(session: Session) -> dict:
    """Active = open + acknowledged (what the Alerts tab lists); unacknowledged = open only."""
    rows = session.execute(
        select(Alert.severity, Alert.status, func.count())
        .where(Alert.status.in_(("open", "acknowledged")))
        .group_by(Alert.severity, Alert.status)).all()
    by_severity: dict[str, int] = defaultdict(int)
    for sev, _status, n in rows:
        by_severity[sev] += n
    return {
        "active": sum(n for *_, n in rows),
        "unacknowledged": sum(n for _, st, n in rows if st == "open"),
        "active_by_severity": dict(by_severity),
    }


def overview(session: Session, settings: Settings) -> dict:
    sales = order_summary(session, 30, live=not settings.is_mock)
    ppc = ppc_summary(session, 30)
    inv = compute_replenishment(session, settings)
    health = session.scalar(
        select(AccountHealthSnapshot).order_by(AccountHealthSnapshot.captured_at.desc()).limit(1))
    failed_jobs_24h = session.scalar(
        select(func.count()).select_from(JobRun).where(
            JobRun.status.in_(("failed", "suspect")), JobRun.started_at >= utcnow() - timedelta(hours=24)))
    inv_status: dict[str, int] = defaultdict(int)
    for r in inv:
        inv_status[r.status] += 1
    return {
        "sales_30d": {k: sales[k] for k in ("orders", "units", "revenue")},
        "ppc_30d": {k: ppc["totals"][k] for k in ("spend", "sales", "acos", "roas")},
        "tacos_30d": round(ppc["totals"]["spend"] / sales["revenue"] * 100, 1)
        if sales["revenue"] else None,  # None in live mode: revenue is not confirmed
        "inventory_status": dict(inv_status),
        "account_health": {
            "status": health.status, "rating": health.account_health_rating,
            "captured_at": health.captured_at,
        } if health else None,
        "alerts": alert_counts(session),
        "failed_jobs_24h": failed_jobs_24h,
        "active_skus": session.scalar(select(func.count()).select_from(Product).where(
            Product.is_parent.is_(False), Product.status == "active")),
        "daily_sales": sales["daily"],
    }
