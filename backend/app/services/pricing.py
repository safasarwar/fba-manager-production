"""Pricing views and the guarded price-change workflow.

Every price change request produces exactly one audit row, whatever the outcome:
  no_change   - requested price equals the current price, nothing sent
  rejected    - failed guardrails (price configuration, min/max price, max % change, daily
                limit), another change for the same SKU is in progress, or an earlier change of
                this SKU has an unresolved (uncertain / mismatched) outcome
  proposed    - dry run, nothing sent; records the account-health gate and emergency-stop
                state, but does NOT authorize a real change (both are checked again)
  blocked     - refused by the emergency stop, the mutation switches or the account-health gate
                (app/mutation_gate.py); nothing sent
  failed      - the integration refused it or could not send it (PermanentIntegrationError):
                nothing changed -> no DB change
  uncertain   - the request may have reached the marketplace but its result is unknown (timeout,
                connection lost, any unexpected error once sending started); no DB change
  unconfirmed - the provider accepted / confirmed it, but no fresh read-back shows it yet
                (awaiting verification); no DB change
  mismatch    - the provider answered, but the read-back shows another price
  applied     - VERIFIED: a fresh, provider-timestamped read-back shows the requested price;
                DB updated in the SAME transaction as this row
(Recovery may later record one for a request whose process died: not_sent / uncertain /
unconfirmed.)

The write contract (S5a). The request carries the operation's id as its idempotency key (one
key per operation; nothing is ever resent, so no retry reuses it). Live mode requires a
provider that supports idempotency keys. The provider's answer is a typed WriteResult, and NO
answer counts as applied: accepted / confirmed are read back at once (_verify_now) and are
"applied" only on a fresh match; duplicate_blocked / partial / an unproven rejection are
uncertain; a rejection is a failure only when the provider rules a change out. A provider
preview, when offered, must agree with what our rules validated before anything is sent.

Durable operations (app/operations.py, table price_operations). Once a real change passes
validation under its claim, an INTENT is committed before anything can be sent; the gate is
checked again; "submitting" is committed immediately before the request; the answer and its
read-back are then recorded in ONE transaction. Each state change commits together with its
audit row and alert. So after a crash at any point, recover_interrupted_operations() can tell
what is known:
  * died before the intent commit      -> no record and nothing sent (only the claim remains,
                                          and expires)
  * died after intent, before submit   -> "not_sent" (sending only follows a committed submit)
  * died after submission began, before the outcome was recorded (even after the provider
    answered)                          -> "uncertain": it may or may not have reached the
                                          marketplace; alert + notification; never resent
  * died after recording the outcome   -> nothing to do
A database error at a boundary has the same effect as a crash there: the operation keeps its
last committed state and recovery classifies it - never as success or failure without evidence.
Whether an operation is still being worked on is decided by its per-SKU claim (job_locks):
recovery only touches operations whose claim is gone, expired or owned by someone else.

Guardrails fail closed: a SKU without a valid floor, ceiling or known current price cannot be
changed. A non-dry-run change holds a per-SKU claim (an expiring lock in job_locks) from final
validation until it is recorded, so two concurrent requests can never both validate against the
same price or both use up the same daily allowance. The mutation gate (emergency stop, switches,
account health) is checked before the claim is taken and again under the claim as the very last
step before the integration call (whose client checks it once more itself). The claim is
renewed while the integration call is in flight, no database transaction is open during that
call, and the final save is a compare-and-set that never overwrites a stored price that changed
meanwhile.

Outcome alerts (category "pricing", one active alert per SKU and kind, written in the same
transaction as the audit row; kinds rejected / blocked / failed / uncertain / mismatch):
  * uncertain and unconfirmed changes are NEVER resent. The SKU refuses further real changes
    until the outcome is resolved - automatically by reconcile_price_changes (reads the price
    back: verified -> recorded as applied; a different price -> mismatch) or manually with
    resolve_price_change (CLI price-change-resolve) after checking Seller Central. One still
    unresolved after PRICE_UNCONFIRMED_ALERT_MINUTES escalates to critical.
  * uncertain / mismatch alerts and escalations are also queued for webhook delivery
    (app/outbox.py); rejected / blocked / failed ones are shown on the dashboard only.
  * a later applied change of the SKU resolves its rejected / blocked / failed alerts.
There is no batch price change, so a partial batch result cannot occur (one SKU per call).
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app import locks, operations, outbox
from app.audit import add_audit, log_audit, record_audit
from app.config import Settings
from app.db import utcnow
from app.emergency_stop import read_state as read_stop_state
from app.emergency_stop import require_not_stopped
from app.health_gate import AccountHealthBlocked, evaluate_safely, require_healthy
from app.integrations.base import (
    IntegrationError,
    MutationOutcomeUnknown,
    PermanentIntegrationError,
    SellingPartnerApi,
    TransientIntegrationError,
    normalize_write_result,
)
from app.jobs.runner import LockHeartbeat
from app.models import Alert, AuditLog, PriceOperation, PriceSnapshot, Product
from app.notifications import Notifier
from app.safety import MutationBlocked, check_live_actor, check_mutation_allowed
from app.services.alerts import ACTIVE, upsert_alert

log = logging.getLogger("fba.pricing")

DAILY_WINDOW = timedelta(hours=24)
CLAIM_TTL_SECONDS = 300  # longer than any single price-update call; expires if the process dies
UNRESOLVED_KINDS = ("uncertain", "mismatch")  # alert kinds of an unresolved operation
CLEARED_BY_SUCCESS = ("rejected", "blocked", "failed")
RESOLVE_COMMAND = "python -m app.cli price-change-resolve"

# kind -> (initial severity, queue a notification, title, next step)
ALERT_KINDS = {
    "rejected": ("warning", False, "price change rejected",
                 "Nothing was sent. Correct the request (price limits, configuration) and try "
                 "again."),
    "blocked": ("warning", False, "price change blocked",
                "Nothing was sent. Check the emergency stop, the live-mutation switches and the "
                "account-health gate before trying again."),
    "failed": ("warning", False, "price change failed",
               "The integration refused it or could not send it; the price was not changed. "
               "See the audit entry for the error."),
    "uncertain": ("warning", True, "price change outcome UNKNOWN",
                  "It may or may not have been applied and is NOT resent. It is verified "
                  "automatically (job reconcile_price_changes); otherwise check the price in "
                  f"Seller Central and record it with `{RESOLVE_COMMAND} SKU --applied` or "
                  "`--not-applied`. Real price changes of this SKU are refused until then."),
    "mismatch": ("critical", True, "price after change does NOT match",
                 "The marketplace shows neither the old nor the requested price. Check the "
                 f"listing in Seller Central, then record the result with `{RESOLVE_COMMAND} "
                 "SKU --applied` or `--not-applied`. Real price changes of this SKU are refused "
                 "until then."),
}


class PriceValidationError(ValueError):
    pass


class PriceChangeConflict(PriceValidationError):
    """Another change for this SKU is in progress, the price moved since it was checked, or an
    earlier change's outcome is still unresolved."""


