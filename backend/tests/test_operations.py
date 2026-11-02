"""Milestone S2: durable price-change operations, crash recovery, safe reconciliation and
schema / emergency-stop safety. Mock / test databases only; Amazon is never contacted."""

import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from app import db as db_module
from app import emergency_stop, operations
from app.backup import backup_database, restore_database, sqlite_path
from app.container import build_container
from app.db import utcnow
from app.emergency_stop import EmergencyStopActive, read_state, set_stop
from app.integrations.base import (
    IntegrationNotConfigured,
    MutationResult,
    PriceQuoteDTO,
    TransientIntegrationError,
)
from app.main import create_app
from app.models import Alert, AuditLog, JobLock, NotificationOutbox, PriceOperation, Product
from app.services import pricing
from app.services.pricing import (
    PriceChangeConflict,
    UnconfirmedMutation,
    change_price,
    reconcile_price_changes,
    recover_interrupted_operations,
)
from tests.conftest import ReadsBack, login, make_settings, record_health

SKU = "MOCK-YOGA-M"          # 39.99 in the seeded mock data
NEW = 41.49
BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture
def c(seeded):
    record_health(seeded)
    return seeded


class Api(ReadsBack):
    """A raw client recording every write it receives; a confirmed change lands."""
    is_mock = True

    def __init__(self, fail=None, confirmed=True, before=None):
        self.calls, self.fail, self.confirmed, self.before = [], fail, confirmed, before

    def update_price(self, sku, price):
        if self.before:
            self.before()
        self.calls.append((sku, price))
        if self.fail is not None:
            raise self.fail
        if self.confirmed:
            self.land(sku, price)
        return MutationResult(self.confirmed, "req-1", "ok", is_mock=True)


class Quotes:
    def __init__(self, quotes=None, fail=None):
        self.quotes, self.fail = quotes or [], fail

    def get_pricing(self, skus):
        if self.fail:
            raise self.fail
        return self.quotes


def quote(price, observed_at, sku=SKU):
    return PriceQuoteDTO(sku=sku, our_price=price, buy_box_price=price,
                         lowest_competitor_price=price, has_buy_box=True, offer_count=1,
                         observed_at=observed_at)


def apply(c, api=None, **kw):
    kw.setdefault("new_price", NEW)
    return change_price(c.session_factory, c.settings, api and (lambda: api) or c.clients.sp_api,
                        sku=kw.pop("sku", SKU), reason="test", actor=kw.pop("actor", "t"),
                        dry_run=kw.pop("dry_run", False), **kw)


def ops(c, sku=SKU):
    with c.session_factory() as s:
        return s.scalars(select(PriceOperation).where(PriceOperation.sku == sku)
                         .order_by(PriceOperation.id)).all()


def one_op(c, sku=SKU):
    (op,) = ops(c, sku)
    return op


def audits(c, action="price_change"):
    with c.session_factory() as s:
        return s.scalars(select(AuditLog).where(AuditLog.action == action)
                         .order_by(AuditLog.id)).all()


def active_alerts(c, key=None):
    with c.session_factory() as s:
        q = select(Alert).where(Alert.status.in_(("open", "acknowledged")))
        rows = s.scalars(q.order_by(Alert.id)).all()
    return [a for a in rows if key is None or a.dedupe_key == key]


def outbox_rows(c):
    with c.session_factory() as s:
        return s.scalars(select(NotificationOutbox).order_by(NotificationOutbox.id)).all()


def local_price(c, sku=SKU):
    with c.session_factory() as s:
        return s.scalar(select(Product.current_price).where(Product.sku == sku))


def mock_price(c, sku=SKU):
    return next(i.price for i in c.clients.sp_api().list_catalog() if i.sku == sku)


