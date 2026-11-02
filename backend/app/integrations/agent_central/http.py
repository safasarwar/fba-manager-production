"""Read-only HTTP core for Agent Central's REST API v1.

Contract source: docs/vendor/agent-central/openapi-v1.json (OpenAPI 3.1.0, SHA-256 4c64cc69…),
reviewed in docs/vendor/agent-central/REVIEW-openapi-v1-2026-10-30.md (cited as R1-R9).
Every endpoint and query parameter used here is checked against that file by
tests/test_agent_central.py, so nothing undocumented can be requested.

Guarantees:
  * Read-only: the transport refuses every method except GET, and any host other than the
    document's only server, before anything is sent. There is no write method anywhere.
  * Envelope: a 2xx answer must be a JSON object with `data` and `meta`, and `meta` must carry
    the required ResponseMeta fields with version "v1". Anything else is refused as malformed
    (a SuspectDataError: the run is "suspect" and nothing is saved).
  * Errors are classified by the documented ErrorEnvelope `code` (10 values). A body without a
    usable envelope is classified by HTTP status alone; an unknown code is never guessed at.
  * Retries are bounded, for reads only, with exponential backoff and jitter: network errors,
    timeouts, `rate_limited`, `upstream_unavailable`, `internal_error` and 5xx.
  * HTTP 429: the vendor states (in writing; the OpenAPI documents no 429 or headers) that 429
    carries `Retry-After`, `X-RateLimit-Limit` and `X-RateLimit-Remaining`. `rate_limited` waits
    `Retry-After` plus jitter, blocking the shared bucket for every process; a wait beyond
    AGENT_CENTRAL_MAX_WAIT_SECONDS is not waited out in-process (the run stops, the next resumes).
    A missing or invalid header falls back to our own backoff. `quota_exceeded` is never retried
    within the request. The X-RateLimit values are logged as integers only and never used to
    retune the bucket (their unit is undocumented).
  * Rate limits: one token bucket for the key, shared by every process through the database
    (the same SharedRateLimiter as the SP-API client). A 429 blocks it for all processes.
  * Timestamps: `meta.generated_at` and our receipt time are kept as RETRIEVAL times only. The
    meaning of `generated_at` is undocumented (R7); neither is ever used as data freshness.
  * Secrets: the key is sent only in the Authorization header, registered for log redaction,
    and never logged, stored or put into an error message. Response bodies are never logged.
"""

from __future__ import annotations

import json
import logging
import platform
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from app import __version__
from app.config import Settings
from app.integrations.base import (
    IntegrationNotConfigured,
    PermanentIntegrationError,
    TransientIntegrationError,
)
from app.integrations.sp_api.http import (
    MAX_BLOCK_SECONDS,
    Operation,
    SharedRateLimiter,
    SpApiRateLimited,
    _retry_after_seconds,
)
from app.jobs.sanity import SuspectDataError
from app.redaction import redact, register_secret

log = logging.getLogger("fba.agent_central")

# OpenAPI `servers[0].url`; the documented paths all start with /v1. Not configurable, so the
# bearer key can only ever be sent to this host.
BASE_URL = "https://mcp.agentcentral.to"
HOST = "mcp.agentcentral.to"

# Documented on every paged endpoint: limit 1-1000, offset 0-10000 (R3).
LIMIT_MAX = 1000
OFFSET_MAX = 10_000

# components.schemas.ErrorEnvelope.properties.error.properties.code.enum (R4)
ERROR_CODES = frozenset({"invalid_request", "unauthorized", "forbidden", "domain_not_enabled",
                         "connection_required", "not_found", "rate_limited", "quota_exceeded",
                         "upstream_unavailable", "internal_error"})

# components.schemas.ResponseMeta.required (R5)
META_REQUIRED = ("version", "endpoint", "generated_at", "filters", "warnings")


# --- errors --------------------------------------------------------------------------------


class AgentCentralError(Exception):
    """Mixin carrying what is known about a failed call (never the key or the body)."""

    status: int | None = None
    code: str | None = None


class AgentCentralReadOnlyViolation(PermanentIntegrationError, AgentCentralError):
    """Something tried to send a non-GET request, or to another host. Nothing was sent."""


class AgentCentralAuthError(PermanentIntegrationError, AgentCentralError):
    """401 `unauthorized`: the key is wrong, revoked or rotated. Never retried."""


class AgentCentralForbidden(PermanentIntegrationError, AgentCentralError):
    """403 `forbidden`: the key may not read this data."""


