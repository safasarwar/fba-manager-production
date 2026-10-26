"""SP-API core: LWA tokens, read-only transport, rate limits, retries, errors, redaction.

Every test uses httpx.MockTransport - nothing here can reach the network, and the credentials
below are obvious fakes.
"""

import logging
import re
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.integrations.base import (
    IntegrationNotConfigured,
    PermanentIntegrationError,
    TransientIntegrationError,
)
from app.integrations.sp_api.auth import (
    LWA_TOKEN_URL,
    LwaTokenProvider,
    LwaUnavailable,
    SpApiAuthError,
    TokenEndpointOnlyTransport,
)
from app.integrations.sp_api.http import (
    SharedRateLimiter,
    OPERATIONS,
    ReadOnlyTransport,
    ReadOnlyViolation,
    SpApiAccessDenied,
    SpApiRateLimited,
    SpApiRequestError,
    SpApiServerError,
    SpApiUnexpectedResponse,
    build_sp_api_http_client,
)
from app.db import init_db, make_engine, make_session_factory
from app.redaction import REDACTED, RedactingFormatter, redact
from tests.conftest import make_settings

CLIENT_ID = "amzn1.application-oa2-client.FAKEFAKEFAKE"
CLIENT_SECRET = "amzn1.oa2-cs.v1.FAKE-SECRET-NOT-REAL-0000"
REFRESH = "Atzr|FAKE-REFRESH-TOKEN-NOT-REAL"
ACCESS = "Atza|FAKE-ACCESS-TOKEN-NOT-REAL"
SELLER = "A1FAKESELLER00"
LISTINGS = f"/listings/2021-08-01/items/{SELLER}"
ORDERS = "/orders/2026-01-01/orders"
INVENTORY = "/fba/inventory/v1/summaries"


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Amazon:
    """Scripted fake for both the LWA token endpoint and the SP-API."""

    def __init__(self, responses=None, token_responses=None):
        self.responses = list(responses or [])          # SP-API responses, consumed in order
        self.token_responses = list(token_responses or [])
        self.requests: list[httpx.Request] = []
        self.token_requests: list[httpx.Request] = []

    def sp(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        r = self.responses.pop(0) if self.responses else httpx.Response(200, json={"ok": True})
        if isinstance(r, Exception):
            raise r
        return r

    def lwa(self, request: httpx.Request) -> httpx.Response:
        self.token_requests.append(request)
        if self.token_responses:
            r = self.token_responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        return httpx.Response(200, json={"access_token": f"{ACCESS}-{len(self.token_requests)}",
                                         "token_type": "bearer", "expires_in": 3600})


def make_client(tmp_path, amazon: Amazon, ft: FakeTime | None = None, **settings):
    ft = ft or FakeTime()
    s = make_settings(tmp_path, app_mode="live", sp_api_lwa_client_id=CLIENT_ID,
                      sp_api_lwa_client_secret=CLIENT_SECRET, sp_api_refresh_token=REFRESH,
                      **settings)
    return build_sp_api_http_client(
        s, limiter=shared_limiter(s, ft), transport=httpx.MockTransport(amazon.sp),
        lwa_transport=httpx.MockTransport(amazon.lwa), clock=ft.clock, sleep=ft.sleep,
        rng=lambda: 1.0)


def shared_limiter(s, ft: FakeTime) -> SharedRateLimiter:
    """The database-backed limiter on a temporary database (fake time doubles as wall clock)."""
    engine = make_engine(s.resolved_database_url)
    init_db(engine, s.data_source)
    return SharedRateLimiter(make_session_factory(engine), clock=ft.clock, sleep=ft.sleep)


def err(code: str, message: str, details: str = "") -> dict:
    return {"errors": [{"code": code, "message": message, "details": details}]}


# --- LWA tokens ----------------------------------------------------------------------------


def test_token_exchange_request_is_correct(tmp_path):
    amazon = Amazon()
    make_client(tmp_path, amazon).get("getInventorySummaries", INVENTORY)
    (req,) = amazon.token_requests
    assert req.method == "POST" and str(req.url) == LWA_TOKEN_URL
    assert req.headers["content-type"].startswith("application/x-www-form-urlencoded")
    form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
    assert form == {"grant_type": "refresh_token", "refresh_token": REFRESH,
                    "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}


def test_sp_api_request_headers(tmp_path):
    amazon = Amazon()
    make_client(tmp_path, amazon).get("searchListingsItems", LISTINGS,
                                      {"marketplaceIds": "ATVPDKIKX0DER"})
    (req,) = amazon.requests
    assert str(req.url).startswith("https://sellingpartnerapi-na.amazon.com" + LISTINGS)
    assert req.headers["x-amz-access-token"] == f"{ACCESS}-1"
    assert req.headers["user-agent"].startswith("FBAManager/")
    assert re.fullmatch(r"\d{8}T\d{6}Z", req.headers["x-amz-date"])
    assert "authorization" not in req.headers  # no AWS SigV4 since Oct 2023


def test_token_is_cached_then_refreshed_before_expiry(tmp_path):
    amazon, ft = Amazon(), FakeTime()
    c = make_client(tmp_path, amazon, ft)
    c.get("getInventorySummaries", INVENTORY)
    ft.now += 3000  # 50 min: still more than 5 min left
    c.get("getInventorySummaries", INVENTORY)
    assert len(amazon.token_requests) == 1
    ft.now += 400   # within the 5-minute refresh margin
    c.get("getInventorySummaries", INVENTORY)
    assert len(amazon.token_requests) == 2
    assert amazon.requests[-1].headers["x-amz-access-token"] == f"{ACCESS}-2"


@pytest.mark.parametrize("response, error", [
    (httpx.Response(400, json={"error": "invalid_grant", "error_description": "revoked"}),
     SpApiAuthError),
    (httpx.Response(401, json={"error": "invalid_client"}), SpApiAuthError),
    (httpx.Response(200, json={"access_token": "", "token_type": "bearer", "expires_in": 3600}),
     SpApiAuthError),
    (httpx.Response(200, json={"access_token": "x", "token_type": "mac", "expires_in": 3600}),
     SpApiAuthError),
    (httpx.Response(200, text="<html>oops</html>"), SpApiAuthError),
])
def test_bad_token_responses_are_permanent_and_never_echo_secrets(tmp_path, response, error):
    amazon = Amazon(token_responses=[response])
    with pytest.raises(error) as exc:
        make_client(tmp_path, amazon).get("getInventorySummaries", INVENTORY)
    assert not amazon.requests  # the SP-API was never called
    for secret in (CLIENT_SECRET, REFRESH, CLIENT_ID):
        assert secret not in str(exc.value)


def test_lwa_outage_is_retried_then_transient(tmp_path):
    amazon = Amazon(token_responses=[httpx.Response(503), httpx.ConnectTimeout("t")])
    c = make_client(tmp_path, amazon)
    c.get("getInventorySummaries", INVENTORY)  # third token attempt succeeds
    assert len(amazon.token_requests) == 3 and len(amazon.requests) == 1
    amazon2 = Amazon(token_responses=[httpx.Response(500)] * 10)
    with pytest.raises(LwaUnavailable):
        make_client(tmp_path, amazon2, sp_api_max_retries=2).get("getInventorySummaries",
                                                                  INVENTORY)
    assert len(amazon2.token_requests) == 3


def test_lwa_client_can_only_post_to_the_token_url():
    inner = httpx.MockTransport(lambda r: httpx.Response(200))
    with httpx.Client(transport=TokenEndpointOnlyTransport(inner)) as h:
        for method, url in [("GET", LWA_TOKEN_URL), ("POST", "https://evil.example/auth/o2/token"),
                            ("POST", "https://api.amazon.com/other")]:
            with pytest.raises(PermanentIntegrationError, match="Blocked"):
                h.request(method, url)


# --- read-only guarantees ------------------------------------------------------------------


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def test_transport_rejects_every_non_get_method(method):
    sent = []
    inner = httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200))
    with httpx.Client(transport=ReadOnlyTransport(inner)) as h:
        with pytest.raises(ReadOnlyViolation, match=f"Blocked {method}"):
            h.request(method, "https://sellingpartnerapi-na.amazon.com" + LISTINGS)
    assert sent == []  # nothing left the process


