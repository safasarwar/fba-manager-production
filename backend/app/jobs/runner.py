"""Job runner: duplicate-run protection, idempotency, retries, persistent history, failure alerts.

Guarantees for every call to JobRunner.run():
  * At most one run of a given job executes at a time (DB lock row, expiring after TTL so a
    crashed process cannot block forever). A concurrent call is recorded as `skipped_locked`.
  * With an idempotency key, a job that already succeeded for that key is recorded as
    `skipped_duplicate` and not executed again.
  * Each attempt runs in its own transaction; a failed attempt is rolled back completely.
  * Only TransientIntegrationError is retried (exponential backoff), and only when the error
    allows it (`job_retry`). Errors whose client already retried and waited within its budget
    (SP-API rate limits, 5xx, LWA outages) fail fast here so retries never multiply.
  * SyncPaused = progress saved, more to fetch: recorded as `partial`, resumed next run.
  * Everything else fails fast.
  * Jobs may raise SuspectDataError when upstream data contradicts what is known (e.g. an empty
    catalog); that run is rolled back, recorded as `suspect` (never `succeeded`) and alerted.
  * The final status is always persisted; a failure raises an alert and a notification.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import utcnow
from app.integrations.base import TransientIntegrationError
from app.integrations.factory import ClientFactory
from app.jobs.progress import SyncPaused
from app.jobs.sanity import SuspectDataError
from app.models import JobLock, JobRun
from app.notifications import Notifier
from app.services.alerts import resolve_cleared, upsert_alert

log = logging.getLogger("fba.jobs")


@dataclass
class JobContext:
    session: Session
    session_factory: sessionmaker
    settings: Settings
    clients: ClientFactory
    run_id: int
    attempt: int
    log: logging.Logger


@dataclass(frozen=True)
class JobDefinition:
    name: str
    description: str
    func: Callable[[JobContext], dict]
    interval_minutes: int | None = None
    mutates_account: bool = False


@dataclass
class JobRunResult:
    id: int
    job_name: str
    status: str
    attempts: int
    error_type: str | None = None
    error_message: str | None = None
    result: dict | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("succeeded", "skipped_duplicate")


class UnknownJobError(KeyError):
    pass


class JobRunner:
    def __init__(
        self,
        session_factory: sessionmaker,
        settings: Settings,
        clients: ClientFactory,
        notifier: Notifier,
        registry: dict[str, JobDefinition],
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.sf = session_factory
        self.settings = settings
        self.clients = clients
        self.notifier = notifier
        self.registry = registry
        self._sleep = sleep

    # --- public ----------------------------------------------------------------------------

    def run(self, name: str, *, trigger: str = "manual",
            idempotency_key: str | None = None) -> JobRunResult:
        job = self.registry.get(name)
        if job is None:
            raise UnknownJobError(name)
        owner = uuid.uuid4().hex
        if not self._acquire_lock(name, owner):
            return self._record_skip(name, trigger, idempotency_key, "skipped_locked",
                                     "Another run of this job is in progress")
        try:
            if idempotency_key and self._already_succeeded(name, idempotency_key):
                return self._record_skip(
                    name, trigger, idempotency_key, "skipped_duplicate",
                    f"Already succeeded for idempotency key '{idempotency_key}'")
            return self._execute(job, trigger, idempotency_key)
        finally:
            self._release_lock(name, owner)

    # --- locking ---------------------------------------------------------------------------

    def _acquire_lock(self, name: str, owner: str) -> bool:
        now = utcnow()
        with self.sf() as s:
            s.execute(delete(JobLock).where(JobLock.job_name == name, JobLock.expires_at < now))
            s.add(JobLock(job_name=name, owner=owner, acquired_at=now,
                          expires_at=now + timedelta(seconds=self.settings.job_lock_ttl_seconds)))
            try:
                s.commit()
                return True
            except IntegrityError:
                s.rollback()
                return False

    def _release_lock(self, name: str, owner: str) -> None:
        with self.sf() as s:
            s.execute(delete(JobLock).where(JobLock.job_name == name, JobLock.owner == owner))
            s.commit()

    def _already_succeeded(self, name: str, key: str) -> bool:
        with self.sf() as s:
            return s.scalar(select(JobRun.id).where(
                JobRun.job_name == name, JobRun.idempotency_key == key,
                JobRun.status == "succeeded").limit(1)) is not None

    # --- execution -------------------------------------------------------------------------

    def _record_skip(self, name, trigger, key, status, message) -> JobRunResult:
        now = utcnow()
        with self.sf() as s:
            run = JobRun(job_name=name, trigger=trigger, idempotency_key=key, status=status,
                         attempts=0, started_at=now, finished_at=now, duration_ms=0,
                         error_message=message, mode=self.settings.data_source)
            s.add(run)
            s.commit()
            log.info("job=%s %s: %s", name, status, message)
            return JobRunResult(run.id, name, status, 0, error_message=message)

    def _execute(self, job: JobDefinition, trigger: str, key: str | None) -> JobRunResult:
        with self.sf() as s:
            run = JobRun(job_name=job.name, trigger=trigger, idempotency_key=key,
                         status="running", attempts=0, started_at=utcnow(),
                         mode=self.settings.data_source)
            s.add(run)
            s.commit()
            run_id = run.id

        t0 = time.monotonic()
        status, result, error, attempt = "failed", None, None, 0
        try:
            for attempt in range(1, self.settings.job_max_attempts + 1):
                with self.sf() as s:
                    ctx = JobContext(s, self.sf, self.settings, self.clients, run_id, attempt,
                                     log.getChild(job.name))
                    try:
                        result = job.func(ctx)
                        s.commit()
                        status, error = "succeeded", None
                        break
                    except SyncPaused as e:  # earlier pages were committed with their checkpoint
                        s.rollback()
                        status, result, error = "partial", e.result, None
                        log.info("job=%s paused with progress saved: %s", job.name, e)
                        break
                    except SuspectDataError as e:  # suspicious upstream data: never a success
                        s.rollback()
                        status, error = "suspect", e
                        break
                    except TransientIntegrationError as e:
                        s.rollback()
                        error = e
                        if not getattr(e, "job_retry", True):
                            log.warning("job=%s transient failure after client-level retries; "
                                        "not retrying in this run: %s", job.name, e)
                            break
                        if attempt < self.settings.job_max_attempts:
                            delay = self.settings.job_retry_base_seconds * 2 ** (attempt - 1)
                            log.warning("job=%s attempt %d transient failure (%s); retry in %.1fs",
                                        job.name, attempt, e, delay)
                            self._sleep(delay)
                    except Exception as e:  # noqa: BLE001 - recorded and reported below
                        s.rollback()
                        error = e
                        break
        except BaseException as e:  # interrupted (Ctrl+C / shutdown): still persist the outcome
            error = e
            raise
        finally:
            self._finish(run_id, status, attempt, error, result, int((time.monotonic() - t0) * 1000))

        if status == "failed":
            self._on_failure(job, run_id, attempt, error)
        elif status == "suspect":
            self._on_suspect(job, run_id, error)
        else:
            self._on_success(job)
        log.info("job=%s run=%d %s after %d attempt(s)", job.name, run_id, status, attempt)
        return JobRunResult(run_id, job.name, status, attempt,
                            type(error).__name__ if error else None,
                            str(error) if error else None, result)

    def _finish(self, run_id, status, attempts, error, result, duration_ms) -> None:
        with self.sf() as s:
            run = s.get(JobRun, run_id)
            run.status, run.attempts, run.finished_at, run.duration_ms = (
                status, attempts, utcnow(), duration_ms)
            run.result = result
            if error is not None:
                run.error_type, run.error_message = type(error).__name__, str(error)[:4000]
            s.commit()

    def _on_failure(self, job: JobDefinition, run_id: int, attempts: int, error) -> None:
        severity = "critical" if job.mutates_account else "warning"
        title = f"Job '{job.name}' failed"
        message = f"Run #{run_id} failed after {attempts} attempt(s): {type(error).__name__}: {error}"
        log.error("job=%s run=%d FAILED: %s", job.name, run_id, message)
        with self.sf() as s:
            upsert_alert(s, dedupe_key=f"automation:job_failed:{job.name}", category="automation",
                         severity=severity, title=title, message=message,
                         entity_type="job", entity_id=job.name,
                         data_source=self.settings.data_source)
            s.commit()
        self.notifier.send(severity=severity, title=title, message=message,
                           data={"job": job.name, "run_id": run_id})

    def _on_suspect(self, job: JobDefinition, run_id: int, error) -> None:
        title = f"Job '{job.name}' returned suspicious data"
        message = f"Run #{run_id} stopped without saving anything: {error}"
        log.error("job=%s run=%d SUSPECT: %s", job.name, run_id, error)
        with self.sf() as s:
            upsert_alert(s, dedupe_key=f"automation:job_suspect:{job.name}", category="automation",
                         severity="critical", title=title, message=message,
                         entity_type="job", entity_id=job.name,
                         data_source=self.settings.data_source)
            s.commit()
        self.notifier.send(severity="critical", title=title, message=message,
                           data={"job": job.name, "run_id": run_id})

    def _on_success(self, job: JobDefinition) -> None:
        with self.sf() as s:
            for kind in ("job_failed", "job_suspect"):
                key = f"automation:{kind}:{job.name}"
                resolve_cleared(s, key_prefix=key, active_keys=set())
            s.commit()