def failing_transition(monkeypatch, to_state, error=None):
    real = operations.transition

    def transition(session, op_id, from_states, state, **values):
        if state == to_state:
            raise error or OperationalError("UPDATE", {}, sqlite3.OperationalError("disk I/O error"))
        return real(session, op_id, from_states, state, **values)

    monkeypatch.setattr(operations, "transition", transition)


def recover(c, **kw):
    return recover_interrupted_operations(c.session_factory, c.settings, **kw)


def uncertain_key(sku=SKU):
    return f"pricing:uncertain:{sku}"


# --- A. the lifecycle ---------------------------------------------------------------------


def test_an_applied_change_has_a_complete_operation_record(c):
    out = apply(c)
    op = one_op(c)
    assert op.state == "verified" and op.outcome_audit_id == out.audit_id   # read back
    assert op.created_at <= op.submit_started_at <= op.response_at <= op.finalized_at
    assert op.verified_at is not None and op.detail["provider_result"] == "confirmed"
    assert (op.expected_before, op.target, op.action, op.scope) == (39.99, NEW, "set_price",
                                                                   "pricing")
    assert len(op.operation_id) == 32 and op.request_id is not None
    assert audits(c)[-1].details["operation_id"] == op.operation_id
    stored = " ".join(str(v) for v in (op.detail, op.reason, op.actor, op.request_id))
    assert "token" not in stored.lower() and "secret" not in stored.lower()
    with c.session_factory() as s:
        assert s.get(JobLock, op.claim_key) is None                    # claim released


def test_the_intent_is_committed_before_anything_is_sent(c):
    seen = []
    api = Api(before=lambda: seen.extend(o.state for o in ops(c)))
    apply(c, api)
    assert seen == ["submitting"]          # a committed record existed while it was being sent


def test_a_stop_switched_on_after_the_intent_blocks_and_is_recorded(c, monkeypatch):
    real = operations.create_intent

    def create_then_stop(*a, **k):
        op = real(*a, **k)
        set_stop(c.session_factory, c.settings, active=True, reason="incident", actor="ops",
                 via="test")
        return op

    monkeypatch.setattr(operations, "create_intent", create_then_stop)
    api = Api()
    with pytest.raises(EmergencyStopActive):
        apply(c, api)
    op = one_op(c)
    assert api.calls == [] and op.state == "blocked" and op.submit_started_at is None
    a = audits(c)[-1]
    assert a.outcome == "blocked" and a.details["operation_id"] == op.operation_id
    assert op.outcome_audit_id == a.id


def test_the_clients_own_gate_blocks_after_submission_began(c, monkeypatch):
    set_stop(c.session_factory, c.settings, active=True, reason="incident", actor="ops",
             via="test")
    monkeypatch.setattr(pricing, "require_not_stopped", lambda *a, **k: None)  # service misses it
    with pytest.raises(EmergencyStopActive):
        apply(c)                                       # the factory's guarded client refuses
    op = one_op(c)
    assert op.state == "blocked" and op.submit_started_at is not None
    assert mock_price(c) == 39.99


def test_a_stop_switched_on_during_the_send_cannot_recall_it(c):
    """Documented limit: the request already sent completes; the next one is refused."""
    stop = lambda: set_stop(c.session_factory, c.settings, active=True, reason="too late",
                            actor="ops", via="test")
    assert apply(c, Api(before=stop)).outcome == "applied"
    with pytest.raises(EmergencyStopActive):
        apply(c, Api(), new_price=40.99)


# --- B. database failure at every persistence boundary ------------------------------------


def test_db_failure_writing_the_intent_sends_nothing(c, monkeypatch):
    def broken(*a, **k):
        raise OperationalError("INSERT", {}, sqlite3.OperationalError("disk I/O error"))

    monkeypatch.setattr(operations, "create_intent", broken)
    api = Api()
    with pytest.raises(OperationalError):
        apply(c, api)
    assert api.calls == [] and ops(c) == []
    with c.session_factory() as s:
        assert s.scalars(select(JobLock)).all() == []


