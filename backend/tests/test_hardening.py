"""Behaviour found uncovered by the Phase 1 audit: concurrency, failure recovery, alert
resolution, order status updates, and the guarded price workflow's edge cases."""

import threading
import time
from collections import defaultdict
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.db import utcnow
from app.integrations.base import PermanentIntegrationError
from app.integrations.sp_api.mock import MockSellingPartnerApi
from app.jobs.runner import JobDefinition, JobRunner
from app.jobs.scheduler import run_due
from app.models import Alert, AuditLog, JobLock, JobRun, Order, Product
from app.notifications import Notifier
from app.services.pricing import PriceValidationError, change_price
from app.services.reporting import order_summary
from tests.conftest import make_settings


def make_runner(c, funcs, notifier=None) -> JobRunner:
    registry = {n: JobDefinition(n, n, f, interval_minutes=10) for n, f in funcs.items()}
    return JobRunner(c.session_factory, c.settings, c.clients, notifier or c.notifier, registry,
                     sleep=lambda _s: None)


# --- job runner ----------------------------------------------------------------------------


def test_truly_parallel_runs_are_serialised(container):
    started = threading.Event()

    def slow(ctx):
        started.set()
        time.sleep(1.0)
        return {}

    runner = make_runner(container, {"slow": slow})
    first = []
    t = threading.Thread(target=lambda: first.append(runner.run("slow")))
    t.start()
    assert started.wait(10)
    second = runner.run("slow")
    t.join()
    assert first[0].status == "succeeded" and second.status == "skipped_locked"


def test_lock_released_after_failure_and_interrupt(container):
    def boom(ctx):
        raise RuntimeError("x")

    def interrupted(ctx):
        raise KeyboardInterrupt

    runner = make_runner(container, {"boom": boom, "intr": interrupted})
    assert runner.run("boom").status == "failed"
    with pytest.raises(KeyboardInterrupt):
        runner.run("intr")
    with container.session_factory() as s:
        assert s.scalar(select(func.count()).select_from(JobLock)) == 0
        run = s.scalar(select(JobRun).where(JobRun.job_name == "intr"))
        assert run.status == "failed" and run.finished_at is not None  # never left "running"


class _BrokenHttp:
    def post(self, *args, **kwargs):
        raise ConnectionError("webhook down")


def test_webhook_outage_does_not_hide_job_failure(tmp_path):
    from app.container import build_container

    c = build_container(make_settings(tmp_path, notify_webhook_url="https://example.invalid/x"))
    notifier = Notifier(c.settings, http=_BrokenHttp())
    assert notifier.send(severity="warning", title="t", message="m") is False

    def boom(ctx):
        raise RuntimeError("upstream 500")

    result = make_runner(c, {"boom": boom}, notifier).run("boom")
    assert result.status == "failed" and "upstream 500" in result.error_message
    c.engine.dispose()


def test_scheduler_does_not_hammer_a_failing_job(container):
    calls = []

    def boom(ctx):
        calls.append(1)
        raise RuntimeError("down")

    runner = make_runner(container, {"boom": boom})
    now = utcnow()
    run_due(runner, now=now)
    run_due(runner, now=now + timedelta(minutes=1))
    assert len(calls) == 1  # a failed run counts as an attempt for this interval
    run_due(runner, now=now + timedelta(minutes=11))
    assert len(calls) == 2


# --- syncs and alerts ----------------------------------------------------------------------


def _patch_sp_api(c, api):
    c.clients.sp_api = lambda: api


def test_inventory_alert_resolves_when_stock_arrives(seeded):
    base = seeded.clients.sp_api()

    class Restocked(MockSellingPartnerApi):
        def get_inventory(self):
            return [replace(i, fulfillable=900) if i.sku == "MOCK-BOTL-20" else i
                    for i in super().get_inventory()]

    _patch_sp_api(seeded, Restocked(base.seed, base.state.path))
    assert seeded.runner.run("sync_inventory").status == "succeeded"
    with seeded.session_factory() as s:
        alert = s.scalar(select(Alert).where(Alert.dedupe_key == "inventory:MOCK-BOTL-20"))
        assert alert.status == "resolved" and alert.resolved_at is not None


