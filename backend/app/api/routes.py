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

from app import __version__, emergency_stop, operations, outbox
from app.api.deps import get_container, get_session
from app.audit import record_audit
from app.auth.deps import require
from app.auth.service import AuthContext, has_permission
from app.container import Container
from app.db import utcnow
from app.health_gate import evaluate_safely
from app.jobs.runner import UnknownJobError
from app.jobs.scheduler import SCHEDULER_LOCK
from app.models import (
    AccountHealthSnapshot,
    Alert,
    AuditLog,
    JobLock,
    JobRun,
    Order,
    PriceOperation,
    Product,
)
from app.safety import check_live_actor
from app.schemas import (
    AccountHealthOut,
    AlertOut,
    AuditOut,
    EmergencyStopIn,
    EmergencyStopOut,
    JobOut,
    JobRunOut,
    OrderOut,
    PriceChangeIn,
    PriceChangeOut,
    PriceOperationOut,
    PriceResolveIn,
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
AGENT_CENTRAL_NOTICE = ("LIVE MODE (Agent Central, read-only): data comes from the connected "
                        "Amazon account through Agent Central's read-only API. No change can be "
                        "made through it.")
PROVIDER_LABELS = {"mock": "Mock data (fictional)", "sp_api": "Amazon SP-API",
                   "agent_central": "Agent Central (read-only REST)"}


def provider_status(s: Session, settings) -> dict:
    """Where the data shown comes from, and what that source cannot provide. Never a secret."""
    name = settings.provider_label
    out = {"name": name, "label": PROVIDER_LABELS[name], "read_only": False,
           "unsupported": {}, "key_check": None}
    if settings.uses_agent_central:
        from app.integrations.agent_central.reader import UNSUPPORTED_CATEGORIES
        from app.jobs.live_agent_central import KEY_ALERT
        # The key is checked at the start of every sync job: a refusal leaves an open alert
        # (resolved by the next pass); a pass leaves its non-secret summary in the job result.
        refused = s.scalar(select(Alert).where(Alert.dedupe_key == KEY_ALERT,
                                               Alert.status.in_(("open", "acknowledged"))))
        passed = next((r for r in s.scalars(
            select(JobRun).where(JobRun.mode == settings.data_source,
                                 JobRun.job_name.in_(("sync_catalog", "sync_orders",
                                                      "sync_inventory", "sync_pricing")))
            .order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(20))
            if isinstance(r.result, dict) and isinstance(r.result.get("key_check"), dict)), None)
        if refused:
            check = {"status": "refused", "message": refused.message, "summary": None,
                     "checked_at": refused.last_seen_at}
        elif passed:
            check = {"status": "passed", "summary": passed.result["key_check"],
                     "checked_at": passed.finished_at or passed.started_at,
                     "message": "No Amazon-write or state-side-effect tool is configured for the "
                                "key (re-checked at the start of every sync)."}
        else:
            check = {"status": "not_checked", "summary": None, "checked_at": None,
                     "message": "The key has not been checked yet: no Agent Central sync has "
                                "run. Every sync checks it first and refuses a key that allows "
                                "writes."}
        out.update(read_only=True, unsupported=dict(UNSUPPORTED_CATEGORIES), key_check=check)
    return out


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
        "notice": MOCK_NOTICE if c.settings.is_mock else AGENT_CENTRAL_NOTICE
        if c.settings.uses_agent_central else
        "LIVE MODE: data comes from the connected Amazon account only.",
        "config": c.settings.public_summary(),
        "provider": provider_status(s, c.settings),
        "counts": {
            "products": s.scalar(select(func.count()).select_from(Product)),
            "orders": s.scalar(select(func.count()).select_from(Order)),
        },
        "alerts": reporting.alert_counts(s),
        "last_runs": [JobRunOut.model_validate(r) for r in last_runs],
        # Per-category freshness from the latest SUCCESSFUL sync (see services/freshness.py)
        "freshness": [f.to_dict() for f in data_freshness(
            s, c.runner.registry, unsupported=provider_status(s, c.settings)["unsupported"])],
        "scheduler": scheduler_status(s, c.settings),
        "emergency_stop": emergency_stop.read_state(c.session_factory).to_dict(),
        "operations": {
            "unresolved": s.scalar(select(func.count()).select_from(PriceOperation).where(
                PriceOperation.mode == c.settings.data_source,
                PriceOperation.state.in_(operations.UNRESOLVED))),
            "in_progress": s.scalar(select(func.count()).select_from(PriceOperation).where(
                PriceOperation.mode == c.settings.data_source,
                PriceOperation.state.in_(operations.IN_FLIGHT)))},
        "server_time": utcnow(),
    }


