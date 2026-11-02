"""Milestone 7 step 4: database safety - short write transactions, nothing saved after
cancellation, bounded lock contention, safe concurrent writers, resumable order checkpoints,
all-or-nothing snapshots, safe price claims and race-safe start-up / migrations.

The decisive probe: while a (mock) Amazon request is in flight, a SEPARATE SQLite connection
tries to take the write lock with zero wait. If it gets it, no transaction anywhere held it.
"""

import sqlite3
import threading
import time
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError

from app import db as db_module
from app.backup import inspect as inspect_backup
from app.container import build_container
from app.db import init_db, make_engine
from app.integrations.base import MutationResult
from app.integrations.sp_api.http import SharedRateLimiter, build_sp_api_http_client
from app.integrations.sp_api.reader import SpApiReader
from app.jobs import live_sp_api
from app.jobs.runner import DatabaseBusy, JobDefinition, JobRunner, _classify, holds_write_lock
from app.models import (
    AppMeta,
    AuditLog,
    InventorySnapshot,
    JobRun,
    Order,
    Product,
    SyncState,
)
from app.services import pricing
from app.services.pricing import PriceChangeConflict, change_price
from tests.conftest import TEST_PASSWORD, ReadsBack, make_settings
from tests.test_live_sp_api_sync import (
    FAKE_CREDS,
    FakeAmazon,
    FakeTime,
    inv,
    inv_page,
    listing,
    listings_page,
    order,
    orders_page,
    seed_products,
)


def db_path(c) -> str:
    return c.engine.url.database


def write_lock_free(path: str) -> bool:
    """Can another connection take SQLite's write lock right now, without waiting?"""
    con = sqlite3.connect(path, timeout=0)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.rollback()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        con.close()


class ProbingAmazon(FakeAmazon):
    """Scripted fake Amazon that, at every SP-API request, records whether the write lock was
    free - i.e. whether any transaction was open while the network call was in flight."""

    def __init__(self, path: str):
        super().__init__()
        self.path, self.lock_free = path, []

    def handle(self, request):
        if request.url.host != "api.amazon.com":
            self.lock_free.append(write_lock_free(self.path))
        return super().handle(request)


@pytest.fixture
def live(tmp_path):
    s = make_settings(tmp_path, app_mode="live", job_retry_base_seconds=0, **FAKE_CREDS)
    c = build_container(s, sleep=lambda _s: None)
    amazon, ft = ProbingAmazon(db_path(c)), FakeTime()
    http = build_sp_api_http_client(s, limiter=SharedRateLimiter(c.session_factory,
                                                                 clock=ft.clock, sleep=ft.sleep),
                                    transport=httpx.MockTransport(amazon.handle),
                                    lwa_transport=httpx.MockTransport(amazon.handle),
                                    clock=ft.clock, sleep=ft.sleep, rng=lambda: 1.0)
    c.clients._reader = SpApiReader(http, s)
    c.amazon = amazon
    yield c
    c.engine.dispose()


def count(c, model, *where):
    with c.session_factory() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


# --- no write transaction during network calls ----------------------------------------------


def test_live_syncs_never_hold_the_write_lock_during_a_request(live):
    seed_products(live, "SYN-A", "SYN-B")
    live.amazon.pages["orders"] = {None: orders_page([order("1")], "T2"),
                                   "T2": orders_page([order("2")], "T3"),
                                   "T3": orders_page([order("3")])}
    live.amazon.pages["inventory"] = {None: inv_page([inv("SYN-A")], "I2"),
                                      "I2": inv_page([inv("SYN-B")])}
    live.amazon.pages["listings"] = {None: listings_page([listing("SYN-A")], 2, "L2"),
                                     "L2": listings_page([listing("SYN-B")], 2)}
    for job in ("sync_orders", "sync_inventory", "sync_catalog"):
        assert live.runner.run(job).status == "succeeded", job
    assert len(live.amazon.lock_free) == 7 and all(live.amazon.lock_free)


