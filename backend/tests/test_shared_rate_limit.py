"""Milestone 7 step 3: SP-API rate limits shared between processes through the database.

"Processes" are independent SharedRateLimiter instances on their OWN SQLAlchemy engines (separate
SQLite connections to one database file - the same locking SQLite applies between processes).
One test runs a real child process for end-to-end proof. Time is fake (it doubles as the shared
wall clock). Nothing ever leaves the process: Amazon is an httpx.MockTransport.
"""

import email.utils
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, text

from app import cancellation
from app.db import init_db, make_engine, make_session_factory
from app.integrations.base import IntegrationNotConfigured
from app.integrations.factory import ClientFactory
from app.integrations.sp_api import http as sp_http
from app.integrations.sp_api.http import (
    MAX_BLOCK_SECONDS,
    OPERATIONS,
    RateLimitStateUnavailable,
    SharedRateLimiter,
    SpApiHttpClient,
    SpApiRateLimited,
    _retry_after_seconds,
    build_sp_api_http_client,
)
from app.jobs.runner import JobInterrupted
from app.models import ApiRateLimit
from tests.conftest import make_settings
from tests.test_sp_api_core import (
    CLIENT_ID,
    CLIENT_SECRET,
    INVENTORY,
    LISTINGS,
    ORDERS,
    REFRESH,
    Amazon,
    FakeTime,
)

BACKEND = Path(__file__).resolve().parents[1]
LIST, ORD, INV = (OPERATIONS[n] for n in ("searchListingsItems", "searchOrders",
                                          "getInventorySummaries"))


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path, app_mode="live", sp_api_lwa_client_id=CLIENT_ID,
                         sp_api_lwa_client_secret=CLIENT_SECRET, sp_api_refresh_token=REFRESH)


@pytest.fixture
def db_url(settings):
    engine = make_engine(settings.resolved_database_url)
    init_db(engine, settings.data_source)
    engine.dispose()
    return settings.resolved_database_url


@pytest.fixture
def engines():
    made = []
    yield made
    for e in made:
        e.dispose()


def process(db_url, engines, ft, **kw) -> SharedRateLimiter:
    """A limiter as a separate process would have it: its own engine and connections."""
    engine = make_engine(db_url)
    engines.append(engine)
    return SharedRateLimiter(make_session_factory(engine), clock=ft.clock, sleep=ft.sleep, **kw)


def bucket(db_url, op):
    e = create_engine(db_url)
    with e.connect() as c:
        row = c.execute(text("select * from api_rate_limits where key = :k"),
                        {"k": f"sp_api:{op.name}"}).mappings().first()
    e.dispose()
    return row


def client(settings, limiter, amazon, ft, **overrides) -> SpApiHttpClient:
    s = settings.model_copy(update=overrides) if overrides else settings
    return build_sp_api_http_client(
        s, limiter=limiter, transport=httpx.MockTransport(amazon.sp),
        lwa_transport=httpx.MockTransport(amazon.lwa), clock=ft.clock, sleep=ft.sleep,
        rng=lambda: 1.0)


# --- one allowance across processes ---------------------------------------------------------


def test_two_processes_share_one_allowance(db_url, engines):
    ft = FakeTime()
    a, b = process(db_url, engines, ft), process(db_url, engines, ft)
    waits = [(a if i % 2 else b).acquire(LIST, 60) for i in range(5)]   # burst 5, shared
    assert waits == [0.0] * 5 and ft.sleeps == []
    assert b.acquire(LIST, 60) == pytest.approx(0.2)   # the 6th waits, whoever asks
    assert a.acquire(LIST, 60) == pytest.approx(0.2)   # (time advanced by b's wait)


def test_a_restarted_process_sees_the_allowance_already_used(db_url, engines):
    ft = FakeTime()
    first = process(db_url, engines, ft)
    for _ in range(20):                                  # searchOrders burst 20
        first.acquire(ORD, 120)
    before = bucket(db_url, ORD)
    restarted = process(db_url, engines, ft)             # new process: no fresh burst
    with pytest.raises(SpApiRateLimited, match="budget"):
        restarted.acquire(ORD, 120)                      # next slot ~178 s away > 120 s
    after = bucket(db_url, ORD)
    assert after["tokens"] == before["tokens"] and after["version"] == before["version"]
    assert ft.sleeps == []                               # refused without waiting or reserving


