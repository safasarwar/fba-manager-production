"""Milestone S1: the application-wide emergency stop and alerts for uncertain price-change
outcomes. Mock / test databases only; Amazon is never contacted."""

import inspect as pyinspect
import os
import sqlite3
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app import emergency_stop, outbox
from app.backup import backup_database, restore_database
from app.container import build_container
from app.db import utcnow
from app.emergency_stop import EmergencyStopActive, InvalidStopReason, read_state, set_stop
from app.integrations import base
from app.integrations.base import (
    MutationOutcomeUnknown,
    MutationResult,
    PermanentIntegrationError,
    TransientIntegrationError,
)
from app.integrations.factory import ClientFactory, GuardedSellingPartnerApi
from app.jobs.runner import JobDefinition, JobRunner
from app.main import create_app
from app.models import Alert, AuditLog, EmergencyStop, NotificationOutbox, Product
from app.notifications import Notifier
from app.safety import MutationBlocked
from app.services import pricing
from app.services.pricing import (
    PriceChangeConflict,
    UnconfirmedMutation,
    change_price,
    reconcile_price_changes,
    resolve_price_change,
)
from tests.conftest import ReadsBack, login, make_settings, record_health

SKU = "MOCK-YOGA-M"          # 39.99 in the seeded mock data
NEW = 41.49
BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture
def c(seeded):
    record_health(seeded)    # a healthy, current snapshot: only the stop can block
    return seeded


class RecordingApi(ReadsBack):
    """A raw client (not built by the factory): records every write it receives. A
    confirmed change lands, so the app's read-back can verify it."""
    is_mock = True

    def __init__(self, fail: Exception | None = None, confirmed: bool = True):
        self.calls, self.fail, self.confirmed = [], fail, confirmed

    def update_price(self, sku, price):
        self.calls.append((sku, price))
        if self.fail is not None:
            raise self.fail
        if self.confirmed:
            self.land(sku, price)
        return MutationResult(self.confirmed, "req-1", "ok", is_mock=True)


class ApplyThenFail:
    """Sends the change to the MOCK marketplace (it is applied there), then loses the answer."""

    def __init__(self, container, error: Exception):
        self.real, self.error, self.calls = container.clients.sp_api(), error, 0
        self.is_mock = True

    def update_price(self, sku, price):
        self.calls += 1
        self.real.update_price(sku, price)
        raise self.error


def apply(c, api=None, **kw):
    kw.setdefault("new_price", NEW)
    return change_price(c.session_factory, c.settings, api and (lambda: api) or c.clients.sp_api,
                        sku=kw.pop("sku", SKU), reason="test", actor=kw.pop("actor", "t"),
                        dry_run=kw.pop("dry_run", False), **kw)


def stop_on(c, reason="incident drill", actor="ops"):
    return set_stop(c.session_factory, c.settings, active=True, reason=reason, actor=actor,
                    via="test")


def stop_off(c, reason="all clear", actor="boss"):
    return set_stop(c.session_factory, c.settings, active=False, reason=reason, actor=actor,
                    via="test")


def mock_price(c, sku=SKU):
    return next(i.price for i in c.clients.sp_api().list_catalog() if i.sku == sku)


def local_price(c, sku=SKU):
    with c.session_factory() as s:
        return s.scalar(select(Product.current_price).where(Product.sku == sku))


def audits(c, action=None):
    with c.session_factory() as s:
        q = select(AuditLog).order_by(AuditLog.id)
        if action:
            q = q.where(AuditLog.action == action)
        return s.scalars(q).all()


OUTCOME_KINDS = tuple(pricing.ALERT_KINDS)


def active_alerts(c, prefix=None):
    """Active price-change OUTCOME alerts (not the seeded Buy Box ones), or those under prefix."""
    with c.session_factory() as s:
        rows = s.scalars(select(Alert).where(Alert.status.in_(("open", "acknowledged")))
                         .order_by(Alert.id)).all()
    if prefix:
        return [a for a in rows if a.dedupe_key.startswith(prefix)]
    return [a for a in rows if a.dedupe_key.split(":")[:2] in
            [["pricing", k] for k in OUTCOME_KINDS]]


def outbox_rows(c):
    with c.session_factory() as s:
        return s.scalars(select(NotificationOutbox).order_by(NotificationOutbox.id)).all()


# --- 1. every mutation path refuses before any external call -----------------------------


