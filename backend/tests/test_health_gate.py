"""Milestone 8 step 2: the account-health gate. No marketplace mutation unless the latest
account-health snapshot is healthy, current, from this mode and not contradicted by a later
failed check. Mock / test databases only; Amazon is never contacted."""

import re
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text

from app import health_gate
from app.db import utcnow
from app.health_gate import AccountHealthBlocked, evaluate, evaluate_safely
from app.integrations.base import MutationResult
from app.integrations.factory import ClientFactory
from app.jobs.definitions import JOBS
from app.jobs.runner import JobDefinition
from app.models import AuditLog, JobLock, JobRun, Product
from app.services import pricing
from app.services.pricing import change_price
from tests.conftest import ARMED, FAKE_SP_CREDS, make_settings, record_health

SKU = "MOCK-YOGA-M"          # 39.99 in the seeded mock data
APP = Path(__file__).resolve().parents[1] / "app"
STALE = timedelta(minutes=JOBS["check_account_health"].interval_minutes * 2)


def state(c, now=None):
    with c.session_factory() as s:
        return evaluate(s, c.settings, now=now)


def clear_health(c):
    with c.session_factory() as s:
        s.execute(text("delete from account_health_snapshots"))
        s.commit()


def failed_check(c, status="failed", started_at=None):
    with c.session_factory() as s:
        s.add(JobRun(job_name="check_account_health", trigger="scheduler", status=status,
                     attempts=1, started_at=started_at or utcnow(), mode=c.settings.data_source))
        s.commit()


def make_blocked(c, kind):
    """Put the TEST database into one of the blocking states."""
    if kind == "unhealthy":
        record_health(c, "critical", account_health_rating=150, order_defect_rate=0.012)
    elif kind == "ip_complaint":
        record_health(c, ip_complaints=1)
    elif kind == "stale":
        clear_health(c)
        record_health(c, captured_at=utcnow() - STALE - timedelta(minutes=1))
    elif kind == "missing":
        clear_health(c)
    elif kind == "unverifiable":
        record_health(c)
        failed_check(c)
    elif kind == "other_mode":
        record_health(c, data_source="live")
    else:
        raise AssertionError(kind)


BLOCKED = {"unhealthy": "unhealthy", "ip_complaint": "unhealthy", "stale": "stale",
           "missing": "missing", "unverifiable": "unverifiable", "other_mode": "unverifiable"}


def mock_price(c, sku=SKU):
    return next(i.price for i in c.clients.sp_api().list_catalog() if i.sku == sku)


def local_price(c, sku=SKU):
    with c.session_factory() as s:
        return s.scalar(select(Product.current_price).where(Product.sku == sku))


def last_audit(c):
    with c.session_factory() as s:
        return s.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(1)).one()


def price_audits(c):
    with c.session_factory() as s:
        return s.scalars(select(AuditLog).where(AuditLog.action == "price_change")
                         .order_by(AuditLog.id)).all()


class RecordingApi:
    is_mock = True

    def __init__(self):
        self.calls = []

    def update_price(self, sku, price):
        self.calls.append((sku, price))
        return MutationResult(True, "req-1", "ok", is_mock=True)


def apply(c, api=None, **kw):
    kw.setdefault("new_price", 41.49)
    return change_price(c.session_factory, c.settings, api and (lambda: api) or c.clients.sp_api,
                        sku=SKU, reason="test", actor=kw.pop("actor", "t"),
                        dry_run=kw.pop("dry_run", False), **kw)


# --- the rules --------------------------------------------------------------------------------


def test_missing_when_no_check_was_ever_recorded(container):
    r = state(container)
    assert r.state == "missing" and not r.allows_mutation


def test_healthy_when_the_latest_check_is_healthy_and_current(container):
    sid = record_health(container)
    r = state(container)
    assert (r.state, r.snapshot_id, r.allows_mutation) == ("healthy", sid, True)


@pytest.mark.parametrize("status, metrics", [
    ("at_risk", {"account_health_rating": 240}),
    ("critical", {"account_health_rating": 150}),
    ("healthy", {"ip_complaints": 2}),
])
def test_unhealthy_states_block(container, status, metrics):
    record_health(container, status, **metrics)
    assert state(container).state == "unhealthy"


def test_policy_violations_and_suppressed_listings_alone_do_not_block(container):
    record_health(container, policy_violations=1, listing_suppressions=3)
    assert state(container).state == "healthy"


