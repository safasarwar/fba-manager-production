"""Audit log helper. Audit rows are written in their own transaction so they survive failures."""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session, sessionmaker

from app.models import AuditLog

log = logging.getLogger("fba.audit")


def record_audit(
    session_factory: sessionmaker,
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
) -> int:
    session: Session
    with session_factory() as session:
        row = AuditLog(
            actor=actor, action=action, mode=mode, outcome=outcome, entity_type=entity_type,
            entity_id=entity_id, before=before, after=after, details=details,
            job_run_id=job_run_id,
        )
        session.add(row)
        session.commit()
        log.info("audit action=%s entity=%s/%s outcome=%s mode=%s", action, entity_type,
                 entity_id, outcome, mode)
        return row.id
