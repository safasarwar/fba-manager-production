"""Milestone 6: fail-closed price guardrails, daily cumulative limit, per-SKU concurrency claim and
atomic apply + audit. All in mock mode; live price changes stay blocked (see test_pricing.py)."""

import math
import threading
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app import locks
from app.db import utcnow
from app.integrations.base import MutationResult
from app.models import AuditLog, JobLock, Product
from app.services import pricing
from app.services.pricing import PriceChangeConflict, PriceValidationError, change_price
from tests.conftest import ReadsBack, login

SKU = "MOCK-YOGA-M"  # 39.99, floor 33.99, ceiling 47.99


def price_of(c, sku=SKU):
    with c.session_factory() as s:
        return s.scalar(select(Product.current_price).where(Product.sku == sku))


def set_product(c, **fields):
    with c.session_factory() as s:
        p = s.scalar(select(Product).where(Product.sku == SKU))
        for k, v in fields.items():
            setattr(p, k, v)
        s.commit()
        return p.id


def last_audit(c):
    with c.session_factory() as s:
        return s.scalars(select(AuditLog).order_by(AuditLog.id.desc())).first()


def apply(c, price, api=None, **kw):
    return change_price(c.session_factory, c.settings, api or c.clients.sp_api, sku=SKU,
                        new_price=price, reason="test", actor="t", dry_run=kw.pop("dry_run", False),
                        **kw)


class StubApi(ReadsBack):
    is_mock = True

    def __init__(self, on_call=None):
        self.calls, self.on_call = [], on_call

    def update_price(self, sku, price):
        self.calls.append((sku, price))
        if self.on_call:
            self.on_call()
        self.land(sku, price)
        return MutationResult(True, "REQ-1", "ok", is_mock=True)


# --- configuration must be complete and consistent --------------------------------------------


@pytest.mark.parametrize("fields, msg", [
    ({"min_price": None}, "no valid price floor and ceiling"),
    ({"max_price": None}, "no valid price floor and ceiling"),
    ({"min_price": 0.0}, "no valid price floor and ceiling"),
    ({"max_price": -5.0}, "no valid price floor and ceiling"),
    ({"min_price": math.nan}, "no valid price floor and ceiling"),
    ({"max_price": math.inf}, "no valid price floor and ceiling"),
    ({"min_price": 45.0, "max_price": 35.0}, "is above its ceiling"),
    ({"current_price": None}, "current price of MOCK-YOGA-M is unknown"),
    ({"current_price": 0.0}, "current price of MOCK-YOGA-M is unknown"),
])
@pytest.mark.parametrize("dry_run", [True, False])
def test_incomplete_or_inconsistent_configuration_fails_closed(seeded, fields, msg, dry_run):
    set_product(seeded, **fields)
    api = StubApi()
    with pytest.raises(PriceValidationError, match=msg):
        apply(seeded, 41.99, api=lambda: api, dry_run=dry_run)
    assert api.calls == [] and last_audit(seeded).outcome == "rejected"


@pytest.mark.parametrize("bad", [math.nan, math.inf, -1.0, 0.0])
def test_non_finite_or_non_positive_target_is_rejected(seeded, bad):
    with pytest.raises(PriceValidationError, match="positive number"):
        apply(seeded, bad)
    assert price_of(seeded) == 39.99


# --- daily cumulative limit (default 20%) ----------------------------------------------------


def test_daily_limit_stops_a_ladder_of_allowed_steps(seeded):
    assert apply(seeded, 43.49).outcome == "applied"   # +8.75%
    assert apply(seeded, 46.99).outcome == "applied"   # +8.05%  (16.8% in 24 h)
    with pytest.raises(PriceValidationError, match="PRICE_MAX_DAILY_CHANGE_PCT=20"):
        apply(seeded, 43.99)                           # -6.4% would make 23.2%
    assert price_of(seeded) == 46.99
    a = last_audit(seeded)
    assert a.outcome == "rejected" and "already moved 16.8%" in a.details["error"]


def test_daily_limit_counts_oscillation(seeded):
    apply(seeded, 43.49)
    apply(seeded, 39.99)                               # back to start: still 17.5% of movement
    with pytest.raises(PriceValidationError, match="DAILY"):
        apply(seeded, 41.99)


def test_dry_runs_and_rejections_do_not_use_up_the_allowance(seeded):
    for _ in range(5):
        apply(seeded, 43.49, dry_run=True)
    with pytest.raises(PriceValidationError):
        apply(seeded, 30.00)
    assert apply(seeded, 43.49).outcome == "applied"


def test_changes_older_than_24h_no_longer_count(seeded):
    with seeded.session_factory() as s:
        s.add(AuditLog(ts=utcnow() - timedelta(hours=25), actor="t", action="price_change",
                       mode="mock", outcome="applied", entity_type="product", entity_id=SKU,
                       before={"price": 30.0}, after={"price": 45.0}))
        s.commit()
    assert apply(seeded, 43.49).outcome == "applied"


