from datetime import timedelta

from sqlalchemy import func, select

from app.db import utcnow
from app.jobs.scheduler import run_due
from app.models import Alert, InventorySnapshot, JobRun, Order, PpcDailyMetric, Product
from app.services.inventory import classify, compute_replenishment


def count(c, model):
    with c.session_factory() as s:
        return s.scalar(select(func.count()).select_from(model))


def test_seed_populates_labelled_mock_data(seeded):
    with seeded.session_factory() as s:
        products = s.scalars(select(Product)).all()
        assert len(products) == 21  # 4 parents + 17 sellable SKUs
        assert {p.data_source for p in products} == {"mock"}
        assert s.scalar(select(func.count()).select_from(Order)) > 1000
        assert {o for o in s.scalars(select(Order.data_source).distinct())} == {"mock"}


def test_resync_is_idempotent(seeded):
    """Re-syncing duplicates nothing. The mock marketplace includes today's orders up to "now",
    and the seeded database was created when the test session started, so orders placed since
    then legitimately appear - only orders up to the seed's newest one are compared."""
    with seeded.session_factory() as s:
        cutoff = s.scalar(select(func.max(Order.purchase_date)))
        known = set(s.scalars(select(Order.amazon_order_id)))
    before = {m: count(seeded, m) for m in (Product, PpcDailyMetric)}
    for name in ("sync_catalog", "sync_orders", "sync_ppc"):
        assert seeded.runner.run(name).status == "succeeded"
    assert {m: count(seeded, m) for m in (Product, PpcDailyMetric)} == before
    with seeded.session_factory() as s:
        ids = s.scalars(select(Order.amazon_order_id)).all()
        old = set(s.scalars(select(Order.amazon_order_id).where(Order.purchase_date <= cutoff)))
    assert len(ids) == len(set(ids))                       # no duplicates
    assert old == known                                    # nothing existing changed or vanished


def test_inventory_recommendations(seeded):
    with seeded.session_factory() as s:
        recs = {r.sku: r for r in compute_replenishment(s, seeded.settings)}
    assert recs["MOCK-BOTL-20"].status == "out_of_stock"
    assert recs["MOCK-BOTL-20"].recommended_order_qty > 0
    assert recs["MOCK-YOGA-S"].status == "critical"
    assert recs["MOCK-SOCK-S"].status == "overstock"
    assert recs["MOCK-SOCK-S"].recommended_order_qty == 0
    with seeded.session_factory() as s:
        alert = s.scalar(select(Alert).where(Alert.dedupe_key == "inventory:MOCK-BOTL-20"))
        assert alert.severity == "critical" and alert.status == "open"


def test_classify_thresholds(settings):
    # lead 30 + safety 14, overstock 150
    assert classify(0, 0, None, settings) == "no_sales"
    assert classify(0, 2, 0, settings) == "out_of_stock"
    assert classify(10, 1, 10, settings) == "critical"
    assert classify(40, 1, 40, settings) == "low"
    assert classify(90, 1, 90, settings) == "healthy"
    assert classify(200, 1, 200, settings) == "overstock"


def test_inventory_alert_not_duplicated(seeded):
    seeded.runner.run("sync_inventory")
    with seeded.session_factory() as s:
        n = s.scalar(select(func.count()).select_from(Alert)
                     .where(Alert.dedupe_key == "inventory:MOCK-BOTL-20"))
        assert n == 1
        assert s.scalar(select(func.count()).select_from(InventorySnapshot)) == 34  # 2 snapshots


def seed_runs_just_now(c) -> None:
    """The seeded template is made once per test session; re-date its runs to now so that
    "everything just ran during seeding" holds however long the session has been running
    (the shortest job interval is 15 minutes)."""
    with c.session_factory() as s:
        for run in s.scalars(select(JobRun)):
            run.started_at = utcnow()
        s.commit()


def test_scheduler_runs_due_jobs_once(seeded):
    seed_runs_just_now(seeded)
    assert run_due(seeded.runner) == []  # everything just ran during seeding
    later = utcnow() + timedelta(hours=7)
    first = run_due(seeded.runner, now=later)
    assert {r.job_name for r in first} == set(seeded.runner.registry)
    assert all(r.status == "succeeded" for r in first)


def test_live_mode_job_fails_without_fabricating_data(live_container):
    r = live_container.runner.run("sync_orders")
    assert r.status == "failed" and r.error_type == "IntegrationNotConfigured"
    assert count(live_container, Order) == 0
    with live_container.session_factory() as s:
        alert = s.scalar(select(Alert).where(Alert.category == "automation"))
        assert alert.data_source == "live" and "SP_API" in alert.message


def test_seeding_refused_in_live_mode(live_container):
    import pytest
    with pytest.raises(RuntimeError, match="only allowed in APP_MODE=mock"):
        live_container.seed_mock_data()