class AgentCentralDomainNotEnabled(AgentCentralForbidden):
    """403 `domain_not_enabled`: the data domain (inventory, ads, finance, ...) is not enabled."""


class AgentCentralConnectionRequired(IntegrationNotConfigured, AgentCentralError):
    """403 `connection_required`: Agent Central's Amazon connection is missing or expired."""


class AgentCentralRequestError(PermanentIntegrationError, AgentCentralError):
    """400 `invalid_request` or 404 `not_found`: our request is wrong. Never retried."""


class AgentCentralRateLimited(TransientIntegrationError, AgentCentralError):
    """`rate_limited` / `quota_exceeded` (or HTTP 429) after bounded retries, or the wait for
    the shared limiter would exceed the budget. The scheduler retries next interval."""

    job_retry = False


class AgentCentralUnavailable(TransientIntegrationError, AgentCentralError):
    """`upstream_unavailable` / `internal_error` / 5xx / network failure / timeout after bounded
    retries."""

    job_retry = False


class AgentCentralUnexpectedError(PermanentIntegrationError, AgentCentralError):
    """An undocumented HTTP status or an unknown error code. Not retried: we do not know what it
    means, so we do not guess."""


class AgentCentralMalformedResponse(SuspectDataError, PermanentIntegrationError,
                                    AgentCentralError):
    """A 2xx answer without the documented {data, meta} envelope. Nothing from it is used."""


# --- endpoints -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Endpoint:
    """One documented GET operation and the query parameters we may send to it."""

    path: str
    params: frozenset[str]
    required: frozenset[str] = frozenset()
    data: str = "list"          # documented type of `data`: "list" (rows) or "object"
    live: bool = False          # documented as a live Amazon read (consumes Amazon quota, 503)


_PAGED = frozenset({"sort_by", "sort_order", "limit", "offset"})

ENDPOINTS: dict[str, Endpoint] = {
    "account": Endpoint("/v1/account", frozenset(), data="object"),
    "listings": Endpoint("/v1/catalog/listings",
                         _PAGED | {"asin", "sku", "fulfillment_channel"}),
    "inventory": Endpoint("/v1/inventory", _PAGED | {"asin", "sku", "condition"}),
    "orders": Endpoint("/v1/orders", _PAGED | {"order_status", "fulfillment_channel",
                                               "start_date", "end_date"}),
    "order_items": Endpoint("/v1/order-items", _PAGED | {"order_id", "asin", "sku",
                                                         "start_date", "end_date"}),
    "offer_listings": Endpoint("/v1/inventory/offer-listings",
                               frozenset({"asin", "item_condition", "customer_type"}),
                               required=frozenset({"asin"}), live=True),
    "fee_estimates": Endpoint("/v1/finance/product-fee-estimates",
                              _PAGED | {"view", "asin", "sku", "fnsku", "snapshot_date",
                                        "start_date", "end_date", "current_date",
                                        "compare_date"}),
}

# One bucket for the key: every endpoint draws from it. The vendor's prose (not the OpenAPI
# document) states 120 requests/min and 7,200/hour per key; this stays well below both.
RATE_OPERATION = Operation("rest", re.compile(r"/v1/.*"), rate=1.0, burst=5,
                           role="Agent Central read-only key")
# quota_exceeded has no documented reset time: block the bucket for this long (our choice;
# AGENT_CENTRAL_QUOTA_BLOCK_SECONDS overrides it).
QUOTA_BLOCK_SECONDS = 900.0

# Jitter added to a Retry-After wait so processes do not retry in lock-step: 0-10% of it, at
# least up to 0.5 s.
RETRY_AFTER_JITTER = 0.10
RETRY_AFTER_MIN_JITTER = 0.5
QUOTA_MIN_BLOCK_SECONDS = 60.0
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
RETRY_CODES = frozenset({"rate_limited", "upstream_unavailable", "internal_error"})
BACKOFF_BASE_SECONDS = 2.0
BACKOFF_CAP_SECONDS = 60.0


@dataclass(frozen=True)
class AcResponse:
    """A validated answer. `retrieved_at` (our clock at receipt) and `generated_at` (the
    provider's, meaning undocumented) are retrieval times - never Amazon observation times."""

    endpoint: str
    data: list | dict
    meta: dict
    retrieved_at: datetime
    generated_at: str


# --- transport -----------------------------------------------------------------------------


