r"""Durable records of real marketplace changes (`price_operations`): storage primitives.

The business rules (gates, audit rows, alerts, recovery, reconciliation) live in
services/pricing.py; this module only creates records and moves them between states with a
compare-and-set, so a transition can never be applied twice or over a newer one.

Lifecycle of one real price change (one SKU per operation):

  intent ----------> blocked                 gate refused before sending (nothing sent)
    |  \-----------> not_sent                recovered: the process died before submission
    v
  submitting ------> blocked                 the client's own gate refused (nothing sent)
       |  \--------> failed                  refused, and the provider states nothing changed
       |  \--------> uncertain               timeout / lost connection / any unexpected error,
       |                                     duplicate_blocked / partial / an unproven
       |                                     rejection, or recovered: died after submission
       |                                     began (even after the provider answered)
       |  \--------> verified                accepted / confirmed AND an immediate, fresh,
       |                                     provider-timestamped read-back shows the price
       |  \--------> mismatch                ... the read-back shows another price
       \-----------> unconfirmed             accepted / confirmed, not (yet) verified
  uncertain / unconfirmed --> verified        a FRESH read-back shows the requested price
                          \-> mismatch        a fresh read-back shows another price
  (legacy) confirmed --> unconfirmed         written only by releases before S5a; recovery
                                             never finalizes it as applied
  uncertain / unconfirmed / mismatch --> resolved_applied | resolved_not_applied   (manual)

The `submitting` state is committed BEFORE the request is sent. So an operation still in
`intent` was certainly never sent, and one in `submitting` may have been. Nothing is ever
resent automatically.

Delayed workers (fencing). A worker can pause for longer than its claim's lease (a frozen
process or VM) and resume. An expired lease does not prove the worker has stopped, so:
  * recovery treats `submitting` with an expired claim as UNCERTAIN (never as not sent), which
    keeps blocking the SKU; `intent` it may call not_sent, because the worker's own
    intent -> submitting compare-and-set then fails and it sends nothing;
  * the worker proves it still holds an UNEXPIRED claim (locks.fence) in the same transaction
    as creating the intent, as committing "submitting", and as its last check before sending
    (together with the operation still being `submitting`). If any fails, it stops before
    sending - and, knowing it never sent, may record the operation as not_sent.
What this cannot cover: a worker that passed its last check and pauses *inside* the request
(the bytes may reach the marketplace minutes later). Its operation is then uncertain and blocks
the SKU until a read-back or an admin resolves it. The claim only protects processes that share
this database; nothing here can stop a second deployment with its own database, and no
provider-side fencing token is known to exist.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app import locks
from app.db import utcnow
from app.models import JobLock, PriceOperation

IN_FLIGHT = ("intent", "submitting", "confirmed")      # an owner is (or was) working on it
UNRESOLVED = ("uncertain", "unconfirmed", "mismatch")   # block further real changes of the SKU
NEEDS_VERIFICATION = ("uncertain", "unconfirmed")
TERMINAL = ("blocked", "not_sent", "failed", "applied", "verified", "resolved_applied",
            "resolved_not_applied")
STATES = IN_FLIGHT + UNRESOLVED + TERMINAL


_RESOLVE = ("check the listing's price in Seller Central, then record the result (admin: the "
            "Operations tab, POST /api/pricing/<SKU>/resolve or `price-change-resolve`)")
NEXT_STEPS = {
    "intent": "In progress - or interrupted: recovery classifies it once its claim expires "
              "(at most 5 minutes).",
    "submitting": "Being sent - or interrupted: once its claim expires recovery records it as "
                  "uncertain. Never resent.",
    "confirmed": "Legacy record of a provider confirmation (not proof): recovery turns it into "
                 "'awaiting verification'.",
    "uncertain": "Outcome UNKNOWN; the SKU refuses further changes. It is verified "
                 f"automatically by reading the price back; otherwise {_RESOLVE}. Never resent.",
    "unconfirmed": "The provider accepted or confirmed it, but that is not proof: awaiting "
                   "verification. The SKU refuses further changes. Verified automatically by "
                   f"reading the price back; otherwise {_RESOLVE}.",
    "mismatch": f"The read-back showed a different price; the SKU refuses changes. {_RESOLVE}.",
    "blocked": "Refused before sending (emergency stop, live-mutation switches or account "
               "health). Nothing changed.",
    "not_sent": "Never sent (stopped before submission). Nothing changed.",
    "failed": "Refused by the integration. Nothing changed; see the audit log for the error.",
    "applied": "Done (recorded before S5a on the integration's confirmation, without "
               "read-back).",
    "verified": "Done (verified by reading the price back).",
    "resolved_applied": "Resolved manually: recorded as applied.",
    "resolved_not_applied": "Resolved manually: recorded as not applied.",
}


class StaleTransition(RuntimeError):
    """The operation was no longer in the expected state (another process moved it)."""


def create_intent(session_factory: sessionmaker, *, sku: str, expected_before: float | None,
                  target: float, actor: str, job_run_id: int | None, reason: str, mode: str,
                  claim_key: str, claim_owner: str, scope: str = "pricing",
                  action: str = "set_price", claim_ttl: float | None = None) -> PriceOperation:
    """Commit the intent. Nothing may be sent unless this returned. With `claim_ttl`, the
    per-SKU claim is fenced in the same transaction (locks.fence): a holder whose lease expired
    or was taken over gets LockLostError and no record is written."""
    now = utcnow()
    with session_factory() as s:
        if claim_ttl is not None:
            locks.fence(s, claim_key, claim_owner, now, claim_ttl)
        op = PriceOperation(operation_id=uuid.uuid4().hex, sku=sku, action=action, scope=scope,
                            expected_before=expected_before, target=target, actor=actor[:64],
                            job_run_id=job_run_id, reason=reason, mode=mode, state="intent",
                            claim_key=claim_key, claim_owner=claim_owner, created_at=now,
                            updated_at=now)
        s.add(op)
        s.commit()
        s.refresh(op)
        s.expunge(op)
        return op


def transition(session: Session, op_id: int, from_states: tuple[str, ...], to_state: str,
               **values) -> bool:
    """Compare-and-set in the CALLER's transaction (commits with its audit row and alert).
    Returns False - and changes nothing - unless the operation is in one of `from_states`."""
    assert to_state in STATES, to_state
    n = session.execute(update(PriceOperation)
                        .where(PriceOperation.id == op_id, PriceOperation.state.in_(from_states))
                        .values(state=to_state, updated_at=utcnow(), **values)
                        .execution_options(synchronize_session=False)).rowcount
    return n == 1


def claim_alive(session: Session, op: PriceOperation, now: datetime) -> bool:
    """Is the process that owns this operation still holding its per-SKU claim?"""
    lock = session.get(JobLock, op.claim_key)
    return lock is not None and lock.owner == op.claim_owner and lock.expires_at > now


def unresolved(session: Session, sku: str, mode: str) -> PriceOperation | None:
    return session.scalar(select(PriceOperation).where(
        PriceOperation.sku == sku, PriceOperation.mode == mode,
        PriceOperation.state.in_(UNRESOLVED)).order_by(PriceOperation.id.desc()).limit(1))


def in_flight(session: Session, mode: str, sku: str | None = None) -> list[PriceOperation]:
    q = select(PriceOperation).where(PriceOperation.mode == mode,
                                     PriceOperation.state.in_(IN_FLIGHT))
    if sku is not None:
        q = q.where(PriceOperation.sku == sku)
    return list(session.scalars(q.order_by(PriceOperation.id)))


def get(session: Session, op_id: int) -> PriceOperation | None:
    return session.get(PriceOperation, op_id)
