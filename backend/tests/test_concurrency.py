"""Milestone S3: delayed workers, expired claims, stale updates, concurrent recovery and
reconciliation, schema-version safety and the read-only operations API.

A "delayed worker" is simulated deterministically: worker A runs in a thread and freezes at a
named point BETWEEN transactions (pricing._pause_point) with its heartbeat disabled, so its
claim's lease expires exactly as for a frozen process. Mock / test databases only."""

import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app import db as db_module
from app.container import build_container
from app.emergency_stop import EmergencyStopActive, set_stop
from app.integrations.base import MutationResult
from app.main import create_app
from app.models import Alert, AuditLog, PriceOperation, Product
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
A_PRICE, B_PRICE = 41.49, 38.99
TTL = 1.5          # long enough that a busy test machine does not expire it early


@pytest.fixture
def c(seeded):
    record_health(seeded)
    return seeded


class Recording(ReadsBack):
    is_mock = True

    def __init__(self):
        self.calls = []

    def update_price(self, sku, price):
        self.calls.append((sku, price))
        self.land(sku, price)
        return MutationResult(True, "req", "ok", is_mock=True)


class ToMock:
    """Sends to the MOCK marketplace (through the guarded client) and counts the sends."""
    is_mock = True

    def __init__(self, c):
        self.real, self.calls = c.clients.sp_api(), []

    def update_price(self, sku, price):
        self.calls.append((sku, price))
        return self.real.update_price(sku, price)

    def get_pricing(self, skus):                      # read back from the mock marketplace
        return self.real.get_pricing(skus)


class Pause:
    """Freezes the FIRST worker that reaches `point` until released."""

    def __init__(self, point):
        self.point, self.reached, self.go, self.used = point, threading.Event(), threading.Event(), False

    def __call__(self, name):
        if name == self.point and not self.used:
            self.used = True
            self.reached.set()
            assert self.go.wait(60)


@pytest.fixture
def frozen(monkeypatch):
    """Worker A's heartbeat never renews its claim (a frozen process), and leases are short."""
    monkeypatch.setattr(pricing, "CLAIM_TTL_SECONDS", TTL)
    monkeypatch.setattr(pricing.LockHeartbeat, "start", lambda self, interval: None)

    def start(c, point, api, price=A_PRICE):
        pause = Pause(point)
        monkeypatch.setattr(pricing, "_pause_point", pause)
        out = {}

        def run():
            try:
                out["result"] = change(c, api, price)
            except Exception as e:  # noqa: BLE001
                out["error"] = e

        t = threading.Thread(target=run)
        t.start()
        assert pause.reached.wait(60), out
        return pause, t, out

    return start


def change(c, api, price, **kw):
    return change_price(c.session_factory, c.settings, lambda: api, sku=SKU, new_price=price,
                        reason="test", actor=kw.pop("actor", "t"), dry_run=False, **kw)


def expire():
    time.sleep(TTL * 2.5)


def resume(pause, t):
    pause.go.set()
    t.join(60)
    assert not t.is_alive()


def op_states(c):
    with c.session_factory() as s:
        return [o.state for o in s.scalars(select(PriceOperation).where(PriceOperation.sku == SKU)
                                           .order_by(PriceOperation.id))]


def local_price(c):
    with c.session_factory() as s:
        return s.scalar(select(Product.current_price).where(Product.sku == SKU))


def mock_price(c):
    return next(i.price for i in c.clients.sp_api().list_catalog() if i.sku == SKU)


def active(c, key):
    with c.session_factory() as s:
        return s.scalars(select(Alert).where(Alert.dedupe_key == key,
                                             Alert.status.in_(("open", "acknowledged")))).all()


# --- delayed worker A resumes at each point -----------------------------------------------


def test_a_resumes_before_its_intent_after_b_took_over(c, frozen):
    a = Recording()
    pause, t, out = frozen(c, "before_intent", a)
    expire()
    b = Recording()
    assert change(c, b, B_PRICE).outcome == "applied"      # B legitimately took the expired claim
    resume(pause, t)
    assert isinstance(out["error"], PriceChangeConflict) and "paused" in str(out["error"])
    assert a.calls == [] and b.calls == [(SKU, B_PRICE)]
    assert local_price(c) == B_PRICE and op_states(c) == ["verified"]


