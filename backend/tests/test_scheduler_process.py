"""Milestone 7 step 1: scheduler singleton ownership, cooperative shutdown, interrupted runs.

In-process tests use a fake clock and explicit renewals. The `real process` tests at the end run
the real ownership / loop / signal-handler code in child Python processes against a temporary
database (mock mode, short lock TTL) and wait for observable database state with deadlines.
"""

import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.integrations.base import TransientIntegrationError
from app.jobs.runner import JobDefinition, JobRunner
from app.jobs.scheduler import (
    SCHEDULER_LOCK,
    SchedulerOwnership,
    install_stop_handlers,
    is_due,
    run_due,
    run_forever,
)
from app.models import Alert, AppMeta, JobLock, JobRun
from app.services.freshness import ATTEMPT_STATUSES
from tests.conftest import make_settings

BACKEND = Path(__file__).resolve().parents[1]


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, seconds: float):
        self.now += timedelta(seconds=seconds)


def make_runner(container, funcs: dict, clock=None, sleep=lambda _s: None) -> JobRunner:
    registry = {n: JobDefinition(n, n, f, interval_minutes=10) for n, f in funcs.items()}
    kw = {"clock": clock} if clock else {}
    return JobRunner(container.session_factory, container.settings, container.clients,
                     container.notifier, registry, sleep=sleep, heartbeat_seconds=0, **kw)


def owner_of(c, clock=None, **kw) -> SchedulerOwnership:
    kw.setdefault("heartbeat_seconds", 0)
    return SchedulerOwnership(c.session_factory, c.settings, **({"clock": clock} if clock else {}),
                              **kw)


def runs(c, name=None):
    with c.session_factory() as s:
        q = select(JobRun).order_by(JobRun.id)
        if name:
            q = q.where(JobRun.job_name == name)
        return s.scalars(q).all()


def lock_rows(c):
    with c.session_factory() as s:
        return {lk.job_name: lk.owner for lk in s.scalars(select(JobLock))}


def meta(c, key):
    with c.session_factory() as s:
        row = s.get(AppMeta, key)
        return row.value if row else None


# --- scheduler ownership ---------------------------------------------------------------------


def test_only_one_scheduler_owns_and_only_the_owner_can_renew_or_release(container):
    clock = FakeClock()
    a, b = owner_of(container, clock), owner_of(container, clock)
    assert a.acquire() and not b.acquire()
    assert a.confirm() and not b.confirm()
    b.release()                                   # a non-owner's release changes nothing
    assert lock_rows(container) == {SCHEDULER_LOCK: a.owner}
    a.release()
    assert lock_rows(container) == {}


def test_scheduler_ownership_is_separate_from_job_locks(container):
    """The scheduler lock never blocks a job, and a job lock never blocks the scheduler."""
    a = owner_of(container)
    assert a.acquire()
    seen = {}

    def job(ctx):
        seen["locks"] = lock_rows(container)
        seen["second_scheduler"] = owner_of(container).acquire()
        return {}

    assert make_runner(container, {"job": job}).run("job").status == "succeeded"
    assert set(seen["locks"]) == {SCHEDULER_LOCK, "job"} and seen["second_scheduler"] is False
    a.release()


def test_crashed_scheduler_is_replaced_after_its_lock_expires(container):
    clock = FakeClock()
    dead, new = owner_of(container, clock), owner_of(container, clock)
    assert dead.acquire()                         # then the process dies: no more renewals
    clock.advance(container.settings.job_lock_ttl_seconds - 1)
    assert not new.acquire()
    clock.advance(2)
    assert new.acquire()
    assert not dead.confirm() and dead.lost       # if it was only frozen, it now knows
    new.release()


def test_second_scheduler_exits_cleanly_without_touching_run_history(container):
    first = owner_of(container)
    assert first.acquire()
    called = []
    runner = make_runner(container, {"job": lambda ctx: called.append(1) or {}})
    assert run_forever(runner, owner_of(container), tick_seconds=0) == "not_owner"
    assert called == [] and runs(container) == []
    assert lock_rows(container) == {SCHEDULER_LOCK: first.owner}
    first.release()