class ReadOnlyTransport(httpx.BaseTransport):
    """Refuses every method except GET, and every host except Agent Central's, before any byte
    leaves the process."""

    def __init__(self, inner: httpx.BaseTransport):
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            raise AgentCentralReadOnlyViolation(
                f"Blocked {request.method} {request.url.path}: the Agent Central client is "
                "read-only")
        if request.url.scheme != "https" or request.url.host != HOST:
            raise AgentCentralReadOnlyViolation(
                "Blocked a request to a host other than Agent Central's documented server")
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


# --- client --------------------------------------------------------------------------------


class AgentCentralHttpClient:
    def __init__(self, *, api_key: str, marketplace_id: str, limiter: SharedRateLimiter,
                 transport: httpx.BaseTransport | None = None, timeout: float = 30.0,
                 max_retries: int = 3, max_wait: float = 120.0,
                 quota_block: float = QUOTA_BLOCK_SECONDS,
                 sleep: Callable[[float], None] = time.sleep,
                 rng: Callable[[], float] = random.random,
                 clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        if not api_key:
            raise IntegrationNotConfigured("Agent Central requires AGENT_CENTRAL_API_KEY")
        register_secret(api_key)  # scrubbed from every log line, even by accident
        self._key = api_key
        self.marketplace_id = marketplace_id
        self.limiter = limiter
        self.max_retries, self.max_wait, self.quota_block = max_retries, max_wait, quota_block
        self._sleep, self._rng, self._clock, self._now = sleep, rng, clock, now
        self._http = httpx.Client(
            transport=ReadOnlyTransport(transport or httpx.HTTPTransport(retries=0)),
            timeout=timeout, follow_redirects=False)
        self.user_agent = f"FBAManager/{__version__} (Python/{platform.python_version()})"

    def close(self) -> None:
        self._http.close()

    def __repr__(self) -> str:  # never show the key
        return "AgentCentralHttpClient(api_key=[REDACTED])"

    # -- public -----------------------------------------------------------------------------

    def get(self, name: str, params: dict | None = None) -> AcResponse:
        ep = ENDPOINTS.get(name)
        if ep is None:
            raise ValueError(f"Agent Central endpoint {name!r} is not allow-listed")
        params = {k: v for k, v in (params or {}).items() if v is not None}
        _check_params(name, ep, params)

        attempts = self.max_retries + 1
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:  # may refuse: the wait would exceed the budget, or the shared state is unusable
                self.limiter.acquire(RATE_OPERATION, self.max_wait)
            except SpApiRateLimited as e:
                raise _with(AgentCentralRateLimited(f"{ep.path}: {e}"), None, None) from None
            try:
                resp = self._send(name, ep, params, attempt)
            except AgentCentralUnavailable as e:  # network error / timeout
                last = e
                self._backoff(name, attempt, attempts)
                continue

            status = resp.status_code
            if 200 <= status < 300:
                return self._envelope(name, ep, resp)

            code, message = _error(resp)
            what = f"{ep.path}: HTTP {status}" + (f" {code}" if code else "")
            if code is not None and code not in ERROR_CODES:
                raise _with(AgentCentralUnexpectedError(
                    f"{what[:120]}: undocumented error code; not retried"), status, code[:40])
            detail = f"{what}" + (f" ({message})" if message else "")

            retry_after = (self._rate_headers(name, resp)
                           if status == 429 or code in ("rate_limited", "quota_exceeded")
                           else None)
            if code == "quota_exceeded":  # never retried within this request
                if retry_after is not None:
                    wait, basis = max(retry_after, QUOTA_MIN_BLOCK_SECONDS), "Retry-After"
                else:
                    wait, basis = self.quota_block, "a fixed wait of our choosing (no Retry-After)"
                block = self.limiter.throttled(RATE_OPERATION, wait, self.quota_block)
                raise _with(AgentCentralRateLimited(
                    f"{detail}. Requests are paused for all processes for {block:.0f}s ({basis})."
                    " Not retried; the next run continues."), status, code)
            if code == "rate_limited" or (code is None and status == 429):
                last = _with(AgentCentralRateLimited(detail), status, code)
                fallback = max(1 / RATE_OPERATION.rate, self._delay(attempt))
                wait = (self._jittered(retry_after) if retry_after is not None else None)
                block = self.limiter.throttled(RATE_OPERATION, wait, fallback)
                log.info("agent_central endpoint=%s throttled: blocked %.1fs for all processes "
                         "(%s)", name, block,
                         "Retry-After" if wait is not None else "no usable Retry-After: backoff")
                if wait is not None and wait > self.max_wait:
                    raise _with(AgentCentralRateLimited(
                        f"{detail}. Retry-After asks for {wait:.0f}s, more than the "
                        f"{self.max_wait:.0f}s budget: not waited out here; requests are paused "
                        "for all processes and the next run continues."), status, code)
                continue  # the next attempt waits in the limiter (or stops: beyond budget)
            if code in RETRY_CODES or (code is None and status in RETRY_STATUS):
                last = _with(AgentCentralUnavailable(detail), status, code)
                self._backoff(name, attempt, attempts)
                continue
            raise _classify(detail, status, code)

        assert last is not None
        raise last

    # -- internals --------------------------------------------------------------------------

    def _send(self, name: str, ep: Endpoint, params: dict, attempt: int) -> httpx.Response:
        headers = {"authorization": f"Bearer {self._key}", "accept": "application/json",
                   "user-agent": self.user_agent}
        started = self._clock()
        try:
            resp = self._http.get(BASE_URL + ep.path, params=params, headers=headers)
        except httpx.TimeoutException as e:
            log.warning("agent_central endpoint=%s attempt=%d timeout %s", name, attempt,
                        type(e).__name__)
            raise AgentCentralUnavailable(f"{ep.path}: timed out ({type(e).__name__})") from None
        except httpx.HTTPError as e:  # connection refused/reset, DNS, protocol errors
            log.warning("agent_central endpoint=%s attempt=%d network error %s", name, attempt,
                        type(e).__name__)
            raise AgentCentralUnavailable(
                f"{ep.path}: network error ({type(e).__name__})") from None
        # Endpoint, status and timing only - never headers, query values or bodies.
        log.info("agent_central endpoint=%s attempt=%d status=%d duration_ms=%d", name, attempt,
                 resp.status_code, int((self._clock() - started) * 1000))
        return resp

    def _envelope(self, name: str, ep: Endpoint, resp: httpx.Response) -> AcResponse:
        def bad(why: str) -> AgentCentralMalformedResponse:
            return _with(AgentCentralMalformedResponse(
                f"{ep.path}: HTTP {resp.status_code} but {why}. Nothing was saved."),
                resp.status_code, None)

        try:  # Decimal keeps money exactly as sent (no binary floating point on the way in)
            body = json.loads(resp.content, parse_float=Decimal)
        except (ValueError, UnicodeDecodeError):
            raise bad("the body is not JSON") from None
        if not isinstance(body, dict):
            raise bad("the body is not a JSON object")
        if "error" in body:
            raise bad("the body is an error envelope")
        if "data" not in body or "meta" not in body:
            raise bad("the body has no {data, meta} envelope")
        data, meta = body["data"], body["meta"]
        if ep.data == "list" and not isinstance(data, list):
            raise bad("`data` is not a list")
        if ep.data == "object" and not isinstance(data, dict):
            raise bad("`data` is not an object")
        if not isinstance(meta, dict):
            raise bad("`meta` is not an object")
        missing = [f for f in META_REQUIRED if f not in meta]
        if missing:
            raise bad(f"`meta` lacks required field(s) {', '.join(missing)}")
        if meta["version"] != "v1":
            raise bad("`meta.version` is not v1")
        if not isinstance(meta["endpoint"], str) or not isinstance(meta["filters"], dict):
            raise bad("`meta.endpoint` / `meta.filters` have the wrong type")
        if not isinstance(meta["warnings"], list) or not all(
                isinstance(w, str) for w in meta["warnings"]):
            raise bad("`meta.warnings` is not a list of strings")
        if not isinstance(meta["generated_at"], str) or _datetime(meta["generated_at"]) is None:
            raise bad("`meta.generated_at` is not a date-time")
        mp = meta.get("marketplace_id")
        if mp is not None and mp != self.marketplace_id:
            raise bad(f"it is for marketplace {str(mp)[:20]}, not {self.marketplace_id}")
        if meta["warnings"]:
            log.info("agent_central endpoint=%s returned %d provider warning(s)", name,
                     len(meta["warnings"]))
        return AcResponse(name, data, meta, self._now(), meta["generated_at"])

    def _rate_headers(self, name: str, resp: httpx.Response) -> float | None:
        """Retry-After in seconds (None if missing or invalid; capped). X-RateLimit-* values
        are logged as integers only - never header text, never credentials."""
        def as_int(h: str) -> str:
            v = resp.headers.get(h)
            return v.strip() if v is not None and v.strip().isdigit() else (
                "absent" if v is None else "invalid")
        log.info("agent_central endpoint=%s 429 headers: X-RateLimit-Limit=%s "
                 "X-RateLimit-Remaining=%s", name, as_int("X-RateLimit-Limit"),
                 as_int("X-RateLimit-Remaining"))
        return _retry_after_seconds(resp.headers.get("Retry-After"), self.limiter.now())

    def _jittered(self, seconds: float) -> float:
        jitter = max(seconds * RETRY_AFTER_JITTER, RETRY_AFTER_MIN_JITTER) * self._rng()
        return min(seconds + jitter, MAX_BLOCK_SECONDS)

    def _delay(self, attempt: int) -> float:
        delay = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempt - 1))
        return delay * (0.5 + self._rng() / 2)  # jitter in [50%, 100%]

    def _backoff(self, name: str, attempt: int, attempts: int) -> None:
        if attempt >= attempts:
            return
        delay = self._delay(attempt)
        log.info("agent_central endpoint=%s retrying in %.1fs (attempt %d of %d)", name, delay,
                 attempt + 1, attempts)
        self._sleep(delay)


