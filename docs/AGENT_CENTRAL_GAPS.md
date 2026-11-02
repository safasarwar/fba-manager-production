# Agent Central: gaps, adapter fit and recommendation

Evidence: [AGENT_CENTRAL_CAPABILITY_MATRIX.md](AGENT_CENTRAL_CAPABILITY_MATRIX.md). That's the vendor's public documentation as summarised on 2026-10-28, with no vendor response on file and nothing tested. The adapter design it builds on is [AGENT_CENTRAL_ADAPTER.md](AGENT_CENTRAL_ADAPTER.md).

## S5d Phase 2: adapter updated to the corrected contract (2026-10-31)

* **What was done:**
  * the key check is rebuilt on `tool_access`;
  * D1–D3 are approved and implemented;
  * the key is re-checked on every sync;
  * `Retry-After` is handled with bounds and jitter;
  * multi-page reads are flagged as possibly incomplete;
  * the status page and dashboard show the key check as not checked yet / passed / refused.
* **Tested locally only:** against fakes built from the 2026-10-31 OpenAPI. A real key has never been checked.
* **Still open:** items 1, 3–8 below. Item 2 (decisions D1–D3) is resolved.

## S5d Phase 1: account contract corrected; adapter update planned (2026-10-31)

* **What happened:** the vendor corrected `/v1/account`. The refreshed public document `vendor/agent-central/openapi-v1-2026-10-31.json` (SHA-256 `528639f3…9293e7df0`) documents `tool_access`, which is how a client can tell that a key allows no Amazon writes.
* **What changed in the document:** only `/v1/account` and its schema; nothing else.
* **Records:** the diff is in [vendor/agent-central/CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md](vendor/agent-central/CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md); the implementation plan is [AGENT_CENTRAL_ADAPTER.md §8.6](AGENT_CENTRAL_ADAPTER.md).
* **No code was changed.** The adapter still uses the old contract and still refuses every key (fail closed), now for the wrong reason, because it doesn't read `tool_access` yet.

**Resolved, or partly resolved, since Phase 2.1:**
* **Read-only evidence (former blocker 1):**
  * *Verified in the OpenAPI:* `tool_access.amazon_writes_enabled` (boolean) and `enabled_write_tools` (array); `key_scope` is coverage, not access; `permissions` are special capabilities, and an empty list proves nothing.
  * *Remaining:* a **code change** (plan P2/P3) and a **live check** of the real key.
* **`generated_at`:** a UTC response time, not an observation time.
  * *Source:* the vendor's statement only.
  * *Code:* already handled; it's never used as freshness.
* **429 handling:** `Retry-After`, `X-RateLimit-Limit` and `X-RateLimit-Remaining`; a burst of 120/min per key, shared with MCP.
  * *Source:* the vendor's statement only; the OpenAPI still documents no 429 and no headers.
  * *Code:* plan P4.
* **Paging:** **not snapshot-stable**, per the vendor. This confirms a limitation: skipped rows stay undetectable. Plan P6.

**Still open:**
1. **The vendor's written responses aren't on file:** neither the email of 2026-10-29 nor the response confirming the `/v1/account` correction. Their content is known only from the owner's summaries.
2. **Decisions D1–D3** (AGENT_CENTRAL_ADAPTER.md §8.6.3) need approval before the code change:
   * no state-side-effect tools;
   * `brand` scope refused;
   * `fba_inbound:write` refused.
3. **The `enabled_state_side_effect_tools` names aren't enumerated**, and whether they consume Amazon quota is unknown.
4. **Whether MCP enforces the key configuration server-side for every tool:** not documented.
5. **Timestamps (VEN-04 residual):**
   * the meaning of `freshness.data_through`;
   * the time-zone basis of `snapshot_date` (the new `reporting_time_zone` field may answer it, but its relation to `snapshot_date` is undocumented);
   * the values of `freshness_state`, `freshness_request_state` and `offer_data_source`.
