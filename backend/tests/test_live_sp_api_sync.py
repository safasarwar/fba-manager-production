"""Live SP-API sync jobs end to end: job runner -> live job -> SpApiReader -> HTTP core -> mapping
-> database, against a scripted fake Amazon (httpx.MockTransport). No network, fake credentials.
"""

from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import func, select

from app.container import build_container
from app.db import utcnow
from app.integrations.sp_api.http import SharedRateLimiter, build_sp_api_http_client
from app.integrations.sp_api.reader import ORDERS_INCLUDED_DATA, SpApiReader
from app.jobs import live_sp_api
from app.models import (
    Alert,
    InventoryDetail,
    InventorySnapshot,
    JobRun,
    Order,
    OrderItem,
    Product,
    SyncState,
)
from app.services.inventory import compute_replenishment
from app.services.reporting import order_summary, overview
from tests.conftest import make_settings

US = "ATVPDKIKX0DER"
SELLER = "A1FAKESELLER00"
FAKE_CREDS = dict(sp_api_lwa_client_id="amzn1.application-oa2-client.FAKE",
                  sp_api_lwa_client_secret="amzn1.oa2-cs.v1.FAKE-NOT-REAL",
                  sp_api_refresh_token="Atzr|FAKE-NOT-REAL", sp_api_seller_id=SELLER)


class FakeTime:
    def __init__(self):
        self.now = 1000.0

    def clock(self):
        return self.now

    def sleep(self, s):
        self.now += s


class FakeAmazon:
    """Scripted SP-API. Each endpoint maps a page token (None = first page) to a response, or
    to a list of responses consumed one per request (the last one repeats)."""

    def __init__(self):
        self.pages = {"orders": {}, "listings": {}, "inventory": {}}
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.amazon.com":
            return httpx.Response(200, json={"access_token": "Atza|FAKE", "token_type": "bearer",
                                             "expires_in": 3600})
        self.requests.append(request)
        q = parse_qs(urlparse(str(request.url)).query)
        if request.url.path.startswith("/orders/"):
            kind, token = "orders", q.get("paginationToken", [None])[0]
        elif request.url.path.startswith("/listings/"):
            kind, token = "listings", q.get("pageToken", [None])[0]
        else:
            kind, token = "inventory", q.get("nextToken", [None])[0]
        script = self.pages[kind].get(token)
        if script is None:
            return httpx.Response(400, json={"errors": [{"code": "InvalidInput",
                                                         "message": "Invalid pagination token"}]})
        if isinstance(script, list):
            return script.pop(0) if len(script) > 1 else script[0]
        return script

    def calls(self, kind: str) -> list[dict]:
        prefix = {"orders": "/orders/", "listings": "/listings/", "inventory": "/fba/"}[kind]
        return [parse_qs(urlparse(str(r.url)).query) for r in self.requests
                if r.url.path.startswith(prefix)]


def ok(body: dict) -> httpx.Response:
    return httpx.Response(200, json=body)


def order(oid, status="SHIPPED", updated="2026-10-20T10:00:00Z", total="10.00", currency="USD",
          sku="SYN-A", qty=1, price="10.00"):
    o = {"orderId": oid, "createdTime": "2026-10-19T10:00:00Z", "lastUpdatedTime": updated,
         "salesChannel": {"channelName": "AMAZON", "marketplaceId": US},
         "fulfillment": {"fulfillmentStatus": status, "fulfilledBy": "AMAZON"},
         "orderItems": [{"orderItemId": f"{oid}-1", "quantityOrdered": qty,
                         "product": {"sellerSku": sku,
                                     "price": {"unitPrice": {"amount": price,
                                                             "currencyCode": currency}}}}]}
    if total is not None:
        o["proceeds"] = {"grandTotal": {"amount": total, "currencyCode": currency}}
    return o


def orders_page(orders, next_token=None):
    body = {"orders": orders}
    if next_token:
        body["pagination"] = {"nextToken": next_token}
    return ok(body)


