# Agent Central: capability matrix

> **Evidence base, read this first.**
> * **What the sources are:** Agent Central's public web documentation, read once on 2026-10-28 during the vendor research, and nothing else.
>   * Each page was retrieved through a summarising fetch tool, so the evidence is **summaries of the vendor's pages, not verbatim text, schemas or tool definitions**.
>   * The pages: home, /docs, /docs/guide, /docs/rest-api, /docs/cli/writes, /docs/cli/cron, /docs/best-practices, /docs/quickstart/claude, /docs/reference, /docs/reference/inventory, /docs/reference/catalog, /docs/reference/fulfillment, /docs/reference/ads (partly), /security, /terms, /docs/pricing.
> * **Not available:**
>   * the OpenAPI document (`https://mcp.agentcentral.to/v1/openapi.json`);
>   * the MCP `tools/list` definitions (these need a key);
>   * /docs/reference/finance and /docs/cli/security (both failed to load);
>   * the last ~26,000 characters of /docs/reference/ads;
>   * the DPA and privacy pages.
> * **No vendor response is on file.** The due-diligence questions were sent; no answer is stored in this repository (checked on 2026-10-30).
> * **Nothing was re-fetched for this document, and no Agent Central or Amazon system was contacted.** Re-check every row against the current vendor documentation before relying on it.
> * **The REST specification is now on file** (2026-10-30, section 0 below). The MCP tool definitions and the vendor's written answers are still not in the repository. Rows in sections 1–4 are from prose summaries; section 0 is from the schema.

## 0. Verified against the REST specification (2026-10-30)

**Source:** [vendor/agent-central/openapi-v1.json](vendor/agent-central/openapi-v1.json).
* **Provenance:** the vendor's own OpenAPI 3.1.0 document, `info.title` "agentcentral read-only REST API", version v1. Fetched once without credentials; SHA-256 `4c64cc69…f67e6c27`; see [SOURCES.md](vendor/agent-central/SOURCES.md).
* **What the document guarantees:**
  * 98 paths, **all `GET`**: no write endpoint exists;
  * bearer-key authentication;
  * every response is `{data, meta}`;
  * every error is `ErrorEnvelope {error: {code, message, details}}` with the 10 documented codes.
* **What it warns:** "Beta: shapes may evolve within v1."
* **What the labels mean:** "Schema" below means the document defines the endpoint and its fields. Nothing has been called.