def test_db_failure_marking_submission_sends_nothing_and_recovers_as_not_sent(c, monkeypatch):
    failing_transition(monkeypatch, "submitting")
    api = Api()
    with pytest.raises(OperationalError):
        apply(c, api)
    assert api.calls == [] and one_op(c).state == "intent"
    monkeypatch.undo()
    assert recover(c)["not_sent"] == 1
    op = one_op(c)
    assert op.state == "not_sent" and audits(c)[-1].outcome == "not_sent"
    assert audits(c)[-1].details["recovered"] is True
    assert apply(c, Api()).outcome == "applied"         # not_sent does not block the SKU


def test_db_failure_recording_the_answer_becomes_uncertain_never_success(c, monkeypatch):
    failing_transition(monkeypatch, "verified")      # the commit recording the verified outcome
    api = Api()
    with pytest.raises(UnconfirmedMutation, match="could not be recorded"):
        apply(c, api)
    assert api.calls == [(SKU, NEW)] and one_op(c).state == "submitting"
    assert local_price(c) == 39.99                       # not applied without evidence
    monkeypatch.undo()
    assert recover(c)["uncertain"] == 1
    assert one_op(c).state == "uncertain"
    assert len(active_alerts(c, uncertain_key())) == 1
    with pytest.raises(PriceChangeConflict):
        apply(c, api, new_price=40.99)
    assert api.calls == [(SKU, NEW)]                      # never resent


def test_db_failure_recording_an_uncertain_outcome_is_recovered_as_uncertain(c, monkeypatch):
    real = pricing.record_audit

    def broken(sf, **kw):
        if kw["outcome"] == "uncertain":
            raise OperationalError("INSERT", {}, sqlite3.OperationalError("disk I/O error"))
        return real(sf, **kw)

    monkeypatch.setattr(pricing, "record_audit", broken)
    with pytest.raises(OperationalError):
        apply(c, Api(fail=TransientIntegrationError("timeout")))
    assert one_op(c).state == "submitting"
    monkeypatch.undo()
    recover(c)
    assert one_op(c).state == "uncertain"


def test_a_recorded_confirmation_is_never_finalized_as_applied(c):
    """A "confirmed" record left by a release before S5a (the provider's answer was stored,
    then the process died) is not evidence: recovery makes it await verification, and only a
    fresh read-back finalizes it."""
    now = utcnow()
    with c.session_factory() as s:
        s.add(PriceOperation(operation_id="c" * 32, sku=SKU, action="set_price", scope="pricing",
                             expected_before=39.99, target=NEW, actor="t", reason="r",
                             mode="mock", state="confirmed", claim_key="k", claim_owner="dead",
                             created_at=now, submit_started_at=now, response_at=now,
                             detail={"provider_result": "confirmed"}, updated_at=now))
        s.commit()
    assert recover(c)["unconfirmed"] == 1
    assert one_op(c).state == "unconfirmed" and local_price(c) == 39.99   # not applied
    assert audits(c)[-1].outcome == "unconfirmed"
    assert len(active_alerts(c, uncertain_key())) == 1
    with pytest.raises(PriceChangeConflict):                # the SKU stays refused meanwhile
        apply(c, Api(), new_price=40.99)
    counts, _ = reconcile(c, Quotes([quote(NEW, utcnow())]))   # fresh evidence arrives
    assert counts["verified"] == 1 and one_op(c).state == "verified" and local_price(c) == NEW
    with c.session_factory() as s:                         # counts toward the 24-hour limit
        assert pricing.daily_moved_pct(s, SKU, "mock") > 0


def test_db_failure_during_recovery_changes_nothing_and_is_retried(c, monkeypatch):
    failing_transition(monkeypatch, "verified")
    with pytest.raises(UnconfirmedMutation):
        apply(c, Api())
    monkeypatch.undo()
    failing_transition(monkeypatch, "uncertain")
    assert recover(c)["errors"] == 1 and one_op(c).state == "submitting"
    assert active_alerts(c, uncertain_key()) == [] and audits(c) == []
    monkeypatch.undo()
    assert recover(c)["uncertain"] == 1