6. **Rate-limit details:** the units of the `X-RateLimit-*` values, and how long `quota_exceeded` lasts if no `Retry-After` is sent.
7. **Unchanged from Phase 2.1:**
   * the `order_status` / `sales_channel` vocabularies and the basis of the order date filters;
   * `item_price_amount`;
   * several inventory rows per SKU;
   * account health unsupported.
8. **Gate A still has client-side items:**
   * written authorisation;
   * cost confirmation;
   * the credential procedure;
   * ≥ 2 GB free disk;
   * code-version pinning.

   **Gate A has not passed.**

## S5b Phase 2: read-only adapter implemented locally (2026-10-30)

* **What exists:** the read-only REST adapter, its sync jobs and its tests. Details are in [AGENT_CENTRAL_ADAPTER.md §8.5](AGENT_CENTRAL_ADAPTER.md).
* **What was not done:** it has been tested against **local fakes only**; it has never contacted Agent Central or Amazon, and no key was used.
* **Fakes prove spec conformance, not compatibility.** The fakes follow `openapi-v1.json`, which a test checks. Passing tests show the adapter matches the reviewed document, not that it works with the live service.
* **What it can do today: nothing live.** Its start-up key check refuses every key, because no read-only key scope is vendor-documented (blocker 1 below), so no Agent Central sync can run. That is the intended fail-closed state.

**Remaining vendor-dependent blockers and questions:**
1. **Blocking:** the documented `/v1/account` values of `key_scope` and `permissions` that mean read-only. Only those may be added to `ACCEPTED_KEY_SCOPES` / `ACCEPTED_PERMISSIONS` in `app/integrations/agent_central/reader.py`.
2. The meaning of `generated_at`, `freshness.data_through` and the `freshness_*` fields, and whether any read has an Amazon observation time. Until then, write verification is unavailable and source dates come only from `snapshot_date`.
3. 429 behaviour: whether `Retry-After` or other headers are sent, and how long `quota_exceeded` lasts. We block for `AGENT_CENTRAL_QUOTA_BLOCK_SECONDS` (default 15 minutes, our choice).
4. The `order_status` and `sales_channel` value vocabularies; the unit-vs-line meaning of `item_price_amount`; which default range `/v1/orders` uses (we always send both dates); and whether its dates are UTC or the marketplace's reporting day (both phrasings appear).
   * `AGENT_CENTRAL_AMAZON_SALES_CHANNEL` (default `Amazon.com`) is an assumption. Orders from any other channel are counted per value in the sync result and raise the `agent_central:orders_excluded` alert.
   * An undocumented status rejects the order: the run is suspect and the reason names the value.
5. Whether `/v1/inventory` can return several rows per SKU (several conditions); today that's treated as suspect.
6. Whether offset paging is stable while data changes (duplicates are caught; omissions can't be detected).
7. Account health: unsupported, so live writes stay impossible regardless of this adapter.
8. The vendor email (`vendor-response-2026-10-29.md`) is still not on file.

**Still mock-only or not built for Agent Central:**
* PPC campaigns and metrics;
* size variations;
* listing issues and suppression detail (the live listing-state parts are untyped);
* brand;
* fees in the product table (fee estimates are readable, but no column exists without a migration);
* the vendor's action history;
* every write.

## S5b Phase 1: REST specification obtained and validated (2026-10-30)

* **What was obtained:** `vendor/agent-central/openapi-v1.json`, the vendor's OpenAPI 3.1.0 document, fetched once and unauthenticated with the owner's authorisation, saved unmodified (SHA-256 `4c64cc691786c1931c9addbc56458c24b54ef36a48e5a19568775959f67e6c27`). The endpoint inventory is in the capability matrix, section 0.
* **Item 1 of the missing-material table below is resolved.** The rest is updated here.

**Confirmed by the schema:**
* REST v1 has no write endpoints: 98 paths, all GET.
* Bearer-key authentication.
* A uniform `{data, meta}` envelope with `meta.pagination` (`limit`, `offset`, `next_offset`, `more_rows_possible`, `next_token`) and `meta.freshness`.
* A fixed set of 10 error codes.
* Listings, live listing state, variations, own and live offers, FBA inventory, orders and order items, sales, Ads performance, live Ads entity state, fee estimates, and the vendor's own change log (`/v1/action-history`, permission `agent_actions:read`) are all present.
* **No account-health endpoint**, which matches the vendor's emailed statement that Seller Performance account health is unsupported (the email itself isn't on file).