def frozen(db_url, engines) -> SharedRateLimiter:
    """A process whose clock stands still and that never actually sleeps: reservations are made
    but no time passes, so nothing refills."""
    engine = make_engine(db_url)
    engines.append(engine)
    return SharedRateLimiter(make_session_factory(engine), clock=lambda: 1000.0,
                             sleep=lambda _s: None)


def test_concurrent_processes_never_hand_out_the_same_capacity(db_url, engines):
    limiters = [frozen(db_url, engines) for _ in range(8)]
    barrier, results = threading.Barrier(8), []
    lock = threading.Lock()

    def worker(lim):
        barrier.wait()
        try:
            w = lim.acquire(LIST, 600)
        except RateLimitStateUnavailable:
            w = "unavailable"                            # fail-safe outcome under contention
        with lock:
            results.append(w)

    threads = [threading.Thread(target=worker, args=(lim,)) for lim in limiters]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    granted = sorted(w for w in results if w != "unavailable")
    assert len(results) == 8 and len(granted) >= 5
    assert granted[:5] == [0.0] * 5                      # exactly the burst is immediate
    queued = granted[5:]                                 # the rest queue at distinct slots
    assert queued == pytest.approx([0.2 * (i + 1) for i in range(len(queued))])
    row = bucket(db_url, LIST)
    assert row["tokens"] == pytest.approx(5 - len(granted))   # one reservation per grant


def test_distinct_operations_do_not_block_each_other(db_url, engines):
    ft = FakeTime()
    lim = process(db_url, engines, ft)
    for _ in range(20):
        lim.acquire(ORD, 120)
    lim.throttled(ORD, 600, 1.0)                         # orders blocked for 10 minutes
    assert lim.acquire(LIST, 1) == 0.0 and lim.acquire(INV, 1) == 0.0


# --- response headers -------------------------------------------------------------------------


def test_reported_rate_is_shared_and_bad_headers_are_ignored(db_url, engines):
    ft = FakeTime()
    a, b = process(db_url, engines, ft), process(db_url, engines, ft)
    a.observe_limit(INV, "0.5")
    assert b.rate(INV) == 0.5
    for bad in (None, "", "abc", "-1", "0", "nan", "inf", "1e9"):
        b.observe_limit(INV, bad)
    assert a.rate(INV) == 0.5


def test_unchanged_rate_header_does_not_write(db_url, engines):
    ft = FakeTime()
    lim = process(db_url, engines, ft)
    lim.observe_limit(INV, "0.5")
    version = bucket(db_url, INV)["version"]
    for _ in range(3):
        lim.observe_limit(INV, "0.5")                    # every response repeats the header
    assert bucket(db_url, INV)["version"] == version     # no extra writes / contention


@pytest.mark.parametrize("value, expected", [
    ("30", 30.0), ("0", 0.0), (" 2.5 ", 2.5),
    (email.utils.formatdate(1000 + 45, usegmt=True), 45.0),       # HTTP date, 45 s ahead
    (email.utils.formatdate(1000 - 60, usegmt=True), 0.0),        # in the past: now
    ("99999", MAX_BLOCK_SECONDS),                                 # capped
    (None, None), ("", None), ("soon", None), ("-5", None), ("nan", None), ("inf", None)])
def test_retry_after_parsing(value, expected):
    assert _retry_after_seconds(value, now=1000.0) == expected


# --- HTTP 429 -----------------------------------------------------------------------------------


