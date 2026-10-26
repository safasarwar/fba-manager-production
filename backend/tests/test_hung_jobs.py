"""Milestone 7 step 2: hung-job detection (watchdog), cancellation and what survives it.

Deterministic: a fake clock is advanced inside the job; the heartbeat is driven explicitly
(ctx.lock.watchdog(notify=True) + ctx.lock.renew() is exactly what one beat does). Only
test_heartbeat_closes_a_run_whose_thread_never_returns uses the real heartbeat thread, waiting on
observable database state with deadlines.
"""

import logging
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.integrations.base import TransientIntegrationError
from app.integrations.sp_api import http as sp_http
from app.jobs import live_sp_api
from app.jobs.definitions import JOBS
from app.jobs.runner import (
    DEFAULT_MAX_RUNTIME_SECONDS,
    SP_API_BACKOFF_CAP_SECONDS,
    JobDefinition,
    JobRunner,
    LockHeartbeat,
    stall_budget_seconds,
)
from app.models import Alert, AppMeta, InventorySnapshot, JobLock, JobRun, Order, SyncState
from tests.conftest import make_settings
from tests.test_live_sp_api_sync import live, ok, order, orders_page  # noqa: F401 (fixture)


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, seconds: float):
        self.now += timedelta(seconds=seconds)


def make_runner(c, jobs: dict, clock, heartbeat_seconds=0.0, sleep=lambda _s: None) -> JobRunner:
    return JobRunner(c.session_factory, c.settings, c.clients, c.notifier, jobs, sleep=sleep,
                     clock=clock, heartbeat_seconds=heartbeat_seconds)


def job(name, func, **limits) -> dict:
    return {name: JobDefinition(name, name, func, interval_minutes=10, **limits)}


def beat(ctx) -> None:
    """One heartbeat tick, as the heartbeat thread does it."""
    if ctx.lock.watchdog(notify=True) is None:
        ctx.lock.renew()


def run_row(c, run_id):
    with c.session_factory() as s:
        return s.get(JobRun, run_id)


def meta(c, key="marker"):
    with c.session_factory() as s:
        row = s.get(AppMeta, key)
        return row.value if row else None


def alert(c, name):
    with c.session_factory() as s:
        return s.scalar(select(Alert).where(Alert.dedupe_key == f"automation:job_failed:{name}"))


# --- stalled vs healthy ----------------------------------------------------------------------


def test_stalled_job_is_cancelled_and_cannot_commit(container):
    clock = FakeClock()

    def stalls(ctx):
        ctx.session.add(AppMeta(key="marker", value="must-not-save"))
        clock.advance(301)                   # no checkpoint, no commit: no progress
        return {}

    r = make_runner(container, job("j", stalls, stall_seconds=300), clock).run("j")
    assert r.status == "failed" and r.error_type == "JobTimedOut"
    assert "made no progress for 300 s" in r.error_message
    assert meta(container) is None
    a = alert(container, "j")
    assert a is not None and a.status == "open"


def test_healthy_slow_job_reporting_progress_is_never_cancelled(container):
    """Runs 50 x 90 s = 75 min - far past the stall limit (100 s) and the lock TTL - but
    reports progress before each step, so it is neither cancelled nor loses its lock."""
    clock = FakeClock()

    def slow_but_alive(ctx):
        for i in range(50):
            clock.advance(90)
            beat(ctx)                        # heartbeat: watchdog quiet, lock renewed
            ctx.checkpoint()                 # e.g. before each page request
        ctx.session.add(AppMeta(key="marker", value="saved"))
        return {}

    r = make_runner(container, job("j", slow_but_alive, stall_seconds=100,
                                   max_runtime_seconds=10_000), clock).run("j")
    assert r.status == "succeeded" and meta(container) == "saved"


def test_commits_count_as_progress(container):
    clock = FakeClock()

    def pages(ctx):
        for i in range(20):
            clock.advance(90)
            beat(ctx)
            ctx.session.merge(AppMeta(key="marker", value=str(i)))
            ctx.session.commit()             # each page commit is progress
        return {}

    r = make_runner(container, job("j", pages, stall_seconds=100,
                                   max_runtime_seconds=10_000), clock).run("j")
    assert r.status == "succeeded" and meta(container) == "19"


