"""Read-only HTTP core for the Amazon Selling Partner API.

Guarantees (each covered by tests in tests/test_sp_api_core.py):
  * Read-only: the transport refuses every method except GET before anything is sent, and only
    allow-listed operations/paths can be called. Buyer/recipient PII data sets are refused.
  * Rate limits: a token bucket per operation, seeded with Amazon's documented defaults and
    updated from the `x-amzn-RateLimit-Limit` response header. If a call would wait longer than
    the configured budget, it fails fast as a transient error so the job can resume next run.
  * Bounded retries with exponential backoff + jitter for 429, 5xx and network errors only.
  * One forced token refresh when the SP-API reports an invalid/expired access token.
  * Clear, classified errors that carry Amazon's request id; nothing secret in messages or logs.
"""

from __future__ import annotations

import logging
import platform
import random
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from app import __version__
from app.config import Settings
from app.integrations.base import (
    IntegrationNotConfigured,
    PermanentIntegrationError,
    TransientIntegrationError,
)
from app.integrations.sp_api.auth import LwaTokenProvider, LwaUnavailable, SpApiAuthError

log = logging.getLogger("fba.sp_api")

# --- errors --------------------------------------------------------------------------------


class ReadOnlyViolation(PermanentIntegrationError):
    """Something tried to send a non-GET request through the SP-API client. Nothing was sent."""


class SpApiAccessDenied(PermanentIntegrationError):
    """403: the app lacks the role for this operation or the seller has not authorized it."""


class SpApiRequestError(PermanentIntegrationError):
    """4xx other than auth/throttling: the request itself is wrong. Retrying will not help."""


class SpApiUnexpectedResponse(PermanentIntegrationError):
    """The SP-API answered 2xx with a body we cannot trust (not a JSON object)."""


class SpApiRateLimited(TransientIntegrationError):
    """Throttled (429) after bounded retries, or the wait would exceed the time budget."""

    job_retry = False


class SpApiServerError(TransientIntegrationError):
    """5xx or network failure after bounded retries."""

    job_retry = False


# --- operations ----------------------------------------------------------------------------

READ_ROLES = ("Inventory and Order Tracking", "Amazon Fulfillment")  # the only roles requested


@dataclass(frozen=True)
class Operation:
    """An allow-listed read operation. Defaults are Amazon's documented default usage plans."""

    name: str
    path: re.Pattern[str]
    rate: float            # requests per second
    burst: int
    role: str              # the role (from READ_ROLES) that grants it
    forbidden: dict[str, frozenset[str]] = field(default_factory=dict)


OPERATIONS: dict[str, Operation] = {op.name: op for op in (
    # Listings Items API v2021-08-01 - GET /listings/2021-08-01/items/{sellerId}
    Operation("searchListingsItems", re.compile(r"/listings/2021-08-01/items/[A-Za-z0-9]{6,32}"),
              rate=5.0, burst=5, role="Inventory and Order Tracking"),
    # Orders API v2026-01-01 (v0 is deprecated) - GET /orders/2026-01-01/orders
    Operation("searchOrders", re.compile(r"/orders/2026-01-01/orders"),
              rate=0.0056, burst=20, role="Inventory and Order Tracking",
              forbidden={"includedData": frozenset({"BUYER", "RECIPIENT"})}),
    # FBA Inventory API v1 - GET /fba/inventory/v1/summaries
    Operation("getInventorySummaries", re.compile(r"/fba/inventory/v1/summaries"),
              rate=2.0, burst=2, role="Amazon Fulfillment"),
)}


# --- transport -----------------------------------------------------------------------------


class ReadOnlyTransport(httpx.BaseTransport):
    """Refuses every method except GET at the lowest layer, before any byte leaves the process."""

    def __init__(self, inner: httpx.BaseTransport):
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            raise ReadOnlyViolation(
                f"Blocked {request.method} {request.url.path}: the SP-API client is read-only")
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


# --- rate limiting -------------------------------------------------------------------------


class _Bucket:
    def __init__(self, rate: float, burst: int, now: float):
        self.rate, self.burst, self.tokens, self.updated = rate, burst, float(burst), now

    def refill(self, now: float) -> None:
        self.tokens = min(self.burst, self.tokens + (now - self.updated) * self.rate)
        self.updated = now