@pytest.fixture
def live(tmp_path):
    """A live-mode container wired to the scripted fake Amazon."""
    s = make_settings(tmp_path, app_mode="live", job_retry_base_seconds=0, **FAKE_CREDS)
    c = build_container(s, sleep=lambda _s: None)
    amazon, ft = FakeAmazon(), FakeTime()
    http = build_sp_api_http_client(s, limiter=SharedRateLimiter(c.session_factory, clock=ft.clock,
                                                                 sleep=ft.sleep),
                                    transport=httpx.MockTransport(amazon.handle),
                                    lwa_transport=httpx.MockTransport(amazon.handle),
                                    clock=ft.clock, sleep=ft.sleep, rng=lambda: 1.0)
    c.clients._reader = SpApiReader(http, s)
    c.amazon = amazon
    yield c
    c.engine.dispose()


def count(c, model, *where):
    with c.session_factory() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


def state(c) -> SyncState:
    with c.session_factory() as s:
        return s.get(SyncState, live_sp_api.ORDERS_KEY)


def order_row(c, oid) -> Order:
    with c.session_factory() as s:
        return s.scalar(select(Order).where(Order.amazon_order_id == oid))


# --- orders: normal flow ---------------------------------------------------------------------


def test_first_order_sync_pages_through_and_sets_watermark(live):
    live.amazon.pages["orders"] = {None: orders_page([order("999-1"), order("999-2")], "T2"),
                                   "T2": orders_page([order("999-3", total=None)])}
    r = live.runner.run("sync_orders")
    assert r.status == "succeeded" and r.result["complete"] and r.result["orders_in_window"] == 3
    st = state(live)
    assert st.watermark is not None and st.page_token is None and st.window_end is None
    row = order_row(live, "999-1")
    assert (row.status, row.order_total, row.currency, row.ship_state, row.data_source) == (
        "Shipped", 10.0, "USD", None, "live")
    assert order_row(live, "999-3").order_total is None   # unknown stays unknown, not 0
    # strictly read-only and never personal data
    assert {req.method for req in live.amazon.requests} == {"GET"}
    for params in live.amazon.calls("orders"):
        assert params["includedData"] == [ORDERS_INCLUDED_DATA]
        assert "BUYER" not in ORDERS_INCLUDED_DATA and "RECIPIENT" not in ORDERS_INCLUDED_DATA


def test_next_window_overlaps_and_updates_without_duplicates(live):
    live.amazon.pages["orders"] = {None: orders_page([order("999-1", status="UNSHIPPED")])}
    live.runner.run("sync_orders")
    watermark = state(live).watermark
    live.amazon.pages["orders"] = {None: orders_page([order("999-1", status="SHIPPED"),
                                                      order("999-2")])}
    r = live.runner.run("sync_orders")
    assert r.status == "succeeded" and (r.result["created"], r.result["updated"]) == (1, 1)
    second_window_start = live.amazon.calls("orders")[-1]["lastUpdatedAfter"][0]
    expected = (watermark - live_sp_api.ORDER_WINDOW_OVERLAP).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert second_window_start == expected
    assert count(live, Order) == 2 and order_row(live, "999-1").status == "Shipped"


def test_same_order_on_two_pages_keeps_one_row_with_latest_state(live):
    live.amazon.pages["orders"] = {
        None: orders_page([order("999-1", status="UNSHIPPED")], "T2"),
        "T2": orders_page([order("999-1", status="SHIPPED", qty=2, price="5.00", total="10.00")])}
    assert live.runner.run("sync_orders").status == "succeeded"
    assert count(live, Order) == 1 and count(live, OrderItem) == 1
    row = order_row(live, "999-1")
    assert row.status == "Shipped" and row.items[0].quantity == 2 and row.items[0].item_price == 10.0


# --- orders: interruption and recovery -------------------------------------------------------


