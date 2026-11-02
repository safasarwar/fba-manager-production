# Review: openapi-v1.json (checklist completed)

**File reviewed:** [openapi-v1.json](openapi-v1.json), SHA-256 `4c64cc691786c1931c9addbc56458c24b54ef36a48e5a19568775959f67e6c27`
**Source and date:** `https://mcp.agentcentral.to/v1/openapi.json`, retrieved 2026-10-30 14:24:51 UTC (see [SOURCES.md](SOURCES.md))
**Reviewer / date:** Claude Code, 2026-10-30. Read-only parse of the file; nothing was called.

**Legend:**
* **D** means documented (with the JSON pointer);
* **ND** means not documented;
* **C** means contradicts (the conflicting source is named).

Pointers use RFC 6901, where `~1` is `/`; e.g. `/paths/~1v1~1orders/get` is `GET /v1/orders`.

**Endpoints in scope (all `get`):**
* `/v1/account`, `/v1/freshness`;
* `/v1/catalog/listings`, `/v1/catalog/listing-registry`, `/v1/catalog/listing-state`, `/v1/catalog/variations`;
* `/v1/inventory/listing-offers`, `/v1/inventory/offer-listings`, `/v1/inventory/pricing-history`, `/v1/inventory`;
* `/v1/orders`, `/v1/order-items`, `/v1/sales/daily`, `/v1/sales/summary`;
* `/v1/ads/campaigns`, `/v1/ads/entity-state`;
* `/v1/action-history`, `/v1/finance/product-fee-estimates`.

## 1. Schema completeness

- **D: every endpoint in scope is present.** Every one has a 200 response referencing a named schema, e.g. `/paths/~1v1~1orders/get/responses/200` → `RestV1OrdersResponse`; listings → `RestV1CatalogListingsResponse`; FBA → `RestV1InventoryResponse`; ads → `RestV1AdsCampaignsResponse`.
- **D: request schemas.** Query parameters have types; `limit` (1–1000, default 100) and `offset` (0–10000, default 0) are on every list endpoint, and `sort_by` / `sort_order` have enumerations.
  - **ND:** date parameters are only `type: string` (no `format`); the format "YYYY-MM-DD" appears only in descriptions, e.g. `/paths/~1v1~1orders/get/parameters/4`.
- **D: success-response schemas exist, but are shallow:**
  * every body is `{data, meta}`, both required, `additionalProperties: false` (e.g. `/components/schemas/RestV1OrdersResponse`);
  * row objects allow additional properties (`additionalProperties: true`), except `RestV1OrderItemsResponse` and `RestV1ActionHistoryResponse` rows (`false`);
  * `listing-state` returns Amazon's raw listing parts as **untyped objects**: `listing_summaries`, `listing_issues` and `listing_offers` are `array<object, additionalProperties: true>` with no inner schema.
- **D: error schema.** `/components/responses/Error` → `/components/schemas/ErrorEnvelope`: `{error: {code (enum, 10 values), message, details[]}}`, with `error` / `code` / `message` required.
- **ND: field meanings.** Of **1,373** schema properties, **one** has a description (`/components/schemas/Success/properties/data`). No row field and no `ResponseMeta` field is described.
- **D: version.** `/openapi` = `3.1.0`, `/info/version` = `v1`, `ResponseMeta.version` const `v1`.
  - **C:** `/info/description` says "Beta: shapes may evolve within v1". The vendor's prose ("read fields by name, tolerate new ones") agrees, so adding fields is expected, while removal or renaming isn't ruled out.
- **ND:** `operationId` and `tags` on every operation.

## 2. Required fields

- **ND: row-level required fields.** Every row schema in scope has `required` absent, and **every field is nullable** (e.g. `["string","null"]`). The only exception is `/v1/freshness` `data` (`data_through`, `sources` required).
  - Consequence: the adapter must apply **its own** rule. A row without its key (SKU, ASIN, order id) is rejected as malformed, never mapped with blanks.
- **D: nullability.** Explicit via type unions; null vs absent isn't distinguished.
- **Units and formats:**
  * **D:** money is `number` with a separate currency field on offers, orders, items and fees (e.g. `listing_price` + `currency_code` in `RestV1InventoryOfferListingsResponse`);
  * **ND:** a currency for `price` in `RestV1CatalogListingsResponse` / `…ListingRegistryResponse`;
  * **D:** quantities are `number`, not integer, in `RestV1InventoryResponse`;
  * **D:** date-times have `format: date-time`; snapshot dates have `format: date`;
  * **ND:** `action-history.timestamp` and `freshness.data_through` (in `ResponseMeta`) are plain strings with no format.
