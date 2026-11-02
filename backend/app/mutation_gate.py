"""The single enforcement point for marketplace mutations.

Every application-controlled write calls require_mutation_permitted() IMMEDIATELY before it is
sent - whoever started it (API route, CLI, scheduled job, a future MCP writer):
  * the integration wrapper (GuardedSellingPartnerApi in app/integrations/factory.py) calls it
    in every client method that changes the account, so no caller can skip it;
  * the price-change workflow (services/pricing.py) also calls it as its last step before the
    integration call, so it holds even for a client that was not built by the factory.
An operation that sends several mutations calls it again before each one.

All three must allow it: live-mutation switches (app/safety.py), account-health gate
(app/health_gate.py), emergency stop (app/emergency_stop.py). The first refusal raises
MutationBlocked (the reason reported is that check's) and nothing is sent. Each check fails
closed when its state cannot be read.
"""

from __future__ import annotations

from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.emergency_stop import require_not_stopped
from app.health_gate import HealthGateResult, require_healthy
from app.safety import check_mutation_allowed


def require_mutation_permitted(session_factory: sessionmaker | None, settings: Settings,
                               scope: str) -> HealthGateResult:
    check_mutation_allowed(settings, scope)
    gate = require_healthy(session_factory, settings, scope)
    require_not_stopped(session_factory, scope)
    return gate