def test_429_retry_after_blocks_every_process_and_the_retry_waits(settings, db_url, engines):
    ft = FakeTime()
    amazon = Amazon([httpx.Response(429, headers={"Retry-After": "30"}),
                     httpx.Response(200, json={"items": []})])
    a = process(db_url, engines, ft)
    r = client(settings, a, amazon, ft, sp_api_max_wait_seconds=60).get(
        "searchListingsItems", LISTINGS)
    assert r.data == {"items": []} and len(amazon.requests) == 2
    assert ft.sleeps == [pytest.approx(30.0)]           # waited exactly Retry-After, once
    other = process(db_url, engines, ft)                # meanwhile another process ...
    ft.now -= 10                                         # ... asking 10 s into the block
    assert other.acquire(LIST, 60) == pytest.approx(10.0, abs=0.01)


def test_429_beyond_the_budget_sends_no_hopeless_retry(settings, db_url, engines):
    ft = FakeTime()
    amazon = Amazon([httpx.Response(429, headers={"Retry-After": "300"})] * 3)
    with pytest.raises(SpApiRateLimited, match="blocked after HTTP 429.*budget"):
        client(settings, process(db_url, engines, ft), amazon, ft).get(
            "searchListingsItems", LISTINGS)
    assert len(amazon.requests) == 1 and ft.sleeps == []
    assert bucket(db_url, LIST)["blocked_until"] == pytest.approx(ft.now + 300)


@pytest.mark.parametrize("header", [None, "soon", "-5"])
def test_429_without_usable_retry_after_falls_back_to_refill_or_backoff(settings, db_url,
                                                                       engines, header):
    ft = FakeTime()
    headers = {"Retry-After": header} if header else {}
    amazon = Amazon([httpx.Response(429, headers=headers), httpx.Response(200, json={})])
    client(settings, process(db_url, engines, ft), amazon, ft).get("searchListingsItems",
                                                                   LISTINGS)
    assert ft.sleeps == [pytest.approx(1.0)]   # max(1/rate = 0.2 s, backoff 1.0 s)
    amazon2 = Amazon([httpx.Response(429, headers=headers)])
    with pytest.raises(SpApiRateLimited, match="budget"):      # orders: 1/rate = 178 s > 120 s
        client(settings, process(db_url, engines, ft), amazon2, ft).get("searchOrders",
                                                                        ORDERS)
    assert len(amazon2.requests) == 1


def test_retries_stay_bounded_with_the_shared_limiter(settings, db_url, engines):
    ft = FakeTime()
    amazon = Amazon([httpx.Response(429, headers={"Retry-After": "1"})] * 10)
    with pytest.raises(SpApiRateLimited):
        client(settings, process(db_url, engines, ft), amazon, ft, sp_api_max_retries=3,
               sp_api_max_wait_seconds=600).get("searchListingsItems", LISTINGS)
    assert len(amazon.requests) == 4                    # 1 try + 3 retries, never more


# --- failing safe -------------------------------------------------------------------------------


def test_database_error_sends_nothing(settings, db_url, engines):
    ft = FakeTime()
    lim = process(db_url, engines, ft)
    e = create_engine(db_url)
    with e.begin() as c:
        c.execute(text("drop table api_rate_limits"))   # state unreadable
    e.dispose()
    amazon = Amazon()
    with pytest.raises(RateLimitStateUnavailable, match="nothing was sent"):
        client(settings, lim, amazon, ft).get("searchListingsItems", LISTINGS)
    assert amazon.requests == [] and amazon.token_requests == []


def test_sqlite_lock_contention_fails_safe_without_retry_storms(settings, db_url, engines):
    ft = FakeTime()
    impatient = create_engine(db_url, connect_args={"timeout": 0.2})   # 0.2 s busy timeout
    engines.append(impatient)
    lim = SharedRateLimiter(make_session_factory(impatient), clock=ft.clock, sleep=ft.sleep)
    lim.acquire(LIST, 60)                                # bucket exists
    holder = create_engine(db_url, connect_args={"timeout": 0.2})
    conn = holder.raw_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")                  # another process holds the write lock
        t0 = time.monotonic()
        amazon = Amazon()
        with pytest.raises(RateLimitStateUnavailable):
            client(settings, lim, amazon, ft).get("searchListingsItems", LISTINGS)
        assert time.monotonic() - t0 < 5                 # one bounded wait, no retry storm
        assert amazon.requests == []
    finally:
        conn.rollback()
        conn.close()
        holder.dispose()