**Remaining blockers for the read-only adapter (from the schema itself):**
1. **Read-only can't yet be verified by a client.** `/v1/account` returns `key_scope` and `permissions[]`, but their values are neither enumerated nor described. Until the vendor documents the value(s) that mean read-only, the adapter can't establish read-only and must fail closed. *Needed: vendor documentation or answer, or a captured `/v1/account` response from a read-only key made by the client (credentials never shared).*
2. **Timestamp meaning is undocumented.** `meta.generated_at` (response generation, effectively retrieval time) and `freshness.data_through` (a string, no format) have no descriptions. Most data rows carry only a `snapshot_date` (a **date**). The only Amazon-sourced times in the schema are `amazon_listing_last_updated_at` (live listing state) and `listing_last_updated_date` (stored listing offers). The live offers and live Ads entity state carry **no** per-row time. For display, dates can be shown as such. For S5a verification there is still **no documented observation timestamp**, so verification of writes stays impossible.
3. **No 429 response or rate-limit header is documented** on any operation, although `rate_limited` / `quota_exceeded` codes exist. Retry handling would rest on the error code alone.
4. **Pagination limits:** offset at most 10,000 with up to 1,000 rows per page; stable ordering isn't documented.
5. **Orders filter by purchase-date range only**, with no last-updated filter or field. The current order sync (by last-updated window) can't be reproduced; status changes would need periodic re-reads of a recent window.
6. **Beta:** "shapes may evolve within v1". Validation must reject a missing required field while tolerating additional ones.
7. **Account health stays unsupported**, so live writes stay impossible (the gate stays closed), independent of the adapter.

**Not needed for a read-only adapter:** the MCP tool definitions (REST covers every read we use). They stay required before any write work.

**Vendor email vs schema:**

| Claim in the email | Status |
|---|---|
| REST `/v1` is read-only | **Consistent with the schema** (all GET; title "read-only REST API") |
| MCP/CLI writes with configurable permissions | **Not verifiable from this file** (REST only) |
| Live price and Ads changes use Amazon read-back | **Not verifiable.** The schema offers live reads that could serve as read-back (listing state, live offers, Ads entity state), but describes no write verification |
| Seller Performance account health unsupported | **Consistent** (no such endpoint) |

The email itself should be saved in the intake folder for the record.

### Full contract review (2026-10-30)

