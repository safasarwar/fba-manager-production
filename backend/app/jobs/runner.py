"""Job runner: duplicate-run protection, idempotency, retries, persistent history, failure alerts.

Guarantees for every call to JobRunner.run():
  * At most one run of a given job executes at a time (DB lock row, expiring after TTL so a
    crashed process cannot block forever). A concurrent call is recorded as `skipped_locked`.
  * While a run works, a heartbeat thread renews its lock every TTL/3, so a slow but healthy run
    keeps it. Every commit of the job's session first verifies (in the same transaction) that the
    lock is still held; a run that lost it fails with LockLostError and saves nothing more.
  * Abandoned runs (status `running` but their lock is gone, expired or held by someone else,
    i.e. the process was killed) are marked `failed` (AbandonedRun) with an alert by
    recover_abandoned(), which runs before each run, each scheduler pass and at API start-up.
  * Cooperative stop (stop_event, set by the scheduler's signal handler): no new attempt or retry
    starts, and every further commit of the job is refused, so the run ends at its next commit
    with status `interrupted` and saves nothing more. Python cannot kill a running thread; a job
    blocked in a call keeps running until that call returns, but it can no longer save. A
    KeyboardInterrupt (second Ctrl+C) also ends the run as `interrupted`. Interrupted runs raise
    no alert, do not count as an attempt for scheduling or freshness, and release their lock.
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
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, event, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app import locks
from app.config import Settings
from app.db import utcnow
from app.integrations.base import TransientIntegrationError
from app.integrations.factory import ClientFactory
from app.jobs.progress import SyncPaused
from app.jobs.sanity import SuspectDataError
from app.locks import LockLostError
from app.models import JobLock, JobRun
from app.notifications import Notifier
from app.services.alerts import resolve_cleared, upsert_alert

log = logging.getLogger("fba.jobs")


class JobInterrupted(RuntimeError):
    """A stop was requested (scheduler shutdown); the job's remaining work is not saved."""


class LockHeartbeat:
    """Keeps one lock alive (a job run's, or the scheduler's) and guards commits under it.

    * renew(): extends the lock. A database error is logged and retried on the next beat (the
      lock is not lost yet); "no longer the owner" marks the lock as lost for good.
    * guard(session): before each commit, refuses it if a stop was requested (JobInterrupted),
      then verifies in the same transaction that the lock is still held (LockLostError), so a run
      that was cancelled or lost its lock can never save work.
    """

    def __init__(self, sf: sessionmaker, name: str, owner: str, ttl_seconds: float,
                 clock: Callable[[], datetime], cancel: threading.Event | None = None,
                 kind: str = "job"):
        self.sf, self.name, self.owner, self.ttl, self.clock = sf, name, owner, ttl_seconds, clock
        self.cancel, self.kind = cancel, kind
        self.lost = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def renew(self) -> bool:
        if self.lost:
            return False
        try:
            ok = locks.renew(self.sf, self.name, self.owner, self.clock(), self.ttl)
        except SQLAlchemyError as e:
            log.warning("%s=%s lock renewal failed (%s); retrying on the next beat", self.kind,
                        self.name, e)
            return False
        if not ok:
            self.lost = True
            log.error("%s=%s LOST its lock (expired and taken over, or recovered as abandoned)",
                      self.kind, self.name)
        return ok

    def guard(self, session: Session) -> None:
        @event.listens_for(session, "before_commit")
        def _verify(s):
            if self.cancel is not None and self.cancel.is_set():
                raise JobInterrupted(f"Stop requested: '{self.name}' was interrupted before this "
                                     "commit; nothing from it was saved")
            try:
                locks.verify_held(s, self.name, self.owner, self.clock())
            except LockLostError:
                self.lost = True
                raise

    def start(self, interval_seconds: float) -> None:
        def beat():
            while not self._stop.wait(interval_seconds):
                if not self.renew() and self.lost:
                    return
        self._thread = threading.Thread(target=beat, name=f"{self.kind}-heartbeat-{self.name}",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=30)


