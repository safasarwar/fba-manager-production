"""Milestone 9 step 9.1: the deployment supervisor (app/supervisor.py) - web server and scheduler
as separate supervised processes. Dummy child processes for the process logic, the real
scheduler CLI for ownership and duplicate execution. Temporary databases, mock mode only."""

import json
import os
import re
import subprocess
import sys
import textwrap
import threading
import time
import tomllib
from collections import Counter
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.jobs.scheduler import SCHEDULER_LOCK, SchedulerOwnership
from app.models import JobLock, JobRun
from app.supervisor import (
    SCHEDULER_ARGV,
    WEB_ARGV,
    Backoff,
    ProcessSpec,
    Supervisor,
    build_specs,
)
from tests.conftest import make_settings

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
STARTUP_TIMEOUT = 120.0  # Python + app import takes ~19 s on the (slow) development PC

# A stand-in child: records its life in a file and reacts to the stop signal like the real ones.
CHILD = textwrap.dedent("""
    import os, signal, sys, time
    log, mode = sys.argv[1], sys.argv[2]
    exit_after = float(sys.argv[3]) if len(sys.argv) > 3 else None
    def note(event):
        with open(log, "a") as f:
            f.write(f"{event} {os.getpid()}\\n")
    signals = []
    def handler(signum, frame):
        signals.append(signum)
        note("signal")
        if mode == "polite" or (mode == "stubborn" and len(signals) >= 2):
            note("stopping")
            sys.exit(0)
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name),
                          signal.SIG_IGN if mode == "deaf" else handler)
    note("started")
    start = time.monotonic()
    while True:
        if exit_after is not None and time.monotonic() - start >= exit_after:
            note("exiting")
            sys.exit(3)
        time.sleep(0.05)
""")


@pytest.fixture
def child(tmp_path):
    script = tmp_path / "child.py"
    script.write_text(CHILD)

    def spec(name, mode="polite", exit_after=None, **kw):
        args = [sys.executable, "-I", str(script), str(tmp_path / f"{name}.log"), mode]
        if exit_after is not None:
            args.append(str(exit_after))
        return ProcessSpec(name, args, **kw)
    return spec


def events(tmp_path, name):
    f = tmp_path / f"{name}.log"
    return f.read_text().split()[::2] if f.exists() else []


def pids(tmp_path, name, event="started"):
    f = tmp_path / f"{name}.log"
    if not f.exists():
        return []
    return [line.split()[1] for line in f.read_text().splitlines() if line.startswith(event)]


def wait_for(predicate, timeout=30.0, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def run_in_thread(sup):
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("code", sup.run()), daemon=True)
    t.start()
    return t, out


FAST = dict(grace_seconds=1.0, kill_after_seconds=1.0, poll_seconds=0.05,
            backoff=Backoff(initial=0.2, maximum=0.4, stable_after=60))


# --- which processes run --------------------------------------------------------------------


def test_the_scheduler_is_off_unless_enabled(tmp_path):
    assert make_settings(tmp_path).scheduler_enabled is False
    assert [s.name for s in build_specs(make_settings(tmp_path))] == ["web"]


def test_enabled_mock_runs_web_and_scheduler_with_separate_roles_and_logs(tmp_path):
    web, sched = build_specs(make_settings(tmp_path, scheduler_enabled=True))
    assert (web.name, web.critical, web.argv) == ("web", True, WEB_ARGV)
    assert WEB_ARGV[1:3] == ["-m", "uvicorn"] and "--workers" in WEB_ARGV
    assert WEB_ARGV[WEB_ARGV.index("--workers") + 1] == "1"     # SQLite: one worker
    assert (sched.name, sched.critical, sched.argv) == ("scheduler", False, SCHEDULER_ARGV)
    assert SCHEDULER_ARGV[1:] == ["-m", "app.cli", "scheduler"]  # the existing, tested loop
    assert sched.env == {"LOG_FILE": "fba-scheduler.log"}        # its own rotating log file
    assert sched.ready is not None                                # waits for the web server


def test_a_live_scheduler_needs_its_own_explicit_switch(tmp_path):
    live = make_settings(tmp_path, app_mode="live", scheduler_enabled=True)
    assert [s.name for s in build_specs(live)] == ["web"]
    armed = make_settings(tmp_path, app_mode="live", scheduler_enabled=True,
                          scheduler_allow_live=True)
    assert [s.name for s in build_specs(armed)] == ["web", "scheduler"]


def test_the_mock_lock_still_refuses_live_mode_before_anything_starts(tmp_path):
    with pytest.raises(ValueError, match="(?i)mock"):
        make_settings(tmp_path, app_mode="live", mock_lock=True, scheduler_enabled=True,
                      scheduler_allow_live=True)


# --- supervision ------------------------------------------------------------------------------