def test_freshness_boundary(container):
    now = utcnow()
    record_health(container, captured_at=now - STALE)
    assert state(container, now).state == "healthy"                      # exactly at the limit
    assert state(container, now + timedelta(seconds=1)).state == "stale"  # just over it


def test_a_snapshot_dated_in_the_future_is_unverifiable(container):
    now = utcnow()
    record_health(container, captured_at=now + health_gate.FUTURE_TOLERANCE)
    assert state(container, now).state == "healthy"                      # clock skew allowed
    clear_health(container)
    record_health(container, captured_at=now + health_gate.FUTURE_TOLERANCE
                  + timedelta(seconds=1))
    assert state(container, now).state == "unverifiable"


def test_the_latest_snapshot_from_another_mode_is_unverifiable(container):
    record_health(container, captured_at=utcnow() - timedelta(minutes=5))   # mock, healthy
    record_health(container, data_source="live")                          # newer, other mode
    r = state(container)
    assert r.state == "unverifiable" and "'live'" in r.reason


@pytest.mark.parametrize("bad", [
    {"status": "unknown"},
    {"account_health_rating": 1001},
    {"account_health_rating": -1},
    {"chargeback_rate": 1.5},
    {"ip_complaints": -1},
])
def test_incomplete_or_invalid_snapshots_are_unverifiable(container, bad):
    status = bad.pop("status", "healthy")
    record_health(container, status, **bad)
    assert state(container).state == "unverifiable"


@pytest.mark.parametrize("column, value", [("order_defect_rate", "n/a"),
                                           ("account_health_rating", "high"),
                                           ("captured_at", "not a date")])
def test_a_corrupt_snapshot_row_is_unverifiable(container, column, value):
    sid = record_health(container)
    with container.session_factory() as s:          # SQLite keeps text in any column
        s.execute(text(f"update account_health_snapshots set {column} = :v where id = :i"),
                  {"v": value, "i": sid})
        s.commit()
    assert evaluate_safely(container.session_factory, container.settings).state \
        == "unverifiable"


@pytest.mark.parametrize("status", ["failed", "suspect"])
def test_a_later_failed_health_check_makes_it_unverifiable(container, status):
    record_health(container, captured_at=utcnow() - timedelta(minutes=10))
    failed_check(container, status)
    r = state(container)
    assert r.state == "unverifiable" and status in r.reason


def test_a_failed_check_before_the_snapshot_does_not_block(container):
    failed_check(container, started_at=utcnow() - timedelta(minutes=10))
    record_health(container)
    assert state(container).state == "healthy"


@pytest.mark.parametrize("registry", [
    {},
    {"check_account_health": JobDefinition("check_account_health", "x", lambda ctx: None,
                                           interval_minutes=None)},
])
def test_no_schedule_to_judge_freshness_is_unverifiable(container, registry):
    record_health(container)
    with container.session_factory() as s:
        assert evaluate(s, container.settings, registry).state == "unverifiable"


def test_every_evaluation_error_fails_closed(container, monkeypatch):
    record_health(container)

    def broken():
        raise RuntimeError("database unavailable")

    assert evaluate_safely(broken, container.settings).state == "unverifiable"
    assert evaluate_safely(None, container.settings).state == "unverifiable"
    monkeypatch.setattr(health_gate, "evaluate",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("bad row")))
    r = evaluate_safely(container.session_factory, container.settings)
    assert r.state == "unverifiable" and "ValueError: bad row" in r.reason


def test_the_mock_health_check_records_a_healthy_state(container):
    assert container.runner.run("check_account_health").status == "succeeded"
    assert state(container).state == "healthy"


# --- direct API calls ------------------------------------------------------------------------


@pytest.mark.parametrize("kind", BLOCKED)
def test_a_real_price_change_is_refused_for_every_blocking_state(client, kind):
    c = client.app.state.container
    make_blocked(c, kind)
    before = len(price_audits(c))
    r = client.post(f"/api/pricing/{SKU}/price-change",
                    json={"new_price": 41.49, "reason": "test", "dry_run": False})
    assert r.status_code == 403, r.text
    body = r.json()
    assert body["error"] == "account_health_blocked"
    assert body["health_gate"]["state"] == BLOCKED[kind]
    assert body["health_gate"]["allows_mutation"] is False and body["health_gate"]["reason"]
    assert mock_price(c) == 39.99 and local_price(c) == 39.99        # nothing sent or saved
    audits = price_audits(c)
    assert len(audits) == before + 1 and audits[-1].outcome == "blocked"
    assert audits[-1].details["health_gate"]["state"] == BLOCKED[kind]