# --- C. real process crashes --------------------------------------------------------------

DRIVER = textwrap.dedent("""
    import os, sys
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    from tests.conftest import make_settings
    from app import operations
    from app.container import build_container
    from app.services import pricing

    tmp, boundary = Path(sys.argv[2]), sys.argv[3]
    pricing.CLAIM_TTL_SECONDS = 2          # a killed process's claim expires quickly
    c = build_container(make_settings(tmp))
    real = operations.transition

    def transition(session, op_id, from_states, to_state, **values):
        if boundary == "before_submit" and to_state == "submitting":
            os._exit(9)                    # killed: the intent is committed, nothing was sent
        if boundary == "after_response" and to_state == "verified":
            os._exit(9)                    # killed: answered and read back, not recorded
        return real(session, op_id, from_states, to_state, **values)

    operations.transition = transition

    class Client:
        is_mock = True

        def __init__(self):
            self.real = c.clients.sp_api()

        def get_pricing(self, skus):
            return self.real.get_pricing(skus)

        def update_price(self, sku, price):
            result = self.real.update_price(sku, price)    # reaches the (mock) marketplace
            if boundary == "during_send":
                os._exit(9)                # killed before the answer is recorded
            return result

    pricing.change_price(c.session_factory, c.settings, lambda: Client(), sku="MOCK-YOGA-M",
                         new_price=41.49, reason="crash test", actor="t", dry_run=False)
    os._exit(0)
""")


def crash(c, tmp_path, boundary):
    script = tmp_path / "driver.py"
    script.write_text(DRIVER)
    r = subprocess.run([sys.executable, str(script), str(BACKEND), str(tmp_path), boundary],
                       cwd=BACKEND, capture_output=True, text=True, timeout=300)
    assert r.returncode == 9, r.stdout + r.stderr
    time.sleep(3)                          # the dead process's claim expires


def test_killed_after_the_intent_before_submission_is_not_sent(c, tmp_path):
    crash(c, tmp_path, "before_submit")
    assert one_op(c).state == "intent"
    assert recover(c)["not_sent"] == 1 and one_op(c).state == "not_sent"
    assert mock_price(c) == 39.99


def test_killed_while_sending_is_uncertain_and_never_resent(c, tmp_path):
    crash(c, tmp_path, "during_send")
    assert one_op(c).state == "submitting"
    assert mock_price(c) == NEW and local_price(c) == 39.99   # applied there, unknown here
    counts = recover(c)
    assert counts["uncertain"] == 1 and one_op(c).state == "uncertain"
    (alert,) = active_alerts(c, uncertain_key())
    assert "interrupted_after_submission_began" in alert.message
    assert [n.status for n in outbox_rows(c)] == ["pending"]
    with pytest.raises(PriceChangeConflict):
        apply(c, Api(), new_price=40.99)
    # the reconcile job verifies it from a fresh read-back (the mock now shows the new price)
    r = c.runner.run("reconcile_price_changes", trigger="api")
    assert r.status == "succeeded" and r.result["verified"] == 1
    assert one_op(c).state == "verified" and local_price(c) == NEW


def test_killed_after_the_answer_before_recording_it_is_uncertain_then_verified(c, tmp_path):
    """The provider's answer (and even the read-back) died with the process: nothing is known
    here, so it is uncertain - never applied from an unrecorded answer - until verified."""
    crash(c, tmp_path, "after_response")
    op = one_op(c)
    assert op.state == "submitting" and op.response_at is None
    assert recover(c)["uncertain"] == 1 and local_price(c) == 39.99
    r = c.runner.run("reconcile_price_changes", trigger="api")   # the mock shows the new price
    assert r.result["verified"] == 1
    assert one_op(c).state == "verified" and local_price(c) == NEW


