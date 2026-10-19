"""Outbound notifications. Always logged; optionally POSTed to a webhook (Slack-compatible).

A notification failure never breaks the job that triggered it, but it is logged as an error.
"""

from __future__ import annotations

import logging

import httpx

from app.config import Settings

log = logging.getLogger("fba.notify")


class Notifier:
    def __init__(self, settings: Settings, http: httpx.Client | None = None):
        self.settings = settings
        self._http = http

    def send(self, *, severity: str, title: str, message: str, data: dict | None = None) -> bool:
        """Returns True only if the webhook confirmed delivery (2xx). Logging always happens."""
        mode = self.settings.app_mode.value.upper()
        log.log(logging.ERROR if severity == "critical" else logging.WARNING,
                "[%s] %s: %s | %s", mode, severity.upper(), title, message)
        if self.settings.notify_webhook_url is None:
            return False
        payload = {
            "text": f"[{mode}] {severity.upper()}: {title}\n{message}",
            "severity": severity, "mode": mode, "data": data or {},
        }
        try:
            http = self._http or httpx.Client(timeout=5.0)
            resp = http.post(self.settings.notify_webhook_url.get_secret_value(), json=payload)
            resp.raise_for_status()
            return True
        except Exception as e:  # noqa: BLE001 - a notifier must never raise
            log.error("Webhook notification failed: %s: %s", type(e).__name__, e)
            return False