def test_endless_compare_and_set_conflicts_fail_safe(db_url, engines, monkeypatch):
    ft = FakeTime()
    lim = process(db_url, engines, ft)
    lim.acquire(LIST, 60)
    real_row = lim._row

    def stale(s, op):                                    # someone else always wrote first
        r = real_row(s, op)
        return SimpleNamespace(**{**r._mapping, "version": r.version - 1})

    monkeypatch.setattr(lim, "_row", stale)
    with pytest.raises(RateLimitStateUnavailable, match="contended"):
        lim.acquire(LIST, 60)


def test_no_in_memory_fallback_exists(settings):
    assert not hasattr(sp_http, "RateLimiter")
    with pytest.raises(TypeError):
        SpApiHttpClient(base_url="https://x", tokens=None)          # limiter is required
    with pytest.raises(IntegrationNotConfigured, match="database"):
        ClientFactory(settings.model_copy(update={"sp_api_seller_id": "A1FAKESELLER00"})
                      ).sp_api_reader()


# --- stale state, crashes, clock jumps --------------------------------------------------------


def test_reservations_of_a_crashed_process_only_delay_until_refill(db_url, engines):
    now = [1000.0]
    clock = lambda: now[0]  # noqa: E731

    def proc():
        engine = make_engine(db_url)
        engines.append(engine)
        return SharedRateLimiter(make_session_factory(engine), clock=clock,
                                 sleep=lambda _s: None)

    crashed = proc()
    for _ in range(7):                                   # 5 burst + 2 reserved, then it died
        crashed.acquire(LIST, 60)                        # before using them
    survivor = proc()
    assert survivor.acquire(LIST, 60) == pytest.approx(0.6)    # waits behind the reservations
    now[0] += 10                                         # the bucket refills completely
    assert [survivor.acquire(LIST, 60) for _ in range(5)] == [0.0] * 5


def test_expired_block_is_ignored_and_clock_moving_back_gives_no_credit(db_url, engines):
    ft = FakeTime()
    lim = process(db_url, engines, ft)
    lim.throttled(LIST, 5, 1.0)                          # a 429 blocks for 5 s
    ft.now += 6                                          # the block has expired:
    assert lim.acquire(LIST, 1) == 0.0                   # ignored (bucket refilled meanwhile)
    stored = bucket(db_url, LIST)["updated_at"]
    ft.now -= 3600                                       # wall clock jumps back an hour
    with pytest.raises(SpApiRateLimited):                # no refill credit for "negative"
        lim.acquire(LIST, 60)                            # time: the old block looks ~1 h away
    after = bucket(db_url, LIST)
    assert after["updated_at"] == stored                 # stored time never moves backwards


# --- cancellation while waiting ---------------------------------------------------------------


def test_cancellation_during_a_wait_ends_it_and_returns_the_slot(db_url, engines):
    ft = FakeTime()
    lim = process(db_url, engines, ft)
    lim.throttled(LIST, 10, 1.0)                         # next slot in 10 s
    tokens_before = bucket(db_url, LIST)["tokens"]
    calls = []

    def check():
        calls.append(1)
        if len(calls) > 3:
            raise JobInterrupted("stop requested")

    with cancellation.bound(check), pytest.raises(JobInterrupted):
        lim.acquire(LIST, 60)
    assert len(ft.sleeps) == 2 and all(s <= 1.0 for s in ft.sleeps)   # sliced, ended early
    assert bucket(db_url, LIST)["tokens"] >= tokens_before            # reservation refunded


def test_cancelled_run_reserves_nothing(db_url, engines):
    ft = FakeTime()
    lim = process(db_url, engines, ft)

    def stop():
        raise JobInterrupted("stop requested")

    with cancellation.bound(stop), pytest.raises(JobInterrupted):
        lim.acquire(LIST, 60)
    assert bucket(db_url, LIST) is None                  # not even created


