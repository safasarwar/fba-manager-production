"""Selects mock or live clients from APP_MODE. There is deliberately no live->mock fallback."""

from __future__ import annotations

from app.config import AppMode, Settings
from app.integrations.ads_api.live import LiveAdvertisingApi
from app.integrations.ads_api.mock import MockAdvertisingApi
from app.integrations.base import AdvertisingApi, SellingPartnerApi
from app.integrations.sp_api.live import LiveSellingPartnerApi
from app.integrations.sp_api.mock import MockSellingPartnerApi


class ClientFactory:
    def __init__(self, settings: Settings):
        self.settings = settings

    def sp_api(self) -> SellingPartnerApi:
        if self.settings.app_mode is AppMode.MOCK:
            return MockSellingPartnerApi(self.settings.mock_seed, self.settings.mock_state_path)
        return LiveSellingPartnerApi(self.settings)  # raises IntegrationNotConfigured if needed

    def ads_api(self) -> AdvertisingApi:
        if self.settings.app_mode is AppMode.MOCK:
            return MockAdvertisingApi(self.settings.mock_seed)
        return LiveAdvertisingApi(self.settings)