def test_a_resumes_before_submission_after_recovery_and_b(c, frozen):
    a = Recording()
    pause, t, out = frozen(c, "before_submit", a)
    expire()
    b = Recording()
    assert change(c, b, B_PRICE).outcome == "applied"      # B's recovery: A's intent -> not_sent
    resume(pause, t)
    assert isinstance(out["error"], PriceChangeConflict)
    assert a.calls == [] and op_states(c) == ["not_sent", "verified"]
    assert local_price(c) == B_PRICE


def test_a_resumes_before_its_final_check_never_sends_and_corrects_the_record(c, frozen):
    a = Recording()
    pause, t, out = frozen(c, "before_final_check", a)
    expire()
    b = Recording()
    with pytest.raises(PriceChangeConflict, match="unresolved"):
        change(c, b, B_PRICE)                               # A may have sent: B is refused
    assert op_states(c) == ["uncertain"] and len(active(c, f"pricing:uncertain:{SKU}")) == 1
    resume(pause, t)
    assert isinstance(out["error"], PriceChangeConflict)
    assert a.calls == [] and b.calls == []                  # nobody sent anything
    assert op_states(c) == ["not_sent"]                     # A knows it never sent
    assert active(c, f"pricing:uncertain:{SKU}") == []
    with c.session_factory() as s:
        last = s.scalar(select(AuditLog).where(AuditLog.action == "price_change")
                        .order_by(AuditLog.id.desc()).limit(1))
    assert last.outcome == "not_sent" and last.details["aborted_by_worker"] is True
    assert change(c, b, B_PRICE).outcome == "applied"       # now B may proceed


def test_a_worker_whose_lease_expired_stops_even_if_nobody_else_acted(c, frozen):
    """An expired lease alone stops the worker at its final check (no recovery or other
    worker ran meanwhile): it may already have been given up as abandoned."""
    a = Recording()
    pause, t, out = frozen(c, "before_final_check", a)
    expire()
    resume(pause, t)
    assert isinstance(out["error"], PriceChangeConflict) and a.calls == []
    assert op_states(c) == ["not_sent"]


def test_recovery_with_a_clock_ahead_cannot_make_a_worker_send(c, monkeypatch):
    """Another process whose clock runs ahead sees the lease as expired and classifies the
    operation while the worker's own (correct) clock still says the lease is valid: the
    worker's final check of the operation's state stops it."""
    from datetime import timedelta

    from app.db import utcnow
    monkeypatch.setattr(pricing.LockHeartbeat, "start", lambda self, interval: None)
    pause = Pause("before_final_check")
    monkeypatch.setattr(pricing, "_pause_point", pause)
    a, out = Recording(), {}

    def run():
        try:
            change(c, a, A_PRICE)
        except Exception as e:  # noqa: BLE001
            out["error"] = e

    t = threading.Thread(target=run)
    t.start()
    assert pause.reached.wait(60)
    skewed = recover_interrupted_operations(c.session_factory, c.settings,
                                            now=utcnow() + timedelta(minutes=10))
    assert skewed["uncertain"] == 1
    resume(pause, t)
    assert isinstance(out["error"], PriceChangeConflict) and a.calls == []
    assert op_states(c) == ["not_sent"]


def test_a_resuming_after_its_final_check_sends_late_and_stays_uncertain(c, frozen):
    """The documented residual: a worker past its last check cannot be stopped locally. Its
    late request is never treated as a success, and the SKU stays blocked until verified."""
    a = ToMock(c)
    pause, t, out = frozen(c, "before_send", a)
    expire()
    b = Recording()
    with pytest.raises(PriceChangeConflict):
        change(c, b, B_PRICE)
    resume(pause, t)
    assert a.calls == [(SKU, A_PRICE)] and b.calls == []
    assert isinstance(out["error"], UnconfirmedMutation)
    assert op_states(c) == ["uncertain"] and local_price(c) == 39.99   # not "applied"
    assert mock_price(c) == A_PRICE                         # it did land at the marketplace
    r = c.runner.run("reconcile_price_changes", trigger="api")
    assert r.result["verified"] == 1 and op_states(c) == ["verified"]
    assert local_price(c) == A_PRICE


