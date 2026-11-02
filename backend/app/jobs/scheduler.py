"""Interval scheduler. `run_due` does one pass (use from cron / Windows Task Scheduler);
`run_forever` loops in the foreground.

Each scheduled run uses an idempotency key derived from its interval bucket, so two scheduler
processes (or a cron pass overlapping the loop) cannot execute the same slot twice.

Only ONE scheduler process is active at a time (SchedulerOwnership): it holds the
"scheduler:singleton" row in job_locks - separate from every job's own lock - and renews it from a
heartbeat thread. A second loop or pass finds it held and exits cleanly without touching the run
history. Ownership is re-checked before recovery and before each job is started.

Shutdown is cooperative (install_stop_handlers): the first SIGINT / SIGTERM / SIGBREAK sets the
stop event - no further job starts, and the running job's next commit is refused, so it ends as
`interrupted` (see JobRunner). A second signal raises KeyboardInterrupt to interrupt a job that is
waiting in Python code. Locks are released on the way out; a process killed outright leaves its
locks to expire after JOB_LOCK_TTL_SECONDS, then recovery takes over.
"""

from __future__ import annotations

import logging
import signal
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import locks
from app.config import Settings
from app.db import utcnow
from app.jobs.runner import JobDefinition, JobRunner, JobRunResult, LockHeartbeat
from app.models import JobRun

log = logging.getLogger("fba.scheduler")

SCHEDULER_LOCK = "scheduler:singleton"  # job names never contain ':'


def provider_unavailable_jobs(settings: Settings) -> frozenset[str]:
    """Jobs whose data the configured provider does not offer at all (with Agent Central:
    account health and PPC). They are not scheduled - running them would only fail on every
    pass. A manual run still fails explicitly, and the dashboard shows their data as "not
    available" (services/freshness.py); nothing is estimated in their place."""
    if not settings.uses_agent_central:
        return frozenset()
    from app.integrations.agent_central.reader import UNSUPPORTED_CATEGORIES
    from app.services.freshness import CATEGORIES
    return frozenset(job for category, _label, job in CATEGORIES
                     if category in UNSUPPORTED_CATEGORIES)


def is_due(session, job: JobDefinition, now: datetime) -> bool:
    if not job.interval_minutes:
        return False
    last = session.scalar(
        select(JobRun.started_at)
        .where(JobRun.job_name == job.name, JobRun.status.in_(("succeeded", "failed", "suspect", "partial")))
        .order_by(JobRun.started_at.desc()).limit(1))
    return last is None or now - last >= timedelta(minutes=job.interval_minutes)