def test_client_exposes_no_write_methods(tmp_path):
    c = make_client(tmp_path, Amazon())
    public = {n for n in dir(c) if not n.startswith("_")}
    assert public == {"get", "close", "base_url", "tokens", "max_retries", "max_wait", "limiter",
                      "user_agent"}


@pytest.mark.parametrize("operation, path", [
    ("putListingsItem", LISTINGS), ("patchListingsItem", LISTINGS), ("getOrders", "/orders/v0/orders"),
    ("searchOrders", "/orders/v0/orders"), ("searchListingsItems", "/listings/2021-08-01/items/x/y"),
    ("getInventorySummaries", INVENTORY + "/../../admin")])
def test_only_allow_listed_operations_and_paths(tmp_path, operation, path):
    amazon = Amazon()
    with pytest.raises(ValueError):
        make_client(tmp_path, amazon).get(operation, path)
    assert not amazon.requests


@pytest.mark.parametrize("included", ["BUYER", "recipient", "FULFILLMENT,BUYER",
                                      ["PROCEEDS", "RECIPIENT"]])
def test_buyer_and_recipient_data_can_never_be_requested(tmp_path, included):
    amazon = Amazon()
    with pytest.raises(ValueError, match="personal data"):
        make_client(tmp_path, amazon).get("searchOrders", ORDERS, {"includedData": included})
    assert not amazon.requests and not amazon.token_requests


