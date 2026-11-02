"""Selects mock or live clients from APP_MODE (and, in live mode, AMAZON_PROVIDER). There is
deliberately no live->mock fallback, and no fallback from one provider to another."""

from __future__ import annotations

from sqlalchemy.orm import sessionmaker

from app.config import AppMode, Settings
from app.integrations.ads_api.live import LiveAdvertisingApi
from app.integrations.ads_api.mock import MockAdvertisingApi
from app.integrations.base import (
    AdvertisingApi,
    IntegrationNotConfigured,
    LiveIntegrationNotImplemented,
    MutationResult,
    SellingPartnerApi,
)
from app.integrations.sp_api.live import LiveSellingPartnerApi
from app.integrations.sp_api.mock import MockSellingPartnerApi
from app.mutation_gate import require_mutation_permitted


class ClientFactory:
    def __init__(self, settings: Settings, session_factory: sessionmaker | None = None):
        self.settings = settings
        self.session_factory = session_factory  # holds the shared SP-API rate-limit state
        self._reader = None
        self._ac_reader = None

    def agent_central_reader(self):
        """Live, read-only Agent Central reader (AMAZON_PROVIDER=agent_central). Its first data
        request in this process runs the start-up key check (fail closed). Rate limits are shared
        with every other process using the same database."""
        if not self.settings.uses_agent_central:
            raise RuntimeError("agent_central_reader() needs APP_MODE=live and "
                               "AMAZON_PROVIDER=agent_central")
        if self._ac_reader is None:
            from app.integrations.agent_central.http import build_agent_central_http_client
            from app.integrations.agent_central.reader import AgentCentralReader
            from app.integrations.sp_api.http import SharedRateLimiter
            if self.session_factory is None:  # never fall back to a per-process limiter
                raise IntegrationNotConfigured(
                    "The Agent Central client needs the database for its shared rate limits")
            limiter = SharedRateLimiter(self.session_factory, scope="agent_central")
            self._ac_reader = AgentCentralReader(
                build_agent_central_http_client(self.settings, limiter=limiter), self.settings)
        return self._ac_reader

    def sp_api_reader(self):
        """Live, read-only paged SP-API reader. There is no mock reader: mock mode keeps using
        sp_api(). Its rate limits are shared with every other process using the same database."""
        if self.settings.app_mode is AppMode.MOCK:
            raise RuntimeError("sp_api_reader() is live-only; mock mode must not use it")
        if self.settings.uses_agent_central:
            raise RuntimeError("sp_api_reader() is not used with AMAZON_PROVIDER=agent_central")
        if self._reader is None:
            from app.integrations.sp_api.http import SharedRateLimiter, build_sp_api_http_client
            from app.integrations.sp_api.reader import SpApiReader
            if self.session_factory is None:  # never fall back to a per-process limiter
                raise IntegrationNotConfigured(
                    "The SP-API client needs the database for its shared rate limits")
            limiter = SharedRateLimiter(self.session_factory)
            self._reader = SpApiReader(build_sp_api_http_client(self.settings, limiter=limiter),
                                       self.settings)
        return self._reader

    def sp_api(self) -> SellingPartnerApi:
        if self.settings.app_mode is AppMode.MOCK:
            client = MockSellingPartnerApi(self.settings.mock_seed, self.settings.mock_state_path)
        elif self.settings.uses_agent_central:
            from app.integrations.agent_central.reader import AgentCentralSellingPartnerApi
            client = AgentCentralSellingPartnerApi(self.agent_central_reader())  # read-only
        else:
            client = LiveSellingPartnerApi(self.settings)  # raises IntegrationNotConfigured
        return GuardedSellingPartnerApi(client, self.settings, self.session_factory)

    def ads_api(self) -> AdvertisingApi:
        # Read-only contract: AdvertisingApi has no mutating method (enforced by a test). Adding
        # one requires a guarded wrapper like GuardedSellingPartnerApi below.
        if self.settings.app_mode is AppMode.MOCK:
            return MockAdvertisingApi(self.settings.mock_seed)
        if self.settings.uses_agent_central:
            from app.integrations.agent_central.reader import AgentCentralAdvertisingApi
            return AgentCentralAdvertisingApi()
        return LiveAdvertisingApi(self.settings)


class GuardedSellingPartnerApi:
    """The SP-API client as the app hands it out: reads pass straight through; every write
    (MUTATING_METHODS) first passes app/mutation_gate.py - emergency stop, mutation switches,
    account-health gate - itself, so no caller can reach the marketplace without them. Nothing
    is sent when any of them refuses."""

    def __init__(self, client: SellingPartnerApi, settings: Settings,
                 session_factory: sessionmaker | None):
        self._client = client
        self._settings = settings
        self._session_factory = session_factory
        self.is_mock = client.is_mock

    def __getattr__(self, name):
        return getattr(self._client, name)

    def update_price(self, sku: str, new_price: float, **kwargs) -> MutationResult:
        require_mutation_permitted(self._session_factory, self._settings, "pricing")
        if not callable(getattr(self._client, "update_price", None)):  # a read-only provider
            raise LiveIntegrationNotImplemented(
                "The configured provider is read-only: it has no price write. Nothing was sent.")
        return self._client.update_price(sku, new_price, **kwargs)
