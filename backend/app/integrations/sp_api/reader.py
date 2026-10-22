"""Typed, read-only page fetchers for the live SP-API (one call = one page).

Paging decisions (checkpoints, restarts, atomic snapshots) belong to the jobs in
app/jobs/live_sp_api.py; this class only builds documented requests and validates responses.
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.config import Settings
from app.integrations.base import IntegrationNotConfigured
from app.integrations.sp_api.http import SpApiHttpClient
from app.integrations.sp_api.mapping import (
    InventoryRecord,
    ListingRecord,
    MappedPage,
    OrderRecord,
    parse_inventory_page,
    parse_listings_page,
    parse_orders_page,
)

LISTINGS_PAGE_SIZE = 20          # documented maximum
ORDERS_PAGE_SIZE = 100           # documented maximum
# Never BUYER / RECIPIENT (also refused by the HTTP core).
ORDERS_INCLUDED_DATA = "FULFILLMENT,PROCEEDS"
LISTINGS_INCLUDED_DATA = "summaries,issues,offers,relationships,attributes"


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class SpApiReader:
    def __init__(self, http: SpApiHttpClient, settings: Settings):
        if not settings.sp_api_seller_id:
            raise IntegrationNotConfigured(
                "SP-API live mode requires SP_API_SELLER_ID (the seller's Merchant Token)")
        self.http = http
        self.marketplace_id = settings.sp_api_marketplace_id
        self.seller_id = settings.sp_api_seller_id

    def listings_page(self, page_token: str | None) -> MappedPage[ListingRecord]:
        params = {"marketplaceIds": self.marketplace_id, "includedData": LISTINGS_INCLUDED_DATA,
                  "pageSize": LISTINGS_PAGE_SIZE, "issueLocale": "en_US"}
        if page_token:
            params["pageToken"] = page_token
        resp = self.http.get("searchListingsItems",
                             f"/listings/2021-08-01/items/{self.seller_id}", params)
        page = parse_listings_page(resp.data, marketplace_id=self.marketplace_id)
        total = resp.data.get("numberOfResults")
        page.total_reported = total if isinstance(total, int) and total >= 0 else None
        return page

    def orders_page(self, updated_after: datetime, updated_before: datetime,
                    page_token: str | None) -> MappedPage[OrderRecord]:
        # ASSUMPTION: the same filters are re-sent with paginationToken (docs say only that
        # includedData may change between pages).
        params = {"marketplaceIds": self.marketplace_id, "lastUpdatedAfter": _iso(updated_after),
                  "lastUpdatedBefore": _iso(updated_before), "includedData": ORDERS_INCLUDED_DATA,
                  "maxResultsPerPage": ORDERS_PAGE_SIZE}
        if page_token:
            params["paginationToken"] = page_token
        resp = self.http.get("searchOrders", "/orders/2026-01-01/orders", params)
        return parse_orders_page(resp.data, marketplace_id=self.marketplace_id)

    def inventory_page(self, next_token: str | None) -> MappedPage[InventoryRecord]:
        params = {"granularityType": "Marketplace", "granularityId": self.marketplace_id,
                  "marketplaceIds": self.marketplace_id, "details": "true"}
        if next_token:
            params["nextToken"] = next_token
        resp = self.http.get("getInventorySummaries", "/fba/inventory/v1/summaries", params)
        return parse_inventory_page(resp.data)
