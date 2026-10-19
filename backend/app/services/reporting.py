"""Read-only aggregations for the dashboard."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import utcnow
from app.models import AccountHealthSnapshot, Alert, JobRun, Order, PpcCampaign, PpcDailyMetric, Product
from app.services.inventory import compute_replenishment


def order_summary(session: Session, days: int, now: datetime | None = None) -> dict:
    now = now or utcnow()
    since = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    orders = session.scalars(select(Order).where(Order.purchase_date >= since)).all()
    by_day: dict[date, dict] = {}
    for i in range(days):
        d = (since + timedelta(days=i)).date()
        by_day[d] = {"date": d.isoformat(), "orders": 0, "units": 0, "revenue": 0.0}
    status_counts: dict[str, int] = defaultdict(int)
    for o in orders:
        status_counts[o.status] += 1
        if o.status == "Canceled":
            continue
        row = by_day.get(o.purchase_date.date())
        if row is None:
            continue
        row["orders"] += 1
        row["units"] += sum(i.quantity for i in o.items)
        row["revenue"] = round(row["revenue"] + o.order_total, 2)
    series = list(by_day.values())
    return {
        "days": days,
        "orders": sum(r["orders"] for r in series),
        "units": sum(r["units"] for r in series),
        "revenue": round(sum(r["revenue"] for r in series), 2),
        "status_counts": dict(status_counts),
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


def overview(session: Session, settings: Settings) -> dict:
    sales = order_summary(session, 30)
    ppc = ppc_summary(session, 30)
    inv = compute_replenishment(session, settings)
    health = session.scalar(
        select(AccountHealthSnapshot).order_by(AccountHealthSnapshot.captured_at.desc()).limit(1))
    open_alerts = session.execute(
        select(Alert.severity, func.count()).where(Alert.status == "open").group_by(Alert.severity)
    ).all()
    failed_jobs_24h = session.scalar(
        select(func.count()).select_from(JobRun).where(
            JobRun.status == "failed", JobRun.started_at >= utcnow() - timedelta(hours=24)))
    inv_status: dict[str, int] = defaultdict(int)
    for r in inv:
        inv_status[r.status] += 1
    return {
        "sales_30d": {k: sales[k] for k in ("orders", "units", "revenue")},
        "ppc_30d": {k: ppc["totals"][k] for k in ("spend", "sales", "acos", "roas")},
        "tacos_30d": round(ppc["totals"]["spend"] / sales["revenue"] * 100, 1)
        if sales["revenue"] else None,
        "inventory_status": dict(inv_status),
        "account_health": {
            "status": health.status, "rating": health.account_health_rating,
            "captured_at": health.captured_at,
        } if health else None,
        "open_alerts": {sev: n for sev, n in open_alerts},
        "failed_jobs_24h": failed_jobs_24h,
        "active_skus": session.scalar(select(func.count()).select_from(Product).where(
            Product.is_parent.is_(False), Product.status == "active")),
        "daily_sales": sales["daily"],
    }
