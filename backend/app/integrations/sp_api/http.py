"""Read-only HTTP core for the Amazon Selling Partner API.

Guarantees (each covered by tests in tests/test_sp_api_core.py):
  * Read-only: the transport refuses every method except GET before anything is sent, and only
    allow-listed operations/paths can be called. Buyer/recipient PII data sets are refused.
  * Rate limits: a token bucket per operation SHARED by every process using the database
    (SharedRateLimiter), seeded with Amazon's documented defaults and updated from the
    `x-amzn-RateLimit-Limit` response header. If a call would wait longer than the configured
    budget, it fails fast as a transient error so the job can resume next run.
  * HTTP 429: the operation is blocked for every process until `Retry-After` (seconds or an
    HTTP date) or, without it, one refill interval / the backoff delay; the retry then waits in
    the limiter, so a retry that cannot succeed within the budget is never sent.
  * Bounded retries with exponential backoff + jitter for 5xx and network errors.
  * One forced token refresh when the SP-API reports an invalid/expired access token.
  * Clear, classified errors that carry Amazon's request id; nothing secret in messages or logs.
"""

from __future__ import annotations

import email.utils
import logging
import math
import platform
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app import __version__, cancellation
from app.config import Settings
from app.integrations.base import (
    IntegrationNotConfigured,
    PermanentIntegrationError,
    TransientIntegrationError,
)
from app.integrations.sp_api.auth import LwaTokenProvider, LwaUnavailable, SpApiAuthError
from app.models import ApiRateLimit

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


# --- rate limiting (shared between processes) ----------------------------------------------

MAX_BLOCK_SECONDS = 3600.0  # cap for Retry-After and stored blocks (garbage headers, clock jumps)
CAS_ATTEMPTS = 8            # optimistic-update retries under contention before failing safe
WAIT_SLICE_SECONDS = 1.0    # inside a job, waits are sliced so a cancellation ends them quickly


class RateLimitStateUnavailable(SpApiRateLimited):
    """The shared rate-limit state could not be read or updated. Nothing was sent: without it there
    is no way to know whether a request is allowed. (A SpApiRateLimited, so a sync pauses.)"""


