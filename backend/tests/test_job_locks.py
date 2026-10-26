"""Milestone 6: job-lock renewal, lost-lock safety and abandoned-run recovery.

Time is a fake clock advanced inside the job, so "a run longer than the lock TTL" takes
milliseconds. Only test_heartbeat_thread_renews_a_slow_run uses the real heartbeat thread, and it
waits for an observable database change (bounded), not for a fixed sleep.
"""

import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from app import db as db_module
from app import locks
from app.backup import inspect
from app.container import build_container
from app.jobs.runner import JobDefinition, JobRunner
from app.jobs.scheduler import run_due
from app.models import Alert, AppMeta, JobLock, JobRun
from tests.conftest import make_settings

TTL = 180  # default job_lock_ttl_seconds (Milestone 7 step 1)


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, seconds: float):
        self.now += timedelta(seconds=seconds)


def make_runner(container, funcs: dict, clock, heartbeat_seconds: float = 0) -> JobRunner:
    registry = {n: JobDefinition(n, n, f, interval_minutes=10) for n, f in funcs.items()}
    return JobRunner(container.session_factory, container.settings, container.clients,
                     container.notifier, registry, sleep=lambda _s: None, clock=clock,
                     heartbeat_seconds=heartbeat_seconds)


def lock_row(c, name="job"):
    with c.session_factory() as s:
        return s.get(JobLock, name)


def run_row(c, run_id):
    with c.session_factory() as s:
        return s.get(JobRun, run_id)


def marker(c):
    with c.session_factory() as s:
        row = s.get(AppMeta, "marker")
        return row.value if row else None


def failure_alert(c, name="job", status="open"):
    """The job-failure alert; a later successful run resolves it, so pass status=None to find
    one that was raised and has since been resolved."""
    q = select(Alert).where(Alert.dedupe_key == f"automation:job_failed:{name}")
    if status:
        q = q.where(Alert.status == status)
    with c.session_factory() as s:
        return s.scalar(q)


# --- renewal ---------------------------------------------------------------------------------


def test_slow_run_renewing_its_lock_keeps_it_and_blocks_a_second_invocation(container):
    clock = FakeClock()
    seen = {}

    def slow(ctx):
        clock.advance(TTL + 60)                   # past the ORIGINAL expiry
        assert ctx.lock.renew()                   # what the heartbeat does every TTL/3
        seen["second"] = runner.run("job").status  # concurrent invocation while still working
        ctx.session.add(AppMeta(key="marker", value="saved"))
        return {}

    runner = make_runner(container, {"job": slow}, clock)
    r = runner.run("job")
    assert seen["second"] == "skipped_locked"
    assert r.status == "succeeded" and marker(container) == "saved"
    assert run_row(container, r.id).lock_owner is not None
    assert lock_row(container) is None            # released at the end


def test_heartbeat_thread_renews_a_slow_run(container):
    clock = FakeClock()
    seen = {}

    def slow(ctx):
        clock.advance(TTL * 2)                    # the lock would have expired long ago
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:        # wait for the background beat to land
            row = lock_row(container)
            if row.expires_at > clock():
                break
            time.sleep(0.02)
        seen["expires_at"] = lock_row(container).expires_at
        seen["second"] = runner.run("job").status
        return {}

    runner = make_runner(container, {"job": slow}, clock, heartbeat_seconds=0.01)
    assert runner.run("job").status == "succeeded"
    assert seen["expires_at"] > clock() - timedelta(seconds=1)
    assert seen["second"] == "skipped_locked"


