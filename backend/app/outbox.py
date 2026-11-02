"""Durable queue for outbound notifications.

The webhook (app/notifications.py) is best effort: one POST, no retry - and nothing at all when
NOTIFY_WEBHOOK_URL is not set. A notification that must not be lost (an uncertain marketplace
change, the emergency stop) is therefore written to `notification_outbox` in the SAME
transaction as the alert or audit row it reports, delivered after the commit, and retried by the
`deliver_notifications` job.

* One pending notification per condition: enqueueing a dedupe_key that already has a pending row
  updates that row instead of adding another.
* A row is `delivered` only when the webhook answered 2xx. Without a webhook it becomes
  `unconfigured`: logged, and the alert stays on the dashboard, but never reported as delivered.
  After MAX_ATTEMPTS failed attempts it becomes `failed` (logged as an error).
* Delivery is at least once: a row is claimed (`sending`) before the POST; a claim older than
  CLAIM_STALE (a process died mid-send) is retried, so a receiver may rarely see a duplicate.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.db import utcnow
from app.models import NotificationOutbox
from app.notifications import Notifier

log = logging.getLogger("fba.outbox")

MAX_ATTEMPTS = 8
CLAIM_STALE = timedelta(minutes=5)


def enqueue(session: Session, *, dedupe_key: str, severity: str, title: str, message: str,
            data_source: str, alert_id: int | None = None,
            data: dict | None = None) -> NotificationOutbox:
    """Queue a notification in the caller's transaction (commits with it)."""
    row = session.scalar(select(NotificationOutbox).where(
        NotificationOutbox.dedupe_key == dedupe_key, NotificationOutbox.status == "pending"))
    if row is None:
        row = NotificationOutbox(dedupe_key=dedupe_key, status="pending", attempts=0,
                                 created_at=utcnow(), data_source=data_source)
        session.add(row)
    row.severity, row.title, row.message = severity, title[:255], message
    row.alert_id, row.data = alert_id, data
    return row


def _claim(session_factory: sessionmaker, row_id: int) -> bool:
    now = utcnow()
    with session_factory() as s:
        n = s.execute(update(NotificationOutbox).where(
            NotificationOutbox.id == row_id,
            or_(NotificationOutbox.status == "pending",
                (NotificationOutbox.status == "sending")
                & (NotificationOutbox.last_attempt_at < now - CLAIM_STALE)))
            .values(status="sending", last_attempt_at=now)
            .execution_options(synchronize_session=False)).rowcount
        s.commit()
    return n == 1


def deliver_pending(session_factory: sessionmaker, notifier: Notifier, *, limit: int = 20,
                    ids: list[int] | None = None) -> dict:
    """Try to deliver pending notifications (all of them, or only `ids`). Never raises for a
    delivery failure; returns counts by resulting status."""
    stale = utcnow() - CLAIM_STALE
    with session_factory() as s:
        q = select(NotificationOutbox.id).where(or_(
            NotificationOutbox.status == "pending",
            (NotificationOutbox.status == "sending")
            & (NotificationOutbox.last_attempt_at < stale))).order_by(NotificationOutbox.id)
        if ids is not None:
            q = q.where(NotificationOutbox.id.in_(ids))
        candidates = list(s.scalars(q.limit(limit)))
    counts = {"delivered": 0, "unconfigured": 0, "retry": 0, "failed": 0}
    configured = notifier.settings.notify_webhook_url is not None
    for row_id in candidates:
        if not _claim(session_factory, row_id):
            continue                                   # another process has it
        with session_factory() as s:
            row = s.get(NotificationOutbox, row_id)
            payload = dict(severity=row.severity, title=row.title, message=row.message,
                           data={"notification_id": row.id, "dedupe_key": row.dedupe_key,
                                 **(row.data or {})})
        ok = notifier.send(**payload)                  # logs in every case; never raises
        with session_factory() as s:
            row = s.get(NotificationOutbox, row_id)
            row.attempts += 1
            if ok:
                row.status, row.delivered_at, row.last_error = "delivered", utcnow(), None
            elif not configured:
                row.status, row.last_error = "unconfigured", "no NOTIFY_WEBHOOK_URL configured"
            elif row.attempts >= MAX_ATTEMPTS:
                row.status, row.last_error = "failed", "webhook delivery failed"
                log.error("notification #%d (%s) not delivered after %d attempts; it stays "
                          "visible as an alert", row.id, row.dedupe_key, row.attempts)
            else:
                row.status, row.last_error = "pending", "webhook delivery failed"
            key = {"delivered": "delivered", "unconfigured": "unconfigured",
                   "failed": "failed"}.get(row.status, "retry")
            s.commit()
        counts[key] += 1
    return counts
