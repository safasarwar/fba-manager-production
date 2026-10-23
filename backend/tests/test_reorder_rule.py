"""Reorder rule: recommend replenishment only when SELLABLE stock is at or below the reorder point.

Defaults: lead 30 + safety 14 days -> reorder point = velocity x 44; order-up-to adds 60 target
days -> velocity x 104. 30 units sold in 30 days = 1/day -> reorder point 44, order-up-to 104.
"""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.db import utcnow
from app.models import InventorySnapshot, Order, OrderItem, Product
from app.services.inventory import compute_replenishment, replenishment_decision


def d(settings, fulfillable, units=30, inbound=0):
    return replenishment_decision(fulfillable, inbound, units, settings)


def test_audit_example_healthy_sku_gets_no_recommendation(settings):
    # 125 units / 30 days -> reorder point ceil(4.1667 x 44) = 184; 250 sellable units on hand.
    r = d(settings, 250, units=125)
    assert (r.reorder_point, r.triggered, r.recommended) == (184, False, 0)
    assert r.order_up_to == 434 and "above the reorder point" in r.note


def test_stock_above_reorder_point_is_not_actionable(settings):
    r = d(settings, 45)
    assert (r.reorder_point, r.triggered, r.recommended) == (44, False, 0)


def test_stock_exactly_at_reorder_point_triggers(settings):
    r = d(settings, 44)
    assert (r.triggered, r.recommended, r.order_up_to) == (True, 60, 104)
    assert "at or below the reorder point (44)" in r.note


def test_stock_below_reorder_point_triggers(settings):
    r = d(settings, 10)
    assert (r.triggered, r.recommended) == (True, 94)


def test_zero_stock_triggers_full_order_up_to(settings):
    r = d(settings, 0)
    assert (r.triggered, r.recommended) == (True, 104)


@pytest.mark.parametrize("fulfillable", [None, -1, -50])
def test_missing_or_invalid_stock_gives_no_recommendation(settings, fulfillable):
    r = d(settings, fulfillable)
    assert (r.triggered, r.recommended, r.order_up_to) == (None, None, None)
    assert "can't be calculated" in r.note


@pytest.mark.parametrize("units", [0, -3])
def test_no_or_invalid_sales_history_gives_no_recommendation(settings, units):
    r = d(settings, 0, units=units)
    assert (r.triggered, r.recommended, r.order_up_to) == (None, None, None)
    assert "No sales" in r.note


def test_inbound_never_counts_as_sellable_for_the_trigger(settings):
    # 40 sellable + 10 inbound = 50 > 44, but only sellable stock decides the trigger.
    r = d(settings, 40, inbound=10)
    assert r.triggered is True and r.recommended == 104 - 50
    assert "after counting 10 inbound" in r.note


def test_inbound_does_not_hide_a_stockout(settings):
    r = d(settings, 0, inbound=500)
    assert r.triggered is True and r.recommended == 0      # trigger stands, order covered
    assert "inbound units already cover" in r.note


def test_above_reorder_point_is_not_triggered_regardless_of_inbound(settings):
    assert d(settings, 45, inbound=None).recommended == 0
    assert d(settings, 45, inbound=1000).recommended == 0


def test_unreported_inbound_counts_as_zero_and_says_so(settings):
    r = d(settings, 10, inbound=None)
    assert r.recommended == 94 and "inbound not reported" in r.note


def test_negative_inbound_is_ignored(settings):
    assert d(settings, 10, inbound=-20).recommended == 94


# --- through compute_replenishment ------------------------------------------------------------


def test_seeded_mock_rows_are_consistent(seeded):
    with seeded.session_factory() as s:
        recs = {r.sku: r for r in compute_replenishment(s, seeded.settings)}
    tee_m = recs["MOCK-TEE-M"]                         # the SKU flagged by the audit
    assert tee_m.status == "healthy" and tee_m.fulfillable > tee_m.reorder_point
    assert tee_m.reorder_triggered is False and tee_m.recommended_order_qty == 0
    assert tee_m.order_up_to_qty and tee_m.order_up_to_qty > tee_m.reorder_point
    for r in recs.values():
        needs_stock = r.status in ("out_of_stock", "critical", "low")
        assert bool(r.reorder_triggered) == needs_stock, r.sku
        if r.recommended_order_qty:
            assert r.reorder_triggered, r.sku
        assert r.recommendation_note, r.sku


def test_exactly_at_reorder_point_is_never_shown_as_healthy(container):
    now = utcnow()
    with container.session_factory() as s:
        s.add(Product(sku="SYN-EDGE", is_parent=False, status="active", data_source="mock"))
        s.add(Order(amazon_order_id="SYN-EDGE-1", purchase_date=now - timedelta(days=1),
                    status="Shipped", order_total=1.0, data_source="mock",
                    items=[OrderItem(sku="SYN-EDGE", quantity=30, item_price=1.0)]))
        s.add(InventorySnapshot(sku="SYN-EDGE", captured_at=now, fulfillable=44, inbound=0,
                                reserved=0, unfulfillable=0, data_source="mock"))
        s.commit()
        (rec,) = compute_replenishment(s, container.settings, now)
    assert rec.days_of_cover == 44.0 and rec.reorder_point == 44
    assert rec.reorder_triggered is True and rec.status == "low"
    assert rec.recommended_order_qty == 60


def test_api_exposes_new_fields_and_keeps_old_ones(client):
    rows = client.get("/api/inventory").json()
    assert rows and all({"reorder_point", "recommended_order_qty", "reorder_triggered",
                         "order_up_to_qty", "recommendation_note"} <= set(r) for r in rows)
    tee_m = next(r for r in rows if r["sku"] == "MOCK-TEE-M")
    assert tee_m["recommended_order_qty"] == 0 and tee_m["reorder_triggered"] is False


def test_inventory_alert_message_only_mentions_actionable_orders(seeded):
    from app.models import Alert
    with seeded.session_factory() as s:
        msgs = {a.entity_id: a.message for a in s.scalars(
            select(Alert).where(Alert.category == "inventory"))}
    assert "Recommended replenishment" in msgs["MOCK-BOTL-20"]
    assert "Recommended replenishment" not in msgs.get("MOCK-SOCK-S", "")  # overstock