class SharedRateLimiter:
    """Token bucket per operation, stored in the database table api_rate_limits, so every process
    using the same database - API server, scheduler, CLI - draws from ONE allowance. There is no
    in-memory fallback.

    * acquire(): one short transaction reads the bucket, refills it for the time passed and
      computes the wait (bucket empty, or blocked after a 429). If the wait exceeds the budget it
      refuses without reserving; otherwise it reserves a token with a compare-and-set on
      `version` and commits. Only then does it wait - no transaction is open while waiting or
      during the request. A concurrent reservation makes the compare-and-set miss; that is
      retried a bounded number of times, then the call fails safe.
    * throttled(): after a 429, empties the bucket and blocks the operation for every process
      until Retry-After (or the fallback: one refill interval or the backoff delay).
    * observe_limit(): adopts the rate Amazon reports (x-amzn-RateLimit-Limit) for all processes.
      Burst sizes are not reported by Amazon; the documented defaults in OPERATIONS are used.
    * Every database error fails safe (RateLimitStateUnavailable): the request is not sent.
    * Times are wall-clock epoch seconds (shared between processes). A clock that moves backwards
      gives no refill credit; a reservation by a process that then crashed only makes the others
      wait a little longer until the bucket refills.
    """

    def __init__(self, session_factory, *, scope: str = "sp_api",
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep):
        self.sf, self.scope, self._clock, self._sleep = session_factory, scope, clock, sleep

    def key(self, op: Operation) -> str:
        return f"{self.scope}:{op.name}"

    def now(self) -> float:
        return self._clock()

    # -- public -----------------------------------------------------------------------------

    def acquire(self, op: Operation, max_wait: float) -> float:
        cancellation.check()  # never reserve for a run that must stop
        wait = self._update(op, lambda row, now, tokens: self._reserve(op, row, now, tokens,
                                                                        max_wait))
        self._wait(op, wait)
        return wait

    def throttled(self, op: Operation, retry_after: float | None, fallback: float) -> float:
        """Record a 429: empty the bucket and block until Retry-After (else `fallback`) seconds
        from now, for every process. Returns the block length used."""
        block = retry_after if retry_after is not None else fallback
        block = min(max(block, 0.0), MAX_BLOCK_SECONDS)

        def apply(row, now, tokens):
            until = max(row.blocked_until or 0.0, now + block)
            return {"tokens": min(tokens, 0.0), "blocked_until": until}, block
        return self._update(op, apply)

    def observe_limit(self, op: Operation, header: str | None) -> None:
        try:
            rate = float(header) if header else 0.0
        except ValueError:
            return
        if not (math.isfinite(rate) and 0 < rate <= 1000) or rate == self.rate(op):
            return  # unusable, or unchanged: no write (keeps contention low)
        try:
            self._update(op, lambda row, now, tokens: ({"rate": rate}, None))
        except RateLimitStateUnavailable as e:  # keeps the previous rate; the next acquire
            log.warning("sp_api op=%s could not store the reported rate: %s", op.name, e)

    def rate(self, op: Operation) -> float:
        try:
            with self.sf() as s:
                row = self._row(s, op)
                return row.rate
        except SQLAlchemyError:
            return op.rate

    # -- internals --------------------------------------------------------------------------

    @staticmethod
    def _reserve(op: Operation, row, now: float, tokens: float, max_wait: float):
        token_wait = 0.0 if tokens >= 1 else (1 - tokens) / row.rate
        blocked = max(0.0, min((row.blocked_until or 0.0) - now, MAX_BLOCK_SECONDS))
        wait = max(token_wait, blocked)
        if wait > max_wait:
            reason = "blocked after HTTP 429" if blocked >= token_wait else "rate limit"
            raise SpApiRateLimited(
                f"{op.name}: {reason} would require waiting {wait:.0f}s, more than the "
                f"{max_wait:.0f}s budget. Stopping here; the next run will continue.")
        return {"tokens": tokens - 1}, wait  # may go negative: later callers queue behind it

    def _row(self, s, op: Operation):
        t = ApiRateLimit.__table__
        row = s.execute(select(t).where(t.c.key == self.key(op))).first()
        if row is None:
            try:
                s.execute(t.insert().values(key=self.key(op), rate=op.rate, burst=op.burst,
                                            tokens=float(op.burst), updated_at=self._clock(),
                                            blocked_until=None, version=0))
                s.commit()
            except IntegrityError:  # another process created it first
                s.rollback()
            row = s.execute(select(t).where(t.c.key == self.key(op))).first()
        return row

    def _update(self, op: Operation, change):
        """Read-refill-change-write with a compare-and-set on `version`, in a short session.
        `change(row, now, refilled_tokens)` returns (values, result); it may raise to refuse."""
        t = ApiRateLimit.__table__
        try:
            for _ in range(CAS_ATTEMPTS):
                with self.sf() as s:
                    row = self._row(s, op)
                    now = self._clock()
                    elapsed = max(0.0, now - row.updated_at)  # clock moved back: no credit
                    tokens = min(float(row.burst), row.tokens + elapsed * row.rate)
                    values, result = change(row, now, tokens)
                    values.setdefault("tokens", tokens)
                    n = s.execute(t.update().where(t.c.key == row.key,
                                                   t.c.version == row.version)
                                  .values(updated_at=max(now, row.updated_at),
                                          version=row.version + 1, **values)).rowcount
                    s.commit()
                    if n == 1:
                        return result
        except SQLAlchemyError as e:
            raise RateLimitStateUnavailable(
                f"{op.name}: shared rate-limit state unavailable ({type(e).__name__}); "
                "nothing was sent") from None
        raise RateLimitStateUnavailable(
            f"{op.name}: shared rate-limit state stayed contended after {CAS_ATTEMPTS} attempts; "
            "nothing was sent")

    def _wait(self, op: Operation, seconds: float) -> None:
        if seconds <= 0:
            return
        if not cancellation.active():  # outside a job (CLI check): one plain wait
            self._sleep(seconds)
            return
        remaining = seconds
        try:
            while remaining > 0:
                cancellation.check()
                step = min(remaining, WAIT_SLICE_SECONDS)
                self._sleep(step)
                remaining -= step
            cancellation.check()
        except BaseException:
            self._refund(op)  # the reserved slot was never used
            raise

    def _refund(self, op: Operation) -> None:
        try:
            self._update(op, lambda row, now, tokens: (
                {"tokens": min(float(row.burst), tokens + 1)}, None))
        except RateLimitStateUnavailable:
            pass  # harmless: the bucket refills on its own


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
    def __init__(self, *, base_url: str, tokens: LwaTokenProvider, limiter: SharedRateLimiter,
                 transport: httpx.BaseTransport | None = None, timeout: float = 30.0,
                 max_retries: int = 4, max_wait: float = 120.0,
                 sleep: Callable[[float], None] = time.sleep,
                 rng: Callable[[], float] = random.random,
                 clock: Callable[[], float] = time.monotonic):
        self.base_url = base_url.rstrip("/")
        self.tokens = tokens
        self.max_retries = max_retries
        self.max_wait = max_wait
        self.limiter = limiter  # shared via the database; deliberately no in-memory fallback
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
            if status == 429:
                last_error = SpApiRateLimited(
                    f"{op.name}: HTTP 429 ({_summary(body)}; request id {request_id})")
                retry_after = _retry_after_seconds(resp.headers.get("Retry-After"),
                                                   self.limiter.now())
                fallback = max(1 / self.limiter.rate(op), self._delay(attempt))
                block = self.limiter.throttled(op, retry_after, fallback)
                log.info("sp_api op=%s throttled: blocked %.1fs for all processes (%s)", op.name,
                         block, "Retry-After" if retry_after is not None else "no Retry-After")
                continue  # the next attempt waits in the limiter (or stops: beyond budget)
            if status in RETRYABLE_STATUS:
                last_error = SpApiServerError(
                    f"{op.name}: HTTP {status} ({_summary(body)}; request id {request_id})")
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

    def _delay(self, attempt: int) -> float:
        delay = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempt - 1))
        return delay * (0.5 + self._rng() / 2)  # jitter in [50%, 100%]

    def _backoff(self, op: Operation, attempt: int, attempts: int) -> None:
        if attempt >= attempts:
            return
        delay = self._delay(attempt)
        log.info("sp_api op=%s retrying in %.1fs (attempt %d of %d)", op.name, delay, attempt + 1,
                 attempts)
        self._sleep(delay)


def build_sp_api_http_client(settings: Settings, *, limiter: SharedRateLimiter,
                             transport: httpx.BaseTransport | None = None,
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
        base_url=settings.sp_api_base_url, tokens=tokens, limiter=limiter, transport=transport,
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


def _retry_after_seconds(value: str | None, now: float) -> float | None:
    """Retry-After as seconds from now: delta-seconds or an HTTP date (RFC 9110). None if
    missing or unusable; capped at MAX_BLOCK_SECONDS; a date in the past means 0."""
    if not value or not value.strip():
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = max(0.0, when.timestamp() - now)
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, MAX_BLOCK_SECONDS)


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None
