"""FastAPI dependencies: session authentication, CSRF protection and permission checks."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request

from app.auth.service import AuthContext, has_permission

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
CSRF_HEADER = "X-FBA-Request"


def check_csrf(request: Request) -> None:
    """Reject state-changing requests that a third-party site could forge.

    * The custom header cannot be added cross-origin without a CORS preflight, which only the
      configured origins pass.
    * If the browser reports the request as cross-site, or sends a foreign Origin, refuse it.
    SameSite=Strict on the session cookie is the first line of defence; this is the second.
    """
    if request.method in SAFE_METHODS:
        return
    if request.headers.get(CSRF_HEADER) != "1":
        raise HTTPException(403, f"CSRF check failed: missing {CSRF_HEADER} header")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "CSRF check failed: cross-site request")
    origin = request.headers.get("origin")
    if origin:
        settings = request.app.state.container.settings
        own = f"{request.url.scheme}://{request.headers.get('host', '')}"
        if origin != own and origin not in settings.cors_origin_list:
            raise HTTPException(403, "CSRF check failed: origin not allowed")


def current_user(request: Request) -> AuthContext:
    container = request.app.state.container
    token = request.cookies.get(container.settings.session_cookie_name)
    ctx = container.auth.authenticate(token)
    if ctx is None:
        raise HTTPException(401, "Not authenticated")
    check_csrf(request)
    request.state.user = ctx
    return ctx


def require(permission: str):
    def dependency(user: AuthContext = Depends(current_user)) -> AuthContext:
        if not has_permission(user.role, permission):
            raise HTTPException(403, f"Role '{user.role}' is not allowed to do '{permission}'")
        return user

    dependency.__name__ = f"require_{permission.replace(':', '_')}"
    return dependency
