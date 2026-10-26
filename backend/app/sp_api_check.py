"""`python -m app.cli sp-api-check` - read-only verification of SP-API access.

Two separate stages, because they prove different things:
  1. Token exchange (Login with Amazon): the LWA client id/secret and refresh token are accepted.
     This does NOT prove the seller authorized the app for this marketplace, or that any role
     is granted.
  2. API authorization: ONE minimal, documented, read-only request to an approved operation.
     Only this stage proves that the seller account and the required role are authorized.

Safety:
  * Without --confirm nothing is sent: the planned request is printed and the exit code is
    NOT_RUN (non-zero, so it can never be mistaken for a passing check).
  * GET only (enforced by the HTTP core); never orders, never buyer/recipient data.
  * Output contains statuses, request ids and record counts only - never credentials, tokens,
    authorization headers or response bodies. Every line also passes through redact().
  * Retries follow the existing bounded client policy; nothing is repeated beyond it.
  * Sync jobs and mock data are not touched. With --confirm, the configured database is opened
    only for the shared SP-API rate limits (api_rate_limits), so this check and the running app
    never both spend the same allowance. Without --confirm nothing is opened.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx

from app.config import Settings
from app.db import init_db, make_engine, make_session_factory
from app.integrations.base import IntegrationNotConfigured
from app.integrations.sp_api.auth import LwaUnavailable, SpApiAuthError
from app.integrations.sp_api.http import (
    OPERATIONS,
    ReadOnlyViolation,
    SpApiAccessDenied,
    SpApiRateLimited,
    SpApiRequestError,
    SpApiServerError,
    SharedRateLimiter,
    SpApiUnexpectedResponse,
    build_sp_api_http_client,
)
from app.integrations.sp_api.mapping import parse_inventory_page, parse_listings_page
from app.redaction import redact

# Exit codes (documented in docs/SP_API_SETUP.md)
OK = 0
CONFIG_MISSING = 2
TOKEN_REJECTED = 3
TOKEN_SERVICE_UNAVAILABLE = 4
API_ACCESS_DENIED = 5
API_UNAVAILABLE = 6          # throttled, timeouts, 5xx after bounded retries
API_BAD_RESPONSE = 7         # 4xx request error or a body that is not a valid JSON object
SCHEMA_MISMATCH = 8          # access works, but records do not match the documented schema
NOT_RUN = 9                  # --confirm not given: nothing was sent

CHECKS = {
    # name: (operation, role it verifies)
    "listings": ("searchListingsItems", "Inventory and Order Tracking"),
    "inventory": ("getInventorySummaries", "Amazon Fulfillment"),
}


def _plan(settings: Settings, check: str) -> tuple[str, str, dict]:
    op = CHECKS[check][0]
    mp = settings.sp_api_marketplace_id
    if check == "listings":
        return op, f"/listings/2021-08-01/items/{settings.sp_api_seller_id}", {
            "marketplaceIds": mp, "includedData": "summaries", "pageSize": 1}
    return op, "/fba/inventory/v1/summaries", {
        "granularityType": "Marketplace", "granularityId": mp, "marketplaceIds": mp,
        "details": "true"}


def _shared_limiter(settings: Settings, client_kwargs: dict) -> SharedRateLimiter:
    """The same database-backed rate limits the API server and scheduler use, so this check
    never spends allowance they think they have. Opens (and if needed creates / migrates, with a
    backup) the configured database; only the api_rate_limits table is written."""
    if settings.mock_locked:  # refuse before touching any database (same message as the client)
        raise IntegrationNotConfigured(
            "This build is mock-locked: the SP-API client is disabled and cannot contact Amazon.")
    engine = make_engine(settings.resolved_database_url)
    init_db(engine, settings.data_source, backup_dir=settings.resolved_backup_dir)
    kwargs = {k: client_kwargs[k] for k in ("clock", "sleep") if k in client_kwargs}
    return SharedRateLimiter(make_session_factory(engine), **kwargs)


def run_check(settings: Settings, *, check: str = "listings", confirm: bool = False,
              out: Callable[[str], None] = print,
              transport: httpx.BaseTransport | None = None,
              lwa_transport: httpx.BaseTransport | None = None, **client_kwargs) -> int:
    def say(line: str = "") -> None:
        out(redact(line))

    operation, role = CHECKS[check]
    say("SP-API access check (read-only)")
    say(f"  endpoint:    {settings.sp_api_base_url}")
    say(f"  marketplace: {settings.sp_api_marketplace_id}")

    # -- stage 0: configuration (names only, never values) -----------------------------------
    missing = [env for env, value in (
        ("SP_API_LWA_CLIENT_ID", settings.sp_api_lwa_client_id),
        ("SP_API_LWA_CLIENT_SECRET", settings.sp_api_lwa_client_secret),
        ("SP_API_REFRESH_TOKEN", settings.sp_api_refresh_token)) if value is None]
    if check == "listings" and not settings.sp_api_seller_id:
        missing.append("SP_API_SELLER_ID")
    if missing:
        say(f"FAILED  configuration: missing {', '.join(missing)}. Nothing was sent.")
        return CONFIG_MISSING

    op_name, path, params = _plan(settings, check)
    shown = path.replace(settings.sp_api_seller_id or "", "<SP_API_SELLER_ID>")
    say(f"  request:     GET {shown}  ({op_name}; verifies the '{role}' role)")
    say(f"  parameters:  {', '.join(f'{k}={v}' for k, v in params.items())}")
    if not confirm:
        say("NOT RUN  nothing was sent. Re-run with --confirm to contact Amazon "
            "(1 token exchange + 1 read request, plus bounded retries on errors).")
        return NOT_RUN

    try:
        limiter = _shared_limiter(settings, client_kwargs)
        client = build_sp_api_http_client(settings, limiter=limiter, transport=transport,
                                          lwa_transport=lwa_transport, **client_kwargs)
    except IntegrationNotConfigured as e:
        say(f"FAILED  configuration: {e}")
        return CONFIG_MISSING

    try:
        # -- stage 1: token exchange ----------------------------------------------------------
        try:
            client.tokens.token()
        except SpApiAuthError as e:
            say(f"FAILED  1/2 token exchange: {e}")
            say("        API access was not attempted.")
            return TOKEN_REJECTED
        except LwaUnavailable as e:
            say(f"FAILED  1/2 token exchange: Login with Amazon unavailable ({e}). Try later.")
            return TOKEN_SERVICE_UNAVAILABLE
        say("OK      1/2 token exchange: Login with Amazon accepted the credentials.")
        say("        This does NOT yet prove the seller authorized this app or that any role "
            "is granted.")

        # -- stage 2: one minimal read-only request -------------------------------------------
        try:
            resp = client.get(op_name, path, params)
        except SpApiAccessDenied as e:
            say(f"FAILED  2/2 API authorization: {e}")
            return API_ACCESS_DENIED
        except SpApiAuthError as e:
            say(f"FAILED  2/2 API authorization: {e}")
            return API_ACCESS_DENIED
        except (SpApiRateLimited, SpApiServerError, LwaUnavailable) as e:
            say(f"FAILED  2/2 API authorization could not be determined: {e}")
            return API_UNAVAILABLE
        except (SpApiRequestError, SpApiUnexpectedResponse) as e:
            say(f"FAILED  2/2 API request: {e}")
            return API_BAD_RESPONSE
        except ReadOnlyViolation as e:  # cannot happen with the fixed plan; fail closed anyway
            say(f"FAILED  2/2 refused by the read-only guard: {e}")
            return API_BAD_RESPONSE

        try:
            page = (parse_listings_page(resp.data, marketplace_id=settings.sp_api_marketplace_id)
                    if check == "listings" else parse_inventory_page(resp.data))
        except (SpApiUnexpectedResponse, ValueError) as e:
            say(f"FAILED  2/2 response structure: {e}")
            return API_BAD_RESPONSE

        say(f"OK      2/2 API authorization: {op_name} answered (request id "
            f"{resp.request_id or 'n/a'}). The seller authorization and the '{role}' role work "
            "for this marketplace.")
        say(f"        first page: {len(page.records)} valid record(s), {len(page.rejected)} "
            "rejected (contents not shown).")
        if page.rejected:
            for r in page.rejected[:5]:
                say(f"        rejected {r.kind} {r.key}: {', '.join(r.reasons)}")
            say("FAILED  response does not match the documented schema; review "
                "docs/SP_API_SCHEMA_ASSUMPTIONS.md before running live syncs.")
            return SCHEMA_MISMATCH
        say("PASSED  read-only access verified for this one operation. Other operations and "
            "roles are not covered by this check.")
        return OK
    finally:
        client.close()


__all__ = ["CHECKS", "OPERATIONS", "run_check"]
