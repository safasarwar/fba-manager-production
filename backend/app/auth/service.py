"""Users, roles, login throttling and server-side sessions."""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from app.audit import record_audit
from app.auth.passwords import (
    hash_password,
    needs_rehash,
    validate_new_password,
    verify_password,
)
from app.config import Settings
from app.db import utcnow
from app.models import LoginThrottle, User, UserSession

log = logging.getLogger("fba.auth")

ROLES = ("viewer", "operator", "admin")

# Backend-enforced permissions. The dashboard hides buttons to match, but this is the authority.
PERMISSIONS: dict[str, frozenset[str]] = {
    "read": frozenset({"viewer", "operator", "admin"}),
    "alerts:acknowledge": frozenset({"operator", "admin"}),
    "jobs:run": frozenset({"operator", "admin"}),
    "pricing:propose": frozenset({"operator", "admin"}),   # dry runs
    "pricing:apply": frozenset({"admin"}),
    # Recording the checked real outcome of an uncertain / mismatched change (nothing is sent).
    "pricing:resolve": frozenset({"admin"}),
    "audit:read": frozenset({"admin"}),
    # Stopping is always safe, so operators may do it; lifting the stop is admin-only (and in
    # live mode also needs a two-factor-verified session, see api/routes.py).
    "emergency_stop:activate": frozenset({"operator", "admin"}),
    "emergency_stop:deactivate": frozenset({"admin"}),
}

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
LAST_SEEN_WRITE_INTERVAL = timedelta(seconds=60)  # avoid a DB write on every request
IP_LIMIT_FACTOR = 4
# Cleanup removes a session or throttle row only once it has been unusable / irrelevant for this
# long, so it can never race with a login or session check deciding about the same row.
CLEANUP_GRACE = timedelta(hours=24)
CLEANUP_BATCH = 1000


def has_permission(role: str, permission: str) -> bool:
    return role in PERMISSIONS[permission]


def permissions_for(role: str) -> list[str]:
    return sorted(p for p, roles in PERMISSIONS.items() if role in roles)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AuthError(Exception):
    pass


class LoginFailed(AuthError):
    """Wrong username or password, or inactive account. The message is deliberately generic."""


class LoginThrottled(AuthError):
    pass


class UserAdminError(AuthError):
    pass


@dataclass(frozen=True)
class AuthContext:
    user_id: int
    username: str
    role: str
    session_id: int
    mfa_verified: bool  # always False until two-factor authentication is implemented


