"""Authentication, sessions, roles, CSRF, login throttling and audit attribution."""

import hashlib
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from app.auth.passwords import PasswordPolicyError
from app.auth.service import PERMISSIONS
from app.db import utcnow
from app.main import create_app
from app.models import Alert, AuditLog, User, UserSession
from app.safety import MutationBlocked, check_live_actor
from tests.conftest import ARMED, TEST_PASSWORD, ensure_user, login, make_settings

PUBLIC = {("GET", "/api/health"), ("POST", "/api/auth/login")}


@pytest.fixture
def app_client(seeded):
    """An unauthenticated client on the seeded mock app."""
    with TestClient(create_app(seeded.settings, seeded)) as tc:
        yield tc


def _api_routes(app):
    # The OpenAPI schema is FastAPI's public list of every route (internal route objects are
    # wrapped differently across versions), so new endpoints are picked up automatically.
    for path, ops in app.openapi()["paths"].items():
        if path.startswith("/api"):
            for method in ops:
                yield method.upper(), path


def _fill(path):
    return (path.replace("{sku}", "MOCK-TEE-M").replace("{alert_id}", "1")
            .replace("{name}", "sync_inventory"))


def audits(c, action=None):
    with c.session_factory() as s:
        q = select(AuditLog).order_by(AuditLog.id)
        if action:
            q = q.where(AuditLog.action == action)
        return s.scalars(q).all()


def set_clock(c, offset: timedelta):
    base = utcnow()
    c.auth.now = lambda: base + offset


# --- every route is protected ------------------------------------------------------------


def test_every_api_route_requires_a_session(app_client):
    routes = sorted(set(_api_routes(app_client.app)))
    assert len(routes) >= 18  # guard against the enumeration silently finding nothing
    for method, path in routes:
        if (method, path) in PUBLIC:
            continue
        r = app_client.request(method, _fill(path), json={"new_price": 1.0, "reason": "xyz"},
                               headers={"X-FBA-Request": "1"})
        assert r.status_code == 401, (method, path, r.status_code)
    assert app_client.get("/api/health").json() == {"ok": True}


def test_garbage_or_forged_session_cookie_is_rejected(app_client, seeded):
    name = seeded.settings.session_cookie_name
    for value in ("", "x", "A" * 43, "A" * 500):
        app_client.cookies.set(name, value)
        assert app_client.get("/api/status").status_code == 401


# --- login ---------------------------------------------------------------------------------


def test_login_sets_hardened_cookie_and_stores_only_a_token_hash(app_client, seeded):
    ensure_user(seeded, "alice", "admin")
    r = app_client.post("/api/auth/login", json={"username": "Alice", "password": TEST_PASSWORD},
                        headers={"X-FBA-Request": "1"})
    assert r.status_code == 200 and r.json()["role"] == "admin"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert "secure" not in cookie  # development over plain http on 127.0.0.1
    token = app_client.cookies.get(seeded.settings.session_cookie_name)
    with seeded.session_factory() as s:
        stored = s.scalars(select(UserSession.token_hash)).all()
        user = s.scalar(select(User).where(User.username == "alice"))
    assert token not in stored and hashlib.sha256(token.encode()).hexdigest() in stored
    assert user.password_hash.startswith("$argon2id$") and TEST_PASSWORD not in user.password_hash
    assert app_client.get("/api/auth/me").json()["username"] == "alice"


def test_wrong_password_and_unknown_user_look_identical_and_are_audited(app_client, seeded):
    ensure_user(seeded, "alice", "admin")
    h = {"X-FBA-Request": "1"}
    bad = app_client.post("/api/auth/login", json={"username": "alice", "password": "nope"},
                          headers=h)
    unknown = app_client.post("/api/auth/login", json={"username": "mallory", "password": "x"},
                              headers=h)
    assert bad.status_code == unknown.status_code == 401
    assert bad.json() == unknown.json()
    rows = [a for a in audits(seeded, "login") if a.outcome == "failed"]
    assert [(a.entity_id, a.details["reason"], a.actor) for a in rows] == [
        ("alice", "bad_password", "anonymous"), ("mallory", "unknown_user", "anonymous")]
    dumped = json.dumps([a.details for a in audits(seeded)])
    assert "nope" not in dumped and TEST_PASSWORD not in dumped  # passwords never logged


def test_lockout_after_repeated_failures_then_recovers(app_client, seeded):
    ensure_user(seeded, "alice", "admin")
    h = {"X-FBA-Request": "1"}
    max_f = seeded.settings.login_max_failures
    for _ in range(max_f):
        assert app_client.post("/api/auth/login", json={"username": "alice", "password": "bad"},
                               headers=h).status_code == 401
    good = {"username": "alice", "password": TEST_PASSWORD}
    locked = app_client.post("/api/auth/login", json=good, headers=h)
    assert locked.status_code == 429  # even the right password is refused while locked
    assert [a.outcome for a in audits(seeded, "login_lockout")] == ["applied"]
    set_clock(seeded, timedelta(minutes=seeded.settings.login_lockout_minutes + 1))
    assert app_client.post("/api/auth/login", json=good, headers=h).status_code == 200