def bucket_key(job: JobDefinition, now: datetime) -> str:
    bucket = int(now.timestamp() // (job.interval_minutes * 60))
    return f"{job.name}:{job.interval_minutes}m:{bucket}"


class SchedulerOwnership:
    """The right to be THE active scheduler. Owner-only renew/release (app/locks.py)."""

    def __init__(self, sf: sessionmaker, settings: Settings,
                 clock: Callable[[], datetime] = utcnow, heartbeat_seconds: float | None = None):
        self.sf, self.clock = sf, clock
        self.ttl = settings.job_lock_ttl_seconds
        self.owner = uuid.uuid4().hex
        self.heartbeat_seconds = self.ttl / 3 if heartbeat_seconds is None else heartbeat_seconds
        self._heartbeat = LockHeartbeat(sf, SCHEDULER_LOCK, self.owner, self.ttl, clock,
                                        kind="scheduler")
        self.acquired = False

    def acquire(self) -> bool:
        """True if this process is now the scheduler; False if another live one is."""
        self.acquired = locks.acquire(self.sf, SCHEDULER_LOCK, self.owner, self.clock(), self.ttl)
        if self.acquired and self.heartbeat_seconds > 0:
            self._heartbeat.start(self.heartbeat_seconds)
        return self.acquired

    @property
    def lost(self) -> bool:
        return self._heartbeat.lost

    def confirm(self) -> bool:
        """Renew now and report whether we still own the scheduler. A database error counts as
        "not confirmed" (skip this action) without giving ownership up."""
        return self.acquired and self._heartbeat.renew()

    def release(self) -> None:
        self._heartbeat.stop()
        if self.acquired:
            locks.release(self.sf, SCHEDULER_LOCK, self.owner)  # no-op unless we still own it
            self.acquired = False


def run_due(runner: JobRunner, now: datetime | None = None, *,
            ownership: SchedulerOwnership | None = None) -> list[JobRunResult]:
    """One pass. With `ownership`, every owner-only step first confirms it is still held.
    (Without it the caller is responsible - tests and internal use.)"""
    now = now or utcnow()
    stop = runner.stop_event
    if stop.is_set() or (ownership is not None and not ownership.confirm()):
        return []
    runner.recover_abandoned()  # close runs left `running` by a killed process first
    with runner.sf() as s:
        skip = provider_unavailable_jobs(runner.settings)
        due = [j for j in runner.registry.values()
               if j.name not in skip and is_due(s, j, now)]
    results = []
    for j in due:
        if stop.is_set():
            log.info("stop requested: not starting %s or later jobs", j.name)
            break
        if ownership is not None and not ownership.confirm():
            log.warning("scheduler ownership not confirmed; not starting %s", j.name)
            break
        results.append(runner.run(j.name, trigger="scheduler", idempotency_key=bucket_key(j, now)))
    return results


def run_forever(runner: JobRunner, ownership: SchedulerOwnership, tick_seconds: int = 60) -> str:
    """Loop until a stop is requested. Returns "stopped", "not_owner" (another scheduler is
    active; nothing was run or recorded) or "lost" (ownership was taken over)."""
    if not ownership.acquire():
        log.warning("Another scheduler is already active; this one exits without running jobs")
        return "not_owner"
    stop = runner.stop_event
    log.info("Scheduler started (mode=%s, tick=%ss)", runner.settings.app_mode.value, tick_seconds)
    try:
        while not stop.is_set():
            if ownership.lost:
                log.error("Scheduler ownership was lost (lock expired and taken over); exiting")
                return "lost"
            try:
                for r in run_due(runner, ownership=ownership):
                    log.info("scheduled %s -> %s", r.job_name, r.status)
            except Exception:  # noqa: BLE001 - keep the loop alive, failure is logged
                log.exception("Scheduler pass failed")
            _wait_for_tick(stop, tick_seconds)
        log.info("Scheduler stopped")
        return "stopped"
    finally:
        ownership.release()


WAIT_SLICE_SECONDS = 1.0


def _wait_for_tick(stop: threading.Event, tick_seconds: float) -> None:
    """Wait up to `tick_seconds`, returning at once when a stop is requested. Waits in short
    slices: on Windows a signal cannot interrupt Event.wait, so the stop handler would otherwise
    only run when a whole tick had passed (POSIX interrupts the wait either way)."""
    deadline = time.monotonic() + tick_seconds
    while not stop.is_set() and (remaining := deadline - time.monotonic()) > 0:
        stop.wait(min(remaining, WAIT_SLICE_SECONDS))


def install_stop_handlers(stop: threading.Event) -> dict:
    """First signal: request a cooperative stop. Second: KeyboardInterrupt (interrupt now).
    Returns the previous handlers (for restoring, e.g. in tests). Main thread only."""
    def handler(signum, _frame):
        if stop.is_set():
            raise KeyboardInterrupt(f"second stop signal ({signal.Signals(signum).name})")
        log.warning("Stop requested (%s): no new jobs start and the running job saves nothing "
                    "more; send it again to interrupt immediately", signal.Signals(signum).name)
        stop.set()

    names = ["SIGINT", "SIGTERM", "SIGBREAK"]  # SIGBREAK: Ctrl+Break on Windows
    return {name: signal.signal(getattr(signal, name), handler)
            for name in names if hasattr(signal, name)}
