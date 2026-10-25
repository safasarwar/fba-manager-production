"""Milestone 6: browser security headers in development and production."""

import pytest
from fastapi.testclient import TestClient

from app.container import build_container
from app.main import CONTENT_SECURITY_POLICY, create_app
from tests.conftest import make_settings

PROD = dict(environment="production", cors_origins="https://fba.example.com",
            allowed_hosts="fba.example.com")
COMMON = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
    "x-frame-options": "DENY",
    "permissions-policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    "content-security-policy": CONTENT_SECURITY_POLICY,
}


@pytest.fixture
def dashboard_dist(tmp_path):
    """A stand-in for `npm run build` output: the real build has exactly this shape."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        '<!doctype html><html><head><script type="module" crossorigin '
        'src="/assets/index.js"></script><link rel="stylesheet" crossorigin '
        'href="/assets/index.css"></head><body><div id="root"></div></body></html>')
    (dist / "assets" / "index.js").write_text("console.log('ok')")
    (dist / "assets" / "index.css").write_text("body{margin:0}")
    return dist


def _client(tmp_path, dist, **overrides):
    s = make_settings(tmp_path, dashboard_dist=dist, **overrides)
    c = build_container(s)
    base = "https://fba.example.com" if overrides.get("environment") == "production" else \
        "http://testserver"
    return TestClient(create_app(s, c), base_url=base), c


def _assert_common(r):
    for name, value in COMMON.items():
        assert r.headers.get(name) == value, (name, r.headers.get(name))


def test_csp_allows_only_same_origin_and_forbids_framing():
    policy = dict(p.split(" ", 1) for p in CONTENT_SECURITY_POLICY.split("; "))
    assert policy["default-src"] == policy["script-src"] == policy["style-src"] == "'self'"
    assert policy["connect-src"] == "'self'"           # /api on the same origin only
    assert policy["frame-ancestors"] == "'none'" and policy["object-src"] == "'none'"
    assert "unsafe-inline" not in CONTENT_SECURITY_POLICY
    assert "unsafe-eval" not in CONTENT_SECURITY_POLICY


@pytest.mark.parametrize("path", ["/", "/assets/index.js", "/assets/index.css", "/api/health",
                                  "/api/status"])
def test_development_headers_without_hsts(tmp_path, dashboard_dist, path):
    tc, c = _client(tmp_path, dashboard_dist)
    with tc:
        r = tc.get(path)
    _assert_common(r)
    assert "strict-transport-security" not in r.headers  # plain http on localhost
    c.engine.dispose()


@pytest.mark.parametrize("path", ["/", "/assets/index.js", "/api/health", "/api/status"])
def test_production_headers_include_hsts(tmp_path, dashboard_dist, path):
    tc, c = _client(tmp_path, dashboard_dist, **PROD)
    with tc:
        r = tc.get(path)
    _assert_common(r)
    assert r.headers["strict-transport-security"] == "max-age=31536000"
    c.engine.dispose()


def test_rejected_host_still_gets_security_headers(tmp_path, dashboard_dist):
    tc, c = _client(tmp_path, dashboard_dist, **PROD)
    with tc:
        r = tc.get("/api/status", headers={"host": "evil.example"})
    assert r.status_code == 400
    _assert_common(r)
    c.engine.dispose()


def test_development_api_docs_keep_working(tmp_path, dashboard_dist):
    """Swagger UI loads from a CDN with inline scripts, so the CSP is not sent on /docs."""
    tc, c = _client(tmp_path, dashboard_dist)
    with tc:
        r = tc.get("/docs")
        assert r.status_code == 200 and "content-security-policy" not in r.headers
        assert r.headers["x-frame-options"] == "DENY"
        assert tc.get("/openapi.json").headers["content-security-policy"]
    c.engine.dispose()


def test_api_responses_stay_uncacheable(tmp_path, dashboard_dist):
    tc, c = _client(tmp_path, dashboard_dist)
    with tc:
        assert tc.get("/api/health").headers["cache-control"] == "no-store"
        assert "no-store" not in tc.get("/assets/index.js").headers.get("cache-control", "")
    c.engine.dispose()
