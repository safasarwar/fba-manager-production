"""FBA inventory health and replenishment recommendations (read-only - nothing is ordered).

Reorder rule (see replenishment_decision):
  * reorder point  = sales/day x (lead time + safety days)
  * order-up-to    = sales/day x (lead time + safety days + target cover days)
  * A replenishment is recommended ONLY when sellable (fulfillable) stock is at or below the
    reorder point. Inbound units never count as sellable; they only reduce how much to order.
  * Missing/invalid stock or no sales history -> no recommendation, with an explanation.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import utcnow
from app.models import InventorySnapshot, Order, OrderItem, Product

VELOCITY_WINDOW_DAYS = 30


@dataclass
class ReplenishmentRow:
    sku: str
    title: str
    size: str | None
    parent_sku: str | None
    fulfillable: int | None        # None = not reported (never treated as 0)
    inbound: int | None            # live: ESTIMATED inbound (shipped + receiving), see basis
    reserved: int | None
    unfulfillable: int | None
    units_sold_30d: int
    daily_velocity: float
    days_of_cover: float | None    # fulfillable stock only; inbound never counts as stock
    reorder_point: int
    # Actionable quantity to order NOW: >0 only when the reorder point is reached; 0 when not
    # needed (or inbound already covers it); None when no reliable recommendation is possible.
    recommended_order_qty: int | None
    status: str  # out_of_stock / critical / low / healthy / overstock / no_sales / unknown
    captured_at: datetime
    data_source: str
    inbound_basis: str = "reported"  # "estimated_shipped_plus_receiving" for live data
    reorder_triggered: bool | None = None   # sellable stock <= reorder point; None = can't tell
    order_up_to_qty: int | None = None      # target stock level, NOT an order quantity
    recommendation_note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def units_sold_by_sku(session: Session, since: datetime) -> dict[str, int]:
    rows = session.execute(
        select(OrderItem.sku, func.sum(OrderItem.quantity))
        .join(Order, Order.id == OrderItem.order_id)
        .where(Order.purchase_date >= since, Order.status != "Canceled")
        .group_by(OrderItem.sku)
    ).all()
    return {sku: int(qty) for sku, qty in rows}


def latest_inventory(session: Session) -> list[InventorySnapshot]:
    latest = (
        select(InventorySnapshot.sku, func.max(InventorySnapshot.captured_at).label("ts"))
        .group_by(InventorySnapshot.sku)
        .subquery()
    )
    return list(
        session.scalars(
            select(InventorySnapshot).join(
                latest,
                (InventorySnapshot.sku == latest.c.sku)
                & (InventorySnapshot.captured_at == latest.c.ts),
            ).order_by(InventorySnapshot.sku)
        )
    )


def classify(fulfillable: int | None, velocity: float, cover: float | None, s: Settings) -> str:
    if fulfillable is None:
        return "unknown"
    if velocity <= 0:
        return "no_sales"
    if fulfillable <= 0:
        return "out_of_stock"
    assert cover is not None
    if cover < s.inventory_lead_time_days:
        return "critical"
    if cover < s.inventory_lead_time_days + s.inventory_safety_days:
        return "low"
    if cover > s.inventory_overstock_days:
        return "overstock"
    return "healthy"


@dataclass(frozen=True)
class ReplenishmentDecision:
    reorder_point: int
    order_up_to: int | None
    triggered: bool | None
    recommended: int | None
    note: str


def replenishment_decision(fulfillable: int | None, inbound: int | None, units_sold_30d: int,
                           settings: Settings) -> ReplenishmentDecision:
    """Apply the reorder rule to one SKU. Only fulfillable units count as sellable stock."""
    velocity = units_sold_30d / VELOCITY_WINDOW_DAYS if units_sold_30d > 0 else 0.0
    cover_days = settings.inventory_lead_time_days + settings.inventory_safety_days
    reorder_point = math.ceil(velocity * cover_days)
    if fulfillable is None or fulfillable < 0:
        return ReplenishmentDecision(
            reorder_point, None, None, None,
            "Sellable (fulfillable) stock is missing or invalid, so a reliable recommendation "
            "can't be calculated.")
    if velocity <= 0:
        return ReplenishmentDecision(
            reorder_point, None, None, None,
            f"No sales in the last {VELOCITY_WINDOW_DAYS} days, so there is no sales rate to base "
            "a recommendation on.")
    order_up_to = math.ceil(
        velocity * (cover_days + settings.inventory_target_cover_days))
    if fulfillable > reorder_point:
        return ReplenishmentDecision(
            reorder_point, order_up_to, False, 0,
            f"Sellable stock ({fulfillable}) is above the reorder point ({reorder_point}); no "
            "reorder needed yet.")
    pipeline = inbound if inbound is not None and inbound > 0 else 0
    qty = max(0, order_up_to - (fulfillable + pipeline))
    inbound_text = (f" after counting {pipeline} inbound unit(s) (not sellable yet)" if pipeline
                    else (" (inbound not reported, counted as 0)" if inbound is None else ""))
    if qty == 0:
        note = (f"Sellable stock ({fulfillable}) is at or below the reorder point "
                f"({reorder_point}), but inbound units already cover the order-up-to level "
                f"({order_up_to}).")
    else:
        note = (f"Sellable stock ({fulfillable}) is at or below the reorder point "
                f"({reorder_point}). Order {qty} to reach the order-up-to level of "
                f"{order_up_to}{inbound_text}.")
    return ReplenishmentDecision(reorder_point, order_up_to, True, qty, note)


def compute_replenishment(
    session: Session, settings: Settings, now: datetime | None = None
) -> list[ReplenishmentRow]:
    now = now or utcnow()
    sold = units_sold_by_sku(session, now - timedelta(days=VELOCITY_WINDOW_DAYS))
    products = {p.sku: p for p in session.scalars(select(Product))}
    rows: list[ReplenishmentRow] = []
    for snap in latest_inventory(session):
        units = sold.get(snap.sku, 0)
        velocity = units / VELOCITY_WINDOW_DAYS
        known = snap.fulfillable is not None
        cover = round(snap.fulfillable / velocity, 1) if velocity > 0 and known else None
        decision = replenishment_decision(snap.fulfillable, snap.inbound, units, settings)
        status = classify(snap.fulfillable, velocity, cover, settings)
        if decision.triggered and status == "healthy":
            status = "low"  # exactly at the reorder point: never shown as healthy
        p = products.get(snap.sku)
        rows.append(
            ReplenishmentRow(
                sku=snap.sku, title=(p.title if p else None) or snap.sku, size=p.size if p else None,
                parent_sku=p.parent_sku if p else None, fulfillable=snap.fulfillable,
                inbound_basis=("estimated_shipped_plus_receiving" if snap.data_source == "live"
                               else "reported"),
                inbound=snap.inbound, reserved=snap.reserved, unfulfillable=snap.unfulfillable,
                units_sold_30d=units, daily_velocity=round(velocity, 2), days_of_cover=cover,
                reorder_point=decision.reorder_point,
                recommended_order_qty=decision.recommended, status=status,
                captured_at=snap.captured_at, data_source=snap.data_source,
                reorder_triggered=decision.triggered, order_up_to_qty=decision.order_up_to,
                recommendation_note=decision.note,
            )
        )
    return rows