def test_a_scheduler_that_exits_is_restarted_with_backoff_and_the_web_server_keeps_running(
        tmp_path, child):
    sup = Supervisor([child("web", critical=True), child("scheduler", exit_after=0.1)], **FAST)
    t, out = run_in_thread(sup)
    wait_for(lambda: len(pids(tmp_path, "scheduler")) >= 4, what="scheduler restarts")
    assert len(pids(tmp_path, "web")) == 1                       # never restarted
    assert sup.child("scheduler").delay == 0.4                   # doubled, then capped
    sup.request_stop()
    t.join(15)
    assert out["code"] == 0 and not t.is_alive()


def test_a_stable_run_resets_the_backoff():
    b = Backoff(initial=5, maximum=300, stable_after=600)
    assert [b.next(None, 0), b.next(5, 1), b.next(160, 1), b.next(300, 1)] == [5, 10, 300, 300]
    assert b.next(300, 600) == 5


def test_if_the_web_server_exits_everything_stops_with_a_non_zero_code(tmp_path, child):
    sup = Supervisor([child("web", exit_after=0.5, critical=True), child("scheduler")], **FAST)
    t, out = run_in_thread(sup)
    t.join(20)
    assert out["code"] == 3                                     # the web server's own code
    assert "stopping" in events(tmp_path, "scheduler")          # stopped cooperatively
    assert len(pids(tmp_path, "scheduler")) == 1                # and not restarted


def test_stop_is_forwarded_to_both_and_nothing_restarts(tmp_path, child):
    sup = Supervisor([child("web", critical=True), child("scheduler")],
                     **{**FAST, "grace_seconds": 30.0})
    t, out = run_in_thread(sup)
    wait_for(lambda: pids(tmp_path, "web") and pids(tmp_path, "scheduler"), what="both started")
    begun = time.monotonic()
    sup.request_stop()
    t.join(15)
    assert out["code"] == 0
    assert time.monotonic() - begun < 10            # the FIRST signal stopped them, no escalation
    for name in ("web", "scheduler"):
        assert events(tmp_path, name) == ["started", "signal", "stopping"]


def test_a_slow_child_gets_a_second_signal_after_the_grace_period(tmp_path, child):
    sup = Supervisor([child("web", critical=True), child("scheduler", mode="stubborn")], **FAST)
    t, out = run_in_thread(sup)
    wait_for(lambda: pids(tmp_path, "scheduler"), what="scheduler started")
    begun = time.monotonic()
    sup.request_stop()
    t.join(15)
    assert events(tmp_path, "scheduler") == ["started", "signal", "signal", "stopping"]
    assert time.monotonic() - begun >= FAST["grace_seconds"] - 0.1


def test_a_second_stop_request_skips_the_grace_period(tmp_path, child):
    sup = Supervisor([child("web", critical=True), child("scheduler", mode="stubborn")],
                     **{**FAST, "grace_seconds": 30.0})
    t, out = run_in_thread(sup)
    wait_for(lambda: pids(tmp_path, "scheduler"), what="scheduler started")
    begun = time.monotonic()
    sup.request_stop()
    wait_for(lambda: events(tmp_path, "scheduler").count("signal") >= 1, what="first signal")
    sup.request_stop()
    t.join(15)
    assert events(tmp_path, "scheduler")[-1] == "stopping"
    assert time.monotonic() - begun < 10                        # did not wait the 30 s grace


def test_a_child_ignoring_signals_is_killed(tmp_path, child):
    sup = Supervisor([child("web", critical=True), child("scheduler", mode="deaf")], **FAST)
    t, out = run_in_thread(sup)
    wait_for(lambda: pids(tmp_path, "scheduler"), what="scheduler started")
    sup.request_stop()
    t.join(20)
    assert not t.is_alive() and out["code"] == 0
    assert sup.child("scheduler").proc.poll() is not None       # killed


def test_the_first_scheduler_start_waits_for_the_web_server_but_restarts_do_not(tmp_path, child):
    ready = threading.Event()
    sup = Supervisor([child("web", critical=True),
                      child("scheduler", exit_after=0.1, ready=ready.is_set)], **FAST)
    t, out = run_in_thread(sup)
    wait_for(lambda: pids(tmp_path, "web"), what="web started")
    time.sleep(0.5)
    assert pids(tmp_path, "scheduler") == []                    # web not ready yet
    ready.set()
    wait_for(lambda: pids(tmp_path, "scheduler"), what="scheduler start")
    ready.clear()                                               # restarts don't re-check
    wait_for(lambda: len(pids(tmp_path, "scheduler")) >= 3, what="restarts")
    sup.request_stop()
    t.join(15)


# --- the real scheduler under two supervisors ---------------------------------------------------