def build_agent_central_http_client(settings: Settings, *, limiter: SharedRateLimiter,
                                    transport: httpx.BaseTransport | None = None,
                                    **kwargs) -> AgentCentralHttpClient:
    if settings.mock_locked:
        raise IntegrationNotConfigured(
            "This build is mock-locked: the Agent Central client is disabled.")
    if settings.agent_central_api_key is None:
        raise IntegrationNotConfigured(
            "AMAZON_PROVIDER=agent_central requires the AGENT_CENTRAL_API_KEY secret")
    return AgentCentralHttpClient(
        api_key=settings.agent_central_api_key.get_secret_value(),
        marketplace_id=settings.sp_api_marketplace_id, limiter=limiter, transport=transport,
        timeout=settings.agent_central_timeout_seconds,
        max_retries=settings.agent_central_max_retries,
        max_wait=settings.agent_central_max_wait_seconds,
        quota_block=settings.agent_central_quota_block_seconds, **kwargs)


# --- helpers -------------------------------------------------------------------------------


def _with(err, status: int | None, code: str | None):
    err.status, err.code = status, code
    return err


def _check_params(name: str, ep: Endpoint, params: dict) -> None:
    unknown = set(params) - ep.params
    if unknown:
        raise ValueError(f"{name}: undocumented query parameter(s) {sorted(unknown)}")
    missing = ep.required - set(params)
    if missing:
        raise ValueError(f"{name}: required query parameter(s) {sorted(missing)} missing")
    if "limit" in params and not 1 <= int(params["limit"]) <= LIMIT_MAX:
        raise ValueError(f"{name}: limit must be 1-{LIMIT_MAX}")
    if "offset" in params and not 0 <= int(params["offset"]) <= OFFSET_MAX:
        raise ValueError(f"{name}: offset must be 0-{OFFSET_MAX}")