# --- emergency stop ------------------------------------------------------------------------


@router.get("/emergency-stop", response_model=EmergencyStopOut)
def get_emergency_stop(c: Container = Depends(get_container)):
    """Current state; an unreadable state is reported as active (it blocks mutations)."""
    return emergency_stop.read_state(c.session_factory).to_dict()


@router.post("/emergency-stop", response_model=EmergencyStopOut)
def set_emergency_stop(body: EmergencyStopIn, c: Container = Depends(get_container),
                       user: AuthContext = Depends(require("read"))):
    """Switch the stop on ('emergency_stop:activate': operator, admin) or off
    ('emergency_stop:deactivate': admin; live mode also needs a two-factor-verified session).
    Takes effect at once for every process; audited. Requests already sent are not recalled."""
    permission = "emergency_stop:activate" if body.active else "emergency_stop:deactivate"
    if not has_permission(user.role, permission):
        raise HTTPException(403, f"Role '{user.role}' is not allowed to do '{permission}'")
    if not body.active:
        check_live_actor(c.settings, "emergency_stop", role=user.role,
                         mfa_verified=user.mfa_verified)
    state, _outcome, _audit_id = emergency_stop.set_stop(
        c.session_factory, c.settings, active=body.active, reason=body.reason,
        actor=user.username, via="api")
    outbox.deliver_pending(c.session_factory, c.notifier)
    return state.to_dict()


def scheduler_status(s: Session, settings) -> dict:
    """Whether a scheduler process currently holds the singleton lock (it renews it every
    TTL/3 while alive). The owner token is never returned."""
    lock = s.get(JobLock, SCHEDULER_LOCK)
    now = utcnow()
    return {"enabled": settings.scheduler_enabled,
            "active": lock is not None and lock.expires_at > now,
            "acquired_at": lock.acquired_at if lock else None,
            "lock_expires_at": lock.expires_at if lock else None}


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
        actor_role=user.role, actor_mfa_verified=user.mfa_verified, notifier=c.notifier)
    return PriceChangeOut(**outcome.__dict__)


@router.get("/price-operations", response_model=list[PriceOperationOut])
def price_operations(s: Session = Depends(get_session), c: Container = Depends(get_container),
                     unresolved: bool = False, limit: int = Query(100, ge=1, le=500)):
    """Read-only view of real price changes (any signed-in role). Unresolved ones first."""
    q = select(PriceOperation).where(PriceOperation.mode == c.settings.data_source)
    if unresolved:
        q = q.where(PriceOperation.state.in_(operations.UNRESOLVED))
    rows = s.scalars(q.order_by(PriceOperation.id.desc()).limit(limit)).all()
    out = [operation_out(op) for op in rows]
    return sorted(out, key=lambda o: not o.unresolved)   # stable: newest first within each


def operation_out(op: PriceOperation) -> PriceOperationOut:
    detail = op.detail or {}
    return PriceOperationOut(
        operation_id=op.operation_id, sku=op.sku, state=op.state,
        unresolved=op.state in operations.UNRESOLVED, previous_price=op.expected_before,
        requested_price=op.target, observed_price=detail.get("observed_price"),
        category=detail.get("category"), created_at=op.created_at,
        submit_started_at=op.submit_started_at, response_at=op.response_at,
        verified_at=op.verified_at, finalized_at=op.finalized_at,
        next_step=operations.NEXT_STEPS.get(op.state, "Unknown state: check the audit log."))


@router.post("/pricing/{sku}/resolve")
def resolve_price_change(sku: str, body: PriceResolveIn, c: Container = Depends(get_container),
                         user: AuthContext = Depends(require("pricing:resolve"))):
    """Record the CHECKED real outcome (Seller Central) of the SKU's uncertain or mismatched
    price change. Admin only; live mode also needs a two-factor-verified session. Audited;
    nothing is sent."""
    check_live_actor(c.settings, "pricing", role=user.role, mfa_verified=user.mfa_verified)
    try:
        return pricing_svc.resolve_price_change(c.session_factory, c.settings, sku=sku,
                                                applied=body.applied, reason=body.reason,
                                                actor=user.username)
    except ValueError as e:
        raise HTTPException(422, str(e))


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
