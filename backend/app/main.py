"""FastAPI application factory.  Run:  uvicorn app.main:app --reload  (from backend/)."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api.auth_routes import router as auth_router
from app.api.routes import public_router, router
from app.auth.bootstrap import bootstrap_users
from app.config import Settings, get_settings
from app.container import Container, build_container
from app.emergency_stop import EmergencyStopActive, InvalidStopReason, check_state_on_startup
from app.health_gate import AccountHealthBlocked
from app.integrations.base import (
    IntegrationError,
    IntegrationNotConfigured,
    LiveIntegrationNotImplemented,
)
from app.logging_setup import configure_logging
from app.safety import MutationBlocked
from app.services.pricing import (
    PriceChangeConflict,
    PriceValidationError,
    UnconfirmedMutation,
    recover_interrupted_operations,
)

log = logging.getLogger("fba.api")

# The built dashboard loads only its own /assets/*.js and *.css and calls /api on the same origin:
# no inline scripts, external fonts, CDNs or data: images. React's style={{...}} props are set
# through the CSSOM, which style-src does not restrict.
CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'", "script-src 'self'", "style-src 'self'", "img-src 'self'",
    "font-src 'self'", "connect-src 'self'", "object-src 'none'", "base-uri 'none'",
    "form-action 'self'", "frame-ancestors 'none'",
])
PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
HSTS = "max-age=31536000"  # production only: it is served over HTTPS (Secure cookies require it)
# FastAPI's interactive docs (development only by default) load Swagger/ReDoc from a CDN with
# inline scripts, so they cannot run under the policy above.
DOCS_PATHS = ("/docs", "/docs/oauth2-redirect", "/redoc")


def create_app(settings: Settings | None = None, container: Container | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)
    container = container or build_container(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        log.info("Starting FBA manager v%s in %s mode (db=%s, environment=%s, mock_locked=%s)",
                 __version__, settings.app_mode.value.upper(), settings.resolved_database_url,
                 settings.environment.value, settings.mock_locked)
        container.runner.recover_abandoned()  # runs left `running` by a killed process
        check_state_on_startup(container.session_factory, settings)   # alerts if unknown
        # Price changes interrupted by a killed process: not_sent / uncertain / applied.
        recover_interrupted_operations(container.session_factory, settings,
                                       notifier=container.notifier)
        if settings.is_mock and settings.mock_auto_seed and container.is_empty():
            log.info("Mock database is empty - seeding fictional demo data")
            container.seed_mock_data(trigger="auto_seed")
        bootstrap_users(container.auth, settings)
        yield
        container.engine.dispose()

    docs = settings.docs_enabled  # interactive API docs: development only by default
    app = FastAPI(title="Amazon FBA AI Management System", version=__version__, lifespan=lifespan,
                  docs_url="/docs" if docs else None, redoc_url="/redoc" if docs else None,
                  openapi_url="/openapi.json" if docs else None)
    app.state.container = container
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origin_list,
                       allow_methods=["*"], allow_headers=["*"],
                       expose_headers=["X-Data-Mode"])

    allowed_hosts = {h.lower() for h in settings.allowed_host_list}

    @app.middleware("http")
    async def trusted_hosts(request: Request, call_next):
        # Host allow-list (production). /api/health is exempt because platform health checks
        # call the machine directly, not through the public hostname; it reveals nothing.
        if allowed_hosts and request.url.path != "/api/health":
            host = request.headers.get("host", "").split(":")[0].lower()
            if host not in allowed_hosts:
                return JSONResponse(status_code=400, content={"error": "invalid_host",
                                                              "detail": "Invalid host header"})
        return await call_next(request)

    @app.middleware("http")
    async def data_mode_header(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Data-Mode"] = settings.app_mode.value
        h = response.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("Referrer-Policy", "same-origin")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Permissions-Policy", PERMISSIONS_POLICY)
        if not (docs and request.url.path in DOCS_PATHS):
            h.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        if settings.is_production:
            h.setdefault("Strict-Transport-Security", HSTS)
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    def err(status: int, kind: str, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=status, content={
            "error": kind, "detail": str(exc), "mode": settings.app_mode.value})

    @app.exception_handler(AccountHealthBlocked)
    async def _health_blocked(_r, e: AccountHealthBlocked):
        return JSONResponse(status_code=403, content={
            "error": "account_health_blocked", "detail": str(e),
            "mode": settings.app_mode.value, "health_gate": e.result.to_dict()})

    @app.exception_handler(EmergencyStopActive)
    async def _stopped(_r, e: EmergencyStopActive):
        return JSONResponse(status_code=403, content={
            "error": "emergency_stop_active", "detail": str(e),
            "mode": settings.app_mode.value, "emergency_stop": e.state.to_dict()})

    @app.exception_handler(InvalidStopReason)
    async def _bad_reason(_r, e):
        return err(422, "validation_failed", e)

    @app.exception_handler(MutationBlocked)
    async def _blocked(_r, e: MutationBlocked):
        return err(403, "mutation_blocked", e)

    @app.exception_handler(PriceChangeConflict)
    async def _conflict(_r, e):
        return err(409, "price_change_conflict", e)

    @app.exception_handler(PriceValidationError)
    async def _invalid(_r, e):
        return err(422, "validation_failed", e)

    @app.exception_handler(LookupError)
    async def _missing(_r, e):
        return err(404, "not_found", e)

    @app.exception_handler(LiveIntegrationNotImplemented)
    async def _not_impl(_r, e):
        return err(501, "live_integration_not_implemented", e)

    @app.exception_handler(IntegrationNotConfigured)
    async def _not_cfg(_r, e):
        return err(503, "integration_not_configured", e)

    @app.exception_handler(UnconfirmedMutation)
    async def _unconfirmed(_r, e):
        return err(502, "mutation_unconfirmed", e)

    @app.exception_handler(IntegrationError)
    async def _integration(_r, e):
        return err(502, "integration_error", e)

    app.include_router(public_router)
    app.include_router(auth_router)
    app.include_router(router)

    # Serve the built dashboard (npm run build) from the same origin when it exists.
    if Path(settings.dashboard_dist, "index.html").exists():
        app.mount("/", StaticFiles(directory=settings.dashboard_dist, html=True), name="dashboard")

    return app


def __getattr__(name: str):
    # Lazily build `app` so importing app.main in tests does not touch the default database.
    if name == "app":
        global app
        app = create_app()
        return app
    raise AttributeError(name)
