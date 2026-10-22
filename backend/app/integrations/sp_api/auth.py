"""Login with Amazon (LWA) access tokens for the SP-API.

The refresh token (long-lived, issued when the seller authorizes the app) is exchanged for an
access token that lasts about an hour. Tokens are cached in memory only - never written to the
database, files or logs - and refreshed shortly before they expire.

Since 2 Oct 2023 the SP-API needs no AWS IAM role or Signature V4: the LWA access token in the
`x-amz-access-token` header is the only credential.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

import httpx
from pydantic import SecretStr

from app.integrations.base import PermanentIntegrationError, TransientIntegrationError
from app.redaction import register_secret

LWA_TOKEN_URL = "https://api.amazon.com/auth/o2/token"
REFRESH_MARGIN_SECONDS = 300  # refresh 5 minutes before expiry


class SpApiAuthError(PermanentIntegrationError):
    """LWA refused the credentials (wrong client id/secret, revoked or invalid refresh token)."""


class LwaUnavailable(TransientIntegrationError):
    """The LWA token service is temporarily unavailable (network error, 5xx, throttling)."""

    job_retry = False  # the SP-API client already retries token refreshes


class TokenEndpointOnlyTransport(httpx.BaseTransport):
    """Lets the LWA client talk to exactly one URL with exactly one method."""

    def __init__(self, inner: httpx.BaseTransport):
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if request.method != "POST" or url != LWA_TOKEN_URL:
            raise PermanentIntegrationError(
                f"Blocked {request.method} {request.url.host}{request.url.path}: the LWA client "
                "may only POST to the Amazon token endpoint")
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


class LwaTokenProvider:
    def __init__(self, *, client_id: SecretStr, client_secret: SecretStr, refresh_token: SecretStr,
                 transport: httpx.BaseTransport | None = None, timeout: float = 30.0,
                 clock: Callable[[], float] = time.monotonic):
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        for secret in (client_secret, refresh_token):
            register_secret(secret.get_secret_value())
        self._http = httpx.Client(
            transport=TokenEndpointOnlyTransport(transport or httpx.HTTPTransport(retries=0)),
            timeout=timeout)
        self._clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at = 0.0
        self.refresh_count = 0  # observable for tests/diagnostics; never the token itself

    def token(self) -> str:
        with self._lock:
            if self._token is None or self._clock() >= self._expires_at - REFRESH_MARGIN_SECONDS:
                self._refresh()
            assert self._token is not None
            return self._token

    def invalidate(self) -> None:
        """Forget the cached token (e.g. after the SP-API reported it as expired/invalid)."""
        with self._lock:
            self._token, self._expires_at = None, 0.0

    def close(self) -> None:
        self._http.close()

    def _refresh(self) -> None:
        try:
            resp = self._http.post(LWA_TOKEN_URL, data={
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token.get_secret_value(),
                "client_id": self._client_id.get_secret_value(),
                "client_secret": self._client_secret.get_secret_value(),
            })
        except httpx.HTTPError as e:  # timeouts, connection errors
            raise LwaUnavailable(f"LWA token request failed: {type(e).__name__}") from None

        if resp.status_code == 429 or resp.status_code >= 500:
            raise LwaUnavailable(f"LWA token service returned HTTP {resp.status_code}")
        body = _json_object(resp)
        if resp.status_code != 200:
            # LWA error codes (invalid_grant, invalid_client, ...) never contain the secrets.
            code = str(body.get("error", "unknown_error"))[:64]
            raise SpApiAuthError(
                f"LWA rejected the credentials (HTTP {resp.status_code}, error={code}). Check the "
                "LWA client id/secret, and whether the refresh token was revoked or belongs to "
                "another application.")

        token, expires_in = body.get("access_token"), body.get("expires_in")
        if (not isinstance(token, str) or not token
                or str(body.get("token_type", "")).lower() != "bearer"
                or not isinstance(expires_in, int) or not 60 <= expires_in <= 86_400):
            raise SpApiAuthError("LWA returned an unexpected token response (missing access_token, "
                                 "token_type or a sane expires_in)")
        register_secret(token)
        self._token = token
        self._expires_at = self._clock() + expires_in
        self.refresh_count += 1


def _json_object(resp: httpx.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}