def test_unknown_usernames_are_throttled_the_same_way(app_client, seeded):
    h = {"X-FBA-Request": "1"}
    codes = [app_client.post("/api/auth/login", json={"username": "ghost", "password": "x"},
                             headers=h).status_code
             for _ in range(seeded.settings.login_max_failures + 1)]
    assert codes[-1] == 429 and set(codes[:-1]) == {401}


def test_ip_limit_stops_spraying_across_many_usernames(app_client, seeded):
    ensure_user(seeded, "alice", "admin")
    h = {"X-FBA-Request": "1"}
    per_user, limit = seeded.settings.login_max_failures, seeded.settings.login_max_failures * 4
    for i in range(limit):  # one wrong guess per name, so no per-user lock is reached
        app_client.post("/api/auth/login", json={"username": f"spray{i % (per_user - 1)}x{i}",
                                                 "password": "x"}, headers=h)
    r = app_client.post("/api/auth/login", json={"username": "alice", "password": TEST_PASSWORD},
                        headers=h)
    assert r.status_code == 429


def test_inactive_user_cannot_log_in(app_client, seeded):
    ensure_user(seeded, "bob", "viewer")
    seeded.auth.set_active("bob", False, actor="test")
    r = app_client.post("/api/auth/login", json={"username": "bob", "password": TEST_PASSWORD},
                        headers={"X-FBA-Request": "1"})
    assert r.status_code == 401


@pytest.mark.parametrize("password, why", [
    ("short", "at least"), ("password1234", "too common"), ("my-alice-password", "username"),
    ("aaaaaaaaaaaaaaaa", "repetitive")])
def test_password_policy(seeded, password, why):
    with pytest.raises(PasswordPolicyError, match=why):
        seeded.auth.create_user("alice", password, "admin", actor="test")


# --- sessions ------------------------------------------------------------------------------


def test_idle_timeout_ends_the_session(app_client, seeded):
    login(app_client, seeded, "viewer")
    set_clock(seeded, timedelta(minutes=seeded.settings.session_idle_minutes + 1))
    assert app_client.get("/api/status").status_code == 401


def test_absolute_lifetime_ends_an_active_session(app_client, seeded):
    login(app_client, seeded, "viewer")
    step = timedelta(minutes=seeded.settings.session_idle_minutes - 5)
    elapsed = timedelta()
    while elapsed < timedelta(hours=seeded.settings.session_max_hours) - step:
        elapsed += step
        set_clock(seeded, elapsed)
        assert app_client.get("/api/status").status_code == 200  # kept alive by activity
    set_clock(seeded, timedelta(hours=seeded.settings.session_max_hours, minutes=1))
    assert app_client.get("/api/status").status_code == 401


def test_logout_revokes_server_side(app_client, seeded):
    login(app_client, seeded, "viewer")
    token = app_client.cookies.get(seeded.settings.session_cookie_name)
    assert app_client.post("/api/auth/logout").status_code == 200
    app_client.cookies.set(seeded.settings.session_cookie_name, token)  # replay the old token
    assert app_client.get("/api/status").status_code == 401
    assert audits(seeded, "logout")[-1].actor == "test-viewer"


@pytest.mark.parametrize("change", ["password", "role", "deactivate"])
def test_account_changes_sign_the_user_out(app_client, seeded, change):
    login(app_client, seeded, "operator")
    if change == "password":
        seeded.auth.set_password("test-operator", "another long passphrase 7", actor="test")
    elif change == "role":
        seeded.auth.set_role("test-operator", "viewer", actor="test")
    else:
        seeded.auth.set_active("test-operator", False, actor="test")
    assert app_client.get("/api/status").status_code == 401


# --- roles ---------------------------------------------------------------------------------


RESOLVE_SKU = "MOCK-TEE-L"   # not used by the price attempts below


def _seed_uncertain_operation(container, sku=RESOLVE_SKU):
    """An unresolved operation, so that resolving it can succeed for an allowed role."""
    from app.db import utcnow
    from app.models import PriceOperation
    now = utcnow()
    with container.session_factory() as s:
        s.add(PriceOperation(operation_id="role-check-" + sku.lower(), sku=sku, action="set_price",
                             scope="pricing", expected_before=26.99, target=27.49, actor="t",
                             reason="role check", mode="mock", state="uncertain",
                             claim_key="price_change:0", claim_owner="dead", created_at=now,
                             submit_started_at=now, updated_at=now))
        s.commit()


