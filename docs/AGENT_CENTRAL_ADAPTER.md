# Agent Central adapter: design, capability matrix and safety review

> **Status: design only. Nothing here is built, connected or verified.** No Agent Central or Amazon
> call has been made. Agent Central behaviour is quoted from its public documentation, which was
> read during earlier research but not fetched again for this document, and is a **vendor claim**
> until it is verified against a real account with the owner's authorization. The vendor
> due-diligence questions were sent and **no answer has been received yet**.
>
> **S5b (read-only adapter) is blocked:** the repository holds no OpenAPI document or MCP tool definitions, so no adapter code exists. The missing material is listed in [AGENT_CENTRAL_GAPS.md](AGENT_CENTRAL_GAPS.md#s5b-status-blocked-specifications-not-available-checked-2026-10-30). The read contract in §2.2 and the error mapping in §2.5 remain a design, to be checked against those specifications.
>
> **Superseded in part by the S4 review:**
> * [AGENT_CENTRAL_CAPABILITY_MATRIX.md](AGENT_CENTRAL_CAPABILITY_MATRIX.md) is the current per-capability classification.
> * [AGENT_CENTRAL_GAPS.md](AGENT_CENTRAL_GAPS.md) holds the recommendation (read-only only) and the interface changes the provider contract requires. Most importantly, the vendor's `accepted` result must be treated as *unconfirmed pending read-back*, never as applied.

Labels:
* **[code]** means this repository, as of `06be1cb` plus the uncommitted Milestone 9.1 work.
* **[vendor]** means Agent Central's documentation.
* **[MCP spec]** means the public Model Context Protocol specification.
* **[confirm]** means it needs written vendor confirmation, or a schema we haven't seen, before it is built.

Agreed architecture (hybrid):
* Agent Central is the prospective Amazon access layer.
* This application keeps orchestration, rules, scheduling, audit, alerts, the dashboard, safety and recovery.
* Claude analyses data and proposes changes. It never executes writes.
* The custom SP-API code stays in the repository, dormant, and isn't expanded.

## 1. Where the provider boundary already is [code]

| Consumer | What it depends on | Notes |
|---|---|---|
| Live jobs `live_sync_catalog`, `live_sync_orders`, `live_sync_inventory` (`app/jobs/live_sp_api.py`) | `ClientFactory.sp_api_reader()`, which has 3 page methods: `listings_page(token)`, `orders_page(after, before, token)`, `inventory_page(token)` | Each returns `MappedPage[ListingRecord / OrderRecord / InventoryRecord]` with `records`, `rejected`, `warnings`, an **opaque** `next_token` and `total_reported`. The jobs own checkpoints, restarts, token-loop detection, atomic snapshots and cancellation |
| Mock jobs, `sync_pricing`, `check_account_health`, `sync_ppc` | `SellingPartnerApi` / `AdvertisingApi` Protocols (`app/integrations/base.py`), returning DTOs | Live versions raise `LiveIntegrationNotImplemented` |
| Price changes (`app/services/pricing.py`) | `GuardedSellingPartnerApi.update_price`, which returns `MutationResult(confirmed, request_id, message, is_mock)` | The wrapper re-checks the mutation switches and the health gate on every write |
| Health gate (`app/health_gate.py`) | `AccountHealthSnapshot` rows plus the run history of `check_account_health` | It reads only the local database and never calls a provider |

**Conclusion:** the business logic already depends only on these contracts. Agent Central can be
added as another implementation of the same contracts. The jobs, the rules, the gate and the
dashboard don't need rewriting.

## 2. Proposed provider-neutral interface

### 2.1 Provider selection
* **New setting** `AMAZON_PROVIDER = sp_api | agent_central`, used only when `APP_MODE=live`.
* **Mock mode** ignores it and keeps today's mock clients, so mock behaviour and the existing tests
  are unchanged.
* **Mock-locked image:** the mock lock also refuses any `AGENT_CENTRAL_*` variable, as it already
  does for `SP_API_*` and `ADS_API_*`.
* **No fallback:** a provider that isn't configured or doesn't support an operation raises
  `IntegrationNotConfigured` or `LiveIntegrationNotImplemented`. There's no fallback to another
  provider and never to mock data. This matches the existing "no live→mock fallback" rule.

### 2.2 Read contract (formalises what the live jobs already use)

```python
class MarketplaceReader(Protocol):                    # app/integrations/contracts.py (new)
    provider: str                                     # "sp_api" / "agent_central"
    def listings_page(self, token: str | None) -> MappedPage[ListingRecord]: ...
    def orders_page(self, updated_after: datetime, updated_before: datetime,
                    token: str | None) -> MappedPage[OrderRecord]: ...
    def inventory_page(self, token: str | None) -> MappedPage[InventoryRecord]: ...
    def price_quotes(self, skus: list[str]) -> SourcedResult[list[PriceQuoteDTO]]: ...
    def account_health(self) -> SourcedResult[AccountHealthDTO]: ...

class AdvertisingReader(Protocol):
    def campaigns(self) -> SourcedResult[list[CampaignDTO]]: ...
    def campaign_metrics(self, start: date, end: date) -> SourcedResult[list[CampaignMetricDTO]]: ...
```

**`SpApiReader` already satisfies the three page methods.** The others raise
`LiveIntegrationNotImplemented` until they're built.

**Additions to `MappedPage` and the new `SourcedResult`:**
* `source_as_of: datetime | None` is when the provider's own copy of the data was last refreshed from
  Amazon. It's `None` when the provider doesn't say.
* `provider: str` and `provider_request_id: str | None` are kept for diagnosis.
* Both are needed because Agent Central serves data **synced on its own schedule** [vendor]. Our
  `captured_at` (when *we* read it) is therefore not the age of the data (§2.6).

### 2.3 Write contract

```python
class MarketplaceWriter(Protocol):
    def preview(self, intent: WriteIntent) -> WritePreview: ...      # no change at Amazon
    def submit(self, intent: WriteIntent, preview: WritePreview) -> WriteOutcome: ...
    def read_back(self, intent: WriteIntent) -> ObservedState: ...   # actual current value(s)

@dataclass(frozen=True)
class WriteIntent:
    intent_id: str          # our pre-action audit row id; also the provider idempotency key
    scope: str              # pricing / ppc (listings, inventory: not planned)
    kind: str               # set_price / set_bid / set_budget / set_state
    entity: str             # SKU, keyword id, campaign id
    expected_before: dict   # what our rules validated against
    target: dict            # e.g. {"price": "19.99"} (Decimal as string)

WriteOutcome.status: accepted | partial | rejected | unknown   # unknown = transport failed mid-call
```

* **Only the `GuardedWriter` wrapper can reach a writer.** It generalises today's
  `GuardedSellingPartnerApi` and runs these checks in order:
  1. the emergency stop;
  2. `check_mutation_allowed(scope)`;
  3. `require_healthy`;
  4. the tool allowlist (§2.8).
* Then it calls the writer. Callers never hold the raw writer.
* **`MutationResult` stays** for the existing price workflow, which maps
  `WriteOutcome` → `MutationResult(confirmed=status == "accepted")`.
* **"Accepted" is not "applied":** only `read_back` can mark a change *verified* (§4).

### 2.4 Agent Central transports
* **Reads go over REST.**
  * Base URL `https://mcp.agentcentral.to/v1`, `Authorization: Bearer <key>`, called server-side only [vendor].
  * Responses are `{data, meta}`; errors are `{error: {code, message, details}}` with stable codes [vendor].
  * Fields must be read by name, tolerating new fields, as the vendor's v1 guarantee advises [vendor].
  * Endpoints and query parameters are defined only in `https://mcp.agentcentral.to/v1/openapi.json`, which **we haven't retrieved** [confirm].
  * Only `/v1/account` and `/v1/skus/performance` are named in the prose docs. **No endpoint is mapped
    in this document until the OpenAPI document is reviewed.**
* **Writes go over MCP, and only after separate approval.**
  * The REST API is read-only: write methods return 404 [vendor].
  * Writes use MCP JSON-RPC 2.0 over HTTP at `https://mcp.agentcentral.to/mcp` with a bearer key
    [vendor], via the standard `initialize` → `tools/list` → `tools/call` methods [MCP spec].
  * Documented write behaviour: preview by default (`confirm=false`); execute only with
    `confirm=true` plus an `idempotency_key`; optional `reason` / `actor` labels [vendor].
  * **Argument and result schemas are taken from `tools/list` at startup, never hand-written.**
    The client pins a hash of each allowlisted tool's input schema. If a tool is missing or its
    schema hash differs from the reviewed one, that tool is disabled and an alert is raised, so it
    fails closed.
  * **No MCP SDK dependency is required.** A small JSON-RPC client over the existing `httpx` is
    enough, and adding a library would need approval.
* **Claude** gets its own read-only key through the MCP connector, for analysis. It writes proposals
  into our approval queue and never calls write tools.

### 2.5 Timeouts, retries, rate limits, error normalisation
* **Time limits:** a per-request timeout (default 30 s, as for SP-API) and a total wait budget per
  call, like `sp_api_max_wait_seconds`.
* **Retries are for reads only**, bounded (max 4), with exponential backoff and jitter, and honour
  `Retry-After` if it's sent [confirm].
* **A write is never retried automatically.** A transport failure during `submit` makes the outcome
  `unknown`. The result is then established by reconciliation (§4), never by sending again, even
  with the same idempotency key, because its retention window is unknown [confirm].
* **Shared rate limiting:**
  * The vendor limits are 120 requests/min and 7,200/hour per key [vendor].
  * The limiter reuses the database-backed `SharedRateLimiter` pattern with an `agent_central:<key-role>` bucket, so the API server, scheduler and CLI share one budget.
  * A 429 blocks that bucket for every process.

**Error mapping, from the documented codes [vendor] to existing exception classes:**

| Agent Central code | HTTP | Mapped to | Effect |
|---|---|---|---|
| `rate_limited`, `quota_exceeded` | 429 | `TransientIntegrationError` (reads only) | Shared-limiter backoff; the job retries next interval |
| `upstream_unavailable` | 503 | `TransientIntegrationError` (reads) / outcome `unknown` (writes) | Amazon failed or throttled a live read |
| `internal_error` | 500 | Same as 503 | — |
| `unauthorized` | 401 | `PermanentIntegrationError` + alert | Key wrong, revoked or rotated: stop that provider |
| `forbidden`, `domain_not_enabled` | 403 | `PermanentIntegrationError` | The key isn't allowed this data. **Expected** for the read key on write tools |
| `connection_required` | 403 | `IntegrationNotConfigured` + alert | Amazon connection missing or expired at Agent Central |
| `invalid_request` | 400 | `PermanentIntegrationError` | A bug on our side; never retried |
| `not_found` | 404 | `PermanentIntegrationError` | Includes any write attempted over REST |
| Anything unparseable | — | `SuspectDataError` | The run becomes `suspect`, as for SP-API today |

Error messages are logged through the existing redaction. Response bodies are never logged in
full, and bearer keys never appear.

### 2.6 Freshness and source timestamps
* **Every stored snapshot carries both timestamps:**
  * `captured_at` (ours);
  * `source_as_of` (the provider's last refresh from Amazon), stored in a new nullable column on
    the inventory, price, account-health and PPC snapshot tables.
* **Freshness rules use the older of the two.** When `source_as_of` is unknown, the data counts as
  *not fresh enough* for anything that gates a write; reads for display are labelled "source time
  unknown".
* **Where `source_as_of` comes from:**
  * the REST `meta` object, or per-marketplace refresh times [confirm whether either is exposed];
  * the dashboard shows per-marketplace refresh times [vendor], but that isn't machine-readable as
    far as documented.
* **Documented cadences [vendor]:**
  * Ads metrics refresh daily, with a 14-day attribution window;
  * Business Reports lag 48–72 h;
  * inventory and listing offers are snapshots;
  * listing quality refreshes weekly.
* The health gate's 12 h limit and price decisions therefore need `source_as_of` per record, not just
  per run.

### 2.7 Pagination, partial results, asynchronous operations
* **Paging:** REST paging uses `limit` / `offset` [vendor: `invalid_request` mentions
  "out-of-range limit/offset"].
  * The Agent Central reader encodes the offset in the opaque `next_token`. The existing jobs' checkpointing, restart and token-loop checks work unchanged.
  * Offset paging isn't stable while the provider's data changes. The reader therefore checks
    `total` (if returned) for consistency across pages, de-duplicates by key and marks the run
    `suspect` when the counts disagree. Inventory and catalog snapshots stay atomic: all pages or
    nothing, as today.
* **Partial results:** a page with unmappable records yields `rejected` entries (existing
  `RejectedRecord` / `require_clean`), so a partial page never silently passes as complete.
  * A batch write that returns `partial` [vendor: up to 25 prices per call] is recorded per item.
  * **Our first write milestone sends one entity per call**, so partial batches can't occur.
* **Asynchronous operations:**
  * `refresh_listing_offer_observations` [vendor] is asynchronous;
  * report creation via `create_report` is asynchronous, and **no download tool is documented**.
  * Both are modelled as *request → poll with deadline → read*, recorded in `SyncState`-style rows,
    so a restart resumes polling instead of requesting again.

### 2.8 Credentials, key separation, tool restrictions
* **Two keys, never in source control or logs:**

  | Setting | Holder | Permission requested at Agent Central |
  |---|---|---|
  | `AGENT_CENTRAL_READ_KEY` | Backend reads and Claude's connector (separate keys are better) | Read-only [vendor: keys can be read-only] |
  | `AGENT_CENTRAL_WRITE_KEY` | Backend writer only | Only the allowlisted write tools [vendor: keys can be "limited to chosen areas or tools"; granularity to confirm] |

* **Handling of the keys:**
  * Both are `SecretStr` and listed in the redaction set.
  * They're refused by the mock lock and never returned by `/api/status`; only "configured: yes/no"
    is shown.
  * Planned storage is the encrypted credential store (Milestone 9.2, not built). Until then they come from platform
    secrets (`fly secrets`).
* **Two independent allowlists:**
  1. **Ours, in code:** a frozen map `{scope → allowed tool names}`. The first write milestone uses
     pricing → `update_price` only. Ads tools are added only in their own later milestone.
  2. **Agent Central's key restriction.** If our allowlist and the key's restriction disagree, the
     stricter one wins.
* **Fail-closed:**
  * an unknown tool, a schema-hash change, a missing key, the read key used for a write, or a
    write key that can also read other domains (if detectable) each disable writes and raise an alert;
  * reads keep working.

### 2.9 Compatibility with mock mode and tests
* **Mock mode stays as it is:** today's `MockSellingPartnerApi` / `MockAdvertisingApi` are untouched,
  and the 600+ existing tests keep running against them.
* **The Agent Central reader and writer are tested against a local fake** (an `httpx.MockTransport`
  REST fake and a fake MCP JSON-RPC server). Its responses are **built from the reviewed OpenAPI
  document and `tools/list` output**, not invented, so the fixtures are blocked until those are
  available [confirm].
* **Contract tests run against every implementation** (mock, SP-API fixtures, Agent Central fakes):
  same records, opaque tokens, `rejected` handling, error mapping.
* **Live checks are opt-in only:** a read-only CLI check analogous to `sp-api-check`, never run
  without the account owner's authorization.

## 3. Capability and gap matrix

Columns:
* **Existing:** what this repository has [code].
* **Agent Central:** the documented tool or endpoint [vendor]. Exact argument and response schemas
  all need [confirm].

| Capability | Existing (code) | Agent Central | Permission | Freshness needed | R / W | Verification | Blockers |
|---|---|---|---|---|---|---|---|
| **Account health** | Mock DTO via `check_account_health`. Live raises not-implemented. Gate needs a snapshot ≤ 12 h old | **None documented.** `create_report` may request `GET_V2_SELLER_PERFORMANCE_REPORT`; **no download path documented** | Read key; Amazon's Selling Partner Insights role [confirm] | ≤ 12 h by source time (app rule) | R | Compare one snapshot with Seller Central's Account Health page | **Hard blocker for every live write.** Vendor answer, or a narrow own SP-API health read, or MFA-attested health (weakest) |
| **Listings (read)** | Live `searchListingsItems` reader, fixture-tested only; mock catalog | `get_listing_registry`, `get_product_details`, `get_variations`, `get_suppressed_listings`, `get_listing_quality` (weekly) | Read key | Daily for the catalog; suppressions sooner | R | SKU counts and statuses match Seller Central | OpenAPI/tool schemas; variation mapping |
| **Listings (write)** | Scope `listings` exists; **no workflow** | `update_listing`, `create_listing`, … | — | — | W | — | **Out of scope** (not planned) |
| **Inventory (read)** | Live `getInventorySummaries` reader, fixture-tested; replenishment rules | `get_fba_inventory` (snapshot), `get_inventory_health`, `get_days_of_cover` | Read key | Snapshot age shown; reorder alerts tolerate ~1 day | R | Fulfillable/inbound match Seller Central per SKU | Schemas; snapshot cadence [confirm] |
| **Inventory (write)** | None | `update_inventory_quantity` (**seller-fulfilled only**); FBA inbound tools (some irreversible or chargeable) | — | — | W | — | **Excluded:** FBA restocking stays a human workflow |
| **Orders** | Live `searchOrders` reader with windowed checkpoints, fixture-tested; mock orders | `get_orders`, `get_order_details`, `get_order_items`, `get_returns` | Read key | ≤ 1 h for velocity; daily is acceptable for reports | R | Order count and totals for a closed day match Seller Central | "Updated since" filtering and stable paging [confirm]; personal-data fields must be dropped as today |
| **Pricing (read)** | Mock quotes; live **not implemented** | `get_listing_offers` (snapshot), `refresh_listing_offer_observations` (async), `get_buybox_status`, `get_competitive_pricing`, `get_offer_listings` (live) | Read key | Current price ≤ minutes **before** a write (live tool), else snapshot | R | Own price matches the live offer | Async refresh semantics; which tool is live vs snapshot per field |
| **Pricing (write)** | Full guarded workflow: floor/ceiling, max %, 24 h cumulative %, margin, per-SKU claim, health gate, compare-and-set, audit. Live **not implemented**; live also needs MFA (not built) | MCP `update_price` (≤ 25 SKUs, preview, `confirm`, `idempotency_key`) | Write key limited to `update_price` | Pre-read price live; health ≤ 12 h | W | Read back via a live offer read; mismatch → freeze | Health source; read-back tool; idempotency window; MFA; emergency stop; intent audit (§5) |
| **Advertising (read)** | Mock campaigns/metrics; live **not implemented**; ACoS alert | `get_campaign_performance`, `get_keyword_performance`, `get_search_terms`, `get_budget_pacing` | Read key | Daily metrics (14-day attribution: recent days are provisional) | R | Spend for a closed day matches the Ads console | Schemas; attribution handling |
| **Advertising (write)** | **None** (no bid/budget workflow, no caps) | `update_keyword_bids`, `update_target_bids`, `update_campaign_budget`, `update_campaign_state` (63 write tools in total) | Write key limited to the chosen tools | Live entity state before a write | W | Read back via `get_sp_entities_live` [vendor-listed; confirm] | Caps and spend limits don't exist (§5); vendor bounds ($0.02–$100 bids, $1–$10,000 budgets) are **not** business limits |
| **Fees / profit** | `unit_cost`, `fba_fee`, `referral_fee_pct` per product; margin check | Finance reference (5 tools) **not loaded** in research | Read key | Weekly | R | Fee per unit matches a settlement | Finance schemas [confirm]. Unit cost is seller-supplied, not from Amazon |
| **Scheduling** | Supervised scheduler (M9.1): singleton, job locks, idempotency keys, recovery. **Not verified in a container** | CLI cron exists; **not used** (no dependence on a terminal or Claude) | — | — | — | Container/Fly checks in DEPLOYMENT.md | Docker/Fly run |
| **Alerts** | Alerts table, webhook, job-failure alerts | None used | — | — | — | — | No alert for failed or unconfirmed price changes (§5) |
| **Audit** | `audit_logs` for every price-change outcome, auth and restore | Activity tab with old/new values; **no export documented** | — | — | — | Reconcile our rows with the Activity tab manually | Audit export [confirm]; pre-action rows (§5) |
| **Dashboard** | React dashboard, roles, freshness, MOCK DATA label | — | — | — | — | Browser smoke | Must show provider, source time, frozen entities, emergency stop |
| **Emergency stop** | **Built in S1 (mock-tested):** DB-backed stop checked before every write, fail-closed, audited, kept by restore; CLI, API, dashboard | Revoke the write key in their dashboard (hard stop) [vendor] | Operator on, admin off | Immediate | — | Drill on the deployed demo; with Agent Central also a key-revocation drill (→ 401) | Not rehearsed on Fly; in-flight requests cannot be recalled |

## 4. Write sequence (for any approved write)

1. **Intent and rules:**
   * existing price rules, or the future Ads caps;
   * the emergency stop, the health gate and the per-entity claim;
   * the entity isn't frozen.
2. **Pre-action audit row** with outcome `intent`, committed **before** anything is sent. Its id is the
   `intent_id`, which is also the provider `idempotency_key`.
3. **Preview** (`confirm=false`). Abort (`rejected`) if the provider's before-value, count or warnings
   differ from what our rules validated.
4. **Approval:** automatic only under the configured thresholds. Otherwise it goes to the approval
   queue and needs an MFA-verified admin (MFA isn't built).
5. **Submit** (`confirm=true`, same key), with the stop and gate re-checked just before. Record
   `accepted`, `partial`, `rejected` or `unknown`.
6. **Read back** the actual value, then mark the row `verified`, `mismatch` or `unconfirmed`.
   * Prices may need the asynchronous refresh first.
   * Local state is updated only on `verified`, with the existing compare-and-set.
7. **Reconciliation job:** re-reads every `intent` / `accepted` / `unknown` / `unconfirmed` row
   until it's resolved or times out.
   * A mismatch or a time-out **freezes** the entity: no further automated writes until an admin clears it.
   * Both raise an alert.

## 5. Production safety review [code]

| Control | Status today | Evidence | Gap / proposal |
|---|---|---|---|
| Application-wide emergency stop | **Built (S1), local tests only** | `app/emergency_stop.py`, `app/mutation_gate.py`; `emergency_stop` table; CLI `emergency-stop`; `POST /api/emergency-stop`; dashboard banner | A future `GuardedWriter` must call the same gate before preview and before submit; key-revocation drill |
| Price floors, ceilings, per-change and cumulative limits | **Built** | `validate_price_change` and `validate_daily_limit` (`services/pricing.py`); fail closed on missing config | Keep. Add a per-day **count** limit across all SKUs |
| Ads bid, budget, total-spend caps | **Missing** (there are no Ads writes) | `ads_api/live.py` has no write methods | Caps per bid/budget, max % change, a daily total-spend cap and a daily change count, all fail-closed, **before** any Ads write tool is allowlisted |
| Pre-action audit records | **Built (S2), local tests only** | `price_operations`: intent committed before sending, "submitting" committed immediately before the request, crash recovery (`not_sent` / `uncertain` / `applied`) | A future MCP writer must use the same lifecycle (intent id as the provider idempotency key, once its retention is confirmed) |
| Preview before execution | **Partial** | A dry run (`proposed` row) exists but a real change doesn't reference it | Bind execution to a fresh provider preview (§4 step 3) |
| Approval thresholds, MFA | **Partial** | `check_live_actor` requires admin + MFA; MFA isn't built, so live writes are impossible; no queue or thresholds | TOTP (Milestone 9.3), approval queue, thresholds |
| Idempotency and duplicate prevention | **Partial** | Per-SKU claim, compare-and-set, scheduler bucket keys; no per-request key | `intent_id` as idempotency key; never auto-resend |
| Actual-state read-back, reconciliation | **Built for uncertain changes (S2), mock only** | Only a fresh (observed after submission), unambiguous read-back verifies or flags a mismatch; failures keep the uncertainty and alert | Confirmed changes are not read back; live mode has no read-back provider yet (manual resolution) |
| Freeze after mismatch | **Built (S1/S2)** | A SKU with an uncertain, unconfirmed or mismatched operation refuses real changes until an admin resolves it (reason, audited) | Not yet for Ads entities |
| Alerts on failures, partial and uncertain outcomes | **Built for pricing (S1), local tests only** | One alert per SKU and kind (rejected / blocked / failed / uncertain / mismatch); uncertain changes never resent and verified by read-back; escalation after `PRICE_UNCONFIRMED_ALERT_MINUTES`; durable notification outbox | No batch writes exist, so `partial` has no path yet; a crash *during* the send still leaves no row (needs S2 intent rows) |
| Backup restoration, scheduler recovery | **Built** (local) | `restore-db` (M8.1), abandoned-run recovery, supervisor (M9.1). Restore drill and container run **not done** | Run the drills on the deployed demo |

## 6. Smallest safe milestones (proposed, not started)

| # | Scope | Vendor needed? | Acceptance |
|---|---|---|---|
| **S1** | Emergency stop + alerts for uncertain price outcomes (mock, provider-neutral) | No | **Implemented, not committed; local tests pass; not run on Fly** |
| **S2** | Durable operation intent, crash recovery, safe reconciliation, schema v4 | No | **Implemented, not committed; local tests pass; not run on Fly** |
| **S3** | Provider seam: `AMAZON_PROVIDER`, `MarketplaceReader` / `GuardedWriter`, `source_as_of` column (migration v4), contract tests over mock + SP-API fixtures | No | Existing suite unchanged; contract tests pass |
| **S4** | Agent Central read adapter (REST) against fakes built from the reviewed OpenAPI document | **Yes** (OpenAPI review; freshness metadata) | Fake-backed contract tests; then, **only with authorization**, a read-only live check with a read-only key |
| **S5** | Account-health source | **Yes** (answer to question 3) | The gate opens only on a verified, fresh snapshot |
| **S6** | MCP price writer (one SKU per call), MFA, approval queue | **Yes** (idempotency, read-back, key scoping) | Duplicate blocked, mismatch freezes, stop works; then one authorized live change + revert |
| **S7** | Ads caps, then Ads writes | **Yes** | Caps enforced before any Ads tool is allowlisted |

## 7. Needs vendor confirmation (from the sent questions)
1. Account-health report: request **and download** path; freshness.
2. Read-back after writes: where it's returned; how a later mismatch is reported.
3. Idempotency: guarantee, retention time and scope (per key or per account).
4. How fine-grained the tool limits on keys are, and whether read-only is enforced on the server for MCP and REST.
5. Freshness metadata in REST `meta` (per record or per domain).
6. Write rate limits; `Retry-After` on 429.
7. Audit export; SLA; certifications; DPA; retention; incident response.
8. Contractor operation of the client's account.

Not yet reviewed by us, and needed before S4: `https://mcp.agentcentral.to/v1/openapi.json`, and the
`tools/list` schemas for the allowlisted tools (needs a key, so the owner's authorization).
*(The OpenAPI document has since been obtained and reviewed: see §8.)*

## 8. S5b contract review: mapping, design corrections, test plan (2026-10-30)

**Evidence:**
* [vendor/agent-central/openapi-v1.json](vendor/agent-central/openapi-v1.json) (SHA-256 `4c64cc69…f67e6c27`);
* the completed checklist [REVIEW-openapi-v1-2026-10-30.md](vendor/agent-central/REVIEW-openapi-v1-2026-10-30.md), whose sections are cited below as R1–R9.

**Status (2026-10-30, S5b Phase 2):** the read-only adapter is **implemented locally and tested against local fakes only** (§8.5). It has never contacted Agent Central. Its start-up key check refuses every key until blocker R6 is resolved, so no Agent Central sync can run yet.

### 8.1 Endpoint → dashboard mapping

The dashboard reads only local tables, which the sync jobs fill (§1). Each row below is what a read-only Agent Central sync would read for that data. All the endpoints are `GET /v1/…`.

| Dashboard (tab · data) | Local table (job) | Agent Central endpoint(s) | Fields used → ours | Gaps (spec) |
|---|---|---|---|---|
| Products · listings | `products` (`sync_catalog`) | `catalog/listings`, `catalog/listing-registry` | sku, asin, item_name → title, brand, price → current_price, fulfillment_channel; `snapshot_date` = source date | **Active listings only**; listing `price` has **no currency** (R2); limit 1000 / offset ≤ 10000 |
| Products · status, issues | `products.status`, `listing_issues` | `catalog/listing-state` (live, 1–20 SKUs per call) | `listing_summaries[].status`, `listing_issues[]` | Parts are **untyped raw objects** (R1). Mapping them assumes they follow Amazon's Listings Items shape, which **needs vendor confirmation**. 503 on throttling |
| Products · size variations | `products.parent_sku`, `size`, `variation_theme` | `catalog/variations` (live, **one ASIN per call**) | parent_asin, child_asin, variation_theme, variation_attributes | Per-ASIN calls (17 SKUs → about 5 parent calls); `asin` not marked required (R3) |
| Pricing · own price | `price_snapshots.our_price` (`sync_pricing`) | `inventory/listing-offers` (stored) | regular_price / sale_price + currency_code; `listing_last_updated_date`, `snapshot_date` | Meanings of the `freshness_*` fields undocumented (R7) |
| Pricing · Buy Box, competitors, offer count | `price_snapshots` | `inventory/offer-listings` (live, one ASIN per call) **or** `inventory/pricing-history` (daily) | `is_yours`, `buy_box_winner`, `listing_price` / `landed_price`, `total_offer_count`; history: buy_box_price, your_price, you_own_buy_box | Live: **no row time**, consumes Amazon quota. Lowest competitor = min over rows where `is_yours` is false (**derived by us**) |
| Pricing · margin | `products.fba_fee`, `referral_fee_pct` | `finance/product-fee-estimates` | expected_fulfillment_fee_per_unit, estimated_referral_fee_per_unit (an **amount**) | Our model stores the referral fee as a **percentage**: converting needs the price it was estimated for (`your_price` / `sales_price`). Unit cost is ours, not the provider's |
| Inventory · FBA stock | `inventory_snapshots` (`sync_inventory`) | `inventory` | fulfillable_quantity, reserved_quantity, inbound_working/shipped/receiving → inbound; `snapshot_date` | **No unfulfillable or researching** (R8); quantities are `number` (R2) |
| Inventory · velocity | computed from `orders` | (`orders`, or `sales/velocity`) | — | We keep our own calculation |
| Orders | `orders`, `order_items` (`sync_orders`) | `orders`, `order-items` | order_id, purchase_date, order_status, fulfillment_channel, sales_channel, totals; items: seller_sku, quantity_ordered, item_price_amount | **Purchase-date range only, no last-updated** (R3): status changes need re-reading a recent window. Order-item `purchase_date` is a **date**. Default range contradicts (90 vs ~30 days, R3). No buyer data (good) |
| Overview · sales 30 days | computed from `orders` | (`sales/summary`, `sales/daily`) | — | Optional cross-check only |
| PPC · campaigns (name, type, state, budget) | `ppc_campaigns` (`sync_ppc`) | `ads/campaigns` + `ads/entity-state` (live) | campaigns: campaign_id, campaign_name, campaign_type, targeting_type; entity-state: state, budget | `ads/campaigns` has **no state or budget**; entity-state is live, needs `profile_id`, and has no row time |
| PPC · daily metrics | `ppc_daily_metrics` | `ads/campaigns` (SP), `ads/sb-campaigns`, `ads/sd-campaigns` | impressions, clicks, spend, sales, orders | **Aggregated over the requested range, no date dimension** (R8): one call per day would be needed (`start_date = end_date`), or `ads/reports` (not reviewed) |
| Overview / gate · account health | `account_health_snapshots` | **none** | — | **Unsupported** (R8). The gate stays closed; never derived or filled in |
| Freshness panel | (job runs) | `freshness` | `sources[].data_through`, `available` | A date per source; used as "data available through", never as an observation time |
| Audit · provider activity (new, optional) | (none yet) | `action-history` | timestamp, action_type, tool_used, target, old_value, new_value, reason | Needs permission `agent_actions:read`; `timestamp` has no format (R2). Use: reconcile the vendor's change log with our audit |
| Adapter start-up · key check | — | `account` | key_scope, permissions, domains, marketplace_id | **Values undocumented** (R6): the start-up check can't pass (§8.3) |

### 8.2 Design assumptions the specification does not support

| Design (section) | What the spec says | Correction |
|---|---|---|
| §2.2 `orders_page(updated_after, updated_before, …)` | Orders filter by **purchase-date range** only; no last-updated field (R3) | The Agent Central reader takes purchase-date windows and re-reads a recent window for status changes; the job's last-updated logic doesn't apply |
| §2.2 one paged read gives a complete `ListingRecord` (status, issues, variations) | Split across `catalog/listings` (paged), `listing-state` (20 SKUs per call, live) and `variations` (1 ASIN per call, live) (R3) | Composite mapping; issue and status data rely on untyped raw parts (R1), pending confirmation |
| §2.6 `source_as_of` per record, from `meta` or per-marketplace refresh times | Only **dates** per row (`snapshot_date`), `freshness.data_through` (string), `generated_at` (meaning undocumented) (R7) | `source_as_of` stores the documented **date** (with "date only" precision) or null. `generated_at` is stored separately as `retrieved_at` and is **never** freshness evidence |
| §2.5 honour `Retry-After` on 429 | No 429 response and no headers are documented (R4) | Classify by the error envelope's `code` (`rate_limited`, `quota_exceeded`) and by HTTP status, whether documented or not. With no documented wait, use bounded backoff |
| §2.5 error table | Matches the 10 codes; 404/429/500 aren't listed per operation (R4) | Handle every enum code and undocumented statuses defensively; a non-JSON or envelope-less body is `SuspectDataError` |
| §2.7 the offset encoded in `next_token` pages until done | Offset ≤ 10,000; meaning of `next_offset` / `more_rows_possible` undocumented; `pagination` optional (R3) | Stop at the cap and mark the run partial. A page without `pagination` whose length equals `limit` is treated as possibly incomplete. Duplicates across pages make the run suspect |
| §2.8 the write key "detectable" as read-only | `/v1/account` has `key_scope` and `permissions` with **no documented values** (R6) | The adapter's start-up check accepts only values on an **allowlist taken from vendor documentation**. That allowlist is empty today, so start-up is refused (fail closed) |
| §2.9 fakes "built from the reviewed OpenAPI document" | The schema has no required row fields and no descriptions (R1, R2) | The fakes follow the schema's shapes and types exactly; the adapter's own minimum (row keys present, numbers numeric) is tested as *our* rule |
| S5a `PriceQuoteDTO.observed_at` from the provider | No documented observation time on any price read (R7) | Always `None` for Agent Central, so S5a verification can't succeed, and writes stay out of scope |

### 8.3 Fail-closed behaviour the adapter must keep

1. **Start-up key check.** `GET /v1/account` must succeed and show the `marketplace_id` we expect. `key_scope` and `permissions` must be **entirely** within an allowlist recorded from vendor documentation (empty today). Otherwise the adapter refuses to start, raising an alert, and no sync runs.
2. **No write capability.** The adapter has no write methods (a structural test, as for the Ads contract today). Writes keep going through the S1–S5a gate, which also stays closed because account health is unsupported.
3. **Account health:** `account_health()` raises an explicit unsupported error. The gate records it as missing or unverifiable and never as healthy.
4. **Timestamps:** never synthesised. `generated_at` / retrieval time is never used as freshness or as an observation time.
5. **Credentials:** the bearer key comes from a secret (env or credential store) only; it's never logged, stored or returned.

### 8.4 Test plan for the adapter and its fakes (implemented: `backend/tests/test_agent_central.py`, tests named `test_<case>_…`)

Fakes reproduce `openapi-v1.json` shapes: the `{data, meta}` envelope, `ResponseMeta`, `ErrorEnvelope`, and nullable row fields. No fake offers an endpoint the spec lacks. In particular, there is **no account-health fake**.

| # | Area | Case | Expected |
|---|---|---|---|
| 1 | Success | Each in-scope endpoint returns a schema-valid page | Mapped records; `source_as_of` = documented date or null; `retrieved_at` kept separately |
| 2 | Empty | `data: []` with valid `meta` | Zero records; for listings and inventory the existing "suspiciously empty" sanity check still applies |
| 3 | Pagination | `next_offset` chain over 3 pages | All rows, in order, no duplicates |
| 4 | Pagination | `more_rows_possible: true` with `next_offset: null` | Run marked **partial** (incomplete), not complete |
| 5 | Pagination | Offset would exceed 10,000 | Stop at the cap; partial; alert |
| 6 | Pagination | No `pagination` object and `len(data) == limit` | Treated as possibly incomplete (partial) |
| 7 | Pagination | Same key on two pages | Run **suspect**; nothing saved for snapshots |
| 8 | Filtering | Orders requested by purchase-date window | Correct `start_date` / `end_date` (YYYY-MM-DD); status changes picked up by re-reading the window |
| 9 | Malformed | `data` missing, `meta` missing, `meta.version` ≠ `v1`, non-JSON or HTML body | `SuspectDataError`; nothing saved |
| 10 | Malformed | Row without its key (sku / asin / order_id null) or wrong type (price as string) | Row rejected (`RejectedRecord`); run suspect if any were rejected (current policy) |
| 11 | Extra fields | Unknown extra fields in rows or meta (beta) | Tolerated and ignored |
| 12 | Missing fields | `snapshot_date` null | `source_as_of` null; the freshness check reports "source date unknown" |
| 13 | Stale | `snapshot_date` older than the freshness limit | Data marked stale; never refreshed from `generated_at` |
| 14 | Timestamps | Any response, any `generated_at` | Never stored as an observation time; `PriceQuoteDTO.observed_at` is `None`, so S5a verification stays pending |
| 15 | Auth | 401 `unauthorized` | Permanent; provider stopped; alert; no retry |
| 16 | Authorisation | 403 `forbidden` / `domain_not_enabled` / `connection_required` | Distinct permanent errors; alert names the missing domain or connection |
| 17 | Key check | `/v1/account` with any `key_scope` / `permissions` not on the (empty) allowlist, or the call fails | Start-up refused; no data request made |
| 18 | Key check | The allowlist injected in the test only, with matching values | Start-up proceeds (proves the check, not a real value) |
| 19 | Rate limit | 429 `rate_limited` and `quota_exceeded`, with and without `Retry-After` | Transient; shared limiter blocks the bucket; bounded backoff; no retry storm |
| 20 | Timeout | Connect or read timeout | Transient; bounded retries; run fails cleanly if exhausted |
| 21 | Upstream | 503 `upstream_unavailable` on live reads; 500 `internal_error` | Transient, bounded |
| 22 | Unknown | Undocumented status or unknown error code | Permanent unknown; logged without the body |
| 23 | Unsupported | `account_health()` | Explicit unsupported error; the gate stays closed; no fake data |
| 24 | Safety | The adapter class has no mutating methods; S1–S5a suites pass unchanged | Structural test; full suite green |
| 25 | Secrets | Key present in settings | Never in logs, audit, database or API responses (redaction test) |

### 8.5 Implementation (S5b Phase 2, 2026-10-30)

**Code:** `backend/app/integrations/agent_central/` (`http.py` transport and errors, `mapping.py` row validation and records, `reader.py` reader and key check), `backend/app/jobs/live_agent_central.py` (sync jobs). It's selected only by `APP_MODE=live` **and** `AMAZON_PROVIDER=agent_central`. Mock mode and the SP-API provider are unchanged, and there's no fallback between providers or to mock data.

**Endpoints used (all `GET`; each one and every query parameter is checked against `openapi-v1.json` by a test):**

| Endpoint | Used for | Notes |
|---|---|---|
| `/v1/account` | Start-up key check | Must pass before any data request in a process. Allowlists are **empty**, so it refuses (§8.3) |
| `/v1/catalog/listings` | `sync_catalog` → `products` (SKU, ASIN, title, status `active`) | Price **not** used (no currency). Brand, variations and issues not provided. A known SKU no longer listed → status `unknown` plus an alert |
| `/v1/inventory` | `sync_inventory` → inventory snapshots | Unfulfillable, researching and total stay unknown (`NULL`), never 0 |
| `/v1/orders`, `/v1/order-items` | `sync_orders` → orders and lines | Purchase-date windows of 7 days. First sync covers 60 days, later syncs re-read 30 days for status changes. Only the configured `sales_channel` (`AGENT_CENTRAL_AMAZON_SALES_CHANNEL`, default `Amazon.com`) is stored; other channels are counted per value in the result and in an alert, never dropped silently. The item amount isn't stored (unit vs line undocumented) |
| `/v1/inventory/offer-listings` | `sync_pricing` → price snapshots and `products.current_price`; price read-back | Live, one call per ASIN. Own offer, Buy Box and competitors derived per §8.1. `observed_at` is always `None` |
| `/v1/finance/product-fee-estimates` | Reader method only (not stored: no columns without a migration) | Exact `Decimal` amounts with currency; the referral fee stays an amount |

**Not offered (explicit refusal, shown as "not available" on the dashboard):**
* account health: `ProviderCapabilityUnsupported`, so the gate stays closed;
* PPC: `LiveIntegrationNotImplemented`.

**Behaviour:**
* **Transport:** `GET` only, to `mcp.agentcentral.to` only, no redirects.
* **Envelope:** `{data, meta}` and the required `ResponseMeta` fields are enforced; `meta.marketplace_id` must match.
* **Errors:** classified by the documented error code, else by HTTP status; an unknown code or status is permanent and not retried.
* **Retries:** bounded (`AGENT_CENTRAL_MAX_RETRIES`, default 3), with backoff and jitter. `Retry-After` is ignored (undocumented).
* **Rate limits:** one shared, database-backed bucket per key (1 request/s, burst 5, below the vendor's stated 120/min). `quota_exceeded` blocks it for `AGENT_CENTRAL_QUOTA_BLOCK_SECONDS` (default 900, range 60–3600; our choice, since no reset time is documented).
* **Paging:** pages of 1,000. The read stops at offset 10,000 or on any sign of incompleteness, and is then recorded as **partial with nothing saved**. A duplicate key is **suspect**.
* **Timestamps:** job results carry `source` (documented `snapshot_date`, day precision, or unknown) separately from `retrieval` (`retrieved_at` and `provider_generated_at`). The freshness panel marks a category stale on an old source date and says "Amazon source date unknown" when there is none.

**Assumptions in the code awaiting vendor confirmation:**
* `order_status` values are Amazon's Orders API names (any other value is rejected);
* amazon.com orders carry `sales_channel = "Amazon.com"` (configurable; excluded channels are reported);
* `/v1/inventory` has one row per SKU. Several rows for one SKU (e.g. two conditions) make the read suspect with a reason naming them; they're never merged;
* undocumented `order_status` / `fulfillment_channel` values reject the order, and the reason names the value;
* offset paging is stable. Duplicates are detected, but rows skipped by a shifting offset can't be (no total count is documented);
* `budget` / `item_price_amount` semantics are undocumented, so neither is used.

### 8.6 S5d: contract refresh and implementation (plan 2026-10-31; **implemented in S5d Phase 2, 2026-10-31**)

**Status:** P1–P4, P6 and P7 are implemented. P5 (the optional UTC-offset check on `generated_at`) was not done, and P8 needs no change. Locally:
* 138 adapter tests pass;
* 14 of 14 mutation checks are caught.

**Approved by the owner (2026-10-31):**
* D1: no state-side-effect tools;
* D2: `brand` scope refused;
* D3: `fba_inbound:write` refused.

**Implementation details:**
* The key is re-checked at the start of every sync job, and before any other read whose approval is older than `KEY_RECHECK_SECONDS` (300 s).
* Multi-page reads report `paging.possibly_incomplete: true`.
* `Retry-After` waits get 0–10 % jitter (at least 0.5 s). A wait beyond `AGENT_CENTRAL_MAX_WAIT_SECONDS` stops the run instead of waiting.
* `quota_exceeded` blocks for `max(Retry-After, 60 s)`, or `AGENT_CENTRAL_QUOTA_BLOCK_SECONDS` without the header, capped at 3,600 s.

**What happened:**
* The vendor corrected `/v1/account`, and the public document was fetched again, once and unauthenticated. It is saved unmodified as [vendor/agent-central/openapi-v1-2026-10-31.json](vendor/agent-central/openapi-v1-2026-10-31.json), SHA-256 `528639f3…9293e7df0`.
* The old file `openapi-v1.json` (SHA-256 `4c64cc69…f67e6c27`) is kept as evidence.
* The full diff is in [vendor/agent-central/CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md](vendor/agent-central/CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md). **Only `/v1/account` and `RestV1AccountResponse` changed.**

**No code was changed in this phase.**

#### 8.6.1 What each answer rests on

| Topic | Vendor's written response (**not on file**; per the owner's summary) | Refreshed OpenAPI (verified) | Implemented and tested locally | Needs a code change | Needs a live trial | Still unknown |
|---|---|---|---|---|---|---|
| How to tell a key is read-only | `amazon_writes_enabled: false` + `enabled_write_tools: []` | **Yes**: `tool_access` required, typed, described | No: the current check reads `key_scope` / `permissions` against empty allowlists and ignores `tool_access` | **Yes** (P2) | Yes (the real key's values) | Whether MCP enforces the same key configuration server-side for every tool |
| `key_scope` | Coverage, not write access | **Yes**: enum `tenant` / `marketplace` / `brand` | No | Yes (P2: record it, never use it for read-only) | Yes | Exactly what `brand` coverage omits |
| `permissions` | Special capabilities; not proof of read-only | **Yes**: enum `agent_actions:read` / `fba_inbound:write` | No | Yes (P2) | Yes | — |
| `enabled_state_side_effect_tools` | Local side effects (records, queued work), no Amazon business-state change | **Yes** in substance; **names not enumerated** | No | Yes (P2: must be empty) | Yes | Which tools can appear; whether they consume Amazon quota |
| `generated_at` | UTC response timestamp, not observation time | No (`ResponseMeta` unchanged) | **Yes**: kept as retrieval time only, never freshness (FRS-04) | No (optionally check the UTC offset, P5) | No | — |
| `freshness_refreshed_at` | Completion of a targeted listing-offer observation; read with source and freshness states | No | Not applicable: `/v1/inventory/listing-offers` isn't used | No (only if listing-offers is adopted later) | No | The values of `freshness_state`, `freshness_request_state`, `offer_data_source` |
| 429 handling | `Retry-After`, `X-RateLimit-Limit`, `X-RateLimit-Remaining` | **No**: no 429 or headers documented | Partly: bounded backoff; `Retry-After` deliberately ignored (it was undocumented) | **Yes** (P3) | Only if a 429 occurs naturally (never provoked) | Units of the `X-RateLimit-*` values; the `quota_exceeded` window |
| Throughput | 120 requests/min burst per key, shared with MCP; may be lower because of Amazon's limits | No | Yes: one shared bucket, 1 request/s, burst 5 (≤ 60/min) | No (keep it) | Observe | The real limits for live per-ASIN reads |
| Paging stability | Offset paging is **not** snapshot-stable | No | Yes: offset cap, duplicate detection → suspect, incomplete → partial | Yes, small (P6: report multi-page snapshots as possibly incomplete) | Observe `pages` | — (confirmed limitation: skipped rows stay undetectable) |
| Mock fallback | — | — | **Yes**: none (DSH-03) | No | Confirm (T-11) | — |

#### 8.6.2 Implementation plan (for the next, separately authorised milestone)

**P1. Pin the new contract in the tests.** `backend/tests/test_agent_central.py`:
* `SPEC` (line 80): point it at `openapi-v1-2026-10-31.json`.
* `test_spec_file_is_the_reviewed_one`: change the hash to `528639f3cd54374ff57be1513f09acea2775b733b1f43a6ba0bd49b9293e7df0`.
* `FIELDS_READ["/v1/account"]` (line 339): add the fields P2 reads (`api_version`, `status`, `enabled_domains`, `permissions_semantics`, `tool_access`, `connections`), and resolve nested `tool_access` / `connections` properties in `_row_properties`.
* `account()` fixture (line 127): rebuild it in the new required shape. This also checks that every fake field exists in the new schema.
* The old file stays in the repository, unreferenced by code.

**P2. Rebuild the start-up key check on `tool_access`.** `backend/app/integrations/agent_central/reader.py`:
* **Constants (lines 76–77):** replace `ACCEPTED_KEY_SCOPES` / `ACCEPTED_PERMISSIONS` with:
  * `DOCUMENTED_KEY_SCOPES = {"tenant", "marketplace", "brand"}` and `DOCUMENTED_PERMISSIONS = {"agent_actions:read", "fba_inbound:write"}`, copied from the spec, for validation only;
  * `ACCEPTED_KEY_SCOPES = {"tenant", "marketplace"}` (decision D2);
  * `ACCEPTED_PERMISSIONS = {"agent_actions:read"}` (decision D3);
  * `ACCEPTED_STATE_SIDE_EFFECT_TOOLS: frozenset[str] = frozenset()` (decision D1).
* **Rewrite `check_account` (line 107).** It's pure, and every rule refuses with its own reason. A missing field, a field of the wrong type, or a JSON `null` where the spec says non-null, all count as **refuse**:
  1. `api_version == "v1"`.
  2. `status == "active"`. Every other documented value refuses, naming the value.
  3. `marketplace_id` is a string equal to `SP_API_MARKETPLACE_ID`.
  4. `key_scope` is in `DOCUMENTED_KEY_SCOPES` (else refuse as malformed) **and** in `ACCEPTED_KEY_SCOPES` (coverage, D2). The message states it is coverage, not access.
  5. `permissions` is a list of strings, every one in `DOCUMENTED_PERMISSIONS` (else malformed) and in `ACCEPTED_PERMISSIONS`. `fba_inbound:write` refuses. An empty list is allowed but **counts for nothing**.
  6. `permissions_semantics == "special_capabilities_not_general_write_scope"`. Anything else refuses as contract drift.
  7. `tool_access` is an object with `basis == "key_configuration"`.
  8. `tool_access.amazon_writes_enabled is False`: identity with the JSON boolean `false`, not falsy (`0`, `""`, `"false"` and `null` refuse).
  9. `tool_access.enabled_write_tools` is a list and **empty**. A non-empty list refuses, naming the tools (cleaned by `mapping.code_value`).
  10. **Contradiction:** `amazon_writes_enabled` true with an empty list, or false with a non-empty list, refuses as "contradictory metadata" (rules 8 and 9 already catch both; the reason must say "contradictory").
  11. `tool_access.enabled_state_side_effect_tools` is a list of strings, each in `ACCEPTED_STATE_SIDE_EFFECT_TOOLS`. With D1 that means it must be **empty**.
  12. `enabled_domains` is a list of strings containing `inventory` (needed for listings, inventory, orders and offers). A missing `finance` only disables fee estimates: a warning, not a refusal.
  13. `connections.seller_central.connected is True`; else refuse ("Seller Central not connected").
* **Remove the fixed refusal** "no read-only key scope is vendor-documented yet".
* **`KeyCheck`:** add a non-secret summary for the job result and the status page: `key_scope`, `status`, `enabled_domains`, `permissions`, `amazon_writes_enabled`, the counts of write and side-effect tools, and `reporting_time_zone`.
* **Never log, store or display `key_prefix`:** it's a prefix of the secret. `tenant_id` and `connection_id` are kept out of logs too. Add both to the secret-leak test (`test_25_…`).
* **`AgentCentralReader.__init__` (line 136) and `verify_key` (line 147):** drop the `accepted_scopes` / `accepted_permissions` injection parameters. The tests then use valid new-shape fixtures instead of injected allowlists, so no test-only bypass remains.

**P3. Re-verify on every sync run.**
* **Where:** `backend/app/jobs/live_agent_central.py`, `_reader` (lines 69–74).
* **Why:** it skips the check once `key_verified` is set, so a long-lived process (web server or scheduler) would keep trusting a key whose configuration was later changed to allow writes.
* **Change:** call `verify_key()` at the start of **every** job run. That costs one GET of `/v1/account` per run, against the budget in 8.6.1.

**P4. Use the documented `Retry-After` on 429, bounded and with jitter.** `backend/app/integrations/agent_central/http.py`, `AgentCentralHttpClient.get` (lines 280–292) and the module docstring (line 17):
* **Parsing:** reuse `_retry_after_seconds` from `backend/app/integrations/sp_api/http.py` (line 514). It accepts delta-seconds or an HTTP date, returns `None` when missing or invalid, and caps at `MAX_BLOCK_SECONDS` (3,600 s).
* **`rate_limited` (or a 429 without an envelope code):**
  * wait = `Retry-After` + jitter (0–10 % of it, at least 0.5 s), via `limiter.throttled(RATE_OPERATION, wait, fallback)`, so every process waits;
  * if the wait exceeds `AGENT_CENTRAL_MAX_WAIT_SECONDS`, do not wait in-process: block the shared bucket and raise `AgentCentralRateLimited`, and the next run continues;
  * without a usable header, fall back to today's exponential backoff, because the OpenAPI still doesn't document the header;
  * attempts stay bounded by `AGENT_CENTRAL_MAX_RETRIES`.
* **`quota_exceeded`:** stays distinct, with **no** retry in the call. Block for `max(Retry-After, 60 s)` when the header is present, else `AGENT_CENTRAL_QUOTA_BLOCK_SECONDS`, capped at 3,600 s. The message states which basis was used.
* **`X-RateLimit-Limit` / `X-RateLimit-Remaining`:** log them as integers only, for evidence.
  * **Do not** feed them into `SharedRateLimiter.observe_limit`: their unit (per minute? per window?) is undocumented, and the bucket's rate is per second.
  * `Remaining == 0` may pre-emptively block the bucket only for an observed `Retry-After`; no reset time is documented.
* **Tests:**
  * replace `test_19_rate_limited_retries_are_bounded_and_ignore_retry_after` (line 817), whose premise ("undocumented") no longer holds, with tests for: seconds, HTTP date, garbage, an over-budget value, the jitter bounds, and that `quota_exceeded` still isn't retried;
  * keep the "no retry storm" test.

**P5. Timestamps (small).**
* **`_envelope` in `http.py`:** optionally require `generated_at` to carry a UTC offset (`Z` or `+00:00`), per the vendor; otherwise warn, never refuse, since the spec says only `date-time`. It stays a retrieval time.
* **No change to the source-date logic** (`mapping.py` / `services/freshness.py`).
* **`freshness_refreshed_at`:** not used, because `/v1/inventory/listing-offers` isn't read. If it's adopted later, the field may only be shown together with `offer_data_source` / `freshness_state` / `freshness_request_state`, never as the observation time of other fields, until those states' values are documented.

**P6. Paging (small).**
* **What stays:** the 10,000-offset cap, duplicate detection (suspect) and incomplete → partial.
* **Change:** in `AgentCentralReader._read_all` (line 165), a read of more than one page sets a `possibly_incomplete_paging` warning in the result. The vendor confirms offsets aren't snapshot-stable, so skipped rows can't be ruled out, and the freshness note should mention it.
* **Not done:** silently accepting the read, or failing it. A catalog under 1,000 rows is a single request and is unaffected.

**P7. Status page and dashboard.**
* **`backend/app/api/routes.py`, `provider_status` (lines 73–93):** replace the `ACCEPTED_KEY_SCOPES`-based `cannot_pass` branch with the last recorded key-check outcome (refused, with reasons, or passed, with the P2 summary).
* **`dashboard/src/api.ts` (line 30):** align the `key_check.status` union.
* **Wording:** keep "read-only provider" for the REST adapter, and show the key's `amazon_writes_enabled` value as reported.

**P8. Freshness and staleness limits.** No change until the vendor states the `snapshot_date` basis (VEN-04 residual).

**P9. Mutation checks after the change.** Disable one rule at a time:
* `amazon_writes_enabled` identity;
* the empty write-tools list;
* the side-effect list;
* `fba_inbound:write`;
* `status`;
* re-verification per run;
* the `Retry-After` cap;
* the `quota_exceeded` no-retry rule.

Each must make a test fail, and each file is restored afterwards.

**P10. What does not change:** no write method anywhere; the GET-only transport and host restriction; the error classification by envelope code; no mock fallback; account health and PPC stay unsupported.

#### 8.6.3 Decisions needed before implementation (recommendations, not yet approved)

* **D1: state-side-effect tools.** For a strictly read-only trial **none are acceptable**, so `enabled_state_side_effect_tools` must be `[]`.
  * The names aren't enumerated, the vendor says they "may create records or queue work", and the example (targeted observation refreshes) may consume Amazon quota.
  * Our REST adapter never calls them, but the same key could trigger them through MCP.
  * Accepting one later needs the vendor's description of that named tool and the client's approval, added by name in a reviewed change.
* **D2: `key_scope`.** Accept `tenant` and `marketplace`; refuse `brand`. A brand-limited key may cover only part of the catalog, which would make the listings sync mark the other SKUs "not among the active listings", and every count incomplete.
* **D3: `permissions`.** Accept an empty list or `agent_actions:read`, which only allows action-history reads. Refuse `fba_inbound:write`: it's a write gate, and its presence contradicts a strictly read-only key even when `amazon_writes_enabled` is false.