def test_order_status_changes_update_existing_rows(seeded):
    with seeded.session_factory() as s:
        before = s.scalar(select(func.count()).select_from(Order))
    base = seeded.clients.sp_api()
    _patch_sp_api(seeded, MockSellingPartnerApi(base.seed, base.state.path,
                                                now=utcnow() + timedelta(hours=40)))
    result = seeded.runner.run("sync_orders")
    assert result.status == "succeeded" and result.result["updated"] > 0
    with seeded.session_factory() as s:
        dupes = s.execute(select(Order.amazon_order_id).group_by(Order.amazon_order_id)
                          .having(func.count() > 1)).all()
        stale_pending = s.scalar(select(func.count()).select_from(Order).where(
            Order.status == "Pending", Order.purchase_date < utcnow() - timedelta(hours=1)))
        after = s.scalar(select(func.count()).select_from(Order))
    assert not dupes and stale_pending == 0
    assert after == before + result.result["created"]


# --- pricing -------------------------------------------------------------------------------


def test_dry_run_never_touches_mock_marketplace(seeded):
    path = seeded.settings.mock_state_path
    assert not path.exists()
    change_price(seeded.session_factory, seeded.settings, seeded.clients.sp_api,
                 sku="MOCK-TEE-M", new_price=25.99, reason="dry", actor="t", dry_run=True)
    assert not path.exists()


def test_integration_failure_is_audited_and_not_applied(seeded):
    class Failing:
        is_mock = True

        def update_price(self, sku, price):
            raise PermanentIntegrationError("rejected by API")

    with pytest.raises(PermanentIntegrationError):
        change_price(seeded.session_factory, seeded.settings, lambda: Failing(),
                     sku="MOCK-TEE-M", new_price=25.99, reason="t", actor="t", dry_run=False)
    with seeded.session_factory() as s:
        assert s.scalar(select(Product.current_price).where(Product.sku == "MOCK-TEE-M")) == 24.99
        last = s.scalar(select(AuditLog).order_by(AuditLog.id.desc()).limit(1))
        assert last.outcome == "failed" and "rejected by API" in last.details["error"]


def test_negative_margin_is_rejected(seeded):
    with seeded.session_factory() as s:
        p = s.scalar(select(Product).where(Product.sku == "MOCK-TEE-M"))
        p.unit_cost, p.min_price = 20.0, 1.0
        s.commit()
    with pytest.raises(PriceValidationError, match="margin"):
        change_price(seeded.session_factory, seeded.settings, seeded.clients.sp_api,
                     sku="MOCK-TEE-M", new_price=23.99, reason="t", actor="t", dry_run=False)


# --- reporting -----------------------------------------------------------------------------


@pytest.mark.parametrize("days", [1, 7, 30, 90])
def test_order_summary_matches_reference_calculation(seeded, days):
    """The SQL aggregate must equal a plain per-order calculation over the same window."""
    now = utcnow()
    since = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    with seeded.session_factory() as s:
        got = order_summary(s, days, now)
        orders = s.scalars(select(Order).where(Order.purchase_date >= since)).all()
        expected = defaultdict(lambda: [0, 0, 0.0])
        statuses = defaultdict(int)
        for o in orders:
            statuses[o.status] += 1
            if o.status != "Canceled":
                row = expected[o.purchase_date.date().isoformat()]
                row[0] += 1
                row[1] += sum(i.quantity for i in o.items)
                row[2] += o.order_total
    assert len(got["daily"]) == days
    for d in got["daily"]:
        n, units, revenue = expected.get(d["date"], [0, 0, 0.0])
        assert (d["orders"], d["units"]) == (n, units)
        assert d["revenue"] == pytest.approx(revenue, abs=0.01)
    assert got["status_counts"] == dict(statuses)
    assert got["orders"] == sum(v[0] for v in expected.values())
