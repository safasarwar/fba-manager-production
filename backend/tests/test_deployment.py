"""Deployment readiness: mock lock, no outbound calls, trusted hosts, client IP, bootstrap users,
schema migrations, backups/restores and persistence across restarts."""

import logging
import re
import socket
import sqlite3
import traceback
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select, text

from app import cli
from app import config as config_module
from app import db as db_module
from app.auth.passwords import PasswordPolicyError
from app.backup import BackupError, backup_database, inspect, prune, restore_database
from app.container import build_container
from app.integrations.base import IntegrationNotConfigured
from app.integrations.sp_api.http import build_sp_api_http_client
from app.main import create_app
from app.models import Alert, AppMeta, JobRun, LoginThrottle, User
from tests.conftest import TEST_PASSWORD, login, make_settings

PROD = dict(environment="production", cors_origins="https://demo.example.com",
            allowed_hosts="demo.example.com")
FAKE = dict(sp_api_lwa_client_id="id", sp_api_lwa_client_secret="secret",
            sp_api_refresh_token="Atzr|FAKE-NOT-REAL")


# --- mock lock ---------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    {"app_mode": "live"},
    {"live_mutations_enabled": True},
    {"live_mutation_scopes": "pricing"},
    FAKE,
    {"ads_api_client_id": "x"},
    {"sp_api_seller_id": "A1FAKE"},
])
def test_env_mock_lock_refuses_live_settings_and_credentials(tmp_path, bad):
    with pytest.raises(ValidationError, match="mock-locked"):
        make_settings(tmp_path, mock_lock=True, **bad)


def test_a_refused_configuration_never_echoes_its_secret_values(tmp_path, monkeypatch):
    """The startup error is printed to the platform logs (by the supervisor or uvicorn), from
    settings read from the environment - exactly how the deployment receives its secrets."""
    secrets = {"SP_API_LWA_CLIENT_ID": "cid-7f3a9e", "SP_API_LWA_CLIENT_SECRET": "csec-51b8d2",
               "SP_API_REFRESH_TOKEN": "Atzr|token-c04e6b", "ADS_API_REFRESH_TOKEN": "ads-9d27aa"}
    for k, v in {**secrets, "MOCK_LOCK": "true", "DATA_DIR": str(tmp_path / "data"),
                 "LOG_DIR": str(tmp_path / "logs")}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(ValidationError, match="mock-locked") as exc:
        config_module.Settings(_env_file=None)
    shown = "".join(traceback.format_exception(exc.value)) + repr(exc.value)  # what gets logged
    for value in secrets.values():
        assert value not in shown


def test_lock_file_in_image_cannot_be_undone_by_env(tmp_path, monkeypatch):
    lock = tmp_path / "MOCK_LOCK"
    lock.write_text("demo image")
    monkeypatch.setattr(config_module, "MOCK_LOCK_FILE", lock)
    with pytest.raises(ValidationError, match="mock-locked"):
        make_settings(tmp_path, mock_lock=False, app_mode="live")
    s = make_settings(tmp_path, mock_lock=False)
    assert s.mock_locked and s.public_summary()["mock_locked"] is True


def test_locked_build_cannot_create_an_sp_api_client(tmp_path, monkeypatch):
    s = make_settings(tmp_path, app_mode="live", **FAKE)        # valid while unlocked...
    lock = tmp_path / "MOCK_LOCK"
    lock.write_text("x")
    monkeypatch.setattr(config_module, "MOCK_LOCK_FILE", lock)  # ...then the image lock applies
    with pytest.raises(IntegrationNotConfigured, match="mock-locked"):
        build_sp_api_http_client(s, limiter=None)   # refused before the limiter is used


LOOPBACK = ("127.", "::1", "localhost")