@dataclass
class JobContext:
    session: Session
    session_factory: sessionmaker
    settings: Settings
    clients: ClientFactory
    run_id: int
    attempt: int
    log: logging.Logger
    lock: LockHeartbeat | None = None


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
        clock: Callable[[], datetime] = utcnow,
        heartbeat_seconds: float | None = None,
        stop_event: threading.Event | None = None,
    ):
        self.sf = session_factory
        self.settings = settings
        self.clients = clients
        self.notifier = notifier
        self.registry = registry
        self._sleep = sleep
        self.now = clock
        # Set by the scheduler's signal handler to stop cooperatively; never set in the API.
        self.stop_event = stop_event or threading.Event()
        # Renew three times per TTL, so two missed beats still leave the lock valid. <= 0
        # disables the thread (tests then renew explicitly through ctx.lock).
        self.heartbeat_seconds = (settings.job_lock_ttl_seconds / 3 if heartbeat_seconds is None
                                  else heartbeat_seconds)

    # --- public ----------------------------------------------------------------------------

    def run(self, name: str, *, trigger: str = "manual",
            idempotency_key: str | None = None) -> JobRunResult:
        job = self.registry.get(name)
        if job is None:
            raise UnknownJobError(name)
        self.recover_abandoned([name])
        owner = uuid.uuid4().hex
        if not self._acquire_lock(name, owner):
            return self._record_skip(name, trigger, idempotency_key, "skipped_locked",
                                     "Another run of this job is in progress")
        try:
            if idempotency_key and self._already_succeeded(name, idempotency_key):
                return self._record_skip(
                    name, trigger, idempotency_key, "skipped_duplicate",
                    f"Already succeeded for idempotency key '{idempotency_key}'")
            return self._execute(job, trigger, idempotency_key, owner)
        finally:
            self._release_lock(name, owner)

    def recover_abandoned(self, names: list[str] | None = None) -> list[int]:
        """Mark `running` runs whose process is gone as failed (AbandonedRun) and alert.

        A run is abandoned when its lock row is missing, owned by someone else, or expired. A
        slow but healthy run keeps renewing its lock, so it is never touched. An expired lock is
        deleted in the same transaction, so a late heartbeat from the old process cannot revive
        it. Returns the ids of the runs marked failed."""
        now = self.now()
        with self.sf() as s:
            q = select(JobRun).where(JobRun.status == "running")
            if names is not None:
                q = q.where(JobRun.job_name.in_(names))
            runs = s.scalars(q).all()
            if not runs:
                return []
            names_running = sorted({r.job_name for r in runs})
            held = {lk.job_name: lk for lk in s.scalars(
                select(JobLock).where(JobLock.job_name.in_(names_running)))}
            marked: list[tuple[JobRun, str]] = []
            for r in runs:
                lk = held.get(r.job_name)
                if lk is None or r.lock_owner is None or lk.owner != r.lock_owner:
                    reason = "its lock no longer exists or belongs to another run"
                else:
                    if lk.expires_at > now:
                        continue  # healthy, possibly slow: the owner keeps renewing
                    gone = s.execute(delete(JobLock).where(
                        JobLock.job_name == lk.job_name, JobLock.owner == lk.owner,
                        JobLock.expires_at <= now)
                        .execution_options(synchronize_session=False)).rowcount
                    if gone != 1:
                        continue  # renewed in the meantime
                    reason = f"its lock expired at {lk.expires_at.isoformat()} without renewal"
                message = (f"Run #{r.id} stopped without finishing (process killed or crashed): "
                           f"{reason}. Marked failed by recovery; nothing after its last commit "
                           "was saved.")
                done = s.execute(update(JobRun).where(JobRun.id == r.id,
                                                      JobRun.status == "running")
                                 .values(status="failed", finished_at=now,
                                         duration_ms=int((now - r.started_at).total_seconds()
                                                         * 1000),
                                         error_type="AbandonedRun", error_message=message)
                                 .execution_options(synchronize_session=False)).rowcount
                if done == 1:
                    marked.append((r, message))
            s.commit()
        for r, message in marked:
            job = self.registry.get(r.job_name)
            log.error("job=%s run=%d ABANDONED: %s", r.job_name, r.id, message)
            self._alert_failure(r.job_name, r.id, message,
                                "critical" if job and job.mutates_account else "warning")
        return [r.id for r, _ in marked]

    # --- locking ---------------------------------------------------------------------------

    def _acquire_lock(self, name: str, owner: str) -> bool:
        return locks.acquire(self.sf, name, owner, self.now(), self.settings.job_lock_ttl_seconds)

    def _release_lock(self, name: str, owner: str) -> None:
        locks.release(self.sf, name, owner)

    def _already_succeeded(self, name: str, key: str) -> bool:
        with self.sf() as s:
            return s.scalar(select(JobRun.id).where(
                JobRun.job_name == name, JobRun.idempotency_key == key,
                JobRun.status == "succeeded").limit(1)) is not None

    # --- execution -------------------------------------------------------------------------

    def _record_skip(self, name, trigger, key, status, message) -> JobRunResult:
        now = self.now()
        with self.sf() as s:
            run = JobRun(job_name=name, trigger=trigger, idempotency_key=key, status=status,
                         attempts=0, started_at=now, finished_at=now, duration_ms=0,
                         error_message=message, mode=self.settings.data_source)
            s.add(run)
            s.commit()
            log.info("job=%s %s: %s", name, status, message)
            return JobRunResult(run.id, name, status, 0, error_message=message)

    def _execute(self, job: JobDefinition, trigger: str, key: str | None,
                 owner: str) -> JobRunResult:
        with self.sf() as s:
            run = JobRun(job_name=job.name, trigger=trigger, idempotency_key=key,
                         status="running", attempts=0, started_at=self.now(),
                         mode=self.settings.data_source, lock_owner=owner)
            s.add(run)
            s.commit()
            run_id = run.id

        heartbeat = LockHeartbeat(self.sf, job.name, owner, self.settings.job_lock_ttl_seconds,
                                  self.now, cancel=self.stop_event)
        if self.heartbeat_seconds > 0:
            heartbeat.start(self.heartbeat_seconds)
        t0 = time.monotonic()
        status, result, error, attempt = "failed", None, None, 0
        recorded = False
        try:
            for attempt in range(1, self.settings.job_max_attempts + 1):
                if heartbeat.lost:  # never start (or retry) work under a lost lock
                    error = LockLostError(f"Lock '{job.name}' was lost; not retrying")
                    break
                if self.stop_event.is_set():  # never start (or retry) work after a stop request
                    status, error = "interrupted", JobInterrupted(
                        f"Stop requested before attempt {attempt} of '{job.name}' started")
                    break
                with self.sf() as s:
                    heartbeat.guard(s)
                    ctx = JobContext(s, self.sf, self.settings, self.clients, run_id, attempt,
                                     log.getChild(job.name), heartbeat)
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
                    except JobInterrupted as e:  # stop requested: this commit was refused
                        s.rollback()
                        status, error = "interrupted", e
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
            status, error = "interrupted", e
            raise
        finally:
            heartbeat.stop()
            recorded = self._finish(run_id, status, attempt, error, result,
                                    int((time.monotonic() - t0) * 1000))

        if not recorded:
            # Recovery already marked this run failed (its lock was lost) and alerted.
            log.error("job=%s run=%d had already been recovered as abandoned; its own outcome "
                      "(%s) was not recorded", job.name, run_id, status)
            return JobRunResult(run_id, job.name, "failed", attempt, "AbandonedRun",
                                "Run was recovered as abandoned after losing its lock", None)
        if status == "interrupted":
            log.warning("job=%s run=%d interrupted (stop requested); nothing more was saved and "
                        "it will run again when next due", job.name, run_id)
        elif status == "failed":
            self._on_failure(job, run_id, attempt, error)
        elif status == "suspect":
            self._on_suspect(job, run_id, error)
        else:
            self._on_success(job)
        log.info("job=%s run=%d %s after %d attempt(s)", job.name, run_id, status, attempt)
        return JobRunResult(run_id, job.name, status, attempt,
                            type(error).__name__ if error else None,
                            str(error) if error else None, result)

    def _finish(self, run_id, status, attempts, error, result, duration_ms) -> bool:
        """Persist the outcome unless recovery already closed the run. True if recorded."""
        values = dict(status=status, attempts=attempts, finished_at=self.now(),
                      duration_ms=duration_ms, result=result)
        if error is not None:
            values.update(error_type=type(error).__name__, error_message=str(error)[:4000])
        with self.sf() as s:
            n = s.execute(update(JobRun).where(JobRun.id == run_id, JobRun.status == "running")
                          .values(**values).execution_options(synchronize_session=False)).rowcount
            s.commit()
        return n == 1

    def _alert_failure(self, job_name: str, run_id: int, message: str, severity: str) -> None:
        title = f"Job '{job_name}' failed"
        with self.sf() as s:
            upsert_alert(s, dedupe_key=f"automation:job_failed:{job_name}", category="automation",
                         severity=severity, title=title, message=message,
                         entity_type="job", entity_id=job_name,
                         data_source=self.settings.data_source)
            s.commit()
        self.notifier.send(severity=severity, title=title, message=message,
                           data={"job": job_name, "run_id": run_id})

    def _on_failure(self, job: JobDefinition, run_id: int, attempts: int, error) -> None:
        severity = "critical" if job.mutates_account else "warning"
        message = f"Run #{run_id} failed after {attempts} attempt(s): {type(error).__name__}: {error}"
        log.error("job=%s run=%d FAILED: %s", job.name, run_id, message)
        self._alert_failure(job.name, run_id, message, severity)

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
