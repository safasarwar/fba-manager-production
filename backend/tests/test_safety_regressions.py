"""Milestone 7 step 5: regression tests for INTERACTIONS between the safeguards of steps 1-4.

Each test combines two or more mechanisms (job locks, watchdog, cooperative cancellation, shared
rate limits, transaction guards, migrations, snapshots, price claims, idempotency, mock lock) and
checks an observable safety property. Deterministic: fake clocks, explicit heartbeats, events;
temporary databases; Amazon is always an httpx.MockTransport.
"""

import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError

from app import config as config_module
from app import db as db_module
from app import locks
from app import sp_api_check as chk
from app.backup import inspect as inspect_backup
from app.container import build_container
from app.db import init_db, make_engine, make_session_factory
from app.integrations.base import IntegrationNotConfigured, MutationResult
from app.integrations.sp_api.http import (
    OPERATIONS,
    RateLimitStateUnavailable,
    SharedRateLimiter,
    build_sp_api_http_client,
)
from app.jobs import live_sp_api
from app.jobs.runner import JobDefinition, JobRunner
from app.models import (
    AuditLog,
    InventorySnapshot,
    JobLock,
    JobRun,
    Order,
    PriceOperation,
    Product,
    SyncState,
)
from app.services import pricing
from app.services.pricing import PriceChangeConflict, UnconfirmedMutation, change_price
from tests.conftest import ReadsBack, make_settings
from tests.test_live_sp_api_sync import (
    FAKE_CREDS,
    inv,
    inv_page,
    live,  # noqa: F401 (fixture)
    order,
    orders_page,
    seed_products,
)
from tests.test_sp_api_core import FakeTime  # records every sleep

LIST, ORD = OPERATIONS["searchListingsItems"], OPERATIONS["searchOrders"]
INVENTORY_PATH = "/fba/inventory/v1/summaries"
ORDERS_PATH = "/orders/2026-01-01/orders"


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class Recorder:
    """Mock Amazon that records every SP-API request (token requests are answered too)."""

    def __init__(self):
        self.requests = []

    def handle(self, request):
        if request.url.host == "api.amazon.com":
            return httpx.Response(200, json={"access_token": "Atza|FAKE", "token_type": "bearer",
                                             "expires_in": 3600})
        self.requests.append(request)
        return httpx.Response(200, json={"payload": {"inventorySummaries": []}, "orders": []})


def bucket(c, op):
    with c.engine.connect() as conn:
        return conn.execute(text("select * from api_rate_limits where key = :k"),
                            {"k": f"sp_api:{op.name}"}).mappings().first()


def client_for(c, tmp_path, limiter, amazon):
    """An SP-API client on container `c`'s database (shared limiter), fake credentials."""
    s = make_settings(tmp_path / "creds", app_mode="live", **FAKE_CREDS)
    return build_sp_api_http_client(s, limiter=limiter,
                                    transport=httpx.MockTransport(amazon.handle),
                                    lwa_transport=httpx.MockTransport(amazon.handle))


# --- watchdog x shared rate limiter -----------------------------------------------------------


def test_timed_out_job_cannot_reach_amazon_or_spend_allowance(container, tmp_path):
    clock, amazon = FakeClock(), Recorder()
    ft = FakeTime()
    limiter = SharedRateLimiter(container.session_factory, clock=ft.clock, sleep=ft.sleep)
    http = client_for(container, tmp_path, limiter, amazon)

    def job(ctx):
        clock.advance(301)
        assert ctx.lock.watchdog(notify=True)   # the heartbeat cancels and records the run
        http.get("getInventorySummaries", INVENTORY_PATH)   # the thread carries on regardless
        return {}

    runner = JobRunner(container.session_factory, container.settings, container.clients,
                       container.notifier,
                       {"j": JobDefinition("j", "j", job, stall_seconds=300)},
                       clock=clock, heartbeat_seconds=0)
    r = runner.run("j")
    assert r.status == "failed" and r.error_type == "JobTimedOut"
    assert amazon.requests == []                          # nothing sent ...
    assert bucket(container, OPERATIONS["getInventorySummaries"]) is None  # ... nothing reserved


@pytest.mark.parametrize("cause, error", [("stop", "interrupted"), ("timeout", "JobTimedOut"),
                                          ("lock_lost", "LockLostError")])
