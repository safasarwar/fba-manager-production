"""Data freshness: last SUCCESSFUL sync, stale thresholds, failed/partial/never-run/unknown."""

from datetime import timedelta

import pytest

from app.db import utcnow
from app.jobs.definitions import JOBS
from app.models import JobRun
from app.services.freshness import CATEGORIES, STALE_AFTER_FACTOR, data_freshness
from tests.conftest import login

NOW = utcnow()


def add_run(c, job, status, minutes_ago, finished=True, duration=1):
    started = NOW - timedelta(minutes=minutes_ago)
    with c.session_factory() as s:
        s.add(JobRun(job_name=job, trigger="test", status=status, attempts=1, started_at=started,
                     finished_at=started + timedelta(minutes=duration) if finished else None,
                     mode="mock"))
        s.commit()


def fresh(c, category):
    with c.session_factory() as s:
        return {f.category: f for f in data_freshness(s, JOBS, NOW)}[category]


def test_every_category_maps_to_a_scheduled_job():
    for _cat, _label, job in CATEGORIES:
        assert JOBS[job].interval_minutes


def test_never_run(container):
    with container.session_factory() as s:
        rows = data_freshness(s, JOBS, NOW)
    assert {r.status for r in rows} == {"never_run"} and len(rows) == len(CATEGORIES)
    assert all(r.last_success_at is None and r.age_minutes is None for r in rows)
    assert "freshness unknown" in rows[0].message


def test_recent_success_is_fresh(container):
    add_run(container, "sync_orders", "succeeded", 10)
    f = fresh(container, "orders")
    assert f.status == "fresh" and f.age_minutes == 9 and f.stale_after_minutes == 60


def test_threshold_is_twice_the_interval_and_inclusive(container):
    # orders: every 30 min -> stale after 60 min since the last SUCCESS finished
    add_run(container, "sync_orders", "succeeded", 61, duration=1)  # finished exactly 60 min ago
    assert fresh(container, "orders").status == "fresh"
    add_run(container, "sync_inventory", "succeeded", 122, duration=1)  # 121 min > 120
    f = fresh(container, "inventory")
    assert f.status == "stale" and f.stale_after_minutes == 60 * STALE_AFTER_FACTOR
    assert "expected every 60 min" in f.message


@pytest.mark.parametrize("bad", ["failed", "suspect"])
def test_failure_after_recent_success_is_not_healthy(container, bad):
    add_run(container, "sync_orders", "succeeded", 20)
    add_run(container, "sync_orders", bad, 5)
    f = fresh(container, "orders")
    assert f.status == "failed" and f.last_attempt_status == bad
    assert f.last_success_at < f.last_attempt_at            # success != attempt
    assert "last successful sync 19 min ago" in f.message


def test_partial_after_success_is_incomplete(container):
    add_run(container, "sync_orders", "succeeded", 20)
    add_run(container, "sync_orders", "partial", 5)
    assert fresh(container, "orders").status == "partial"


def test_only_failures_means_no_successful_sync(container):
    add_run(container, "sync_ppc", "failed", 30)
    f = fresh(container, "ppc")
    assert f.status == "failed" and f.last_success_at is None and f.age_minutes is None
    assert "No successful sync yet" in f.message


def test_success_without_completion_time_is_unknown(container):
    add_run(container, "sync_pricing", "succeeded", 10, finished=False)
    f = fresh(container, "pricing")
    assert f.status == "unknown" and f.age_minutes is None


def test_success_after_older_failure_is_fresh(container):
    add_run(container, "sync_orders", "failed", 20)
    add_run(container, "sync_orders", "succeeded", 5)
    assert fresh(container, "orders").status == "fresh"


@pytest.mark.parametrize("ignored", ["running", "skipped_locked", "skipped_duplicate"])
def test_running_and_skipped_runs_are_not_attempts(container, ignored):
    add_run(container, "sync_orders", "succeeded", 10)
    add_run(container, "sync_orders", ignored, 1)
    f = fresh(container, "orders")
    assert f.status == "fresh" and f.last_attempt_status == "succeeded"


def test_stale_success_with_newer_failure_reports_failed(container):
    add_run(container, "sync_catalog", "succeeded", 3000)
    add_run(container, "sync_catalog", "failed", 10)
    assert fresh(container, "listings").status == "failed"


def test_seeded_data_is_fresh_right_after_sync(seeded):
    with seeded.session_factory() as s:
        rows = data_freshness(s, JOBS)
    assert {r.status for r in rows} == {"fresh"}


def test_status_api_returns_freshness_with_utc_timestamps(seeded):
    from fastapi.testclient import TestClient

    from app.main import create_app
    with TestClient(create_app(seeded.settings, seeded)) as tc:
        login(tc, seeded, "viewer")                      # read permission is enough
        rows = tc.get("/api/status").json()["freshness"]
    assert [r["category"] for r in rows] == [c for c, _, _ in CATEGORIES]
    for r in rows:
        assert r["status"] == "fresh"
        assert r["last_success_at"].endswith(("+00:00", "Z"))
        assert {"last_attempt_at", "last_attempt_status", "stale_after_minutes",
                "age_minutes", "message"} <= set(r)