class UnconfirmedMutation(RuntimeError):
    """The change was (or may have been) sent, but is not confirmed. Never resent."""


@dataclass
class PriceChangeOutcome:
    sku: str
    outcome: str
    old_price: float | None
    new_price: float
    message: str
    audit_id: int
    request_id: str | None = None
    is_mock: bool = True
    health_gate: dict | None = None  # the account-health gate state (dry runs and real changes)
    emergency_stop: dict | None = None  # the stop state seen by a dry run


def latest_prices(session: Session) -> dict[str, PriceSnapshot]:
    latest = (
        select(PriceSnapshot.sku, func.max(PriceSnapshot.captured_at).label("ts"))
        .group_by(PriceSnapshot.sku).subquery()
    )
    rows = session.scalars(
        select(PriceSnapshot).join(
            latest, (PriceSnapshot.sku == latest.c.sku) & (PriceSnapshot.captured_at == latest.c.ts)
        )
    )
    return {r.sku: r for r in rows}


def unit_margin(p: Product, price: float | None) -> float | None:
    if price is None or p.unit_cost is None or p.fba_fee is None:
        return None
    referral = price * (p.referral_fee_pct or 0) / 100
    return round(price - p.unit_cost - p.fba_fee - referral, 2)


def _positive(x: float | None) -> bool:
    return x is not None and math.isfinite(x) and x > 0


def validate_price_change(p: Product, new_price: float, settings: Settings) -> None:
    if not _positive(new_price):
        raise PriceValidationError("Price must be a positive number")
    if not (_positive(p.min_price) and _positive(p.max_price)):
        raise PriceValidationError(
            f"{p.sku} has no valid price floor and ceiling configured; price changes are "
            "refused until both are set")
    if p.min_price > p.max_price:
        raise PriceValidationError(
            f"{p.sku} floor {p.min_price:.2f} is above its ceiling {p.max_price:.2f}; fix the "
            "price configuration first")
    if not _positive(p.current_price):
        raise PriceValidationError(
            f"The current price of {p.sku} is unknown; sync prices before changing it")
    if new_price < p.min_price:
        raise PriceValidationError(f"{new_price:.2f} is below the floor {p.min_price:.2f}")
    if new_price > p.max_price:
        raise PriceValidationError(f"{new_price:.2f} is above the ceiling {p.max_price:.2f}")
    pct = abs(new_price - p.current_price) / p.current_price * 100
    if pct > settings.price_max_change_pct:
        raise PriceValidationError(
            f"Change of {pct:.1f}% exceeds PRICE_MAX_CHANGE_PCT={settings.price_max_change_pct}")
    margin = unit_margin(p, new_price)
    if margin is not None and margin <= 0:
        raise PriceValidationError(f"Price {new_price:.2f} leaves a non-positive margin ({margin})")


def daily_moved_pct(session: Session, sku: str, mode: str) -> float:
    """Sum of the absolute % moves of the SKU's APPLIED price changes in the last 24 hours."""
    since = utcnow() - DAILY_WINDOW
    total = 0.0
    for a in session.scalars(select(AuditLog).where(
            AuditLog.action == "price_change", AuditLog.outcome == "applied",
            AuditLog.entity_id == sku, AuditLog.mode == mode, AuditLog.ts >= since)):
        before = (a.before or {}).get("price")
        after = (a.after or {}).get("price")
        if not (_positive(before) and _positive(after)):
            raise PriceValidationError(  # fail closed: the allowance cannot be computed
                f"Cannot verify today's price changes for {sku} (audit #{a.id} has no valid "
                "before/after price)")
        total += abs(after - before) / before * 100
    return total


def validate_daily_limit(session: Session, p: Product, new_price: float,
                         settings: Settings) -> None:
    moved = daily_moved_pct(session, p.sku, settings.data_source)
    step = abs(new_price - p.current_price) / p.current_price * 100
    if moved + step > settings.price_max_daily_change_pct:
        raise PriceValidationError(
            f"{p.sku} already moved {moved:.1f}% in the last 24 h; another {step:.1f}% would "
            f"exceed PRICE_MAX_DAILY_CHANGE_PCT={settings.price_max_daily_change_pct}")


def _gate_details(e: MutationBlocked) -> dict:
    return {"health_gate": e.result.to_dict()} if isinstance(e, AccountHealthBlocked) else {}


def _load_sellable(session: Session, sku: str) -> Product:
    product = session.scalar(select(Product).where(Product.sku == sku))
    if product is None or product.is_parent:
        raise LookupError(f"Sellable SKU {sku} not found")
    return product


# --- outcome alerts ------------------------------------------------------------------------


def _alert_key(kind: str, sku: str) -> str:
    return f"pricing:{kind}:{sku}"


def _price(x: float | None) -> str:
    return "unknown" if x is None else f"${x:.2f}"


def _raise_alert(session: Session, settings: Settings, *, kind: str, sku: str, audit_id: int,
                 old: float | None, new: float, category: str, detail: str = "",
                 operation_id: str | None = None) -> int | None:
    """Upsert the SKU's alert of this kind; returns the queued notification id, if any."""
    severity, notify, title, next_step = ALERT_KINDS[kind]
    op = f" [operation {operation_id}]" if operation_id else ""
    message = (f"Operation #{audit_id}{op}: {sku} {_price(old)} -> {_price(new)}. Category: "
               f"{category}.{f' {detail}' if detail else ''} Next step: "
               f"{next_step.replace('SKU', sku)}")
    alert = upsert_alert(session, dedupe_key=_alert_key(kind, sku), category="pricing",
                         severity=severity, title=f"{sku}: {title}", message=message,
                         entity_type="product", entity_id=sku, data_source=settings.data_source)
    if not notify:
        return None
    session.flush()
    row = outbox.enqueue(session, dedupe_key=alert.dedupe_key, severity=severity,
                         title=alert.title, message=message, data_source=settings.data_source,
                         alert_id=alert.id, data={"operation_id": audit_id, "sku": sku,
                                                  "operation_uuid": operation_id,
                                                  "category": category})
    session.flush()
    return row.id