def test_dry_runs_still_work_while_blocked_and_say_they_authorize_nothing(client):
    c = client.app.state.container
    make_blocked(c, "unhealthy")
    r = client.post(f"/api/pricing/{SKU}/price-change",
                    json={"new_price": 41.49, "reason": "test", "dry_run": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["outcome"] == "proposed" and body["health_gate"]["state"] == "unhealthy"
    assert "does not authorize a real change" in body["message"]
    assert "currently blocked" in body["message"]
    a = last_audit(c)
    assert a.outcome == "proposed" and a.details["authorizes_real_change"] is False
    assert a.details["health_gate"]["state"] == "unhealthy"
    assert mock_price(c) == 39.99


def test_a_healthy_dry_run_still_does_not_authorize_a_real_change(seeded):
    record_health(seeded)
    out = apply(seeded, dry_run=True)
    assert out.outcome == "proposed" and out.health_gate["state"] == "healthy"
    assert "does not authorize a real change" in out.message
    assert "currently blocked" not in out.message
    make_blocked(seeded, "unhealthy")                  # health changes after the dry run
    with pytest.raises(AccountHealthBlocked):
        apply(seeded)
    assert mock_price(seeded) == 39.99


def test_a_healthy_account_allows_the_change_and_records_the_snapshot(client):
    c = client.app.state.container
    sid = record_health(c)
    r = client.post(f"/api/pricing/{SKU}/price-change",
                    json={"new_price": 41.49, "reason": "test", "dry_run": False})
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "applied" and r.json()["health_gate"]["snapshot_id"] == sid
    assert mock_price(c) == 41.49 and local_price(c) == 41.49
    a = last_audit(c)
    assert a.outcome == "applied" and a.details["health_gate"]["snapshot_id"] == sid


def test_the_account_health_endpoint_reports_the_gate(client):
    c = client.app.state.container
    make_blocked(c, "stale")
    gate = client.get("/api/account-health").json()["gate"]
    assert gate["state"] == "stale" and gate["allows_mutation"] is False


# --- other callers ---------------------------------------------------------------------------


def test_a_background_triggered_change_is_gated_the_same_way(seeded):
    with seeded.session_factory() as s:
        run = JobRun(job_name="auto_reprice", trigger="scheduler", status="running",
                     attempts=1, started_at=utcnow(), mode="mock")
        s.add(run)
        s.commit()
        run_id = run.id
    make_blocked(seeded, "unhealthy")
    with pytest.raises(AccountHealthBlocked):
        apply(seeded, actor="job:auto_reprice", job_run_id=run_id)
    a = last_audit(seeded)
    assert (a.outcome, a.job_run_id) == ("blocked", run_id) and mock_price(seeded) == 39.99
    assert seeded.runner.run("check_account_health").status == "succeeded"   # recovers
    assert apply(seeded, actor="job:auto_reprice", job_run_id=run_id).outcome == "applied"


def test_direct_integration_calls_cannot_bypass_the_gate(seeded):
    make_blocked(seeded, "unhealthy")
    with pytest.raises(AccountHealthBlocked):
        seeded.clients.sp_api().update_price(SKU, 41.49)
    assert mock_price(seeded) == 39.99
    no_db = ClientFactory(seeded.settings)               # a client without the database
    with pytest.raises(AccountHealthBlocked, match="no database"):
        no_db.sp_api().update_price(SKU, 41.49)
    assert mock_price(seeded) == 39.99
    record_health(seeded)
    assert seeded.clients.sp_api().update_price(SKU, 41.49).kind == "confirmed"  # allowed


def test_the_integrations_own_check_is_audited_when_it_refuses(seeded, monkeypatch):
    """Even if the service-level check were wrong, the client refuses and it is recorded."""
    make_blocked(seeded, "unhealthy")
    monkeypatch.setattr(pricing, "require_healthy", lambda *a, **k: health_gate.HealthGateResult(
        "healthy", "pretend", utcnow()))
    with pytest.raises(AccountHealthBlocked):
        apply(seeded)
    a = last_audit(seeded)
    assert a.outcome == "blocked" and a.details["health_gate"]["state"] == "unhealthy"
    assert mock_price(seeded) == 39.99 and local_price(seeded) == 39.99


def test_only_the_pricing_service_and_the_guarded_client_call_update_price():
    callers, builders = set(), set()
    for f in APP.rglob("*.py"):
        src = f.read_text(encoding="utf-8")
        rel = f.relative_to(APP).as_posix()
        if re.search(r"\.update_price\(", src):
            callers.add(rel)
        if re.search(r"(Mock|Live)SellingPartnerApi\(", src):
            builders.add(rel)
    assert callers == {"services/pricing.py", "integrations/factory.py"}
    assert builders == {"integrations/factory.py"}      # every client is wrapped


def test_health_refreshes_and_read_syncs_are_never_blocked(seeded):
    make_blocked(seeded, "unhealthy")
    for job in ("sync_catalog", "sync_orders", "sync_inventory", "sync_pricing", "sync_ppc",
                "cleanup_auth", "check_account_health"):
        assert seeded.runner.run(job).status == "succeeded", job
    assert state(seeded).state == "healthy"              # the refresh recorded a new state


# --- during a request ------------------------------------------------------------------------


def test_health_is_checked_before_the_sku_claim_is_taken(seeded, monkeypatch):
    make_blocked(seeded, "unhealthy")
    claims = []
    monkeypatch.setattr(pricing.locks, "acquire", lambda *a, **k: claims.append(a) or True)
    with pytest.raises(AccountHealthBlocked):
        apply(seeded, RecordingApi())
    assert claims == [] and "under_claim" not in last_audit(seeded).details


def test_health_turning_bad_while_waiting_for_the_claim_blocks_the_change(seeded, monkeypatch):
    record_health(seeded)
    api, real_acquire = RecordingApi(), pricing.locks.acquire

    def acquire_then_health_turns_critical(*a, **k):
        got = real_acquire(*a, **k)
        record_health(seeded, "critical", account_health_rating=150)
        return got

    monkeypatch.setattr(pricing.locks, "acquire", acquire_then_health_turns_critical)
    with pytest.raises(AccountHealthBlocked):
        apply(seeded, api)
    assert api.calls == []
    a = last_audit(seeded)
    assert a.outcome == "blocked" and a.details["under_claim"] is True
    with seeded.session_factory() as s:                  # the SKU claim was released
        assert s.scalars(select(JobLock)).all() == []


def test_an_audit_failure_while_blocking_never_lets_the_write_through(seeded, monkeypatch):
    make_blocked(seeded, "unhealthy")
    api, real = RecordingApi(), pricing.record_audit

    def failing(sf, **kw):
        if kw["outcome"] == "blocked":
            raise RuntimeError("audit storage unavailable")
        return real(sf, **kw)

    monkeypatch.setattr(pricing, "record_audit", failing)
    with pytest.raises(RuntimeError, match="audit storage unavailable"):
        apply(seeded, api)
    assert api.calls == [] and mock_price(seeded) == 39.99


def test_an_evaluation_error_blocks_and_is_audited(seeded, monkeypatch):
    record_health(seeded)
    api = RecordingApi()
    monkeypatch.setattr(health_gate, "evaluate",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk I/O error")))
    with pytest.raises(AccountHealthBlocked):
        apply(seeded, api)
    assert api.calls == []
    a = last_audit(seeded)
    assert a.outcome == "blocked" and a.details["health_gate"]["state"] == "unverifiable"
    assert "disk I/O error" in a.details["health_gate"]["reason"]


def test_recovery_after_a_fresh_healthy_check(seeded):
    make_blocked(seeded, "unverifiable")                 # a failed check after the last good one
    with pytest.raises(AccountHealthBlocked):
        apply(seeded)
    assert seeded.runner.run("check_account_health").status == "succeeded"
    assert apply(seeded).outcome == "applied" and mock_price(seeded) == 41.49


# --- live mode -------------------------------------------------------------------------------


def test_live_mode_is_blocked_without_a_live_health_check_and_never_calls_amazon(tmp_path):
    from app.container import build_container
    c = build_container(make_settings(tmp_path, app_mode="live", **FAKE_SP_CREDS, **ARMED))
    with c.session_factory() as s:
        s.add(Product(sku=SKU, asin="B0TEST", title="t", brand="b", is_parent=False,
                      current_price=39.99, min_price=30, max_price=50, data_source="live"))
        s.commit()
    record_health(c, data_source="mock")                 # a mock check does not count for live
    api = RecordingApi()
    with pytest.raises(AccountHealthBlocked):
        apply(c, api, actor_role="admin", actor_mfa_verified=True)
    assert api.calls == [] and last_audit(c).details["health_gate"]["state"] == "unverifiable"
    c.engine.dispose()
