"""sp-api-check: mocked HTTP only (httpx.MockTransport). Never contacts Amazon."""

import re
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app import cli
from app import sp_api_check as chk
from tests.conftest import make_settings

CLIENT_ID = "amzn1.application-oa2-client.FAKE-ID-0001"
CLIENT_SECRET = "amzn1.oa2-cs.v1.FAKE-SECRET-NOT-REAL-0001"
REFRESH = "Atzr|FAKE-REFRESH-NOT-REAL-0001"
ACCESS = "Atza|FAKE-ACCESS-NOT-REAL-0001"
SELLER = "A1FAKESELLER00"
SECRETS = (CLIENT_ID, CLIENT_SECRET, REFRESH, ACCESS, SELLER)
CREDS = dict(sp_api_lwa_client_id=CLIENT_ID, sp_api_lwa_client_secret=CLIENT_SECRET,
             sp_api_refresh_token=REFRESH, sp_api_seller_id=SELLER)


class FakeTime:
    def __init__(self):
        self.now = 1000.0

    def clock(self):
        return self.now

    def sleep(self, s):
        self.now += s


class Amazon:
    def __init__(self, api=None, token=None):
        self.api = list(api or [httpx.Response(200, json={"numberOfResults": 0, "items": []})])
        self.token = token or httpx.Response(200, json={"access_token": ACCESS,
                                                        "token_type": "bearer",
                                                        "expires_in": 3600})
        self.api_requests: list[httpx.Request] = []
        self.token_requests: list[httpx.Request] = []

    def handle_token(self, request):
        self.token_requests.append(request)
        if isinstance(self.token, Exception):
            raise self.token
        return self.token

    def handle_api(self, request):
        self.api_requests.append(request)
        r = self.api.pop(0) if len(self.api) > 1 else self.api[0]
        if isinstance(r, Exception):
            raise r
        return r


def run(tmp_path, amazon, *, confirm=True, check="listings", **settings):
    lines: list[str] = []
    s = make_settings(tmp_path, **{**CREDS, **settings})
    ft = FakeTime()
    code = chk.run_check(s, check=check, confirm=confirm, out=lines.append,
                         transport=httpx.MockTransport(amazon.handle_api),
                         lwa_transport=httpx.MockTransport(amazon.handle_token),
                         clock=ft.clock, sleep=ft.sleep, rng=lambda: 1.0)
    return code, "\n".join(lines)


def assert_no_secrets(text):
    for secret in SECRETS:
        assert secret not in text
    # no header-shaped lines (the stage label "API authorization:" is not a header)
    assert not re.search(r"(?im)^\s*(authorization|x-amz-access-token)\s*:", text)
    assert "x-amz-access-token" not in text.lower() and "bearer " not in text.lower()


def listing_item(sku="SYN-A"):
    return {"sku": sku, "summaries": [{"marketplaceId": "ATVPDKIKX0DER", "productType": "SHIRT",
                                       "status": ["BUYABLE"], "itemName": "SECRET-LOOKING-TITLE",
                                       "createdDate": "2026-01-01T00:00:00Z",
                                       "lastUpdatedDate": "2026-01-01T00:00:00Z"}]}


# --- safe defaults -------------------------------------------------------------------------


def test_without_confirm_nothing_is_sent_and_exit_is_nonzero(tmp_path):
    amazon = Amazon()
    code, out = run(tmp_path, amazon, confirm=False)
    assert code == chk.NOT_RUN != 0
    assert amazon.api_requests == [] and amazon.token_requests == []
    assert "NOT RUN" in out and "GET /listings/2021-08-01/items/<SP_API_SELLER_ID>" in out
    assert "pageSize=1" in out and "includedData=summaries" in out
    assert_no_secrets(out)


@pytest.mark.parametrize("missing", ["sp_api_lwa_client_id", "sp_api_lwa_client_secret",
                                     "sp_api_refresh_token", "sp_api_seller_id"])
def test_missing_or_incomplete_credentials_fail_safely(tmp_path, missing):
    amazon = Amazon()
    code, out = run(tmp_path, amazon, **{missing: None})
    assert code == chk.CONFIG_MISSING
    assert missing.upper() in out and "Nothing was sent" in out
    assert amazon.api_requests == [] and amazon.token_requests == []
    assert_no_secrets(out)


def test_inventory_check_does_not_need_seller_id(tmp_path):
    amazon = Amazon(api=[httpx.Response(200, json={"payload": {"inventorySummaries": []}})])
    code, _ = run(tmp_path, amazon, check="inventory", sp_api_seller_id=None)
    assert code == chk.OK


# --- stage 1: token exchange ---------------------------------------------------------------


@pytest.mark.parametrize("response", [
    httpx.Response(400, json={"error": "invalid_grant",
                              "error_description": f"bad token {REFRESH}"}),
    httpx.Response(401, json={"error": "invalid_client"}),
    httpx.Response(200, json={"access_token": "", "token_type": "bearer", "expires_in": 3600})])
def test_token_failure_stops_before_any_api_call(tmp_path, response):
    amazon = Amazon(token=response)
    code, out = run(tmp_path, amazon)
    assert code == chk.TOKEN_REJECTED
    assert "FAILED  1/2 token exchange" in out and "API access was not attempted" in out
    assert amazon.api_requests == []
    assert_no_secrets(out)


def test_token_service_outage_is_distinct(tmp_path):
    amazon = Amazon(token=httpx.Response(503))
    code, out = run(tmp_path, amazon, sp_api_max_retries=2)
    assert code == chk.TOKEN_SERVICE_UNAVAILABLE and amazon.api_requests == []