def test_interrupted_pagination_resumes_from_checkpoint(live):
    live.amazon.pages["orders"] = {None: orders_page([order("999-1")], "T2"),
                                   "T2": [httpx.Response(503)]}
    r = live.runner.run("sync_orders")
    assert r.status == "failed" and r.attempts == 1        # client retried; runner did not
    st = state(live)
    assert st.page_token == "T2" and st.watermark is None   # checkpoint = last saved page
    assert count(live, Order) == 1

    live.amazon.pages["orders"]["T2"] = orders_page([order("999-2")])
    before = len(live.amazon.calls("orders"))
    r2 = live.runner.run("sync_orders")
    assert r2.status == "succeeded"
    resumed = live.amazon.calls("orders")[before:]
    assert [p.get("paginationToken") for p in resumed] == [["T2"]]  # resumed, page 1 not re-read
    assert count(live, Order) == 2 and state(live).watermark is not None


def test_database_failure_never_advances_checkpoint_past_unsaved_data(live, monkeypatch):
    live.amazon.pages["orders"] = {None: orders_page([order("999-1")], "T2"),
                                   "T2": orders_page([order("999-2")], "T3"),
                                   "T3": orders_page([order("999-3")])}
    real_save, calls = live_sp_api._save_orders, []

    def flaky_save(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("simulated disk I/O error")
        return real_save(*a, **k)

    monkeypatch.setattr(live_sp_api, "_save_orders", flaky_save)
    r = live.runner.run("sync_orders")
    assert r.status == "failed" and "disk I/O" in r.error_message
    assert count(live, Order) == 1                       # page 2 rolled back
    assert state(live).page_token == "T2"                # still points at the unsaved page

    monkeypatch.setattr(live_sp_api, "_save_orders", real_save)
    before = len(live.amazon.calls("orders"))
    assert live.runner.run("sync_orders").status == "succeeded"
    resumed = live.amazon.calls("orders")[before:]
    assert [p.get("paginationToken") for p in resumed] == [["T2"], ["T3"]]  # from the unsaved page
    assert count(live, Order) == 3


def test_rate_limit_pauses_as_partial_without_job_level_retry(live):
    live.amazon.pages["orders"] = {None: orders_page([order("999-1")], "T2"),
                                   "T2": [httpx.Response(429)]}
    r = live.runner.run("sync_orders")
    assert r.status == "partial" and r.attempts == 1 and not r.ok
    assert r.result["pages_this_run"] == 1 and r.result["complete"] is False
    t2_requests = [p for p in live.amazon.calls("orders") if p.get("paginationToken") == ["T2"]]
    assert len(t2_requests) == 1     # one 429, then the wait budget stops the run immediately
    assert state(live).page_token == "T2" and count(live, Order) == 1
    with live.session_factory() as s:
        assert s.scalar(select(JobRun.status).order_by(JobRun.id.desc()).limit(1)) == "partial"


def test_persistent_server_errors_are_bounded_across_client_and_runner(live):
    live.amazon.pages["orders"] = {None: [httpx.Response(503)]}
    r = live.runner.run("sync_orders")
    assert r.status == "failed" and r.attempts == 1
    assert len(live.amazon.calls("orders")) == live.settings.sp_api_max_retries + 1  # not x3


def test_expired_pagination_token_restarts_the_window_idempotently(live):
    live.amazon.pages["orders"] = {None: orders_page([order("999-1")], "OLD"),
                                   "OLD": [httpx.Response(503)]}
    live.runner.run("sync_orders")                    # leaves checkpoint at "OLD"
    assert state(live).page_token == "OLD"
    live.amazon.pages["orders"] = {None: orders_page([order("999-1"), order("999-2")])}  # OLD -> 400
    r = live.runner.run("sync_orders")
    assert r.status == "succeeded" and r.result["restarts_this_run"] == 1
    assert "paginationToken" not in live.amazon.calls("orders")[-1]
    assert count(live, Order) == 2                    # page 1 re-read without duplicates


def test_tokens_older_than_23_hours_are_not_used(live):
    live.amazon.pages["orders"] = {None: orders_page([order("999-1")], "T2"),
                                   "T2": [httpx.Response(503)]}
    live.runner.run("sync_orders")
    with live.session_factory() as s:
        st = s.get(SyncState, live_sp_api.ORDERS_KEY)
        st.token_saved_at = utcnow() - timedelta(hours=24)
        s.commit()
    live.amazon.pages["orders"] = {None: orders_page([order("999-1")])}
    assert live.runner.run("sync_orders").status == "succeeded"
    assert "paginationToken" not in live.amazon.calls("orders")[-1]


def test_pagination_loop_is_suspect_and_keeps_saved_pages(live):
    live.amazon.pages["orders"] = {None: orders_page([order("999-1")], "T2"),
                                   "T2": orders_page([order("999-2")], "T2")}
    r = live.runner.run("sync_orders")
    assert r.status == "suspect" and "loop" in r.error_message
    assert count(live, Order) == 1 and state(live).page_token == "T2"


# --- orders: bad data --------------------------------------------------------------------------


def test_malformed_record_makes_sync_suspect_and_saves_nothing_from_that_page(live):
    bad = order("999-BAD")
    del bad["orderItems"][0]["product"]["sellerSku"]
    live.amazon.pages["orders"] = {None: orders_page([order("999-1")], "T2"),
                                   "T2": orders_page([order("999-2"), bad])}
    r = live.runner.run("sync_orders")
    assert r.status == "suspect" and "999-BAD" in r.error_message
    assert count(live, Order) == 1                     # 999-2 not saved either
    assert state(live).watermark is None               # never "complete"
    assert count(live, Alert, Alert.dedupe_key == "automation:job_suspect:sync_orders") == 1


@pytest.mark.parametrize("where", ["total", "line"])
def test_non_usd_amounts_are_rejected_not_treated_as_usd(live, where):
    eur = order("999-EUR", currency="EUR") if where == "total" else order("999-EUR")
    if where == "line":
        eur["orderItems"][0]["product"]["price"]["unitPrice"]["currencyCode"] = "EUR"
    live.amazon.pages["orders"] = {None: orders_page([order("999-1"), eur])}
    r = live.runner.run("sync_orders")
    assert r.status == "suspect" and "EUR" in r.error_message and "not USD" in r.error_message
    assert count(live, Order) == 0


def test_first_live_order_sync_with_no_orders_is_suspect(live):
    live.amazon.pages["orders"] = {None: orders_page([])}
    r = live.runner.run("sync_orders")
    assert r.status == "suspect" and "first live sync" in r.error_message
    assert state(live).watermark is None


# --- order totals are not revenue ------------------------------------------------------------


def test_live_order_totals_are_not_reported_as_revenue(live):
    live.amazon.pages["orders"] = {None: orders_page([
        order("999-1", updated=utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")),
        order("999-2", total=None)])}
    live.runner.run("sync_orders")
    with live.session_factory() as s:
        summary = order_summary(s, 30, live=True)
        ov = overview(s, live.settings)
    assert summary["revenue"] is None and summary["order_total"] == 10.0
    assert summary["orders_without_total"] == 1 and "not confirmed" in summary["order_total_note"]
    assert all(d["revenue"] is None for d in summary["daily"])
    assert ov["sales_30d"]["revenue"] is None and ov["tacos_30d"] is None


# --- listings snapshot -----------------------------------------------------------------------


def listing(sku, status=("BUYABLE",), price="20.00", parent=None, children=None, size=None,
            updated="2026-10-20T00:00:00Z", currency="USD"):
    item = {"sku": sku, "summaries": [{"marketplaceId": US, "asin": f"B0{sku[-8:]:>8}",
                                       "productType": "SHIRT", "status": list(status),
                                       "itemName": f"Synthetic {sku}",
                                       "createdDate": "2026-01-01T00:00:00Z",
                                       "lastUpdatedDate": updated}],
            "offers": [{"marketplaceId": US, "offerType": "B2C",
                        "price": {"amount": price, "currencyCode": currency}}]}
    rel = {"type": "VARIATION", "variationTheme": {"attributes": ["size"], "theme": "SIZE"}}
    if parent:
        rel["parentSkus"] = [parent]
    if children:
        rel["childSkus"] = children
    if parent or children:
        item["relationships"] = [{"marketplaceId": US, "relationships": [rel]}]
    if size:
        item["attributes"] = {"size": [{"value": size, "marketplace_id": US}]}
    return item


def listings_page(items, total, next_token=None):
    body = {"numberOfResults": total, "items": items}
    if next_token:
        body["pagination"] = {"nextToken": next_token}
    return ok(body)


def test_listing_snapshot_saves_all_pages_atomically(live):
    live.amazon.pages["listings"] = {
        None: listings_page([listing("SYN-TEE", status=("DISCOVERABLE",), children=["SYN-TEE-S"])],
                            3, "L2"),
        "L2": listings_page([listing("SYN-TEE-S", parent="SYN-TEE", size="Small"),
                             listing("SYN-MUG", status=("NEW_STATUS",))], 3)}
    r = live.runner.run("sync_catalog")
    assert r.status == "succeeded" and r.result["items"] == 3
    with live.session_factory() as s:
        p = {x.sku: x for x in s.scalars(select(Product))}
    assert p["SYN-TEE"].is_parent and p["SYN-TEE-S"].parent_sku == "SYN-TEE"
    assert p["SYN-TEE-S"].size == "Small" and p["SYN-TEE-S"].current_price == 20.0
    assert p["SYN-MUG"].status == "unknown" and p["SYN-TEE-S"].unit_cost is None
    assert count(live, Alert, Alert.dedupe_key == "listing:SYN-MUG") == 1


def test_interrupted_listing_snapshot_saves_nothing(live):
    live.amazon.pages["listings"] = {None: listings_page([listing("SYN-A")], 2, "L2"),
                                     "L2": [httpx.Response(503)]}
    r = live.runner.run("sync_catalog")
    assert r.status == "failed" and count(live, Product) == 0


def test_listing_count_mismatch_is_suspect(live):
    live.amazon.pages["listings"] = {None: listings_page([listing("SYN-A")], 5)}
    r = live.runner.run("sync_catalog")
    assert r.status == "suspect" and "reported 5" in r.error_message and count(live, Product) == 0


def test_catalog_over_documented_limit_is_suspect(live):
    live.amazon.pages["listings"] = {None: listings_page([listing("SYN-A")], 1500)}
    r = live.runner.run("sync_catalog")
    assert r.status == "suspect" and "1000" in r.error_message and count(live, Product) == 0


def test_sku_repeated_across_listing_pages_keeps_newest(live):
    live.amazon.pages["listings"] = {
        None: listings_page([listing("SYN-A", price="10.00", updated="2026-10-01T00:00:00Z")], 1, "L2"),
        "L2": listings_page([listing("SYN-A", price="12.00", updated="2026-10-02T00:00:00Z")], 1)}
    assert live.runner.run("sync_catalog").status == "succeeded"
    with live.session_factory() as s:
        assert s.scalar(select(Product.current_price)) == 12.0
    assert count(live, Product) == 1


def test_non_usd_listing_price_is_rejected(live):
    live.amazon.pages["listings"] = {None: listings_page([listing("SYN-A", currency="CAD")], 1)}
    r = live.runner.run("sync_catalog")
    assert r.status == "suspect" and "CAD" in r.error_message and count(live, Product) == 0


# --- FBA inventory snapshot ------------------------------------------------------------------


def inv(sku, fulfillable=10, working=5, shipped=7, receiving=3):
    details = {"inboundWorkingQuantity": working, "inboundShippedQuantity": shipped,
               "inboundReceivingQuantity": receiving,
               "reservedQuantity": {"totalReservedQuantity": 1}}
    if fulfillable is not None:
        details["fulfillableQuantity"] = fulfillable
    return {"sellerSku": sku, "totalQuantity": 26, "inventoryDetails": details}


def inv_page(items, next_token=None):
    body = {"payload": {"inventorySummaries": items}}
    if next_token:
        body["pagination"] = {"nextToken": next_token}
    return ok(body)


def seed_products(c, *skus):
    with c.session_factory() as s:
        for sku in skus:
            s.add(Product(sku=sku, is_parent=False, status="active", data_source="live"))
        s.commit()


def test_inventory_keeps_components_and_labels_estimated_inbound(live):
    seed_products(live, "SYN-A", "SYN-B")
    live.amazon.pages["inventory"] = {None: inv_page([inv("SYN-A")], "I2"),
                                      "I2": inv_page([inv("SYN-B", fulfillable=None,
                                                          receiving=None)])}
    r = live.runner.run("sync_inventory")
    assert r.status == "succeeded" and r.result["skus"] == 2
    with live.session_factory() as s:
        snaps = {x.sku: x for x in s.scalars(select(InventorySnapshot))}
        detail = s.get(InventoryDetail, snaps["SYN-A"].id)
        recs = {x.sku: x for x in compute_replenishment(s, live.settings)}
    a = snaps["SYN-A"]
    assert (a.fulfillable, a.inbound) == (10, 10)          # inbound = shipped 7 + receiving 3
    assert (detail.inbound_working, detail.inbound_shipped, detail.inbound_receiving) == (5, 7, 3)
    assert recs["SYN-A"].fulfillable == 10                 # inbound never added to stock
    assert recs["SYN-A"].inbound_basis == "estimated_shipped_plus_receiving"
    b = snaps["SYN-B"]
    assert b.fulfillable is None and b.inbound is None     # unknown stays unknown
    assert recs["SYN-B"].status == "unknown" and recs["SYN-B"].recommended_order_qty is None


def test_days_of_cover_uses_fulfillable_only(live):
    seed_products(live, "SYN-A")
    with live.session_factory() as s:
        s.add(Order(amazon_order_id="999-V", purchase_date=utcnow() - timedelta(days=1),
                    status="Shipped", data_source="live",
                    items=[OrderItem(sku="SYN-A", quantity=30, item_price=None)]))
        s.commit()
    live.amazon.pages["inventory"] = {None: inv_page([inv("SYN-A", fulfillable=10, shipped=500,
                                                          receiving=500)])}
    live.runner.run("sync_inventory")
    with live.session_factory() as s:
        (rec,) = compute_replenishment(s, live.settings)
    assert rec.daily_velocity == 1.0 and rec.days_of_cover == 10.0 and rec.status == "critical"


def test_inventory_sku_on_two_pages_is_suspect_and_saves_nothing(live):
    seed_products(live, "SYN-A")
    live.amazon.pages["inventory"] = {None: inv_page([inv("SYN-A")], "I2"),
                                      "I2": inv_page([inv("SYN-A")])}
    r = live.runner.run("sync_inventory")
    assert r.status == "suspect" and count(live, InventorySnapshot) == 0


def test_interrupted_inventory_snapshot_saves_nothing(live):
    seed_products(live, "SYN-A")
    live.amazon.pages["inventory"] = {None: inv_page([inv("SYN-A")], "I2"),
                                      "I2": [httpx.Response(500)]}
    r = live.runner.run("sync_inventory")
    assert r.status == "failed" and count(live, InventorySnapshot) == 0


# --- scope ------------------------------------------------------------------------------------


@pytest.mark.parametrize("job", ["sync_pricing", "check_account_health"])
def test_pricing_and_account_health_stay_disabled_in_live_mode(live, job):
    r = live.runner.run(job)
    assert r.status == "failed" and r.error_type == "LiveIntegrationNotImplemented"
    assert live.amazon.requests == []


def test_mock_mode_never_builds_the_live_reader(container):
    with pytest.raises(RuntimeError, match="live-only"):
        container.clients.sp_api_reader()
