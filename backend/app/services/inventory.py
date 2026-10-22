"""FBA inventory health and replenishment recommendations (read-only - nothing is ordered)."""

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
    recommended_order_qty: int | None
    status: str  # out_of_stock / critical / low / healthy / overstock / no_sales / unknown
    captured_at: datetime
    data_source: str
    inbound_basis: str = "reported"  # "estimated_shipped_plus_receiving" for live data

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


def compute_replenishment(
    session: Session, settings: Settings, now: datetime | None = None
) -> list[ReplenishmentRow]:
    now = now or utcnow()
    sold = units_sold_by_sku(session, now - timedelta(days=VELOCITY_WINDOW_DAYS))
    products = {p.sku: p for p in session.scalars(select(Product))}
    horizon = (settings.inventory_lead_time_days + settings.inventory_safety_days
               + settings.inventory_target_cover_days)
    rows: list[ReplenishmentRow] = []
    for snap in latest_inventory(session):
        units = sold.get(snap.sku, 0)
        velocity = units / VELOCITY_WINDOW_DAYS
        known = snap.fulfillable is not None
        cover = round(snap.fulfillable / velocity, 1) if velocity > 0 and known else None
        reorder_point = math.ceil(
            velocity * (settings.inventory_lead_time_days + settings.inventory_safety_days))
        # Reorder position = fulfillable + inbound (unknown inbound counts as none). This is the
        # only place inbound is used; it is never added to fulfillable stock or days of cover.
        recommended = (max(0, math.ceil(velocity * horizon) - (snap.fulfillable + (snap.inbound or 0)))
                       if known else None)
        p = products.get(snap.sku)
        rows.append(
            ReplenishmentRow(
                sku=snap.sku, title=(p.title if p else None) or snap.sku, size=p.size if p else None,
                parent_sku=p.parent_sku if p else None, fulfillable=snap.fulfillable,
                inbound_basis=("estimated_shipped_plus_receiving" if snap.data_source == "live"
                               else "reported"),
                inbound=snap.inbound, reserved=snap.reserved, unfulfillable=snap.unfulfillable,
                units_sold_30d=units, daily_velocity=round(velocity, 2), days_of_cover=cover,
                reorder_point=reorder_point, recommended_order_qty=recommended,
                status=classify(snap.fulfillable, velocity, cover, settings),
                captured_at=snap.captured_at, data_source=snap.data_source,
            )
        )
    return rows