# --- stage 2: token OK but API access fails -------------------------------------------------


def err(code, message, details=""):
    return {"errors": [{"code": code, "message": message, "details": details}]}


def test_token_ok_but_role_missing_is_reported_as_authorization_failure(tmp_path):
    amazon = Amazon(api=[httpx.Response(403, json=err("Unauthorized", "Access to requested "
                                                      "resource is denied."),
                                        headers={"x-amzn-RequestId": "req-403"})])
    code, out = run(tmp_path, amazon)
    assert code == chk.API_ACCESS_DENIED
    assert "OK      1/2 token exchange" in out and "does NOT yet prove" in out
    assert "FAILED  2/2 API authorization" in out
    assert "Inventory and Order Tracking" in out and "req-403" in out
    assert len(amazon.api_requests) == 1          # 403 is never retried
    assert_no_secrets(out)


def test_persistent_401_after_one_refresh_is_authorization_failure(tmp_path):
    amazon = Amazon(api=[httpx.Response(401, json=err("Unauthorized", "invalid token"))])
    code, out = run(tmp_path, amazon)
    assert code == chk.API_ACCESS_DENIED and len(amazon.api_requests) == 2


@pytest.mark.parametrize("response", [httpx.Response(429), httpx.Response(503),
                                      httpx.ReadTimeout("t")])
def test_throttling_timeouts_and_outages_are_bounded_and_nonzero(tmp_path, response):
    amazon = Amazon(api=[response])
    code, out = run(tmp_path, amazon, sp_api_max_retries=2, sp_api_max_wait_seconds=600)
    assert code == chk.API_UNAVAILABLE and "could not be determined" in out
    assert len(amazon.api_requests) == 3          # 1 + bounded retries, never more
    assert_no_secrets(out)


@pytest.mark.parametrize("response", [
    httpx.Response(200, text="<html>not json</html>"),
    httpx.Response(200, json={"unexpected": True}),
    httpx.Response(400, json=err("InvalidInput", "Invalid sellerId"))])
def test_malformed_or_rejected_requests_fail(tmp_path, response):
    code, out = run(tmp_path, Amazon(api=[response]))
    assert code == chk.API_BAD_RESPONSE and "FAILED  2/2" in out


def test_schema_mismatch_is_reported_without_values(tmp_path):
    bad = listing_item()
    del bad["summaries"][0]["productType"]
    amazon = Amazon(api=[httpx.Response(200, json={"numberOfResults": 1, "items": [bad]})])
    code, out = run(tmp_path, amazon)
    assert code == chk.SCHEMA_MISMATCH
    assert "OK      2/2 API authorization" in out and "productType" in out
    assert "SECRET-LOOKING-TITLE" not in out


# --- success --------------------------------------------------------------------------------


def test_successful_listings_check_makes_exactly_one_minimal_get(tmp_path):
    amazon = Amazon(api=[httpx.Response(200, json={"numberOfResults": 42,
                                                   "items": [listing_item()]},
                                        headers={"x-amzn-RequestId": "req-ok"})])
    code, out = run(tmp_path, amazon)
    assert code == chk.OK and "PASSED" in out and "req-ok" in out
    (req,) = amazon.api_requests
    assert req.method == "GET" and req.url.path == f"/listings/2021-08-01/items/{SELLER}"
    q = parse_qs(urlparse(str(req.url)).query)
    assert q == {"marketplaceIds": ["ATVPDKIKX0DER"], "includedData": ["summaries"],
                 "pageSize": ["1"]}
    assert "1 valid record(s)" in out and "SECRET-LOOKING-TITLE" not in out  # no bodies shown
    assert "SYN-A" not in out
    assert_no_secrets(out)


def test_successful_inventory_check(tmp_path):
    body = {"payload": {"inventorySummaries": [{"sellerSku": "SYN-A",
                                                "inventoryDetails": {"fulfillableQuantity": 3}}]}}
    amazon = Amazon(api=[httpx.Response(200, json=body)])
    code, out = run(tmp_path, amazon, check="inventory")
    assert code == chk.OK and "Amazon Fulfillment" in out
    (req,) = amazon.api_requests
    assert req.method == "GET" and req.url.path == "/fba/inventory/v1/summaries"


def test_check_never_calls_orders_and_never_requests_personal_data(tmp_path):
    for check in chk.CHECKS:
        amazon = Amazon(api=[httpx.Response(200, json={"items": [], "numberOfResults": 0,
                                                       "payload": {"inventorySummaries": []}})])
        run(tmp_path, amazon, check=check)
        for req in amazon.api_requests:
            assert "/orders/" not in req.url.path
            assert "BUYER" not in str(req.url) and "RECIPIENT" not in str(req.url)
    assert {op for op, _ in chk.CHECKS.values()} == {"searchListingsItems",
                                                     "getInventorySummaries"}


# --- CLI wiring -----------------------------------------------------------------------------


def test_cli_exit_codes_and_no_database_touched(tmp_path, monkeypatch, capsys):
    s = make_settings(tmp_path, **CREDS)
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["sp-api-check"]) == chk.NOT_RUN               # plan only, no network
    no_creds = make_settings(tmp_path)
    monkeypatch.setattr(cli, "get_settings", lambda: no_creds)
    assert cli.main(["sp-api-check", "--confirm"]) == chk.CONFIG_MISSING
    out = capsys.readouterr().out
    assert_no_secrets(out)
    assert not list((tmp_path / "data").glob("*.db"))              # no database created
