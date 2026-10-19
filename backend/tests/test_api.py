from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import login


def test_status_reports_mock_mode(client):
    r = client.get("/api/status")
    assert r.status_code == 200 and r.headers["X-Data-Mode"] == "mock"
    body = r.json()
    assert body["mode"] == "mock" and "MOCK MODE" in body["notice"]
    assert body["config"]["live_mutations_armed"] is False


def test_overview(client):
    o = client.get("/api/overview").json()
    assert o["sales_30d"]["orders"] > 0 and len(o["daily_sales"]) == 30
    assert o["account_health"]["status"] == "healthy"
    assert o["inventory_status"]["out_of_stock"] >= 1


def test_products_grouped_by_variation(client):
    groups = client.get("/api/products").json()
    yoga = next(g for g in groups if g["parent"] and g["parent"]["sku"] == "MOCK-YOGA")
    assert [c["size"] for c in yoga["children"]] == ["Large", "Medium", "Small"]
    assert any(g["parent"] is None for g in groups)


def test_read_endpoints(client):
    orders = client.get("/api/orders?limit=5").json()
    assert len(orders) == 5 and orders[0]["items"]
    assert client.get("/api/orders?sku=MOCK-YOGA-S&limit=3").json()[0]["items"][0]["sku"] == \
        "MOCK-YOGA-S"
    assert len(client.get("/api/inventory").json()) == 17
    pricing = client.get("/api/pricing").json()
    assert all(p["data_source"] == "mock" for p in pricing)
    ppc = client.get("/api/ppc").json()
    assert len(ppc["campaigns"]) == 6 and ppc["totals"]["acos"] is not None
    assert client.get("/api/account-health").json()["latest"]["data_source"] == "mock"


def test_alert_acknowledge(client):
    alerts = client.get("/api/alerts").json()
    assert alerts
    a = client.post(f"/api/alerts/{alerts[0]['id']}/acknowledge").json()
    assert a["status"] == "acknowledged"
    assert client.post("/api/alerts/999999/acknowledge").status_code == 404


def test_alert_counts_are_consistent_across_endpoints(client):
    def counts():
        return (client.get("/api/status").json()["alerts"],
                client.get("/api/overview").json()["alerts"],
                len(client.get("/api/alerts").json()))

    status, overview, listed = counts()
    assert status == overview
    assert status["active"] == listed == sum(status["active_by_severity"].values())
    assert status["unacknowledged"] == status["active"]  # nothing acknowledged yet

    open_id = next(a["id"] for a in client.get("/api/alerts").json() if a["status"] == "open")
    client.post(f"/api/alerts/{open_id}/acknowledge")
    after, after_overview, listed_after = counts()
    assert after == after_overview
    assert after["active"] == status["active"] == listed_after  # still shown on Alerts tab
    assert after["unacknowledged"] == status["unacknowledged"] - 1


def test_jobs_endpoints(client):
    jobs = client.get("/api/jobs").json()
    assert {j["name"] for j in jobs} >= {"sync_orders", "sync_ppc"}
    r = client.post("/api/jobs/sync_inventory/run")
    assert r.status_code == 200 and r.json()["status"] == "succeeded"
    assert client.post("/api/jobs/nope/run").status_code == 404
    assert client.get("/api/jobs/runs?job_name=sync_inventory").json()[0]["trigger"] == "api"


def test_price_change_endpoint(client):
    r = client.post("/api/pricing/MOCK-TEE-M/price-change",
                    json={"new_price": 25.99, "reason": "test dry run"})
    assert r.status_code == 200 and r.json()["outcome"] == "proposed"
    r = client.post("/api/pricing/MOCK-TEE-M/price-change",
                    json={"new_price": 99.0, "reason": "too high", "dry_run": False})
    assert r.status_code == 422 and r.json()["error"] == "validation_failed"
    r = client.post("/api/pricing/NOPE/price-change", json={"new_price": 9.0, "reason": "xyz"})
    assert r.status_code == 404
    audit = client.get("/api/audit").json()
    assert [a["outcome"] for a in audit[:2]] == ["rejected", "proposed"]


def test_live_app_shows_no_fabricated_data_and_blocks_writes(live_container):
    with TestClient(create_app(live_container.settings, live_container)) as c:
        login(c, live_container, "admin")
        assert c.get("/api/status").json()["mode"] == "live"
        assert c.get("/api/orders").json() == []
        assert c.get("/api/inventory").json() == []
        r = c.post("/api/jobs/sync_orders/run")
        assert r.status_code == 502 and r.json()["status"] == "failed"
        r = c.post("/api/pricing/ANY/price-change",
                   json={"new_price": 9.0, "reason": "xyz", "dry_run": False})
        assert r.status_code == 404  # no live products exist; nothing to change
