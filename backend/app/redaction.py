"""Secret redaction for log output (defence in depth).

Code must never log credentials in the first place. This formatter is the safety net: every
log line (including exception tracebacks) is scrubbed of
  * values registered at runtime with register_secret() (client secret, refresh/access tokens)
  * anything shaped like an LWA token or client secret, even if it was never registered.
"""

from __future__ import annotations

import logging
import re
import threading

REDACTED = "[REDACTED]"

_PATTERNS = [
    re.compile(r"Atz[ar]\|[A-Za-z0-9_\-+/=.|%]+"),            # LWA access / refresh tokens
    re.compile(r"amzn1\.oa2-cs\.v1\.[A-Za-z0-9_\-.]+"),         # LWA client secrets
    re.compile(r"(?i)(client_secret|refresh_token|access_token)=([^&\s\"']+)"),
    re.compile(r"ac_live_[A-Za-z0-9_\-.]+"),                    # Agent Central API keys
    re.compile(r"(?i)bearer\s+[A-Za-z0-9_\-.+/=~]+"),             # any bearer credential
]

_secrets: set[str] = set()
_lock = threading.Lock()


def register_secret(value: str | None) -> None:
    """Remember a secret value so it is scrubbed from any log output."""
    if value and len(value) >= 8:
        with _lock:
            _secrets.add(value)


def redact(text: str) -> str:
    with _lock:
        known = sorted(_secrets, key=len, reverse=True)
    for value in known:
        if value in text:
            text = text.replace(value, REDACTED)
    for pattern in _PATTERNS:
        if pattern.groups == 2:
            text = pattern.sub(lambda m: f"{m.group(1)}={REDACTED}", text)
        else:
            text = pattern.sub(REDACTED, text)
    return text


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))