def test_mock_mode_makes_no_outbound_connections(tmp_path, monkeypatch):
    """Any non-loopback connection attempt is recorded and refused. (Loopback is allowed: the
    asyncio event loop uses a local socket pair internally on Windows.)"""
    attempts = []
    real_connect, real_create = socket.socket.connect, socket.create_connection

    def host_of(address):
        return str(address[0] if isinstance(address, tuple) else address)

    def guarded_connect(self, address):
        if not host_of(address).startswith(LOOPBACK):
            attempts.append(host_of(address))
            raise OSError("outbound network blocked by test")
        return real_connect(self, address)

    def guarded_create(address, *args, **kwargs):
        if not host_of(address).startswith(LOOPBACK):
            attempts.append(host_of(address))
            raise OSError("outbound network blocked by test")
        return real_create(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create)
    s = make_settings(tmp_path, mock_lock=True)
    c = build_container(s, sleep=lambda _x: None)
    assert all(r.status == "succeeded" for r in c.seed_mock_data())
    with TestClient(create_app(s, c)) as tc:
        login(tc, c, "admin")
        for path in ("/api/status", "/api/overview", "/api/products", "/api/orders",
                     "/api/inventory", "/api/pricing", "/api/ppc", "/api/alerts", "/api/jobs"):
            assert tc.get(path).status_code == 200, path
        assert tc.post("/api/jobs/sync_orders/run").status_code == 200
    assert attempts == []
    c.engine.dispose()


# --- trusted hosts & client IP -----------------------------------------------------------------


def test_production_rejects_unknown_hosts_but_health_checks_pass(tmp_path):
    s = make_settings(tmp_path, **PROD)
    c = build_container(s)
    with TestClient(create_app(s, c), base_url="https://demo.example.com") as tc:
        assert tc.get("/api/status").status_code == 401           # allowed host: normal auth
        bad = tc.get("/api/status", headers={"host": "evil.example"})
        assert bad.status_code == 400 and bad.json()["error"] == "invalid_host"
        assert tc.get("/api/health", headers={"host": "10.0.0.7:8080"}).status_code == 200
    c.engine.dispose()


def test_login_throttle_uses_configured_proxy_client_ip(tmp_path):
    s = make_settings(tmp_path, client_ip_header="Fly-Client-IP")
    c = build_container(s)
    with TestClient(create_app(s, c)) as tc:
        tc.post("/api/auth/login", json={"username": "nobody", "password": "x"},
                headers={"X-FBA-Request": "1", "Fly-Client-IP": "203.0.113.5"})
    with c.session_factory() as db:
        keys = set(db.scalars(select(LoginThrottle.key)))
    assert "ip:203.0.113.5" in keys and "ip:testclient" not in keys
    c.engine.dispose()


def test_client_ip_header_is_ignored_unless_configured(tmp_path):
    s = make_settings(tmp_path)
    c = build_container(s)
    with TestClient(create_app(s, c)) as tc:
        tc.post("/api/auth/login", json={"username": "nobody", "password": "x"},
                headers={"X-FBA-Request": "1", "Fly-Client-IP": "203.0.113.5"})
    with c.session_factory() as db:
        keys = set(db.scalars(select(LoginThrottle.key)))
    assert "ip:testclient" in keys and "ip:203.0.113.5" not in keys
    c.engine.dispose()


# --- bootstrap users ---------------------------------------------------------------------------

BOOT = dict(bootstrap_admin_username="demo-admin", bootstrap_admin_password=TEST_PASSWORD,
            bootstrap_viewer_username="demo-client", bootstrap_viewer_password=TEST_PASSWORD)


def _start(settings):
    c = build_container(settings, sleep=lambda _x: None)
    with TestClient(create_app(settings, c)):
        pass
    return c


def test_bootstrap_creates_users_once_and_never_resets_them(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="fba")
    c = _start(make_settings(tmp_path, **BOOT))
    with c.session_factory() as db:
        users = {u.username: u.role for u in db.scalars(select(User))}
    assert users == {"demo-admin": "admin", "demo-client": "viewer"}
    c.engine.dispose()
    # Restart with a different password in the secrets: the existing account is untouched.
    changed = {**BOOT, "bootstrap_admin_password": "a completely different passphrase 9"}
    c2 = _start(make_settings(tmp_path, **changed))
    with TestClient(create_app(c2.settings, c2)) as tc:
        tc.headers["X-FBA-Request"] = "1"
        assert tc.post("/api/auth/login", json={"username": "demo-admin",
                                               "password": TEST_PASSWORD}).status_code == 200
    assert TEST_PASSWORD not in caplog.text and "different passphrase" not in caplog.text
    c2.engine.dispose()


