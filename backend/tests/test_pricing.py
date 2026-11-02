import pytest
from sqlalchemy import select

from app.integrations.base import MutationResult
from app.models import AuditLog, Product
from app.safety import MutationBlocked
from app.services.pricing import PriceValidationError, UnconfirmedMutation, change_price
from tests.conftest import ARMED, FAKE_SP_CREDS, ReadsBack, make_settings, record_health

SKU = "MOCK-YOGA-M"  # base price 39.99, floor 33.99, ceiling 47.99


def price_of(c, sku=SKU):
    with c.session_factory() as s:
        return s.scalar(select(Product.current_price).where(Product.sku == sku))


def audits(c):
    with c.session_factory() as s:
        return s.scalars(select(AuditLog).order_by(AuditLog.id)).all()


def test_dry_run_proposes_only(seeded):
    out = change_price(seeded.session_factory, seeded.settings, seeded.clients.sp_api, sku=SKU,
                       new_price=41.99, reason="test", actor="t", dry_run=True)
    assert out.outcome == "proposed" and price_of(seeded) == 39.99
    assert audits(seeded)[-1].outcome == "proposed"


def test_mock_apply_updates_db_mock_state_and_audit(seeded):
    out = change_price(seeded.session_factory, seeded.settings, seeded.clients.sp_api, sku=SKU,
                       new_price=41.99, reason="test", actor="t", dry_run=False)
    assert out.outcome == "applied" and out.is_mock and out.request_id.startswith("MOCK-REQ-")
    assert price_of(seeded) == 41.99
    # The mock marketplace keeps the change, so the next catalog sync does not revert it.
    seeded.runner.run("sync_catalog")
    assert price_of(seeded) == 41.99
    a = audits(seeded)[-1]
    assert (a.outcome, a.before, a.after, a.mode) == ("applied", {"price": 39.99},
                                                      {"price": 41.99}, "mock")


@pytest.mark.parametrize("price, msg", [(30.00, "below the floor"), (49.99, "above the ceiling"),
                                        (45.99, "exceeds PRICE_MAX_CHANGE_PCT")])
def test_guardrails_reject_and_audit(seeded, price, msg):
    with pytest.raises(PriceValidationError, match=msg):
        change_price(seeded.session_factory, seeded.settings, seeded.clients.sp_api, sku=SKU,
                     new_price=price, reason="test", actor="t", dry_run=False)
    assert price_of(seeded) == 39.99
    assert audits(seeded)[-1].outcome == "rejected"


@pytest.mark.parametrize("dry_run", [True, False])
def test_same_price_is_no_change_not_applied(seeded, dry_run):
    calls = []

    def factory():
        calls.append(1)
        return seeded.clients.sp_api()

    out = change_price(seeded.session_factory, seeded.settings, factory, sku=SKU,
                       new_price=39.99, reason="same", actor="t", dry_run=dry_run)
    assert out.outcome == "no_change" and "nothing was sent" in out.message
    assert calls == []  # the integration is never contacted
    assert not seeded.settings.mock_state_path.exists()
    assert audits(seeded)[-1].outcome == "no_change"


def test_same_price_in_live_mode_never_reaches_guard_or_amazon(live_container):
    _live_product(live_container)
    api = RecordingApi()
    out = change_price(live_container.session_factory, live_container.settings, lambda: api,
                       sku=SKU, new_price=39.99, reason="same", actor="t", dry_run=False)
    assert out.outcome == "no_change" and api.calls == []


class RecordingApi(ReadsBack):
    """A live-style provider double: takes an idempotency key (live mode requires one).
    A confirmed change lands, so the app's read-back can verify it."""
    is_mock = False
    supports_idempotency = True

    def __init__(self, confirmed=True):
        self.calls, self.confirmed, self.keys = [], confirmed, []

    def update_price(self, sku, price, idempotency_key=None):
        self.calls.append((sku, price))
        self.keys.append(idempotency_key)
        if self.confirmed:
            self.land(sku, price)
        return MutationResult(self.confirmed, "req-1", "pending", is_mock=False)


def _live_product(c):
    with c.session_factory() as s:
        s.add(Product(sku=SKU, asin="B0TEST", title="t", brand="b", is_parent=False,
                      current_price=39.99, min_price=30, max_price=50, data_source="live"))
        s.commit()


def test_live_mode_blocks_by_default_and_never_calls_amazon(live_container):
    _live_product(live_container)
    api = RecordingApi()
    with pytest.raises(MutationBlocked):
        change_price(live_container.session_factory, live_container.settings, lambda: api,
                     sku=SKU, new_price=40.99, reason="t", actor="t", dry_run=False)
    assert api.calls == []
    assert audits(live_container)[-1].outcome == "blocked"


def test_unconfirmed_live_write_is_not_reported_as_success(tmp_path):
    from app.container import build_container
    c = build_container(make_settings(tmp_path, app_mode="live", **FAKE_SP_CREDS, **ARMED))
    _live_product(c)
    record_health(c)  # a test-only healthy "live" snapshot: the gate must not be what stops it
    api = RecordingApi(confirmed=False)
    with pytest.raises(UnconfirmedMutation):
        change_price(c.session_factory, c.settings, lambda: api, sku=SKU, new_price=40.99,
                     reason="t", actor="t", dry_run=False,
                     actor_role="admin", actor_mfa_verified=True)  # the only actor allowed live
    assert api.calls == [(SKU, 40.99)]
    assert price_of(c) == 39.99  # unchanged locally
    assert audits(c)[-1].outcome == "unconfirmed"
    c.engine.dispose()