- **Enumerations:**
  * **ND:** listing status, order status (`order_status` is a free string) and condition values;
  * **D:** Ads `states` (`ENABLED, PAUSED, ARCHIVED, PROPOSED`) as an entity-state filter.

## 3. Pagination and filtering

- **D: mechanism.** limit/offset on list endpoints. `/components/schemas/ResponseMeta/properties/pagination` lists `limit, offset, next_offset (int|null), more_rows_possible (bool), next_token (string|null), page_size, pages_fetched, max_pages`.
  - **ND:** `pagination` isn't required in `ResponseMeta`, and **none** of its fields are required. Their meaning (e.g. `more_rows_possible` vs `next_offset: null`) isn't described.
- **Limits:**
  * **D:** offset maximum **10,000** and limit maximum 1,000, so at most about 11,000 rows are reachable per query and sort order;
  * **D:** live list endpoints use Amazon tokens instead (`/v1/ads/entity-state`: `next_token`, `start_index` 0–100000, `max_results` 1–100);
  * **D:** `listing-state` takes 1–20 SKUs per call; `offer-listings` and `variations` take **one ASIN** per call.
- **ND:** ordering stability across pages; behaviour when data changes between pages.
- **Filters:**
  * **D:** names and enumerations;
  * **D: orders filter by a UTC `purchase_date` range only** (`/paths/~1v1~1orders/get/description`); **ND:** any last-updated filter or field;
  * **C: order default range.** The operation description says "defaults to the last 90 days"; its `start_date` parameter says "Defaults to ~30 days before end_date".
  * **ND:** `variations` `asin` isn't marked `required`, though its description requires an exact ASIN.
- **ND:** truncation behaviour, beyond `more_rows_possible`.

## 4. Errors and rate limits

- **D: error codes.** `ErrorEnvelope.error.code` enumerates `invalid_request, unauthorized, forbidden, domain_not_enabled, connection_required, not_found, rate_limited, quota_exceeded, upstream_unavailable, internal_error`. This matches the vendor's prose table.
- **D: documented HTTP responses per operation.** Across all 98 operations: 200 (98), 401 (97), 403 (96), 400 (95), 503 (29, the live reads).
  - **ND:** **429** (no operation documents it, although `rate_limited` / `quota_exceeded` exist), **500** and **404**.
  - **ND:** `/v1/account` documents only 200 and 401.
- **ND:** any response header (`Retry-After`, rate-limit headers): no response in the file declares `headers`.
- **D:** upstream failures surface as 503 `upstream_unavailable` on live reads (e.g. `/paths/~1v1~1catalog~1listing-state/get/description`).
- **ND:** which errors are safe to retry.

## 5. Authentication

- **D: scheme.** `/components/securitySchemes/bearerAuth`: HTTP bearer, "agentcentral API key: `Authorization: Bearer ac_live_...`"; global `/security` = `[{bearerAuth: []}]`, no per-operation override.
- **D:** 401 → `ErrorEnvelope` on every operation except `/v1/openapi.json`.
- **ND:** key rotation or revocation behaviour.

## 6. Permissions (must establish read-only)

- **D: REST is read-only.** All 98 operations are `get`; `/info/title` = "agentcentral read-only REST API"; `/info/description`: "no write endpoints".
- **Self-description:**
  * **D:** `/v1/account` → `RestV1AccountResponse.data` has `key_scope (string|null)`, `permissions (array<string>|null)`, `domains (array<string>|null)`;
  * **ND:** the **values** of `key_scope` and `permissions`: no enumeration, no description, no example;
  * the only permission string anywhere in the file is `agent_actions:read` (`/paths/~1v1~1action-history/get/description`);
  * domain names: `inventory`, `catalog`, `fulfillment`, `finance`, `ads` (from "Requires the '…' domain").
- **ND:** whether a key can also hold MCP write permissions, and how to tell from `/v1/account`.
- **Outcome: BLOCKER.** The spec gives no way to **confirm** that a key's effective permissions are read-only. Initialisation must stay fail-closed until the vendor documents the values (or the client captures `/v1/account` for a known read-only key and the vendor confirms what it means).

## 7. Timestamps and freshness