def test_job_waiting_for_a_shared_slot_is_interrupted_and_sends_nothing(tmp_path):
    """End to end: a live order sync waits in the limiter (another process caused a 429); a stop
    request ends the wait, nothing is sent, and the run is `interrupted`."""
    from tests.test_live_sp_api_sync import FAKE_CREDS, FakeAmazon, orders_page
    from app.container import build_container
    from app.integrations.sp_api.reader import SpApiReader
    s = make_settings(tmp_path, app_mode="live", job_retry_base_seconds=0, **FAKE_CREDS)
    c = build_container(s, sleep=lambda _s: None)
    amazon, ft = FakeAmazon(), FakeTime()
    amazon.pages["orders"] = {None: orders_page([])}
    slices = []

    def sleep(sec):
        slices.append(sec)
        ft.now += sec
        if len(slices) == 3:
            c.runner.stop_event.set()                    # e.g. Ctrl+C in the scheduler

    lim = SharedRateLimiter(c.session_factory, clock=ft.clock, sleep=sleep)
    lim._update(ORD, lambda row, now, tokens: ({"tokens": 0.5}, None))  # other process used it
    http = build_sp_api_http_client(s, limiter=lim, transport=httpx.MockTransport(amazon.handle),
                                    lwa_transport=httpx.MockTransport(amazon.handle),
                                    clock=ft.clock, sleep=sleep, rng=lambda: 1.0)
    c.clients._reader = SpApiReader(http, s)
    r = c.runner.run("sync_orders")
    assert r.status == "interrupted" and len(slices) == 3
    assert amazon.calls("orders") == []                  # the request was never sent
    c.engine.dispose()


# --- schema -------------------------------------------------------------------------------------


def test_existing_database_gets_the_rate_limit_table_with_backup(tmp_path):
    from app import db as db_module
    from app.backup import inspect
    from app.container import build_container
    s = make_settings(tmp_path)
    c = build_container(s)
    with c.engine.begin() as conn:                       # make it a schema-v2 database
        conn.execute(text("drop table api_rate_limits"))
        conn.execute(text("update app_meta set value = '2' where key = 'schema_version'"))
    c.engine.dispose()
    c2 = build_container(s)
    with c2.engine.connect() as conn:
        tables = {r[0] for r in conn.execute(text("select name from sqlite_master"))}
        version = conn.execute(text(
            "select value from app_meta where key = 'schema_version'")).scalar()
    assert "api_rate_limits" in tables and version == str(db_module.LATEST_SCHEMA_VERSION) == "3"
    (backup,) = s.resolved_backup_dir.glob("*pre-migration-v2-to-v3*.db")
    assert inspect(backup)["schema_version"] == "2"
    assert ApiRateLimit.__tablename__ == "api_rate_limits"
    c2.engine.dispose()


# --- a real second process ----------------------------------------------------------------------

CHILD = textwrap.dedent("""
    import sys
    sys.path.insert(0, sys.argv[1])
    from app.db import make_engine, make_session_factory
    from app.integrations.sp_api.http import OPERATIONS, SharedRateLimiter
    lim = SharedRateLimiter(make_session_factory(make_engine(sys.argv[2])),
                            clock=lambda: 1000.0, sleep=lambda s: None)
    print([lim.acquire(OPERATIONS["searchListingsItems"], 60) for _ in range(3)], flush=True)
""")


def test_real_child_process_spends_the_same_allowance(tmp_path, db_url, engines):
    ft = FakeTime()                                      # same fake wall clock (1000.0)
    script = tmp_path / "child.py"
    script.write_text(CHILD)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SP_API", "ADS_API"))}
    r = subprocess.run([sys.executable, str(script), str(BACKEND), db_url], cwd=BACKEND,
                       env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "[0.0, 0.0, 0.0]"
    parent = process(db_url, engines, ft)
    assert [parent.acquire(LIST, 60) for _ in range(2)] == [0.0, 0.0]   # 5 - 3 left
    assert parent.acquire(LIST, 60) == pytest.approx(0.2)                # then it waits