def _active_alert(session: Session, kind: str, sku: str, mode: str) -> Alert | None:
    return session.scalar(select(Alert).where(
        Alert.dedupe_key == _alert_key(kind, sku), Alert.status.in_(ACTIVE),
        Alert.data_source == mode).limit(1))


def _resolve_alerts(session: Session, sku: str, kinds, mode: str) -> list[Alert]:
    rows = list(session.scalars(select(Alert).where(
        Alert.dedupe_key.in_([_alert_key(k, sku) for k in kinds]),
        Alert.status.in_(ACTIVE), Alert.data_source == mode)))
    for a in rows:
        a.status, a.resolved_at = "resolved", utcnow()
    return rows


def _uncertain_category(e: Exception) -> str:
    if isinstance(e, MutationOutcomeUnknown):
        return "outcome_unknown"
    if isinstance(e, TransientIntegrationError):
        return "timeout_or_connection_lost"
    return "unexpected_error"


def _deliver(session_factory: sessionmaker, notifier: Notifier | None, ids: list[int]) -> None:
    if notifier is not None and ids:
        outbox.deliver_pending(session_factory, notifier, ids=ids)


def _op_fields(op: PriceOperation, *, actor: str, outcome: str, job_run_id: int | None = None,
               **details) -> dict:
    """Audit-row fields for an outcome of `op` recorded by someone other than its requester
    (recovery, reconciliation, manual resolution)."""
    return dict(actor=actor, action="price_change", mode=op.mode, outcome=outcome,
                entity_type="product", entity_id=op.sku, before={"price": op.expected_before},
                after={"price": op.target}, job_run_id=job_run_id,
                details={"reason": op.reason, "dry_run": False, "operation_id": op.operation_id,
                         "requested_by": op.actor, **details})


def _apply_locally(session: Session, op: PriceOperation) -> bool:
    """Compare-and-set of the local price: never overwrites a price that changed meanwhile."""
    return session.execute(update(Product).where(Product.sku == op.sku,
                                                 Product.current_price == op.expected_before)
                           .values(current_price=op.target)
                           .execution_options(synchronize_session=False)).rowcount == 1


# --- the provider write contract ---------------------------------------------------------


class WriteContractUnsupported(MutationBlocked):
    """The write provider cannot meet the contract this mode requires. Nothing was sent."""


class PreviewRefused(MutationBlocked):
    """The provider's preview disagrees with what was validated, or is unavailable. Nothing
    was sent."""


def require_write_contract(writer, settings: Settings) -> None:
    """Live mode (or REQUIRE_PROVIDER_IDEMPOTENCY) needs a provider that takes an idempotency
    key. That does NOT make execution exactly-once - the key's retention is the provider's and
    unknown here - it only lets the provider refuse a repeat of this operation."""
    if settings.provider_idempotency_required and not getattr(writer, "supports_idempotency",
                                                              False):
        raise WriteContractUnsupported(
            "pricing", "the write provider does not support idempotency keys, which this mode "
                       "requires")


def check_provider_preview(writer, *, sku: str, expected_before: float | None, new_price: float,
                           settings: Settings) -> None:
    """If the provider offers a preview (a dry run that sends nothing), it must describe exactly
    the change our rules validated: same SKU, marketplace, current and proposed price, within
    our floor and ceiling, and nothing the provider itself would refuse."""
    if not getattr(writer, "supports_preview", False):
        return
    try:
        p = writer.preview_price(sku, new_price)
    except Exception as e:  # noqa: BLE001 - without a preview we cannot compare: do not send
        raise PreviewRefused("pricing", f"the provider preview failed ({type(e).__name__})")
    problems = []
    if p.sku != sku:
        problems.append(f"it is for SKU {p.sku}")
    if p.marketplace_id != settings.sp_api_marketplace_id:
        problems.append(f"it is for marketplace {p.marketplace_id}")
    if p.proposed_price is None or round(p.proposed_price, 2) != round(new_price, 2):
        problems.append(f"it proposes {_price(p.proposed_price)}")
    if p.current_price is None or expected_before is None or \
            round(p.current_price, 2) != round(expected_before, 2):
        problems.append(f"it shows the current price as {_price(p.current_price)}, not "
                        f"{_price(expected_before)}")
    if p.blocking:
        problems.append("the provider would refuse it: " + "; ".join(p.warnings or ("no reason",)))
    if problems:
        raise PreviewRefused("pricing", "the provider preview does not match: " +
                             ", ".join(problems))


def _verify_now(reader, sku: str, since: datetime) -> tuple[float | None, str]:
    """Read the price back once, right after the provider answered. Returns (observed price,
    "") when the read-back is evidence, else (None, why not). Never raises."""
    if not callable(getattr(reader, "get_pricing", None)):
        return None, "the provider offers no price read-back"
    try:
        quotes = list(reader.get_pricing([sku]))
    except Exception as e:  # noqa: BLE001 - no evidence either way
        return None, f"the read-back failed ({type(e).__name__})"
    observed = _read_back(quotes, sku, since)
    if observed is None:
        return None, "no fresh, timestamped, unambiguous read-back yet"
    return observed, ""


def _verdict(observed: float | None, *, expected_before: float | None, target: float) -> str:
    """verified / mismatch / pending. The old price is not proof that nothing changed (the
    marketplace may apply it later), so it stays pending."""
    if observed is None:
        return "pending"
    if observed == round(target, 2):
        return "verified"
    if expected_before is not None and observed == round(expected_before, 2):
        return "pending"
    return "mismatch"


def _pause_point(name: str) -> None:
    """A boundary BETWEEN transactions in change_price (no database lock is held here). Does
    nothing; tests replace it to freeze a worker at an exact point (delayed-worker tests)."""


# --- the workflow --------------------------------------------------------------------------