def test_a_new_database_starts_with_the_stop_off(container):
    st = read_state(container.session_factory)
    assert st.readable and not st.active and st.changed_by == "system"


def test_the_service_refuses_before_calling_a_raw_client(c):
    stop_on(c)
    api = RecordingApi()
    with pytest.raises(EmergencyStopActive):
        apply(c, api)
    assert api.calls == [] and local_price(c) == 39.99
    a = audits(c, "price_change")[-1]
    assert a.outcome == "blocked" and "emergency stop" in a.details["error"]


def test_the_guarded_client_refuses_whoever_calls_it(c):
    """CLI code, a job or a future integration that calls the client directly."""
    stop_on(c)
    with pytest.raises(EmergencyStopActive):
        c.clients.sp_api().update_price(SKU, NEW)
    assert mock_price(c) == 39.99 and not c.settings.mock_state_path.exists()


def test_a_stop_switched_on_after_validation_still_blocks_the_send(c, monkeypatch):
    """Checked as the very last step before the call, not only when the request starts."""
    api, real = RecordingApi(), pricing.locks.acquire

    def acquire_then_stop(*a, **k):
        got = real(*a, **k)
        stop_on(c)
        return got

    monkeypatch.setattr(pricing.locks, "acquire", acquire_then_stop)
    with pytest.raises(EmergencyStopActive):
        apply(c, api)
    assert api.calls == []
    assert audits(c, "price_change")[-1].details["under_claim"] is True


def test_the_clients_own_check_catches_a_stop_the_service_missed(c, monkeypatch):
    stop_on(c)
    monkeypatch.setattr(pricing, "require_not_stopped", lambda *a, **k: None)
    with pytest.raises(EmergencyStopActive):
        apply(c)                                       # the factory's guarded client
    assert mock_price(c) == 39.99
    assert audits(c, "price_change")[-1].outcome == "blocked"


def test_a_scheduled_job_cannot_bypass_the_stop(c):
    def mutating_job(ctx):
        ctx.clients.sp_api().update_price(SKU, NEW)
        return {}

    runner = JobRunner(c.session_factory, c.settings, c.clients, c.notifier,
                       {"reprice": JobDefinition("reprice", "test", mutating_job,
                                                 interval_minutes=10, mutates_account=True)},
                       sleep=lambda _s: None, heartbeat_seconds=0)
    stop_on(c)
    r = runner.run("reprice", trigger="scheduler", idempotency_key="reprice:1")
    assert r.status == "failed" and r.error_type == "EmergencyStopActive"
    assert mock_price(c) == 39.99


def test_the_api_refuses_with_a_clear_error_and_the_dry_run_still_works(c):
    with TestClient(create_app(c.settings, c)) as tc:
        login(tc, c, "admin")
        assert tc.post("/api/emergency-stop", json={"active": True, "reason": "drill"}
                       ).status_code == 200
        r = tc.post(f"/api/pricing/{SKU}/price-change",
                    json={"new_price": NEW, "reason": "test", "dry_run": False})
        assert r.status_code == 403 and r.json()["error"] == "emergency_stop_active"
        assert r.json()["emergency_stop"]["active"] is True
        dry = tc.post(f"/api/pricing/{SKU}/price-change",
                      json={"new_price": NEW, "reason": "test"})
        assert dry.status_code == 200 and dry.json()["outcome"] == "proposed"
        assert "emergency stop is active" in dry.json()["message"]
    assert mock_price(c) == 39.99 and not c.settings.mock_state_path.exists()


def test_every_contract_mutation_is_guarded():
    """A new write method on a client contract must be classified, and every mutation of the
    SP-API contract must be overridden by the guarded wrapper; the Ads contract has none (its
    client is handed out unwrapped)."""
    for proto in (base.SellingPartnerApi, base.AdvertisingApi):
        methods = {n for n, _ in pyinspect.getmembers(proto, pyinspect.isfunction)
                   if not n.startswith("_")}
        assert methods <= base.READ_METHODS | base.MUTATING_METHODS, methods
    ads = {n for n, _ in pyinspect.getmembers(base.AdvertisingApi, pyinspect.isfunction)}
    assert not ads & base.MUTATING_METHODS
    for name in base.MUTATING_METHODS:
        assert name in GuardedSellingPartnerApi.__dict__, name