def test_cancellation_while_waiting_for_a_slot_sends_nothing_and_refunds_exactly(
        container, tmp_path, cause, error):
    clock, amazon, ft = FakeClock(), Recorder(), FakeTime()
    holder = {}

    def sleep(seconds):                                   # the limiter's wait, slice by slice
        ft.sleep(seconds)
        if len(ft.sleeps) == 2:                           # 2 s into an ~89 s wait
            ctx = holder["ctx"]
            if cause == "stop":
                runner.stop_event.set()
            elif cause == "timeout":
                clock.advance(10_000)
            else:
                with container.session_factory() as s:
                    s.get(JobLock, "sync").owner = "someone-else"
                    s.commit()
                ctx.lock.renew()                          # the heartbeat notices

    limiter = SharedRateLimiter(container.session_factory, clock=ft.clock, sleep=sleep)
    limiter._update(ORD, lambda row, now, tokens: ({"tokens": 0.5}, None))  # other process
    http = client_for(container, tmp_path, limiter, amazon)

    def job(ctx):
        holder["ctx"] = ctx
        http.get("searchOrders", ORDERS_PATH)
        return {}

    runner = JobRunner(container.session_factory, container.settings, container.clients,
                       container.notifier, {"sync": JobDefinition("sync", "sync", job)},
                       clock=clock, heartbeat_seconds=0)
    r = runner.run("sync")
    assert (r.status if cause == "stop" else r.error_type) == error
    assert amazon.requests == [] and len(ft.sleeps) == 2
    # Exactly as if no reservation had been made: 0.5 tokens + 2 s of refill.
    assert bucket(container, ORD)["tokens"] == pytest.approx(0.5 + 2 * ORD.rate)


