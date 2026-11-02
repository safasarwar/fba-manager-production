"""Agent Central read-only REST adapter: job runner -> live Agent Central job -> reader -> HTTP
core -> mapping -> database, against a LOCAL fake (httpx.MockTransport). No network, no real key.

The fake reproduces the shapes of docs/vendor/agent-central/openapi-v1.json (the {data, meta}
envelope, ResponseMeta, ErrorEnvelope, nullable row fields); test_fakes_follow_the_spec checks
every fake row and the adapter's endpoints against that file. Passing these tests shows the
adapter follows the reviewed document - NOT that it works against the live service.

Test plan: docs/AGENT_CENTRAL_ADAPTER.md §8.4 (cases #1-#25 are marked below).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.container import build_container
from app.db import utcnow
from app.health_gate import evaluate_safely
from app.integrations.agent_central import http as ac_http
from app.integrations.agent_central import reader as ac_reader
from app.integrations.agent_central.http import (
    ENDPOINTS,
    AgentCentralAuthError,
    AgentCentralConnectionRequired,
    AgentCentralDomainNotEnabled,
    AgentCentralForbidden,
    AgentCentralHttpClient,
    AgentCentralMalformedResponse,
    AgentCentralRateLimited,
    AgentCentralReadOnlyViolation,
    AgentCentralRequestError,
    AgentCentralUnavailable,
    AgentCentralUnexpectedError,
    build_agent_central_http_client,
)
from app.integrations.agent_central.mapping import summarize_offers
from app.integrations.agent_central.reader import (
    AgentCentralAdvertisingApi,
    AgentCentralKeyUnverified,
    AgentCentralReader,
    AgentCentralSellingPartnerApi,
    check_account,
)
from app.integrations.base import (
    MUTATING_METHODS,
    IntegrationNotConfigured,
    ProviderCapabilityUnsupported,
)
from app.integrations.sp_api.http import SharedRateLimiter
from app.jobs import live_agent_central as jobs
from app.main import create_app
from app.models import (
    AccountHealthSnapshot,
    Alert,
    ApiRateLimit,
    AuditLog,
    InventoryDetail,
    InventorySnapshot,
    JobRun,
    Order,
    OrderItem,
    PriceSnapshot,
    Product,
)
from app.redaction import redact
from app.services import pricing
from app.services.freshness import data_freshness
from tests.conftest import login, make_settings

# The current public contract (2026-10-31). The superseded 2026-10-30 file is kept as evidence.
SPEC = Path(__file__).resolve().parents[2] / "docs" / "vendor" / "agent-central" / \
    "openapi-v1-2026-10-31.json"
US = "ATVPDKIKX0DER"
FAKE_KEY = "ac_live_FAKE-NOT-REAL-test-key-0000"   # test fixture, never a real credential
# Values in the fake /v1/account that must never leak (key_prefix is part of the secret).
FAKE_KEY_PREFIX, FAKE_TENANT, FAKE_CONNECTION = "kp-FAKE-PREFIX-7731", "tenant-fake-4410", \
    "conn-fake-9902"
DROP = object()   # account(**{"field": DROP}) removes a field
TODAY = utcnow().date()


# --- the fake --------------------------------------------------------------------------------


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.slept: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.slept.append(s)
        self.now += s


def meta(endpoint: str, *, pagination: dict | None = None, **extra) -> dict:
    m = {"version": "v1", "endpoint": endpoint, "generated_at": utcnow().isoformat(),
         "marketplace_id": US, "filters": {}, "warnings": []}
    if pagination is not None:
        m["pagination"] = pagination
    m.update(extra)
    return m


def ok(endpoint: str, data, *, next_offset=None, more=False, pagination=True, **extra):
    pag = {"limit": 1000, "offset": 0, "next_offset": next_offset,
           "more_rows_possible": more} if pagination else None
    return httpx.Response(200, json={"data": data, "meta": meta(endpoint, pagination=pag,
                                                                **extra)})


def err(status: int, code: str, message: str = "error", headers=None):
    return httpx.Response(status, headers=headers,
                          json={"error": {"code": code, "message": message}})


def account(**overrides) -> dict:
    """A valid, write-free /v1/account `data` in the 2026-10-31 shape (every required field).
    Overrides use dotted paths for nested fields: account(**{"tool_access.basis": "x"})."""
    data = {"api_version": "v1", "tenant_id": FAKE_TENANT, "key_prefix": FAKE_KEY_PREFIX,
            "key_scope": "marketplace", "status": "active", "marketplace_id": US,
            "connection_id": FAKE_CONNECTION, "reporting_time_zone": None,
            "enabled_domains": ["inventory", "finance"], "permissions": [],
            "permissions_semantics": "special_capabilities_not_general_write_scope",
            "tool_access": {"basis": "key_configuration", "amazon_writes_enabled": False,
                            "enabled_write_tools": [], "enabled_state_side_effect_tools": []},
            "ads_profile_ids": [], "max_exposure_lookback_days": 90,
            "connections": {"amazon_ads": {"connected": False, "connected_at": None},
                            "seller_central": {"connected": True,
                                               "connected_at": "2026-10-01T00:00:00Z"}}}
    for path, value in overrides.items():
        *parents, leaf = path.split(".")
        node = data
        for name in parents:
            node = node[name]
        if value is DROP:
            node.pop(leaf, None)
        else:
            node[leaf] = value
    return data


def listing(sku, asin="B0FAKE0001", **kw):
    row = {"sku": sku, "asin": asin, "item_name": f"Item {sku}", "price": 19.99, "quantity": 5,
           "fulfillment_channel": "AMAZON_NA", "snapshot_date": TODAY.isoformat()}
    row.update(kw)
    return row


def inventory_row(sku, **kw):
    row = {"sku": sku, "asin": "B0FAKE0001", "fnsku": "X00FAKE", "condition": "NewItem",
           "fulfillable_quantity": 40, "inbound_working_quantity": 5,
           "inbound_shipped_quantity": 10, "inbound_receiving_quantity": 2,
           "reserved_quantity": 3, "snapshot_date": TODAY.isoformat()}
    row.update(kw)
    return row


def order_row(oid, day=None, status="Shipped", channel="Amazon.com", total=25.5, **kw):
    day = day or TODAY - timedelta(days=2)
    row = {"order_id": oid, "purchase_date": f"{day.isoformat()}T10:00:00Z",
           "order_status": status, "fulfillment_channel": "AFN", "sales_channel": channel,
           "order_total_amount": total, "order_total_currency": "USD",
           "number_of_items_shipped": 1, "number_of_items_unshipped": 0}
    row.update(kw)
    return row


def item_row(oid, sku="SKU-A", qty=1, day=None, **kw):
    day = day or TODAY - timedelta(days=2)
    row = {"order_item_id": f"{oid}-1", "order_id": oid, "asin": "B0FAKE0001",
           "seller_sku": sku, "title": "Item", "quantity_ordered": qty, "quantity_shipped": qty,
           "item_price_amount": 25.5, "item_price_currency": "USD", "item_tax_amount": 0,
           "shipping_price_amount": 0, "shipping_tax_amount": 0,
           "promotion_discount_amount": 0, "is_gift": False, "condition_id": "New",
           "purchase_date": day.isoformat()}
    row.update(kw)
    return row


def offer(asin, *, yours=False, winner=False, price=20.0, landed=None, count=3, **kw):
    row = {"asin": asin, "status": "Success", "offer_index": 0, "seller_id": "AFAKESELLER",
           "condition": "New", "fulfillment": "AFN", "listing_price": price,
           "shipping_price": 0.0, "landed_price": price if landed is None else landed,
           "currency_code": "USD", "is_yours": yours, "buy_box_winner": winner,
           "buy_box_eligible": True, "total_offer_count": count}
    row.update(kw)
    return row


class FakeAgentCentral:
    """Scripted REST API. routes: path -> callable(params) | Response | list[Response] (consumed
    one per request; the last one repeats)."""

    def __init__(self):
        self.routes: dict = {"/v1/account": ok("/v1/account", account(), pagination=False)}
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get(request.url.path)
        if route is None:
            return err(404, "not_found")
        if callable(route):
            return route(self.params(request))
        if isinstance(route, list):
            return route.pop(0) if len(route) > 1 else route[0]
        return route

    @staticmethod
    def params(request: httpx.Request) -> dict:
        return {k: v[0] for k, v in parse_qs(urlparse(str(request.url)).query).items()}

    def calls(self, path: str) -> list[dict]:
        return [self.params(r) for r in self.requests if r.url.path == path]

    def data_calls(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path != "/v1/account"]


def make_reader(c, fake, ft, **http_kwargs):
    http = build_agent_central_http_client(
        c.settings, limiter=SharedRateLimiter(c.session_factory, scope="agent_central",
                                              clock=ft.clock, sleep=ft.sleep),
        transport=httpx.MockTransport(fake.handle), sleep=ft.sleep, clock=ft.clock,
        rng=lambda: 1.0, **http_kwargs)
    return AgentCentralReader(http, c.settings, clock=ft.clock)


def ac_settings(tmp_path, **kw):
    return make_settings(tmp_path, app_mode="live", amazon_provider="agent_central",
                         agent_central_api_key=FAKE_KEY, **kw)


@pytest.fixture
def ac(tmp_path):
    """A live Agent Central container whose reader talks to the fake (a valid, write-free
    key by default; tests change the fake /v1/account to exercise refusals)."""
    c = build_container(ac_settings(tmp_path), sleep=lambda _s: None)
    c.fake, c.ft = FakeAgentCentral(), FakeTime()
    c.clients._ac_reader = make_reader(c, c.fake, c.ft)
    yield c
    c.engine.dispose()


def count(c, model, *where):
    with c.session_factory() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


def add_products(c, *skus, asin_prefix="B0FAKE"):
    with c.session_factory() as s:
        for i, sku in enumerate(skus):
            s.add(Product(sku=sku, asin=f"{asin_prefix}{i:04d}", title=sku, data_source="live"))
        s.commit()


def open_alert(c, key):
    with c.session_factory() as s:
        return s.scalar(select(Alert).where(Alert.dedupe_key == key,
                                            Alert.status.in_(("open", "acknowledged"))))


# --- the specification itself ------------------------------------------------------------------


def _spec():
    return json.loads(SPEC.read_text(encoding="utf-8"))


def _resolve(doc, node):
    while isinstance(node, dict) and "$ref" in node:
        target = doc
        for part in node["$ref"].lstrip("#/").split("/"):
            target = target[part]
        node = target
    return node


def _row_properties(doc, path) -> set[str]:
    resp = _resolve(doc, doc["paths"][path]["get"]["responses"]["200"])
    schema = _resolve(doc, resp["content"]["application/json"]["schema"])
    data = _resolve(doc, schema["properties"]["data"])
    if "items" in data:
        data = _resolve(doc, data["items"])
    return set(data["properties"])


def test_spec_file_is_the_reviewed_one():
    import hashlib
    assert hashlib.sha256(SPEC.read_bytes()).hexdigest() == (
        "528639f3cd54374ff57be1513f09acea2775b733b1f43a6ba0bd49b9293e7df0")
    old = SPEC.with_name("openapi-v1.json")   # the superseded version stays, unmodified
    assert hashlib.sha256(old.read_bytes()).hexdigest() == (
        "4c64cc691786c1931c9addbc56458c24b54ef36a48e5a19568775959f67e6c27")


def test_every_endpoint_and_parameter_is_documented():
    doc = _spec()
    for name, ep in ENDPOINTS.items():
        item = doc["paths"].get(ep.path)
        assert item is not None, f"{name}: {ep.path} is not in the specification"
        assert set(item) - {"parameters", "summary", "description"} == {"get"}, name
        params = {p["name"]: p for p in (_resolve(doc, x) for x in item["get"].get(
            "parameters", []))}
        assert ep.params <= set(params), f"{name}: undocumented {ep.params - set(params)}"
        assert ep.required == {n for n, p in params.items() if p.get("required")}, name
        if "limit" in ep.params:
            assert params["limit"]["schema"]["maximum"] == ac_http.LIMIT_MAX
            assert params["offset"]["schema"]["maximum"] == ac_http.OFFSET_MAX


def test_error_codes_and_meta_match_the_spec():
    doc = _spec()
    schemas = doc["components"]["schemas"]
    enum = schemas["ErrorEnvelope"]["properties"]["error"]["properties"]["code"]["enum"]
    assert set(enum) == ac_http.ERROR_CODES
    assert set(schemas["ResponseMeta"]["required"]) == set(ac_http.META_REQUIRED)
    assert doc["servers"][0]["url"] == ac_http.BASE_URL


FIELDS_READ = {  # every row field the mappers read, per endpoint
    "/v1/catalog/listings": {"sku", "asin", "item_name", "price", "quantity",
                             "fulfillment_channel", "snapshot_date"},
    "/v1/inventory": {"sku", "asin", "fnsku", "condition", "fulfillable_quantity",
                      "inbound_working_quantity", "inbound_shipped_quantity",
                      "inbound_receiving_quantity", "reserved_quantity", "snapshot_date"},
    "/v1/orders": {"order_id", "purchase_date", "order_status", "fulfillment_channel",
                   "sales_channel", "order_total_amount", "order_total_currency"},
    "/v1/order-items": {"order_item_id", "order_id", "seller_sku", "asin", "quantity_ordered",
                        "item_price_amount", "item_price_currency", "purchase_date"},
    "/v1/inventory/offer-listings": {"asin", "is_yours", "buy_box_winner", "listing_price",
                                     "landed_price", "currency_code", "total_offer_count"},
    "/v1/finance/product-fee-estimates": {
        "sku", "asin", "fnsku", "currency", "estimated_fee_total",
        "estimated_referral_fee_per_unit", "expected_fulfillment_fee_per_unit", "your_price",
        "sales_price", "snapshot_date"},
    "/v1/account": {"api_version", "tenant_id", "key_prefix", "key_scope", "status",
                    "marketplace_id", "connection_id", "reporting_time_zone", "enabled_domains",
                    "permissions", "permissions_semantics", "tool_access", "ads_profile_ids",
                    "max_exposure_lookback_days", "connections"},
}


def test_fields_read_and_fake_rows_exist_in_the_spec():
    doc = _spec()
    for path, fields in FIELDS_READ.items():
        assert fields <= _row_properties(doc, path), path
    fakes = {"/v1/catalog/listings": listing("S"), "/v1/inventory": inventory_row("S"),
             "/v1/orders": order_row("O"), "/v1/order-items": item_row("O"),
             "/v1/inventory/offer-listings": offer("B0"), "/v1/account": account()}
    for path, row in fakes.items():
        assert set(row) <= _row_properties(doc, path), f"fake for {path} invents fields"
    assert set(meta("/x", pagination={"limit": 1, "offset": 0, "next_offset": None,
                                      "more_rows_possible": False})) <= set(
        doc["components"]["schemas"]["ResponseMeta"]["properties"])


def test_no_account_health_endpoint_exists_in_the_spec():
    paths = [p.lower() for p in _spec()["paths"]]
    for word in ("account-health", "account_health", "seller-performance", "policy", "defect",
                 "/odr", "violation"):
        assert not [p for p in paths if word in p], word
    # the only "health" paths are FBA inventory health and an Ads brand read - not account
    # health (seller performance, ODR, policy compliance)
    assert sorted(p for p in paths if "health" in p) == ["/v1/ads/brand-health",
                                                          "/v1/inventory/health"]


# --- #1 success --------------------------------------------------------------------------------


def test_1_listings_sync_maps_documented_fields_and_keeps_times_apart(ac):
    old = (TODAY - timedelta(days=1)).isoformat()
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [
        listing("SKU-A", "B0A"), listing("SKU-B", "B0B", snapshot_date=old)])
    r = ac.runner.run("sync_catalog")
    assert r.status == "succeeded" and r.result["items"] == 2 and r.result["created"] == 2
    assert r.result["paging"] == {"pages": 1, "possibly_incomplete": False, "note": None}
    with ac.session_factory() as s:
        p = s.scalar(select(Product).where(Product.sku == "SKU-A"))
        assert (p.asin, p.title, p.status, p.data_source) == ("B0A", "Item SKU-A", "active", "live")
        assert p.current_price is None   # listing price has no currency: never stored
    src = r.result["source"]
    assert src == {"basis": "snapshot_date", "precision": "date", "oldest": old,
                   "newest": TODAY.isoformat(), "rows_without_date": 0, "note": None}
    assert r.result["retrieval"]["retrieved_at"] and r.result["retrieval"]["provider_generated_at"]
    assert {q["sort_by"] for q in ac.fake.calls("/v1/catalog/listings")} == {"sku"}
    assert {req.method for req in ac.fake.requests} == {"GET"}
    # the key check ran first, before any data request
    assert ac.fake.requests[0].url.path == "/v1/account"


def test_1_inventory_sync_keeps_unknown_quantities_unknown(ac):
    add_products(ac, "SKU-A")
    ac.fake.routes["/v1/inventory"] = ok("/v1/inventory", [inventory_row("SKU-A")])
    r = ac.runner.run("sync_inventory")
    assert r.status == "succeeded" and r.result["skus"] == 1
    with ac.session_factory() as s:
        snap = s.scalar(select(InventorySnapshot))
        detail = s.scalar(select(InventoryDetail))
    assert (snap.fulfillable, snap.inbound, snap.reserved, snap.unfulfillable) == (40, 12, 3, None)
    assert (detail.inbound_working, detail.researching, detail.total_quantity) == (5, None, None)
    assert "unfulfillable" in r.result["not_provided"]


def test_1_pricing_sync_derives_quotes_from_the_live_offers(ac):
    add_products(ac, "SKU-A", "SKU-B")
    def offers(params):
        if params["asin"] == "B0FAKE0000":   # we hold the Buy Box
            return ok("/v1/inventory/offer-listings", [
                offer("B0FAKE0000", yours=True, winner=True, price=19.99),
                offer("B0FAKE0000", price=21.0, landed=22.5)], pagination=False)
        return ok("/v1/inventory/offer-listings", [  # a competitor holds it
            offer("B0FAKE0001", yours=True, price=30.0),
            offer("B0FAKE0001", winner=True, price=27.0, landed=28.0)], pagination=False)
    ac.fake.routes["/v1/inventory/offer-listings"] = offers
    r = ac.runner.run("sync_pricing")
    assert r.status == "succeeded" and r.result["quotes"] == 2 and r.result["buy_box_lost"] == 1
    with ac.session_factory() as s:
        snaps = {x.sku: x for x in s.scalars(select(PriceSnapshot))}
        assert s.scalar(select(Product.current_price).where(Product.sku == "SKU-A")) == 19.99
    a, b = snaps["SKU-A"], snaps["SKU-B"]
    assert (a.our_price, a.buy_box_price, a.lowest_competitor_price, a.has_buy_box,
            a.offer_count) == (19.99, 19.99, 22.5, True, 3)
    assert (b.has_buy_box, b.buy_box_price, b.lowest_competitor_price) == (False, 28.0, 28.0)
    assert open_alert(ac, "pricing:buybox:SKU-B") is not None
    assert r.result["source"]["basis"] is None   # live read: no observation time at all
    for q in ac.fake.calls("/v1/inventory/offer-listings"):
        assert q == {"asin": q["asin"], "item_condition": "New", "customer_type": "Consumer"}


def test_1_fee_estimates_keep_exact_amounts_and_never_percentages(ac):
    ac.fake.routes["/v1/finance/product-fee-estimates"] = ok(
        "/v1/finance/product-fee-estimates", [{
            "sku": "SKU-A", "asin": "B0A", "fnsku": "X0", "currency": "USD",
            "estimated_fee_total": 8.27, "estimated_referral_fee_per_unit": 3.0,
            "expected_fulfillment_fee_per_unit": 5.27, "your_price": 19.99,
            "sales_price": 19.99, "snapshot_date": TODAY.isoformat()}])
    r = ac.clients.agent_central_reader().fee_estimates()
    fee = r.records[0]
    assert fee.referral_fee_per_unit == Decimal("3.0") and fee.currency == "USD"
    assert fee.fulfillment_fee_per_unit == Decimal("5.27")   # exact: no float rounding
    assert not any("pct" in f or "percent" in f for f in fee.__dataclass_fields__)
    assert ac.fake.calls("/v1/finance/product-fee-estimates")[0]["view"] == "current"


def test_1_fee_estimate_in_another_currency_is_rejected(ac):
    ac.fake.routes["/v1/finance/product-fee-estimates"] = ok(
        "/v1/finance/product-fee-estimates", [{"sku": "S", "currency": "EUR",
                                               "estimated_fee_total": 1.0}])
    r = ac.clients.agent_central_reader().fee_estimates()
    assert not r.records and "EUR is not USD" in r.rejected[0].reasons[0]


# --- #2 empty ----------------------------------------------------------------------------------


def test_2_empty_first_listings_sync_is_suspect(ac):
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [])
    r = ac.runner.run("sync_catalog")
    assert r.status == "suspect" and count(ac, Product) == 0


def test_2_empty_inventory_with_known_products_is_suspect(ac):
    add_products(ac, "SKU-A")
    ac.fake.routes["/v1/inventory"] = ok("/v1/inventory", [])
    r = ac.runner.run("sync_inventory")
    assert r.status == "suspect" and count(ac, InventorySnapshot) == 0


# --- #3-#7 pagination --------------------------------------------------------------------------


def _paged(rows_by_offset: dict[int, tuple[list, int | None, bool]], endpoint):
    def route(params):
        rows, nxt, more = rows_by_offset[int(params["offset"])]
        return ok(endpoint, rows, next_offset=nxt, more=more)
    return route


def test_3_next_offset_chain_reads_every_page_in_order(ac):
    ac.fake.routes["/v1/catalog/listings"] = _paged({
        0: ([listing("S1"), listing("S2")], 1000, True),
        1000: ([listing("S3")], 2000, True),
        2000: ([listing("S4")], None, False)}, "/v1/catalog/listings")
    r = ac.runner.run("sync_catalog")
    assert r.status == "succeeded" and r.result["items"] == 4 and r.result["pages"] == 3
    # offset paging is not snapshot-stable: a multi-page read is never presented as gap-free
    assert r.result["paging"]["possibly_incomplete"] is True
    assert "not snapshot-stable" in r.result["paging"]["note"]
    assert [q["offset"] for q in ac.fake.calls("/v1/catalog/listings")] == ["0", "1000", "2000"]
    assert {q["limit"] for q in ac.fake.calls("/v1/catalog/listings")} == {"1000"}


def test_4_more_rows_without_next_offset_is_partial_and_saves_nothing(ac):
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [listing("S1")],
                                                next_offset=None, more=True)
    r = ac.runner.run("sync_catalog")
    assert r.status == "partial" and r.result["complete"] is False and r.result["saved"] == 0
    assert "more rows" in r.result["incomplete_reason"] and count(ac, Product) == 0
    assert open_alert(ac, jobs.INCOMPLETE_ALERT + "listings") is not None


def test_5_offset_limit_is_never_exceeded(ac):
    ac.fake.routes["/v1/inventory"] = _paged({
        0: ([inventory_row("S1")], 10_000, True),          # the boundary itself is allowed
        10_000: ([inventory_row("S2")], 11_000, True)}, "/v1/inventory")
    add_products(ac, "S1")
    r = ac.runner.run("sync_inventory")
    assert r.status == "partial" and "offset limit of 10000" in r.result["incomplete_reason"]
    assert [q["offset"] for q in ac.fake.calls("/v1/inventory")] == ["0", "10000"]
    assert count(ac, InventorySnapshot) == 0
    with pytest.raises(ValueError, match="offset must be"):
        ac.clients.agent_central_reader().http.get("inventory", {"offset": 10_001})


def test_6_full_page_without_pagination_is_treated_as_incomplete(ac):
    rows = [listing(f"S{i:04d}") for i in range(1000)]
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", rows, pagination=False)
    r = ac.runner.run("sync_catalog")
    assert r.status == "partial" and "without paging information" in r.result["incomplete_reason"]
    # a short page without paging information is the end
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", rows[:3],
                                                pagination=False)
    assert ac.runner.run("sync_catalog").status == "succeeded"


def test_7_same_key_on_two_pages_is_suspect_and_saves_nothing(ac):
    ac.fake.routes["/v1/catalog/listings"] = _paged({
        0: ([listing("S1"), listing("S2")], 1000, True),
        1000: ([listing("S2")], None, False)}, "/v1/catalog/listings")
    r = ac.runner.run("sync_catalog")
    assert r.status == "suspect" and "returned twice" in r.error_message
    assert count(ac, Product) == 0


def test_7_pagination_that_does_not_advance_is_suspect(ac):
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [listing("S1")],
                                                next_offset=0, more=True)
    assert ac.runner.run("sync_catalog").status == "suspect"


# --- #8 orders by purchase date ------------------------------------------------------------------


def _orders_route(orders, items):
    def by_range(rows, params, field):
        a, b = date.fromisoformat(params["start_date"]), date.fromisoformat(params["end_date"])
        return [r for r in rows if a <= date.fromisoformat(r[field][:10]) <= b]
    return (lambda p: ok("/v1/orders", by_range(orders, p, "purchase_date")),
            lambda p: ok("/v1/order-items", by_range(items, p, "purchase_date")))


def test_8_orders_read_purchase_date_windows_and_reread_for_status_changes(ac):
    orders = [order_row("111-1", status="Unshipped"), order_row("111-2"),
              order_row("222-MCF", channel="Non-Amazon")]
    items = [item_row("111-1"), item_row("111-2", qty=2), item_row("222-MCF")]
    ac.fake.routes["/v1/orders"], ac.fake.routes["/v1/order-items"] = _orders_route(orders, items)
    r = ac.runner.run("sync_orders")
    assert r.status == "succeeded" and (r.result["created"], r.result["orders"]) == (2, 2)
    assert r.result["excluded_other_channels"] == 1      # MCF / non-Amazon orders not stored
    assert r.result["date_basis"].startswith("purchase_date")
    calls = ac.fake.calls("/v1/orders")
    starts = sorted(date.fromisoformat(q["start_date"]) for q in calls)
    assert starts[0] == TODAY - timedelta(days=jobs.ORDER_BACKFILL_DAYS)
    assert max(date.fromisoformat(q["end_date"]) for q in calls) == TODAY
    for q in calls:   # explicit dates, always both; never a last-updated filter
        assert len(q["start_date"]) == len(q["end_date"]) == 10
        assert not any("updated" in k for k in q)
        span = date.fromisoformat(q["end_date"]) - date.fromisoformat(q["start_date"])
        assert span.days < jobs.ORDER_CHUNK_DAYS
    with ac.session_factory() as s:
        o = s.scalar(select(Order).where(Order.amazon_order_id == "111-1"))
        assert (o.status, o.order_total, o.currency, o.ship_state) == ("Unshipped", 25.5, "USD",
                                                                        None)
        assert [(i.sku, i.quantity, i.item_price) for i in o.items] == [("SKU-A", 1, None)]

    orders[0]["order_status"] = "Shipped"     # the status changes later
    ac.fake.requests.clear()
    r2 = ac.runner.run("sync_orders")
    assert r2.status == "succeeded" and r2.result["updated"] == 2 and r2.result["created"] == 0
    starts = [date.fromisoformat(q["start_date"]) for q in ac.fake.calls("/v1/orders")]
    assert min(starts) == TODAY - timedelta(days=jobs.ORDER_REREAD_DAYS)
    with ac.session_factory() as s:
        assert s.scalar(select(Order.status).where(Order.amazon_order_id == "111-1")) == "Shipped"
    assert count(ac, Order) == 2 and count(ac, OrderItem) == 2   # no duplicates


def test_8_orders_with_undocumented_status_or_no_items_are_rejected(ac):
    orders = [order_row("111-1", status="SomethingNew")]
    ac.fake.routes["/v1/orders"], ac.fake.routes["/v1/order-items"] = _orders_route(
        orders, [item_row("111-1")])
    assert ac.runner.run("sync_orders").status == "suspect"
    orders[0]["order_status"] = "Shipped"
    ac.fake.routes["/v1/orders"], ac.fake.routes["/v1/order-items"] = _orders_route(orders, [])
    r = ac.runner.run("sync_orders")
    assert r.status == "suspect" and "no order items" in r.error_message
    assert count(ac, Order) == 0


# --- #9 malformed envelopes ------------------------------------------------------------------------


MALFORMED = {
    "no data": httpx.Response(200, json={"meta": meta("/v1/catalog/listings")}),
    "no meta": httpx.Response(200, json={"data": []}),
    "meta version v2": httpx.Response(200, json={"data": [], "meta": {
        **meta("/v1/catalog/listings"), "version": "v2"}}),
    "meta lacks generated_at": httpx.Response(200, json={"data": [], "meta": {
        k: v for k, v in meta("/v1/catalog/listings").items() if k != "generated_at"}}),
    "data not a list": httpx.Response(200, json={"data": {"sku": "S"},
                                                 "meta": meta("/v1/catalog/listings")}),
    "other marketplace": httpx.Response(200, json={"data": [], "meta": {
        **meta("/v1/catalog/listings"), "marketplace_id": "A1PA6795UKMFR9"}}),
    "error in a 200": httpx.Response(200, json={"error": {"code": "internal_error",
                                                          "message": "x"}}),
    "not json": httpx.Response(200, text="<html>gateway</html>"),
    "json array": httpx.Response(200, json=[1, 2]),
}


@pytest.mark.parametrize("case", sorted(MALFORMED))
def test_9_malformed_envelopes_are_suspect_and_save_nothing(ac, case):
    ac.fake.routes["/v1/catalog/listings"] = MALFORMED[case]
    with pytest.raises(AgentCentralMalformedResponse):
        ac.clients.agent_central_reader().listings()
    r = ac.runner.run("sync_catalog")
    assert r.status == "suspect" and count(ac, Product) == 0
    assert "<html>" not in (r.error_message or "")       # bodies never echoed


def test_9_malformed_pagination_block_is_suspect(ac):
    ac.fake.routes["/v1/catalog/listings"] = httpx.Response(200, json={
        "data": [listing("S1")], "meta": meta("/v1/catalog/listings",
                                              pagination={"next_offset": "1000"})})
    assert ac.runner.run("sync_catalog").status == "suspect"


# --- #10-#12 rows ---------------------------------------------------------------------------------


@pytest.mark.parametrize("row,reason", [
    (listing(None), "sku: missing"),
    (listing(""), "sku: missing"),
    (listing("S1", price="19.99"), "price: must be a number"),
    (listing("S1", quantity=2.5), "quantity: must be a whole number"),
    (listing("S1", quantity=True), "quantity: must be a number"),
    (listing("S1", snapshot_date="30/10/2026"), "snapshot_date: must be a YYYY-MM-DD date"),
    ("not an object", "row is not an object"),
])
def test_10_rows_without_key_or_with_wrong_types_are_rejected(ac, row, reason):
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [listing("S0"), row])
    r = ac.clients.agent_central_reader().listings()
    assert [x.sku for x in r.records] == ["S0"]
    assert any(reason in x for x in r.rejected[0].reasons)
    assert "19.99" not in " ".join(r.rejected[0].reasons)     # values never in reasons
    assert ac.runner.run("sync_catalog").status == "suspect" and count(ac, Product) == 0


def test_10_inventory_quantity_must_be_a_whole_non_negative_number(ac):
    add_products(ac, "S1")
    ac.fake.routes["/v1/inventory"] = ok("/v1/inventory", [
        inventory_row("S1", fulfillable_quantity=-1)])
    assert ac.runner.run("sync_inventory").status == "suspect"


def test_11_unknown_extra_fields_are_tolerated(ac):
    ac.fake.routes["/v1/catalog/listings"] = httpx.Response(200, json={
        "data": [{**listing("S1"), "new_beta_field": {"x": 1}}],
        "meta": {**meta("/v1/catalog/listings"), "new_meta_field": True}})
    r = ac.runner.run("sync_catalog")
    assert r.status == "succeeded" and r.result["items"] == 1


def test_12_null_fields_stay_unknown(ac):
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [
        listing("S1", asin=None, item_name=None, snapshot_date=None)])
    r = ac.runner.run("sync_catalog")
    assert r.status == "succeeded"
    assert r.result["source"]["oldest"] is None and r.result["source"]["rows_without_date"] == 1
    with ac.session_factory() as s:
        p = s.scalar(select(Product))
        f = {x.category: x for x in data_freshness(s, ac.runner.registry)}["listings"]
    assert (p.asin, p.title) == (None, None)
    assert f.source_status == "unknown" and f.source_as_of is None
    assert "source date unknown" in f.message


# --- #13-#14 freshness and timestamps -----------------------------------------------------------


def test_13_old_snapshot_date_makes_the_category_stale_despite_a_recent_sync(ac):
    old = (TODAY - timedelta(days=10)).isoformat()
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings",
                                                [listing("S1", snapshot_date=old)])
    assert ac.runner.run("sync_catalog").status == "succeeded"   # generated_at = now
    with ac.session_factory() as s:
        f = {x.category: x for x in data_freshness(s, ac.runner.registry)}["listings"]
    assert f.status == "stale" and f.source_status == "stale" and f.source_as_of == old
    assert f.age_minutes == 0              # the sync itself is new: it does not refresh the data
    assert old in f.message


def test_13_recent_snapshot_date_is_dated_and_fresh(ac):
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [listing("S1")])
    ac.runner.run("sync_catalog")
    with ac.session_factory() as s:
        f = {x.category: x for x in data_freshness(s, ac.runner.registry)}["listings"]
    assert (f.status, f.source_status, f.source_as_of) == ("fresh", "dated", TODAY.isoformat())


def test_14_quotes_never_carry_an_observation_time_so_writes_cannot_verify(ac):
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [listing("S1", "B0S1")])
    ac.fake.routes["/v1/inventory/offer-listings"] = ok(
        "/v1/inventory/offer-listings", [offer("B0S1", yours=True, winner=True)],
        pagination=False, generated_at=datetime.now(UTC).isoformat())
    api = AgentCentralSellingPartnerApi(ac.clients.agent_central_reader())
    quotes = api.get_pricing(["S1"])
    assert len(quotes) == 1 and quotes[0].observed_at is None
    since = utcnow() - timedelta(days=1)
    assert pricing._read_back(quotes, "S1", since) is None   # no evidence: never "verified"


# --- #15-#16 authentication and authorization ----------------------------------------------------


def test_15_unauthorized_is_permanent_and_not_retried(ac):
    ac.fake.routes["/v1/catalog/listings"] = err(401, "unauthorized", "invalid key")
    with pytest.raises(AgentCentralAuthError, match="revoked or rotated"):
        ac.clients.agent_central_reader().listings()
    assert len(ac.fake.calls("/v1/catalog/listings")) == 1
    r = ac.runner.run("sync_catalog")
    assert r.status == "failed" and r.error_type == "AgentCentralAuthError"
    assert open_alert(ac, "automation:job_failed:sync_catalog") is not None


@pytest.mark.parametrize("code,cls", [("forbidden", AgentCentralForbidden),
                                      ("domain_not_enabled", AgentCentralDomainNotEnabled),
                                      ("connection_required", AgentCentralConnectionRequired)])
def test_16_forbidden_variants_are_distinct_permanent_errors(ac, code, cls):
    ac.fake.routes["/v1/inventory"] = err(403, code, f"{code} message")
    with pytest.raises(cls) as e:
        ac.clients.agent_central_reader().inventory()
    assert type(e.value) is cls and e.value.code == code and e.value.status == 403
    assert len(ac.fake.calls("/v1/inventory")) == 1


def test_16_bad_request_and_not_found_are_not_retried(ac):
    for code, status in (("invalid_request", 400), ("not_found", 404)):
        ac.fake.routes["/v1/inventory"] = err(status, code)
        ac.fake.requests.clear()
        with pytest.raises(AgentCentralRequestError):
            ac.clients.agent_central_reader().inventory()
        assert len(ac.fake.calls("/v1/inventory")) == 1


# --- #17-#18 the key check (contract: openapi-v1-2026-10-31.json) ----------------------------


def _account_schema():
    doc = _spec()
    return _resolve(doc, doc["components"]["schemas"]["RestV1AccountResponse"]["properties"]
                    ["data"])


def test_17_checked_values_are_exactly_the_documented_ones():
    s = _account_schema()
    props = s["properties"]
    assert set(props["key_scope"]["enum"]) == ac_reader.DOCUMENTED_KEY_SCOPES
    assert set(props["status"]["enum"]) == ac_reader.DOCUMENTED_STATUSES
    assert set(props["permissions"]["items"]["enum"]) == ac_reader.DOCUMENTED_PERMISSIONS
    assert props["permissions_semantics"]["const"] == ac_reader.PERMISSIONS_SEMANTICS
    ta = props["tool_access"]
    assert ta["properties"]["basis"]["const"] == ac_reader.TOOL_ACCESS_BASIS
    assert set(ta["required"]) == {"basis", "amazon_writes_enabled", "enabled_write_tools",
                                   "enabled_state_side_effect_tools"}
    assert ta["properties"]["amazon_writes_enabled"]["type"] == "boolean"
    # the accepted subsets (owner decisions 2026-10-31) are within the documented values
    assert ac_reader.ACCEPTED_KEY_SCOPES == {"tenant", "marketplace"}
    assert ac_reader.ACCEPTED_PERMISSIONS == {"agent_actions:read"}
    assert ac_reader.ACCEPTED_STATE_SIDE_EFFECT_TOOLS == frozenset()


def test_17_the_fake_account_has_exactly_the_required_fields():
    s = _account_schema()
    assert set(account()) == set(s["required"])
    assert set(account()["tool_access"]) == set(s["properties"]["tool_access"]["required"])
    assert set(account()["connections"]) == set(s["properties"]["connections"]["required"])


def test_17_every_required_field_is_required():
    s = _account_schema()
    paths = list(s["required"]) + [f"tool_access.{f}" for f in
                                   s["properties"]["tool_access"]["required"]] + [
        f"connections.{c}" for c in s["properties"]["connections"]["required"]] + [
        f"connections.seller_central.{f}" for f in ("connected", "connected_at")]
    for path in paths:
        check = check_account(account(**{path: DROP}), marketplace_id=US)
        assert not check.passed, path
        assert any(f"{path} is missing" in r for r in check.reasons), (path, check.reasons)


def test_17_a_valid_write_free_key_passes():
    for data in (account(), account(permissions=["agent_actions:read"]),
                 account(key_scope="tenant"), account(**{"new_beta_field": {"x": 1}}),
                 account(reporting_time_zone="America/Los_Angeles")):
        check = check_account(data, marketplace_id=US)
        assert check.passed, check.reasons
    s = check_account(account(), marketplace_id=US).summary
    assert s["amazon_writes_enabled"] is False and s["write_tools"] == 0
    assert s["state_side_effect_tools"] == 0 and s["key_scope"] == "marketplace"
    assert not {FAKE_KEY_PREFIX, FAKE_TENANT, FAKE_CONNECTION} & {str(v) for v in s.values()}


@pytest.mark.parametrize("overrides,why", [
    ({"tool_access.amazon_writes_enabled": True,
      "tool_access.enabled_write_tools": ["update_price"]}, "allows Amazon writes"),
    ({"tool_access.amazon_writes_enabled": "false"}, "amazon_writes_enabled has the wrong type"),
    ({"tool_access.amazon_writes_enabled": 0}, "amazon_writes_enabled has the wrong type"),
    ({"tool_access.amazon_writes_enabled": None}, "amazon_writes_enabled is null"),
    ({"tool_access.amazon_writes_enabled": DROP}, "amazon_writes_enabled is missing"),
    ({"tool_access.enabled_write_tools": ["update_price"]}, "contradictory"),
    ({"tool_access.amazon_writes_enabled": True}, "contradictory"),
    ({"tool_access.enabled_write_tools": None}, "enabled_write_tools is null"),
    ({"tool_access.enabled_write_tools": "none"}, "enabled_write_tools has the wrong type"),
    ({"tool_access.enabled_state_side_effect_tools": ["refresh_listing_offer_observations"]},
     "none are accepted"),
    ({"tool_access.enabled_state_side_effect_tools": None}, "side_effect_tools is null"),
    ({"tool_access.basis": "runtime"}, "basis is not key_configuration"),
    ({"tool_access": DROP}, "tool_access is missing"),
    ({"tool_access": []}, "tool_access has the wrong type"),
    ({"status": "suspended"}, "status is 'suspended', not active"),
    ({"status": "unheard_of"}, "status is undocumented"),
    ({"key_scope": "brand"}, "covers only part of the account"),
    ({"key_scope": "admin"}, "key_scope is undocumented"),
    ({"permissions": ["fba_inbound:write"]}, "not accepted for a read-only key: fba_inbound"),
    ({"permissions": ["inventory:read"]}, "undocumented permission"),
    ({"permissions": None}, "permissions is null"),
    ({"permissions_semantics": "general_write_scope"}, "permissions_semantics does not match"),
    ({"marketplace_id": "A1PA6795UKMFR9"}, "not ATVPDKIKX0DER"),
    ({"marketplace_id": None}, "marketplace_id is null"),
    ({"enabled_domains": ["ads"]}, "'inventory' domain is not enabled"),
    ({"connections.seller_central.connected": False}, "Seller Central is not connected"),
    ({"connections.seller_central.connected": "yes"}, "seller_central.connected has the wrong"),
    ({"api_version": "v2"}, "api_version is not v1"),
    ({"tenant_id": None}, "tenant_id is null"),
    ({"ads_profile_ids": ["1"]}, "ads_profile_ids has the wrong type"),
])
def test_17_any_write_access_or_malformed_metadata_is_refused(ac, overrides, why):
    check = check_account(account(**overrides), marketplace_id=US)
    assert not check.passed and any(why in r for r in check.reasons), check.reasons
    ac.fake.routes["/v1/account"] = ok("/v1/account", account(**overrides), pagination=False)
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [listing("S1")])
    r = ac.runner.run("sync_catalog")
    assert r.status == "failed" and r.error_type == "AgentCentralKeyUnverified"
    assert ac.fake.data_calls() == []           # no data request was made
    alert = open_alert(ac, jobs.KEY_ALERT)
    assert alert is not None and alert.severity == "critical"


def test_17_refusals_name_the_write_and_side_effect_tools():
    check = check_account(account(**{
        "tool_access.amazon_writes_enabled": True,
        "tool_access.enabled_write_tools": ["update_price", "update_campaign_budget"],
        "tool_access.enabled_state_side_effect_tools": ["refresh_listing_offer_observations"]}),
        marketplace_id=US)
    text = " ".join(check.reasons)
    assert "lists 2 write tool(s): update_campaign_budget, update_price" in text
    assert "refresh_listing_offer_observations" in text and not check.passed


def test_17_read_only_is_never_inferred_from_scope_or_empty_permissions():
    # key_scope "marketplace" and permissions [] look harmless, but the write tools decide
    check = check_account(account(**{"tool_access.amazon_writes_enabled": True,
                                     "tool_access.enabled_write_tools": ["update_price"]}),
                          marketplace_id=US)
    assert not check.passed
    assert not check_account({"marketplace_id": US}, marketplace_id=US).passed
    assert not check_account("not an object", marketplace_id=US).passed


def test_17_a_failing_account_call_also_refuses_start_up(ac):
    ac.fake.routes["/v1/account"] = err(401, "unauthorized")
    r = ac.runner.run("sync_inventory")
    assert r.status == "failed" and ac.fake.data_calls() == []


def test_18_the_key_is_rechecked_at_the_start_of_every_sync(ac):
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [listing("S1")])
    r1 = ac.runner.run("sync_catalog")
    assert r1.status == "succeeded" and r1.result["key_check"]["amazon_writes_enabled"] is False
    ac.runner.run("sync_catalog")
    assert len(ac.fake.calls("/v1/account")) == 2     # once per run, never a cached approval
    assert open_alert(ac, jobs.KEY_ALERT) is None
    # the key is reconfigured to allow writes: the very next run refuses before any data read
    ac.fake.routes["/v1/account"] = ok("/v1/account", account(**{
        "tool_access.amazon_writes_enabled": True,
        "tool_access.enabled_write_tools": ["update_price"]}), pagination=False)
    before = len(ac.fake.data_calls())
    r3 = ac.runner.run("sync_catalog")
    assert r3.status == "failed" and r3.error_type == "AgentCentralKeyUnverified"
    assert len(ac.fake.data_calls()) == before
    assert open_alert(ac, jobs.KEY_ALERT) is not None
    # ...and once the key is write-free again, the next pass clears the alert
    ac.fake.routes["/v1/account"] = ok("/v1/account", account(), pagination=False)
    assert ac.runner.run("sync_catalog").status == "succeeded"
    assert open_alert(ac, jobs.KEY_ALERT) is None


def test_18_direct_reads_recheck_an_old_approval(ac):
    reader = ac.clients.agent_central_reader()
    ac.fake.routes["/v1/inventory"] = ok("/v1/inventory", [inventory_row("S1")])
    reader.inventory()
    reader.inventory()
    assert len(ac.fake.calls("/v1/account")) == 1
    ac.ft.now += ac_reader.KEY_RECHECK_SECONDS + 1
    reader.inventory()
    assert len(ac.fake.calls("/v1/account")) == 2


def test_18_a_failed_recheck_leaves_the_key_unverified(ac):
    reader = ac.clients.agent_central_reader()
    reader.verify_key()
    ac.fake.routes["/v1/account"] = err(503, "upstream_unavailable")
    with pytest.raises(AgentCentralUnavailable):
        reader.verify_key()
    assert reader.key_verified is False
    ac.fake.routes["/v1/inventory"] = ok("/v1/inventory", [inventory_row("S1")])
    with pytest.raises(AgentCentralUnavailable):
        reader.inventory()                       # re-checks first; never reads unverified
    assert ac.fake.calls("/v1/inventory") == []


def test_18_key_prefix_tenant_and_connection_never_leak(ac, caplog):
    caplog.set_level(logging.DEBUG)
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [listing("S1")])
    ac.runner.run("sync_catalog")
    ac.fake.routes["/v1/account"] = ok("/v1/account", account(status="revoked"),
                                       pagination=False)
    ac.runner.run("sync_catalog")
    with ac.session_factory() as s:
        stored = " ".join(str(x) for x in (
            [(r.error_message, r.result) for r in s.scalars(select(JobRun))]
            + [(a.title, a.message) for a in s.scalars(select(Alert))]))
    app = create_app(ac.settings, ac)
    with TestClient(app) as tc:
        login(tc, ac, "admin")
        body = tc.get("/api/status").text
    for secret in (FAKE_KEY_PREFIX, FAKE_TENANT, FAKE_CONNECTION):
        assert secret not in stored and secret not in body and secret not in caplog.text


# --- #19-#22 rate limits, timeouts, upstream and unknown errors ------------------------------------


def _blocked_for(c) -> float:
    with c.session_factory() as s:
        return s.get(ApiRateLimit, "agent_central:rest").blocked_until - c.ft.now


def test_19_rate_limited_waits_the_retry_after_with_jitter_then_succeeds(ac):
    reader = ac.clients.agent_central_reader()
    reader.verify_key()
    ac.ft.slept.clear()
    ac.fake.routes["/v1/inventory"] = [err(429, "rate_limited", headers={"Retry-After": "5"}),
                                       ok("/v1/inventory", [inventory_row("S1")])]
    assert len(reader.inventory().records) == 1
    # rng() is 1.0 in the fixture: jitter = max(10% of 5 s, 0.5 s) = 0.5 s
    assert ac.ft.slept and 5.0 <= max(ac.ft.slept) <= 5.5 + 1e-6


def test_19_retry_after_as_an_http_date_is_honoured(ac):
    import email.utils
    reader = ac.clients.agent_central_reader()
    reader.verify_key()
    ac.ft.slept.clear()
    when = email.utils.formatdate(ac.ft.now + 20, usegmt=True)
    ac.fake.routes["/v1/inventory"] = [err(429, "rate_limited", headers={"Retry-After": when}),
                                       ok("/v1/inventory", [])]
    reader.inventory()
    assert 19.0 <= max(ac.ft.slept) <= 22.1


@pytest.mark.parametrize("header", [None, "soon", "-5", "nan"])
def test_19_missing_or_invalid_retry_after_falls_back_to_backoff(ac, header):
    reader = ac.clients.agent_central_reader()
    reader.verify_key()
    ac.ft.slept.clear()
    headers = {"Retry-After": header} if header is not None else None
    ac.fake.routes["/v1/inventory"] = [err(429, "rate_limited", headers=headers),
                                       ok("/v1/inventory", [])]
    reader.inventory()
    assert max(ac.ft.slept) == pytest.approx(2.0)     # first backoff step (rng 1.0)


def test_19_a_retry_after_beyond_the_budget_is_not_waited_out(ac):
    reader = ac.clients.agent_central_reader()
    reader.verify_key()
    ac.ft.slept.clear()
    ac.fake.routes["/v1/inventory"] = err(429, "rate_limited", headers={"Retry-After": "3000"})
    with pytest.raises(AgentCentralRateLimited, match="Retry-After asks for 3"):
        reader.inventory()
    assert len(ac.fake.calls("/v1/inventory")) == 1      # stopped at once, no retry burst
    assert max(ac.ft.slept, default=0) < 1               # nothing waited in-process
    assert 3000 <= _blocked_for(ac) <= 3300.5            # every process is paused


def test_19_rate_limited_retries_stay_bounded(ac):
    reader = ac.clients.agent_central_reader()
    reader.verify_key()
    ac.fake.routes["/v1/inventory"] = err(429, "rate_limited", headers={"Retry-After": "1"})
    with pytest.raises(AgentCentralRateLimited):
        reader.inventory()
    assert len(ac.fake.calls("/v1/inventory")) == ac.settings.agent_central_max_retries + 1


def test_19_quota_exceeded_uses_retry_after_with_a_floor_and_is_not_retried(ac):
    reader = ac.clients.agent_central_reader()
    reader.verify_key()
    ac.fake.routes["/v1/inventory"] = err(429, "quota_exceeded", headers={"Retry-After": "30"})
    with pytest.raises(AgentCentralRateLimited, match=r"60s \(Retry-After\)"):
        reader.inventory()
    assert len(ac.fake.calls("/v1/inventory")) == 1
    assert 59 <= _blocked_for(ac) <= 61


def test_19_rate_limit_headers_are_logged_as_integers_only(ac, caplog):
    caplog.set_level(logging.INFO)
    reader = ac.clients.agent_central_reader()
    reader.verify_key()
    ac.fake.routes["/v1/inventory"] = [
        err(429, "rate_limited", headers={"Retry-After": "1", "X-RateLimit-Limit": "120",
                                          "X-RateLimit-Remaining": f"0; key={FAKE_KEY}"}),
        ok("/v1/inventory", [])]
    reader.inventory()
    assert "X-RateLimit-Limit=120 X-RateLimit-Remaining=invalid" in caplog.text
    assert FAKE_KEY not in caplog.text


def test_19_rate_limited_without_retry_after_then_success(ac):
    ac.fake.routes["/v1/inventory"] = [err(429, "rate_limited"),
                                       ok("/v1/inventory", [inventory_row("S1")])]
    r = ac.clients.agent_central_reader().inventory()
    assert [x.sku for x in r.records] == ["S1"] and len(ac.fake.calls("/v1/inventory")) == 2


def test_19_quota_exceeded_without_retry_after_blocks_every_process(ac):
    ac.fake.routes["/v1/inventory"] = err(429, "quota_exceeded")
    reader = ac.clients.agent_central_reader()
    reader.verify_key()
    with pytest.raises(AgentCentralRateLimited, match="paused for all processes"):
        reader.inventory()
    assert len(ac.fake.calls("/v1/inventory")) == 1
    with ac.session_factory() as s:
        row = s.get(ApiRateLimit, "agent_central:rest")
    assert row.blocked_until >= ac.ft.now + ac_http.QUOTA_BLOCK_SECONDS - 1
    with pytest.raises(AgentCentralRateLimited, match="budget"):   # nothing sent while blocked
        reader.inventory()
    assert len(ac.fake.calls("/v1/inventory")) == 1


def test_19_a_rate_limited_sync_fails_without_a_retry_storm(ac):
    add_products(ac, "S1")
    ac.fake.routes["/v1/inventory"] = err(429, "rate_limited")
    r = ac.runner.run("sync_inventory")
    assert r.status == "failed" and r.attempts == 1        # no job-level retry round on top
    assert len(ac.fake.calls("/v1/inventory")) <= ac.settings.agent_central_max_retries + 1


@pytest.mark.parametrize("exc", [httpx.ConnectTimeout("t"), httpx.ReadTimeout("t"),
                                 httpx.ConnectError("refused")])
def test_20_timeouts_and_connection_errors_are_bounded(ac, exc):
    reader = ac.clients.agent_central_reader()
    reader.verify_key()

    def boom(_params):
        raise exc
    ac.fake.routes["/v1/inventory"] = boom
    with pytest.raises(AgentCentralUnavailable):
        reader.inventory()
    assert len(ac.fake.calls("/v1/inventory")) == ac.settings.agent_central_max_retries + 1
    assert len(ac.ft.slept) >= ac.settings.agent_central_max_retries   # backed off in between


@pytest.mark.parametrize("response", [err(503, "upstream_unavailable"), err(500, "internal_error"),
                                      httpx.Response(502, text="bad gateway")])
def test_21_upstream_failures_are_retried_then_recover(ac, response):
    ac.fake.routes["/v1/inventory"] = [response, ok("/v1/inventory", [inventory_row("S1")])]
    r = ac.clients.agent_central_reader().inventory()
    assert len(r.records) == 1 and len(ac.fake.calls("/v1/inventory")) == 2


def test_21_upstream_failures_exhaust_the_bounded_retries(ac):
    ac.fake.routes["/v1/inventory/offer-listings"] = err(503, "upstream_unavailable")
    add_products(ac, "S1")
    r = ac.runner.run("sync_pricing")
    assert r.status == "failed" and r.error_type == "AgentCentralUnavailable"
    assert len(ac.fake.calls("/v1/inventory/offer-listings")) == (
        ac.settings.agent_central_max_retries + 1)
    assert count(ac, PriceSnapshot) == 0


@pytest.mark.parametrize("response", [
    httpx.Response(418, text="SECRET-BODY-TEXT"),
    err(503, "brand_new_code", "SECRET-BODY-TEXT"),
    httpx.Response(302, headers={"location": "https://elsewhere.example/"}),
])
def test_22_undocumented_status_or_code_is_permanent_and_not_echoed(ac, response, caplog):
    ac.fake.routes["/v1/inventory"] = response
    caplog.set_level(logging.DEBUG)
    with pytest.raises(AgentCentralUnexpectedError) as e:
        ac.clients.agent_central_reader().inventory()
    assert len(ac.fake.calls("/v1/inventory")) == 1
    assert "SECRET-BODY-TEXT" not in str(e.value) and "SECRET-BODY-TEXT" not in caplog.text


# --- #23 account health -----------------------------------------------------------------------------


def test_23_account_health_is_unsupported_and_the_gate_stays_closed(ac):
    with pytest.raises(ProviderCapabilityUnsupported):
        ac.clients.agent_central_reader().account_health()
    with pytest.raises(ProviderCapabilityUnsupported):
        ac.clients.sp_api().get_account_health()
    r = ac.runner.run("check_account_health")
    assert r.status == "failed" and r.error_type == "ProviderCapabilityUnsupported"
    assert count(ac, AccountHealthSnapshot) == 0 and ac.fake.requests == []
    assert evaluate_safely(ac.session_factory, ac.settings).state != "healthy"
    with ac.session_factory() as s:
        f = {x.category: x for x in data_freshness(
            s, ac.runner.registry, unsupported=ac_reader.UNSUPPORTED_CATEGORIES)}
    assert f["account_health"].status == "unsupported"
    assert f["ppc"].status == "unsupported"


def test_23_ppc_is_not_built_for_agent_central_and_returns_nothing(ac):
    r = ac.runner.run("sync_ppc")
    assert r.status == "failed" and r.error_type == "LiveIntegrationNotImplemented"
    assert ac.fake.requests == []


# --- #24 no writes ------------------------------------------------------------------------------------


WRITE_WORDS = ("update", "set_", "create", "delete", "submit", "post", "put", "patch", "write",
               "preview", "send", "change")


@pytest.mark.parametrize("cls", [AgentCentralReader, AgentCentralSellingPartnerApi,
                                 AgentCentralAdvertisingApi, AgentCentralHttpClient])
def test_24_adapter_classes_have_no_mutating_methods(cls):
    public = {n for n in dir(cls) if not n.startswith("_") and callable(getattr(cls, n))}
    assert not public & MUTATING_METHODS
    assert not [n for n in public if any(w in n for w in WRITE_WORDS)], public
    assert getattr(cls, "supports_idempotency", False) is False
    assert getattr(cls, "supports_preview", False) is False


def test_24_http_client_exposes_only_get_and_transport_refuses_other_methods_and_hosts(ac):
    http = ac.clients.agent_central_reader().http
    assert [n for n in vars(AgentCentralHttpClient) if not n.startswith("_")] == [
        "close", "get"]
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        with pytest.raises(AgentCentralReadOnlyViolation):
            http._http.request(method, ac_http.BASE_URL + "/v1/inventory")
    with pytest.raises(AgentCentralReadOnlyViolation):
        http._http.get("https://evil.example/v1/inventory")
    with pytest.raises(ValueError, match="not allow-listed"):
        http.get("update_price")
    with pytest.raises(ValueError, match="undocumented query parameter"):
        http.get("orders", {"last_updated_after": "2026-01-01"})
    assert all(r.method == "GET" for r in ac.fake.requests)


def test_24_a_price_change_is_refused_before_anything_is_sent(ac):
    add_products(ac, "S1")
    writer = ac.clients.sp_api()
    with pytest.raises(pricing.WriteContractUnsupported):
        pricing.require_write_contract(writer, ac.settings)
    from app.safety import MutationBlocked
    with pytest.raises(MutationBlocked):    # switches off, health unsupported: the gate refuses
        writer.update_price("S1", 10.0)
    assert ac.fake.requests == []


def test_24_guarded_wrapper_refuses_a_provider_without_a_write_method(ac, monkeypatch):
    import app.integrations.factory as factory
    monkeypatch.setattr(factory, "require_mutation_permitted", lambda *a, **k: None)
    with pytest.raises(factory.LiveIntegrationNotImplemented, match="read-only"):
        ac.clients.sp_api().update_price("S1", 10.0)
    assert ac.fake.requests == []


# --- #25 secrets --------------------------------------------------------------------------------------


def test_25_key_never_appears_in_logs_errors_database_or_api(ac, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    ac.fake.routes["/v1/catalog/listings"] = [err(503, "upstream_unavailable",
                                                  f"echo Bearer {FAKE_KEY}"),
                                              ok("/v1/catalog/listings", [listing("S1")])]
    ac.fake.routes["/v1/inventory"] = err(401, "unauthorized", f"bad key {FAKE_KEY}")
    ac.runner.run("sync_catalog")
    r = ac.runner.run("sync_inventory")
    assert FAKE_KEY not in (r.error_message or "")
    assert ac.fake.requests[0].headers["authorization"] == f"Bearer {FAKE_KEY}"   # sent here only
    formatter = __import__("app.redaction", fromlist=["RedactingFormatter"]).RedactingFormatter()
    assert all(FAKE_KEY not in formatter.format(rec) for rec in caplog.records)
    with ac.session_factory() as s:
        stored = " ".join(str(x) for x in (
            [r.error_message for r in s.scalars(select(JobRun))]
            + [r.result for r in s.scalars(select(JobRun))]
            + [(a.title, a.message) for a in s.scalars(select(Alert))]
            + [(a.details, a.before, a.after) for a in s.scalars(select(AuditLog))]))
    assert FAKE_KEY not in stored
    assert FAKE_KEY not in repr(ac.clients.agent_central_reader().http)
    assert FAKE_KEY not in repr(ac.settings) and FAKE_KEY not in str(ac.settings.public_summary())
    app = create_app(ac.settings, ac)
    with TestClient(app) as tc:
        login(tc, ac, "admin")
        body = tc.get("/api/status").text
    assert FAKE_KEY not in body


def test_25_redaction_scrubs_agent_central_keys_and_bearer_values():
    text = redact("key ac_live_abc123XYZ-._ and header Authorization: Bearer abc.def-123")
    assert "ac_live_abc123" not in text and "abc.def-123" not in text


# --- integration: configuration, status, no fallback --------------------------------------------


def test_mock_lock_refuses_agent_central_settings(tmp_path):
    with pytest.raises(ValueError, match="mock-locked"):
        make_settings(tmp_path, mock_lock=True, agent_central_api_key=FAKE_KEY)
    with pytest.raises(ValueError, match="mock-locked"):
        make_settings(tmp_path, mock_lock=True, amazon_provider="agent_central")


def test_missing_key_is_not_configured_and_never_falls_back_to_mock(tmp_path):
    c = build_container(make_settings(tmp_path, app_mode="live",
                                      amazon_provider="agent_central"),
                        sleep=lambda _s: None)
    try:
        with pytest.raises(IntegrationNotConfigured, match="AGENT_CENTRAL_API_KEY"):
            c.clients.agent_central_reader()
        r = c.runner.run("sync_catalog")
        assert r.status == "failed" and r.error_type == "IntegrationNotConfigured"
        assert count(c, Product) == 0
        with pytest.raises(RuntimeError):
            c.clients.sp_api_reader()        # and no silent switch to the SP-API provider
    finally:
        c.engine.dispose()


def test_mock_mode_ignores_the_provider_and_keeps_mock_clients(tmp_path):
    s = make_settings(tmp_path, amazon_provider="agent_central")
    assert not s.uses_agent_central and s.provider_label == "mock"
    c = build_container(s, sleep=lambda _s: None)
    try:
        assert c.clients.sp_api().is_mock
        with pytest.raises(RuntimeError):
            c.clients.agent_central_reader()
    finally:
        c.engine.dispose()


def _status(c) -> dict:
    app = create_app(c.settings, c)
    with TestClient(app) as tc:
        login(tc, c, "admin")
        return tc.get("/api/status").json()


def test_status_reports_the_key_check_not_checked_passed_and_refused(ac):
    assert _status(ac)["provider"]["key_check"]["status"] == "not_checked"
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [listing("S1")])
    ac.runner.run("sync_catalog")
    kc = _status(ac)["provider"]["key_check"]
    assert kc["status"] == "passed" and kc["summary"]["amazon_writes_enabled"] is False
    assert kc["summary"]["state_side_effect_tools"] == 0 and kc["checked_at"]


def test_status_reports_provider_read_only_and_unsupported_data(ac):
    ac.fake.routes["/v1/account"] = ok("/v1/account", account(**{
        "tool_access.amazon_writes_enabled": True,
        "tool_access.enabled_write_tools": ["update_price"]}), pagination=False)
    ac.runner.run("sync_catalog")      # refused at the key check
    st = _status(ac)
    p = st["provider"]
    assert (p["name"], p["read_only"]) == ("agent_central", True)
    assert set(p["unsupported"]) == {"account_health", "ppc"}
    assert p["key_check"]["status"] == "refused"
    assert "allows Amazon writes" in p["key_check"]["message"]
    assert st["config"]["amazon_provider"] == "agent_central" and st["config"]["provider_read_only"]
    assert "read-only" in st["notice"]
    f = {x["category"]: x for x in st["freshness"]}
    assert f["account_health"]["status"] == "unsupported"
    assert f["listings"]["status"] == "failed"   # never "fresh" when the sync was refused


def test_status_in_mock_mode_labels_mock_data(client):
    p = client.get("/api/status").json()["provider"]
    assert p == {"name": "mock", "label": "Mock data (fictional)", "read_only": False,
                 "unsupported": {}, "key_check": None}


def test_offer_summary_refuses_ambiguous_data():
    w: list[str] = []
    from app.integrations.agent_central.mapping import AcOfferRow
    def row(**kw):
        base = dict(asin="B0", is_yours=False, buy_box_winner=False, listing_price=Decimal(1),
                    landed_price=Decimal(1), currency="USD", total_offer_count=2)
        return AcOfferRow(**{**base, **kw})
    assert summarize_offers("B0", [row()], w) is None                       # no own offer
    assert summarize_offers("B0", [row(is_yours=True), row(is_yours=True)], w) is None
    assert summarize_offers("B0", [row(is_yours=True, buy_box_winner=None)], w) is None
    assert summarize_offers("B0", [row(is_yours=True), row(total_offer_count=5)], w) is None
    ok_ = summarize_offers("B0", [row(is_yours=True), row(buy_box_winner=True),
                                  row(buy_box_winner=True)], w)
    assert ok_ is not None and ok_.buy_box_price is None                   # two winners: unknown
    assert len(w) == 5


def test_pricing_skips_an_asin_shared_by_two_skus(ac):
    with ac.session_factory() as s:
        s.add_all([Product(sku="S1", asin="B0SAME", data_source="live"),
                   Product(sku="S2", asin="B0SAME", data_source="live"),
                   Product(sku="S3", asin="B0OTHER", data_source="live")])
        s.commit()
    ac.fake.routes["/v1/inventory/offer-listings"] = lambda p: ok(
        "/v1/inventory/offer-listings", [offer(p["asin"], yours=True, winner=True)],
        pagination=False)
    r = ac.runner.run("sync_pricing")
    assert r.status == "succeeded" and r.result["quotes"] == 1 and r.result["unquoted"] == 2
    assert [q["asin"] for q in ac.fake.calls("/v1/inventory/offer-listings")] == ["B0OTHER"]


def test_pricing_rejects_an_offer_in_another_currency(ac):
    add_products(ac, "S1")
    ac.fake.routes["/v1/inventory/offer-listings"] = ok(
        "/v1/inventory/offer-listings", [offer("B0FAKE0000", yours=True, winner=True),
                                         offer("B0FAKE0000", currency_code="CAD")],
        pagination=False)
    assert ac.runner.run("sync_pricing").status == "suspect" and count(ac, PriceSnapshot) == 0


# --- S5b Phase 2.1: configurable assumptions, visible exclusions ------------------------------


def test_quota_block_is_configurable_and_bounded(tmp_path):
    c = build_container(ac_settings(tmp_path, agent_central_quota_block_seconds=120),
                        sleep=lambda _s: None)
    try:
        c.fake, c.ft = FakeAgentCentral(), FakeTime()
        c.clients._ac_reader = reader = make_reader(c, c.fake, c.ft)
        assert reader.http.quota_block == 120
        reader.verify_key()
        c.fake.routes["/v1/inventory"] = err(429, "quota_exceeded")
        with pytest.raises(AgentCentralRateLimited, match="120s"):
            reader.inventory()
        with c.session_factory() as s:
            row = s.get(ApiRateLimit, "agent_central:rest")
        assert c.ft.now + 119 <= row.blocked_until <= c.ft.now + 121
    finally:
        c.engine.dispose()
    for bad in (10, 7200):
        with pytest.raises(ValueError):
            ac_settings(tmp_path, agent_central_quota_block_seconds=bad)


def test_excluded_channels_are_counted_and_alerted_then_cleared(ac):
    orders = [order_row("111-1"), order_row("222-MCF", channel="Non-Amazon"),
              order_row("333-X", channel="Amazon.com.mx")]
    items = [item_row(o["order_id"]) for o in orders]
    ac.fake.routes["/v1/orders"], ac.fake.routes["/v1/order-items"] = _orders_route(orders, items)
    r = ac.runner.run("sync_orders")
    assert r.status == "succeeded" and r.result["orders"] == 1
    assert r.result["excluded_by_channel"] == {"Non-Amazon": 1, "Amazon.com.mx": 1}
    assert r.result["amazon_sales_channel"] == "Amazon.com"
    alert = open_alert(ac, jobs.EXCLUDED_ORDERS_ALERT)
    assert alert is not None and "'Non-Amazon': 1" in alert.message
    assert "AGENT_CENTRAL_AMAZON_SALES_CHANNEL" in alert.message
    del orders[1:]
    assert ac.runner.run("sync_orders").status == "succeeded"
    assert open_alert(ac, jobs.EXCLUDED_ORDERS_ALERT) is None


def test_amazon_sales_channel_is_configurable(tmp_path):
    c = build_container(ac_settings(tmp_path, agent_central_amazon_sales_channel="AMAZON_US"),
                        sleep=lambda _s: None)
    try:
        c.fake, c.ft = FakeAgentCentral(), FakeTime()
        c.clients._ac_reader = make_reader(c, c.fake, c.ft)
        orders = [order_row("111-1", channel="AMAZON_US"), order_row("111-2")]
        c.fake.routes["/v1/orders"], c.fake.routes["/v1/order-items"] = _orders_route(
            orders, [item_row("111-1"), item_row("111-2")])
        r = c.runner.run("sync_orders")
        assert r.status == "succeeded" and r.result["orders"] == 1
        assert r.result["excluded_by_channel"] == {"Amazon.com": 1}
    finally:
        c.engine.dispose()


def test_rejected_order_reason_names_the_undocumented_status(ac):
    orders = [order_row("111-1", status="Cancelled-Partially<script>")]
    ac.fake.routes["/v1/orders"], ac.fake.routes["/v1/order-items"] = _orders_route(
        orders, [item_row("111-1")])
    r = ac.runner.run("sync_orders")
    assert r.status == "suspect" and "undocumented value 'Cancelled-Partiallyscript'" in (
        r.error_message)
    alert = open_alert(ac, "automation:job_suspect:sync_orders")
    assert alert is not None and "111-1" in alert.message and "<script>" not in alert.message


def test_one_sku_with_several_inventory_rows_is_suspect_with_a_clear_reason(ac):
    add_products(ac, "S1")
    ac.fake.routes["/v1/inventory"] = ok("/v1/inventory", [
        inventory_row("S1", condition="NewItem"), inventory_row("S1", condition="UsedLikeNew")])
    r = ac.runner.run("sync_inventory")
    assert r.status == "suspect" and "several rows" in r.error_message
    assert "NewItem, UsedLikeNew" in r.error_message and count(ac, InventorySnapshot) == 0


def test_the_identical_inventory_row_on_two_pages_is_a_paging_problem(ac):
    add_products(ac, "S1")
    ac.fake.routes["/v1/inventory"] = _paged({0: ([inventory_row("S1")], 1000, True),
                                              1000: ([inventory_row("S1")], None, False)},
                                             "/v1/inventory")
    r = ac.runner.run("sync_inventory")
    assert r.status == "suspect" and "returned twice while paging" in r.error_message


def test_scheduler_does_not_schedule_data_the_provider_does_not_offer(ac):
    from app.jobs.scheduler import provider_unavailable_jobs, run_due
    assert provider_unavailable_jobs(ac.settings) == {"check_account_health", "sync_ppc"}
    ac.fake.routes["/v1/catalog/listings"] = ok("/v1/catalog/listings", [listing("S1")])
    ran = {r.job_name: r.status for r in run_due(ac.runner)}
    assert "check_account_health" not in ran and "sync_ppc" not in ran
    assert ran["sync_catalog"] == "succeeded"
    assert open_alert(ac, "automation:job_failed:check_account_health") is None
    # a manual run still fails explicitly, and the health gate stays closed
    assert ac.runner.run("check_account_health").status == "failed"
    assert evaluate_safely(ac.session_factory, ac.settings).state != "healthy"


def test_mock_and_sp_api_modes_schedule_every_job(tmp_path):
    from app.jobs.scheduler import provider_unavailable_jobs
    assert provider_unavailable_jobs(make_settings(tmp_path)) == frozenset()
    assert provider_unavailable_jobs(make_settings(tmp_path, app_mode="live")) == frozenset()
