"""Behaviour found uncovered by the Phase 1 audit: concurrency, failure recovery, alert
resolution, order status updates, and the guarded price workflow's edge cases."""

import math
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
from app.services.inventory import compute_replenishment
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
        assert run.status == "interrupted" and run.finished_at is not None  # not "running"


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


RESTOCK_SKU = "MOCK-BOTL-20"  # out of stock in the mock catalog, so seeding raises its alert


def _restock(c, cover_days: float) -> tuple[int, float]:
    """Restock RESTOCK_SKU to `cover_days` of cover at its CURRENT sales rate and sync.

    The rate is the 30-day average of the mock's daily orders, which are generated per calendar
    day, so it differs from day to day. A fixed quantity can therefore land in a different
    status band on a different day (900 units is exactly 150 days at the catalog's base 6.0/day:
    the overstock limit). Returns (quantity, daily velocity)."""
    with c.session_factory() as s:
        before = next(r for r in compute_replenishment(s, c.settings) if r.sku == RESTOCK_SKU)
        alert = s.scalar(select(Alert).where(Alert.dedupe_key == f"inventory:{RESTOCK_SKU}"))
    assert before.status == "out_of_stock" and before.daily_velocity > 0
    assert alert is not None and alert.status == "open" and alert.severity == "critical"
    qty = math.ceil(before.daily_velocity * cover_days)
    base = c.clients.sp_api()

    class Restocked(MockSellingPartnerApi):
        def get_inventory(self):
            return [replace(i, fulfillable=qty) if i.sku == RESTOCK_SKU else i
                    for i in super().get_inventory()]

    _patch_sp_api(c, Restocked(base.seed, base.state.path))
    assert c.runner.run("sync_inventory").status == "succeeded"
    return qty, before.daily_velocity


def _inventory_alert(c) -> Alert:
    with c.session_factory() as s:
        return s.scalar(select(Alert).where(Alert.dedupe_key == f"inventory:{RESTOCK_SKU}"))


def _status_after(c) -> str:
    with c.session_factory() as s:
        return next(r.status for r in compute_replenishment(s, c.settings) if r.sku == RESTOCK_SKU)


def test_inventory_alert_resolves_when_stock_arrives(seeded):
    st = seeded.settings
    target = st.inventory_target_cover_days  # the healthy cover the reorder rule aims for
    assert st.inventory_lead_time_days + st.inventory_safety_days < target \
        < st.inventory_overstock_days
    _restock(seeded, target)
    assert _status_after(seeded) == "healthy"
    alert = _inventory_alert(seeded)
    assert alert.status == "resolved" and alert.resolved_at is not None


def test_restocking_into_overstock_keeps_an_informational_alert_open(seeded):
    qty, velocity = _restock(seeded, seeded.settings.inventory_overstock_days + 10)
    assert _status_after(seeded) == "overstock"
    alert = _inventory_alert(seeded)                     # the same alert, now about overstock
    assert alert.status == "open" and alert.resolved_at is None
    assert (alert.severity, alert.title) == ("info", f"{RESTOCK_SKU}: overstock")
    assert f"{qty} fulfillable" in alert.message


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