def test_processes_starting_and_migrating_together_share_one_bucket(tmp_path):
    s = make_settings(tmp_path)
    c = build_container(s)                                # make it a schema-v2 database
    with c.engine.begin() as conn:
        conn.execute(text("drop table api_rate_limits"))
        conn.execute(text("update app_meta set value = '2' where key = 'schema_version'"))
    c.engine.dispose()
    barrier, results, engines = threading.Barrier(4), [], []
    lock = threading.Lock()

    def process():
        e = make_engine(s.resolved_database_url)
        engines.append(e)
        barrier.wait()
        init_db(e, "mock", backup_dir=s.resolved_backup_dir)   # migration 3 races here
        lim = SharedRateLimiter(make_session_factory(e), clock=lambda: 1000.0,
                                sleep=lambda _s: None)
        for _ in range(2):
            try:
                w = lim.acquire(LIST, 600)
            except RateLimitStateUnavailable:
                w = None                                  # fail-safe outcome is allowed
            with lock:
                results.append(w)

    threads = [threading.Thread(target=process) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    granted = sorted(w for w in results if w is not None)
    assert len(results) == 8 and len(granted) >= 5
    assert granted[:5] == [0.0] * 5 and all(w > 0 for w in granted[5:])   # burst 5, once
    assert granted[5:] == pytest.approx([0.2 * (i + 1) for i in range(len(granted) - 5)])
    with engines[0].connect() as conn:
        assert conn.execute(text(
            "select value from app_meta where key = 'schema_version'")).scalar() == "4"
    for e in engines:
        e.dispose()


# --- database busy / unrecordable outcomes ----------------------------------------------------


def test_database_busy_at_a_checkpoint_commit_keeps_the_resume_point(live, monkeypatch):
    live.amazon.pages["orders"] = {None: orders_page([order("1")], "T2"),
                                   "T2": orders_page([order("2")], "T3"),
                                   "T3": orders_page([order("3")])}
    reader, armed = live.clients._reader, []
    real_page, real_verify = reader.orders_page, locks.verify_held

    def page(start, end, token):
        if token == "T2":
            armed.append(1)                               # page 2's commit will hit a busy DB
        return real_page(start, end, token)

    def verify(*a, **k):
        if armed:
            raise OperationalError("UPDATE job_locks", {},
                                   sqlite3.OperationalError("database is locked"))
        return real_verify(*a, **k)

    monkeypatch.setattr(reader, "orders_page", page)
    monkeypatch.setattr(locks, "verify_held", verify)
    r = live.runner.run("sync_orders")
    assert r.status == "failed" and r.error_type == "DatabaseBusy"
    with live.session_factory() as s:
        st = s.get(SyncState, live_sp_api.ORDERS_KEY)
        assert st.page_token == "T2" and st.watermark is None     # page 1's checkpoint only
        assert len(s.scalars(select(Order)).all()) == 1
    monkeypatch.undo()
    assert live.runner.run("sync_orders").status == "succeeded"
    with live.session_factory() as s:
        assert len(s.scalars(select(Order)).all()) == 3 and s.get(
            SyncState, live_sp_api.ORDERS_KEY).watermark is not None


def test_a_run_whose_outcome_cannot_be_recorded_never_appears_successful(container,
                                                                         monkeypatch):
    runner = JobRunner(container.session_factory, container.settings, container.clients,
                       container.notifier, {"j": JobDefinition("j", "j", lambda ctx: {})},
                       heartbeat_seconds=0)

    def busy(*a, **k):
        raise OperationalError("UPDATE job_runs", {}, sqlite3.OperationalError("database is locked"))

    monkeypatch.setattr(runner, "_finish", busy)
    with pytest.raises(OperationalError):
        runner.run("j")
    with container.session_factory() as s:
        (row,) = s.scalars(select(JobRun)).all()
        assert row.status == "running"                    # not "succeeded"
        assert s.get(JobLock, "j") is None                # its lock was still released
    monkeypatch.undo()
    assert runner.recover_abandoned() == [row.id]         # closed as failed, with an alert
    with container.session_factory() as s:
        assert s.get(JobRun, row.id).error_type == "AbandonedRun"


# --- migrations ---------------------------------------------------------------------------------


def test_failure_in_a_later_migration_keeps_earlier_ones_and_the_backup(tmp_path, monkeypatch):
    s = make_settings(tmp_path)
    c = build_container(s)                                # make it a release-0.1 (v1) database
    with c.engine.begin() as conn:
        conn.execute(text("drop table api_rate_limits"))
        conn.execute(text("alter table job_runs drop column lock_owner"))
        conn.execute(text("update app_meta set value = '1' where key = 'schema_version'"))
    c.engine.dispose()
    real = list(db_module.MIGRATIONS)

    def broken_v3(conn):
        conn.execute(text("create table half_done (x integer)"))
        raise OperationalError("CREATE", {}, sqlite3.OperationalError("disk I/O error"))

    monkeypatch.setattr(db_module, "MIGRATIONS", real[:2] + [(3, "v3", broken_v3)])
    e = make_engine(s.resolved_database_url)
    with pytest.raises(db_module.MigrationError, match="still at schema version 2"):
        init_db(e, "mock", backup_dir=s.resolved_backup_dir)
    with e.connect() as conn:
        cols = {r[1] for r in conn.execute(text("pragma table_info(job_runs)"))}
        tables = {r[0] for r in conn.execute(text("select name from sqlite_master"))}
    assert "lock_owner" in cols and "half_done" not in tables     # v2 kept, v3 fully undone
    (backup,) = s.resolved_backup_dir.glob("*pre-migration-v1-to-v3*.db")
    assert inspect_backup(backup)["schema_version"] == "1"
    assert inspect_backup(backup)["integrity"] == "ok"
    monkeypatch.setattr(db_module, "MIGRATIONS", real)            # the fix is deployed
    init_db(e, "mock", backup_dir=s.resolved_backup_dir)
    with e.connect() as conn:
        assert conn.execute(text(
            "select value from app_meta where key = 'schema_version'")).scalar() == "4"
    assert backup.exists()                                        # earlier backup untouched
    e.dispose()


# --- snapshots at the commit boundary -----------------------------------------------------------


@pytest.mark.parametrize("cause, outcome", [("stop", ("interrupted", "JobInterrupted")),
                                            ("lock_lost", ("failed", "LockLostError")),
                                            ("timeout", ("failed", "JobTimedOut"))])
def test_snapshot_cancelled_at_its_commit_keeps_the_previous_snapshot(live, monkeypatch, cause,
                                                                     outcome):
    seed_products(live, "SYN-A", "SYN-B")
    live.amazon.pages["inventory"] = {None: inv_page([inv("SYN-A")], "I2"),
                                      "I2": inv_page([inv("SYN-B")])}
    assert live.runner.run("sync_inventory").status == "succeeded"
    with live.session_factory() as s:
        good = sorted((x.sku, x.fulfillable, x.captured_at) for x in s.scalars(
            select(InventorySnapshot)))

    clock = FakeClock()
    runner = JobRunner(live.session_factory, live.settings, live.clients, live.notifier,
                       live.runner.registry, clock=clock, heartbeat_seconds=0)
    live.amazon.pages["inventory"] = {None: inv_page([inv("SYN-A", fulfillable=9)], "I2"),
                                      "I2": inv_page([inv("SYN-B", fulfillable=9)])}
    reader = live.clients._reader
    real_page, real_alerts = reader.inventory_page, live_sp_api.raise_inventory_alerts

    def last_page(token):                                 # before any write: no lock held
        page = real_page(token)
        if token == "I2" and cause == "lock_lost":
            with live.session_factory() as s:
                s.get(JobLock, "sync_inventory").owner = "someone-else"
                s.commit()
        return page

    def after_writes(*a, **k):                            # rows flushed, commit is next
        if cause == "stop":
            runner.stop_event.set()
        elif cause == "timeout":
            clock.advance(10_000)
        return real_alerts(*a, **k)

    monkeypatch.setattr(reader, "inventory_page", last_page)
    monkeypatch.setattr(live_sp_api, "raise_inventory_alerts", after_writes)
    r = runner.run("sync_inventory")
    assert (r.status, r.error_type) == outcome
    with live.session_factory() as s:
        now = sorted((x.sku, x.fulfillable, x.captured_at) for x in s.scalars(
            select(InventorySnapshot)))
    assert now == good                                    # not one row of the new snapshot


# --- price claims -------------------------------------------------------------------------------

SKU = "MOCK-YOGA-M"  # 39.99, floor 33.99, ceiling 47.99


def test_expired_claim_cannot_let_an_older_request_overwrite_a_newer_price(seeded, monkeypatch):
    """The first request's process freezes after sending (its claim stops being renewed and
    expires). Since S2 its operation is then classified UNCERTAIN, so a second request for the
    SKU is refused - nothing newer is sent while the first may still land - and the first's late
    answer cannot overwrite anything or be recorded as applied: it stays uncertain until
    verified. (Before S2 the second request was sent and applied, and only the compare-and-set
    stopped the first from overwriting it; that save is covered by the next test.)"""
    monkeypatch.setattr(pricing, "CLAIM_TTL_SECONDS", 0.3)
    monkeypatch.setattr(pricing.LockHeartbeat, "start", lambda self, interval: None)  # frozen
    entered, release = threading.Event(), threading.Event()

    class FirstApi:
        is_mock = True

        def update_price(self, sku, price):
            entered.set()
            release.wait(30)
            return MutationResult(True, "REQ-1", "ok", is_mock=True)

    class SecondApi:
        is_mock = True
        calls = 0

        def update_price(self, sku, price):
            SecondApi.calls += 1
            return MutationResult(True, "REQ-2", "ok", is_mock=True)

    out = {}

    def first():
        try:
            change_price(seeded.session_factory, seeded.settings, FirstApi, sku=SKU,
                         new_price=41.99, reason="first", actor="t", dry_run=False)
        except Exception as e:  # noqa: BLE001
            out["first"] = e

    t = threading.Thread(target=first)
    t.start()
    assert entered.wait(10)
    deadline = threading.Event()
    deadline.wait(0.5)                                    # the unrenewed claim has expired
    with pytest.raises(PriceChangeConflict, match="unresolved"):
        change_price(seeded.session_factory, seeded.settings, SecondApi, sku=SKU,
                     new_price=38.99, reason="second", actor="t", dry_run=False)
    assert SecondApi.calls == 0                           # nothing newer was sent
    release.set()
    t.join(10)
    assert isinstance(out["first"], UnconfirmedMutation)  # Amazon confirmed it, but too late
    with seeded.session_factory() as s:
        assert s.scalar(select(Product.current_price).where(Product.sku == SKU)) == 39.99
        assert s.scalar(select(PriceOperation.state).where(PriceOperation.sku == SKU)
                        ) == "uncertain"
        assert s.scalar(select(AuditLog).where(AuditLog.action == "price_change",
                                               AuditLog.outcome == "applied")) is None


def test_a_confirmed_change_never_overwrites_a_price_that_changed_meanwhile(seeded):
    """The final save is a compare-and-set: e.g. a catalog sync stored a new price while the
    integration call was in flight."""
    class SyncDuringCall(ReadsBack):
        is_mock = True
        shared = True   # passed as a class: one instance per call

        def update_price(self, sku, price):
            with seeded.engine.begin() as conn:
                conn.execute(text("update products set current_price = 38.99 where sku = :s"),
                             {"s": sku})
            self.land(sku, price)
            return MutationResult(True, "REQ-1", "ok", is_mock=True)

    out = change_price(seeded.session_factory, seeded.settings, SyncDuringCall, sku=SKU,
                       new_price=41.99, reason="t", actor="t", dry_run=False)
    assert out.outcome == "applied"                       # Amazon did confirm it ...
    with seeded.session_factory() as s:
        assert s.scalar(select(Product.current_price).where(Product.sku == SKU)) == 38.99
        a = s.get(AuditLog, out.audit_id)
    assert a.details["local_price_updated"] is False      # ... but it overwrote nothing


# --- watchdog x recovery when the timeout cannot be recorded ---------------------------------


def test_unrecordable_timeout_of_a_stuck_job_is_closed_once_by_recovery(container, monkeypatch):
    """The heartbeat cancels a stuck run but cannot write (database error). The run is then
    closed by recovery once its (no longer renewed) lock expires - exactly once, one alert - and
    the stuck thread's late return changes nothing."""
    import time as _time

    from app.models import Alert
    clock = FakeClock()
    entered, release = threading.Event(), threading.Event()

    def stuck(ctx):
        if ctx.run_id > 1:
            return {}
        entered.set()
        release.wait(30)
        return {}

    runner = JobRunner(container.session_factory, container.settings, container.clients,
                       container.notifier,
                       {"j": JobDefinition("j", "j", stuck, stall_seconds=120)},
                       clock=clock, heartbeat_seconds=0.01)

    def cannot_write(*a, **k):
        raise OperationalError("UPDATE job_runs", {}, sqlite3.OperationalError("disk I/O error"))

    monkeypatch.setattr(runner, "_record_timeout", cannot_write)
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", runner.run("j")))
    t.start()
    assert entered.wait(10)
    with container.session_factory() as s:
        expiry = s.get(JobLock, "j").expires_at
    clock.advance(121)                                    # stalled: the heartbeat cancels it
    _time.sleep(0.3)                                      # several beats: none can record it
    with container.session_factory() as s:
        assert s.get(JobRun, 1).status == "running"       # could not be recorded ...
        assert s.get(JobLock, "j").expires_at == expiry   # ... and the lock is not renewed
    assert runner.recover_abandoned() == []               # still within its lock TTL
    clock.advance(container.settings.job_lock_ttl_seconds)
    assert runner.recover_abandoned() == [1]              # closed by recovery ...
    assert runner.recover_abandoned() == []               # ... exactly once
    release.set()
    t.join(10)
    assert out["r"].status == "failed" and out["r"].error_type == "AbandonedRun"
    with container.session_factory() as s:
        alerts = s.scalars(select(Alert).where(
            Alert.dedupe_key == "automation:job_failed:j")).all()
        assert len(alerts) == 1
        assert [r.status for r in s.scalars(select(JobRun).order_by(JobRun.id))] == ["failed"]


# --- idempotency across recovery ----------------------------------------------------------------


def test_rerunning_a_slot_after_an_abandoned_run_executes_exactly_once(container):
    executed = []
    runner = JobRunner(container.session_factory, container.settings, container.clients,
                       container.notifier,
                       {"j": JobDefinition("j", "j", lambda ctx: executed.append(1) or {})},
                       heartbeat_seconds=0)
    past = datetime.now(UTC) - timedelta(hours=1)
    with container.session_factory() as s:                 # killed mid-run in slot "slot-7"
        s.add(JobRun(job_name="j", trigger="scheduler", idempotency_key="slot-7",
                     status="running", attempts=1, started_at=past, mode="mock",
                     lock_owner="dead"))
        s.add(JobLock(job_name="j", owner="dead", acquired_at=past, expires_at=past))
        s.commit()
    assert runner.run("j", idempotency_key="slot-7").status == "succeeded"
    assert runner.run("j", idempotency_key="slot-7").status == "skipped_duplicate"
    assert runner.recover_abandoned() == []
    assert executed == [1]
    with container.session_factory() as s:
        statuses = s.scalars(select(JobRun.status).order_by(JobRun.id)).all()
    assert statuses == ["failed", "succeeded", "skipped_duplicate"]


# --- mock mode and the deployment lock ----------------------------------------------------------


def test_mock_locked_sp_api_check_never_opens_or_creates_a_database(tmp_path, monkeypatch):
    lock = tmp_path / "MOCK_LOCK"
    lock.write_text("x")
    monkeypatch.setattr(config_module, "MOCK_LOCK_FILE", lock)
    s = make_settings(tmp_path)                           # mock mode, image lock present
    assert s.mock_locked
    with pytest.raises(IntegrationNotConfigured, match="mock-locked"):
        chk._shared_limiter(s, {})                        # refused BEFORE touching a database
    lines = []
    code = chk.run_check(s, confirm=True, out=lines.append)
    assert code == chk.CONFIG_MISSING
    assert not list(tmp_path.rglob("*.db"))               # no database was created or opened
    with pytest.raises(Exception, match="mock-locked"):   # credentials cannot even be set
        make_settings(tmp_path, **FAKE_CREDS)


def test_mock_mode_never_falls_back_to_a_live_reader(container):
    with pytest.raises(RuntimeError, match="live-only"):
        container.clients.sp_api_reader()
    assert container.settings.is_mock and not container.settings.live_mutations_armed
