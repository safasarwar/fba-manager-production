"""Audit log helpers.

record_audit writes the row in its own transaction, so it survives a failure of the surrounding
work. add_audit adds the row to the caller's session instead, so it commits (or rolls back)
atomically with the change it describes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from sqlalchemy.orm import Session, sessionmaker

from app.models import AuditLog

log = logging.getLogger("fba.audit")


def add_audit(
    session: Session,
    *,
    actor: str,
    action: str,
    mode: str,
    outcome: str,
    entity_type: str | None = None,
    entity_id: str | None = None,
    before: dict | None = None,
    after: dict | None = None,
    details: dict | None = None,
    job_run_id: int | None = None,
) -> AuditLog:
    row = AuditLog(
        actor=actor, action=action, mode=mode, outcome=outcome, entity_type=entity_type,
        entity_id=entity_id, before=before, after=after, details=details,
        job_run_id=job_run_id,
    )
    session.add(row)
    return row


def log_audit(row: AuditLog) -> None:
    log.info("audit action=%s entity=%s/%s outcome=%s mode=%s", row.action, row.entity_type,
             row.entity_id, row.outcome, row.mode)


def record_audit(session_factory: sessionmaker, *,
                 also: Callable[[Session, AuditLog], None] | None = None, **fields) -> int:
    """`also(session, row)` adds related rows (e.g. an alert) in the SAME transaction."""
    session: Session
    with session_factory() as session:
        row = add_audit(session, **fields)
        if also is not None:
            session.flush()                 # row.id is known
            also(session, row)
        session.commit()
        log_audit(row)
        return row.id