def test_a_stale_worker_cannot_overwrite_newer_state_when_finalizing(c, frozen):
    """A paused after its provider answered and its read-back verified - but before recording
    it. Recovery (lease expired) can only call the operation uncertain; B is refused; A's late
    record changes nothing, so no "applied" row and no local price change exist."""
    a = Recording()
    pause, t, out = frozen(c, "before_finalize", a)
    expire()
    assert recover_interrupted_operations(c.session_factory, c.settings)["uncertain"] == 1
    b = Recording()
    with pytest.raises(PriceChangeConflict, match="unresolved"):
        change(c, b, 40.99)
    resume(pause, t)
    assert isinstance(out["error"], UnconfirmedMutation)
    assert local_price(c) == 39.99                          # A's stale finalize changed nothing
    assert op_states(c) == ["uncertain"] and b.calls == []
    with c.session_factory() as s:
        assert s.scalar(select(text("count(*)")).select_from(AuditLog).where(
            AuditLog.action == "price_change", AuditLog.outcome == "applied")) == 0


def test_a_live_claim_blocks_recovery_and_other_workers(c, monkeypatch):
    """No expiry: a worker that is merely slow keeps its operation and its SKU."""
    monkeypatch.setattr(pricing.LockHeartbeat, "start", lambda self, interval: None)
    pause = Pause("before_send")
    monkeypatch.setattr(pricing, "_pause_point", pause)
    a, out = Recording(), {}
    t = threading.Thread(target=lambda: out.setdefault("r", change(c, a, A_PRICE)))
    t.start()
    assert pause.reached.wait(60)
    assert recover_interrupted_operations(c.session_factory, c.settings)["still_owned"] == 1
    with pytest.raises(PriceChangeConflict, match="in progress"):
        change(c, Recording(), B_PRICE)
    resume(pause, t)
    assert out["r"].outcome == "applied" and op_states(c) == ["verified"]


def test_a_stop_switched_on_while_a_worker_is_paused_blocks_its_send(c, monkeypatch):
    monkeypatch.setattr(pricing.LockHeartbeat, "start", lambda self, interval: None)
    pause = Pause("before_final_check")
    monkeypatch.setattr(pricing, "_pause_point", pause)
    a, out = Recording(), {}

    def run():
        try:
            change(c, a, A_PRICE)
        except Exception as e:  # noqa: BLE001
            out["error"] = e

    t = threading.Thread(target=run)
    t.start()
    assert pause.reached.wait(60)
    set_stop(c.session_factory, c.settings, active=True, reason="incident", actor="ops",
             via="test")
    resume(pause, t)
    assert isinstance(out["error"], EmergencyStopActive)
    assert a.calls == [] and op_states(c) == ["blocked"]


# --- concurrent recovery and reconciliation ------------------------------------------------