def test_bootstrap_requires_username_and_password_together(tmp_path):
    with pytest.raises(ValidationError, match="BOOTSTRAP_ADMIN"):
        make_settings(tmp_path, bootstrap_admin_username="demo-admin")


def test_bootstrap_enforces_password_policy(tmp_path):
    s = make_settings(tmp_path, bootstrap_admin_username="demo-admin",
                      bootstrap_admin_password="short")
    c = build_container(s)
    with pytest.raises(PasswordPolicyError):
        with TestClient(create_app(s, c)):
            pass
    c.engine.dispose()


# --- migrations --------------------------------------------------------------------------------


def _meta(c, key):
    with c.session_factory() as s:
        row = s.get(AppMeta, key)
        return row.value if row else None


def test_new_database_is_stamped_with_latest_schema(container):
    assert _meta(container, "schema_version") == str(db_module.LATEST_SCHEMA_VERSION)


def test_pending_migration_backs_up_then_applies(tmp_path, monkeypatch):
    s = make_settings(tmp_path)
    build_container(s).engine.dispose()                       # existing DB at the latest version
    cur = db_module.LATEST_SCHEMA_VERSION
    nxt = cur + 1
    migrations = db_module.MIGRATIONS + [
        (nxt, "add products.note", lambda conn: conn.execute(text(
            "alter table products add column note varchar(50)")))]
    monkeypatch.setattr(db_module, "MIGRATIONS", migrations)
    monkeypatch.setattr(db_module, "LATEST_SCHEMA_VERSION", nxt)
    c = build_container(s)
    assert _meta(c, "schema_version") == str(nxt)
    with c.engine.connect() as conn:
        cols = {r[1] for r in conn.execute(text("pragma table_info(products)"))}
    assert "note" in cols
    backups = list(s.resolved_backup_dir.glob(f"*pre-migration-v{cur}-to-v{nxt}*.db"))
    assert len(backups) == 1 and inspect(backups[0])["schema_version"] == str(cur)
    c.engine.dispose()


def test_database_newer_than_code_is_refused(tmp_path):
    s = make_settings(tmp_path)
    c = build_container(s)
    with c.session_factory() as db:
        db.get(AppMeta, "schema_version").value = "99"
        db.commit()
    c.engine.dispose()
    with pytest.raises(db_module.SchemaTooNewError):
        build_container(s)


def test_pre_versioning_database_is_treated_as_baseline(tmp_path):
    s = make_settings(tmp_path)
    c = build_container(s)
    with c.session_factory() as db:
        db.delete(db.get(AppMeta, "schema_version"))
        db.commit()
    with c.engine.begin() as conn:   # a real release-0.1 file has none of the v2+ schema
        conn.execute(text("alter table job_runs drop column lock_owner"))
    c.engine.dispose()
    c2 = build_container(s)   # stamped as baseline v1, then migrated (with a backup) to latest
    assert _meta(c2, "schema_version") == str(db_module.LATEST_SCHEMA_VERSION)
    backups = list(s.resolved_backup_dir.glob("*pre-migration-v1-to-*.db"))
    assert len(backups) == 1 and inspect(backups[0])["schema_version"] == "1"
    c2.engine.dispose()


# --- backup & restore --------------------------------------------------------------------------


def _db_file(s):
    return s.data_dir / "fba_mock.db"


def test_backup_is_verified_unique_and_pruned(seeded):
    s = seeded.settings
    paths = [backup_database(_db_file(s), s.resolved_backup_dir, keep=2) for _ in range(3)]
    assert len(set(paths)) == 3
    remaining = sorted(s.resolved_backup_dir.glob("fba_mock-manual-*.db"))
    assert len(remaining) == 2 and not paths[0].exists()
    info = inspect(remaining[-1])
    assert info["integrity"] == "ok" and info["data_mode"] == "mock"
    assert info["counts"]["orders"] > 1000
    assert prune(s.resolved_backup_dir, "fba_mock", "manual", 5) == []