def change_price(
    session_factory: sessionmaker,
    settings: Settings,
    get_sp_api: Callable[[], SellingPartnerApi],
    *,
    sku: str,
    new_price: float,
    reason: str,
    actor: str,
    dry_run: bool = True,
    job_run_id: int | None = None,
    actor_role: str = "viewer",
    actor_mfa_verified: bool = False,
    notifier: Notifier | None = None,
) -> PriceChangeOutcome:
    new_price = round(new_price, 2) if math.isfinite(new_price) else new_price
    mode = settings.data_source

    def fields(outcome: str, old: float | None, **details) -> dict:
        return dict(actor=actor, action="price_change", mode=mode, outcome=outcome,
                    entity_type="product", entity_id=sku, before={"price": old},
                    after={"price": new_price}, details={"reason": reason, "dry_run": dry_run,
                                                         **details},
                    job_run_id=job_run_id)

    def audit(outcome: str, old: float | None, *, alert: str | None = None,
              category: str = "", alert_detail: str = "", op: PriceOperation | None = None,
              from_states: tuple[str, ...] = (), to_state: str | None = None,
              op_values: dict | None = None, **details) -> int | None:
        """The audit row, (real changes only) its outcome alert and (with `op`) the operation's
        state change - all in ONE transaction. Returns None, writing nothing, if the operation
        was meanwhile moved on by another process (recovery)."""
        queued: list[int] = []

        def also(session: Session, row: AuditLog) -> None:
            if op is not None and not operations.transition(
                    session, op.id, from_states, to_state, outcome_audit_id=row.id,
                    **(op_values or {})):
                raise operations.StaleTransition(op.operation_id)
            if alert and not dry_run:
                nid = _raise_alert(session, settings, kind=alert, sku=sku, audit_id=row.id,
                                   old=old, new=new_price, category=category or outcome,
                                   detail=alert_detail,
                                   operation_id=op.operation_id if op else None)
                if nid:
                    queued.append(nid)

        if alert:
            details["category"] = category or outcome
        if op is not None:
            details["operation_id"] = op.operation_id
        try:
            audit_id = record_audit(session_factory, **fields(outcome, old, **details),
                                    also=also if op is not None or (alert and not dry_run)
                                    else None)
        except operations.StaleTransition:
            log.warning("price operation %s was already moved on by another process; its "
                        "outcome %r was not recorded twice", op.operation_id, outcome)
            return None
        _deliver(session_factory, notifier, queued)
        return audit_id

    def check(session: Session, product: Product) -> None:
        try:
            validate_price_change(product, new_price, settings)
            validate_daily_limit(session, product, new_price, settings)
        except PriceValidationError as e:
            audit("rejected", product.current_price, error=str(e), alert="rejected",
                  category="guardrail", alert_detail=str(e))
            raise

    def permit():
        """The mutation gate (same checks as app/mutation_gate.py, which the client applies
        again itself): switches, account health, emergency stop. Returns the health result."""
        check_mutation_allowed(settings, "pricing")
        gate = require_healthy(session_factory, settings, "pricing")
        require_not_stopped(session_factory, "pricing")
        return gate

    def check_resolved(session: Session, old: float | None) -> None:
        pending = operations.unresolved(session, sku, mode)
        if pending is not None:
            msg = (f"An earlier price change of {sku} (operation {pending.operation_id}) has an "
                   f"unresolved outcome ({pending.state}); nothing was sent. Resolve it first - "
                   "it is never resent automatically.")
            audit("rejected", old, error=msg)   # its own alert already says what to do
            raise PriceChangeConflict(msg)

    if not dry_run:  # an interrupted earlier change of this SKU must be classified first
        recover_interrupted_operations(session_factory, settings, sku=sku, notifier=notifier)

    with session_factory() as session:
        product = _load_sellable(session, sku)
        old = product.current_price

        if old is not None and round(old, 2) == new_price:
            aid = audit("no_change", old)
            return PriceChangeOutcome(sku, "no_change", old, new_price,
                                      "Price is already set to this value - nothing was sent.",
                                      aid, is_mock=settings.is_mock)

        check(session, product)

        if dry_run:
            gate = evaluate_safely(session_factory, settings).to_dict()
            stop = read_stop_state(session_factory).to_dict()
            aid = audit("proposed", old, health_gate=gate, emergency_stop=stop,
                        authorizes_real_change=False)
            msg = ("Dry run - nothing was sent. It does not authorize a real change: account "
                   "health and the emergency stop are checked again when one is requested.")
            if stop["active"]:
                msg += " A real change is currently blocked: the emergency stop is active."
            if not gate["allows_mutation"]:
                msg += (f" A real change is currently blocked: account health is "
                        f"{gate['state']} ({gate['reason']}).")
            if operations.unresolved(session, sku, mode) is not None:
                msg += (" A real change is currently refused: an earlier change of this SKU has "
                        "an unresolved outcome.")
            return PriceChangeOutcome(sku, "proposed", old, new_price, msg, aid,
                                      is_mock=settings.is_mock, health_gate=gate,
                                      emergency_stop=stop)

        try:
            check_live_actor(settings, "pricing", role=actor_role, mfa_verified=actor_mfa_verified)
            permit()
        except MutationBlocked as e:
            audit("blocked", old, error=e.reason, alert="blocked", category=type(e).__name__,
                  alert_detail=e.reason, **_gate_details(e))
            raise
        check_resolved(session, old)
        product_id = product.id

    claim, owner = f"price_change:{product_id}", uuid.uuid4().hex
    if not locks.acquire(session_factory, claim, owner, utcnow(), CLAIM_TTL_SECONDS):
        msg = f"Another price change for {sku} is in progress; try again shortly"
        audit("rejected", old, error=msg)
        raise PriceChangeConflict(msg)
    # Keep the claim alive while waiting on the integration (it would otherwise expire after
    # CLAIM_TTL_SECONDS and let a second request validate against the same, stale price). A live
    # claim also tells recovery that this operation's owner is still working on it.
    keeper = LockHeartbeat(session_factory, claim, owner, CLAIM_TTL_SECONDS, utcnow,
                           kind="price_change")
    keeper.start(CLAIM_TTL_SECONDS / 3)
    try:
        # Re-check under the claim: nothing else can change this SKU's price through this
        # workflow now, and a change that finished in the meantime is seen.
        with session_factory() as session:
            product = _load_sellable(session, sku)
            if product.current_price != old:
                msg = (f"The price of {sku} changed from {old} to {product.current_price} while "
                       "this request was being checked; nothing was sent")
                audit("rejected", product.current_price, error=msg)
                raise PriceChangeConflict(msg)
            check(session, product)
            check_resolved(session, old)
        if keeper.lost:  # (no database transaction is open from here until the final save)
            msg = f"The price-change claim for {sku} was lost; nothing was sent"
            audit("rejected", old, error=msg)
            raise PriceChangeConflict(msg)

        _pause_point("before_intent")
        # 1. The durable intent. Nothing can be sent unless it is committed - and only by the
        #    holder of an unexpired claim (fenced in the same transaction).
        try:
            op = operations.create_intent(
                session_factory, sku=sku, expected_before=old, target=new_price, actor=actor,
                job_run_id=job_run_id, reason=reason, mode=mode, claim_key=claim,
                claim_owner=owner, claim_ttl=CLAIM_TTL_SECONDS)
        except locks.LockLostError:
            msg = (f"The price-change claim for {sku} expired or was taken over while this "
                   "request was paused; nothing was sent")
            audit("rejected", old, error=msg)
            raise PriceChangeConflict(msg) from None

        def stop_unsent(from_states: tuple[str, ...], why: str) -> None:
            """This worker never called the integration for `op`: record that (not_sent),
            also correcting an "uncertain" set by recovery while it was paused."""
            fixed = []

            def also(session: Session, row: AuditLog) -> None:
                if not operations.transition(session, op.id, from_states, "not_sent",
                                             outcome_audit_id=row.id,
                                             finalized_at=utcnow()):
                    raise operations.StaleTransition(op.operation_id)
                fixed.extend(_resolve_alerts(session, sku, ("uncertain",), mode))

            try:
                record_audit(session_factory, **fields(
                    "not_sent", old, operation_id=op.operation_id, error=why,
                    aborted_by_worker=True), also=also)
            except operations.StaleTransition:
                log.warning("operation %s moved on meanwhile; left as it is", op.operation_id)
            raise PriceChangeConflict(f"{why}; nothing was sent (operation {op.operation_id})")

        # 2. Stop / switches / health may have changed meanwhile: decide again, last thing.
        try:
            gate = permit().to_dict()
        except MutationBlocked as e:
            audit("blocked", old, error=e.reason, under_claim=True, alert="blocked",
                  category=type(e).__name__, alert_detail=e.reason, op=op,
                  from_states=("intent",), to_state="blocked", **_gate_details(e))
            raise

        # 2b. The write provider and its contract, and - if it offers one - its preview. All
        #     before submission: a refusal here is reliably "nothing sent".
        try:
            writer = get_sp_api()
        except IntegrationError as e:          # e.g. not configured: nothing can be sent
            audit("failed", old, error=f"{type(e).__name__}: {e}", alert="failed",
                  category=type(e).__name__, op=op, from_states=("intent",),
                  to_state="failed", op_values={"detail": {"error_type": type(e).__name__}})
            raise
        try:
            require_write_contract(writer, settings)
            check_provider_preview(writer, sku=sku, expected_before=old, new_price=new_price,
                                   settings=settings)
        except MutationBlocked as e:
            audit("blocked", old, error=e.reason, under_claim=True, alert="blocked",
                  category=type(e).__name__, alert_detail=e.reason, op=op,
                  from_states=("intent",), to_state="blocked")
            raise

        _pause_point("before_submit")
        # 3. Submission begins: committed BEFORE the request, so a crash from here on is
        #    "uncertain", and one before it is reliably "not sent". Fenced: a paused worker
        #    whose claim expired stops here.
        try:
            with session_factory() as s:
                locks.fence(s, claim, owner, utcnow(), CLAIM_TTL_SECONDS)
                submitted_at = utcnow()     # a read-back must be observed after this
                moved = operations.transition(s, op.id, ("intent",), "submitting",
                                              submit_started_at=submitted_at)
                if not moved:
                    raise PriceChangeConflict(f"Operation {op.operation_id} was moved on by "
                                              "another process before it was sent; nothing was "
                                              "sent")
                s.commit()
        except locks.LockLostError:
            stop_unsent(("intent",), "the price-change claim expired or was taken over before "
                                     "submission")

        _pause_point("before_final_check")
        # 4. Last checks, as close to the request as this process can make them: the gate
        #    (stop / switches / health) once more, then the fence - this worker still holds
        #    an unexpired claim and the operation is still "submitting" (not classified by
        #    recovery meanwhile). The client's own gate check follows inside update_price.
        #    Nothing can make this atomic with the remote request: a stop switched on after
        #    the last check cannot recall a request already on its way.
        try:
            gate = permit().to_dict()
        except MutationBlocked as e:
            audit("blocked", old, error=e.reason, under_claim=True, alert="blocked",
                  category=type(e).__name__, alert_detail=e.reason, op=op,
                  from_states=("submitting",), to_state="blocked", **_gate_details(e))
            raise
        try:
            with session_factory() as s:
                locks.fence(s, claim, owner, utcnow(), CLAIM_TTL_SECONDS)
                state = s.scalar(select(PriceOperation.state).where(PriceOperation.id == op.id))
                s.commit()
        except locks.LockLostError:
            state = None
        if state != "submitting":
            stop_unsent(("submitting", "uncertain"),
                        "the price-change claim expired or was taken over, or the operation "
                        "was classified by recovery, before the request was sent")

        _pause_point("before_send")
        # 5. The request - with this operation's own id as the idempotency key when the
        #    provider supports one (never reused for another operation; the operation is never
        #    resent automatically, so no retry reuses it either).
        try:
            if getattr(writer, "supports_idempotency", False):
                raw = writer.update_price(sku, new_price, idempotency_key=op.operation_id)
            else:
                raw = writer.update_price(sku, new_price)
            result = normalize_write_result(raw)
        except MutationBlocked as e:  # refused by the integration's own check: nothing sent
            audit("blocked", old, error=e.reason, alert="blocked", category=type(e).__name__,
                  alert_detail=e.reason, op=op, from_states=("submitting",), to_state="blocked",
                  op_values={"response_at": utcnow()}, **_gate_details(e))
            raise
        except PermanentIntegrationError as e:  # the provider's statement: nothing changed
            audit("failed", old, error=f"{type(e).__name__}: {e}", alert="failed",
                  category=type(e).__name__, op=op, from_states=("submitting",),
                  to_state="failed", op_values={"response_at": utcnow(),
                                                "detail": {"error_type": type(e).__name__}})
            raise
        except Exception as e:  # noqa: BLE001 - once sending started, anything else is unknown
            category = _uncertain_category(e)
            aid = audit("uncertain", old, error=f"{type(e).__name__}: {e}", category=category,
                        alert="uncertain", op=op, from_states=("submitting",),
                        to_state="uncertain",
                        op_values={"detail": {"category": category,
                                              "error_type": type(e).__name__}})
            log.error("price change for %s: outcome unknown (%s, operation %s); not resent",
                      sku, category, op.operation_id)
            raise UnconfirmedMutation(
                f"The outcome of the price change for {sku} is unknown (audit #{aid}, operation "
                f"{op.operation_id}, {category}). It is not resent; it will be verified, or "
                "must be resolved manually.") from e

        answer = {"provider_result": result.kind, "request_id": result.request_id,
                  "message": (result.message or "")[:200], "is_mock": result.is_mock}
        if result.kind == "rejected" and result.mutation_ruled_out:
            audit("failed", old, error=f"rejected by the provider: {result.message}",
                  alert="failed", category="rejected_by_provider", op=op,
                  from_states=("submitting",), to_state="failed",
                  op_values={"response_at": utcnow(), "request_id": result.request_id,
                             "detail": {"category": "rejected_by_provider", **answer}})
            raise PermanentIntegrationError(
                f"The provider rejected the price change for {sku} and states that nothing "
                f"changed: {result.message}")
        if result.kind not in ("accepted", "confirmed"):
            # duplicate_blocked, partial, or a rejection that does not rule a change out:
            # something may have been applied (now or by an earlier submission) -> uncertain.
            category = ("rejected_unproven" if result.kind == "rejected"
                        else f"provider_{result.kind}")
            aid = audit("uncertain", old, error=f"provider answered {result.kind}: "
                        f"{result.message}", category=category, alert="uncertain", op=op,
                        from_states=("submitting",), to_state="uncertain",
                        op_values={"response_at": utcnow(), "request_id": result.request_id,
                                   "detail": {"category": category, **answer}})
            raise UnconfirmedMutation(
                f"The provider answered {result.kind!r} for {sku} (audit #{aid}, operation "
                f"{op.operation_id}): the outcome is uncertain. It is not resent; it will be "
                "verified, or must be resolved manually.")

        # 6. Mandatory verification. "accepted" and "confirmed" are only the provider's word:
        #    the change counts as applied only if a FRESH read-back (observed after submission
        #    began, with the provider's own observation time) shows the requested price.
        observed, why = _verify_now(writer, sku, submitted_at)
        verdict = _verdict(observed, expected_before=old, target=new_price)
        _pause_point("before_finalize")
        try:
            now = utcnow()
            if verdict == "mismatch":
                aid = audit("mismatch", old, error=f"read back {_price(observed)} after the provider "
                            f"answered {result.kind}", category="verification_mismatch",
                            alert="mismatch", alert_detail=f"Read back {_price(observed)}.", op=op,
                            from_states=("submitting",), to_state="mismatch",
                            op_values={"response_at": now, "verified_at": now,
                                       "request_id": result.request_id,
                                       "detail": {"category": "verification_mismatch",
                                                  "observed_price": observed, **answer}})
                raise UnconfirmedMutation(
                    f"The provider answered {result.kind} for {sku}, but the price read back is "
                    f"{_price(observed)} (audit #{aid}, operation {op.operation_id}). The SKU "
                    "refuses changes until an admin resolves it.")
            if verdict != "verified":
                aid = audit("unconfirmed", old, request_id=result.request_id,
                            message=result.message, verification=why, alert="uncertain",
                            category="awaiting_verification", op=op,
                            from_states=("submitting",), to_state="unconfirmed",
                            op_values={"response_at": now, "request_id": result.request_id,
                                       "detail": {"category": "awaiting_verification",
                                                  "verification": why, **answer}})
                raise UnconfirmedMutation(
                    f"The provider answered {result.kind} for {sku} (audit #{aid}, operation "
                    f"{op.operation_id}), but the change is not verified yet ({why}). It is "
                    "verified by reading the price back - never resent.")

            # 7. Verified: local price, "applied" audit row and the operation, in ONE commit.
            with session_factory() as session:
                n = 1 if _apply_locally(session, op) else 0
                extra = {} if n == 1 else {
                    "local_price_updated": False,
                    "note": "the stored price changed while the integration was being updated; it "
                            "was not overwritten - the next catalog sync reconciles it"}
                row = add_audit(session, **fields("applied", old, request_id=result.request_id,
                                                  message=result.message, is_mock=result.is_mock,
                                                  health_gate=gate, operation_id=op.operation_id,
                                                  provider_result=result.kind,
                                                  verified_by="read_back", observed_price=observed,
                                                  **extra))
                session.flush()
                if not operations.transition(
                        session, op.id, ("submitting",), "verified", response_at=now,
                        verified_at=now, finalized_at=now, request_id=result.request_id,
                        outcome_audit_id=row.id,
                        detail={"observed_price": observed, **answer}):
                    session.rollback()
                    raise UnconfirmedMutation(f"Operation {op.operation_id} for {sku} was "
                                              "classified by recovery meanwhile; see its record. "
                                              "Nothing is resent.")
                _resolve_alerts(session, sku, CLEARED_BY_SUCCESS, mode)
                session.commit()
                log_audit(row)
        except (UnconfirmedMutation, PriceChangeConflict):
            raise
        except Exception as e:  # noqa: BLE001 - the outcome could not be recorded
            log.error("price change for %s: the provider answered %s but the outcome could not "
                      "be recorded (%s); operation %s stays 'submitting' and recovery records "
                      "it as uncertain", sku, result.kind, type(e).__name__, op.operation_id)
            raise UnconfirmedMutation(
                f"The provider answered {result.kind} for {sku}, but the outcome could not be "
                f"recorded (operation {op.operation_id}). It is treated as uncertain and "
                "verified, never resent.") from e
        if n != 1:
            log.warning("price change for %s verified, but the stored price had changed "
                        "meanwhile; local price left as is (audit #%d)", sku, row.id)
        return PriceChangeOutcome(sku, "applied", old, new_price, result.message, row.id,
                                  result.request_id, result.is_mock, gate)
    finally:
        keeper.stop()
        locks.release(session_factory, claim, owner)