def test_other_writers_proceed_while_a_request_is_in_flight(live):
    """A slow request does not block e.g. a login: another writer commits during the call."""
    live.amazon.pages["orders"] = {None: orders_page([order("1")], "T2"),
                                   "T2": orders_page([order("2")])}
    real, wrote = live.amazon.handle, []

    def slow_request(request):
        if request.url.host != "api.amazon.com":
            other = make_engine(live.settings.resolved_database_url)
            with other.begin() as conn:      # a separate process writing meanwhile
                conn.execute(text("insert into app_meta (key, value) values (:k, 'x')"),
                             {"k": f"other-{len(wrote)}"})
            other.dispose()
            wrote.append(1)
        return real(request)

    live.amazon.handle = slow_request
    live.clients._reader.http._http._transport._inner = httpx.MockTransport(slow_request)
    assert live.runner.run("sync_orders").status == "succeeded"
    assert len(wrote) == 2 and count(live, Order) == 2


def _client_job(container, amazon_handle, tmp_path):
    """A job that writes, does NOT commit, then calls Amazon - the forbidden pattern."""
    s = make_settings(tmp_path / "client", app_mode="live", **FAKE_CREDS)
    http = build_sp_api_http_client(s, limiter=SharedRateLimiter(container.session_factory),
                                    transport=httpx.MockTransport(amazon_handle),
                                    lwa_transport=httpx.MockTransport(amazon_handle))

    def job(ctx):
        ctx.session.add(AppMeta(key="marker", value="uncommitted"))
        ctx.session.flush()                  # takes SQLite's write lock
        http.get("getInventorySummaries", "/fba/inventory/v1/summaries")
        return {}

    return job


def test_external_call_while_holding_the_write_lock_is_refused_and_sends_nothing(container,
                                                                                tmp_path):
    sent = []

    def amazon(request):
        sent.append(request)
        return httpx.Response(200, json={})

    runner = JobRunner(container.session_factory, container.settings, container.clients,
                       container.notifier, {"j": JobDefinition(
                           "j", "j", _client_job(container, amazon, tmp_path))},
                       heartbeat_seconds=0)
    r = runner.run("j")
    assert r.status == "failed" and r.error_type == "WriteTransactionHeld"
    assert sent == []                        # not even the token exchange
    with container.session_factory() as s:
        assert s.get(AppMeta, "marker") is None   # the uncommitted write was rolled back


def test_checkpoint_with_uncommitted_writes_fails_but_pending_objects_do_not(container):
    def flushed(ctx):
        ctx.session.add(AppMeta(key="marker", value="x"))
        ctx.session.flush()
        ctx.checkpoint()
        return {}

    def pending_only(ctx):                   # added but not flushed: no lock is held yet
        ctx.session.add(AppMeta(key="marker", value="saved"))
        assert not holds_write_lock(ctx.session)
        ctx.checkpoint()
        return {}

    runner = JobRunner(container.session_factory, container.settings, container.clients,
                       container.notifier,
                       {"a": JobDefinition("a", "a", flushed), "b": JobDefinition("b", "b",
                                                                                  pending_only)},
                       heartbeat_seconds=0)
    assert runner.run("a").error_type == "WriteTransactionHeld"
    assert runner.run("b").status == "succeeded"
    with container.session_factory() as s:
        assert s.get(AppMeta, "marker").value == "saved"


# --- lock contention: bounded, predictable ----------------------------------------------------


