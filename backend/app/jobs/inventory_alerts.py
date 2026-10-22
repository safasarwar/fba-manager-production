"""Inventory alerts shared by the mock and live inventory syncs."""

from __future__ import annotations

from datetime import datetime

from app.config import Settings
from app.services.alerts import resolve_cleared, upsert_alert
from app.services.inventory import compute_replenishment

SEVERITY_FOR = {"out_of_stock": "critical", "critical": "critical", "low": "warning",
                "overstock": "info", "unknown": "warning"}


def raise_inventory_alerts(s, settings: Settings, now: datetime) -> tuple[int, int]:
    """Upsert one alert per SKU needing attention; resolve the rest. Returns (active, resolved)."""
    active: set[str] = set()
    for rec in compute_replenishment(s, settings, now):
        sev = SEVERITY_FOR.get(rec.status)
        if sev is None:
            continue
        key = f"inventory:{rec.sku}"
        active.add(key)
        if rec.status == "unknown":
            msg = "Amazon did not report a fulfillable quantity for this SKU."
        else:
            cover = "0" if rec.status == "out_of_stock" else f"{rec.days_of_cover}"
            inbound = "unknown" if rec.inbound is None else rec.inbound
            msg = (f"{rec.fulfillable} fulfillable, {inbound} inbound, ~{rec.daily_velocity}/day "
                   f"-> {cover} days of cover.")
            if rec.recommended_order_qty:
                msg += f" Recommended replenishment: {rec.recommended_order_qty} units."
        upsert_alert(s, dedupe_key=key, category="inventory", severity=sev,
                     title=f"{rec.sku}: {rec.status.replace('_', ' ')}", message=msg,
                     entity_type="product", entity_id=rec.sku, data_source=settings.data_source)
    resolved = resolve_cleared(s, key_prefix="inventory:", active_keys=active)
    return len(active), resolved