# --- crash recovery ------------------------------------------------------------------------


def recover_interrupted_operations(session_factory: sessionmaker, settings: Settings, *,
                                   sku: str | None = None, now: datetime | None = None,
                                   notifier: Notifier | None = None) -> dict:
    """Classify operations whose owner died (its per-SKU claim is gone, expired or someone
    else's) before recording an outcome. Deterministic and idempotent: every change is a
    compare-and-set committed together with its audit row and alert, so running it again - or
    in two processes at once - changes nothing more.

      intent      -> not_sent     reliable: submission is committed before anything is sent
      submitting  -> uncertain    it may have been sent; alert + notification; NEVER resent
      confirmed   -> unconfirmed  (legacy: written only by releases before S5a) a provider's
                                  confirmation is not proof - it awaits verification by
                                  read-back like any other answer; never "applied" from it

    A database error leaves the operation as it was (retried by the next run). The emergency
    stop is never read or changed here."""
    mode, now = settings.data_source, now or utcnow()
    counts = {"not_sent": 0, "uncertain": 0, "unconfirmed": 0, "still_owned": 0,
              "errors": 0}
    with session_factory() as s:
        found = operations.in_flight(s, mode, sku)
        dead = [(op.id, op.state) for op in found if not operations.claim_alive(s, op, now)]
    counts["still_owned"] = len(found) - len(dead)
    queued: list[int] = []
    for op_id, state in dead:
        try:
            with session_factory() as s:
                op = operations.get(s, op_id)
                if op is None or op.state != state:
                    continue
                to = {"intent": "not_sent", "submitting": "uncertain",
                      "confirmed": "unconfirmed"}[state]
                if to == "not_sent":
                    row = add_audit(s, **_op_fields(op, actor="system:recovery",
                                                    outcome="not_sent", recovered=True,
                                                    note="the process stopped before submitting "
                                                         "it; it was never sent"))
                elif to == "uncertain":
                    row = add_audit(s, **_op_fields(
                        op, actor="system:recovery", outcome="uncertain", recovered=True,
                        category="interrupted_after_submission_began",
                        error="the process stopped after submission began; the outcome is "
                              "unknown"))
                else:
                    row = add_audit(s, **_op_fields(
                        op, actor="system:recovery", outcome="unconfirmed", recovered=True,
                        request_id=op.request_id, category="awaiting_verification",
                        note="the provider's confirmation was recorded before the process "
                             "stopped; it is not proof, so the change awaits verification"))
                s.flush()
                values = {"outcome_audit_id": row.id}
                if to == "uncertain":
                    values["detail"] = {"category": "interrupted_after_submission_began"}
                elif to == "unconfirmed":
                    values["detail"] = {**(op.detail or {}),
                                        "category": "awaiting_verification"}
                else:
                    values["finalized_at"] = now
                if not operations.transition(s, op.id, (state,), to, **values):
                    s.rollback()                     # someone else classified it first
                    continue
                if to in ("uncertain", "unconfirmed"):
                    nid = _raise_alert(s, settings, kind="uncertain", sku=op.sku,
                                       audit_id=row.id, old=op.expected_before, new=op.target,
                                       category=values["detail"]["category"],
                                       operation_id=op.operation_id)
                    if nid:
                        queued.append(nid)
                s.commit()
                log_audit(row)
                counts[to] += 1
                log.warning("recovered price operation %s (%s): %s -> %s", op.operation_id,
                            op.sku, state, to)
        except Exception as e:  # noqa: BLE001 - rolled back; the operation stays as it was
            counts["errors"] += 1
            log.error("recovery of price operation #%d failed (%s); it stays %s and is retried",
                      op_id, type(e).__name__, state)
    _deliver(session_factory, notifier, queued)
    return counts