def test_concurrent_recovery_and_reconciliation_settle_once(c, frozen):
    a = ToMock(c)
    pause, t, out = frozen(c, "before_send", a)
    resume(pause, t)                     # sent and applied at the mock ...
    assert op_states(c) == ["verified"]
    # ... now an uncertain one to settle: make a fresh operation that recovery must classify
    with c.engine.begin() as conn:
        conn.execute(text("update price_operations set state = 'submitting', "
                          "claim_owner = 'dead'"))
    barrier, results = threading.Barrier(6), []

    def recover():
        barrier.wait()
        results.append(("recover", recover_interrupted_operations(c.session_factory,
                                                                  c.settings)))

    def reconcile():
        barrier.wait()
        with c.session_factory() as s:
            for _ in range(3):
                results.append(("reconcile", reconcile_price_changes(s, c.settings,
                                                                     c.clients.sp_api)[0]))
                time.sleep(0.05)

    threads = [threading.Thread(target=f) for f in (recover, recover, recover, reconcile,
                                                     reconcile, reconcile)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(120)
    with c.session_factory() as s:                          # settle whatever is left
        final, _ = reconcile_price_changes(s, c.settings, c.clients.sp_api)
    assert sum(r[1].get("uncertain", 0) for r in results if r[0] == "recover") == 1
    verified = sum(r[1].get("verified", 0) for r in results if r[0] == "reconcile")
    assert verified + final["verified"] == 1                 # verified exactly once
    with c.session_factory() as s:
        outcomes = [a.outcome for a in s.scalars(select(AuditLog).where(
            AuditLog.action == "price_change").order_by(AuditLog.id))]
    # the original applied row, ONE recovery "uncertain", ONE verification "applied"
    assert outcomes == ["applied", "uncertain", "applied"]
    assert op_states(c) == ["verified"]


# --- schema versions ----------------------------------------------------------------------


def _stamp(s, value):
    c = build_container(s)
    with c.engine.begin() as conn:
        if value is None:
            conn.execute(text("delete from app_meta where key = 'schema_version'"))
        else:
            conn.execute(text("update app_meta set value = :v where key = 'schema_version'"),
                         {"v": value})
    c.engine.dispose()


@pytest.mark.parametrize("value, error", [
    ("0", db_module.SchemaInvalidError), ("-3", db_module.SchemaInvalidError),
    ("", db_module.SchemaInvalidError), ("4.0", db_module.SchemaInvalidError),
    ("99", db_module.SchemaTooNewError),
    (None, db_module.SchemaInvalidError),   # stamp lost on a database with v2+ schema
])
def test_unsupported_missing_or_corrupt_schema_versions_refuse_to_start(tmp_path, value, error):
    s = make_settings(tmp_path)
    _stamp(s, value)
    with pytest.raises(error):
        build_container(s)
    with pytest.raises(error):                       # the API server cannot start either
        create_app(s)


def test_new_databases_are_stamped_atomically_with_their_creation(tmp_path):
    s = make_settings(tmp_path)
    url, engines, errors = s.resolved_database_url, [], []
    barrier = threading.Barrier(5)

    def start():
        e = db_module.make_engine(url)
        engines.append(e)
        barrier.wait()
        try:
            db_module.init_db(e, "mock")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(5)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(60)
    assert errors == []
    with engines[0].connect() as conn:
        assert conn.execute(text("select value from app_meta where key = 'schema_version'")
                            ).scalar() == "4"
        assert conn.execute(text("select count(*) from emergency_stop")).scalar() == 1
    for e in engines:
        e.dispose()


# --- the operations API and its authorization ----------------------------------------------

FIELDS = {"operation_id", "sku", "state", "unresolved", "previous_price", "requested_price",
          "observed_price", "category", "created_at", "submit_started_at", "response_at",
          "verified_at", "finalized_at", "next_step"}


def _ops_for_api(c):
    assert change(c, Recording(), A_PRICE).outcome == "applied"

    class Lost(Recording):
        def update_price(self, sku, price):
            raise TimeoutError("lost")

    with pytest.raises(UnconfirmedMutation):
        change_price(c.session_factory, c.settings, lambda: Lost(), sku="MOCK-YOGA-L",
                     new_price=41.99, reason="secret-ish reason text", actor="alice",
                     dry_run=False)


def test_the_operations_api_is_read_only_minimal_and_ordered(c):
    _ops_for_api(c)
    with TestClient(create_app(c.settings, c)) as tc:
        assert tc.get("/api/price-operations").status_code == 401        # signed in only
        login(tc, c, "viewer")
        rows = tc.get("/api/price-operations").json()
        assert [r["sku"] for r in rows] == ["MOCK-YOGA-L", SKU]           # unresolved first
        assert all(set(r) == FIELDS for r in rows)
        body = tc.get("/api/price-operations").text
        for leak in ("alice", "secret-ish", "claim", "owner", "request_id", '"req"'):
            assert leak not in body
        first = rows[0]
        assert first["unresolved"] and first["state"] == "uncertain"
        assert first["category"] == "unexpected_error" and "Never resent" in first["next_step"]
        assert [r["sku"] for r in tc.get("/api/price-operations?unresolved=true").json()] == [
            "MOCK-YOGA-L"]
        assert tc.get("/api/status").json()["operations"] == {"unresolved": 1, "in_progress": 0}
        for method in ("post", "put", "delete"):                          # no write verbs
            assert getattr(tc, method)("/api/price-operations").status_code == 405


@pytest.mark.parametrize("role, code", [("viewer", 403), ("operator", 403), ("admin", 200)])
def test_manual_resolution_is_admin_only_and_needs_a_reason(c, role, code):
    _ops_for_api(c)
    with TestClient(create_app(c.settings, c)) as tc:
        login(tc, c, role)
        if role == "admin":
            assert tc.post("/api/pricing/MOCK-YOGA-L/resolve",
                           json={"applied": False}).status_code == 422
        r = tc.post("/api/pricing/MOCK-YOGA-L/resolve",
                    json={"applied": False, "reason": "Seller Central shows 39.99"})
        assert r.status_code == code
    with c.session_factory() as s:
        st = s.scalar(select(PriceOperation.state).where(PriceOperation.sku == "MOCK-YOGA-L"))
    assert st == ("resolved_not_applied" if code == 200 else "uncertain")