* **Where it is:** the completed checklist with JSON-pointer evidence is [vendor/agent-central/REVIEW-openapi-v1-2026-10-30.md](vendor/agent-central/REVIEW-openapi-v1-2026-10-30.md). The endpoint-to-dashboard mapping, the design corrections and the test plan are in [AGENT_CENTRAL_ADAPTER.md §8](AGENT_CENTRAL_ADAPTER.md#8-s5b-contract-review-mapping-design-corrections-test-plan-2026-10-30).
* **New findings beyond Phase 1:**
  * no row schema marks any field required, and every field is nullable;
  * only 1 of 1,373 schema properties has a description;
  * live listing parts are untyped objects;
  * `ads/campaigns` has no date dimension, state or budget;
  * FBA inventory has no unfulfillable quantity;
  * fee estimates give the referral fee as an amount, not a percentage;
  * `/v1/orders` contradicts itself on its default range (90 vs ~30 days);
  * `/v1/account` documents only 401.
* **Still blocking the adapter:** only the read-only key check (Phase 1 blocker 1). The rest limit what it can show. The vendor email (`vendor-response-2026-10-29.md`) isn't in the intake folder yet.

## S5b status: blocked, specifications not available (checked 2026-10-30)

*(Superseded in part by Phase 1 above: item 1 of the table is resolved.)*

* **No adapter code was written.** S5b (the read-only adapter) requires the vendor's actual specifications.
* **What a search of the whole repository found:** no OpenAPI or Swagger document, no MCP tool definitions (`tools/list` output or `inputSchema`), no vendor response and no downloaded vendor documentation. The only Agent Central material is this repository's own summaries: this file, the capability matrix and the adapter design.
* **Why the summaries can't stand in:** they come from summarised page fetches (see the matrix), not specifications, so they can't support schema validation, pagination handling or timestamp semantics.

**Missing source material, needed before any adapter code:**

| # | Material | Needed for | How it can be obtained, without anyone sharing a credential with Claude |
|---|---|---|---|
| 1 | The REST OpenAPI document `https://mcp.agentcentral.to/v1/openapi.json`. The vendor publishes this URL; whether it needs a key is unknown | Every REST read: endpoint paths, methods, parameters, response schemas, the `meta` object, pagination fields, error bodies | The owner downloads it and saves it as `docs/vendor/agent-central/openapi-v1.json` with the retrieval date, **or** explicitly authorises one fetch of that public URL |
| 2 | MCP `tools/list` output (names, `inputSchema`, any output schema) for the read tools: `get_listing_registry`, `get_listing_offers`, `get_offer_listings`, `get_fba_inventory`, `get_orders`, `get_order_items`, `get_order_details`, `get_campaign_performance`, `get_keyword_performance`, and `get_account_info` if it exists | Any read only available over MCP; confirming parameter names and limits | Needs an Agent Central API key, so the **client** (account owner) would create a read-only key and run the listing themselves, saving only the output (no key) to `docs/vendor/agent-central/mcp-tools-<date>.json` |
| 3 | How the client can **verify that a key is read-only** (an endpoint or field reporting a key's permissions, or documented `forbidden` behaviour for write tools on a read-only key) | Requirement: fail closed unless read-only can be established | Vendor documentation or answer (question 4) |
| 4 | Timestamp and freshness fields per read (e.g. under `include_diagnostics=true` or in `meta`) and their meaning: provider observation time vs. sync time | Preserving provider timestamps; never inferring freshness from retrieval time | The OpenAPI document (1) plus the vendor's answer (question 9) |
| 5 | Pagination contract for REST (`limit`/`offset` ranges, a `next_offset` or total, ordering stability) | Correct, complete paging | The OpenAPI document (1) |
| 6 | Rate-limit response details (`Retry-After` or similar headers on 429) | Bounded retries and the shared limiter | The OpenAPI document (1) or vendor answer (question 6 of the sent email) |
| 7 | Any account-health source (report download path, or a documented health endpoint) | The account-health gate. Currently **not documented**, so the adapter would report it as unsupported | Vendor answer (question 1) |
| 8 | `/docs/reference/finance` and `/docs/cli/security` (both failed to load), and the rest of `/docs/reference/ads` | Fees, and server-side scope enforcement | Re-reading those pages, which needs authorisation to contact the site |
| 9 | The vendor's answers to the open questions below | Items 3, 4, 6 and 7 | Await the reply to the email already sent; **no further contact made** |

Once items 1 and 2 are in the repository (as files, never credentials), S5b can proceed against them, with fakes generated from those exact schemas. Vendor material goes in the intake folder [vendor/agent-central/](vendor/agent-central/README.md) and is reviewed with its [checklist](vendor/agent-central/REVIEW_CHECKLIST.md) before use.

## Recommendation

**Suitable only for read-only integration, and only after reviewing the OpenAPI document. Not suitable for live writes without additional vendor capabilities or answers.**

* **Reads:** the documented tools cover listings, own prices (snapshots), FBA inventory, orders and Ads performance. That is enough for a read-only adapter behind the existing read contract, once the REST schemas (OpenAPI) have been reviewed and a read-only trial is authorised.
* **Writes are blocked by three hard gaps, before any vendor question:**
  1. **No account-health source.** No tool exists, and a report can be requested but no download is documented. The app's health gate therefore stays closed in live mode, and **no live write can pass it**. That is correct behaviour, not something to work around.
  2. **No documented way to establish the outcome of a write.** There's no status query by operation or idempotency key, and no tool documents read-back (only the home page claims it). The only fresh price read is live by ASIN, with **no documented observation timestamp**. Under S2 an uncertain price change would then need manual resolution every time.
  3. **"Accepted" isn't "applied".** The tools report `accepted` counts for an asynchronous Amazon change. The current price workflow treats a confirmed answer as applied, so it would need the change described below.

## Fit of the existing adapter

| Protection | Holds with Agent Central? | Why |
|---|---|---|
| Emergency stop | **Yes** | Checked locally immediately before the send (`app/mutation_gate.py`). The vendor adds a stronger hard stop: revoking the write key ("the old key and its Connector URL stop working") |
| Operation intent records | **Yes** | Created and committed locally before any call. The provider isn't involved |
| Fencing and compare-and-set | **Yes, locally; no provider fence** | The claim, fences and compare-and-set transitions are local. Agent Central documents no fencing token. Its idempotency key only blocks a *repeat of the same key*. The residual stays as documented in S3: a delayed request past the last check can still land |
| Account-health gate | **Holds, and blocks all writes** | No provider data: the gate stays "missing", so nothing is sent |
| Audit records | **Yes** | Ours are authoritative. The vendor's Activity log is a second record, but its export isn't documented, so reconciling the two is manual |
| Price limits (floor/ceiling, per change, 24 h) | **Yes** | Enforced locally before the intent. The vendor only applies "marketplace price bounds" |
| Uncertain outcomes | **Yes, conservatively** | Any error after the send began becomes `uncertain`, and **nothing is resent**: never with the same key, never with a new one. A vendor `duplicate_blocked` answer would also have to be recorded as uncertain (an earlier submission exists, its result unknown) |
| Reconciliation | **Only partly** | S2 requires a read-back observed *after* the submission (`PriceQuoteDTO.observed_at`). No Agent Central price result documents such a timestamp, so `_read_back` would correctly treat every result as ambiguous. Until a timestamp is confirmed, only manual resolution would be possible |

## Interface changes the provider contract would require

**Status after S5a (provider-independent, local fakes and the mock only):**
* **Built:** items 1–5 (idempotency key, preview contract, typed results, verification of every successful-looking answer, and requiring a provider observation timestamp).
* **Not built:** item 6 (Agent Central error mapping), together with the adapter itself. It waits for the vendor's schemas.

The original list:

1. **An idempotency key on the write call.** For example `update_price(sku, new_price, *, idempotency_key)`, with our `operation_id` (32 hex characters) as the key; it fits the documented 8–128 characters. Never reuse it for another operation.
2. **Preview before submit.** A `preview()` call (`confirm=false`) that must return the same SKU, the same before-value and no blocking warnings before `submit()` (`confirm=true`, same key). Its result is recorded on the operation.
3. **A richer result than `MutationResult.confirmed`:** `accepted` / `rejected` / `partial` / `duplicate_blocked` / `unknown`. Mapped as follows:
   * `accepted`: **unconfirmed pending verification**, never applied directly;
   * `duplicate_blocked`: uncertain;
   * `partial`: impossible for us, since we send one SKU per call, so treat it as uncertain;
   * `rejected` / validation error: failed (nothing changed).
4. **Verify confirmed operations too.** With a provider whose "accepted" means queued at Amazon, `confirmed → applied` must become `confirmed → verified` by read-back (or a manual resolution). That's a change to the S2 flow, gated per provider.
5. **A provider-supplied observation time on read-backs** (`observed_at`), taken from the vendor's response, never our clock. If it can't be had, the provider is read-only for us.
6. **Agent Central errors mapped to our classes** (see the adapter design §2.5). `upstream_unavailable` *during a write* means `uncertain`, not failed.

There are no other interface changes: the provider-neutral read and write contracts in the adapter design otherwise fit.

## Must be demonstrated before any live write is considered

Each in a trial **authorised by the account owner**, with a read-only key first, then a write key restricted to `update_price` only, and the vendor's answers in writing:

1. **An account-health source:** a retrievable Account Health / Seller Performance report (or another documented source), current enough for the 12-hour gate.
2. **Server-side key scoping over MCP:** a read-only key refused on `update_price`; a write key limited to `update_price` refused on every other write tool.
3. **Preview fidelity:** a preview's before-value equals the live price, and validation errors are returned without a write.
4. **Idempotency:** retention period, scope (per key / per account), and that a repeated key returns the original outcome, not just "blocked".
5. **Outcome determination after a timeout:** a documented way to ask "did the submission with key K apply?"
6. **Read-back with a genuine provider timestamp:** a price read that shows our offer's current price and when it was observed at Amazon.
7. **The asynchronous semantics:** what `accepted` means, how long until the price is live, and how a later Amazon rejection is reported.
8. **Revocation as a hard stop:** revoking the write key makes the next write fail with `unauthorized`.
9. **Audit export,** or at least an API for `get_action_history`, so our records can be reconciled with theirs.
10. **Contract and legal:** written acceptance of a contractor operating the client's account, the DPA and retention terms, and an acknowledgement that there is no SLA.

## Questions still open (no vendor response is on file)

The due-diligence email was sent; nothing has been received or stored. These are the questions whose answers decide the items above. Items 1–6 were in the sent email; 7–12 arise from this review.

1. Account health: can `GET_V2_SELLER_PERFORMANCE_REPORT` (or an equivalent) be requested **and downloaded**? How fresh is it?
2. Write verification: is the home page's "read back from Amazon" claim implemented? Where is the verified value returned, and how is a later mismatch reported?
3. Idempotency: retention, scope, and what a repeated key returns (the original outcome, or only `duplicate_blocked`).
4. Key scoping: how granular per tool, and is it enforced server-side for **MCP** (REST is documented)?
5. Security and compliance: certifications, DPA and sub-processors, retention and deletion, incident timelines, **audit/Activity export**, uptime and status page.
6. Contractor operation of a client-owned account under the terms.
7. Is there an operation-status query for price and listing writes (by idempotency key or result id)?
8. What does `accepted` mean for `update_price`: queued at Amazon (Listings Items asynchronous processing) or applied? How long until live?
9. Which price-read result carries an **observation timestamp from Amazon**, and what's the field? Does `get_offer_listings` identify the seller's own offer?
10. What does `get_action_history` return (fields, filters), and is it available over REST?
11. Is `idempotency_key` required by the server for `confirm=true` on `update_price` (as documented for `create_mcf_order`), or only by the CLI?
12. What are the Finance tools (5), and is there a fee-per-unit or settlement source?
13. The OpenAPI document and `tools/list` schemas for `update_price`, `get_listing_offers`, `get_offer_listings`, `get_orders` and `get_fba_inventory`. These can be reviewed without sending anything, but `tools/list` needs a key, so it needs the owner's authorisation.

## Discrepancies to resolve

| Marketing or summary page | Tool documentation |
|---|---|
| "Changes are read back from Amazon to verify the new value" | Read-back "not stated" for every documented write tool |
| "Runs once even if retried" | Only same-key duplicate blocking is described; retention undocumented |
| Finance coverage | Finance reference not available (failed to load); 5 tools, unnamed |
| Keys "limited to chosen areas or tools" | Granularity and MCP-side enforcement undocumented; REST errors suggest server enforcement |