# --- reconciliation of uncertain outcomes --------------------------------------------------


def _record_applied(session: Session, settings: Settings, op: PriceOperation, *, actor: str,
                    verified_by: str, observed: float | None, note: str | None = None,
                    job_run_id: int | None = None) -> AuditLog:
    """The uncertain operation turned out applied: count it like any applied change (24-hour
    limit), update the local price compare-and-set. Caller transitions and commits."""
    updated = _apply_locally(session, op)
    return add_audit(session, **_op_fields(
        op, actor=actor, outcome="applied", job_run_id=job_run_id,
        reconciled_from=op.outcome_audit_id, verified_by=verified_by, observed_price=observed,
        local_price_updated=updated, **({"note": note} if note else {})))


def _notify_resolution(session: Session, settings: Settings, alert: Alert, text: str) -> int:
    session.flush()
    return outbox.enqueue(session, dedupe_key=alert.dedupe_key, severity="info",
                          title=f"{alert.entity_id}: price change outcome resolved",
                          message=text, data_source=settings.data_source,
                          alert_id=alert.id).id


VERIFY_UNAVAILABLE_KEY = "pricing:verification_unavailable"


def _read_back(quotes, sku: str, since: datetime) -> float | None:
    """The observed price IF the read-back is usable as evidence: carries the provider's own
    observation time, observed after the submission began, and is unambiguous. None means "no
    evidence either way" - a timestamp is never invented here."""
    mine = [q for q in quotes if q.sku == sku]
    if not mine:
        return None
    if any(q.observed_at is None or q.observed_at <= since or q.our_price is None
           for q in mine):
        return None                          # stale, of unknown age, or empty
    prices = {round(q.our_price, 2) for q in mine}
    return prices.pop() if len(prices) == 1 else None    # contradicting answers: ambiguous


