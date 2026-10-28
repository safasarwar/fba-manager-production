"""Selects mock or live clients from APP_MODE. There is deliberately no live->mock fallback."""

from __future__ import annotations

from sqlalchemy.orm import sessionmaker

from app.config import AppMode, Settings
from app.health_gate import require_healthy
from app.integrations.ads_api.live import LiveAdvertisingApi
from app.integrations.ads_api.mock import MockAdvertisingApi
from app.integrations.base import (
    AdvertisingApi,
    IntegrationNotConfigured,
    MutationResult,
    SellingPartnerApi,
)
from app.integrations.sp_api.live import LiveSellingPartnerApi
from app.integrations.sp_api.mock import MockSellingPartnerApi
from app.safety import check_mutation_allowed


class ClientFactory:
    def __init__(self, settings: Settings, session_factory: sessionmaker | None = None):
        self.settings = settings
        self.session_factory = session_factory  # holds the shared SP-API rate-limit state
        self._reader = None

    def sp_api_reader(self):
        """Live, read-only paged SP-API reader. There is no mock reader: mock mode keeps using
        sp_api(). Its rate limits are shared with every other process using the same database."""
        if self.settings.app_mode is AppMode.MOCK:
            raise RuntimeError("sp_api_reader() is live-only; mock mode must not use it")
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
        else:
            client = LiveSellingPartnerApi(self.settings)  # raises IntegrationNotConfigured
        return GuardedSellingPartnerApi(client, self.settings, self.session_factory)

    def ads_api(self) -> AdvertisingApi:
        if self.settings.app_mode is AppMode.MOCK:
            return MockAdvertisingApi(self.settings.mock_seed)
        return LiveAdvertisingApi(self.settings)


class GuardedSellingPartnerApi:
    """The SP-API client as the app hands it out: reads pass straight through; every write
    re-checks the mutation switches and the account-health gate itself, so no caller can reach
    the marketplace without them (app/health_gate.py). Nothing is sent when either refuses."""

    def __init__(self, client: SellingPartnerApi, settings: Settings,
                 session_factory: sessionmaker | None):
        self._client = client
        self._settings = settings
        self._session_factory = session_factory
        self.is_mock = client.is_mock

    def __getattr__(self, name):
        return getattr(self._client, name)

    def update_price(self, sku: str, new_price: float) -> MutationResult:
        check_mutation_allowed(self._settings, "pricing")
        require_healthy(self._session_factory, self._settings, "pricing")
        return self._client.update_price(sku, new_price)
