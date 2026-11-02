"""MOCK Selling Partner API client - deterministic fictional data, never contacts Amazon.

Data for any given day is derived from (MOCK_SEED, day), so repeated syncs return the same
records and are idempotent. Price changes are persisted to a small JSON "mock marketplace"
state file so they survive restarts and are reflected in later mock reads.
"""

from __future__ import annotations

import json
import random
import threading
import uuid
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from app.integrations.base import (
    AccountHealthDTO,
    CatalogItem,
    InventoryDTO,
    OrderDTO,
    OrderItemDTO,
    PriceQuoteDTO,
    ProviderPricePreview,
    WriteResult,
)

MARKETPLACE_ID = "ATVPDKIKX0DER"   # the mock stands in for amazon.com (the settings default)
from app.integrations.mock_catalog import (
    CHILDREN,
    MOCK_BRAND,
    PARENTS,
    REFERRAL_FEE_PCT,
    US_STATES,
)

_state_lock = threading.Lock()


def _mock_asin(sku: str) -> str:
    return "MOCK" + uuid.uuid5(uuid.NAMESPACE_URL, sku).hex[:6].upper()


class MockMarketplaceState:
    """Tiny JSON-file store for mock-side effects (e.g. price changes)."""

    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> dict:
        if not self.path.exists():
            return {"price_overrides": {}}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def price_overrides(self) -> dict[str, float]:
        with _state_lock:
            return dict(self._read().get("price_overrides", {}))

    def set_price(self, sku: str, price: float) -> None:
        with _state_lock:
            data = self._read()
            data.setdefault("price_overrides", {})[sku] = price
            self._write(data)

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def set_price_once(self, sku: str, price: float, key: str | None) -> bool:
        """Apply unless `key` was used before (the mock's idempotency record, kept for as long
        as this state file exists). Returns False - and changes nothing - for a reused key."""
        with _state_lock:
            data = self._read()
            seen = data.setdefault("idempotency_keys", [])
            if key is not None and key in seen:
                return False
            if key is not None:
                seen.append(key)
            data.setdefault("price_overrides", {})[sku] = price
            self._write(data)
            return True