class RateLimiter:
    """Token bucket per operation. Thread-safe; waits are reserved so callers queue fairly.

    Limitation: per process. Amazon's limits apply per seller+app across all processes, so two
    processes calling the same operation can still be throttled (handled by 429 retries).
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self._clock, self._sleep = clock, sleep
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def _bucket(self, op: Operation) -> _Bucket:
        b = self._buckets.get(op.name)
        if b is None:
            b = self._buckets[op.name] = _Bucket(op.rate, op.burst, self._clock())
        return b

    def acquire(self, op: Operation, max_wait: float) -> float:
        with self._lock:
            b = self._bucket(op)
            b.refill(self._clock())
            wait = 0.0 if b.tokens >= 1 else (1 - b.tokens) / b.rate
            if wait > max_wait:
                raise SpApiRateLimited(
                    f"{op.name}: rate limit would require waiting {wait:.0f}s, more than the "
                    f"{max_wait:.0f}s budget. Stopping here; the next run will continue.")
            b.tokens -= 1  # may go negative: the reservation makes later callers wait longer
        if wait:
            self._sleep(wait)
        return wait

    def observe_limit(self, op: Operation, header: str | None) -> None:
        """Adopt the rate Amazon reports for this seller+app (x-amzn-RateLimit-Limit)."""
        try:
            rate = float(header) if header else 0.0
        except ValueError:
            return
        if 0 < rate <= 1000:
            with self._lock:
                self._bucket(op).rate = rate

    def throttled(self, op: Operation) -> None:
        with self._lock:
            b = self._bucket(op)
            b.refill(self._clock())
            b.tokens = min(b.tokens, 0.0)

    def rate(self, op: Operation) -> float:
        with self._lock:
            return self._bucket(op).rate


# --- client --------------------------------------------------------------------------------


@dataclass(frozen=True)
class SpApiResponse:
    data: dict
    request_id: str | None
    rate_limit: float | None


RETRYABLE_STATUS = {429, 500, 502, 503, 504}
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_CAP_SECONDS = 30.0


class SpApiHttpClient:
    def __init__(self, *, base_url: str, tokens: LwaTokenProvider,
                 transport: httpx.BaseTransport | None = None, timeout: float = 30.0,
                 max_retries: int = 4, max_wait: float = 120.0,
                 limiter: RateLimiter | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 rng: Callable[[], float] = random.random,
                 clock: Callable[[], float] = time.monotonic):
        self.base_url = base_url.rstrip("/")
        self.tokens = tokens
        self.max_retries = max_retries
        self.max_wait = max_wait
        self.limiter = limiter or RateLimiter(clock=clock, sleep=sleep)
        self._sleep, self._rng, self._clock = sleep, rng, clock
        self._http = httpx.Client(
            transport=ReadOnlyTransport(transport or httpx.HTTPTransport(retries=0)),
            timeout=timeout, follow_redirects=False)
        self.user_agent = (f"FBAManager/{__version__} (Language=Python/{platform.python_version()};"
                           f" Platform={platform.system()})")

    def close(self) -> None:
        self._http.close()
        self.tokens.close()

    # -- public -----------------------------------------------------------------------------

    def get(self, operation: str, path: str, params: dict | None = None) -> SpApiResponse:
        op = OPERATIONS.get(operation)
        if op is None:
            raise ValueError(f"Operation {operation!r} is not allow-listed for read-only access")
        if not op.path.fullmatch(path):
            raise ValueError(f"Path {path!r} does not match the {operation} endpoint")
        params = dict(params or {})
        _check_forbidden(op, params)

        attempts = self.max_retries + 1
        refreshed = False
        last_error: Exception | None = None
        attempt = 0
        while attempt < attempts:
            attempt += 1
            self.limiter.acquire(op, self.max_wait)
            try:
                resp = self._send(op, path, params, attempt)
            except (LwaUnavailable, SpApiServerError) as e:
                last_error = e
                self._backoff(op, attempt, attempts)
                continue

            self.limiter.observe_limit(op, resp.headers.get("x-amzn-RateLimit-Limit"))
            request_id = resp.headers.get("x-amzn-RequestId")
            status = resp.status_code

            if 200 <= status < 300:
                return SpApiResponse(_json_object(resp, op, request_id), request_id,
                                     _float(resp.headers.get("x-amzn-RateLimit-Limit")))

            body = _error_body(resp)
            if status in (401, 403) and not refreshed and _token_problem(status, body):
                refreshed = True  # one forced refresh, not counted as a retry
                self.tokens.invalidate()
                attempt -= 1
                continue
            if status in (401, 403):
                if status == 401 or _token_problem(status, body):
                    raise SpApiAuthError(
                        f"{op.name}: the SP-API rejected the access token after a refresh "
                        f"(HTTP {status}; {_summary(body)}; request id {request_id}).")
                raise SpApiAccessDenied(
                    f"{op.name}: access denied (HTTP 403; {_summary(body)}; request id "
                    f"{request_id}). The app may lack the '{op.role}' role, or the seller has "
                    "not authorized it for this marketplace.")
            if status in RETRYABLE_STATUS:
                last_error = (SpApiRateLimited if status == 429 else SpApiServerError)(
                    f"{op.name}: HTTP {status} ({_summary(body)}; request id {request_id})")
                if status == 429:
                    self.limiter.throttled(op)
                self._backoff(op, attempt, attempts)
                continue
            raise SpApiRequestError(
                f"{op.name}: HTTP {status} ({_summary(body)}; request id {request_id})")

        assert last_error is not None
        raise last_error

    # -- internals --------------------------------------------------------------------------

    def _send(self, op: Operation, path: str, params: dict, attempt: int) -> httpx.Response:
        headers = {
            "x-amz-access-token": self.tokens.token(),
            "x-amz-date": datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"),
            "user-agent": self.user_agent,
            "accept": "application/json",
        }
        started = self._clock()
        try:
            resp = self._http.get(self.base_url + path, params=params, headers=headers)
        except httpx.HTTPError as e:  # timeouts, connection resets, DNS
            log.warning("sp_api op=%s attempt=%d network error %s", op.name, attempt,
                        type(e).__name__)
            raise SpApiServerError(f"{op.name}: network error ({type(e).__name__})") from None
        # Only operation, status, request id and timing are logged - never headers, query values
        # or bodies (which could contain tokens or, if misused, buyer data).
        log.info("sp_api op=%s attempt=%d status=%d request_id=%s duration_ms=%d", op.name,
                 attempt, resp.status_code, resp.headers.get("x-amzn-RequestId"),
                 int((self._clock() - started) * 1000))
        return resp

    def _backoff(self, op: Operation, attempt: int, attempts: int) -> None:
        if attempt >= attempts:
            return
        delay = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempt - 1))
        delay *= 0.5 + self._rng() / 2  # jitter in [50%, 100%]
        log.info("sp_api op=%s retrying in %.1fs (attempt %d of %d)", op.name, delay, attempt + 1,
                 attempts)
        self._sleep(delay)


def build_sp_api_http_client(settings: Settings, *, transport: httpx.BaseTransport | None = None,
                             lwa_transport: httpx.BaseTransport | None = None,
                             **kwargs) -> SpApiHttpClient:
    if settings.mock_locked:
        raise IntegrationNotConfigured(
            "This build is mock-locked: the SP-API client is disabled and cannot contact Amazon.")
    missing = [env for env, value in (
        ("SP_API_LWA_CLIENT_ID", settings.sp_api_lwa_client_id),
        ("SP_API_LWA_CLIENT_SECRET", settings.sp_api_lwa_client_secret),
        ("SP_API_REFRESH_TOKEN", settings.sp_api_refresh_token)) if value is None]
    if missing:
        raise IntegrationNotConfigured(
            f"SP-API live mode requires environment variables: {', '.join(missing)}")
    tokens = LwaTokenProvider(
        client_id=settings.sp_api_lwa_client_id, client_secret=settings.sp_api_lwa_client_secret,
        refresh_token=settings.sp_api_refresh_token, transport=lwa_transport,
        timeout=settings.sp_api_timeout_seconds,
        **{k: v for k, v in kwargs.items() if k == "clock"})
    return SpApiHttpClient(
        base_url=settings.sp_api_base_url, tokens=tokens, transport=transport,
        timeout=settings.sp_api_timeout_seconds, max_retries=settings.sp_api_max_retries,
        max_wait=settings.sp_api_max_wait_seconds, **kwargs)


# --- helpers -------------------------------------------------------------------------------


def _check_forbidden(op: Operation, params: dict) -> None:
    for name, banned in op.forbidden.items():
        value = params.get(name)
        values = value if isinstance(value, (list, tuple, set)) else str(value or "").split(",")
        hit = {str(v).strip().upper() for v in values} & banned
        if hit:
            raise ValueError(f"{op.name}: {name}={sorted(hit)} is not allowed - buyer/recipient "
                             "personal data must never be requested")


def _json_object(resp: httpx.Response, op: Operation, request_id: str | None) -> dict:
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise SpApiUnexpectedResponse(
            f"{op.name}: HTTP {resp.status_code} but the body is not a JSON object "
            f"(request id {request_id}). Nothing was saved.")
    return body


def _error_body(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _summary(body: dict) -> str:
    errors = body.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        e = errors[0]
        text = f"{e.get('code', '?')}: {e.get('message', '')}"
        if e.get("details"):
            text += f" ({e.get('details')})"
        return text[:300]
    return "no error details"


def _token_problem(status: int, body: dict) -> bool:
    """401 always; 403 only when Amazon says the access token itself is invalid or expired."""
    if status == 401:
        return True
    text = _summary(body).lower()
    return "access token" in text and any(w in text for w in ("expired", "invalid", "revoked"))


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None
