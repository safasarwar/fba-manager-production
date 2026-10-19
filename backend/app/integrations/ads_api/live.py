"""Live Amazon Advertising API client - NOT YET IMPLEMENTED (Phase 5).

Validates that credentials exist, then refuses every call with LiveIntegrationNotImplemented.

Planned implementation (Phase 5):
  * LWA token exchange, Amazon-Advertising-API-ClientId + Scope (profile id) headers
  * Sponsored Products v3 campaigns / ad groups / keywords / targets
  * Async reporting API v3 (request -> poll -> download gzip) for daily campaign metrics
  * Budget / bid / state changes behind the 'ppc' mutation scope, verified by read-back
"""

from __future__ import annotations

from datetime import date

from app.config import Settings
from app.integrations.base import (
    CampaignDTO,
    CampaignMetricDTO,
    IntegrationNotConfigured,
    LiveIntegrationNotImplemented,
)

REQUIRED = {
    "ADS_API_CLIENT_ID": "ads_api_client_id",
    "ADS_API_CLIENT_SECRET": "ads_api_client_secret",
    "ADS_API_REFRESH_TOKEN": "ads_api_refresh_token",
    "ADS_API_PROFILE_ID": "ads_api_profile_id",
}


class LiveAdvertisingApi:
    is_mock = False

    def __init__(self, settings: Settings):
        missing = [env for env, attr in REQUIRED.items() if getattr(settings, attr) is None]
        if missing:
            raise IntegrationNotConfigured(
                f"Ads API live mode requires environment variables: {', '.join(missing)}"
            )
        self._settings = settings

    def _not_implemented(self, operation: str):
        raise LiveIntegrationNotImplemented(
            f"Ads API live operation '{operation}' is not implemented yet (Phase 5). "
            "No data was fetched and nothing was changed."
        )

    def list_campaigns(self) -> list[CampaignDTO]:
        self._not_implemented("list_campaigns")

    def get_campaign_metrics(self, start: date, end: date) -> list[CampaignMetricDTO]:
        self._not_implemented("get_campaign_metrics")
