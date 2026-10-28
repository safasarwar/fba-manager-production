"""Mutation guard: the single gate every account-changing operation must pass.

Mock mode: mutations are applied to the mock marketplace only (never Amazon) and are allowed.
Live mode: a mutation is allowed only when ALL of the following hold:
  1. LIVE_MUTATIONS_ENABLED=true
  2. LIVE_MUTATIONS_ACK equals the exact acknowledgement phrase
  3. the mutation's scope (pricing / ppc / listings / inventory) is in LIVE_MUTATION_SCOPES
In BOTH modes the account-health gate (app/health_gate.py) must also allow it.
"""

from __future__ import annotations

from app.config import LIVE_MUTATIONS_ACK_PHRASE, MUTATION_SCOPES, AppMode, Settings


class MutationBlocked(Exception):
    """Raised when a mutation is refused by configuration. Nothing was sent to Amazon."""

    def __init__(self, scope: str, reason: str):
        self.scope = scope
        self.reason = reason
        super().__init__(f"Mutation blocked (scope={scope}): {reason}")


def check_live_actor(settings: Settings, scope: str, *, role: str, mfa_verified: bool) -> None:
    """Who may change the live account: only an admin whose session passed two-factor auth.

    Two-factor authentication is not implemented yet, so no session is ever mfa_verified and
    live mutations remain impossible even if all three switches are set. Building TOTP (see
    docs/AUTH_PROPOSAL.md) is the deliberate step that unlocks them.
    """
    if settings.app_mode is AppMode.MOCK:
        return
    if role != "admin":
        raise MutationBlocked(scope, "only an admin may change the live account")
    if not mfa_verified:
        raise MutationBlocked(scope, "live account changes require two-factor authentication, "
                                     "which is not enabled for this session")


def check_mutation_allowed(settings: Settings, scope: str) -> None:
    if scope not in MUTATION_SCOPES:
        raise ValueError(f"Unknown mutation scope {scope!r}")
    if settings.app_mode is AppMode.MOCK:
        return
    if not settings.live_mutations_enabled:
        raise MutationBlocked(scope, "LIVE_MUTATIONS_ENABLED is false")
    if settings.live_mutations_ack != LIVE_MUTATIONS_ACK_PHRASE:
        raise MutationBlocked(scope, "LIVE_MUTATIONS_ACK does not match the required phrase")
    if scope not in settings.live_mutation_scope_set:
        raise MutationBlocked(scope, f"scope '{scope}' is not listed in LIVE_MUTATION_SCOPES")