def test_renewal_database_error_is_retried_not_treated_as_lost(container, monkeypatch):
    clock = FakeClock()
    real_renew, calls = locks.renew, []

    def flaky(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("update", {}, Exception("database is locked"))
        return real_renew(*a, **kw)

    monkeypatch.setattr(locks, "renew", flaky)
    seen = {}

    def job(ctx):
        seen["first"], seen["lost_after_first"] = ctx.lock.renew(), ctx.lock.lost
        seen["second"] = ctx.lock.renew()
        return {}

    assert make_runner(container, {"job": job}, clock).run("job").status == "succeeded"
    assert seen == {"first": False, "lost_after_first": False, "second": True}


def test_lock_taken_over_means_nothing_is_saved(container):
    clock = FakeClock()

    def job(ctx):
        ctx.session.add(AppMeta(key="marker", value="must-not-save"))
        with container.session_factory() as s:   # another process now owns the lock
            s.get(JobLock, "job").owner = "intruder"
            s.commit()
        assert ctx.lock.renew() is False and ctx.lock.lost
        return {}

    r = make_runner(container, {"job": job}, clock).run("job")
    assert r.status == "failed" and r.error_type == "LockLostError"
    assert marker(container) is None
    assert failure_alert(container) is not None


def test_commit_guard_blocks_intermediate_commits_after_expiry(container):
    """A sync that commits page by page (orders) cannot save a page once its lock expired."""
    clock = FakeClock()

    def job(ctx):
        ctx.session.add(AppMeta(key="marker", value="page-1"))
        ctx.session.commit()                      # lock valid: saved
        clock.advance(TTL + 1)                    # no renewal happened
        ctx.session.get(AppMeta, "marker").value = "page-2"
        ctx.session.commit()                      # refused
        return {}

    r = make_runner(container, {"job": job}, clock).run("job")
    assert r.status == "failed" and r.error_type == "LockLostError"
    assert marker(container) == "page-1"


def test_renewal_failure_then_takeover_by_second_invocation(container, monkeypatch):
    """The heartbeat cannot reach the DB long enough for the lock to expire. A second
    invocation recovers the stale run, takes the lock and runs; the first run then saves
    nothing and is not reported as successful."""
    clock = FakeClock()
    calls = []

    def job(ctx):
        calls.append(ctx.run_id)
        if len(calls) > 1:
            return {"run": "second"}
        monkeypatch.setattr(locks, "renew", lambda *a, **kw: (_ for _ in ()).throw(
            OperationalError("update", {}, Exception("disk I/O error"))))
        clock.advance(TTL + 1)
        assert ctx.lock.renew() is False          # error: retried later, not "lost" yet
        monkeypatch.undo()
        second = runner.run("job")
        ctx.session.add(AppMeta(key="marker", value="first-run-late-write"))
        seen["second"] = second
        return {"run": "first"}

    seen = {}
    runner = make_runner(container, {"job": job}, clock)
    first = runner.run("job")
    assert seen["second"].status == "succeeded"
    assert first.status == "failed" and first.error_type == "AbandonedRun"
    row = run_row(container, first.id)
    assert row.status == "failed" and row.error_type == "AbandonedRun"
    assert "expired" in row.error_message
    assert marker(container) is None              # the late write was refused
    alert = failure_alert(container, status=None)  # raised, then resolved by the second run
    assert alert is not None and f"Run #{first.id}" in alert.message


# --- abandoned-run recovery ------------------------------------------------------------------


def _killed_run(c, clock, *, owner="dead-process", lock_expires_in=-60, with_lock=True):
    with c.session_factory() as s:
        run = JobRun(job_name="job", trigger="scheduler", status="running", attempts=1,
                     started_at=clock() - timedelta(hours=1), mode="mock", lock_owner=owner)
        s.add(run)
        if with_lock:
            s.add(JobLock(job_name="job", owner=owner, acquired_at=clock() - timedelta(hours=1),
                          expires_at=clock() + timedelta(seconds=lock_expires_in)))
        s.commit()
        return run.id


def test_hard_killed_run_is_marked_failed_and_the_job_runs_again(container):
    clock = FakeClock()
    dead = _killed_run(container, clock)
    r = make_runner(container, {"job": lambda ctx: {}}, clock).run("job")
    assert r.status == "succeeded"
    row = run_row(container, dead)
    assert row.status == "failed" and row.error_type == "AbandonedRun"
    assert row.finished_at == clock() and row.duration_ms == 3_600_000
    alert = failure_alert(container, status=None)  # raised, then resolved by the new success
    assert alert is not None and f"Run #{dead}" in alert.message
    assert alert.status == "resolved"


def test_scheduler_pass_recovers_abandoned_runs(container):
    clock = FakeClock()
    dead = _killed_run(container, clock)
    runner = make_runner(container, {"job": lambda ctx: {}}, clock)
    results = run_due(runner, now=clock())
    assert run_row(container, dead).status == "failed"
    assert [r.status for r in results] == ["succeeded"]


def test_run_without_any_lock_is_abandoned(container):
    clock = FakeClock()
    dead = _killed_run(container, clock, with_lock=False)
    assert make_runner(container, {"job": lambda ctx: {}}, clock).recover_abandoned() == [dead]


def test_legacy_running_row_without_owner_is_abandoned(container):
    clock = FakeClock()
    dead = _killed_run(container, clock, owner=None, with_lock=False)
    assert make_runner(container, {"job": lambda ctx: {}}, clock).recover_abandoned() == [dead]


def test_slow_but_healthy_run_is_never_marked_crashed(container):
    clock = FakeClock()
    alive = _killed_run(container, clock, owner="alive", lock_expires_in=+600)
    runner = make_runner(container, {"job": lambda ctx: {}}, clock)
    assert runner.recover_abandoned() == []
    assert runner.run("job").status == "skipped_locked"
    assert run_row(container, alive).status == "running"
    assert failure_alert(container) is None


def test_recovery_is_idempotent_and_leaves_finished_runs_alone(container):
    clock = FakeClock()
    dead = _killed_run(container, clock)
    runner = make_runner(container, {"job": lambda ctx: {}}, clock)
    done = runner.run("job").id                   # recovers `dead`, then succeeds
    assert runner.recover_abandoned() == []
    assert run_row(container, dead).status == "failed"
    assert run_row(container, done).status == "succeeded"


def test_stale_lock_without_a_run_row_is_reclaimed(container):
    """Crash between taking the lock and recording the run."""
    clock = FakeClock()
    with container.session_factory() as s:
        s.add(JobLock(job_name="job", owner="crashed", acquired_at=clock(),
                      expires_at=clock() - timedelta(seconds=1)))
        s.commit()
    assert make_runner(container, {"job": lambda ctx: {}}, clock).run("job").status == "succeeded"


def test_only_the_owner_can_renew_or_release(container):
    clock = FakeClock()
    sf = container.session_factory
    assert locks.acquire(sf, "job", "me", clock(), 60)
    assert not locks.acquire(sf, "job", "other", clock(), 60)
    assert not locks.renew(sf, "job", "other", clock(), 60)
    locks.release(sf, "job", "other")
    assert lock_row(container).owner == "me"
    assert locks.renew(sf, "job", "me", clock() + timedelta(seconds=50), 60)
    assert lock_row(container).expires_at == clock() + timedelta(seconds=110)
    locks.release(sf, "job", "me")
    assert lock_row(container) is None


# --- schema migration ------------------------------------------------------------------------


def test_existing_database_gets_lock_owner_column_with_backup(tmp_path):
    s = make_settings(tmp_path)
    c = build_container(s)
    with c.engine.begin() as conn:                 # make it look like a release-0.1 database
        conn.execute(text("alter table job_runs drop column lock_owner"))
        conn.execute(text("update app_meta set value = '1' where key = 'schema_version'"))
    c.engine.dispose()
    c2 = build_container(s)
    with c2.engine.connect() as conn:
        cols = {r[1] for r in conn.execute(text("pragma table_info(job_runs)"))}
        version = conn.execute(text(
            "select value from app_meta where key = 'schema_version'")).scalar()
    latest = db_module.LATEST_SCHEMA_VERSION
    assert "lock_owner" in cols and version == str(latest) and latest >= 2
    backups = list(s.resolved_backup_dir.glob(f"*pre-migration-v1-to-v{latest}*.db"))
    assert len(backups) == 1 and inspect(backups[0])["schema_version"] == "1"
    assert c2.runner.run("sync_catalog").status == "succeeded"
    c2.engine.dispose()


@pytest.mark.parametrize("ttl", [30, 900])
def test_heartbeat_interval_is_a_third_of_the_ttl(tmp_path, ttl):
    c = build_container(make_settings(tmp_path, job_lock_ttl_seconds=ttl))
    assert c.runner.heartbeat_seconds == ttl / 3
    c.engine.dispose()