| Capability | Endpoint (schema) | Key fields (schema) | Source time in the schema | Limits / notes (schema) |
|---|---|---|---|---|
| Key, scope, permissions | `GET /v1/account` | `key_scope`, `permissions[]`, `domains[]`, `marketplace_id`, `seller_central{}`, `amazon_ads{}` | n/a | **Values of `key_scope` / `permissions` are not enumerated or described** |
| Data freshness | `GET /v1/freshness` | `sources[]{source, data_through (date), available, note}` | `data_through` = "most recent date available" per source | Sources listed: sales_and_traffic, fba_inventory, active_listings, sp_advertised_products, sp_search_terms, sb_search_terms |
| Listings | `GET /v1/catalog/listings`; `GET /v1/catalog/listing-registry` | sku, asin, item_name, price, quantity, fulfillment_channel (+ brand, product_type, bullets…) | `snapshot_date` (**date only**) | **Active listings only**; limit 1–1000, offset 0–10000 |
| Live listing state | `GET /v1/catalog/listing-state?skus=` (1–20) | raw listing summaries, issues, **offers**, fulfillment availability, relationships; `state_hash` | `amazon_listing_last_updated_at` (date-time, "Amazon-sourced last-updated timestamp") | "Live observation… Amazon may delay propagation"; 503 on throttling |
| Variations | `GET /v1/catalog/variations?asin=` (live) | parent/child ASIN, relationship_type, variation_theme, variation_attributes | none | One ASIN per call |
| Own prices (stored) | `GET /v1/inventory/listing-offers` | regular, list and sale price, status, currency | `listing_last_updated_date` (date-time, "Amazon last-modified"), `snapshot_date` (date), `freshness_refreshed_at`, `freshness_requested_at`, `freshness_state` | Field meanings beyond names are **not described** |
| Live offers incl. ours | `GET /v1/inventory/offer-listings?asin=` | seller_id, listing/landed price, `is_yours`, Buy Box flags | **none per row** | Consumes Seller Central quota; 503 on throttling |
| Price history | `GET /v1/inventory/pricing-history` (1–20 ASINs) | your_price, buy_box_price, win rates | `snapshot_date` (date) | Daily snapshots |
| FBA inventory | `GET /v1/inventory` | fulfillable, reserved, inbound working/shipped/receiving | `snapshot_date` (date) | "Latest FBA inventory snapshot" |
| Orders | `GET /v1/orders`; `GET /v1/order-items` | order_id, purchase_date, status, channel, totals; items with sku, qty, prices | purchase_date | **Filter by purchase-date range only** (no last-updated filter or field); default 90 days; no buyer address fields |
| Sales | `GET /v1/sales/daily`, `/summary`, `/velocity`, `/today` | units, ordered product sales, sessions | `date` | — |
| Ads performance | `GET /v1/ads/campaigns` (SP), `/sb-campaigns`, `/sd-campaigns`, `/keywords`, `/search-terms`, `/budget-pacing`, … | spend, sales, ACOS/ROAS, clicks… | date range | — |
| Live Ads entity state | `GET /v1/ads/entity-state` | state, bid, budget per entity | **none per row** | 503 on throttling |
| Fees | `GET /v1/finance/product-fee-estimates` | estimated referral and fulfilment fee per unit | `snapshot_date` | Report-backed snapshots |
| Vendor change log | `GET /v1/action-history` | timestamp, action_type, tool_used, old/new value, reason | `timestamp` (string, no format) | Needs permission `agent_actions:read` |
| **Account health** | **none** | — | — | **0 matches** in the whole document for account health, seller performance, ODR or policy violations |
| Rate limits | — | — | — | `rate_limited` / `quota_exceeded` codes exist, but **no operation documents a 429 response or any rate-limit header** |

The sections below are the earlier prose-based review; where they differ from section 0, section 0 (the schema) wins.

**Classification:**
* **Documented**: the vendor's tool or API documentation describes it (name, parameters or behaviour). Not tested by us.
* **Advertised**: a marketing or summary page claims it; the tool documentation doesn't describe it.
* **Not documented**: nothing in the evidence describes it either way.
* **Unsupported**: the documentation says it doesn't exist or is refused.

"Stored" means Agent Central's own synced copy; "live" means the vendor says the tool calls Amazon directly.

## 1. Read operations

