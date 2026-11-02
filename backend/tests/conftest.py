from __future__ import annotations

import shutil

import pytest
from fastapi.testclient import TestClient

from app.config import LIVE_MUTATIONS_ACK_PHRASE, Settings
from app.container import Container, build_container
from app.main import create_app


def make_settings(tmp_path, **overrides) -> Settings:
    base = dict(
        _env_file=None,  # never read a developer's backend/.env during tests
        data_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        mock_auto_seed=False,
        job_retry_base_seconds=0,
        sp_api_lwa_client_id=None, sp_api_lwa_client_secret=None, sp_api_refresh_token=None,
        ads_api_client_id=None, ads_api_client_secret=None, ads_api_refresh_token=None,
        ads_api_profile_id=None, notify_webhook_url=None, agent_central_api_key=None,
        amazon_provider="sp_api",
        live_mutations_enabled=False, live_mutations_ack="", live_mutation_scopes="",
    )
    base.update(overrides)
    return Settings(**base)


FAKE_SP_CREDS = dict(sp_api_lwa_client_id="test-id", sp_api_lwa_client_secret="test-secret",
                     sp_api_refresh_token="test-refresh")
ARMED = dict(live_mutations_enabled=True, live_mutations_ack=LIVE_MUTATIONS_ACK_PHRASE,
             live_mutation_scopes="pricing")


def record_health(c: Container, status: str = "healthy", captured_at=None,
                  data_source: str | None = None, **metrics) -> int:
    """Write an account-health snapshot into a TEST database (the gate reads only these)."""
    from app.db import utcnow
    from app.models import AccountHealthSnapshot

    values = dict(account_health_rating=700, order_defect_rate=0.003,
                  negative_feedback_rate=0.002, a_to_z_claim_rate=0.001, chargeback_rate=0.0,
                  policy_violations=0, ip_complaints=0, listing_suppressions=0)
    values.update(metrics)
    with c.session_factory() as s:
        snap = AccountHealthSnapshot(captured_at=captured_at or utcnow(), status=status,
                                     data_source=data_source or c.settings.data_source, **values)
        s.add(snap)
        s.commit()
        return snap.id


class ReadsBack:
    """Mixin for test doubles of a write provider. Since S5a a provider's "confirmed" is not
    proof: the app reads the price back and only a fresh, timestamped read-back showing the
    requested price counts. A fake therefore has to make its effect visible: call
    `self.land(sku, price)` for a write that really took effect (in the fake's world), and
    get_pricing reports landed prices with a fresh observation time. Prices that never landed
    are reported as unknown (no evidence). Fakes passed to change_price as a CLASS (one instance
    per call) set `shared = True` so writer and reader share what landed."""

    shared = False

    def _landed(self) -> dict:
        if self.shared:
            if "_shared_landed" not in type(self).__dict__:
                type(self)._shared_landed = {}
            return type(self)._shared_landed
        return self.__dict__.setdefault("_landed_prices", {})

    def land(self, sku: str, price: float) -> None:
        self._landed()[sku] = round(price, 2)

    def get_pricing(self, skus):
        from app.db import utcnow
        from app.integrations.base import PriceQuoteDTO
        landed = self._landed()
        return [PriceQuoteDTO(sku=s, our_price=landed[s], buy_box_price=landed[s],
                              lowest_competitor_price=None, has_buy_box=True, offer_count=1,
                              observed_at=utcnow())
                for s in skus if s in landed]


@pytest.fixture
def settings(tmp_path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def container(settings) -> Container:
    c = build_container(settings, sleep=lambda _s: None)
    yield c
    c.engine.dispose()


@pytest.fixture(scope="session")
def seeded_template(tmp_path_factory):
    """Seed the mock DB once per test session; each test gets its own copy."""
    tmp = tmp_path_factory.mktemp("template")
    c = build_container(make_settings(tmp), sleep=lambda _s: None)
    results = c.seed_mock_data()
    assert all(r.status == "succeeded" for r in results), results
    c.engine.dispose()  # checkpoints the WAL into the main db file
    return tmp / "data"


@pytest.fixture
def seeded(tmp_path, seeded_template) -> Container:
    shutil.copytree(seeded_template, tmp_path / "data")
    c = build_container(make_settings(tmp_path), sleep=lambda _s: None)
    yield c
    c.engine.dispose()


TEST_PASSWORD = "mock-only test passphrase 42"  # test fixture, never a real credential


def ensure_user(container: Container, username: str, role: str) -> None:
    from app.auth.service import UserAdminError

    try:
        container.auth.create_user(username, TEST_PASSWORD, role, actor="test")
    except UserAdminError:
        pass  # already exists


def login(tc: TestClient, container: Container, role: str = "admin",
          username: str | None = None) -> TestClient:
    """Log `tc` in through the real endpoint; also sets the CSRF header for later requests."""
    username = username or f"test-{role}"
    ensure_user(container, username, role)
    tc.headers["X-FBA-Request"] = "1"
    r = tc.post("/api/auth/login", json={"username": username, "password": TEST_PASSWORD})
    assert r.status_code == 200, r.text
    return tc


@pytest.fixture
def client(seeded) -> TestClient:
    """An admin-authenticated client (the existing API tests exercise admin capabilities)."""
    app = create_app(seeded.settings, seeded)
    with TestClient(app) as tc:
        yield login(tc, seeded, "admin")


@pytest.fixture
def live_container(tmp_path) -> Container:
    s = make_settings(tmp_path, app_mode="live")
    c = build_container(s, sleep=lambda _s: None)
    yield c
    c.engine.dispose()