def test_sqlite_busy_is_classified_and_not_retried(container):
    attempts = []

    def busy(ctx):
        attempts.append(ctx.attempt)
        ctx.session.add(AppMeta(key="marker", value="x"))
        raise OperationalError("INSERT ...", {}, sqlite3.OperationalError("database is locked"))

    runner = JobRunner(container.session_factory, container.settings, container.clients,
                       container.notifier, {"j": JobDefinition("j", "j", busy)},
                       heartbeat_seconds=0)
    r = runner.run("j")
    assert r.status == "failed" and r.error_type == "DatabaseBusy" and attempts == [1]
    assert "locked by another writer" in r.error_message
    with container.session_factory() as s:
        assert s.get(AppMeta, "marker") is None
    other = OperationalError("x", {}, sqlite3.OperationalError("no such table: t"))
    assert _classify(other) is other         # only lock contention is reclassified
    assert isinstance(_classify(OperationalError("x", {}, Exception("database is busy"))),
                      DatabaseBusy)


def test_a_held_write_lock_makes_other_writers_wait_only_up_to_the_busy_timeout(tmp_path):
    c = build_container(make_settings(tmp_path))
    holder = sqlite3.connect(db_path(c), timeout=0)
    holder.execute("BEGIN IMMEDIATE")
    try:
        impatient = sqlite3.connect(db_path(c), timeout=0.3)
        t0 = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            impatient.execute("insert into app_meta (key, value) values ('k', 'v')")
        assert 0.25 <= time.monotonic() - t0 < 5          # waited, but boundedly
        impatient.close()
    finally:
        holder.rollback()
        holder.close()
    with c.engine.connect() as conn:                       # the app's own bound: 15 s
        assert conn.execute(text("pragma busy_timeout")).scalar() == 15000
    c.engine.dispose()