| Capability | Classification | Tools / endpoints (vendor names) | What the evidence says | Gaps |
|---|---|---|---|---|
| Listings and listing status | **Documented** | `get_listing_registry`, `get_listing_quality`, `get_suppressed_listings`, `get_catalog_cleanup`, `get_product_details`, `get_variations`, `get_listing_restrictions` (live), `get_fba_eligibility` (live) | Registry covers **active listings only**; listing quality from **weekly** Listings Items snapshots; suppressed = FBA inventory on non-buyable listings | No response schemas; no per-record freshness field documented; inactive listings not covered by the registry |
| Current prices (own offer) | **Documented**, with freshness caveats | `get_listing_offers` (stored, **periodic** Listings Items snapshot), `refresh_listing_offer_observations` (queues an **async** refresh of 1–20 SKUs, "returns no live price"), `get_offer_listings` (live, by ASIN: current offers, prices, Buy Box), `get_buybox_status`, `get_competitive_pricing` (live without dates) | Own-price data is a snapshot unless refreshed. The refresh is asynchronous with no documented completion signal | **No documented observation timestamp** on any price result; refresh completion not documented; whether `get_offer_listings` identifies *our* offer is not documented |
| Inventory and stock | **Documented** | `get_fba_inventory` (stored snapshot), `get_inventory_health`, `get_days_of_cover`, `get_inventory_risk_triage`, `get_inventory_movements`, `get_inventory_by_fulfillment_center`, `get_inbound_shipments`, AWD tools | "Inventory: a snapshot, not a stream"; latest snapshot by default; `limit` 1–1000 | Snapshot age per record not documented (only a dashboard "last refresh") |
| Orders, filtering, pagination | **Documented** | `get_orders` (stored; filters `start_date`, `end_date`, `order_status`, `asin`, `fulfillment_channel`; default trailing 90 days; max 200 per page), `get_order_details`, `get_order_items` (max 500), `get_returns`, `get_reimbursements` | Guide: "Orders: no lag at the source"; pagination is `limit`/`offset` (Ads tools document `pagination.next_offset`) | **"Updated since" filtering not documented** (our sync uses last-updated windows); whether the dates are purchase or update dates not documented; offset paging under concurrent change not documented; buyer-data fields not documented |
| Account health and policy notifications | **Not documented** | None. The reference index lists no account-health, ODR, policy-violation or notification tool. `create_report` creates an SP-API report and `get_report` / `get_reports` return its **processing status** | **No report-download tool is documented**, so even an Account Health / Seller Performance report could be requested but not retrieved | **Hard gap:** the app's account-health gate has no Agent Central data source |
| Advertising performance and campaigns | **Documented** (reads) | 30 read tools, e.g. `get_campaign_performance`, `get_keyword_performance`, `get_search_terms`, `get_budget_pacing`, `get_campaign_snapshots`; 11 live tools incl. `get_sp_entities_live` (name only) | Daily refresh, 14-day attribution; `include_diagnostics=true` needed for freshness fields; `profile_id` scopes to one profile | Diagnostics field names not captured; live-tool parameters not captured |
| Fees and financial data | **Not documented** (page not loaded) | Finance: 5 tools (names unknown). Inventory: `get_fba_storage_fees` (documented) | Home page claims Finance coverage | Fee per unit, referral fees and settlements unknown. Unit cost is seller-supplied in any case |

## 2. Write operations

All documented write tools share a pattern: **preview by default (`confirm=false`)**, submit with `confirm=true` and an `idempotency_key`. **The REST API is read-only** ("calling a write method returns `not_found` (404)"), so writes go through MCP or the CLI only.

| Capability | Classification | Tools | What the evidence says | Gaps |
|---|---|---|---|---|
| Price updates | **Documented** | `update_price` (Catalog reference; Listings Items API) | `updates`, `confirm`, `idempotency_key`; consumer, sale, list (MSRP) and B2B prices; **max 25 SKUs per call**; "marketplace price bounds" only | Response schema, per-SKU result fields, read-back and status query not documented |
| Inventory updates | **Documented, but not for FBA** | `update_inventory_quantity` | "**Amazon-fulfilled channels rejected**"; seller-fulfilled only; max 25 SKUs | **Unsupported for this client's FBA stock.** FBA inbound tools exist (`create_fba_inbound_plan`, …), some **irreversible** or **chargeable**: out of scope |
| Listing updates | **Documented** | `update_listing` (patches, max 20 attributes), `create_listing`, `create_listing_offer`, `convert_listings_to_fba`, `assign_brand_story_asins` (disabled "until canary enables them") | Preview by default; `confirm`; `idempotency_key` (not listed for `create_listing_offer`) | Out of scope for the planned milestones |
| Advertising changes | **Documented for 4 tools; 59 by name only** | `update_keyword_bids`, `update_target_bids` (1–100 items, $0.02–$100), `update_campaign_budget` ($1–$10,000), `update_campaign_state` (ENABLED/PAUSED/PROPOSED; no ARCHIVED); 59 more listed by name only | Optional `reason`/`actor`; pre-read for the audit; a warning (not a block) above 500% change; the response returns old/new values | Read-back "not stated" for all four; guardrails of the other 59 not captured |

## 3. Safety contract of the write tools

These are the facts that matter for the S1–S3 protections. "CLI" means the CLI write-safety page, which describes the same server.

