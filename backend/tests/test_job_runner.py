from datetime import timedelta

from sqlalchemy import func, select

from app.db import utcnow
from app.integrations.base import PermanentIntegrationError, TransientIntegrationError
from app.jobs.runner import JobDefinition, JobRunner
from app.models import Alert, AppMeta, JobLock, JobRun


def make_runner(container, funcs: dict, sleeps: list | None = None) -> JobRunner:
    registry = {n: JobDefinition(n, n, f, interval_minutes=10) for n, f in funcs.items()}
    return JobRunner(container.session_factory, container.settings, container.clients,
                     container.notifier, registry,
                     sleep=(sleeps.append if sleeps is not None else lambda _s: None))


def test_success_is_persisted(container):
    r = make_runner(container, {"ok": lambda ctx: {"n": 1}}).run("ok", trigger="cli")
    assert r.status == "succeeded" and r.attempts == 1 and r.result == {"n": 1}
    with container.session_factory() as s:
        row = s.get(JobRun, r.id)
        assert row.status == "succeeded" and row.finished_at and row.mode == "mock"
        assert s.scalar(select(func.count()).select_from(JobLock)) == 0  # lock released


def test_concurrent_run_is_skipped(container):
    with container.session_factory() as s:
        s.add(JobLock(job_name="ok", owner="other-process", acquired_at=utcnow(),
                      expires_at=utcnow() + timedelta(minutes=5)))
        s.commit()
    called = []
    r = make_runner(container, {"ok": lambda ctx: called.append(1) or {}}).run("ok")
    assert r.status == "skipped_locked" and not called


def test_expired_lock_is_reclaimed(container):
    with container.session_factory() as s:
        s.add(JobLock(job_name="ok", owner="crashed", acquired_at=utcnow() - timedelta(hours=2),
                      expires_at=utcnow() - timedelta(hours=1)))
        s.commit()
    assert make_runner(container, {"ok": lambda ctx: {}}).run("ok").status == "succeeded"


def test_idempotency_key_prevents_duplicate_execution(container):
    calls = []
    runner = make_runner(container, {"ok": lambda ctx: calls.append(1) or {}})
    assert runner.run("ok", idempotency_key="slot-1").status == "succeeded"
    assert runner.run("ok", idempotency_key="slot-1").status == "skipped_duplicate"
    assert runner.run("ok", idempotency_key="slot-2").status == "succeeded"
    assert len(calls) == 2


def test_transient_errors_are_retried_with_backoff(container):
    attempts, sleeps = [], []

    def flaky(ctx):
        attempts.append(ctx.attempt)
        if ctx.attempt < 3:
            raise TransientIntegrationError("429 throttled")
        return {"ok": True}

    container.settings.job_retry_base_seconds = 1.0
    r = make_runner(container, {"flaky": flaky}, sleeps).run("flaky")
    assert r.status == "succeeded" and r.attempts == 3
    assert sleeps == [1.0, 2.0]


def test_retries_exhausted_reports_failure_and_alert(container):
    def always(ctx):
        raise TransientIntegrationError("503 from upstream")

    r = make_runner(container, {"always": always}).run("always")
    assert r.status == "failed" and r.attempts == container.settings.job_max_attempts
    assert r.error_type == "TransientIntegrationError"
    with container.session_factory() as s:
        alert = s.scalar(select(Alert).where(Alert.dedupe_key == "automation:job_failed:always"))
        assert alert.status == "open" and "503" in alert.message


def test_permanent_error_fails_fast_and_rolls_back(container):
    def bad(ctx):
        ctx.session.add(AppMeta(key="partial_write", value="x"))
        ctx.session.flush()
        raise PermanentIntegrationError("401 unauthorized")

    r = make_runner(container, {"bad": bad}).run("bad")
    assert r.status == "failed" and r.attempts == 1
    with container.session_factory() as s:
        assert s.get(AppMeta, "partial_write") is None


def test_failure_alert_resolves_after_success(container):
    state = {"fail": True}

    def job(ctx):
        if state["fail"]:
            raise RuntimeError("boom")
        return {}

    runner = make_runner(container, {"job": job})
    runner.run("job")
    state["fail"] = False
    runner.run("job")
    with container.session_factory() as s:
        alert = s.scalar(select(Alert).where(Alert.dedupe_key == "automation:job_failed:job"))
        assert alert.status == "resolved"
