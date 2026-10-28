"""Account-health gate: no marketplace mutation unless the account is verifiably healthy.

The ONE implementation used by the pricing workflow and by the integration wrapper that every
update_price call goes through (app/integrations/factory.py). It reads only the local database
(account-health snapshots written by the check_account_health job, and that job's run history);
it never contacts Amazon. Applies in mock AND live mode.

A real mutation is allowed only in state "healthy": the LATEST snapshot
  * is from the current mode (data_source),
  * has a known status, valid metrics and a capture time that is not in the future,
  * has status "healthy" and no IP complaints,
  * is at most STALE_AFTER_FACTOR x the health job's interval old (12 h with the default 6 h),
  * and no failed or suspect health check started after it was captured.
Everything else blocks:
  unhealthy     status at_risk / critical, or IP complaints
  stale         older than the freshness limit
  missing       no snapshot at all
  unverifiable  anything that prevents a decision: another mode's snapshot, invalid data,
                a later failed check, no schedule to judge freshness, or ANY error while
                evaluating (fail closed)
There is no override. Policy violations and suppressed listings raise alerts but do not block.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import utcnow
from app.models import AccountHealthSnapshot, JobRun
from app.safety import MutationBlocked

HEALTH_JOB = "check_account_health"
FUTURE_TOLERANCE = timedelta(minutes=5)  # clock skew allowed for a snapshot's capture time
KNOWN_STATUSES = ("healthy", "at_risk", "critical")
RATES = ("order_defect_rate", "negative_feedback_rate", "a_to_z_claim_rate", "chargeback_rate")
COUNTS = ("policy_violations", "ip_complaints", "listing_suppressions")


@dataclass(frozen=True)
class HealthGateResult:
    state: str                    # healthy / unhealthy / stale / missing / unverifiable
    reason: str
    evaluated_at: datetime
    snapshot_id: int | None = None
    captured_at: datetime | None = None
    snapshot_status: str | None = None
    stale_after_minutes: int | None = None

    @property
    def allows_mutation(self) -> bool:
        return self.state == "healthy"

    def to_dict(self) -> dict:
        """JSON-safe, for audit rows and API responses."""
        return {"gate": "account_health", "state": self.state, "reason": self.reason,
                "allows_mutation": self.allows_mutation,
                "evaluated_at": self.evaluated_at.isoformat(),
                "snapshot_id": self.snapshot_id,
                "captured_at": self.captured_at.isoformat() if self.captured_at else None,
                "snapshot_status": self.snapshot_status,
                "stale_after_minutes": self.stale_after_minutes}


class AccountHealthBlocked(MutationBlocked):
    """A mutation refused by the account-health gate. Nothing was sent."""

    def __init__(self, scope: str, result: HealthGateResult):
        self.result = result
        super().__init__(scope, f"account health is {result.state}: {result.reason}")


def _valid_metrics(snap: AccountHealthSnapshot) -> bool:
    rating = snap.account_health_rating
    if not isinstance(rating, int) or isinstance(rating, bool) or not 0 <= rating <= 1000:
        return False
    for name in RATES:
        v = getattr(snap, name)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) \
                or not 0 <= v <= 1:
            return False
    for name in COUNTS:
        v = getattr(snap, name)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            return False
    return True


def evaluate(session: Session, settings: Settings, registry: dict | None = None,
             now: datetime | None = None) -> HealthGateResult:
    """Decide the gate state from the database. May raise; use evaluate_safely() to decide."""
    from app.services.freshness import STALE_AFTER_FACTOR  # (avoids an import cycle)

    if registry is None:
        from app.jobs.definitions import JOBS as registry
    now = now or utcnow()

    def result(state: str, reason: str, snap: AccountHealthSnapshot | None = None,
               stale_after: int | None = None) -> HealthGateResult:
        return HealthGateResult(state, reason, now, snap.id if snap else None,
                                snap.captured_at if snap else None,
                                snap.status if snap else None, stale_after)

    job = registry.get(HEALTH_JOB)
    if job is None or not job.interval_minutes:
        return result("unverifiable", f"the {HEALTH_JOB} job has no schedule, so freshness "
                                      "cannot be judged")
    stale_after = job.interval_minutes * STALE_AFTER_FACTOR
    snap = session.scalar(select(AccountHealthSnapshot).order_by(
        AccountHealthSnapshot.captured_at.desc(), AccountHealthSnapshot.id.desc()).limit(1))
    if snap is None:
        return result("missing", "no account-health check has been recorded; run "
                                 f"{HEALTH_JOB} first", stale_after=stale_after)
    if snap.data_source != settings.data_source:
        return result("unverifiable", f"the latest account-health snapshot is from "
                                      f"{snap.data_source!r} data, not {settings.data_source!r}",
                      snap, stale_after)
    if snap.captured_at is None or snap.status not in KNOWN_STATUSES or not _valid_metrics(snap):
        return result("unverifiable", "the latest account-health snapshot is incomplete or "
                                      "invalid", snap, stale_after)
    if snap.captured_at > now + FUTURE_TOLERANCE:
        return result("unverifiable", "the latest account-health snapshot is dated in the "
                                      "future", snap, stale_after)
    failed = session.scalar(select(JobRun).where(
        JobRun.job_name == HEALTH_JOB, JobRun.status.in_(("failed", "suspect")),
        JobRun.started_at > snap.captured_at).order_by(JobRun.started_at.desc()).limit(1))
    if failed is not None:
        return result("unverifiable", f"a later account-health check {failed.status} "
                                      f"(run #{failed.id}); the current state is unknown",
                      snap, stale_after)
    if snap.status != "healthy":
        return result("unhealthy", f"account health is {snap.status} (rating "
                                   f"{snap.account_health_rating}, ODR "
                                   f"{snap.order_defect_rate:.2%})", snap, stale_after)
    if snap.ip_complaints > 0:
        return result("unhealthy", f"{snap.ip_complaints} intellectual-property complaint(s) "
                                   "reported", snap, stale_after)
    if now - snap.captured_at > timedelta(minutes=stale_after):
        age = int((now - snap.captured_at).total_seconds() // 60)
        return result("stale", f"the latest account-health check is {age} min old (limit "
                               f"{stale_after} min)", snap, stale_after)
    return result("healthy", "account health is healthy and current", snap, stale_after)


def evaluate_safely(session_factory: sessionmaker | None, settings: Settings,
                    registry: dict | None = None,
                    now: datetime | None = None) -> HealthGateResult:
    """evaluate() in its own session; any error yields "unverifiable" (fail closed)."""
    now = now or utcnow()
    if session_factory is None:
        return HealthGateResult("unverifiable", "no database is available to check account "
                                                "health", now)
    try:
        with session_factory() as session:
            return evaluate(session, settings, registry, now)
    except Exception as e:  # noqa: BLE001 - every failure must block, never allow
        return HealthGateResult("unverifiable", "account health could not be checked "
                                                f"({type(e).__name__}: {e})", now)


def require_healthy(session_factory: sessionmaker | None, settings: Settings, scope: str,
                    registry: dict | None = None) -> HealthGateResult:
    """Raise AccountHealthBlocked unless the gate allows a real mutation."""
    result = evaluate_safely(session_factory, settings, registry)
    if not result.allows_mutation:
        raise AccountHealthBlocked(scope, result)
    return result