def test_allowed_operations_match_requested_roles():
    assert {op.role for op in OPERATIONS.values()} == {"Inventory and Order Tracking",
                                                       "Amazon Fulfillment"}
    assert set(OPERATIONS) == {"searchListingsItems", "searchOrders", "getInventorySummaries"}


# --- rate limiting -------------------------------------------------------------------------


def test_documented_burst_then_steady_rate(tmp_path):
    amazon, ft = Amazon(), FakeTime()
    c = make_client(tmp_path, amazon, ft, sp_api_max_wait_seconds=600)
    for _ in range(20):                       # searchOrders burst = 20
        c.get("searchOrders", ORDERS)
    assert ft.sleeps == []
    c.get("searchOrders", ORDERS)             # 21st waits ~1/0.0056 s
    assert ft.sleeps == [pytest.approx(1 / 0.0056, rel=1e-3)]


def test_wait_beyond_budget_stops_without_sending(tmp_path):
    amazon, ft = Amazon(), FakeTime()
    c = make_client(tmp_path, amazon, ft, sp_api_max_wait_seconds=60)
    for _ in range(20):
        c.get("searchOrders", ORDERS)
    with pytest.raises(SpApiRateLimited, match="next run will continue"):
        c.get("searchOrders", ORDERS)
    assert len(amazon.requests) == 20 and ft.sleeps == []


def test_rate_limit_header_updates_the_bucket(tmp_path):
    amazon = Amazon([httpx.Response(200, json={}, headers={"x-amzn-RateLimit-Limit": "0.5"})])
    c = make_client(tmp_path, amazon)
    r = c.get("getInventorySummaries", INVENTORY)
    assert r.rate_limit == 0.5 and c.limiter.rate(OPERATIONS["getInventorySummaries"]) == 0.5
    for bad in ("abc", "-1", "0"):
        c.limiter.observe_limit(OPERATIONS["getInventorySummaries"], bad)
    assert c.limiter.rate(OPERATIONS["getInventorySummaries"]) == 0.5


def test_operations_have_independent_buckets(tmp_path):
    amazon, ft = Amazon(), FakeTime()
    c = make_client(tmp_path, amazon, ft)
    for _ in range(2):
        c.get("getInventorySummaries", INVENTORY)
    for _ in range(5):
        c.get("searchListingsItems", LISTINGS)
    assert ft.sleeps == []


# --- retries and error classification ------------------------------------------------------


def test_429_then_success_backs_off_and_drains_bucket(tmp_path):
    amazon, ft = Amazon([httpx.Response(429, json=err("QuotaExceeded", "slow down")),
                         httpx.Response(200, json={"items": []})]), FakeTime()
    r = make_client(tmp_path, amazon, ft).get("searchListingsItems", LISTINGS)
    assert r.data == {"items": []} and len(amazon.requests) == 2
    assert ft.sleeps and ft.sleeps[0] == pytest.approx(1.0)  # backoff 1s (rng=1.0 -> 100%)