def reconcile_price_changes(session: Session, settings: Settings,
                            get_sp_api: Callable[[], SellingPartnerApi], *,
                            checkpoint: Callable[[], None] = lambda: None,
                            job_run_id: int | None = None,
                            now: datetime | None = None) -> tuple[dict, list[int]]:
    """Verify every uncertain / unconfirmed price change by READING the price back. Nothing is
    ever resent. Returns (counts, ids of queued notifications).

    Only a fresh, unambiguous read-back is evidence (see _read_back):
      * observed == requested price -> verified (counted as applied for the 24-hour limit)
      * observed == old price       -> still unresolved: it may still be applied later
      * any other price             -> mismatch: critical alert, the SKU stays refused
      * stale / unknown-age / contradicting / missing -> ambiguous: nothing changes
    If the read fails (or the provider has no read-back), the uncertain state is kept and a
    "verification unavailable" alert raised. Unresolved operations older than
    PRICE_UNCONFIRMED_ALERT_MINUTES escalate to critical once; escalations are committed BEFORE
    the read, so they happen even when it fails. Missing alerts (e.g. after a restore) are
    re-raised."""
    mode, now = settings.data_source, now or utcnow()
    limit = timedelta(minutes=settings.price_unconfirmed_alert_minutes)
    ops = list(session.scalars(select(PriceOperation).where(
        PriceOperation.mode == mode, PriceOperation.state.in_(operations.NEEDS_VERIFICATION))
        .order_by(PriceOperation.id)))
    counts = {"pending": len(ops), "escalated": 0, "verified": 0, "mismatch": 0,
              "unresolved": 0, "ambiguous": 0}
    queued: list[int] = []
    if not ops:
        return counts, queued
    for op in ops:
        alert = _active_alert(session, "uncertain", op.sku, mode)
        if alert is None:                    # lost (restore) or never written: raise it again
            nid = _raise_alert(session, settings, kind="uncertain", sku=op.sku,
                               audit_id=op.outcome_audit_id or 0, old=op.expected_before,
                               new=op.target, category=(op.detail or {}).get("category",
                                                                             op.state),
                               operation_id=op.operation_id)
            if nid:
                queued.append(nid)
            alert = _active_alert(session, "uncertain", op.sku, mode)
        started = op.submit_started_at or op.created_at
        if alert is not None and now - started >= limit and alert.severity != "critical":
            minutes = int((now - started).total_seconds() // 60)
            alert.severity, alert.status, alert.last_seen_at = "critical", "open", now
            alert.title = f"{op.sku}: price change still UNVERIFIED after {minutes} min"
            session.flush()
            queued.append(outbox.enqueue(
                session, dedupe_key=alert.dedupe_key, severity="critical", title=alert.title,
                message=alert.message, data_source=mode, alert_id=alert.id,
                data={"operation_id": op.outcome_audit_id, "operation_uuid": op.operation_id,
                      "sku": op.sku, "category": "unconfirmed_timeout"}).id)
            counts["escalated"] += 1
    session.commit()                         # never hold a write transaction during the read
    checkpoint()
    skus = sorted({op.sku for op in ops})
    try:
        quotes = list(get_sp_api().get_pricing(skus))   # read only
    except Exception as e:
        # No evidence at all: keep every operation uncertain and tell the operator.
        upsert_alert(session, dedupe_key=VERIFY_UNAVAILABLE_KEY, category="pricing",
                     severity="warning", title="Price changes cannot be verified right now",
                     message=(f"Reading prices back failed ({type(e).__name__}); {len(ops)} "
                              "uncertain price change(s) stay unresolved and their SKUs refuse "
                              "further changes. Nothing is resent. Check the integration, or "
                              f"resolve them manually after checking Seller Central "
                              f"(`{RESOLVE_COMMAND}`)."),
                     data_source=mode)
        session.commit()
        raise
    _resolve_alerts_by_key(session, VERIFY_UNAVAILABLE_KEY, mode)
    for op in ops:
        observed = _read_back(quotes, op.sku, op.submit_started_at or op.created_at)
        if observed is None:
            counts["ambiguous"] += 1
            continue
        alert = _active_alert(session, "uncertain", op.sku, mode)
        if observed == round(op.target, 2):
            if not operations.transition(session, op.id, operations.NEEDS_VERIFICATION,
                                         "verified", verified_at=now,
                                         detail={**(op.detail or {}), "observed_price": observed}):
                continue
            _record_applied(session, settings, op, actor="system:reconcile",
                            verified_by="read_back", observed=observed, job_run_id=job_run_id)
            if alert is not None:
                alert.status, alert.resolved_at = "resolved", now
                queued.append(_notify_resolution(
                    session, settings, alert, f"Operation #{op.outcome_audit_id} "
                    f"[operation {op.operation_id}]: {op.sku} verified at {_price(observed)} by "
                    "reading the price back; recorded as applied."))
            counts["verified"] += 1
        elif op.expected_before is not None and observed == round(op.expected_before, 2):
            counts["unresolved"] += 1        # not (yet) visible: keep waiting, never resend
        else:
            if not operations.transition(session, op.id, operations.NEEDS_VERIFICATION,
                                         "mismatch", verified_at=now,
                                         detail={**(op.detail or {}), "observed_price": observed}):
                continue
            session.add(AuditLog(actor="system:reconcile", action="price_change_reconcile",
                                 mode=mode, outcome="mismatch", entity_type="product",
                                 entity_id=op.sku, before={"price": op.expected_before},
                                 after={"price": op.target}, job_run_id=job_run_id,
                                 details={"operation_audit_id": op.outcome_audit_id,
                                          "operation_id": op.operation_id,
                                          "observed_price": observed}))
            if alert is not None:
                alert.status, alert.resolved_at = "resolved", now
            session.flush()
            nid = _raise_alert(session, settings, kind="mismatch", sku=op.sku,
                               audit_id=op.outcome_audit_id or 0, old=op.expected_before,
                               new=op.target, category="verification_mismatch",
                               detail=f"Read back {_price(observed)}.",
                               operation_id=op.operation_id)
            if nid:
                queued.append(nid)
            counts["mismatch"] += 1
    session.commit()
    return counts, queued


def _resolve_alerts_by_key(session: Session, key: str, mode: str) -> None:
    for a in session.scalars(select(Alert).where(Alert.dedupe_key == key,
                                                 Alert.status.in_(ACTIVE),
                                                 Alert.data_source == mode)):
        a.status, a.resolved_at = "resolved", utcnow()


def resolve_price_change(session_factory: sessionmaker, settings: Settings, *, sku: str,
                         applied: bool, reason: str, actor: str) -> dict:
    """Manual resolution of the SKU's unresolved (uncertain / unconfirmed / mismatched)
    operation, after checking the real price in Seller Central. applied=True records the
    requested price as live (it counts toward the 24-hour limit); applied=False records that it
    was not applied. Authorization is the caller's: admin + (live) two-factor auth on the API,
    shell access for the CLI. Audited; nothing is sent."""
    reason = (reason or "").strip()
    if len(reason) < 3:
        raise ValueError("A reason of at least 3 characters is required")
    mode = settings.data_source
    with session_factory() as s:
        op = operations.unresolved(s, sku, mode)
        if op is None:
            raise LookupError(f"{sku} has no unresolved price-change outcome")
        to = "resolved_applied" if applied else "resolved_not_applied"
        if not operations.transition(s, op.id, operations.UNRESOLVED, to, finalized_at=utcnow()):
            raise LookupError(f"Operation {op.operation_id} was resolved meanwhile")
        if applied:
            row = _record_applied(s, settings, op, actor=actor, verified_by="manual",
                                  observed=None, note=reason)
        else:
            row = add_audit(s, actor=actor, action="price_change_reconcile", mode=mode,
                            outcome="not_applied", entity_type="product", entity_id=sku,
                            before={"price": op.expected_before}, after={"price": op.target},
                            details={"operation_audit_id": op.outcome_audit_id,
                                     "operation_id": op.operation_id, "reason": reason,
                                     "verified_by": "manual"})
        alerts = _resolve_alerts(s, sku, UNRESOLVED_KINDS, mode)
        s.commit()
        log_audit(row)
        return {"sku": sku, "operation_id": op.operation_id,
                "operation_audit_id": op.outcome_audit_id,
                "resolved_as": "applied" if applied else "not_applied", "audit_id": row.id,
                "alert_ids": [a.id for a in alerts]}