class AuthService:
    def __init__(self, session_factory: sessionmaker, settings: Settings,
                 clock: Callable[[], datetime] = utcnow):
        self.sf = session_factory
        self.settings = settings
        self.now = clock

    # --- audit -----------------------------------------------------------------------------

    def _audit(self, action: str, outcome: str, *, actor: str, username: str | None,
               **details) -> None:
        record_audit(self.sf, actor=actor, action=action, mode=self.settings.data_source,
                     outcome=outcome, entity_type="user", entity_id=(username or "")[:64],
                     details=details or None)

    # --- user administration (CLI) ---------------------------------------------------------

    @staticmethod
    def normalise(username: str) -> str:
        return username.strip().lower()

    def create_user(self, username: str, password: str, role: str, *, actor: str) -> None:
        name = self.normalise(username)
        if not USERNAME_RE.match(name):
            raise UserAdminError("Username must be 2-64 chars: letters, digits, . _ -")
        if role not in ROLES:
            raise UserAdminError(f"Role must be one of {', '.join(ROLES)}")
        validate_new_password(password, name, self.settings.password_min_length)
        with self.sf() as s:
            if s.scalar(select(User.id).where(User.username == name)) is not None:
                raise UserAdminError(f"User '{name}' already exists")
            s.add(User(username=name, password_hash=hash_password(password), role=role,
                       is_active=True, created_at=self.now(), password_changed_at=self.now()))
            s.commit()
        self._audit("user_create", "succeeded", actor=actor, username=name, role=role)

    def _get(self, s, username: str) -> User:
        user = s.scalar(select(User).where(User.username == self.normalise(username)))
        if user is None:
            raise UserAdminError(f"No user '{self.normalise(username)}'")
        return user

    def set_password(self, username: str, password: str, *, actor: str) -> None:
        with self.sf() as s:
            user = self._get(s, username)
            validate_new_password(password, user.username, self.settings.password_min_length)
            user.password_hash, user.password_changed_at = hash_password(password), self.now()
            self._revoke_all(s, user.id)
            s.commit()
            name = user.username
        self._audit("user_set_password", "succeeded", actor=actor, username=name)

    def set_role(self, username: str, role: str, *, actor: str) -> None:
        if role not in ROLES:
            raise UserAdminError(f"Role must be one of {', '.join(ROLES)}")
        with self.sf() as s:
            user = self._get(s, username)
            old, user.role = user.role, role
            self._revoke_all(s, user.id)  # new permissions apply from the next login
            s.commit()
            name = user.username
        self._audit("user_set_role", "succeeded", actor=actor, username=name, old=old, new=role)

    def set_active(self, username: str, active: bool, *, actor: str) -> None:
        with self.sf() as s:
            user = self._get(s, username)
            user.is_active = active
            if not active:
                self._revoke_all(s, user.id)
            s.commit()
            name = user.username
        self._audit("user_activate" if active else "user_deactivate", "succeeded",
                    actor=actor, username=name)

    def unlock(self, username: str, *, actor: str) -> None:
        name = self.normalise(username)
        with self.sf() as s:
            s.execute(delete(LoginThrottle).where(LoginThrottle.key == f"user:{name}"))
            s.commit()
        self._audit("user_unlock", "succeeded", actor=actor, username=name)

    def list_users(self) -> list[dict]:
        with self.sf() as s:
            return [{"username": u.username, "role": u.role, "active": u.is_active,
                     "last_login_at": u.last_login_at, "mfa_enrolled": u.mfa_enrolled_at is not None}
                    for u in s.scalars(select(User).order_by(User.username))]

    def _revoke_all(self, s, user_id: int) -> None:
        s.execute(update(UserSession).where(UserSession.user_id == user_id,
                                            UserSession.revoked_at.is_(None))
                  .values(revoked_at=self.now()))

    # --- throttling ------------------------------------------------------------------------

    def _keys(self, name: str, ip: str | None) -> list[str]:
        return [f"user:{name[:64]}", f"ip:{ip or 'unknown'}"]

    def _locked(self, s, keys: list[str], now: datetime) -> bool:
        rows = s.scalars(select(LoginThrottle).where(LoginThrottle.key.in_(keys)))
        return any(r.locked_until and r.locked_until > now for r in rows)

    def _record_failure(self, s, keys: list[str], now: datetime) -> bool:
        window = timedelta(minutes=self.settings.login_window_minutes)
        locked_now = False
        for key in keys:
            row = s.get(LoginThrottle, key)
            if row is None:
                row = LoginThrottle(key=key, failures=0, window_started_at=now)
                s.add(row)
            if row.window_started_at < now - window:
                row.failures, row.window_started_at = 0, now
            row.failures += 1
            # Many people can share one IP (everyone is 127.0.0.1 locally), so its limit is higher.
            limit = self.settings.login_max_failures * (IP_LIMIT_FACTOR if key.startswith("ip:") else 1)
            if row.failures >= limit:
                row.locked_until = now + timedelta(minutes=self.settings.login_lockout_minutes)
                row.failures, row.window_started_at = 0, now
                locked_now = True
        return locked_now

    # --- login / sessions ------------------------------------------------------------------

    def login(self, username: str, password: str, *, ip: str | None,
              user_agent: str | None) -> tuple[str, AuthContext]:
        name = self.normalise(username)[:64]
        now = self.now()
        keys = self._keys(name, ip)
        with self.sf() as s:
            if self._locked(s, keys, now):
                self._audit("login", "throttled", actor="anonymous", username=name, ip=ip)
                raise LoginThrottled("Too many failed login attempts. Try again later.")
            user = s.scalar(select(User).where(User.username == name))
            usable = user is not None and user.is_active
            ok = verify_password(user.password_hash if usable else None, password)
            if not ok:
                try:
                    locked = self._record_failure(s, keys, now)
                    s.commit()
                except (StaleDataError, IntegrityError):
                    # The same counter row changed concurrently (another failed login created it,
                    # or cleanup removed an expired one): count this failure again on fresh rows.
                    s.rollback()
                    with self.sf() as retry:
                        locked = self._record_failure(retry, keys, now)
                        retry.commit()
                reason = "unknown_user" if user is None else (
                    "inactive" if not user.is_active else "bad_password")
                self._audit("login", "failed", actor="anonymous", username=name,
                            ip=ip, reason=reason)
                if locked:
                    self._audit("login_lockout", "applied", actor="system", username=name, ip=ip,
                                minutes=self.settings.login_lockout_minutes)
                raise LoginFailed("Invalid username or password.")

            # Hash first: argon2 is deliberately slow, and the DELETE below takes SQLite's write
            # lock until commit - other writers must not wait for the hashing.
            upgraded = hash_password(password) if needs_rehash(user.password_hash) else None
            s.execute(delete(LoginThrottle).where(LoginThrottle.key == keys[0]))
            if upgraded is not None:
                user.password_hash = upgraded
            token = secrets.token_urlsafe(32)
            sess = UserSession(
                token_hash=_token_hash(token), user_id=user.id, created_at=now, last_seen_at=now,
                expires_at=now + timedelta(hours=self.settings.session_max_hours),
                ip=ip, user_agent=(user_agent or "")[:255])
            s.add(sess)
            user.last_login_at = now
            s.commit()
            ctx = AuthContext(user.id, user.username, user.role, sess.id, mfa_verified=False)
        self._audit("login", "succeeded", actor=ctx.username, username=ctx.username, ip=ip,
                    session_id=ctx.session_id)
        return token, ctx

    def authenticate(self, token: str | None) -> AuthContext | None:
        """Return the session's user, or None if missing, revoked, idle-expired or past max age."""
        if not token or len(token) > 200:
            return None
        now = self.now()
        with self.sf() as s:
            sess = s.scalar(select(UserSession).where(UserSession.token_hash == _token_hash(token)))
            if sess is None or sess.revoked_at is not None:
                return None
            idle_limit = sess.last_seen_at + timedelta(minutes=self.settings.session_idle_minutes)
            # Statement-level writes: if cleanup removed the row meanwhile, 0 rows change and
            # the answer stays the same (an expired session is refused either way).
            if now >= sess.expires_at or now >= idle_limit:
                s.execute(update(UserSession).where(UserSession.id == sess.id,
                                                    UserSession.revoked_at.is_(None))
                          .values(revoked_at=now).execution_options(synchronize_session=False))
                s.commit()
                return None
            user = s.get(User, sess.user_id)
            if user is None or not user.is_active:
                return None
            if now - sess.last_seen_at >= LAST_SEEN_WRITE_INTERVAL:
                s.execute(update(UserSession).where(UserSession.id == sess.id)
                          .values(last_seen_at=now).execution_options(synchronize_session=False))
                s.commit()
            return AuthContext(user.id, user.username, user.role, sess.id, mfa_verified=False)

    def logout(self, token: str | None, ctx: AuthContext) -> None:
        if token:
            with self.sf() as s:
                s.execute(update(UserSession).where(UserSession.token_hash == _token_hash(token))
                          .values(revoked_at=self.now()))
                s.commit()
        self._audit("logout", "succeeded", actor=ctx.username, username=ctx.username,
                    session_id=ctx.session_id)

    # --- housekeeping ----------------------------------------------------------------------

    def cleanup(self, *, limit: int = CLEANUP_BATCH) -> dict:
        with self.sf() as s:
            result = purge_auth_records(s, self.settings, self.now(), limit=limit)
            s.commit()
        return result