def test_throttled_slow_operation_stops_instead_of_blocking_the_job(tmp_path):
    """A 429 on searchOrders (~1 call per 3 min) needs a wait beyond the default 120 s budget,
    so the client stops after one request and the job resumes on its next run."""
    amazon, ft = Amazon([httpx.Response(429)] * 3), FakeTime()
    with pytest.raises(SpApiRateLimited, match="budget"):
        make_client(tmp_path, amazon, ft).get("searchOrders", ORDERS)
    assert len(amazon.requests) == 1 and max(ft.sleeps, default=0) < 120


@pytest.mark.parametrize("status, error", [(429, SpApiRateLimited), (500, SpApiServerError),
                                           (503, SpApiServerError), (504, SpApiServerError)])
def test_retries_are_bounded(tmp_path, status, error):
    amazon = Amazon([httpx.Response(status, json=err("X", "y"))] * 10)
    with pytest.raises(error) as exc:
        make_client(tmp_path, amazon, sp_api_max_retries=3,
                    sp_api_max_wait_seconds=600).get("searchListingsItems", LISTINGS)
    assert len(amazon.requests) == 4  # 1 try + 3 retries, never more
    assert isinstance(exc.value, TransientIntegrationError)


def test_backoff_grows_and_is_capped(tmp_path):
    amazon, ft = Amazon([httpx.Response(503)] * 9), FakeTime()
    with pytest.raises(SpApiServerError):
        make_client(tmp_path, amazon, ft, sp_api_max_retries=8,
                    sp_api_max_wait_seconds=600).get("searchListingsItems", LISTINGS)
    backoffs = [s for s in ft.sleeps if s >= 1.0]
    assert backoffs[:5] == [1.0, 2.0, 4.0, 8.0, 16.0] and max(backoffs) == 30.0


def test_network_errors_are_retried(tmp_path):
    amazon = Amazon([httpx.ReadTimeout("t"), httpx.ConnectError("c"),
                     httpx.Response(200, json={"ok": 1})])
    assert make_client(tmp_path, amazon).get("searchListingsItems", LISTINGS).data == {"ok": 1}


@pytest.mark.parametrize("status", [400, 404, 413, 422])
def test_client_errors_are_permanent_and_not_retried(tmp_path, status):
    amazon = Amazon([httpx.Response(status, json=err("InvalidInput", "bad marketplaceIds"),
                                    headers={"x-amzn-RequestId": "req-123"})])
    with pytest.raises(SpApiRequestError) as exc:
        make_client(tmp_path, amazon).get("searchListingsItems", LISTINGS)
    assert len(amazon.requests) == 1
    assert "InvalidInput" in str(exc.value) and "req-123" in str(exc.value)


def test_expired_access_token_forces_one_refresh(tmp_path):
    amazon = Amazon([httpx.Response(403, json=err("Unauthorized", "Access to requested resource "
                                                  "is denied.", "The access token you provided "
                                                  "has expired.")),
                     httpx.Response(200, json={"ok": 1})])
    c = make_client(tmp_path, amazon)
    assert c.get("searchListingsItems", LISTINGS).data == {"ok": 1}
    assert len(amazon.token_requests) == 2
    assert amazon.requests[1].headers["x-amz-access-token"] == f"{ACCESS}-2"


def test_persistent_401_is_an_auth_error_after_one_refresh(tmp_path):
    amazon = Amazon([httpx.Response(401, json=err("Unauthorized", "bad token"))] * 5)
    with pytest.raises(SpApiAuthError):
        make_client(tmp_path, amazon).get("searchListingsItems", LISTINGS)
    assert len(amazon.requests) == 2 and len(amazon.token_requests) == 2


def test_403_without_token_problem_is_access_denied_with_role_hint(tmp_path):
    amazon = Amazon([httpx.Response(403, json=err("Unauthorized", "Access to requested resource "
                                                  "is denied."),
                                    headers={"x-amzn-RequestId": "req-9"})])
    with pytest.raises(SpApiAccessDenied) as exc:
        make_client(tmp_path, amazon).get("getInventorySummaries", INVENTORY)
    assert "Amazon Fulfillment" in str(exc.value) and "req-9" in str(exc.value)
    assert len(amazon.requests) == 1 and len(amazon.token_requests) == 1


