"""Application-wide emergency stop: one switch that refuses every marketplace mutation.

The state is the single row of the `emergency_stop` table, so a change takes effect at once in
every process using the database - API server, scheduler, CLI - without a restart. A restore
keeps the CURRENT state (app/backup.py): an older backup cannot lift an active stop.

Enforcement: app/mutation_gate.py checks the stop immediately before every marketplace write,
in mock and live mode. A stop switched on while a request is already on its way to the
marketplace CANNOT recall it: that request completes or fails there, and its outcome is
recorded - and reconciled if uncertain - like any other (services/pricing.py).

Fail closed: if the state cannot be read reliably - no database, a database error, the row
missing, an invalid value - it counts as ACTIVE.

Switching it on or off writes the new state and its audit row in ONE transaction, raises (or
resolves) a critical alert and queues a notification (app/outbox.py). The reason (free text
entered by the operator) is stored in the table and the audit log and is part of the alert and
notification text, which the notifier also logs; it must not contain secrets.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import inspect, select, text
from sqlalchemy.orm import sessionmaker

from app import outbox
from app.audit import add_audit, log_audit
from app.config import Settings
from app.db import utcnow
from app.models import Alert, EmergencyStop
from app.safety import MutationBlocked
from app.services.alerts import ACTIVE, upsert_alert

log = logging.getLogger("fba.emergency_stop")

STOP_ID = 1
ALERT_KEY = "system:emergency_stop"
REASON_MIN, REASON_MAX = 3, 500


class EmergencyStopActive(MutationBlocked):
    """A mutation refused because the emergency stop is active (or unreadable). Nothing sent."""

    def __init__(self, scope: str, state: StopState):
        self.state = state
        why = ("the emergency stop is active" if state.readable
               else f"the emergency stop state is unknown ({state.error}), so it counts as active")
        super().__init__(scope, why)


class InvalidStopReason(ValueError):
    pass


@dataclass(frozen=True)
class StopState:
    active: bool            # effective: True also when the state could not be read
    readable: bool
    reason: str | None = None
    changed_by: str | None = None
    changed_at: datetime | None = None
    version: int | None = None
    error: str | None = None  # why it is unreadable (no exception details)

    def to_dict(self) -> dict:
        """JSON-safe, for API responses."""
        return {"active": self.active, "readable": self.readable, "reason": self.reason,
                "changed_by": self.changed_by,
                "changed_at": self.changed_at.isoformat() if self.changed_at else None,
                "version": self.version, "error": self.error}


def _unreadable(error: str) -> StopState:
    return StopState(active=True, readable=False, error=error)


def _parse_time(value) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def read_state(session_factory: sessionmaker | None) -> StopState:
    """The current stop state. Never raises: anything unreliable yields an ACTIVE state."""
    if session_factory is None:
        return _unreadable("no database is available to read it from")
    try:
        with session_factory() as s:
            row = s.execute(text(
                "select active, reason, changed_by, changed_at, version from emergency_stop "
                "where id = :id"), {"id": STOP_ID}).one_or_none()
    except Exception as e:  # noqa: BLE001 - every failure must block, never allow
        log.error("emergency stop state could not be read (%s); treating it as ACTIVE",
                  type(e).__name__)
        return _unreadable("it could not be read from the database")
    if row is None:
        return _unreadable("its database row is missing")
    active, reason, changed_by, changed_at, version = row
    # SQLite stores the flag as 0/1. Anything else (a hand edit, corruption) is not a decision.
    if type(active) is not int or active not in (0, 1):
        return _unreadable("it holds an invalid value")
    try:
        when = _parse_time(changed_at)
    except (TypeError, ValueError):
        return _unreadable("its change time is invalid")
    return StopState(active=bool(active), readable=True, reason=reason, changed_by=changed_by,
                     changed_at=when, version=version)


def require_not_stopped(session_factory: sessionmaker | None, scope: str) -> StopState:
    """Raise EmergencyStopActive unless the stop is readably OFF."""
    state = read_state(session_factory)
    if state.active or not state.readable:
        raise EmergencyStopActive(scope, state)
    return state


UNKNOWN_ALERT_KEY = "system:emergency_stop_unknown"


def check_state_on_startup(session_factory: sessionmaker, settings: Settings) -> StopState:
    """Called when a process starts: an unreadable stop (missing table or row, invalid value)
    blocks every mutation anyway; this makes it visible - a critical alert and a queued
    notification - and resolves that alert once the state is readable again. It never changes
    the stop itself."""
    state = read_state(session_factory)
    try:
        with session_factory() as s:
            existing = s.scalar(select(Alert).where(Alert.dedupe_key == UNKNOWN_ALERT_KEY,
                                                    Alert.status.in_(ACTIVE)))
            if not state.readable:
                log.critical("emergency stop state is UNKNOWN (%s): every marketplace change is "
                             "refused until an admin switches it explicitly", state.error)
                alert = upsert_alert(
                    s, dedupe_key=UNKNOWN_ALERT_KEY, category="safety", severity="critical",
                    title="Emergency stop state UNKNOWN: all marketplace changes are refused",
                    message=(f"The stop state {state.error}. It counts as ACTIVE. After checking "
                             "why (restore, manual database edit), record a decision with "
                             "`python -m app.cli emergency-stop on|off --reason ...`."),
                    entity_type="system", entity_id="emergency_stop",
                    data_source=settings.data_source)
                if existing is None:
                    s.flush()
                    outbox.enqueue(s, dedupe_key=UNKNOWN_ALERT_KEY, severity="critical",
                                   title=alert.title, message=alert.message,
                                   data_source=settings.data_source, alert_id=alert.id)
            elif existing is not None:
                existing.status, existing.resolved_at = "resolved", utcnow()
            s.commit()
    except Exception as e:  # noqa: BLE001 - the stop still blocks; only the alert is missing
        log.error("could not record the emergency-stop start-up check (%s)", type(e).__name__)
    return state


def set_stop(session_factory: sessionmaker, settings: Settings, *, active: bool, reason: str,
             actor: str, via: str) -> tuple[StopState, str, int]:
    """Switch the stop on or off. Authorization is the caller's job (API: permissions, live
    mode also two-factor auth for lifting it; CLI: shell access to the server).
    Returns (new state, outcome "applied" / "no_change", audit id)."""
    reason = (reason or "").strip()
    if not REASON_MIN <= len(reason) <= REASON_MAX:
        raise InvalidStopReason(
            f"A reason of {REASON_MIN}-{REASON_MAX} characters is required")
    ds, now = settings.data_source, utcnow()
    prior = read_state(session_factory)
    before = prior.active if prior.readable else None   # None: unknown (missing / invalid)
    repaired = None
    with session_factory() as s:
        if not inspect(s.get_bind()).has_table("emergency_stop"):
            # Only an explicit, audited switch recreates a lost table (never start-up).
            EmergencyStop.__table__.create(s.get_bind(), checkfirst=True)
            repaired = "table"
        row = s.get(EmergencyStop, STOP_ID)
        outcome = "no_change" if before is active else "applied"
        if row is None:                 # repairing a missing row is an explicit decision
            row = EmergencyStop(id=STOP_ID, version=0)
            s.add(row)
            repaired = repaired or "row"
        elif not prior.readable:
            repaired = "invalid_row"
        if outcome == "applied":
            row.active, row.reason, row.changed_by, row.changed_at = active, reason, actor, now
            row.version = (row.version or 0) + 1
        audit = add_audit(s, actor=actor, action="emergency_stop", mode=ds, outcome=outcome,
                          entity_type="system", entity_id="emergency_stop",
                          before={"active": before}, after={"active": active},
                          details={"reason": reason, "via": via,
                                   **({"repaired": repaired} if repaired else {})})
        if outcome == "applied" and active:
            alert = upsert_alert(
                s, dedupe_key=ALERT_KEY, category="safety", severity="critical",
                title="Emergency stop is ACTIVE: all marketplace changes are refused",
                message=(f"Switched on by {actor} at {now:%Y-%m-%d %H:%M} UTC. Reason: {reason}. "
                         "Requests already sent before it was switched on are not recalled: "
                         "check the price-change alerts for uncertain outcomes. Lift it only "
                         "after the cause has been dealt with."),
                entity_type="system", entity_id="emergency_stop", data_source=ds)
            s.flush()
            outbox.enqueue(s, dedupe_key=ALERT_KEY, severity="critical",
                                    title=alert.title, message=alert.message, data_source=ds,
                                    alert_id=alert.id, data={"audit_id": audit.id})
        elif outcome == "applied":
            for alert in s.scalars(select(Alert).where(Alert.dedupe_key == ALERT_KEY,
                                                       Alert.status.in_(ACTIVE))):
                alert.status, alert.resolved_at = "resolved", now
            outbox.enqueue(s, dedupe_key=ALERT_KEY, severity="warning",
                           title="Emergency stop lifted: marketplace changes possible again",
                           message=f"Lifted by {actor} at {now:%Y-%m-%d %H:%M} UTC. "
                                   f"Reason: {reason}.",
                           data_source=ds, data={"audit_id": audit.id})
        s.commit()
        log_audit(audit)
        audit_id = audit.id
    if outcome == "applied":
        log.warning("emergency stop %s by %s (audit #%d)",
                    "ACTIVATED" if active else "lifted", actor, audit_id)
    return read_state(session_factory), outcome, audit_id