class MockSellingPartnerApi:
    is_mock = True
    supports_idempotency = True   # keys are remembered in the mock state file
    supports_preview = True

    def __init__(self, seed: int, state_path: Path, now: datetime | None = None):
        self.seed = seed
        self.state = MockMarketplaceState(state_path)
        self._fixed_now = now

    def _now(self) -> datetime:
        return self._fixed_now or datetime.now(UTC)

    def _price(self, sku: str, base: float) -> float:
        return self.state.price_overrides().get(sku, base)

    # --- reads -----------------------------------------------------------------------------

    def list_catalog(self) -> list[CatalogItem]:
        items = [
            CatalogItem(
                sku=p.sku, asin=_mock_asin(p.sku), title=p.title, brand=MOCK_BRAND,
                parent_sku=None, is_parent=True, variation_theme=p.variation_theme, size=None,
                status="active", listing_issues=0, price=None,
            )
            for p in PARENTS
            if p.variation_theme
        ]
        titles = {p.sku: p.title for p in PARENTS}
        for c in CHILDREN:
            parent_title = titles[c.parent_sku] if c.parent_sku else titles["MOCK-BAGS"]
            items.append(
                CatalogItem(
                    sku=c.sku, asin=_mock_asin(c.sku),
                    title=f"{parent_title} - {c.size}" if c.size else parent_title,
                    brand=MOCK_BRAND, parent_sku=c.parent_sku, is_parent=False,
                    variation_theme="Size" if c.parent_sku else None, size=c.size,
                    status=c.status, listing_issues=c.listing_issues,
                    price=self._price(c.sku, c.price), min_price=c.min_price,
                    max_price=c.max_price, unit_cost=c.unit_cost, fba_fee=c.fba_fee,
                    referral_fee_pct=REFERRAL_FEE_PCT,
                )
            )
        return items

    def list_orders(self, since: datetime, until: datetime) -> list[OrderDTO]:
        now = self._now()
        until = min(until, now)
        orders: list[OrderDTO] = []
        day = since.date()
        while day <= until.date():
            for o in self._orders_for_day(day, now):
                if since <= o.purchase_date <= until:
                    orders.append(o)
            day += timedelta(days=1)
        return orders

    def _orders_for_day(self, day, now: datetime) -> list[OrderDTO]:
        rng = random.Random(f"orders-{self.seed}-{day.isoformat()}")
        weekend = 1.15 if day.weekday() >= 5 else 1.0
        start = datetime.combine(day, time(0, 0), tzinfo=UTC)
        out: list[OrderDTO] = []
        n = 0
        for c in CHILDREN:
            units = max(0, round(rng.gauss(c.daily_velocity * weekend, c.daily_velocity * 0.35)))
            while units > 0:
                qty = 2 if units >= 2 and rng.random() < 0.1 else 1
                units -= qty
                n += 1
                ts = start + timedelta(seconds=rng.randint(0, 86399))
                age = now - ts
                roll = rng.random()
                if roll < 0.02:
                    status = "Canceled"
                elif age < timedelta(hours=6):
                    status = "Pending"
                elif age < timedelta(hours=30):
                    status = "Unshipped"
                else:
                    status = "Shipped"
                total = round(c.price * qty, 2)
                out.append(
                    OrderDTO(
                        amazon_order_id=f"MOCK-{day:%Y%m%d}-{n:04d}",
                        purchase_date=ts, status=status, order_total=total,
                        ship_state=rng.choice(US_STATES),
                        items=[OrderItemDTO(sku=c.sku, quantity=qty, item_price=total)],
                    )
                )
        return out

    def get_inventory(self) -> list[InventoryDTO]:
        today = self._now().date()
        out = []
        for c in CHILDREN:
            rng = random.Random(f"inv-{self.seed}-{c.sku}-{today.isoformat()}")
            out.append(
                InventoryDTO(
                    sku=c.sku, fulfillable=c.fulfillable, inbound=c.inbound,
                    reserved=round(c.daily_velocity * 2), unfulfillable=rng.randint(0, 3),
                )
            )
        return out

    def get_pricing(self, skus: list[str]) -> list[PriceQuoteDTO]:
        today = self._now().date()
        by_sku = {c.sku: c for c in CHILDREN}
        out = []
        for sku in skus:
            c = by_sku.get(sku)
            if c is None:
                continue
            rng = random.Random(f"price-{self.seed}-{sku}-{today.isoformat()}")
            observed_at = datetime.now(UTC)  # read from the mock marketplace state right now
            ours = self._price(sku, c.price)
            # A competitor undercuts the base price on roughly a quarter of SKUs on a given day.
            competitor = round(c.price * (1 - rng.uniform(0.02, 0.07)) if rng.random() < 0.25
                               else c.price * (1 + rng.uniform(0.0, 0.06)), 2)
            has_buy_box = ours <= competitor
            out.append(
                PriceQuoteDTO(
                    sku=sku, our_price=ours, buy_box_price=ours if has_buy_box else competitor,
                    lowest_competitor_price=competitor, has_buy_box=has_buy_box,
                    offer_count=rng.randint(1, 8), observed_at=observed_at,
                )
            )
        return out

    def get_account_health(self) -> AccountHealthDTO:
        rng = random.Random(f"health-{self.seed}-{self._now().date().isoformat()}")
        return AccountHealthDTO(
            account_health_rating=rng.randint(640, 720),
            order_defect_rate=round(rng.uniform(0.002, 0.005), 4),
            negative_feedback_rate=round(rng.uniform(0.001, 0.003), 4),
            a_to_z_claim_rate=round(rng.uniform(0.0, 0.0015), 4),
            chargeback_rate=round(rng.uniform(0.0, 0.0008), 4),
            policy_violations=1,
            ip_complaints=0,
            listing_suppressions=sum(1 for c in CHILDREN if c.status == "suppressed"),
        )

    # --- writes (mock marketplace only) ------------------------------------------------------

    def preview_price(self, sku: str, new_price: float) -> ProviderPricePreview:
        """Read-only: reports what update_price would change. Nothing is written."""
        c = next((c for c in CHILDREN if c.sku == sku), None)
        if c is None:
            return ProviderPricePreview(sku=sku, marketplace_id=MARKETPLACE_ID, current_price=None,
                                        proposed_price=round(new_price, 2),
                                        warnings=(f"Unknown mock SKU {sku}",), blocking=True)
        return ProviderPricePreview(sku=sku, marketplace_id=MARKETPLACE_ID,
                                    current_price=self._price(sku, c.price),
                                    proposed_price=round(new_price, 2))

    def update_price(self, sku: str, new_price: float, *,
                     idempotency_key: str | None = None) -> WriteResult:
        if sku not in {c.sku for c in CHILDREN}:
            # Validation before anything is written: the mock's contract rules a change out.
            return WriteResult(kind="rejected", message=f"Unknown mock SKU {sku}", is_mock=True,
                               mutation_ruled_out=True)
        if not self.state.set_price_once(sku, round(new_price, 2), idempotency_key):
            return WriteResult(kind="duplicate_blocked", is_mock=True,
                               message="This idempotency key was already used; nothing new "
                                       "was applied to the MOCK marketplace.")
        return WriteResult(kind="confirmed", request_id=f"MOCK-REQ-{uuid.uuid4().hex[:12]}",
                           message="Applied to the MOCK marketplace only. Amazon was not "
                                   "contacted.", is_mock=True)