# --- D. recovery properties ---------------------------------------------------------------


def _interrupted(c, monkeypatch):
    failing_transition(monkeypatch, "verified")
    with pytest.raises(UnconfirmedMutation):
        apply(c, Api())
    monkeypatch.undo()


def test_recovery_repeated_many_times_changes_nothing_more(c, monkeypatch):
    _interrupted(c, monkeypatch)
    results = [recover(c) for _ in range(4)]
    assert results[0]["uncertain"] == 1
    assert all(r == {"not_sent": 0, "uncertain": 0, "unconfirmed": 0, "still_owned": 0,
                     "errors": 0} for r in results[1:])
    assert [a.outcome for a in audits(c)] == ["uncertain"]
    assert len(active_alerts(c, uncertain_key())) == 1 and len(outbox_rows(c)) == 1


def test_concurrent_recovery_classifies_once(c, monkeypatch):
    _interrupted(c, monkeypatch)
    barrier, results = threading.Barrier(4), []

    def run():
        barrier.wait()
        results.append(recover(c))

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sum(r["uncertain"] for r in results) == 1
    assert [a.outcome for a in audits(c)] == ["uncertain"]


def test_recovery_leaves_an_operation_whose_owner_is_alive(c, monkeypatch):
    _interrupted(c, monkeypatch)
    op = one_op(c)
    with c.session_factory() as s:                        # the owner still holds its claim
        s.add(JobLock(job_name=op.claim_key, owner=op.claim_owner, acquired_at=utcnow(),
                      expires_at=utcnow() + timedelta(minutes=5)))
        s.commit()
    assert recover(c)["still_owned"] == 1 and one_op(c).state == "submitting"


def test_recovery_never_touches_the_emergency_stop(c, monkeypatch):
    set_stop(c.session_factory, c.settings, active=True, reason="incident", actor="ops",
             via="test")
    with c.session_factory() as s:
        s.add(PriceOperation(operation_id="x" * 32, sku=SKU, action="set_price",
                             scope="pricing", expected_before=39.99, target=NEW, actor="t",
                             reason="r", mode="mock", state="submitting", claim_key="k",
                             claim_owner="dead", created_at=utcnow(),
                             submit_started_at=utcnow(), updated_at=utcnow()))
        s.commit()
    before = read_state(c.session_factory)
    recover(c)
    after = read_state(c.session_factory)
    assert after.active and after.version == before.version


def test_the_api_recovers_interrupted_operations_at_start_up(c, monkeypatch):
    _interrupted(c, monkeypatch)
    with TestClient(create_app(c.settings, c)):
        pass
    assert one_op(c).state == "uncertain"


# --- E. reconciliation only from fresh, unambiguous evidence ------------------------------


def _uncertain(c):
    with pytest.raises(UnconfirmedMutation):
        apply(c, Api(fail=TransientIntegrationError("timeout")))
    return one_op(c)


def reconcile(c, source, **kw):
    with c.session_factory() as s:
        return reconcile_price_changes(s, c.settings, lambda: source, **kw)


def test_a_read_error_keeps_the_uncertainty_and_alerts(c):
    _uncertain(c)
    for error in (TransientIntegrationError("read timeout"),
                  IntegrationNotConfigured("no live read-back")):
        with pytest.raises(type(error)):
            reconcile(c, Quotes(fail=error))
    assert one_op(c).state == "uncertain"
    assert len(active_alerts(c, pricing.VERIFY_UNAVAILABLE_KEY)) == 1