def _env(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SP_API", "ADS_API", "LIVE_"))}
    env.update(APP_MODE="mock", DATA_DIR=str(tmp_path / "data"), LOG_DIR=str(tmp_path / "logs"),
               JOB_LOCK_TTL_SECONDS="5", SCHEDULER_ENABLED="true")
    return env


def test_two_supervisors_on_one_database_never_run_a_scheduled_slot_twice(tmp_path, child,
                                                                           monkeypatch):
    """Two deployments (or a deployment and a stray manual one) share a database: only one
    scheduler is ever active, and every scheduled slot runs once. Killing the active scheduler
    is recovered: the supervisor restarts it and a scheduler owns the database again."""
    from app.container import build_container
    for k, v in _env(tmp_path).items():
        monkeypatch.setenv(k, v)
    db = build_container(make_settings(tmp_path, job_lock_ttl_seconds=5))
    sups = []
    for i in (1, 2):
        sched = ProcessSpec(f"scheduler{i}", list(SCHEDULER_ARGV), env={"LOG_FILE": f"s{i}.log"})
        sups.append(Supervisor([child(f"web{i}", critical=True), sched], cwd=str(BACKEND),
                               **{**FAST, "grace_seconds": 20.0, "kill_after_seconds": 5.0,
                                  "backoff": Backoff(initial=1.0, maximum=2.0)}))
    threads = [run_in_thread(s)[0] for s in sups]
    try:
        def lock():
            with db.session_factory() as s:
                return s.get(JobLock, SCHEDULER_LOCK)

        first = wait_for(lock, timeout=STARTUP_TIMEOUT, what="a scheduler owning the database")
        n_jobs = len(db.runner.registry)
        wait_for(lambda: scheduled_runs(db) >= n_jobs, timeout=STARTUP_TIMEOUT,
                 what="the first scheduled pass")
        # The other scheduler started, found the database owned and exited cleanly; its
        # supervisor keeps retrying (backoff) without ever running anything.
        wait_for(lambda: sum(s.child(n).starts for s, n in zip(sups, ("scheduler1", "scheduler2")))
                 >= 3, timeout=STARTUP_TIMEOUT, what="the second scheduler retrying")
        assert duplicate_slots(db) == {}
        # Kill the active scheduler outright: its supervisor restarts it; a scheduler owns the
        # database again once the dead one's lock has expired.
        for s, n in zip(sups, ("scheduler1", "scheduler2")):
            c = s.child(n)
            if c.proc is not None and c.proc.poll() is None:
                c.proc.kill()
        wait_for(lambda: (lambda r: r is not None and r.acquired_at > first.acquired_at)(lock()),
                 timeout=STARTUP_TIMEOUT, what="a restarted scheduler owning the database")
        assert duplicate_slots(db) == {}
    finally:
        for s in sups:
            s.request_stop()
        for t in threads:
            t.join(60)
    with db.session_factory() as s:                              # graceful stop released it
        assert s.get(JobLock, SCHEDULER_LOCK) is None
    db.engine.dispose()


def scheduled_runs(c) -> int:
    with c.session_factory() as s:
        return s.scalar(select(func.count()).select_from(JobRun)
                        .where(JobRun.trigger == "scheduler"))


def duplicate_slots(c) -> dict:
    """Idempotency keys (one per job and interval slot) that ran more than once."""
    with c.session_factory() as s:
        keys = s.scalars(select(JobRun.idempotency_key).where(
            JobRun.trigger == "scheduler", JobRun.status.not_in(("skipped_duplicate",)))).all()
    return {k: n for k, n in Counter(keys).items() if n > 1}


# --- deployment configuration -------------------------------------------------------------------


def test_the_image_runs_the_supervisor_and_stays_mock_locked():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    cmd = re.findall(r"^CMD (.+)$", dockerfile, re.M)
    assert [json.loads(c) for c in cmd] == [["python", "-m", "app.supervisor"]]
    assert "/app/backend/MOCK_LOCK" in dockerfile and "APP_MODE=mock" in dockerfile


def test_fly_runs_the_scheduler_and_waits_long_enough_for_a_graceful_stop():
    fly = tomllib.loads((ROOT / "fly.toml").read_text(encoding="utf-8"))
    assert fly["env"]["SCHEDULER_ENABLED"] == "true" and fly["env"]["MOCK_LOCK"] == "true"
    assert fly["env"]["APP_MODE"] == "mock"
    assert fly["kill_signal"] == "SIGTERM"
    sup = Supervisor([])
    assert fly["kill_timeout"] > sup.grace_seconds + sup.kill_after_seconds + 5
    assert fly["vm"][0]["memory"] == "512mb"                    # unchanged (to be measured)


def test_render_keeps_the_scheduler_off():
    render = (ROOT / "render.yaml").read_text(encoding="utf-8")
    assert re.search(r'key: SCHEDULER_ENABLED\s+#[^\n]*\n\s+value: "false"', render)


# --- health visibility --------------------------------------------------------------------------


def test_status_shows_whether_a_scheduler_is_active_without_its_owner_token(client):
    c = client.app.state.container
    body = client.get("/api/status").json()["scheduler"]
    assert body == {"enabled": False, "active": False, "acquired_at": None,
                    "lock_expires_at": None}
    own = SchedulerOwnership(c.session_factory, c.settings, heartbeat_seconds=0)
    assert own.acquire()
    r = client.get("/api/status")
    body = r.json()["scheduler"]
    assert body["active"] is True and body["lock_expires_at"]
    assert own.owner not in r.text                              # never exposed
    assert r.json()["config"]["scheduler_enabled"] is False
    own.release()
    assert client.get("/api/status").json()["scheduler"]["active"] is False