def test_concurrent_writers_do_not_corrupt_or_lose_data(tmp_path):
    c = build_container(make_settings(tmp_path))

    def writer(i):
        def job(ctx):
            for n in range(20):
                ctx.session.add(AppMeta(key=f"w{i}-{n}", value="x"))
                ctx.session.commit()
            return {}
        return job

    jobs = {f"w{i}": JobDefinition(f"w{i}", "w", writer(i)) for i in range(6)}
    runners = []
    for _ in range(6):                       # each "process" with its own engine/connections
        e = make_engine(c.settings.resolved_database_url)
        from app.db import make_session_factory
        runners.append(JobRunner(make_session_factory(e), c.settings, c.clients, c.notifier,
                                 jobs, heartbeat_seconds=0))
    results = []
    threads = [threading.Thread(target=lambda i=i: results.append(runners[i].run(f"w{i}")))
               for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert sorted(r.status for r in results) == ["succeeded"] * 6
    assert count(c, AppMeta, AppMeta.key.like("w%")) == 120
    with c.engine.connect() as conn:
        assert conn.execute(text("pragma integrity_check")).scalar() == "ok"
    for r in runners:
        r.sf.kw["bind"].dispose()
    c.engine.dispose()


# --- order checkpoints and snapshots -----------------------------------------------------------


def test_order_checkpoint_survives_a_database_error_and_resumes(live, monkeypatch):
    live.amazon.pages["orders"] = {None: orders_page([order("1")], "T2"),
                                   "T2": orders_page([order("2")], "T3"),
                                   "T3": orders_page([order("3")])}
    real, calls = live_sp_api._save_orders, []

    def busy_on_page_2(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise OperationalError("INSERT", {}, sqlite3.OperationalError("database is locked"))
        return real(*a, **k)

    monkeypatch.setattr(live_sp_api, "_save_orders", busy_on_page_2)
    r = live.runner.run("sync_orders")
    assert r.status == "failed" and r.error_type == "DatabaseBusy"
    with live.session_factory() as s:
        assert s.get(SyncState, live_sp_api.ORDERS_KEY).page_token == "T2"   # page 1 kept
    assert count(live, Order) == 1
    monkeypatch.undo()
    assert live.runner.run("sync_orders").status == "succeeded"             # resumes at T2
    assert count(live, Order) == 3


def test_failed_inventory_snapshot_never_replaces_the_previous_one(live, monkeypatch):
    seed_products(live, "SYN-A", "SYN-B")
    live.amazon.pages["inventory"] = {None: inv_page([inv("SYN-A")], "I2"),
                                      "I2": inv_page([inv("SYN-B")])}
    assert live.runner.run("sync_inventory").status == "succeeded"
    with live.session_factory() as s:
        good = sorted((x.sku, x.fulfillable, x.captured_at) for x in s.scalars(
            select(InventorySnapshot)))
    # 1) incomplete: page 2 keeps failing
    live.amazon.pages["inventory"] = {None: inv_page([inv("SYN-A", fulfillable=1)], "I2"),
                                      "I2": [httpx.Response(503)]}
    assert live.runner.run("sync_inventory").status == "failed"
    # 2) complete, but the write phase fails before its commit
    live.amazon.pages["inventory"] = {None: inv_page([inv("SYN-A", fulfillable=2)], "I2"),
                                      "I2": inv_page([inv("SYN-B", fulfillable=2)])}
    monkeypatch.setattr(live_sp_api, "raise_inventory_alerts", lambda *a, **k: (_ for _ in ())
                        .throw(OperationalError("x", {}, sqlite3.OperationalError(
                            "database is locked"))))
    r = live.runner.run("sync_inventory")
    assert r.status == "failed" and r.error_type == "DatabaseBusy"
    with live.session_factory() as s:
        now = sorted((x.sku, x.fulfillable, x.captured_at) for x in s.scalars(
            select(InventorySnapshot)))
    assert now == good                       # neither partial snapshot left a single row


def test_truncated_listing_snapshot_changes_nothing(live):
    live.amazon.pages["listings"] = {None: listings_page([listing("SYN-A"), listing("SYN-B")],
                                                         2)}
    assert live.runner.run("sync_catalog").status == "succeeded"
    with live.session_factory() as s:
        before = sorted((p.sku, p.title, p.current_price) for p in s.scalars(select(Product)))
    live.amazon.pages["listings"] = {None: listings_page([listing("SYN-A", price="99.00")], 2)}
    r = live.runner.run("sync_catalog")      # Amazon reports 2, sends 1
    assert r.status == "suspect"
    with live.session_factory() as s:
        assert sorted((p.sku, p.title, p.current_price) for p in s.scalars(
            select(Product))) == before


# --- price-update claims ------------------------------------------------------------------------

SKU = "MOCK-YOGA-M"


class SlowApi(ReadsBack):
    is_mock = True

    def __init__(self, seconds=0.0, during=None):
        self.seconds, self.during, self.calls = seconds, during, []

    def update_price(self, sku, price):
        self.calls.append((sku, price))
        if self.during:
            self.during()
        time.sleep(self.seconds)
        self.land(sku, price)
        return MutationResult(True, "REQ", "ok", is_mock=True)


def _price(c):
    with c.session_factory() as s:
        return s.scalar(select(Product.current_price).where(Product.sku == SKU))


def test_price_claim_is_renewed_during_a_slow_call(seeded, monkeypatch):
    monkeypatch.setattr(pricing, "CLAIM_TTL_SECONDS", 0.6)   # renewed every 0.2 s
    started = threading.Event()
    slow = SlowApi(seconds=1.5, during=started.set)
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("a", change_price(
        seeded.session_factory, seeded.settings, lambda: slow, sku=SKU, new_price=41.99,
        reason="test", actor="t", dry_run=False)))
    t.start()
    assert started.wait(10)
    time.sleep(1.0)                          # well past the 0.6 s TTL: unrenewed, it'd be gone
    with pytest.raises(PriceChangeConflict, match="in progress"):
        change_price(seeded.session_factory, seeded.settings, lambda: SlowApi(),
                     sku=SKU, new_price=36.99, reason="test", actor="t", dry_run=False)
    t.join(10)
    assert out["a"].outcome == "applied" and _price(seeded) == 41.99


def test_no_database_transaction_is_open_during_the_price_call(seeded):
    free = []
    api = SlowApi(during=lambda: free.append(write_lock_free(db_path(seeded))))
    change_price(seeded.session_factory, seeded.settings, lambda: api, sku=SKU,
                 new_price=41.99, reason="test", actor="t", dry_run=False)
    assert free == [True]


def test_confirmed_change_never_overwrites_a_price_that_changed_meanwhile(seeded):
    def catalog_sync_meanwhile():            # e.g. a sync stores Amazon's newer price
        with seeded.session_factory() as s:
            s.scalar(select(Product).where(Product.sku == SKU)).current_price = 40.49
            s.commit()

    out = change_price(seeded.session_factory, seeded.settings,
                       lambda: SlowApi(during=catalog_sync_meanwhile), sku=SKU,
                       new_price=41.99, reason="test", actor="t", dry_run=False)
    assert out.outcome == "applied" and _price(seeded) == 40.49   # not overwritten
    with seeded.session_factory() as s:
        a = s.get(AuditLog, out.audit_id)
    assert a.outcome == "applied" and a.details["local_price_updated"] is False


# --- login keeps the write lock short ---------------------------------------------------------


def test_password_rehash_happens_before_the_write_lock_is_taken(container, monkeypatch):
    from app.auth import service as auth_service
    container.auth.create_user("alice", TEST_PASSWORD, "viewer", actor="t")
    seen = []
    real_hash = auth_service.hash_password

    def probing_hash(pw):
        seen.append(write_lock_free(db_path(container)))
        return real_hash(pw)

    monkeypatch.setattr(auth_service, "needs_rehash", lambda h: True)
    monkeypatch.setattr(auth_service, "hash_password", probing_hash)
    container.auth.login("alice", TEST_PASSWORD, ip="1.2.3.4", user_agent="t")
    assert seen == [True]


# --- start-up and migrations ------------------------------------------------------------------


def test_simultaneous_first_start_of_a_new_database(tmp_path):
    s = make_settings(tmp_path)
    s.data_dir.mkdir(parents=True, exist_ok=True)
    url = s.resolved_database_url
    errors, engines = [], []
    barrier = threading.Barrier(6)

    def start():
        e = make_engine(url)
        engines.append(e)
        barrier.wait()
        try:
            init_db(e, "mock")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == []
    e = make_engine(url)
    with e.connect() as conn:
        rows = conn.execute(text("select key, value from app_meta order by key")).all()
    assert rows == [("data_mode", "mock"), ("schema_version", str(db_module.LATEST_SCHEMA_VERSION))]
    for x in engines + [e]:
        x.dispose()


def test_wal_switch_waits_for_another_connection_instead_of_failing(tmp_path):
    """SQLite answers the journal-mode switch with "database is locked" immediately (no busy
    wait) while another connection holds a write lock. The app's connection retries, bounded."""
    path = tmp_path / "fresh.db"
    seed = sqlite3.connect(path)
    seed.execute("create table t (x integer)")
    seed.commit()
    seed.close()                             # a rollback-journal database, not WAL yet
    holder = sqlite3.connect(path, timeout=0, check_same_thread=False)  # released by a Timer
    holder.execute("BEGIN IMMEDIATE")        # e.g. another process creating its tables
    threading.Timer(0.5, holder.rollback).start()
    t0 = time.monotonic()
    e = make_engine(f"sqlite:///{path.as_posix()}")
    with e.connect() as conn:
        assert conn.execute(text("pragma journal_mode")).scalar() == "wal"
    assert 0.4 <= time.monotonic() - t0 < db_module.BUSY_TIMEOUT_SECONDS
    e.dispose()
    holder.close()


def _old_database(tmp_path):
    """A schema-v2 database (as left by the previous release) with some data."""
    s = make_settings(tmp_path)
    c = build_container(s)
    with c.engine.begin() as conn:
        conn.execute(text("drop table api_rate_limits"))
        conn.execute(text("update app_meta set value = '2' where key = 'schema_version'"))
        conn.execute(text("insert into app_meta (key, value) values ('keep', 'me')"))
    c.engine.dispose()
    return s


def test_migration_already_applied_by_another_process_is_tolerated(tmp_path, monkeypatch):
    """The real race window: this process has decided v3 is pending (and is taking its
    pre-migration backup) when another process applies v3 and commits. Migrations run one at a
    time under BEGIN IMMEDIATE and re-check the version inside it, so this one skips v3."""
    from app import backup as backup_module
    s = _old_database(tmp_path)
    url = s.resolved_database_url
    real_backup = backup_module.backup_database
    real_v3 = db_module.MIGRATIONS[2][2]       # the real migration, before it is replaced below

    def backup_then_other_process_migrates(*a, **k):
        path = real_backup(*a, **k)
        other = make_engine(url)
        with other.begin() as oc:
            real_v3(oc)
            oc.execute(text("update app_meta set value = '3' where key = 'schema_version'"))
        other.dispose()
        return path

    monkeypatch.setattr(backup_module, "backup_database", backup_then_other_process_migrates)
    applied = []
    real_migrations = list(db_module.MIGRATIONS)
    monkeypatch.setattr(db_module, "MIGRATIONS", real_migrations[:2] + [
        (3, real_migrations[2][1], lambda conn: applied.append(3))])
    e = make_engine(url)
    init_db(e, "mock", backup_dir=s.resolved_backup_dir)   # no crash, no double application
    assert applied == []
    with e.connect() as conn:
        assert conn.execute(text(
            "select value from app_meta where key = 'schema_version'")).scalar() == "3"
    e.dispose()


def test_two_processes_upgrading_the_same_old_database_at_once(tmp_path):
    s = _old_database(tmp_path)
    url, errors, engines = s.resolved_database_url, [], []
    barrier = threading.Barrier(4)

    def start():
        e = make_engine(url)
        engines.append(e)
        barrier.wait()
        try:
            init_db(e, "mock", backup_dir=s.resolved_backup_dir)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == []
    with engines[0].connect() as conn:
        assert conn.execute(text(
            "select value from app_meta where key = 'schema_version'")).scalar() == "4"
        assert conn.execute(text("select value from app_meta where key = 'keep'")).scalar() == "me"
        assert conn.execute(text("pragma integrity_check")).scalar() == "ok"
    for e in engines:
        e.dispose()


def test_failed_migration_rolls_back_and_names_the_backup(tmp_path, monkeypatch):
    s = _old_database(tmp_path)

    def broken(conn):
        conn.execute(text("create table half_done (x integer)"))
        raise OperationalError("ALTER", {}, sqlite3.OperationalError("disk I/O error"))

    monkeypatch.setattr(db_module, "MIGRATIONS",
                        db_module.MIGRATIONS[:2] + [(3, "api_rate_limits", broken)])
    e = make_engine(s.resolved_database_url)
    with pytest.raises(db_module.MigrationError) as exc:
        init_db(e, "mock", backup_dir=s.resolved_backup_dir)
    (backup,) = s.resolved_backup_dir.glob("*pre-migration-v2-to-v3*.db")
    msg = str(exc.value)
    assert "Migration 3" in msg and "still at schema version 2" in msg and backup.name in msg
    with e.connect() as conn:                # rolled back: version, data, no half-done table
        assert conn.execute(text(
            "select value from app_meta where key = 'schema_version'")).scalar() == "2"
        assert conn.execute(text("select value from app_meta where key = 'keep'")).scalar() == "me"
        tables = {r[0] for r in conn.execute(text("select name from sqlite_master"))}
        assert "half_done" not in tables
    assert inspect_backup(backup)["schema_version"] == "2" and inspect_backup(backup)[
        "integrity"] == "ok"
    e.dispose()


def test_newer_schema_is_still_refused(tmp_path):
    s = make_settings(tmp_path)
    c = build_container(s)
    with c.engine.begin() as conn:
        conn.execute(text("update app_meta set value = '99' where key = 'schema_version'"))
    c.engine.dispose()
    with pytest.raises(db_module.SchemaTooNewError):
        build_container(s)