@pytest.mark.parametrize("make", [
    lambda op: [quote(39.99, op.submit_started_at - timedelta(seconds=1))],    # stale
    lambda op: [quote(NEW, op.submit_started_at - timedelta(seconds=1))],      # stale, "match"
    lambda op: [quote(NEW, None)],                                             # unknown age
    lambda op: [quote(NEW, utcnow()), quote(44.0, utcnow())],                  # contradicting
    lambda op: [],                                                             # missing
], ids=["stale", "stale_match", "unknown_age", "contradicting", "missing"])
def test_stale_unknown_or_ambiguous_read_backs_resolve_nothing(c, make):
    op = _uncertain(c)
    counts, _ = reconcile(c, Quotes(make(op)))
    assert counts["ambiguous"] == 1 and one_op(c).state == "uncertain"
    assert local_price(c) == 39.99


def test_the_old_price_is_not_proof_that_it_was_not_applied(c):
    _uncertain(c)
    counts, _ = reconcile(c, Quotes([quote(39.99, utcnow())]))
    assert counts["unresolved"] == 1 and one_op(c).state == "uncertain"


def test_a_fresh_matching_read_back_verifies(c):
    _uncertain(c)
    counts, _ = reconcile(c, Quotes([quote(NEW, utcnow())]))
    op = one_op(c)
    assert counts["verified"] == 1 and op.state == "verified" and op.verified_at
    assert local_price(c) == NEW and active_alerts(c, uncertain_key()) == []
    assert audits(c)[-1].outcome == "applied"


def test_a_fresh_mismatch_is_critical_and_blocks_until_resolved_by_an_admin(c, tmp_path):
    _uncertain(c)
    counts, _ = reconcile(c, Quotes([quote(44.0, utcnow())]))
    assert counts["mismatch"] == 1 and one_op(c).state == "mismatch"
    (alert,) = active_alerts(c, f"pricing:mismatch:{SKU}")
    assert alert.severity == "critical"
    with pytest.raises(PriceChangeConflict):
        apply(c, Api(), new_price=40.99)
    with TestClient(create_app(c.settings, c)) as tc:
        login(tc, c, "operator")
        assert tc.post(f"/api/pricing/{SKU}/resolve",
                       json={"applied": False, "reason": "checked"}).status_code == 403
        login(tc, c, "admin")
        assert tc.post(f"/api/pricing/{SKU}/resolve",
                       json={"applied": False, "reason": "x"}).status_code == 422
        r = tc.post(f"/api/pricing/{SKU}/resolve",
                    json={"applied": False, "reason": "Seller Central shows 44.00"})
        assert r.status_code == 200 and r.json()["resolved_as"] == "not_applied"
        assert tc.post(f"/api/pricing/{SKU}/resolve", json={
            "applied": False, "reason": "again"}).status_code == 404
    assert one_op(c).state == "resolved_not_applied"
    a = audits(c, "price_change_reconcile")[-1]
    assert a.outcome == "not_applied" and a.actor == "test-admin"
    assert apply(c, Api(), new_price=40.99).outcome == "applied"


def test_resolving_in_live_mode_needs_two_factor_auth(tmp_path):
    live = build_container(make_settings(tmp_path, app_mode="live"))
    try:
        with TestClient(create_app(live.settings, live)) as tc:
            login(tc, live, "admin")
            r = tc.post(f"/api/pricing/{SKU}/resolve", json={"applied": True, "reason": "x y z"})
            assert r.status_code == 403 and "two-factor" in r.json()["detail"]
    finally:
        live.engine.dispose()


def test_nothing_is_ever_resent_across_recovery_reconciliation_and_scheduler(c):
    api = Api(fail=TransientIntegrationError("timeout"))
    with pytest.raises(UnconfirmedMutation):
        apply(c, api)
    for _ in range(3):
        recover(c)
        c.runner.run("reconcile_price_changes", trigger="api")
        from app.jobs.scheduler import run_due
        run_due(c.runner)
    assert api.calls == [(SKU, NEW)]