def _error(resp: httpx.Response) -> tuple[str | None, str | None]:
    """(code, short message) from a documented ErrorEnvelope; (None, None) without one."""
    try:
        body = resp.json()
    except ValueError:
        return None, None
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict) or not isinstance(err.get("code"), str):
        return None, None
    message = err.get("message")
    message = redact(message)[:200] if isinstance(message, str) else None
    return err["code"], message


def _classify(detail: str, status: int, code: str | None) -> Exception:
    by_code = {"unauthorized": AgentCentralAuthError, "forbidden": AgentCentralForbidden,
               "domain_not_enabled": AgentCentralDomainNotEnabled,
               "connection_required": AgentCentralConnectionRequired,
               "invalid_request": AgentCentralRequestError, "not_found": AgentCentralRequestError}
    by_status = {401: AgentCentralAuthError, 403: AgentCentralForbidden,
                 400: AgentCentralRequestError, 404: AgentCentralRequestError}
    cls = by_code.get(code) if code else by_status.get(status)
    if cls is None:
        return _with(AgentCentralUnexpectedError(f"{detail}: undocumented response; not retried"),
                     status, code)
    hints = {AgentCentralAuthError: " The key is wrong, revoked or rotated.",
             AgentCentralDomainNotEnabled: " Enable that data domain for the key at Agent "
                                           "Central.",
             AgentCentralConnectionRequired: " Reconnect the Amazon account at Agent Central."}
    return _with(cls(detail + hints.get(cls, "")), status, code)


def _datetime(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None