# --- 2. + 3. switching without a restart, audited -----------------------------------------


def test_switching_on_and_off_takes_effect_at_once_and_is_audited(c):
    other = build_container(c.settings)                 # e.g. the scheduler process
    try:
        state, outcome, aid = stop_on(c, reason="supplier price error")
        assert state.active and outcome == "applied"
        with pytest.raises(EmergencyStopActive):          # seen by the other process at once
            other.clients.sp_api().update_price(SKU, NEW)
        state, outcome, _ = stop_off(c)
        assert not state.active and outcome == "applied"
        assert apply(c).outcome == "applied"              # no restart needed
    finally:
        other.engine.dispose()
    on, off = audits(c, "emergency_stop")
    assert (on.actor, on.outcome, on.before, on.after) == ("ops", "applied", {"active": False},
                                                          {"active": True})
    assert on.details == {"reason": "supplier price error", "via": "test"} and on.id == aid
    assert (off.actor, off.before, off.after) == ("boss", {"active": True}, {"active": False})
    with c.session_factory() as s:
        row = s.get(EmergencyStop, 1)
        assert row.version == 2 and row.changed_by == "boss" and row.reason == "all clear"
        alert = s.scalar(select(Alert).where(Alert.dedupe_key == emergency_stop.ALERT_KEY))
        assert alert.severity == "critical" and alert.status == "resolved"


def test_a_repeated_switch_is_audited_as_no_change(c):
    stop_on(c)
    _, outcome, _ = stop_on(c, reason="again")
    assert outcome == "no_change"
    assert [a.outcome for a in audits(c, "emergency_stop")] == ["applied", "no_change"]
    assert len(active_alerts(c, "system:")) == 1


def test_a_reason_is_required(c):
    with pytest.raises(InvalidStopReason):
        stop_on(c, reason="  ")
    assert not read_state(c.session_factory).active and audits(c, "emergency_stop") == []


def test_api_permissions_and_live_mfa_for_lifting(c, tmp_path):
    with TestClient(create_app(c.settings, c)) as tc:
        login(tc, c, "operator")
        assert tc.post("/api/emergency-stop", json={"active": True, "reason": "drill"}
                       ).status_code == 200
        assert tc.post("/api/emergency-stop", json={"active": False, "reason": "drill"}
                       ).status_code == 403              # operators may stop, not lift
        assert tc.post("/api/emergency-stop", json={"active": True, "reason": "x"}
                       ).status_code == 422              # reason too short
        got = tc.get("/api/emergency-stop").json()
        assert got["active"] and got["changed_by"] == "test-operator"
        assert set(got) == {"active", "readable", "reason", "changed_by", "changed_at",
                            "version", "error"}
        assert tc.get("/api/status").json()["emergency_stop"]["active"] is True
    live = build_container(make_settings(tmp_path / "live", app_mode="live"))
    try:
        with TestClient(create_app(live.settings, live)) as tc:
            login(tc, live, "admin")
            assert tc.post("/api/emergency-stop", json={"active": True, "reason": "drill"}
                           ).status_code == 200
            r = tc.post("/api/emergency-stop", json={"active": False, "reason": "drill"})
            assert r.status_code == 403 and "two-factor" in r.json()["detail"]
            assert read_state(live.session_factory).active
    finally:
        live.engine.dispose()