def test_pass_without_confirmed_ownership_does_nothing_not_even_recovery(container):
    clock = FakeClock()
    with container.session_factory() as s:        # an abandoned run that recovery would close
        s.add(JobRun(job_name="job", trigger="scheduler", status="running", attempts=1,
                     started_at=clock() - timedelta(hours=1), mode="mock", lock_owner="dead"))
        s.commit()
    stale = owner_of(container, clock)
    assert stale.acquire()
    clock.advance(container.settings.job_lock_ttl_seconds + 1)
    assert owner_of(container, clock).acquire()   # someone else took over
    runner = make_runner(container, {"job": lambda ctx: {}}, clock)
    assert run_due(runner, now=clock(), ownership=stale) == []
    assert [r.status for r in runs(container)] == ["running"]   # untouched by the non-owner


def test_ownership_lost_mid_pass_stops_starting_jobs(container):
    clock = FakeClock()
    own = owner_of(container, clock)
    order = []

    def first(ctx):
        order.append("first")
        with container.session_factory() as s:    # another scheduler takes over meanwhile
            s.get(JobLock, SCHEDULER_LOCK).owner = "other-scheduler"
            s.commit()
        return {}

    runner = make_runner(container, {"first": first, "second": lambda ctx: order.append("2")},
                         clock)
    assert run_forever(runner, own, tick_seconds=0) == "lost"
    assert order == ["first"]                     # the running job finished under its own lock
    assert lock_rows(container) == {SCHEDULER_LOCK: "other-scheduler"}  # not released by us


# --- cooperative stop --------------------------------------------------------------------------


def test_stop_during_a_job_refuses_its_commit_and_starts_nothing_else(container):
    order = []

    def first(ctx):
        order.append("first")
        ctx.session.add(AppMeta(key="marker", value="must-not-save"))
        runner.stop_event.set()                    # the signal arrives while it works
        return {}

    runner = make_runner(container, {"first": first, "second": lambda ctx: order.append("2")})
    own = owner_of(container)
    assert own.acquire()
    results = run_due(runner, ownership=own)
    assert order == ["first"] and [r.status for r in results] == ["interrupted"]
    assert results[0].error_type == "JobInterrupted"
    assert meta(container, "marker") is None
    assert lock_rows(container) == {SCHEDULER_LOCK: own.owner}   # job lock released
    own.release()


def test_stop_keeps_already_committed_pages_and_refuses_later_ones(container):
    def paged(ctx):
        ctx.session.add(AppMeta(key="marker", value="page-1"))
        ctx.session.commit()                       # saved (checkpoint semantics)
        runner.stop_event.set()
        ctx.session.get(AppMeta, "marker").value = "page-2"
        ctx.session.commit()                       # refused
        return {}

    runner = make_runner(container, {"paged": paged})
    r = runner.run("paged")
    assert r.status == "interrupted" and meta(container, "marker") == "page-1"


def test_no_retry_starts_after_a_stop_request(container):
    attempts = []

    def flaky(ctx):
        attempts.append(ctx.attempt)
        raise TransientIntegrationError("429")

    runner = make_runner(container, {"flaky": flaky},
                         sleep=lambda _s: runner.stop_event.set())   # stop during the backoff
    r = runner.run("flaky")
    assert attempts == [1] and r.status == "interrupted"


def test_interrupted_run_raises_no_alert_and_does_not_count_as_an_attempt(container):
    runner = make_runner(container, {"job": lambda ctx: runner.stop_event.set() or {}})
    r = runner.run("job")
    assert r.status == "interrupted"
    assert "interrupted" not in ATTEMPT_STATUSES   # freshness ignores it
    with container.session_factory() as s:
        assert s.scalar(select(func.count()).select_from(Alert)) == 0
        assert is_due(s, runner.registry["job"], datetime.now(UTC))   # runs again when resumed
    assert lock_rows(container) == {}


def test_second_signal_interrupts_immediately_and_still_records_the_run(container):
    def waiting(ctx):
        raise KeyboardInterrupt("second stop signal")   # what the handler raises

    runner = make_runner(container, {"waiting": waiting})
    with pytest.raises(KeyboardInterrupt):
        runner.run("waiting")
    (row,) = runs(container)
    assert row.status == "interrupted" and row.finished_at is not None
    assert lock_rows(container) == {}


def test_stop_handlers_first_signal_requests_stop_second_raises():
    stop = threading.Event()
    previous = install_stop_handlers(stop)
    try:
        handler = signal.getsignal(signal.SIGINT)
        handler(signal.SIGINT, None)
        assert stop.is_set()
        with pytest.raises(KeyboardInterrupt):
            handler(signal.SIGINT, None)
        assert signal.getsignal(signal.SIGTERM) is handler
        if hasattr(signal, "SIGBREAK"):
            assert signal.getsignal(signal.SIGBREAK) is handler
    finally:
        for name, old in previous.items():
            signal.signal(getattr(signal, name), old)