def test_a_restore_keeps_unresolved_operations(c):
    db = sqlite_path(c.settings.resolved_database_url)
    old = backup_database(db, c.settings.resolved_backup_dir)          # before the change
    _uncertain(c)
    c.engine.dispose()
    restore_database(old, db, c.settings.data_source, c.settings.resolved_backup_dir, actor="t")
    after = build_container(c.settings)
    try:
        assert one_op(after).state == "uncertain"
        with pytest.raises(PriceChangeConflict):
            apply(after, Api(), new_price=40.99)
        after.runner.run("reconcile_price_changes", trigger="api")      # alert raised again
        assert len(active_alerts(after, uncertain_key())) == 1
    finally:
        after.engine.dispose()


# --- F. schema and emergency-stop storage -------------------------------------------------


def _version(c):
    with c.engine.connect() as conn:
        return conn.execute(text("select value from app_meta where key = 'schema_version'")
                            ).scalar()


def _tables(c):
    with c.engine.connect() as conn:
        return {r[0] for r in conn.execute(text("select name from sqlite_master "
                                                "where type = 'table'"))}


def test_a_new_database_is_at_v4_with_the_stop_off(container):
    assert _version(container) == "4" == str(db_module.LATEST_SCHEMA_VERSION)
    assert {"emergency_stop", "price_operations", "notification_outbox"} <= _tables(container)
    assert read_state(container.session_factory).readable


def _make_v3(s):
    c = build_container(s)
    with c.engine.begin() as conn:
        for t in ("emergency_stop", "price_operations", "notification_outbox"):
            conn.execute(text(f"drop table {t}"))
        conn.execute(text("update app_meta set value = '3' where key = 'schema_version'"))
    c.engine.dispose()


def test_migration_4_upgrades_a_database_from_before_the_stop(tmp_path):
    s = make_settings(tmp_path)
    _make_v3(s)
    c = build_container(s)
    try:
        assert _version(c) == "4"
        st = read_state(c.session_factory)
        assert st.readable and not st.active and "predates" in st.reason
        assert list(s.resolved_backup_dir.glob("*pre-migration-v3-to-v4*.db"))
    finally:
        c.engine.dispose()


@pytest.mark.parametrize("damage", ["drop table emergency_stop", "delete from emergency_stop"])
def test_a_lost_stop_is_not_recreated_as_safe_on_restart(tmp_path, damage):
    s = make_settings(tmp_path)
    c = build_container(s)
    with c.engine.begin() as conn:
        conn.execute(text(damage))
    c.engine.dispose()
    c = build_container(s)                                # restart
    try:
        record_health(c)                                  # only the stop can block
        assert (damage.startswith("drop")) == ("emergency_stop" not in _tables(c))
        st = read_state(c.session_factory)
        assert st.active and not st.readable
        with pytest.raises(EmergencyStopActive):
            c.clients.sp_api().update_price(SKU, NEW)
        emergency_stop.check_state_on_startup(c.session_factory, c.settings)
        emergency_stop.check_state_on_startup(c.session_factory, c.settings)   # no duplicate
        (alert,) = active_alerts(c, emergency_stop.UNKNOWN_ALERT_KEY)
        assert alert.severity == "critical"
        _, outcome, _ = set_stop(c.session_factory, c.settings, active=True,
                                 reason="explicit decision after checking", actor="admin",
                                 via="test")
        assert outcome == "applied" and read_state(c.session_factory).readable
        assert audits(c, "emergency_stop")[-1].details["repaired"] in ("table", "row")
        emergency_stop.check_state_on_startup(c.session_factory, c.settings)
        assert active_alerts(c, emergency_stop.UNKNOWN_ALERT_KEY) == []
    finally:
        c.engine.dispose()


def test_a_stop_table_with_the_wrong_schema_blocks(container):
    with container.engine.begin() as conn:
        conn.execute(text("drop table emergency_stop"))
        conn.execute(text("create table emergency_stop (id integer primary key)"))
        conn.execute(text("insert into emergency_stop (id) values (1)"))
    st = read_state(container.session_factory)
    assert st.active and not st.readable


