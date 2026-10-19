"""Alert lifecycle: de-duplicated upserts and automatic resolution when a condition clears."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import Alert

ACTIVE = ("open", "acknowledged")


def upsert_alert(
    session: Session,
    *,
    dedupe_key: str,
    category: str,
    severity: str,
    title: str,
    message: str,
    data_source: str,
    entity_type: str | None = None,
    entity_id: str | None = None,
) -> Alert:
    """Create an alert, or refresh the existing active alert with the same dedupe_key."""
    alert = session.scalar(
        select(Alert).where(Alert.dedupe_key == dedupe_key, Alert.status.in_(ACTIVE))
    )
    now = utcnow()
    if alert is None:
        alert = Alert(
            dedupe_key=dedupe_key, category=category, severity=severity, title=title,
            message=message, entity_type=entity_type, entity_id=entity_id, status="open",
            created_at=now, last_seen_at=now, data_source=data_source,
        )
        session.add(alert)
    else:
        if alert.severity != severity and severity == "critical":
            alert.status = "open"  # escalation re-opens an acknowledged alert
        alert.severity, alert.title, alert.message, alert.last_seen_at = (
            severity, title, message, now)
    return alert


def resolve_cleared(session: Session, *, key_prefix: str, active_keys: set[str]) -> int:
    """Resolve active alerts under key_prefix whose condition no longer holds."""
    rows = session.scalars(
        select(Alert).where(Alert.dedupe_key.startswith(key_prefix), Alert.status.in_(ACTIVE))
    ).all()
    n = 0
    for alert in rows:
        if alert.dedupe_key not in active_keys:
            alert.status, alert.resolved_at = "resolved", utcnow()
            n += 1
    return n
