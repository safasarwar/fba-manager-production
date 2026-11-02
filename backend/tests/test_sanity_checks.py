"""Empty upstream responses must never be recorded as a healthy, successful sync."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db import utcnow
from app.integrations.ads_api.mock import MockAdvertisingApi
from app.integrations.sp_api.mock import MockSellingPartnerApi
from app.integrations.sp_api.mapping import MappedPage
from app.jobs.sanity import SuspectDataError, require_nonempty
from app.jobs.scheduler import run_due
from app.main import create_app
from tests.conftest import login
from app.models import Alert, InventorySnapshot, JobRun, Order, PpcCampaign, PriceSnapshot, Product


class EmptySp(MockSellingPartnerApi):
    """Mock that answers like a misconfigured account: HTTP 200, zero records."""

    def __init__(self, base, empty: set[str]):
        super().__init__(base.seed, base.state.path)
        self.empty = empty

    def list_catalog(self):
        return [] if "catalog" in self.empty else super().list_catalog()

    def list_orders(self, since, until):
        return [] if "orders" in self.empty else super().list_orders(since, until)

    def get_inventory(self):
        return [] if "inventory" in self.empty else super().get_inventory()

    def get_pricing(self, skus):
        return [] if "pricing" in self.empty else super().get_pricing(skus)


class EmptyAds(MockAdvertisingApi):
    def __init__(self, seed, empty: set[str]):
        super().__init__(seed)
        self.empty = empty

    def list_campaigns(self):
        return [] if "campaigns" in self.empty else super().list_campaigns()

    def get_campaign_metrics(self, start, end):
        return [] if "metrics" in self.empty else super().get_campaign_metrics(start, end)


def count(c, model, *where):
    with c.session_factory() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


def active_alert(c, key):
    with c.session_factory() as s:
        return s.scalar(select(Alert).where(Alert.dedupe_key == key,
                                            Alert.status.in_(("open", "acknowledged"))))


def use_empty_sp(c, *empty):
    base = c.clients.sp_api()
    c.clients.sp_api = lambda: EmptySp(base, set(empty))


def test_require_nonempty_rules():
    require_nonempty("x", 3, known=10, live=True)       # data present: fine
    require_nonempty("x", 0, known=0, live=False)       # nothing known, mock: fine
    with pytest.raises(SuspectDataError, match="10 are already known"):
        require_nonempty("x", 0, known=10, live=False)
    with pytest.raises(SuspectDataError, match="first live sync"):
        require_nonempty("x", 0, known=0, live=True)


def test_empty_catalog_is_suspect_and_changes_nothing(seeded):
    listing_alert_before = active_alert(seeded, "listing:MOCK-TEE-XXL")
    assert listing_alert_before is not None
    use_empty_sp(seeded, "catalog")
    r = seeded.runner.run("sync_catalog")
    assert r.status == "suspect" and not r.ok and r.attempts == 1
    assert "Nothing was saved" in r.error_message and r.error_type == "SuspectDataError"
    assert count(seeded, Product) == 21
    assert active_alert(seeded, "listing:MOCK-TEE-XXL") is not None  # not falsely resolved
    alert = active_alert(seeded, "automation:job_suspect:sync_catalog")
    assert alert.severity == "critical"


def test_empty_orders_when_orders_are_known_is_suspect(seeded):
    before = count(seeded, Order)
    use_empty_sp(seeded, "orders")
    r = seeded.runner.run("sync_orders")
    assert r.status == "suspect" and "already known" in r.error_message
    assert count(seeded, Order) == before


def test_empty_inventory_is_suspect_and_keeps_alerts(seeded):
    snaps = count(seeded, InventorySnapshot)
    use_empty_sp(seeded, "inventory")
    r = seeded.runner.run("sync_inventory")
    assert r.status == "suspect"
    assert count(seeded, InventorySnapshot) == snaps
    assert active_alert(seeded, "inventory:MOCK-BOTL-20") is not None


def test_empty_pricing_is_suspect(seeded):
    snaps = count(seeded, PriceSnapshot)
    use_empty_sp(seeded, "pricing")
    assert seeded.runner.run("sync_pricing").status == "suspect"
    assert count(seeded, PriceSnapshot) == snaps


@pytest.mark.parametrize("empty", ["campaigns", "metrics"])
def test_empty_ppc_is_suspect(seeded, empty):
    seeded.clients.ads_api = lambda: EmptyAds(seeded.settings.mock_seed, {empty})
    assert seeded.runner.run("sync_ppc").status == "suspect"
    assert count(seeded, PpcCampaign) == 6


class EmptyReader:
    """Live read path answering like a misconfigured account: valid pages with zero records."""

    def listings_page(self, token):
        return MappedPage(total_reported=0)

    def orders_page(self, after, before, token):
        return MappedPage()

    def inventory_page(self, token):
        return MappedPage()


def test_first_live_sync_returning_nothing_is_suspect(live_container):
    # Live jobs read through the paged, read-only SP-API reader (commit 3), not sp_api().
    live_container.clients.sp_api_reader = lambda: EmptyReader()
    for job in ("sync_catalog", "sync_orders", "sync_inventory"):
        r = live_container.runner.run(job)
        assert r.status == "suspect" and "first live sync" in r.error_message, job


def test_suspect_alert_resolves_after_a_good_run(seeded):
    real = seeded.clients.sp_api
    use_empty_sp(seeded, "inventory")
    seeded.runner.run("sync_inventory")
    assert active_alert(seeded, "automation:job_suspect:sync_inventory") is not None
    seeded.clients.sp_api = real
    assert seeded.runner.run("sync_inventory").status == "succeeded"
    assert active_alert(seeded, "automation:job_suspect:sync_inventory") is None


def test_scheduler_waits_an_interval_after_a_suspect_run(seeded):
    # Run history uses the real clock: make every seed run recent (the seeded template is made
    # once per session, possibly longer ago than the shortest job interval), then age only the
    # pricing runs instead of faking "now".
    with seeded.session_factory() as s:
        for run in s.scalars(select(JobRun)):
            run.started_at = utcnow()
        for run in s.scalars(select(JobRun).where(JobRun.job_name == "sync_pricing")):
            run.started_at = run.started_at - timedelta(hours=2)
        s.commit()
    use_empty_sp(seeded, "pricing")
    first = {r.job_name: r.status for r in run_due(seeded.runner)}
    assert first == {"sync_pricing": "suspect"}
    again = run_due(seeded.runner, now=utcnow() + timedelta(minutes=5))
    assert again == []  # not retried until its 60-minute interval has passed
    with seeded.session_factory() as s:
        statuses = [r.status for r in s.scalars(
            select(JobRun).where(JobRun.job_name == "sync_pricing")
            .order_by(JobRun.id.desc()).limit(1))]
    assert statuses == ["suspect"]


def test_api_reports_suspect_runs_as_not_successful(seeded):
    use_empty_sp(seeded, "catalog")
    with TestClient(create_app(seeded.settings, seeded)) as c:
        login(c, seeded, "admin")
        r = c.post("/api/jobs/sync_catalog/run")
        assert r.status_code == 502 and r.json()["status"] == "suspect"
        assert c.get("/api/overview").json()["failed_jobs_24h"] >= 1