- **D: generated_at.** `ResponseMeta.generated_at` (required, date-time), **ND** in meaning. By its name it's the response generation time, i.e. retrieval time, **not** an Amazon observation time.
- **D (field) / ND (meaning):** `ResponseMeta.freshness.data_through` (string|null, no format); `/v1/freshness` per-source `data_through` (date) and `available` ("most recent date available", from the operation description).
- **D: per-row source times** (all **date** granularity, meaning **ND**):
  * `snapshot_date` (listings, FBA inventory, listing-offers, pricing-history, fees);
  * `active_snapshot_date`, `catalog_snapshot_date`, `quality_snapshot_date` (listing-registry);
  * `purchase_date` (date-time on orders, **date** on order-items).
- **D: Amazon-sourced times:**
  * `amazon_listing_last_updated_at` (date-time) on live `listing-state`, described in the operation text as the "Amazon-sourced last-updated timestamp", with the warning "Amazon may delay propagation";
  * `listing_last_updated_date` (date-time) on stored `listing-offers` ("Amazon last-modified date").
- **ND:** `freshness_refreshed_at`, `freshness_requested_at`, `freshness_state`, `freshness_request_state` (listing-offers): field names only.
- **ND: live reads have no row time.** `offer-listings` and `ads/entity-state` carry **no** per-row time.
- **Rule applied:**
  * no field is treated as an observation time;
  * `generated_at` is never used as freshness evidence;
  * **for S5a write verification there is no documented observation timestamp**, so verification stays impossible;
  * an Amazon last-updated time isn't an observation time, and using it would need the vendor's confirmation of its semantics.

## 8. Unsupported and limited capabilities

- **ND (unsupported): account health.** 0 matches in the whole file for account health, seller performance, ODR, policy violations or performance notifications. This matches the vendor's emailed statement (the email isn't on file yet). The adapter must report it as **unsupported**; the account-health gate stays closed for live writes.
- **MCP-only operations:** none needed for reads; every read in scope exists in REST.
- **Data limitations (D, from descriptions):**
  * listings are **active only**;
  * FBA inventory is the "latest snapshot";
  * orders "Do not use row counts as Amazon marketplace units sold";
  * ads `/v1/ads/campaigns` is **Sponsored Products only**, **aggregated over a date range** (no per-day dimension), with **no state or daily budget** (those are only on live `entity-state`);
  * FBA inventory has **no unfulfillable or researching quantity** (`RestV1InventoryResponse`).
- **Marketing claims not in the spec:** write read-back, idempotency, per-tool key scoping (MCP). The REST file can't confirm them.

## 9. Outcome

**Operations confirmed for a read-only adapter (schema-level):**
* `/v1/account`, `/v1/freshness`;
* `/v1/catalog/listings`, `/v1/catalog/listing-registry`, `/v1/catalog/variations`, `/v1/catalog/listing-state`;
* `/v1/inventory`, `/v1/inventory/listing-offers`, `/v1/inventory/offer-listings`, `/v1/inventory/pricing-history`;
* `/v1/orders`, `/v1/order-items`, `/v1/sales/daily`, `/v1/sales/summary`;
* `/v1/ads/campaigns` (+ `/sb-campaigns`, `/sd-campaigns`), `/v1/ads/entity-state`;
* `/v1/finance/product-fee-estimates`;
* `/v1/action-history` (needs `agent_actions:read`).

**Gaps that block the adapter:**
1. No documented way to verify that a key's effective permissions are read-only (section 6).

**Gaps that limit it (to be handled as unsupported or degraded):**
* No documented observation timestamps (section 7).
* No documented 429 or headers (section 4).
* Offset ≤ 10,000 (section 3).
* Orders by purchase date only (section 3).
* Untyped live listing parts (section 1).
* No row-level required fields (section 2).
* Ads performance has no daily dimension, state or budget (section 8).
* No unfulfillable quantity (section 8).
* Account health unsupported (section 8).
* Beta shapes (section 1).

**Matrix and gaps documents updated** with the exact file and location: yes ([../../AGENT_CENTRAL_CAPABILITY_MATRIX.md](../../AGENT_CENTRAL_CAPABILITY_MATRIX.md) §0, [../../AGENT_CENTRAL_GAPS.md](../../AGENT_CENTRAL_GAPS.md), [../../AGENT_CENTRAL_ADAPTER.md](../../AGENT_CENTRAL_ADAPTER.md) §8).