def _attempt_all(tc, container=None):
    if container is not None:
        _seed_uncertain_operation(container)
    alert_id = next(a["id"] for a in tc.get("/api/alerts").json() if a["status"] == "open")
    return {
        "read": tc.get("/api/overview").status_code,
        "audit:read": tc.get("/api/audit").status_code,
        "alerts:acknowledge": tc.post(f"/api/alerts/{alert_id}/acknowledge").status_code,
        "jobs:run": tc.post("/api/jobs/sync_inventory/run").status_code,
        "pricing:propose": tc.post("/api/pricing/MOCK-TEE-M/price-change",
                                   json={"new_price": 25.49, "reason": "dry"}).status_code,
        "pricing:apply": tc.post("/api/pricing/MOCK-TEE-M/price-change",
                                 json={"new_price": 25.99, "reason": "apply",
                                       "dry_run": False}).status_code,
        "pricing:resolve": tc.post(f"/api/pricing/{RESOLVE_SKU}/resolve", json={
            "applied": False, "reason": "checked Seller Central"}).status_code,
        # after the price attempts: switching the stop on must not affect them
        "emergency_stop:activate": tc.post("/api/emergency-stop", json={
            "active": True, "reason": "role check"}).status_code,
        "emergency_stop:deactivate": tc.post("/api/emergency-stop", json={
            "active": False, "reason": "role check"}).status_code,
    }


@pytest.mark.parametrize("role", ["viewer", "operator", "admin"])
def test_role_permissions_are_enforced_by_the_backend(app_client, seeded, role):
    login(app_client, seeded, role)
    got = _attempt_all(app_client, seeded)
    expected = {perm: 200 if role in roles else 403 for perm, roles in PERMISSIONS.items()}
    assert got == expected


def test_forbidden_actions_change_nothing(app_client, seeded):
    login(app_client, seeded, "viewer")
    _attempt_all(app_client, seeded)
    with seeded.session_factory() as s:
        assert s.scalar(select(Alert).where(Alert.status == "acknowledged")) is None
    assert not seeded.settings.mock_state_path.exists()
    assert not [a for a in audits(seeded) if a.action in ("price_change", "alert_acknowledge")]


# --- CSRF ----------------------------------------------------------------------------------


def test_csrf_protection(app_client, seeded):
    login(app_client, seeded, "admin")
    del app_client.headers["X-FBA-Request"]
    url = "/api/jobs/sync_inventory/run"
    assert app_client.post(url).status_code == 403                       # header missing
    h = {"X-FBA-Request": "1"}
    assert app_client.post(url, headers={**h, "Origin": "https://evil.example"}).status_code == 403
    assert app_client.post(url, headers={**h, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert app_client.post(url, headers={**h, "Origin": "http://localhost:5173"}).status_code == 200
    assert app_client.get("/api/status").status_code == 200              # reads need no header
    r = app_client.post("/api/auth/login", json={"username": "a", "password": "b"})
    assert r.status_code == 403                                          # login CSRF too


# --- audit attribution ---------------------------------------------------------------------


def test_actions_are_attributed_to_the_logged_in_user(app_client, seeded):
    login(app_client, seeded, "admin", username="owner-admin")
    _attempt_all(app_client, seeded)
    by_action = {a.action: a.actor for a in audits(seeded) if a.action != "user_create"}
    assert by_action == {"login": "owner-admin", "alert_acknowledge": "owner-admin",
                         "job_run_manual": "owner-admin", "price_change": "owner-admin",
                         "emergency_stop": "owner-admin",
                         "price_change_reconcile": "owner-admin"}


# --- environment & live-mode safety --------------------------------------------------------


PROD = dict(environment="production", cors_origins="https://fba.example.com",
            allowed_hosts="fba.example.com")


def test_production_settings_are_hardened(tmp_path):
    s = make_settings(tmp_path, **PROD)
    assert s.cookie_secure and s.session_cookie_name.startswith("__Host-") and not s.docs_enabled
    with pytest.raises(ValidationError):
        make_settings(tmp_path, **{**PROD, "cors_origins": "http://insecure.example"})
    with pytest.raises(ValidationError):
        make_settings(tmp_path, **PROD, session_cookie_secure=False)
    with pytest.raises(ValidationError, match="ALLOWED_HOSTS"):
        make_settings(tmp_path, **{**PROD, "allowed_hosts": ""})


def test_production_app_hides_api_docs(tmp_path):
    from app.container import build_container
    s = make_settings(tmp_path, **PROD)
    c = build_container(s)
    with TestClient(create_app(s, c), base_url="https://fba.example.com") as tc:
        assert tc.get("/docs").status_code == 404 and tc.get("/openapi.json").status_code == 404
    c.engine.dispose()


def test_live_mutations_need_admin_with_two_factor(tmp_path):
    s = make_settings(tmp_path, app_mode="live", **ARMED)
    with pytest.raises(MutationBlocked, match="only an admin"):
        check_live_actor(s, "pricing", role="operator", mfa_verified=True)
    with pytest.raises(MutationBlocked, match="two-factor"):
        check_live_actor(s, "pricing", role="admin", mfa_verified=False)
    check_live_actor(s, "pricing", role="admin", mfa_verified=True)  # the future TOTP path


def test_no_session_is_ever_mfa_verified_yet(app_client, seeded):
    login(app_client, seeded, "admin")
    assert app_client.get("/api/auth/me").json()["mfa_verified"] is False