def purge_auth_records(session: Session, settings: Settings, now: datetime, *,
                       limit: int = CLEANUP_BATCH) -> dict:
    """Delete (in the caller's transaction, at most `limit` rows of each kind):

    * sessions that have been unusable for CLEANUP_GRACE: revoked, past their absolute expiry,
      or idle-expired. An active session matches none of these, whatever the timing.
    * throttle rows whose failure window ended and whose lockout (if any) ended at least
      CLEANUP_GRACE ago. Such a row no longer affects any login: the next failure would reset it.

    Safe to repeat; `more_remaining` says whether another pass has work left."""
    cutoff = now - CLEANUP_GRACE
    idle = timedelta(minutes=settings.session_idle_minutes)
    window = timedelta(minutes=settings.login_window_minutes)
    dead_session = or_(UserSession.revoked_at <= cutoff, UserSession.expires_at <= cutoff,
                       UserSession.last_seen_at <= cutoff - idle)
    stale_throttle = and_(LoginThrottle.window_started_at <= cutoff - window,
                          or_(LoginThrottle.locked_until.is_(None),
                              LoginThrottle.locked_until <= cutoff))

    ids = session.scalars(select(UserSession.id).where(dead_session)
                          .order_by(UserSession.id).limit(limit)).all()
    keys = session.scalars(select(LoginThrottle.key).where(stale_throttle)
                           .order_by(LoginThrottle.key).limit(limit)).all()
    sessions = throttles = 0
    if ids:  # re-checked in the DELETE itself, so nothing that became active is removed
        sessions = session.execute(delete(UserSession).where(UserSession.id.in_(ids), dead_session)
                                   .execution_options(synchronize_session=False)).rowcount
    if keys:
        throttles = session.execute(delete(LoginThrottle).where(LoginThrottle.key.in_(keys),
                                                                stale_throttle)
                                    .execution_options(synchronize_session=False)).rowcount
    return {"sessions_deleted": sessions, "throttle_rows_deleted": throttles,
            "more_remaining": len(ids) == limit or len(keys) == limit}