def test_the_cli_switches_the_stop_in_another_process(container, tmp_path):
    container.engine.dispose()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SP_API", "ADS_API", "LIVE_"))}
    env.update(APP_MODE="mock", DATA_DIR=str(tmp_path / "data"), LOG_DIR=str(tmp_path / "logs"),
               MOCK_AUTO_SEED="false")
    r = subprocess.run([sys.executable, "-m", "app.cli", "emergency-stop", "on", "--reason",
                        "cli drill"], cwd=BACKEND, env=env, capture_output=True, text=True,
                       timeout=300)
    assert r.returncode == 0, r.stderr
    assert read_state(container.session_factory).active
    (a,) = audits(container, "emergency_stop")
    assert a.actor.startswith("cli:") and a.details["via"] == "cli"
    r = subprocess.run([sys.executable, "-m", "app.cli", "emergency-stop", "off"], cwd=BACKEND,
                       env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 2 and "reason" in r.stderr     # refused without a reason
    assert read_state(container.session_factory).active


# --- 4. unreadable state fails closed -----------------------------------------------------


@pytest.mark.parametrize("damage", [
    "delete from emergency_stop",
    "update emergency_stop set active = 2",
    "update emergency_stop set active = 'no'",
    "update emergency_stop set changed_at = 'not a time'",
    "drop table emergency_stop",
])
def test_an_unreadable_stop_state_blocks(c, damage):
    with c.engine.begin() as conn:
        conn.execute(text(damage))
    st = read_state(c.session_factory)
    assert st.active and not st.readable and st.error
    api = RecordingApi()
    with pytest.raises(EmergencyStopActive, match="unknown"):
        apply(c, api)
    with pytest.raises(EmergencyStopActive):
        c.clients.sp_api().update_price(SKU, NEW)
    assert api.calls == [] and mock_price(c) == 39.99


def test_a_database_error_or_no_database_blocks(c, monkeypatch):
    def broken():
        raise sqlite3.OperationalError("disk I/O error")

    assert read_state(broken).active and not read_state(broken).readable
    assert read_state(None).active and not read_state(None).readable
    with pytest.raises(EmergencyStopActive):
        emergency_stop.require_not_stopped(broken, "pricing")
    with pytest.raises(MutationBlocked):   # (the health gate, checked earlier, refuses too)
        ClientFactory(c.settings, broken).sp_api().update_price(SKU, NEW)
    assert mock_price(c) == 39.99


def test_an_explicit_switch_repairs_a_missing_row(c):
    with c.engine.begin() as conn:
        conn.execute(text("delete from emergency_stop"))
    stop_off(c, reason="row restored after check")
    assert read_state(c.session_factory).readable
    assert audits(c, "emergency_stop")[-1].before == {"active": None}


def test_a_restore_keeps_the_current_stop_state(c):
    from app.backup import sqlite_path
    db = sqlite_path(c.settings.resolved_database_url)
    old = backup_database(db, c.settings.resolved_backup_dir)          # stop OFF in the backup
    con = sqlite3.connect(old)                                        # ... and even predating it
    con.execute("drop table emergency_stop")
    con.commit()
    con.close()
    stop_on(c)
    c.engine.dispose()
    restore_database(old, db, c.settings.data_source, c.settings.resolved_backup_dir, actor="t")
    after = build_container(c.settings)
    try:
        st = read_state(after.session_factory)
        assert st.readable and st.active and st.reason == "incident drill"
    finally:
        after.engine.dispose()


# --- 6. + 7. uncertain outcomes: recorded, alerted, never resent -----------------------------


@pytest.mark.parametrize("error, category", [
    (TransientIntegrationError("read timeout"), "timeout_or_connection_lost"),
    (MutationOutcomeUnknown("connection lost after sending"), "outcome_unknown"),
    (RuntimeError("socket closed"), "unexpected_error"),
])
def test_a_lost_answer_after_sending_is_uncertain_not_failed(c, error, category):
    api = RecordingApi(fail=error)
    with pytest.raises(UnconfirmedMutation):
        apply(c, api)
    assert api.calls == [(SKU, NEW)] and local_price(c) == 39.99
    a = audits(c, "price_change")[-1]
    assert a.outcome == "uncertain" and a.details["category"] == category
    (alert,) = active_alerts(c)
    assert alert.dedupe_key == f"pricing:uncertain:{SKU}" and alert.severity == "warning"
    assert f"Operation #{a.id}" in alert.message and category in alert.message
    assert "NOT resent" in alert.message and "price-change-resolve" in alert.message
    (note,) = outbox_rows(c)
    assert note.status == "pending" and note.data["operation_id"] == a.id


def test_an_unconfirmed_answer_is_uncertain_too(c):
    with pytest.raises(UnconfirmedMutation):
        apply(c, RecordingApi(confirmed=False))
    assert audits(c, "price_change")[-1].outcome == "unconfirmed"
    assert [a.dedupe_key for a in active_alerts(c)] == [f"pricing:uncertain:{SKU}"]


def test_an_uncertain_change_is_never_resent(c):
    api = RecordingApi(fail=TransientIntegrationError("timeout"))
    with pytest.raises(UnconfirmedMutation):
        apply(c, api)
    for _ in range(2):                                    # the user tries again
        with pytest.raises(PriceChangeConflict, match="unresolved"):
            apply(c, api, new_price=40.49)
    assert c.runner.run("reconcile_price_changes", trigger="api").status == "succeeded"
    assert api.calls == [(SKU, NEW)]                      # exactly one send, ever
    assert len(active_alerts(c)) == 1                     # and one alert
    dry = apply(c, api, dry_run=True, new_price=40.49)
    assert dry.outcome == "proposed" and "unresolved" in dry.message
    other = RecordingApi()                                # other SKUs are unaffected
    assert apply(c, other, sku="MOCK-YOGA-L", new_price=41.99).outcome == "applied"


# --- 8. de-duplication ----------------------------------------------------------------------


def test_repeated_failures_keep_one_alert_per_sku(c):
    api = RecordingApi(fail=PermanentIntegrationError("rejected by API"))
    for price in (41.49, 40.99, 41.29):
        with pytest.raises(PermanentIntegrationError):
            apply(c, api, new_price=price)
    assert [a.outcome for a in audits(c, "price_change")] == ["failed"] * 3
    (alert,) = active_alerts(c)
    assert alert.dedupe_key == f"pricing:failed:{SKU}" and "$41.29" in alert.message
    assert outbox_rows(c) == []                          # dashboard-only kind


def test_rejections_and_blocks_alert_once_and_clear_on_success(c):
    for _ in range(2):
        with pytest.raises(pricing.PriceValidationError):
            apply(c, new_price=60.00)                    # above the ceiling
    stop_on(c)
    for _ in range(2):
        with pytest.raises(EmergencyStopActive):
            apply(c)
    keys = sorted(a.dedupe_key for a in active_alerts(c))
    assert keys == [f"pricing:blocked:{SKU}", f"pricing:rejected:{SKU}"]
    stop_off(c)
    assert apply(c).outcome == "applied"
    assert active_alerts(c) == []


def test_dry_runs_raise_no_alerts(c):
    with pytest.raises(pricing.PriceValidationError):
        apply(c, new_price=60.00, dry_run=True)
    assert active_alerts(c) == []


def test_one_pending_notification_per_condition(c):
    with c.session_factory() as s:
        for msg in ("first", "second"):
            outbox.enqueue(s, dedupe_key="k", severity="warning", title="t", message=msg,
                           data_source="mock")
            s.commit()
    (row,) = outbox_rows(c)
    assert row.message == "second"


# --- 9. reconciliation ----------------------------------------------------------------------


def test_reading_the_price_back_verifies_and_resolves(c):
    api = ApplyThenFail(c, TransientIntegrationError("timeout after sending"))
    with pytest.raises(UnconfirmedMutation):
        apply(c, api)
    assert mock_price(c) == NEW and local_price(c) == 39.99   # applied, but nobody knows
    op = audits(c, "price_change")[-1]
    r = c.runner.run("reconcile_price_changes", trigger="api")
    assert r.status == "succeeded" and r.result["verified"] == 1
    assert api.calls == 1 and active_alerts(c) == []
    assert local_price(c) == NEW
    applied = audits(c, "price_change")[-1]
    assert applied.outcome == "applied" and applied.details["reconciled_from"] == op.id
    assert applied.details["verified_by"] == "read_back"
    # it counts toward the 24-hour limit like any applied change
    with c.session_factory() as s:
        assert pricing.daily_moved_pct(s, SKU, "mock") == pytest.approx((NEW - 39.99) / 39.99 * 100)
    with c.session_factory() as s:
        alert = s.scalar(select(Alert).where(Alert.dedupe_key == f"pricing:uncertain:{SKU}"))
        assert alert.status == "resolved"


def test_an_unchanged_price_stays_unresolved_and_escalates_after_the_limit(c):
    with pytest.raises(UnconfirmedMutation):
        apply(c, RecordingApi(fail=TransientIntegrationError("timeout")))   # never applied
    with c.session_factory() as s:
        counts, _ = reconcile_price_changes(s, c.settings, c.clients.sp_api)
    assert counts["unresolved"] == 1 and counts["escalated"] == 0
    later = utcnow() + timedelta(minutes=c.settings.price_unconfirmed_alert_minutes + 1)
    for _ in range(2):                                     # escalates once only
        with c.session_factory() as s:
            counts, _ = reconcile_price_changes(s, c.settings, c.clients.sp_api, now=later)
    (alert,) = active_alerts(c)
    assert alert.severity == "critical" and "UNVERIFIED" in alert.title
    assert [n.status for n in outbox_rows(c)] == ["pending"]   # updated, not duplicated
    assert outbox_rows(c)[0].data["category"] == "unconfirmed_timeout"


def test_escalation_survives_a_failed_verification_read(c):
    with pytest.raises(UnconfirmedMutation):
        apply(c, RecordingApi(fail=TransientIntegrationError("timeout")))

    class Unreadable:
        def get_pricing(self, skus):
            raise TransientIntegrationError("pricing read failed")

    later = utcnow() + timedelta(minutes=c.settings.price_unconfirmed_alert_minutes + 1)
    with c.session_factory() as s, pytest.raises(TransientIntegrationError):
        reconcile_price_changes(s, c.settings, lambda: Unreadable(), now=later)
    (alert,) = active_alerts(c)
    assert alert.severity == "critical"


def test_a_different_price_is_a_mismatch_that_stays_blocked_until_resolved(c):
    with pytest.raises(UnconfirmedMutation):
        apply(c, RecordingApi(fail=MutationOutcomeUnknown("lost")))
    c.clients.sp_api().state.set_price(SKU, 44.00)         # someone else changed it
    r = c.runner.run("reconcile_price_changes", trigger="api")
    assert r.result["mismatch"] == 1
    (alert,) = active_alerts(c)
    assert alert.dedupe_key == f"pricing:mismatch:{SKU}" and alert.severity == "critical"
    assert "$44.00" in alert.message
    assert audits(c, "price_change_reconcile")[-1].outcome == "mismatch"
    with pytest.raises(PriceChangeConflict):
        apply(c, new_price=40.49)
    out = resolve_price_change(c.session_factory, c.settings, sku=SKU, applied=False,
                               reason="checked Seller Central: 44.00 set by the owner",
                               actor="cli:ops")
    assert out["resolved_as"] == "not_applied" and active_alerts(c) == []
    assert audits(c, "price_change_reconcile")[-1].outcome == "not_applied"


def test_manual_resolution_as_applied_counts_the_change(c):
    with pytest.raises(UnconfirmedMutation):
        apply(c, RecordingApi(fail=MutationOutcomeUnknown("lost")))
    with pytest.raises(LookupError):
        resolve_price_change(c.session_factory, c.settings, sku="MOCK-YOGA-L", applied=True,
                             reason="none pending", actor="t")
    resolve_price_change(c.session_factory, c.settings, sku=SKU, applied=True,
                         reason="seen live in Seller Central", actor="cli:ops")
    last = audits(c, "price_change")[-1]
    assert last.outcome == "applied" and last.details["verified_by"] == "manual"
    assert local_price(c) == NEW and active_alerts(c) == []


# --- durable notification delivery ----------------------------------------------------------


def _notifier(tmp_path, handler):
    s = make_settings(tmp_path, notify_webhook_url="https://hooks.example.test/fba")
    return Notifier(s, http=httpx.Client(transport=httpx.MockTransport(handler)))


def test_notifications_are_only_marked_delivered_on_a_2xx(c, tmp_path):
    with pytest.raises(UnconfirmedMutation):
        apply(c, RecordingApi(fail=MutationOutcomeUnknown("lost")))
    without = outbox.deliver_pending(c.session_factory, c.notifier)    # no webhook configured
    assert without["unconfigured"] == 1 and outbox_rows(c)[0].status == "unconfigured"
    stop_on(c)
    failing = _notifier(tmp_path, lambda req: httpx.Response(500))
    for _ in range(outbox.MAX_ATTEMPTS):
        outbox.deliver_pending(c.session_factory, failing)
    stop_note = outbox_rows(c)[-1]
    assert stop_note.status == "failed" and stop_note.attempts == outbox.MAX_ATTEMPTS
    assert stop_note.delivered_at is None
    stop_off(c)
    seen = []
    ok = _notifier(tmp_path, lambda req: seen.append(req) or httpx.Response(200))
    assert outbox.deliver_pending(c.session_factory, ok)["delivered"] == 1
    assert outbox_rows(c)[-1].status == "delivered" and len(seen) == 1
    assert b"hooks.example.test" not in seen[0].content           # the URL is not in the body
    # the retry job (no webhook in these settings) finds nothing pending and changes nothing
    assert c.runner.run("deliver_notifications", trigger="api").status == "succeeded"
    assert outbox_rows(c)[-1].status == "delivered"
