"""Live Amazon Selling Partner API client - NOT YET IMPLEMENTED (Phase 2).

Validates that credentials exist, then refuses every call with LiveIntegrationNotImplemented.
It never returns placeholder data and never reports a write as successful.

Planned implementation (Phase 2):
  * LWA token exchange (refresh_token -> access_token, cached until expiry)
  * Regional endpoint from SP_API_REGION (na -> https://sellingpartnerapi-na.amazon.com)
  * Per-operation rate limiting honoring x-amzn-RateLimit-Limit, 429 -> TransientIntegrationError
  * Orders v0, FBA Inventory v1, Product Pricing, Listings Items 2021-08-01, Reports API
  * Writes (Listings Items PATCH for price) return MutationResult(confirmed=...) only from the
    API's ACCEPTED/processing status; final state verified by a follow-up read.
"""

from __future__ import annotations

from datetime import datetime

from app.config import Settings
from app.integrations.base import (
    AccountHealthDTO,
    CatalogItem,
    IntegrationNotConfigured,
    InventoryDTO,
    LiveIntegrationNotImplemented,
    MutationResult,
    OrderDTO,
    PriceQuoteDTO,
)

REQUIRED = {
    "SP_API_LWA_CLIENT_ID": "sp_api_lwa_client_id",
    "SP_API_LWA_CLIENT_SECRET": "sp_api_lwa_client_secret",
    "SP_API_REFRESH_TOKEN": "sp_api_refresh_token",
}


class LiveSellingPartnerApi:
    is_mock = False
    # Not built: no idempotency or preview contract exists, so live mode refuses its writes
    # even before the not-implemented error (services/pricing.py).
    supports_idempotency = False
    supports_preview = False

    def __init__(self, settings: Settings):
        missing = [env for env, attr in REQUIRED.items() if getattr(settings, attr) is None]
        if missing:
            raise IntegrationNotConfigured(
                f"SP-API live mode requires environment variables: {', '.join(missing)}"
            )
        self._settings = settings

    def _not_implemented(self, operation: str):
        raise LiveIntegrationNotImplemented(
            f"SP-API live operation '{operation}' is not implemented yet (Phase 2). "
            "No data was fetched and nothing was changed."
        )

    def list_catalog(self) -> list[CatalogItem]:
        self._not_implemented("list_catalog")

    def list_orders(self, since: datetime, until: datetime) -> list[OrderDTO]:
        self._not_implemented("list_orders")

    def get_inventory(self) -> list[InventoryDTO]:
        self._not_implemented("get_inventory")

    def get_pricing(self, skus: list[str]) -> list[PriceQuoteDTO]:
        self._not_implemented("get_pricing")

    def get_account_health(self) -> AccountHealthDTO:
        self._not_implemented("get_account_health")

    def update_price(self, sku: str, new_price: float, *,
                     idempotency_key: str | None = None) -> MutationResult:
        self._not_implemented("update_price")
