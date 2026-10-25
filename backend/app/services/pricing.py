"""Pricing views and the guarded price-change workflow.

Every price change request produces exactly one audit row, whatever the outcome:
  no_change   - requested price equals the current price, nothing sent
  rejected    - failed guardrails (price configuration, min/max price, max % change, daily
                limit) or another change for the same SKU is in progress
  proposed    - dry run, nothing sent
  blocked     - refused by the mutation guard, nothing sent
  failed      - the integration raised; state unknown -> no DB change
  unconfirmed - the API answered but did not confirm; no DB change
  applied     - confirmed by the integration; DB updated in the SAME transaction as this row

Guardrails fail closed: a SKU without a valid floor, ceiling or known current price cannot be
changed. A non-dry-run change holds a per-SKU claim (an expiring lock in job_locks) from final
validation until it is recorded, so two concurrent requests can never both validate against the
same price or both use up the same daily allowance.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app import locks
from app.audit import add_audit, log_audit, record_audit
from app.config import Settings
from app.db import utcnow
from app.integrations.base import IntegrationError, SellingPartnerApi
from app.models import AuditLog, PriceSnapshot, Product
from app.safety import MutationBlocked, check_live_actor, check_mutation_allowed

DAILY_WINDOW = timedelta(hours=24)
CLAIM_TTL_SECONDS = 300  # longer than any single price-update call; expires if the process dies


class PriceValidationError(ValueError):
    pass


class PriceChangeConflict(PriceValidationError):
    """Another change for this SKU is in progress, or the price moved since it was checked."""


class UnconfirmedMutation(RuntimeError):
    pass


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


def _load_sellable(session: Session, sku: str) -> Product:
    product = session.scalar(select(Product).where(Product.sku == sku))
    if product is None or product.is_parent:
        raise LookupError(f"Sellable SKU {sku} not found")
    return product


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
) -> PriceChangeOutcome:
    new_price = round(new_price, 2) if math.isfinite(new_price) else new_price
    mode = settings.data_source

    def fields(outcome: str, old: float | None, **details) -> dict:
        return dict(actor=actor, action="price_change", mode=mode, outcome=outcome,
                    entity_type="product", entity_id=sku, before={"price": old},
                    after={"price": new_price}, details={"reason": reason, "dry_run": dry_run,
                                                         **details},
                    job_run_id=job_run_id)

    def audit(outcome: str, old: float | None, **details) -> int:
        return record_audit(session_factory, **fields(outcome, old, **details))

    def check(session: Session, product: Product) -> None:
        try:
            validate_price_change(product, new_price, settings)
            validate_daily_limit(session, product, new_price, settings)
        except PriceValidationError as e:
            audit("rejected", product.current_price, error=str(e))
            raise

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
            aid = audit("proposed", old)
            return PriceChangeOutcome(sku, "proposed", old, new_price,
                                      "Dry run - nothing was sent.", aid, is_mock=settings.is_mock)

        try:
            check_live_actor(settings, "pricing", role=actor_role, mfa_verified=actor_mfa_verified)
            check_mutation_allowed(settings, "pricing")
        except MutationBlocked as e:
            audit("blocked", old, error=e.reason)
            raise
        product_id = product.id

    claim, owner = f"price_change:{product_id}", uuid.uuid4().hex
    if not locks.acquire(session_factory, claim, owner, utcnow(), CLAIM_TTL_SECONDS):
        msg = f"Another price change for {sku} is in progress; try again shortly"
        audit("rejected", old, error=msg)
        raise PriceChangeConflict(msg)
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

        try:
            result = get_sp_api().update_price(sku, new_price)
        except IntegrationError as e:
            audit("failed", old, error=f"{type(e).__name__}: {e}")
            raise

        if not result.confirmed:
            aid = audit("unconfirmed", old, request_id=result.request_id, message=result.message)
            raise UnconfirmedMutation(
                f"Price change for {sku} was not confirmed (audit #{aid}): {result.message}")

        with session_factory() as session:  # the confirmed price and its audit row: one commit
            product = _load_sellable(session, sku)
            product.current_price = new_price
            row = add_audit(session, **fields("applied", old, request_id=result.request_id,
                                              message=result.message, is_mock=result.is_mock))
            session.commit()
            log_audit(row)
        return PriceChangeOutcome(sku, "applied", old, new_price, result.message, row.id,
                                  result.request_id, result.is_mock)
    finally:
        locks.release(session_factory, claim, owner)
