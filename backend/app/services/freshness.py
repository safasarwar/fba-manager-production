"""Data freshness per category, derived from sync job history (job_runs).

Rules (documented in docs/DATA_FRESHNESS.md):
  * The freshness clock is the completion time (finished_at) of the latest SUCCESSFUL sync, never
    of the latest attempt.
  * A category is stale when that success is older than STALE_AFTER_FACTOR x the job's interval
    (2x = one missed scheduled run is tolerated).
  * A failed/suspect attempt newer than the last success makes the category "failed", even if
    that success is recent: a broken sync must not look healthy because an older one worked.
  * A partial attempt newer than the last success makes it "partial" (progress saved, incomplete).
  * No attempts at all -> "never_run". A success without a completion time -> "unknown".
    Freshness is never invented.
  * Skipped and still-running runs are not attempts for this purpose.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.jobs.runner import JobDefinition
from app.models import JobRun

STALE_AFTER_FACTOR = 2

# (category, label, job that refreshes it)
CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("listings", "Listings", "sync_catalog"),
    ("orders", "Orders", "sync_orders"),
    ("inventory", "FBA inventory", "sync_inventory"),
    ("pricing", "Pricing", "sync_pricing"),
    ("account_health", "Account health", "check_account_health"),
    ("ppc", "PPC", "sync_ppc"),
)
ATTEMPT_STATUSES = ("succeeded", "failed", "suspect", "partial")


@dataclass
class Freshness:
    category: str
    label: str
    job_name: str
    status: str                  # fresh / stale / failed / partial / never_run / unknown
    message: str
    interval_minutes: int | None
    stale_after_minutes: int | None
    last_success_at: datetime | None
    last_attempt_at: datetime | None
    last_attempt_status: str | None
    age_minutes: int | None      # since last success; None if unknown

    def to_dict(self) -> dict:
        return asdict(self)


def _ago(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // (24 * 60)} days ago"


def _evaluate(category: str, label: str, job: JobDefinition | None, last_success: JobRun | None,
              last_attempt: JobRun | None, now: datetime) -> Freshness:
    interval = job.interval_minutes if job else None
    stale_after = interval * STALE_AFTER_FACTOR if interval else None
    success_at = last_success.finished_at if last_success else None
    attempt_at = (last_attempt.finished_at or last_attempt.started_at) if last_attempt else None
    age = max(0, int((now - success_at).total_seconds() // 60)) if success_at else None

    def row(status: str, message: str) -> Freshness:
        return Freshness(category, label, job.name if job else "", status, message, interval,
                         stale_after, success_at, attempt_at,
                         last_attempt.status if last_attempt else None, age)

    if last_attempt is None and last_success is None:
        return row("never_run", "Never synced: freshness unknown.")
    if last_success is None:
        return row("failed", f"No successful sync yet (latest attempt: {last_attempt.status}).")
    if success_at is None:
        return row("unknown", "The last successful sync has no completion time: freshness unknown.")
    newer_attempt = (last_attempt is not None and last_attempt.id != last_success.id
                     and last_attempt.started_at > last_success.started_at)
    if newer_attempt and last_attempt.status in ("failed", "suspect"):
        return row("failed", f"Latest sync {last_attempt.status}; last successful sync "
                             f"{_ago(age)}.")
    if newer_attempt and last_attempt.status == "partial":
        return row("partial", f"Latest sync is incomplete (progress saved); last complete sync "
                              f"{_ago(age)}.")
    if stale_after is None:
        return row("unknown", f"Last successful sync {_ago(age)}; no schedule to compare with.")
    if age > stale_after:
        return row("stale", f"Last successful sync {_ago(age)}; expected every "
                            f"{interval} min (stale after {stale_after} min).")
    return row("fresh", f"Last successful sync {_ago(age)}.")


def data_freshness(session: Session, registry: dict[str, JobDefinition],
                   now: datetime | None = None) -> list[Freshness]:
    now = now or utcnow()
    out = []
    for category, label, job_name in CATEGORIES:
        last_success = session.scalar(
            select(JobRun).where(JobRun.job_name == job_name, JobRun.status == "succeeded")
            .order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(1))
        last_attempt = session.scalar(
            select(JobRun).where(JobRun.job_name == job_name,
                                 JobRun.status.in_(ATTEMPT_STATUSES))
            .order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(1))
        out.append(_evaluate(category, label, registry.get(job_name), last_success, last_attempt,
                             now))
    return out