| Question | `update_price` | Ads writes (the 4 documented) | `update_inventory_quantity` / `update_listing` |
|---|---|---|---|
| Preview or confirmation step | **Documented**: preview by default; `confirm=true` submits. The preview returns counts, validation feedback and warnings (CLI) | **Documented** (same pattern) | **Documented** (same pattern) |
| Idempotency key supported | **Documented** (`idempotency_key` parameter; the CLI refuses to submit without one) | **Documented** | **Documented** |
| Idempotency record retention | **Not documented** | **Not documented** | **Not documented** |
| Same operation submitted twice | **Documented for the same key:** reuse returns `duplicate_blocked` (CLI exit 0, "no new write applied"). **A different key is not documented to be blocked** | Same ("reusing a key blocks duplicate submissions") | Same |
| Request timeout | **Partly documented** (CLI): a rerun with the same key "detects the earlier submission and avoids a second write". Whether the *first* attempt was applied, and how to find out, is **not documented** | Not documented | Not documented |
| Operation status query | **Not documented** for prices/listings/ads. (`get_fba_inbound_operation_status` exists for FBA inbound only; `get_action_history` is mentioned once, undefined) | **Not documented** | **Not documented** |
| Read-back available | **Advertised** ("changes are read back from Amazon to verify the new value", home page) but **not documented** in any tool description. App-side read-back options are snapshot (`get_listing_offers`), async refresh, or live by ASIN (`get_offer_listings`) | **Advertised** only; `get_sp_entities_live` exists by name | Not documented |
| Read-back carries a genuine provider timestamp | **Not documented** for any price result | Ads: freshness fields exist behind `include_diagnostics=true` (names not captured) | Not documented |
| Result semantics | Results report requested / **accepted** / failed / previewed counts; `partial` exists (CLI). Listings Items changes are asynchronous at Amazon, so "accepted" is not "applied" (our inference; the vendor doesn't say either way) | Old/new values in the response | `partial` possible on batches |
| Separate read and write credentials | **Documented**: keys can be read-only or change-enabled; OAuth-created keys are read-only; rotate/revoke from the dashboard | same | same |
| Permissions restricted per operation | **Advertised/partly documented**: keys "limited to chosen areas or tools"; inventory quantity writes need explicitly scoped tools. Server-side enforcement is documented for REST (`domain_not_enabled`, `forbidden`); for MCP it's **not documented** (the CLI `--read-only` is "not a security boundary") | same | same |
| Guardrails | "Marketplace price bounds" only: **not business limits** | $0.02–$100 bids, $1–$10,000 budgets, warning above 500% | 25 SKUs; 20 listing attributes |

**What an idempotency key does and doesn't give.** By the vendor's own description it stops a second submission *with the same key*. That doesn't make execution exactly-once: an unrecorded first attempt is still of unknown outcome, the key's retention is undocumented, and a different key is a new write.

## 4. Platform facts relevant to integration

* **Rate limits:** 120 requests/minute and 7,200/hour per key (guide); REST shares the same quota; 429 codes `rate_limited` / `quota_exceeded`.
* **REST:**
  * base `https://mcp.agentcentral.to/v1`, bearer key, server-side only;
  * responses `{data, meta}`, errors `{error: {code, message, details}}` with stable codes;
  * "read fields by name and tolerate new ones".
* **MCP:** `https://mcp.agentcentral.to/mcp`, bearer key, or a signed connector URL for Claude connectors.
* **Freshness:**
  * the sync cadence is Agent Central's;
  * Ads metrics refresh daily (14-day attribution);
  * Business Reports lag about 72 h;
  * inventory and own offers are snapshots;
  * listing quality refreshes weekly;
  * live tools take 200–800 ms.
* **Terms (last updated 2026-08-14):**
  * "You are responsible for the actions your AI agent takes";
  * service "as is", **no SLA**;
  * liability capped at 12 months' fees;
  * you must be authorised for every account you connect;
  * agency/contractor use isn't explicitly addressed.
* **Security page:**
  * Amazon tokens encrypted before storage;
  * every submitted change logged with old and new values (dashboard Activity tab; **export not documented**);
  * claims SP-API and Ads API approval;
  * no certification, retention period or sub-processors stated.