def test_restore_round_trip_keeps_a_safety_copy(seeded):
    s = seeded.settings
    backup = backup_database(_db_file(s), s.resolved_backup_dir)
    with seeded.session_factory() as db:
        db.query(Alert).delete()
        db.commit()
    seeded.engine.dispose()
    safety = restore_database(backup, _db_file(s), "mock", s.resolved_backup_dir).safety_backup
    assert inspect(_db_file(s))["counts"]["alerts"] > 0          # data back
    assert inspect(safety)["counts"]["alerts"] == 0               # replaced DB was kept


def test_restore_refuses_wrong_mode_and_corrupt_files(seeded, tmp_path):
    s = seeded.settings
    backup = backup_database(_db_file(s), s.resolved_backup_dir)
    with pytest.raises(BackupError, match="'mock' database"):
        restore_database(backup, tmp_path / "x.db", "live", tmp_path / "safety")
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database")
    with pytest.raises(Exception):
        restore_database(junk, tmp_path / "y.db", "mock", tmp_path / "safety")


def test_cli_backup_info_and_guarded_restore(seeded, monkeypatch, capsys):
    s = seeded.settings
    monkeypatch.setattr(cli, "get_settings", lambda: s)
    assert cli.main(["db-info"]) == 0
    assert cli.main(["backup-db"]) == 0
    backup = next(s.resolved_backup_dir.glob("fba_mock-manual-*.db"))
    assert cli.main(["restore-db", str(backup)]) == 2              # needs --yes
    seeded.engine.dispose()
    assert cli.main(["restore-db", str(backup), "--yes"]) == 0
    assert '"integrity": "ok"' in capsys.readouterr().out


# --- persistence across restarts -----------------------------------------------------------


def test_users_and_data_survive_restarts_without_reseeding(tmp_path):
    s = make_settings(tmp_path, mock_auto_seed=True, **BOOT)
    c1 = _start(s)
    with c1.session_factory() as db:
        runs = db.query(JobRun).count()
        alert = db.scalar(select(Alert).where(Alert.status == "open"))
        alert.status = "acknowledged"
        db.commit()
        alert_id = alert.id
    c1.engine.dispose()
    c2 = _start(make_settings(tmp_path, mock_auto_seed=True))      # secrets removed
    with c2.session_factory() as db:
        assert db.query(JobRun).count() == runs                   # not re-seeded
        assert db.get(Alert, alert_id).status == "acknowledged"
        assert {u.username for u in db.scalars(select(User))} == {"demo-admin", "demo-client"}
    c2.engine.dispose()
    raw = sqlite3.connect(tmp_path / "data" / "fba_mock.db")
    assert TEST_PASSWORD.encode() not in b"".join(
        str(r).encode() for r in raw.execute("select * from users"))
    raw.close()


# --- live, read-only image (Dockerfile.live) ----------------------------------------------------

REPO = Path(__file__).resolve().parents[2]


def _steps(text: str) -> list[str]:
    """Dockerfile instructions without comments, blank lines or continuation breaks."""
    joined = re.sub(r"\\\r?\n\s*", " ", text)
    return [line.strip() for line in joined.splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def test_live_image_differs_from_the_demo_image_only_in_the_mock_lock_and_mode():
    demo = _steps((REPO / "Dockerfile").read_text(encoding="utf-8"))
    live = _steps((REPO / "Dockerfile.live").read_text(encoding="utf-8"))
    # the live image never writes the lock file, and never arms writes
    assert not any("MOCK_LOCK" in s for s in live)
    assert not any("LIVE_MUTATION" in s for s in live)
    env = next(s for s in live if s.startswith("ENV APP_MODE"))
    assert "APP_MODE=live" in env and "AMAZON_PROVIDER=agent_central" in env
    # every other step (build, dependencies, user, entrypoint, command) is the same
    strip = lambda steps: [s for s in steps if "MOCK_LOCK" not in s and not s.startswith(
        "ENV APP_MODE") and not s.startswith("RUN echo") and not s.startswith("RUN sed")]
    assert strip(demo) == strip(live)
    assert any(s.startswith("RUN echo") and "MOCK_LOCK" in s for s in demo)  # demo stays locked