def test_an_invalid_schema_version_refuses_to_start(tmp_path):
    s = make_settings(tmp_path)
    c = build_container(s)
    with c.engine.begin() as conn:
        conn.execute(text("update app_meta set value = 'four' where key = 'schema_version'"))
    c.engine.dispose()
    with pytest.raises(db_module.SchemaInvalidError):
        build_container(s)


def test_a_failed_migration_4_is_rolled_back_completely(tmp_path, monkeypatch):
    s = make_settings(tmp_path)
    _make_v3(s)

    def broken(conn):
        db_module._migrate_v4(conn)
        raise OperationalError("CREATE", {}, sqlite3.OperationalError("disk I/O error"))

    monkeypatch.setattr(db_module, "MIGRATIONS", db_module.MIGRATIONS[:3] + [(4, "v4", broken)])
    with pytest.raises(db_module.MigrationError, match="still at schema version 3"):
        build_container(s)
    e = db_module.make_engine(s.resolved_database_url)
    with e.connect() as conn:
        tables = {r[0] for r in conn.execute(text("select name from sqlite_master"))}
        assert conn.execute(text("select value from app_meta where key = 'schema_version'")
                            ).scalar() == "3"
    e.dispose()
    assert "emergency_stop" not in tables                 # not half-created
    monkeypatch.undo()
    c = build_container(s)                                # the fix is deployed
    try:
        assert _version(c) == "4" and read_state(c.session_factory).readable
    finally:
        c.engine.dispose()


def test_a_migration_interrupted_by_a_killed_process_is_rolled_back(tmp_path):
    s = make_settings(tmp_path)
    _make_v3(s)
    script = tmp_path / "migrate.py"
    script.write_text(textwrap.dedent("""
        import os, sys
        from pathlib import Path
        sys.path.insert(0, sys.argv[1])
        from tests.conftest import make_settings
        from app import db
        real = db._migrate_v4
        def killed(conn):
            real(conn)
            os._exit(9)                  # killed in the middle of the migration transaction
        db.MIGRATIONS[3] = (4, "v4", killed)
        from app.container import build_container
        build_container(make_settings(Path(sys.argv[2])))
    """))
    r = subprocess.run([sys.executable, str(script), str(BACKEND), str(tmp_path)], cwd=BACKEND,
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 9, r.stderr
    e = db_module.make_engine(s.resolved_database_url)
    with e.connect() as conn:
        assert conn.execute(text("select value from app_meta where key = 'schema_version'")
                            ).scalar() == "3"
        assert "emergency_stop" not in {r[0] for r in conn.execute(text(
            "select name from sqlite_master"))}
    e.dispose()
    c = build_container(s)
    try:
        assert _version(c) == "4" and read_state(c.session_factory).readable
    finally:
        c.engine.dispose()


def test_an_older_release_refuses_a_v4_database(tmp_path, monkeypatch):
    """Code without the stop and operation records must not resume writing."""
    s = make_settings(tmp_path)
    build_container(s).engine.dispose()
    monkeypatch.setattr(db_module, "MIGRATIONS", db_module.MIGRATIONS[:3])   # release v3
    with pytest.raises(db_module.SchemaTooNewError):
        build_container(s)


def test_a_restore_sets_the_stop_active_when_the_current_state_is_unreadable(c):
    db = sqlite_path(c.settings.resolved_database_url)
    old = backup_database(db, c.settings.resolved_backup_dir)          # stop OFF in the backup
    with c.engine.begin() as conn:
        conn.execute(text("update emergency_stop set active = 7"))      # current state invalid
    c.engine.dispose()
    restore_database(old, db, c.settings.data_source, c.settings.resolved_backup_dir, actor="t")
    after = build_container(c.settings)
    try:
        st = read_state(after.session_factory)
        assert st.readable and st.active and "could not be read" in st.reason
    finally:
        after.engine.dispose()
