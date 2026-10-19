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
        ads_api_profile_id=None, notify_webhook_url=None,
        live_mutations_enabled=False, live_mutations_ack="", live_mutation_scopes="",
    )
    base.update(overrides)
    return Settings(**base)


FAKE_SP_CREDS = dict(sp_api_lwa_client_id="test-id", sp_api_lwa_client_secret="test-secret",
                     sp_api_refresh_token="test-refresh")
ARMED = dict(live_mutations_enabled=True, live_mutations_ack=LIVE_MUTATIONS_ACK_PHRASE,
             live_mutation_scopes="pricing")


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