def test_loop_stops_cleanly_and_releases_ownership(container):
    runner = make_runner(container, {"job": lambda ctx: {}})
    threading.Timer(0.5, runner.stop_event.set).start()
    assert run_forever(runner, owner_of(container), tick_seconds=60) == "stopped"  # no 60 s wait
    assert lock_rows(container) == {}
    assert [r.status for r in runs(container)] == ["succeeded"]


def test_default_lock_ttl_gives_three_minute_recovery(tmp_path):
    s = make_settings(tmp_path)
    assert s.job_lock_ttl_seconds == 180
    from app.container import build_container
    c = build_container(s)
    assert c.runner.heartbeat_seconds == 60
    assert SchedulerOwnership(c.session_factory, s).heartbeat_seconds == 60
    c.engine.dispose()


# --- real processes --------------------------------------------------------------------------

DRIVER = textwrap.dedent("""
    import sys, threading, time
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    from tests.conftest import make_settings
    from app.container import build_container
    from app.jobs.runner import JobDefinition, JobRunner
    from app.jobs.scheduler import SchedulerOwnership, install_stop_handlers, run_forever
    from app.models import AppMeta

    tmp = Path(sys.argv[2])
    settings = make_settings(tmp, job_lock_ttl_seconds=5)

    def slow(ctx):  # commits a page every 0.2 s, like a paged sync
        for i in range(100000):
            ctx.session.merge(AppMeta(key="page", value=str(i)))
            ctx.session.commit()
            time.sleep(0.2)
        return {}

    c = build_container(settings)
    runner = JobRunner(c.session_factory, settings, c.clients, c.notifier,
                       {"slow": JobDefinition("slow", "slow", slow, interval_minutes=10)},
                       stop_event=threading.Event())
    install_stop_handlers(runner.stop_event)
    outcome = run_forever(runner, SchedulerOwnership(c.session_factory, settings), tick_seconds=1)
    print("OUTCOME", outcome, flush=True)
    c.engine.dispose()
    sys.exit(0 if outcome == "stopped" else 3)
""")


def _spawn(args, env=None):
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    return subprocess.Popen(args, cwd=BACKEND, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, creationflags=flags)


def _stop_signal(p):
    if os.name == "nt":
        os.kill(p.pid, signal.CTRL_BREAK_EVENT)   # delivered to the child as SIGBREAK
    else:
        p.send_signal(signal.SIGTERM)


STARTUP_TIMEOUT = 120.0  # Python + app import alone takes ~19 s on the (slow) development PC


