"""Interval scheduler. `run_due` does one pass (use from cron / Windows Task Scheduler);
`run_forever` loops in the foreground.

Each scheduled run uses an idempotency key derived from its interval bucket, so two scheduler
processes (or a cron pass overlapping the loop) cannot execute the same slot twice.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from sqlalchemy import select

from app.db import utcnow
from app.jobs.runner import JobDefinition, JobRunner, JobRunResult
from app.models import JobRun

log = logging.getLogger("fba.scheduler")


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


def run_due(runner: JobRunner, now: datetime | None = None) -> list[JobRunResult]:
    now = now or utcnow()
    runner.recover_abandoned()  # close runs left `running` by a killed process first
    with runner.sf() as s:
        due = [j for j in runner.registry.values() if is_due(s, j, now)]
    return [runner.run(j.name, trigger="scheduler", idempotency_key=bucket_key(j, now))
            for j in due]


def run_forever(runner: JobRunner, tick_seconds: int = 60) -> None:
    log.info("Scheduler started (mode=%s, tick=%ss)", runner.settings.app_mode.value, tick_seconds)
    while True:
        try:
            for r in run_due(runner):
                log.info("scheduled %s -> %s", r.job_name, r.status)
        except Exception:  # noqa: BLE001 - keep the loop alive, failure is logged
            log.exception("Scheduler pass failed")
        time.sleep(tick_seconds)
