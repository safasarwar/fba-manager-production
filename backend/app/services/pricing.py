"""Pricing views and the guarded price-change workflow.

Every price change request produces exactly one audit row, whatever the outcome:
  no_change   - requested price equals the current price, nothing sent
  rejected    - failed guardrails (min/max price, max % change)
  proposed    - dry run, nothing sent
  blocked     - refused by the mutation guard, nothing sent
  failed      - the integration raised; state unknown -> no DB change
  unconfirmed - the API answered but did not confirm; no DB change
  applied     - confirmed by the integration; DB updated
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.audit import record_audit
from app.config import Settings
from app.integrations.base import IntegrationError, SellingPartnerApi
from app.models import PriceSnapshot, Product
from app.safety import MutationBlocked, check_live_actor, check_mutation_allowed


class PriceValidationError(ValueError):
    pass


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


def validate_price_change(p: Product, new_price: float, settings: Settings) -> None:
    if new_price <= 0:
        raise PriceValidationError("Price must be positive")
    if p.min_price is not None and new_price < p.min_price:
        raise PriceValidationError(f"{new_price:.2f} is below the floor {p.min_price:.2f}")
    if p.max_price is not None and new_price > p.max_price:
        raise PriceValidationError(f"{new_price:.2f} is above the ceiling {p.max_price:.2f}")
    if p.current_price:
        pct = abs(new_price - p.current_price) / p.current_price * 100
        if pct > settings.price_max_change_pct:
            raise PriceValidationError(
                f"Change of {pct:.1f}% exceeds PRICE_MAX_CHANGE_PCT={settings.price_max_change_pct}")
    margin = unit_margin(p, new_price)
    if margin is not None and margin <= 0:
        raise PriceValidationError(f"Price {new_price:.2f} leaves a non-positive margin ({margin})")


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
    new_price = round(new_price, 2)
    mode = settings.data_source

    def audit(outcome: str, old: float | None, **details) -> int:
        return record_audit(
            session_factory, actor=actor, action="price_change", mode=mode, outcome=outcome,
            entity_type="product", entity_id=sku, before={"price": old},
            after={"price": new_price}, details={"reason": reason, "dry_run": dry_run, **details},
            job_run_id=job_run_id,
        )

    with session_factory() as session:
        product = session.scalar(select(Product).where(Product.sku == sku))
        if product is None or product.is_parent:
            raise LookupError(f"Sellable SKU {sku} not found")
        old = product.current_price

        if old is not None and round(old, 2) == new_price:
            aid = audit("no_change", old)
            return PriceChangeOutcome(sku, "no_change", old, new_price,
                                      "Price is already set to this value - nothing was sent.",
                                      aid, is_mock=settings.is_mock)

        try:
            validate_price_change(product, new_price, settings)
        except PriceValidationError as e:
            audit("rejected", old, error=str(e))
            raise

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

        try:
            result = get_sp_api().update_price(sku, new_price)
        except IntegrationError as e:
            audit("failed", old, error=f"{type(e).__name__}: {e}")
            raise

        if not result.confirmed:
            aid = audit("unconfirmed", old, request_id=result.request_id, message=result.message)
            raise UnconfirmedMutation(
                f"Price change for {sku} was not confirmed (audit #{aid}): {result.message}")

        product.current_price = new_price
        session.commit()
        aid = audit("applied", old, request_id=result.request_id, message=result.message,
                    is_mock=result.is_mock)
        return PriceChangeOutcome(sku, "applied", old, new_price, result.message, aid,
                                  result.request_id, result.is_mock)