def _wait_for(predicate, timeout=30.0, what="condition", child=None):
    """Poll until predicate() is truthy. If `child` exits meanwhile, fail at once with its output
    instead of waiting for the timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        if child is not None and child.poll() is not None:
            out, _ = child.communicate(timeout=30)
            raise AssertionError(f"child exited ({child.returncode}) before {what}:\n{out}")
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture
def driver(tmp_path):
    """A child process running the real scheduler loop with a slow paged job."""
    script = tmp_path / "driver.py"
    script.write_text(DRIVER)
    procs = []

    def start():
        p = _spawn([sys.executable, str(script), str(BACKEND), str(tmp_path)])
        procs.append(p)
        return p
    yield start
    for p in procs:
        if p.poll() is None:
            p.kill()
        p.communicate(timeout=30)


@pytest.fixture
def db(tmp_path):
    from app.container import build_container
    c = build_container(make_settings(tmp_path, job_lock_ttl_seconds=5))
    yield c
    c.engine.dispose()


def test_real_process_renews_its_locks_and_stops_gracefully_on_signal(db, driver):
    p = driver()
    first = _wait_for(lambda: (lambda r: r.expires_at if r else None)(
        _lock(db, "slow")), timeout=STARTUP_TIMEOUT, what="job lock", child=p)
    _wait_for(lambda: (_lock(db, "slow") or first).expires_at > first + timedelta(seconds=1),
              timeout=15, what="lock renewal by the child's heartbeat")
    assert _lock(db, SCHEDULER_LOCK) is not None
    pages_before = int(_wait_for(lambda: meta(db, "page"), what="first page", child=p))
    _stop_signal(p)
    out, _ = p.communicate(timeout=30)
    assert p.returncode == 0 and "OUTCOME stopped" in out, out
    (run,) = runs(db, "slow")
    assert run.status == "interrupted" and run.error_type == "JobInterrupted"
    assert int(meta(db, "page")) >= pages_before          # saved pages stay saved
    assert lock_rows(db) == {}                            # job AND scheduler locks released


def test_real_second_scheduler_cli_exits_cleanly_without_running_anything(db, driver, tmp_path):
    p = driver()
    _wait_for(lambda: runs(db, "slow"), timeout=STARTUP_TIMEOUT, what="the driver's own run",
              child=p)                                     # its row exists first
    before = [(r.id, r.job_name) for r in runs(db)]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SP_API", "ADS_API", "LIVE_"))}
    env.update(APP_MODE="mock", DATA_DIR=str(tmp_path / "data"), LOG_DIR=str(tmp_path / "logs"),
               JOB_LOCK_TTL_SECONDS="5")
    for cmd in (["run-due"], ["scheduler", "--tick", "1"]):
        r = subprocess.run([sys.executable, "-m", "app.cli", *cmd], cwd=BACKEND, env=env,
                           capture_output=True, text=True, timeout=STARTUP_TIMEOUT + 60)
        assert r.returncode == 0, r.stderr
        assert "Another scheduler is already active; nothing was run." in r.stderr
    assert [(r.id, r.job_name) for r in runs(db)] == before  # nothing run, no skipped_locked
    _stop_signal(p)
    p.communicate(timeout=30)


def test_real_cli_scheduler_waiting_between_ticks_stops_at_once(db, tmp_path):
    """The deployed loop (`app.cli scheduler`, default 60 s tick) must act on one stop signal
    while it waits for the next tick, not when the tick ends: the supervisor allows 20 s. On
    Windows a signal cannot interrupt an Event.wait, so a single long wait delayed it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SP_API", "ADS_API", "LIVE_"))}
    env.update(APP_MODE="mock", DATA_DIR=str(tmp_path / "data"), LOG_DIR=str(tmp_path / "logs"),
               JOB_LOCK_TTL_SECONDS="5")
    p = _spawn([sys.executable, "-m", "app.cli", "scheduler"], env=env)
    try:
        n_jobs = len(db.runner.registry)
        _wait_for(lambda: (lambda rs: len(rs) >= n_jobs and all(r.status != "running" for r in rs))(
            [r for r in runs(db) if r.trigger == "scheduler"]),
            timeout=STARTUP_TIMEOUT, what="the first scheduled pass", child=p)
        time.sleep(3)                                     # now idle inside the 60 s tick wait
        begun = time.monotonic()
        _stop_signal(p)
        out, _ = p.communicate(timeout=15)
    finally:
        if p.poll() is None:
            p.kill()
            p.communicate(timeout=30)
    assert p.returncode == 0, out
    assert time.monotonic() - begun < 10, out
    assert lock_rows(db) == {}                            # ownership released on the way out


def test_real_hard_kill_is_recovered_after_the_lock_ttl(db, driver):
    p = driver()
    _wait_for(lambda: meta(db, "page"), timeout=STARTUP_TIMEOUT, what="the job working",
              child=p)                                     # lock + run row exist
    p.kill()                                              # no handlers, no cleanup
    p.communicate(timeout=30)
    assert [r.status for r in runs(db, "slow")] == ["running"]
    assert not SchedulerOwnership(db.session_factory, db.settings).acquire()  # still held
    runner = JobRunner(db.session_factory, db.settings, db.clients, db.notifier,
                       {"slow": JobDefinition("slow", "slow", lambda ctx: {}, interval_minutes=10)},
                       heartbeat_seconds=0)
    _wait_for(lambda: runner.recover_abandoned(), timeout=20, what="lock expiry and recovery")
    (dead,) = runs(db, "slow")
    assert dead.status == "failed" and dead.error_type == "AbandonedRun"
    own = SchedulerOwnership(db.session_factory, db.settings, heartbeat_seconds=0)
    assert own.acquire()                                  # the dead scheduler is replaced
    # A recovered crash counts as a failed attempt: the job waits a full interval (no crash
    # loop), but an explicit run is possible at once because the stale lock is gone.
    assert run_due(runner, ownership=own) == []
    assert runner.run("slow").status == "succeeded"
    own.release()


def _lock(c, name):
    with c.session_factory() as s:
        return s.get(JobLock, name)