def test_unreadable_change_history_fails_closed(seeded):
    with seeded.session_factory() as s:
        s.add(AuditLog(actor="t", action="price_change", mode="mock", outcome="applied",
                       entity_type="product", entity_id=SKU, before={"price": None},
                       after={"price": 41.0}))
        s.commit()
    with pytest.raises(PriceValidationError, match="Cannot verify today's price changes"):
        apply(seeded, 41.99)


def test_daily_limit_is_configurable(seeded):
    seeded.settings.price_max_daily_change_pct = 5.0
    with pytest.raises(PriceValidationError, match="PRICE_MAX_DAILY_CHANGE_PCT=5.0"):
        apply(seeded, 42.49)                           # +6.25%: fine per change, not per day


# --- concurrency -------------------------------------------------------------------------------


def test_second_concurrent_request_cannot_use_the_same_stale_price(seeded):
    """Request A is waiting on Amazon; request B for the same SKU must not validate against the
    price A is about to replace (nor use the same daily allowance)."""
    in_call, release = threading.Event(), threading.Event()
    a_api = StubApi(on_call=lambda: (in_call.set(), release.wait(10)))
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("a", apply(seeded, 43.49,
                                                                  api=lambda: a_api)))
    t.start()
    assert in_call.wait(10)
    b_api = StubApi()
    with pytest.raises(PriceChangeConflict, match="in progress"):
        apply(seeded, 36.49, api=lambda: b_api)
    release.set()
    t.join(10)
    assert out["a"].outcome == "applied" and b_api.calls == []
    assert price_of(seeded) == 43.49
    with seeded.session_factory() as s:
        outcomes = s.scalars(select(AuditLog.outcome).where(AuditLog.action == "price_change")
                             .order_by(AuditLog.id)).all()
        assert outcomes[-2:] == ["rejected", "applied"]
        assert s.scalar(select(func.count()).select_from(JobLock)) == 0  # claims released


def test_price_moved_between_check_and_claim_is_a_conflict(seeded, monkeypatch):
    real_acquire = locks.acquire

    def acquire_after_someone_else_changed_it(*a, **kw):
        set_product(seeded, current_price=41.99)
        return real_acquire(*a, **kw)

    monkeypatch.setattr(locks, "acquire", acquire_after_someone_else_changed_it)
    api = StubApi()
    with pytest.raises(PriceChangeConflict, match="changed from 39.99 to 41.99"):
        apply(seeded, 42.99, api=lambda: api)
    assert api.calls == [] and last_audit(seeded).outcome == "rejected"


def test_expired_claim_of_a_crashed_request_is_taken_over(seeded):
    pid = set_product(seeded)
    with seeded.session_factory() as s:
        s.add(JobLock(job_name=f"price_change:{pid}", owner="crashed", acquired_at=utcnow(),
                      expires_at=utcnow() - timedelta(seconds=1)))
        s.commit()
    assert apply(seeded, 41.99).outcome == "applied"


def test_conflict_maps_to_http_409(seeded):
    from fastapi.testclient import TestClient

    from app.main import create_app
    pid = set_product(seeded)
    with seeded.session_factory() as s:
        s.add(JobLock(job_name=f"price_change:{pid}", owner="other", acquired_at=utcnow(),
                      expires_at=utcnow() + timedelta(minutes=5)))
        s.commit()
    with TestClient(create_app(seeded.settings, seeded)) as tc:
        login(tc, seeded, "admin")
        r = tc.post(f"/api/pricing/{SKU}/price-change",
                    json={"new_price": 41.99, "reason": "test", "dry_run": False})
    assert r.status_code == 409 and r.json()["error"] == "price_change_conflict", r.text
    assert price_of(seeded) == 39.99


# --- atomic apply + audit ----------------------------------------------------------------------


def test_price_update_and_applied_audit_commit_together(seeded, monkeypatch):
    def broken_audit(*a, **kw):
        raise RuntimeError("audit table unavailable")

    monkeypatch.setattr(pricing, "add_audit", broken_audit)
    with pytest.raises(RuntimeError):
        apply(seeded, 41.99)
    assert price_of(seeded) == 39.99                  # no price change without its audit row
    with seeded.session_factory() as s:
        assert s.scalar(select(func.count()).select_from(JobLock)) == 0


def test_applied_change_records_one_audit_row_in_the_same_transaction(seeded):
    before = last_audit(seeded).id if last_audit(seeded) else 0
    out = apply(seeded, 41.99)
    with seeded.session_factory() as s:
        rows = s.scalars(select(AuditLog).where(AuditLog.id > before)).all()
    assert [r.outcome for r in rows] == ["applied"] and rows[0].id == out.audit_id
    assert rows[0].before == {"price": 39.99} and rows[0].after == {"price": 41.99}