def test_waiting_inside_one_long_external_call_up_to_the_budget_is_not_a_stall(container):
    """A single page request may legitimately take up to stall_budget_seconds (rate-limit
    waits + retries); the default stall limit tolerates that."""
    clock = FakeClock()
    budget = stall_budget_seconds(container.settings)

    def long_call(ctx):
        ctx.checkpoint()
        for _ in range(budget // 60 - 1):     # waiting in the client, beat by beat
            clock.advance(60)
            beat(ctx)
        ctx.checkpoint()                     # the call returned: page done
        return {}

    r = make_runner(container, job("j", long_call), clock).run("j")
    assert r.status == "succeeded"


# --- maximum runtime -----------------------------------------------------------------------


def test_maximum_runtime_stops_even_a_progressing_job_and_keeps_saved_pages(container):
    clock = FakeClock()

    def endless(ctx):
        for i in range(10_000):
            ctx.checkpoint()                 # raises once 600 s have passed
            ctx.session.merge(AppMeta(key="marker", value=str(i)))
            ctx.session.commit()
            clock.advance(60)
            beat(ctx)
        return {}

    r = make_runner(container, job("j", endless, max_runtime_seconds=600,
                                   stall_seconds=300), clock).run("j")
    assert r.status == "failed" and r.error_type == "JobTimedOut"
    assert "maximum runtime of 600 s" in r.error_message
    assert meta(container) == "9"            # pages committed before the limit are kept


def test_no_retry_is_started_after_a_timeout(container):
    clock = FakeClock()
    attempts = []

    def flaky(ctx):
        attempts.append(ctx.attempt)
        raise TransientIntegrationError("503")

    runner = make_runner(container, job("j", flaky, stall_seconds=300), clock,
                         sleep=lambda _s: clock.advance(301))   # the backoff outlasts the limit
    r = runner.run("j")
    assert attempts == [1] and r.status == "failed" and r.error_type == "JobTimedOut"


# --- cancellation from the heartbeat while the job thread is stuck ---------------------------


def test_heartbeat_closes_a_run_whose_thread_never_returns(container):
    clock = FakeClock()
    entered, release = threading.Event(), threading.Event()

    def stuck(ctx):
        if ctx.run_id > 1:
            return {"run": "next"}
        ctx.session.add(AppMeta(key="marker", value="late-write"))
        entered.set()
        release.wait(30)                     # e.g. blocked in a call that ignores everything
        return {}

    runner = make_runner(container, job("j", stuck, stall_seconds=120), clock,
                         heartbeat_seconds=0.01)
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", runner.run("j")))
    t.start()
    assert entered.wait(10)
    with container.session_factory() as s:
        first_expiry = s.get(JobLock, "j").expires_at
    clock.advance(121)                       # the heartbeat thread notices on its next beat
    deadline = time.monotonic() + 10         # run row first, then the alert (two transactions)
    while time.monotonic() < deadline and (run_row(container, 1).status == "running"
                                           or alert(container, "j") is None):
        time.sleep(0.02)
    row = run_row(container, 1)
    assert row.status == "failed" and row.error_type == "JobTimedOut"   # closed while stuck
    assert alert(container, "j") is not None
    time.sleep(0.2)                          # more beats happen ...
    with container.session_factory() as s:   # ... but the lock is no longer renewed
        assert s.get(JobLock, "j").expires_at == first_expiry
    clock.advance(container.settings.job_lock_ttl_seconds)   # it expires: next run can start
    assert runner.run("j").status == "succeeded"
    release.set()                            # the stuck thread finally returns ...
    t.join(10)
    assert out["r"].status == "failed" and out["r"].error_type == "JobTimedOut"
    assert meta(container) is None           # ... and its late write was refused
    with container.session_factory() as s:
        statuses = s.scalars(select(JobRun.status).order_by(JobRun.id)).all()
    assert statuses == ["failed", "succeeded"]


def test_lock_loss_is_detected_at_the_next_checkpoint(container):
    clock = FakeClock()

    def job_fn(ctx):
        with container.session_factory() as s:
            s.get(JobLock, "j").owner = "someone-else"
            s.commit()
        beat(ctx)                            # the heartbeat discovers it
        ctx.checkpoint()                     # refuses before any further external call
        raise AssertionError("must not get here")

    r = make_runner(container, job("j", job_fn), clock).run("j")
    assert r.status == "failed" and r.error_type == "LockLostError"


def test_stop_request_is_seen_at_a_checkpoint(container):
    clock = FakeClock()
    calls = []

    def job_fn(ctx):
        runner.stop_event.set()
        ctx.checkpoint()
        calls.append("external call")       # never reached
        return {}

    runner = make_runner(container, job("j", job_fn), clock)
    assert runner.run("j").status == "interrupted" and calls == []


# --- live syncs: checkpoints, order checkpoints preserved, snapshots all-or-nothing ----------


def _live_runner(c, name, func, clock, **limits):
    return make_runner(c, job(name, func, **limits), clock)


def test_cancelled_order_sync_keeps_committed_pages_and_resumes(live, monkeypatch):
    live.amazon.pages["orders"] = {None: orders_page([order("1")], "T2"),
                                   "T2": orders_page([order("2")], "T3"),
                                   "T3": orders_page([order("3")])}
    clock = FakeClock()
    reader = live.clients._reader
    real_page = reader.orders_page

    def slow_page(start, end, token):
        if token == "T2":
            clock.advance(601)               # this request outlasts the run's maximum runtime
        return real_page(start, end, token)

    monkeypatch.setattr(reader, "orders_page", slow_page)
    r = _live_runner(live, "sync_orders", live_sp_api.live_sync_orders, clock,
                     max_runtime_seconds=600).run("sync_orders")
    assert r.status == "failed" and r.error_type == "JobTimedOut"
    with live.session_factory() as s:
        st = s.get(SyncState, live_sp_api.ORDERS_KEY)
        assert st.page_token == "T2" and st.watermark is None       # page 1 + its checkpoint
        assert s.scalar(select(Order.amazon_order_id)) == "1"
        assert len(s.scalars(select(Order)).all()) == 1             # page 2 was not saved
    monkeypatch.undo()
    before = len(live.amazon.calls("orders"))
    assert live.runner.run("sync_orders").status == "succeeded"    # normal run resumes
    resumed = live.amazon.calls("orders")[before:]
    assert [p.get("paginationToken") for p in resumed] == [["T2"], ["T3"]]
    with live.session_factory() as s:
        assert len(s.scalars(select(Order)).all()) == 3


def test_cancellation_before_a_page_request_sends_nothing_and_snapshot_saves_nothing(
        live, monkeypatch):
    from tests.test_live_sp_api_sync import inv, inv_page, seed_products
    seed_products(live, "SYN-A", "SYN-B")
    live.amazon.pages["inventory"] = {None: inv_page([inv("SYN-A")], "N2"),
                                      "N2": inv_page([inv("SYN-B")])}
    clock = FakeClock()
    reader = live.clients._reader
    real_page = reader.inventory_page

    def first_page_then_late(token):
        page = real_page(token)
        clock.advance(601)                   # cancelled while page 1 was in flight
        return page

    monkeypatch.setattr(reader, "inventory_page", first_page_then_late)
    r = _live_runner(live, "sync_inventory", live_sp_api.live_sync_inventory, clock,
                     max_runtime_seconds=600).run("sync_inventory")
    assert r.status == "failed" and r.error_type == "JobTimedOut"
    assert len(live.amazon.calls("inventory")) == 1                # page 2 never requested
    with live.session_factory() as s:
        assert s.scalars(select(InventorySnapshot)).all() == []    # all-or-nothing


# --- limits are defined and justified ------------------------------------------------------


def test_every_job_has_a_stall_limit_below_its_maximum_runtime(tmp_path):
    s = make_settings(tmp_path)
    budget = stall_budget_seconds(s)
    for j in JOBS.values():
        stall = j.stall_seconds or budget
        assert 0 < stall < j.max_runtime_seconds <= DEFAULT_MAX_RUNTIME_SECONDS, j.name
    for name in ("sync_catalog", "sync_orders", "sync_inventory"):   # live SP-API syncs
        assert JOBS[name].stall_seconds is None, "must keep the derived SP-API budget"


def test_stall_budget_covers_one_request_with_all_client_waits_and_retries(tmp_path):
    s = make_settings(tmp_path)
    assert SP_API_BACKOFF_CAP_SECONDS == sp_http.BACKOFF_CAP_SECONDS
    worst = (s.sp_api_max_retries + 1) * (
        s.sp_api_max_wait_seconds + 2 * s.sp_api_timeout_seconds + sp_http.BACKOFF_CAP_SECONDS)
    assert stall_budget_seconds(s) > worst
    assert stall_budget_seconds(s) == 1110                  # 18.5 min with default settings


def test_unusually_high_client_settings_are_flagged(tmp_path, container, caplog):
    s = make_settings(tmp_path, sp_api_max_retries=8, sp_api_max_wait_seconds=600)
    with caplog.at_level(logging.WARNING, logger="fba.jobs"):
        JobRunner(container.session_factory, s, container.clients, container.notifier, JOBS)
    assert "stall limit" in caplog.text and "sync_orders" in caplog.text


def test_scheduler_ownership_heartbeat_has_no_watchdog(container):
    clock = FakeClock()
    hb = LockHeartbeat(container.session_factory, "scheduler:singleton", "me", 180, clock,
                       kind="scheduler")
    clock.advance(10 * 24 * 3600)
    assert hb.watchdog(notify=True) is None