@pytest.mark.parametrize("response", [httpx.Response(200, text="not json"),
                                      httpx.Response(200, json=[1, 2, 3]),
                                      httpx.Response(200, json="string")])
def test_non_object_success_bodies_are_rejected(tmp_path, response):
    with pytest.raises(SpApiUnexpectedResponse, match="Nothing was saved"):
        make_client(tmp_path, Amazon([response])).get("searchListingsItems", LISTINGS)


def test_redirects_are_not_followed(tmp_path):
    amazon = Amazon([httpx.Response(302, headers={"location": "https://evil.example/"})])
    with pytest.raises(SpApiRequestError):
        make_client(tmp_path, amazon).get("searchListingsItems", LISTINGS)
    assert len(amazon.requests) == 1


# --- configuration -------------------------------------------------------------------------


def test_missing_credentials_name_the_variables_not_values(tmp_path):
    s = make_settings(tmp_path, app_mode="live", sp_api_lwa_client_id=CLIENT_ID)
    with pytest.raises(IntegrationNotConfigured) as exc:
        build_sp_api_http_client(s, limiter=None)   # refused before the limiter is used
    assert "SP_API_LWA_CLIENT_SECRET" in str(exc.value) and CLIENT_ID not in str(exc.value)


@pytest.mark.parametrize("endpoint", ["http://sellingpartnerapi-na.amazon.com",
                                      "https://sellingpartnerapi-na.amazon.com.evil.example",
                                      "https://evil.example", "https://sellingpartnerapi-xx.amazon.com"])
def test_endpoint_override_only_accepts_amazon_sp_api_hosts(tmp_path, endpoint):
    with pytest.raises(ValidationError):
        make_settings(tmp_path, sp_api_endpoint=endpoint)


def test_sandbox_endpoint_is_accepted(tmp_path):
    s = make_settings(tmp_path, sp_api_endpoint="https://sandbox.sellingpartnerapi-na.amazon.com")
    assert s.sp_api_base_url == "https://sandbox.sellingpartnerapi-na.amazon.com"
    assert make_settings(tmp_path, sp_api_region="eu").sp_api_base_url.endswith("-eu.amazon.com")
    with pytest.raises(ValidationError):
        make_settings(tmp_path, sp_api_region="mars")


# --- secrets never reach logs --------------------------------------------------------------


def test_client_logs_contain_no_secrets(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="fba")
    amazon = Amazon([httpx.Response(429), httpx.Response(200, json={"ok": 1})])
    make_client(tmp_path, amazon, sp_api_max_wait_seconds=600).get(
        "searchOrders", ORDERS, {"lastUpdatedAfter": "2026-10-01"})
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "op=searchOrders" in text
    for secret in (CLIENT_SECRET, REFRESH, ACCESS, CLIENT_ID):
        assert secret not in text


def test_redacting_formatter_scrubs_tokens_and_registered_secrets():
    LwaTokenProvider(client_id=SecretStr(CLIENT_ID), client_secret=SecretStr("plain-secret-value"),
                     refresh_token=SecretStr(REFRESH))
    fmt = RedactingFormatter("%(message)s")
    rec = logging.LogRecord("fba", logging.ERROR, __file__, 1,
                            "secret=%s refresh=%s token=Atza|abc.DEF-123 cs=amzn1.oa2-cs.v1.xyz "
                            "form=client_secret=hunter2&x=1", ("plain-secret-value", REFRESH), None)
    out = fmt.format(rec)
    for leaked in ("plain-secret-value", REFRESH, "Atza|abc", "amzn1.oa2-cs.v1.xyz", "hunter2"):
        assert leaked not in out
    assert out.count(REDACTED) >= 5


def test_redaction_covers_exception_tracebacks():
    fmt = RedactingFormatter("%(message)s")
    try:
        raise RuntimeError(f"boom with {ACCESS}")
    except RuntimeError:
        import sys
        rec = logging.LogRecord("fba", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
    assert ACCESS not in fmt.format(rec) and "boom with" in fmt.format(rec)
    assert redact("nothing secret here") == "nothing secret here"
