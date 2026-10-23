"""First-start accounts from host secrets (BOOTSTRAP_ADMIN_* / BOOTSTRAP_VIEWER_*).

* Creates a user only if that username does not exist yet. An existing account is never
  modified, so a restart or redeploy can't silently reset a password or role.
* Passwords come only from the host's secret store; there are no defaults in code. They are
  never logged. The usual password policy applies, and startup fails if it isn't met.
* After the first successful start the secrets can (and should) be removed from the host.
"""

from __future__ import annotations

import logging

from sqlalchemy import select

from app.auth.service import AuthService
from app.config import Settings
from app.models import User

log = logging.getLogger("fba.auth")


def bootstrap_users(auth: AuthService, settings: Settings) -> list[str]:
    created = []
    for role in ("admin", "viewer"):
        username = getattr(settings, f"bootstrap_{role}_username")
        password = getattr(settings, f"bootstrap_{role}_password")
        if not username:
            continue
        name = auth.normalise(username)
        with auth.sf() as s:
            exists = s.scalar(select(User.id).where(User.username == name)) is not None
        if exists:
            log.info("bootstrap: user '%s' already exists; left unchanged", name)
            continue
        auth.create_user(name, password.get_secret_value(), role, actor="bootstrap")
        log.info("bootstrap: created %s user '%s'", role, name)
        created.append(name)
    return created
