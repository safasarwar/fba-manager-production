"""Login / logout / current user."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.auth.deps import check_csrf, current_user
from app.auth.service import AuthContext, LoginFailed, LoginThrottled, permissions_for

router = APIRouter(prefix="/api/auth", tags=["auth"])


def client_ip(request: Request, settings) -> str | None:
    """The real client IP. Behind a hosting proxy every request comes from the proxy, so the
    proxy's own header (e.g. Fly-Client-IP, which the proxy overwrites) is used when configured;
    otherwise the direct peer address."""
    if settings.client_ip_header:
        value = request.headers.get(settings.client_ip_header, "").strip()
        if value:
            return value[:64]
    return request.client.host if request.client else None


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


def _me(ctx: AuthContext) -> dict:
    return {"username": ctx.username, "role": ctx.role, "permissions": permissions_for(ctx.role),
            "mfa_verified": ctx.mfa_verified}


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response):
    check_csrf(request)  # login CSRF: a foreign site must not log the browser into an account
    c = request.app.state.container
    try:
        token, ctx = c.auth.login(body.username, body.password,
                                  ip=client_ip(request, c.settings),
                                  user_agent=request.headers.get("user-agent"))
    except LoginThrottled as e:
        raise HTTPException(429, str(e))
    except LoginFailed as e:
        raise HTTPException(401, str(e))
    s = c.settings
    response.set_cookie(
        s.session_cookie_name, token, max_age=s.session_max_hours * 3600, path="/",
        httponly=True, secure=s.cookie_secure, samesite="strict")
    response.headers["Cache-Control"] = "no-store"
    return _me(ctx)


@router.post("/logout")
def logout(request: Request, response: Response, ctx: AuthContext = Depends(current_user)):
    c = request.app.state.container
    c.auth.logout(request.cookies.get(c.settings.session_cookie_name), ctx)
    response.delete_cookie(c.settings.session_cookie_name, path="/", httponly=True,
                           secure=c.settings.cookie_secure, samesite="strict")
    return {"ok": True}


@router.get("/me")
def me(ctx: AuthContext = Depends(current_user)):
    return _me(ctx)
