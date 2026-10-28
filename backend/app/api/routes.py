"""REST API consumed by the dashboard. Read endpoints never call Amazon - they read the local DB.

Every route on `router` requires a logged-in session (router-level dependency), so a new route
cannot be added without authentication by accident. Only `public_router` is open.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import __version__
from app.api.deps import get_container, get_session
from app.audit import record_audit
from app.auth.deps import require
from app.auth.service import AuthContext, has_permission
from app.container import Container
from app.db import utcnow
from app.health_gate import evaluate_safely
from app.jobs.runner import UnknownJobError
from app.models import AccountHealthSnapshot, Alert, AuditLog, JobRun, Order, Product
from app.schemas import (
    AccountHealthOut,
    AlertOut,
    AuditOut,
    JobOut,
    JobRunOut,
    OrderOut,
    PriceChangeIn,
    PriceChangeOut,
    PricingRowOut,
    ProductGroupOut,
    ProductOut,
    ReplenishmentOut,
)
from app.services import pricing as pricing_svc
from app.services import reporting
from app.services.freshness import data_freshness
from app.services.inventory import compute_replenishment

public_router = APIRouter(prefix="/api")
router = APIRouter(prefix="/api", dependencies=[Depends(require("read"))])

MOCK_NOTICE = ("MOCK MODE: all data is fictional demo data generated locally. "
               "No Amazon account is connected and no real changes are made.")


# --- system --------------------------------------------------------------------------------


@public_router.get("/health")
def health():
    return {"ok": True}


@router.get("/status")
def status(c: Container = Depends(get_container), s: Session = Depends(get_session)):
    last_runs = s.scalars(select(JobRun).order_by(JobRun.started_at.desc()).limit(10)).all()
    return {
        "version": __version__,
        "mode": c.settings.app_mode.value,
        "notice": MOCK_NOTICE if c.settings.is_mock else
        "LIVE MODE: data comes from the connected Amazon account only.",
        "config": c.settings.public_summary(),
        "counts": {
            "products": s.scalar(select(func.count()).select_from(Product)),
            "orders": s.scalar(select(func.count()).select_from(Order)),
        },
        "alerts": reporting.alert_counts(s),
        "last_runs": [JobRunOut.model_validate(r) for r in last_runs],
        # Per-category freshness from the latest SUCCESSFUL sync (see services/freshness.py)
        "freshness": [f.to_dict() for f in data_freshness(s, c.runner.registry)],
        "server_time": utcnow(),
    }


@router.get("/overview")
def overview(c: Container = Depends(get_container), s: Session = Depends(get_session)):
    return reporting.overview(s, c.settings)


# --- catalog -------------------------------------------------------------------------------


@router.get("/products", response_model=list[ProductGroupOut])
def products(s: Session = Depends(get_session)):
    rows = s.scalars(select(Product).order_by(Product.sku)).all()
    parents = {p.sku: p for p in rows if p.is_parent}
    children: dict[str | None, list[Product]] = defaultdict(list)
    for p in rows:
        if not p.is_parent:
            children[p.parent_sku].append(p)
    groups = [ProductGroupOut(parent=ProductOut.model_validate(par),
                              children=[ProductOut.model_validate(c) for c in children[sku]])
              for sku, par in parents.items()]
    groups += [ProductGroupOut(parent=None, children=[ProductOut.model_validate(c)])
               for c in children[None]]
    return groups


# --- orders --------------------------------------------------------------------------------


@router.get("/orders", response_model=list[OrderOut])
def orders(s: Session = Depends(get_session), limit: int = Query(100, ge=1, le=1000),
           status: str | None = None, sku: str | None = None):
    q = select(Order).order_by(Order.purchase_date.desc()).limit(limit)
    if status:
        q = q.where(Order.status == status)
    if sku:
        from app.models import OrderItem
        q = q.where(Order.items.any(OrderItem.sku == sku))
    return s.scalars(q).all()


@router.get("/orders/summary")
def orders_summary(s: Session = Depends(get_session), days: int = Query(30, ge=1, le=365),
                   c: Container = Depends(get_container)):
    return reporting.order_summary(s, days, live=not c.settings.is_mock)


# --- inventory -----------------------------------------------------------------------------


@router.get("/inventory", response_model=list[ReplenishmentOut])
def inventory(c: Container = Depends(get_container), s: Session = Depends(get_session)):
    return [r.to_dict() for r in compute_replenishment(s, c.settings)]


# --- pricing -------------------------------------------------------------------------------


@router.get("/pricing", response_model=list[PricingRowOut])
def pricing(s: Session = Depends(get_session)):
    snaps = pricing_svc.latest_prices(s)
    out = []
    for p in s.scalars(select(Product).where(Product.is_parent.is_(False)).order_by(Product.sku)):
        snap = snaps.get(p.sku)
        margin = pricing_svc.unit_margin(p, p.current_price)
        out.append(PricingRowOut(
            sku=p.sku, title=p.title, size=p.size, current_price=p.current_price,
            min_price=p.min_price, max_price=p.max_price,
            buy_box_price=snap.buy_box_price if snap else None,
            lowest_competitor_price=snap.lowest_competitor_price if snap else None,
            has_buy_box=snap.has_buy_box if snap else None,
            offer_count=snap.offer_count if snap else None,
            unit_margin=margin,
            margin_pct=round(margin / p.current_price * 100, 1)
            if margin is not None and p.current_price else None,
            captured_at=snap.captured_at if snap else None, data_source=p.data_source))
    return out


@router.post("/pricing/{sku}/price-change", response_model=PriceChangeOut)
def price_change(sku: str, body: PriceChangeIn, c: Container = Depends(get_container),
                 user: AuthContext = Depends(require("pricing:propose"))):
    """Guarded price change. Defaults to dry_run=true. Errors map to 403/404/409/422/501/502.
    Dry runs need 'pricing:propose' (operator, admin); applying needs 'pricing:apply' (admin)."""
    if not body.dry_run and not has_permission(user.role, "pricing:apply"):
        raise HTTPException(403, f"Role '{user.role}' is not allowed to do 'pricing:apply'")
    outcome = pricing_svc.change_price(
        c.session_factory, c.settings, c.clients.sp_api, sku=sku, new_price=body.new_price,
        reason=body.reason, actor=user.username, dry_run=body.dry_run,
        actor_role=user.role, actor_mfa_verified=user.mfa_verified)
    return PriceChangeOut(**outcome.__dict__)


# --- account health ------------------------------------------------------------------------


@router.get("/account-health")
def account_health(s: Session = Depends(get_session), c: Container = Depends(get_container)):
    """`gate`: whether a real marketplace change would be allowed now (app/health_gate.py)."""
    rows = s.scalars(select(AccountHealthSnapshot)
                     .order_by(AccountHealthSnapshot.captured_at.desc()).limit(30)).all()
    return {"latest": AccountHealthOut.model_validate(rows[0]) if rows else None,
            "history": [AccountHealthOut.model_validate(r) for r in rows],
            "gate": evaluate_safely(c.session_factory, c.settings,
                                    c.runner.registry).to_dict()}


# --- ppc -----------------------------------------------------------------------------------


@router.get("/ppc")
def ppc(s: Session = Depends(get_session), days: int = Query(30, ge=1, le=90)):
    return reporting.ppc_summary(s, days)


# --- alerts --------------------------------------------------------------------------------


@router.get("/alerts", response_model=list[AlertOut])
def alerts(s: Session = Depends(get_session), status: str | None = Query("active"),
           limit: int = Query(200, ge=1, le=1000)):
    q = select(Alert).order_by(Alert.last_seen_at.desc()).limit(limit)
    if status == "active":
        q = q.where(Alert.status.in_(("open", "acknowledged")))
    elif status and status != "all":
        q = q.where(Alert.status == status)
    return s.scalars(q).all()


@router.post("/alerts/{alert_id}/acknowledge", response_model=AlertOut)
def acknowledge(alert_id: int, s: Session = Depends(get_session),
                c: Container = Depends(get_container),
                user: AuthContext = Depends(require("alerts:acknowledge"))):
    a = s.get(Alert, alert_id)
    if a is None:
        raise HTTPException(404, "Alert not found")
    if a.status == "open":
        a.status, a.acknowledged_at = "acknowledged", utcnow()
        s.commit()
        record_audit(c.session_factory, actor=user.username, action="alert_acknowledge",
                     mode=c.settings.data_source, outcome="applied", entity_type="alert",
                     entity_id=str(a.id), before={"status": "open"},
                     after={"status": "acknowledged"}, details={"title": a.title})
    return a


# --- automation ----------------------------------------------------------------------------


@router.get("/jobs", response_model=list[JobOut])
def jobs(c: Container = Depends(get_container), s: Session = Depends(get_session)):
    out = []
    for j in c.runner.registry.values():
        last = s.scalar(select(JobRun).where(JobRun.job_name == j.name)
                        .order_by(JobRun.started_at.desc()).limit(1))
        out.append(JobOut(name=j.name, description=j.description,
                          interval_minutes=j.interval_minutes, mutates_account=j.mutates_account,
                          last_run=JobRunOut.model_validate(last) if last else None))
    return out


@router.get("/jobs/runs", response_model=list[JobRunOut])
def job_runs(s: Session = Depends(get_session), job_name: str | None = None,
             limit: int = Query(50, ge=1, le=500)):
    q = select(JobRun).order_by(JobRun.started_at.desc()).limit(limit)
    if job_name:
        q = q.where(JobRun.job_name == job_name)
    return s.scalars(q).all()


@router.post("/jobs/{name}/run")
def run_job(name: str, c: Container = Depends(get_container),
            user: AuthContext = Depends(require("jobs:run"))):
    """Runs synchronously. 200 = succeeded/duplicate, 409 = already running,
    502 = failed or suspect (upstream data rejected, nothing saved)."""
    try:
        r = c.runner.run(name, trigger="api")
    except UnknownJobError:
        raise HTTPException(404, f"Unknown job '{name}'")
    record_audit(c.session_factory, actor=user.username, action="job_run_manual",
                 mode=c.settings.data_source, outcome=r.status, entity_type="job",
                 entity_id=name, details={"error": r.error_message} if r.error_message else None,
                 job_run_id=r.id)
    # 202 = progress saved, more pages next run (sync incomplete, not a success)
    code = {"succeeded": 200, "skipped_duplicate": 200, "partial": 202,
            "skipped_locked": 409}.get(r.status, 502)
    return JSONResponse(status_code=code, content={
        "id": r.id, "job_name": r.job_name, "status": r.status, "attempts": r.attempts,
        "error_type": r.error_type, "error_message": r.error_message, "result": r.result})


@router.get("/audit", response_model=list[AuditOut],
            dependencies=[Depends(require("audit:read"))])
def audit(s: Session = Depends(get_session), limit: int = Query(100, ge=1, le=1000),
          since_hours: int | None = Query(None, ge=1)):
    q = select(AuditLog).order_by(AuditLog.ts.desc()).limit(limit)
    if since_hours:
        q = q.where(AuditLog.ts >= utcnow() - timedelta(hours=since_hours))
    return s.scalars(q).all()
