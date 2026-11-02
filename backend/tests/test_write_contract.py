"""Milestone S5a: the provider-independent write contract - idempotency keys, typed provider
results, mandatory verification by read-back, and the preview contract. Local fakes and the
mock provider only; no real provider schema is assumed."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.db import utcnow
from app.emergency_stop import EmergencyStopActive, set_stop
from app.integrations.base import (
    MutationOutcomeUnknown,
    MutationResult,
    PermanentIntegrationError,
    PriceQuoteDTO,
    ProviderPricePreview,
    TransientIntegrationError,
    WriteResult,
    normalize_write_result,
)
from app.models import Alert, AuditLog, PriceOperation, Product
from app.services import pricing
from app.services.pricing import (
    PreviewRefused,
    PriceChangeConflict,
    UnconfirmedMutation,
    WriteContractUnsupported,
    change_price,
    reconcile_price_changes,
)
from tests.conftest import ARMED, FAKE_SP_CREDS, ReadsBack, make_settings, record_health

SKU, NEW = "MOCK-YOGA-M", 41.49          # 39.99 in the seeded mock data


@pytest.fixture
def c(seeded):
    record_health(seeded)
    return seeded


class Provider(ReadsBack):
    """A configurable provider double. `kind` is its answer; `land` decides whether the change
    really took effect in its world (what a read-back will show)."""
    is_mock = True
    supports_idempotency = True

    def __init__(self, kind="confirmed", land=True, shows=None, ruled_out=False, fail=None):
        self.kind, self.do_land, self.shows, self.ruled_out = kind, land, shows, ruled_out
        self.fail, self.calls = fail, []

    def update_price(self, sku, price, idempotency_key=None):
        self.calls.append((sku, price, idempotency_key))
        if self.fail is not None:
            raise self.fail
        if self.do_land:
            self.land(sku, self.shows if self.shows is not None else price)
        return WriteResult(kind=self.kind, request_id="prov-1", message=self.kind,
                           is_mock=True, mutation_ruled_out=self.ruled_out)


def apply(c, api, **kw):
    kw.setdefault("new_price", NEW)
    return change_price(c.session_factory, c.settings, lambda: api, sku=kw.pop("sku", SKU),
                        reason="test", actor="t", dry_run=False, **kw)


def ops(c, sku=SKU):
    with c.session_factory() as s:
        return s.scalars(select(PriceOperation).where(PriceOperation.sku == sku)
                         .order_by(PriceOperation.id)).all()


def last_audit(c):
    with c.session_factory() as s:
        return s.scalar(select(AuditLog).where(AuditLog.action == "price_change")
                        .order_by(AuditLog.id.desc()).limit(1))


def local_price(c, sku=SKU):
    with c.session_factory() as s:
        return s.scalar(select(Product.current_price).where(Product.sku == sku))


def active_keys(c):
    with c.session_factory() as s:
        return sorted(a.dedupe_key for a in s.scalars(select(Alert).where(
            Alert.status.in_(("open", "acknowledged")), Alert.dedupe_key.startswith("pricing:")))
            if not a.dedupe_key.startswith("pricing:buybox"))


# --- 1. idempotency keys ------------------------------------------------------------------


def test_the_operation_id_is_the_idempotency_key(c):
    api = Provider()
    assert apply(c, api).outcome == "applied"
    (op,) = ops(c)
    assert api.calls == [(SKU, NEW, op.operation_id)]


def test_every_operation_gets_its_own_key(c):
    api = Provider()
    apply(c, api)
    apply(c, api, new_price=40.99)
    keys = [k for _, _, k in api.calls]
    assert len(keys) == 2 and len(set(keys)) == 2
    assert keys == [o.operation_id for o in ops(c)]


def test_an_uncertain_operation_is_never_sent_again_under_any_key(c):
    api = Provider(fail=TransientIntegrationError("timeout"))
    with pytest.raises(UnconfirmedMutation):
        apply(c, api)
    for _ in range(2):
        with pytest.raises(PriceChangeConflict):
            apply(c, api, new_price=40.99)
    c.runner.run("reconcile_price_changes", trigger="api")
    assert len(api.calls) == 1


def test_the_mock_provider_honours_its_idempotency_keys(c):
    mock = c.clients.sp_api()
    assert mock.supports_idempotency is True
    first = mock.update_price(SKU, 41.99, idempotency_key="k-1")
    again = mock.update_price(SKU, 45.00, idempotency_key="k-1")
    assert (first.kind, again.kind) == ("confirmed", "duplicate_blocked")
    assert next(i.price for i in mock.list_catalog() if i.sku == SKU) == 41.99   # not 45


class NoKeys(Provider):
    supports_idempotency = False

    def update_price(self, sku, price):                   # takes no key at all
        return super().update_price(sku, price)


def test_a_provider_without_idempotency_is_refused_where_it_is_required(tmp_path, seeded):
    from app.container import build_container
    s = make_settings(tmp_path / "strict", require_provider_idempotency=True)
    c = build_container(s)
    try:
        c.seed_mock_data()
        record_health(c)
        api = NoKeys()
        with pytest.raises(WriteContractUnsupported):
            apply(c, api)
        assert api.calls == [] and [o.state for o in ops(c)] == ["blocked"]
        assert "idempotency" in last_audit(c).details["error"]
    finally:
        c.engine.dispose()


def test_live_mode_always_requires_idempotency(tmp_path):
    from app.container import build_container
    s = make_settings(tmp_path, app_mode="live", **FAKE_SP_CREDS, **ARMED)
    assert s.provider_idempotency_required
    c = build_container(s)
    try:
        with c.session_factory() as db:
            db.add(Product(sku=SKU, asin="B0TEST", title="t", brand="b", is_parent=False,
                           current_price=39.99, min_price=30, max_price=50, data_source="live"))
            db.commit()
        record_health(c)
        api = NoKeys()
        with pytest.raises(WriteContractUnsupported):
            change_price(c.session_factory, c.settings, lambda: api, sku=SKU, new_price=40.99,
                         reason="t", actor="t", dry_run=False, actor_role="admin",
                         actor_mfa_verified=True)
        assert api.calls == []
    finally:
        c.engine.dispose()


def test_a_provider_without_idempotency_still_works_in_plain_mock_mode(c):
    assert not c.settings.provider_idempotency_required
    api = NoKeys()
    assert apply(c, api).outcome == "applied" and len(api.calls) == 1


# --- 2. typed results, conservative mapping -----------------------------------------------


def test_normalizing_results():
    assert normalize_write_result(MutationResult(True, "r", "m", True)).kind == "confirmed"
    assert normalize_write_result(MutationResult(False, "r", "m", True)).kind == "accepted"
    with pytest.raises(ValueError):
        WriteResult(kind="applied")                          # not a provider answer
    with pytest.raises(TypeError):
        normalize_write_result({"ok": True})


@pytest.mark.parametrize("kind", ["accepted", "confirmed"])
def test_success_answers_are_applied_only_after_a_matching_read_back(c, kind):
    assert apply(c, Provider(kind=kind)).outcome == "applied"
    (op,) = ops(c)
    assert op.state == "verified" and op.detail["provider_result"] == kind
    a = last_audit(c)
    assert a.outcome == "applied" and a.details["verified_by"] == "read_back"
    assert a.details["observed_price"] == NEW and local_price(c) == NEW


@pytest.mark.parametrize("kind", ["accepted", "confirmed"])
def test_success_answers_without_a_visible_change_await_verification(c, kind):
    api = Provider(kind=kind, land=False)            # the provider says so; nothing visible
    with pytest.raises(UnconfirmedMutation, match="not verified yet"):
        apply(c, api)
    (op,) = ops(c)
    assert op.state == "unconfirmed" and local_price(c) == 39.99
    assert last_audit(c).outcome == "unconfirmed"
    assert active_keys(c) == [f"pricing:uncertain:{SKU}"]
    with pytest.raises(PriceChangeConflict):           # the SKU stays refused
        apply(c, Provider(), new_price=40.99)


@pytest.mark.parametrize("kind, category", [("duplicate_blocked", "provider_duplicate_blocked"),
                                             ("partial", "provider_partial")])
def test_duplicate_and_partial_answers_are_uncertain(c, kind, category):
    with pytest.raises(UnconfirmedMutation, match="uncertain"):
        apply(c, Provider(kind=kind))
    (op,) = ops(c)
    assert op.state == "uncertain" and op.detail["category"] == category
    assert last_audit(c).outcome == "uncertain" and local_price(c) == 39.99


def test_a_rejection_is_a_failure_only_when_the_provider_rules_a_change_out(c):
    with pytest.raises(PermanentIntegrationError, match="nothing changed"):
        apply(c, Provider(kind="rejected", land=False, ruled_out=True))
    assert ops(c)[-1].state == "failed"
    assert apply(c, Provider(), new_price=40.99).outcome == "applied"   # failed: not blocking


def test_a_rejection_without_that_guarantee_is_uncertain(c):
    with pytest.raises(UnconfirmedMutation):
        apply(c, Provider(kind="rejected", land=False, ruled_out=False))
    op = ops(c)[-1]
    assert op.state == "uncertain" and op.detail["category"] == "rejected_unproven"


@pytest.mark.parametrize("error", [TransientIntegrationError("read timeout"),
                                   MutationOutcomeUnknown("connection lost"),
                                   ConnectionResetError("upstream reset")])
def test_timeouts_and_upstream_failures_after_sending_are_uncertain(c, error):
    with pytest.raises(UnconfirmedMutation):
        apply(c, Provider(fail=error))
    assert ops(c)[-1].state == "uncertain"


def test_an_uninterpretable_answer_is_uncertain(c):
    class Weird(Provider):
        def update_price(self, sku, price, idempotency_key=None):
            self.calls.append((sku, price, idempotency_key))
            return {"status": "ok"}                       # not a write result

    with pytest.raises(UnconfirmedMutation):
        apply(c, Weird())
    assert ops(c)[-1].state == "uncertain"


# --- 3. mandatory verification ------------------------------------------------------------


def _with_read_back(make_quotes):
    class P(Provider):
        def get_pricing(self, skus):
            return make_quotes(self)
    return P


def q(price, observed_at):
    return PriceQuoteDTO(sku=SKU, our_price=price, buy_box_price=price,
                         lowest_competitor_price=None, has_buy_box=True, offer_count=1,
                         observed_at=observed_at)


@pytest.mark.parametrize("make_quotes, case", [
    (lambda self: [q(NEW, None)], "no provider timestamp"),
    (lambda self: [q(NEW, utcnow() - timedelta(hours=1))], "stale (before submission)"),
    (lambda self: [q(NEW, utcnow()), q(44.0, utcnow())], "contradictory"),
    (lambda self: [], "missing"),
    (lambda self: [q(39.99, utcnow())], "still the old price"),
], ids=["no_timestamp", "stale", "contradictory", "missing", "old_price"])
def test_untrustworthy_read_backs_never_verify(c, make_quotes, case):
    api = _with_read_back(make_quotes)(land=False)
    with pytest.raises(UnconfirmedMutation, match="not verified yet"):
        apply(c, api)
    assert ops(c)[-1].state == "unconfirmed" and local_price(c) == 39.99


def test_a_failing_or_missing_read_back_never_verifies(c):
    class Broken(Provider):
        def get_pricing(self, skus):
            raise TransientIntegrationError("read failed")

    with pytest.raises(UnconfirmedMutation, match="read-back failed"):
        apply(c, Broken())

    class Blind:                                       # no read-back at all
        is_mock, supports_idempotency, calls = True, True, []

        def update_price(self, sku, price, idempotency_key=None):
            return WriteResult(kind="confirmed")

    with pytest.raises(UnconfirmedMutation, match="no price read-back"):
        apply(c, Blind(), sku="MOCK-YOGA-L", new_price=41.99)
    assert [o.state for o in ops(c, "MOCK-YOGA-L")] == ["unconfirmed"]


def test_a_verified_mismatch_is_critical_and_blocks(c):
    with pytest.raises(UnconfirmedMutation, match="read back is"):
        apply(c, Provider(shows=44.00))             # the marketplace shows another price
    (op,) = ops(c)
    assert op.state == "mismatch" and op.detail["observed_price"] == 44.0
    assert last_audit(c).outcome == "mismatch"
    with c.session_factory() as s:
        alert = s.scalar(select(Alert).where(Alert.dedupe_key == f"pricing:mismatch:{SKU}"))
    assert alert.severity == "critical" and alert.status == "open"
    with pytest.raises(PriceChangeConflict):
        apply(c, Provider(), new_price=40.99)
    assert local_price(c) == 39.99


def test_an_unconfirmed_change_is_verified_later_by_reconciliation(c):
    api = Provider(land=False)
    with pytest.raises(UnconfirmedMutation):
        apply(c, api)
    api.land(SKU, NEW)                                  # Amazon applies it later
    with c.session_factory() as s:
        counts, _ = reconcile_price_changes(s, c.settings, lambda: api)
    assert counts["verified"] == 1 and ops(c)[-1].state == "verified"
    assert local_price(c) == NEW and len(api.calls) == 1


def test_the_real_mock_provider_is_verified_end_to_end(c):
    out = change_price(c.session_factory, c.settings, c.clients.sp_api, sku=SKU, new_price=NEW,
                       reason="t", actor="t", dry_run=False)
    assert out.outcome == "applied" and ops(c)[-1].state == "verified"


# --- 4. the preview contract --------------------------------------------------------------


class Previewing(Provider):
    supports_preview = True

    def __init__(self, preview=None, preview_fails=False, **kw):
        super().__init__(**kw)
        self.preview, self.preview_fails, self.previews = preview, preview_fails, []

    def preview_price(self, sku, new_price):
        self.previews.append((sku, new_price))
        if self.preview_fails:
            raise TransientIntegrationError("preview timed out")
        return self.preview or ProviderPricePreview(
            sku=sku, marketplace_id="ATVPDKIKX0DER", current_price=39.99,
            proposed_price=new_price)


def test_a_matching_preview_lets_the_change_proceed(c):
    api = Previewing()
    assert apply(c, api).outcome == "applied"
    assert api.previews == [(SKU, NEW)] and len(api.calls) == 1


@pytest.mark.parametrize("preview, fragment", [
    (ProviderPricePreview("MOCK-YOGA-L", "ATVPDKIKX0DER", 39.99, NEW), "for SKU"),
    (ProviderPricePreview(SKU, "A1F83G8C2ARO7P", 39.99, NEW), "marketplace"),
    (ProviderPricePreview(SKU, "ATVPDKIKX0DER", 38.50, NEW), "current price"),
    (ProviderPricePreview(SKU, "ATVPDKIKX0DER", 39.99, 45.00), "proposes"),
    (ProviderPricePreview(SKU, "ATVPDKIKX0DER", 39.99, NEW, ("below provider floor",), True),
     "would refuse"),
], ids=["sku", "marketplace", "current_price", "proposed", "blocking"])
def test_a_disagreeing_preview_blocks_before_anything_is_sent(c, preview, fragment):
    api = Previewing(preview=preview)
    with pytest.raises(PreviewRefused, match=fragment):
        apply(c, api)
    assert api.calls == [] and ops(c)[-1].state == "blocked"


def test_a_failing_preview_blocks(c):
    api = Previewing(preview_fails=True)
    with pytest.raises(PreviewRefused, match="preview failed"):
        apply(c, api)
    assert api.calls == []


def test_the_mock_preview_never_mutates(c):
    mock = c.clients.sp_api()
    before = mock.state.price_overrides()
    p = mock.preview_price(SKU, 45.00)
    assert (p.sku, p.current_price, p.proposed_price, p.blocking) == (SKU, 39.99, 45.0, False)
    assert mock.state.price_overrides() == before and not c.settings.mock_state_path.exists()
    assert mock.preview_price("NOPE", 1.0).blocking


def test_our_limits_still_apply_before_any_preview(c):
    api = Previewing()
    with pytest.raises(pricing.PriceValidationError):
        apply(c, api, new_price=60.00)                   # above our ceiling
    assert api.previews == [] and api.calls == []


# --- 5. existing protections stay intact --------------------------------------------------


def test_the_emergency_stop_still_blocks_before_preview_or_send(c):
    set_stop(c.session_factory, c.settings, active=True, reason="incident", actor="ops",
             via="test")
    api = Previewing()
    with pytest.raises(EmergencyStopActive):
        apply(c, api)
    assert api.previews == [] and api.calls == []


def test_an_applied_change_is_audited_with_its_operation_and_provider_answer(c):
    out = apply(c, Provider(kind="accepted"))
    a = last_audit(c)
    (op,) = ops(c)
    assert a.id == out.audit_id == op.outcome_audit_id
    assert a.details["operation_id"] == op.operation_id
    assert a.details["provider_result"] == "accepted"
    with c.session_factory() as s:                       # counted for the 24-hour limit
        assert pricing.daily_moved_pct(s, SKU, "mock") > 0
