# Agent Central read-only adapter: acceptance checklist (S5c)

**Prepared:** 2026-10-31. **Planning only.** Nothing in this document has been run against Agent Central or Amazon.

**Code under acceptance:** the uncommitted working tree on HEAD `06be1cb`.
* The adapter: `backend/app/integrations/agent_central/`, `backend/app/jobs/live_agent_central.py`.
* The tests: `backend/tests/test_agent_central.py`.
* Design and status: [../../AGENT_CENTRAL_ADAPTER.md](../../AGENT_CENTRAL_ADAPTER.md) §8 and [../../AGENT_CENTRAL_GAPS.md](../../AGENT_CENTRAL_GAPS.md).

**The procedure** for every "live trial" item is in [READ_ONLY_TRIAL_TEST_PLAN.md](READ_ONLY_TRIAL_TEST_PLAN.md); test IDs `T-xx` refer to it.

## How to read this checklist

**Where** says what each item needs:
* **Local:** checked by the repository's own tests or local runs; no connection is needed.
* **Vendor:** needs a written answer or document from Agent Central.
* **Live:** needs the controlled read-only trial.
* **Unsupported:** this provider does not offer it; another data source is needed.

**Blocking: Yes** means the gate named in brackets can't be passed while the item is open:
* **A:** before the trial;
* **B:** during the trial;
* **C:** after the trial;
* **W:** any future live write.

**Status** is the state on 2026-10-31.

**What "Local ✔" means:**
* **Command:** `.venv\Scripts\python -m pytest -q -p no:cacheprovider -rf` (from `backend\`) completed with **844 passed, 0 failed, exit 0** on 2026-10-31 (log finished 00:07).
* **Code unchanged:** no file under `backend/app`, `backend/tests` or `dashboard/src` changed after that run (last edit 2026-10-30 23:23).
* **Limit:** the tests use **local fakes** built from `openapi-v1.json`. They show the adapter follows the reviewed document. **They do not show that it works with the live service.**

**The two browser smokes** of 2026-10-31 (Operations tab 20/20; provider display 26/26) were run from scripts in the working session's scratchpad. **Those scripts are not in the repository**, so they count as recorded observations, not as re-runnable repository evidence.

**Contract refresh (S5d Phase 1, 2026-10-31):**
* **What changed:** the vendor corrected `/v1/account`. The current public contract is `openapi-v1-2026-10-31.json` (SHA-256 `528639f3cd54374ff57be1513f09acea2775b733b1f43a6ba0bd49b9293e7df0`). Only `/v1/account` changed: [CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md](CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md).
* **The plan:** the adapter is **not yet** updated; the plan is [../../AGENT_CENTRAL_ADAPTER.md](../../AGENT_CENTRAL_ADAPTER.md) §8.6.
* **How to read the Status column:**
  * *vendor statement* means the vendor's written response, which isn't on file (VEN-12);
  * *verified in the OpenAPI* means the 2026-10-31 document;
  * *Local ✔* means implemented and tested;
  * *requires a code change*, *live trial* and *open* mean what they say.

**Vendor material on file:**
* `openapi-v1.json` (SHA-256 `4c64cc691786c1931c9addbc56458c24b54ef36a48e5a19568775959f67e6c27`, superseded but kept) and its review [REVIEW-openapi-v1-2026-10-30.md](REVIEW-openapi-v1-2026-10-30.md), cited as R1–R9.
* `openapi-v1-2026-10-31.json` (current; see above).
* **The vendor email of 2026-10-29 (`vendor-response-2026-10-29.md`) is missing.** A search of the whole user profile on 2026-10-30 found no copy. It has not been reconstructed. Its reported statements are not used as evidence here.

---

## 1. Vendor documentation and authorization prerequisites

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| VEN-01 | The vendor documents how a client verifies that a key allows no Amazon writes | Read `/v1/account` in `openapi-v1-2026-10-31.json` (SHA-256 `528639f3…`); compare with the vendor's written response | The refreshed OpenAPI (on file); the vendor response (VEN-12) | `tool_access.amazon_writes_enabled` (boolean) and `tool_access.enabled_write_tools` (array) are required, typed and described | Not documented | Vendor | Yes (A) | **Pass (documentation)**: verified in the OpenAPI 2026-10-31. `key_scope` is now documented as coverage, not access |
| VEN-02 | The vendor documents the `permissions[]` values and what they mean | As VEN-01 | As VEN-01 | A closed list with meanings | Partial or undefined | Vendor | Yes (A) | **Pass (documentation)**: enum `agent_actions:read` / `fba_inbound:write`; "special capabilities only … an empty array does not prove the key is read-only" |
| VEN-03 | The original vendor email of 2026-10-29 is on file verbatim | Look for `vendor-response-2026-10-29.md` in this folder; check [SOURCES.md](SOURCES.md) | The file, with sender and date | File present, unmodified, recorded | Missing, or reconstructed from memory | Vendor | No (record-keeping; nothing relies on it) | **Missing** |
| VEN-04 | Timestamp semantics are documented: `meta.generated_at`, `meta.freshness.data_through`, row `snapshot_date` (UTC or marketplace day), the `freshness_*` fields, and whether any read carries an Amazon observation time | Vendor answer, mapped field by field against the OpenAPI | Vendor document (VEN-12); the refreshed OpenAPI | Every listed field has a written meaning | Any listed field undefined | Vendor | Yes (A): **reviewer decision needed** on whether the residual is critical for a read-only trial | **Partly answered (vendor statement; not in the OpenAPI):** `generated_at` is a UTC response time, not an observation time; `freshness_refreshed_at` marks completion of a targeted listing-offer observation (that endpoint isn't used). **Open:** `data_through`, the `snapshot_date` basis, the `freshness_state` values |
| VEN-05 | Rate-limit behaviour is documented: per-key limits, the 429 body and headers, and the `quota_exceeded` window | Vendor answer; OpenAPI check | Vendor document (VEN-12); the refreshed OpenAPI | Limits and header behaviour stated | Unanswered | Vendor | Yes (A) | **Answered by the vendor (statement only; the OpenAPI still documents no 429 and no headers):** `Retry-After`, `X-RateLimit-Limit`, `X-RateLimit-Remaining`; 120 requests/min burst per key, shared with MCP. **Open:** the header units; the `quota_exceeded` duration without `Retry-After` |
| VEN-06 | Order vocabularies are documented: the `order_status` values, the `sales_channel` value for amazon.com orders, whether the date filters are UTC or the marketplace's reporting day, and the default range (90 vs ~30 days, R3) | Vendor answer | Vendor document | All four answered | Any unanswered | Vendor | Yes (B, for order acceptance ORD-07/08) | **Open** |
| VEN-07 | Whether `item_price_amount` is a unit or a line amount | Vendor answer | Vendor document | Stated | Unanswered | Vendor | No (the value isn't stored) | **Open** |
| VEN-08 | Whether `/v1/inventory` can return several rows for one SKU, and what they mean | Vendor answer | Vendor document | Stated | Unanswered | Vendor | No (fail closed: the read is refused as suspect) | **Open** |
| VEN-09 | Whether offset paging is stable while data changes | Vendor answer | Vendor document (VEN-12) | Stated | Unanswered | Vendor | No for a catalog under 1,000 rows; above that, see PAG-07 | **Answered by the vendor: not snapshot-stable** (a confirmed limitation) |
| VEN-10 | The client (account owner) authorises the read-only trial in writing: date, operator, key, endpoints, duration | Read the authorisation | The written authorisation, stored outside the repository if it holds personal data; a reference in the trial record | Covers every T-xx test that contacts Agent Central | Missing, verbal only, or narrower than the planned tests | Vendor/client | Yes (A) | **Open** |
| VEN-11 | The trial causes no new paid service or recurring cost. Live reads consume Amazon quota (R3: offer listings are a live read) | Client confirms their Agent Central plan includes REST reads at no extra charge | The client's written confirmation | Confirmed | Unknown cost; extra charge not approved | Vendor/client | Yes (A) | **Open** |
| VEN-12 | The vendor's written response confirming the `/v1/account` correction and the answers above is on file verbatim | Look for `vendor-response-<date>.md` in this folder; check [SOURCES.md](SOURCES.md) | The file, with sender and date | Present, unmodified, recorded | Missing (vendor statements then rest only on the owner's summary) | Vendor | Yes (A): the vendor-only answers (VEN-04, VEN-05, VEN-09) need a primary source | **Missing**: content known only from the owner's S5d summary |
| VEN-13 | Decisions D1–D3 ([../../AGENT_CENTRAL_ADAPTER.md](../../AGENT_CENTRAL_ADAPTER.md) §8.6.3) are approved by the owner. **D1:** no state-side-effect tools. **D2:** `brand` scope refused. **D3:** `fba_inbound:write` refused | Owner's written approval | Approval note | All three approved, or amended in writing | Unapproved | Client | Yes (A, before the AUTH-10 code change) | **Approved** by the owner on 2026-10-31 (D1, D2 and D3 as recommended) |
| VEN-14 | Whether the key configuration in `tool_access` is enforced server-side for MCP and CLI as well as REST, and which state-side-effect tool names can appear | Vendor answer | Vendor document | Stated | Unanswered | Vendor | No for a REST-only trial (the adapter calls no MCP tool); Yes (W) | **Open** |

## 2. API authentication and read-only permission verification

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| AUTH-01 | Until the key check is rebuilt on `tool_access`, every key is refused | `test_17_production_allowlists_are_empty`; `check_account` in `backend/app/integrations/agent_central/reader.py` | Test result; a 2026-10-31 dry call with a new-shape example (refused) | Refused | Any key accepted by the old allowlist logic | Local | Yes (A) | **Superseded** by AUTH-10 (2026-10-31): the empty-allowlist design was removed |
| AUTH-02 | With the production allowlists, every key is refused at start-up, and no data request is made | `test_17_with_production_allowlists_every_key_is_refused`; live: T-01 | Test result; T-01 CLI output and log | Job `failed`, `error_type` `AgentCentralKeyUnverified`; only `endpoint=account` logged; critical alert `agent_central:key_unverified` | Any data endpoint requested; job succeeds | Local + Live | Yes (B) | **Local ✔**; live untested |
| AUTH-03 | An unknown scope, an extra permission, null/non-list permissions, a missing scope or a wrong/missing marketplace are each refused | `test_17_unknown_scope_extra_permission_or_wrong_marketplace_is_refused` | Test result | All 7 cases refused, no data request | Any accepted | Local | Yes (B) | **Local ✔** |
| AUTH-04 | GET-only REST routes are never taken as proof of read-only | `test_17_get_only_routes_are_no_proof_of_read_only` | Test result | A key reporting nothing about itself is refused | Accepted | Local | Yes (B) | **Local ✔** |
| AUTH-05 | Accepting a key is a separate, reviewed code change that implements AUTH-10/11 exactly per the OpenAPI 2026-10-31 and decisions D1–D3, with no test-only bypass | Code review of the diff (plan P1–P3, P7, P9); full suite; mutation checks | Diff, suite output, mutation results | All AUTH-10 rules implemented and tested; tests pin the new spec hash; the allowlist injection parameters removed | Rules missing; read-only inferred from `key_scope` or empty `permissions`; tests loosened | Local (process) | Yes (B) | **Implemented (S5d Phase 2, 2026-10-31):** the rules follow `openapi-v1-2026-10-31.json` and D1–D3; tests pin the new spec hash; the test-only allowlist injection is removed; 14/14 mutations caught |
| AUTH-06 | After AUTH-05, the client's approved key passes the start-up check with marketplace `ATVPDKIKX0DER` | T-02 | CLI output; log line `endpoint=account ... status=200` | The job proceeds past the key check; `agent_central:key_unverified` alert resolved | Refused, or passes with values not in the vendor document | Live | Yes (B) | Untested |
| AUTH-07 | `401 unauthorized` is permanent, not retried, and alerted | `test_15_unauthorized_is_permanent_and_not_retried`; optional live T-09 | Test result; T-09 output | One request; job `failed` `AgentCentralAuthError`; job-failed alert | Retried; succeeded; key echoed | Local (+ optional Live) | Yes (B) | **Local ✔** |
| AUTH-08 | The 403 variants `forbidden` / `domain_not_enabled` / `connection_required` are distinct and not retried | `test_16_forbidden_variants_are_distinct_permanent_errors` | Test result | Distinct exception classes; one request each | Merged or retried | Local | No | **Local ✔** |
| AUTH-09 | The key's enabled domains cover what the trial reads: `inventory` for listings, inventory, orders and offers; `finance` for fee estimates (per the endpoint descriptions) | T-02 / T-07 observation | CLI output | No `domain_not_enabled` for planned reads, or a recorded, accepted gap | Unexpected 403 blocking a required read | Live | Yes (B) for `inventory`; No for `finance` | Untested |
| AUTH-10 | Start-up refuses unless, in the `/v1/account` data:<br>• `api_version` = `v1`;<br>• `status` = `active`;<br>• `marketplace_id` matches;<br>• `key_scope` is documented and in {`tenant`, `marketplace`} (coverage only);<br>• every `permissions` value is documented and not `fba_inbound:write`;<br>• `permissions_semantics` matches the const;<br>• `tool_access.basis` = `key_configuration`;<br>• `amazon_writes_enabled` is **exactly** `false`;<br>• `enabled_write_tools` is an **empty list**;<br>• `enabled_state_side_effect_tools` is an empty list (D1);<br>• `enabled_domains` contains `inventory`;<br>• `connections.seller_central.connected` is `true`.<br>Missing, null, wrong-type or contradictory values refuse with a reason | New parametrised tests (plan P2) | Test results | Every rule refuses on its own; one valid new-shape fixture passes | Any rule absent; any falsy value treated as `false` | Local, after the code change | Yes (B) | **Local ✔** (2026-10-31): `test_17_*` (30 refusal cases; every required field; documented values equal the spec's enums and consts) |
| AUTH-11 | The key check runs at the start of **every** sync job, not once per process, so a reconfigured key is noticed | Test: a long-lived reader, then a changed `/v1/account` → the next run is refused (plan P3) | Test result | Refused on the next run | Cached approval used | Local, after the code change | Yes (B) | **Local ✔** (2026-10-31): `test_18_the_key_is_rechecked_at_the_start_of_every_sync`, `test_18_direct_reads_recheck_an_old_approval`, `test_18_a_failed_recheck_leaves_the_key_unverified` |
| AUTH-12 | `key_prefix` (part of the secret), `tenant_id` and `connection_id` never appear in logs, the database, job results, alerts or the API | Extend `test_25_key_never_appears_in_logs_errors_database_or_api`; T-12 scan | Test result; scan | Absent | Present | Local, after the code change, + Live | Yes (B) | **Local ✔** (2026-10-31): `test_18_key_prefix_tenant_and_connection_never_leak`; live part: T-12 |

## 3. Listings and product identifiers

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| LST-01 | Only documented endpoints, parameters and fields are used | `test_every_endpoint_and_parameter_is_documented`, `test_fields_read_and_fake_rows_exist_in_the_spec`, `test_spec_file_is_the_reviewed_one` | Test results | All pass against the pinned spec hash | Any undocumented name | Local | Yes (B) | **Local ✔** |
| LST-02 | `/v1/catalog/listings` maps to SKU, ASIN, title and status `active`; the listing price is **not** stored (it has no currency field) | `test_1_listings_sync_maps_documented_fields_and_keeps_times_apart` | Test result | As stated | Price stored; fields invented | Local | Yes (B) | **Local ✔** |
| LST-03 | A row without a SKU, or with wrong types, is rejected and the run is `suspect` with nothing saved | `test_10_rows_without_key_or_with_wrong_types_are_rejected` | Test result | Suspect; 0 products saved; reasons without values | Partial save | Local | Yes (B) | **Local ✔** |
| LST-04 | A product known locally but no longer among the active listings gets status `unknown` and a warning alert | Code: `live_sync_catalog` in `backend/app/jobs/live_agent_central.py`. **No dedicated test exists** | A new test (to be written in an authorised code milestone) or live observation | Status `unknown` plus alert `listing:<sku>` | Status unchanged or `inactive` guessed | Local | No | **Gap: not tested** (code inspection only) |
| LST-05 | For the documented SKU sample, the synced SKUs equal Seller Central's active listings, and every SKU→ASIN pair matches | T-03 | Sample definition; DB query output; Seller Central screenshots or export at the recorded time | 100% of sampled SKUs present with identical ASIN; no extra SKUs outside Seller Central | Any missing/extra SKU or ASIN mismatch not explained by a recorded listing change | Live | Yes (B) | Untested |
| LST-06 | Titles match Seller Central for the sample | T-03 | As LST-05 | Identical (whitespace-trimmed) | Different | Live | No | Untested |
| LST-07 | Brand, size variations and listing issues/suppression detail are **not** provided by this adapter | [AGENT_CENTRAL_ADAPTER.md](../../AGENT_CENTRAL_ADAPTER.md) §8.5; job result `not_provided` | Job result | Listed as not provided; existing values untouched | Filled with guessed data | Unsupported (this adapter) | No | Documented |

## 4. FBA inventory

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| INV-01 | Fulfillable, reserved and the inbound stages are mapped. Inbound = shipped + receiving. Unfulfillable, researching and total stay **unknown** (NULL), never 0 | `test_1_inventory_sync_keeps_unknown_quantities_unknown` | Test result | As stated | 0 written for unknown | Local | Yes (B) | **Local ✔** |
| INV-02 | Quantities must be whole numbers ≥ 0; otherwise the run is suspect | `test_10_inventory_quantity_must_be_a_whole_non_negative_number` | Test result | Suspect | Saved | Local | Yes (B) | **Local ✔** |
| INV-03 | Several rows for one SKU make the read suspect, with a reason naming the conditions; an identical row on two pages is reported as a paging problem | `test_one_sku_with_several_inventory_rows_is_suspect_with_a_clear_reason`, `test_the_identical_inventory_row_on_two_pages_is_a_paging_problem` | Test results | As stated | Merged or picked | Local | Yes (B) | **Local ✔** |
| INV-04 | An empty inventory while products are known is suspect | `test_2_empty_inventory_with_known_products_is_suspect` | Test result | Suspect | Empty snapshot saved | Local | Yes (B) | **Local ✔** |
| INV-05 | For the SKU sample, fulfillable / reserved / inbound-shipped / inbound-receiving equal Seller Central at a recorded comparison time | T-04 | Sync result (`source` dates), DB query, Seller Central inventory page or report with timestamp | Exact match per SKU, or every difference explained by a recorded event dated after the row's `snapshot_date` | Unexplained difference | Live | Yes (B) | Untested |
| INV-06 | The rows' `snapshot_date` lag relative to the comparison time is measured and recorded | T-04 | Result `source.oldest` / `newest`; comparison time | Lag recorded; within the vendor-documented freshness (VEN-04) and our rule (stale after 2 days) | Lag beyond the documented freshness without explanation | Live | Yes (B) | Untested |

## 5. Orders and order items

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| ORD-01 | Orders are read by purchase date only, always with both dates, in windows under 7 days; there is no last-updated filter | `test_8_orders_read_purchase_date_windows_and_reread_for_status_changes` | Test result | As stated | Undocumented filter sent | Local | Yes (B) | **Local ✔** |
| ORD-02 | Status changes are picked up by re-reading the last 30 days, updating without duplicates | Same test | Test result | Updated; no duplicate rows | Duplicates; stale status | Local | Yes (B) | **Local ✔** |
| ORD-03 | Orders from any `sales_channel` other than `AGENT_CENTRAL_AMAZON_SALES_CHANNEL` (default `Amazon.com`, an **assumption**) are not stored. They are counted per channel in the result and raise alert `agent_central:orders_excluded` | `test_excluded_channels_are_counted_and_alerted_then_cleared`, `test_amazon_sales_channel_is_configurable` | Test results | Counted, alerted, cleared when none | Silent exclusion | Local | Yes (B) | **Local ✔** |
| ORD-04 | An undocumented `order_status` rejects the order (the run is suspect), and the reason names the value | `test_rejected_order_reason_names_the_undocumented_status`, `test_8_orders_with_undocumented_status_or_no_items_are_rejected` | Test results | As stated | Mapped by guesswork | Local | Yes (B) | **Local ✔** |
| ORD-05 | An order without items is rejected | `test_8_orders_with_undocumented_status_or_no_items_are_rejected` | Test result | Suspect, nothing saved | Saved without lines | Local | Yes (B) | **Local ✔** |
| ORD-06 | No buyer or ship-to data is stored (`ship_state` is NULL) | `test_8_…` asserts `ship_state` None; schema has no buyer fields (R2) | Test result | NULL | Any personal data stored | Local | Yes (B) | **Local ✔** |
| ORD-07 | For a defined window of complete purchase days, every Amazon.com order ID, status, total, currency, item SKU and quantity matches Seller Central | T-05 | Window definition; DB query output; Seller Central order list or report for the same dates | 100% match by order ID; differences only at day boundaries, each explained by the time-zone basis (VEN-06) | Missing/extra orders or field mismatches unexplained | Live | Yes (B) | Untested |
| ORD-08 | The real `sales_channel` value of amazon.com orders equals the configured value | T-05: result `excluded_by_channel`; alert | Result JSON | No amazon.com orders excluded; any exclusion is genuine non-Amazon/MCF | Amazon.com orders excluded (wrong assumption) | Live (+ VEN-06) | Yes (B) | Untested |
| ORD-09 | Item line amounts are not stored (meaning undocumented) | Code: `item_price=None` in `live_sync_orders`; `test_8_…` asserts `item_price` None | Test result | NULL | Stored with a guessed meaning | Local | No | **Local ✔** (VEN-07 open) |

## 6. Own prices, Buy Box and competing offers

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| PRC-01 | From one live `/v1/inventory/offer-listings` read per ASIN: own price = the `is_yours` row's listing price; Buy Box = the single `buy_box_winner` row's landed price; lowest competitor = min landed price where `is_yours` is false; offer count = a consistent `total_offer_count` | `test_1_pricing_sync_derives_quotes_from_the_live_offers` | Test result | As stated | Different derivation | Local | Yes (B) | **Local ✔** |
| PRC-02 | Ambiguous data gives **no quote** (none or several own offers, unknown Buy Box ownership, inconsistent counts, an ASIN shared by several SKUs) | `test_offer_summary_refuses_ambiguous_data`, `test_pricing_skips_an_asin_shared_by_two_skus` | Test results | No quote; warning | Guessed quote | Local | Yes (B) | **Local ✔** |
| PRC-03 | An offer in another currency rejects the read | `test_pricing_rejects_an_offer_in_another_currency` | Test result | Suspect | Converted or accepted | Local | Yes (B) | **Local ✔** |
| PRC-04 | Quotes carry **no observation time** (`observed_at` None), so no price read-back can ever verify a write | `test_14_quotes_never_carry_an_observation_time_so_writes_cannot_verify` | Test result | `_read_back` returns None | Any time assigned | Local | Yes (W) | **Local ✔** |
| PRC-05 | For the SKU sample, the own price equals Seller Central's price at the same recorded minute | T-06 | Sync result; DB query; Seller Central screenshot with time | Exact to the cent | Unexplained difference | Live | Yes (B) | Untested |
| PRC-06 | Buy Box ownership and offer count are consistent with Seller Central's featured-offer and offer information at the same time | T-06 | As PRC-05 | Same ownership; count consistent or difference explained | Contradiction | Live | No (recorded discrepancy) | Untested |
| PRC-07 | The dashboard shows pricing freshness as "Amazon source date unknown" (live read, no observation time) | T-06, T-11 | Screenshot | Shown | A date or "fresh" implied as Amazon time | Live | Yes (B) | **Partly local**: `test_1_pricing_…` asserts `source.basis` is null; the freshness wording follows from `_source` in `freshness.py` (not asserted for pricing); live untested |

## 7. Product fees and currency handling

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| FEE-01 | Fee estimates keep exact amounts (Decimal) with their currency; the referral fee stays an **amount** (never a percentage) | `test_1_fee_estimates_keep_exact_amounts_and_never_percentages` | Test result | As stated | Rounded or converted | Local | No | **Local ✔** |
| FEE-02 | A fee estimate in another currency is rejected | `test_1_fee_estimate_in_another_currency_is_rejected` | Test result | Rejected | Accepted | Local | No | **Local ✔** |
| FEE-03 | Fee estimates are **not** written to the product table (no columns exist without a migration) | Code inspection: no Agent Central job calls `fee_estimates()` | Source review | No writer | Product fee fields overwritten | Local | No | Code inspection only (no dedicated test) |
| FEE-04 | For the sample, fee amounts and currency match Seller Central's fee preview for the same price | T-07 (**no repository command exists**; see the test plan) | Snippet output; Seller Central fee preview | Match per field, or the difference explained by a different estimate price (`your_price` / `sales_price`) | Unexplained mismatch | Live | No | Untested |
| FEE-05 | Prices without a documented currency (listings `price`) are never used | `test_1_listings_…` asserts `current_price` None | Test result | Not stored | Stored | Local | Yes (B) | **Local ✔** |

## 8. Freshness, timestamps and data provenance

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| FRS-01 | Job results keep `source` (documented `snapshot_date`, day precision) separate from `retrieval` (`retrieved_at`, `provider_generated_at`) | `test_1_listings_sync_maps_documented_fields_and_keeps_times_apart` | Test result | Both blocks present and distinct | Merged | Local | Yes (B) | **Local ✔** |
| FRS-02 | An old `snapshot_date` makes the category stale despite a recent sync (listings > 3 days, inventory > 2 days: our rule) | `test_13_old_snapshot_date_makes_the_category_stale_despite_a_recent_sync`, `test_13_recent_snapshot_date_is_dated_and_fresh` | Test results | As stated | "Fresh" | Local | Yes (B) | **Local ✔** |
| FRS-03 | A null `snapshot_date` means "Amazon source date unknown" | `test_12_null_fields_stay_unknown` | Test result | `source_status` unknown | A date filled in | Local | Yes (B) | **Local ✔** |
| FRS-04 | `generated_at` and retrieval times are never used as freshness or observation time. The vendor confirms `generated_at` is a UTC response timestamp | `test_13_…`, `test_14_…` | Test results | Never used | Used | Local | Yes (B, W) | **Local ✔** (an optional UTC-offset check is plan P5) |
| FRS-05 | The staleness limits (`SOURCE_STALE_AFTER_DAYS` in `backend/app/services/freshness.py`) are reviewed against the vendor's documented refresh cadence | Compare with VEN-04 answer | Review note | Limits consistent, or changed in an authorised code milestone | Limits contradict the vendor cadence | Vendor + Local | Yes (B) | **Open** (VEN-04) |
| FRS-06 | Real `snapshot_date` values are plausible: not in the future, and lag recorded | T-03, T-04 | Result `source` blocks | Recorded; none in the future | Future dates; nonsense dates | Live | Yes (B) | Untested |

## 9. Pagination, incomplete reads and duplicate detection

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| PAG-01 | A `next_offset` chain reads every page in order | `test_3_next_offset_chain_reads_every_page_in_order` | Test result | As stated | Pages skipped | Local | Yes (B) | **Local ✔** |
| PAG-02 | `more_rows_possible: true` with no next offset is **partial**: nothing saved, alert | `test_4_more_rows_without_next_offset_is_partial_and_saves_nothing` | Test result | Partial; alert `agent_central:incomplete:<what>` | Saved as complete | Local | Yes (B) | **Local ✔** |
| PAG-03 | The documented offset maximum (10,000) is never exceeded; reaching it makes the read partial | `test_5_offset_limit_is_never_exceeded` | Test result | As stated | Offset > 10,000 requested | Local | Yes (B) | **Local ✔** |
| PAG-04 | A full page without paging information is treated as incomplete | `test_6_full_page_without_pagination_is_treated_as_incomplete` | Test result | Partial | Complete | Local | Yes (B) | **Local ✔** |
| PAG-05 | The same key on two pages, or pagination that doesn't advance, is suspect | `test_7_same_key_on_two_pages_is_suspect_and_saves_nothing`, `test_7_pagination_that_does_not_advance_is_suspect`, `test_9_malformed_pagination_block_is_suspect` | Test results | Suspect | Saved | Local | Yes (B) | **Local ✔** |
| PAG-06 | Live reads report `complete: true` and their page count | T-03..T-05 result JSON | Result JSON | `complete` true; `pages` recorded | `partial` without explanation | Live | Yes (B) | Untested |
| PAG-07 | Rows **skipped** by an offset that shifts while paging can't be detected. The vendor confirms offset paging is **not snapshot-stable** | VEN-09 (answered); plan P6 marks multi-page snapshots `possibly_incomplete_paging` | Vendor statement; test after P6 | Limitation reported in every multi-page result | Multi-page result presented as certainly complete | Vendor + Local | No below 1,000 rows (a single request); Yes (B) above | **Confirmed limitation; reporting Local ✔** (2026-10-31): `test_3_…` asserts `paging.possibly_incomplete` |

## 10. Rate limits, retries, timeouts and error handling

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| ERR-01 | `rate_limited` / 429 uses the vendor-documented `Retry-After` when present (delta-seconds or HTTP date), with jitter, capped at `AGENT_CENTRAL_MAX_WAIT_SECONDS` in-process and 3,600 s for the shared block; it falls back to bounded exponential backoff without the header; attempts stay bounded; the block is shared by every process. `X-RateLimit-*` values are logged as integers only and never used to retune the bucket (units undocumented) | Plan P4 tests, replacing `test_19_rate_limited_retries_are_bounded_and_ignore_retry_after`; keep `test_19_a_rate_limited_sync_fails_without_a_retry_storm` | Test results | As stated | Unbounded wait; header trusted without a cap; retry storm | Local, after the code change | Yes (B) | **Local ✔** (2026-10-31): `test_19_*` for seconds, HTTP date, invalid or missing (fallback), over budget, bounded retries, and integer-only header logging |
| ERR-02 | `quota_exceeded` is distinct from `rate_limited`: never retried in the call; blocks for `max(Retry-After, 60 s)` when present, else `AGENT_CENTRAL_QUOTA_BLOCK_SECONDS`, capped at 3,600 s; the message names the basis | `test_19_quota_exceeded_is_not_retried_and_blocks_every_process`, `test_quota_block_is_configurable_and_bounded`, plus new header tests | Test results | As stated | Retried; unbounded | Local | Yes (B) | **Local ✔** (2026-10-31): `test_19_quota_exceeded_uses_retry_after_with_a_floor_and_is_not_retried`, `test_19_quota_exceeded_without_retry_after_blocks_every_process` |
| ERR-03 | Timeouts and connection errors are retried a bounded number of times, then the run fails cleanly | `test_20_timeouts_and_connection_errors_are_bounded`; offline T-10 | Test result; T-10 output | `AgentCentralUnavailable`, failed run, nothing saved | Hang; partial save | Local (+ offline T-10) | Yes (B) | **Local ✔** |
| ERR-04 | `upstream_unavailable` / `internal_error` / 5xx are retried with bounds | `test_21_upstream_failures_are_retried_then_recover`, `test_21_upstream_failures_exhaust_the_bounded_retries` | Test results | As stated | Unbounded | Local | Yes (B) | **Local ✔** |
| ERR-05 | An undocumented status or error code is permanent, not retried, and the body is not echoed | `test_22_undocumented_status_or_code_is_permanent_and_not_echoed` | Test result | As stated | Retried; body logged | Local | Yes (B) | **Local ✔** |
| ERR-06 | Malformed envelopes (missing `data`/`meta`, wrong version, not JSON, other marketplace) are suspect | `test_9_malformed_envelopes_are_suspect_and_save_nothing` | Test result | As stated | Saved | Local | Yes (B) | **Local ✔** |
| ERR-07 | Every error observed during the live trial is recorded with its classification. Rate limits are **not** provoked deliberately | T-08 | Trial log excerpt; job runs | Each error classified as in ERR-01..06 | An unclassified or misclassified error | Live | No (recorded) | Untested |

## 11. Dashboard data-source labels and mock/live separation

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| DSH-01 | `/api/status` reports provider `agent_central`, `read_only: true` and the unsupported categories; the notice says read-only | `test_status_reports_provider_read_only_and_unsupported_data` | Test result | As stated | Missing | Local | Yes (B) | **Local ✔** |
| DSH-02 | Mock mode is labelled `MOCK DATA` and is unaffected by `AMAZON_PROVIDER` | `test_status_in_mock_mode_labels_mock_data`, `test_mock_mode_ignores_the_provider_and_keeps_mock_clients` | Test results | As stated | Mixed | Local | Yes (B) | **Local ✔** |
| DSH-03 | Live mode never falls back to mock data or to another provider | `test_missing_key_is_not_configured_and_never_falls_back_to_mock` | Test result | No products; `IntegrationNotConfigured` | Mock data shown | Local | Yes (B) | **Local ✔** |
| DSH-04 | Header pill "LIVE · AGENT CENTRAL (READ-ONLY)"; key check shown "not passed"; account health and PPC "not available"; a failed sync shown as failed | Browser smoke of 2026-10-31 (26/26; **script not in the repository**) | Recorded smoke output | As stated | Any missing | Local (observation) | Yes (B) | **Observed ✔** (not re-runnable from the repo) |
| DSH-05 | During the trial, with real data, every tab shows live data only, correctly labelled; no SKU with the `MOCK-` prefix appears | T-11 | Screenshots; DB query `data_source` | Only `live` rows; labels as DSH-04 | Any mock row or label | Live | Yes (B) | Untested |
| DSH-06 | When the provider fails, the dashboard shows the category as failed and keeps the last successful data with its sync time | T-10 (offline) | Screenshots | As stated | Shown as fresh; data blanked or replaced | Local (offline, live mode) | Yes (B) | **Observed ✔** for a first-sync failure; untested with prior data |

## 12. Account Health limitations

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| AH-01 | Account health is unsupported: an explicit error, no snapshot written, and the account-health gate stays closed | `test_23_account_health_is_unsupported_and_the_gate_stays_closed`; `test_no_account_health_endpoint_exists_in_the_spec` | Test results | As stated | Any estimate | Local | Yes (B) | **Local ✔** |
| AH-02 | Account health is never inferred from listings, suppressions, sales or other metrics | Code review of `live_agent_central.py` / `reader.py` | Review note | No derivation exists | Any derivation | Local | Yes (B) | **Local ✔** (code inspection) |
| AH-03 | Real account health needs another data source (e.g. an own SP-API Seller Performance read, or manual entry). Until then every live write stays impossible | Out of scope for Agent Central | — | Documented | — | **Unsupported** | Yes (W) | Documented |
| AH-04 | PPC isn't built for Agent Central in this phase; it is shown as "not available" | `test_23_ppc_is_not_built_for_agent_central_and_returns_nothing` | Test result | As stated | Mock or guessed data | Local / **Unsupported (this phase)** | No | **Local ✔** |

## 13. Security, logs, credentials and emergency-stop safeguards

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| SEC-01 | The key never appears in logs, errors, the database, `/api/status` or `repr` | `test_25_key_never_appears_in_logs_errors_database_or_api` | Test result | Absent | Present | Local | Yes (B) | **Local ✔** |
| SEC-02 | Redaction scrubs `ac_live_…` keys and bearer values | `test_25_redaction_scrubs_agent_central_keys_and_bearer_values` | Test result | Scrubbed | Visible | Local | Yes (B) | **Local ✔** |
| SEC-03 | The mock lock refuses `AGENT_CENTRAL_*` and `AMAZON_PROVIDER` | `test_mock_lock_refuses_agent_central_settings` | Test result | Refused | Accepted | Local | Yes (B) | **Local ✔** |
| SEC-04 | The transport sends only GET, only to `mcp.agentcentral.to`, with no redirects; the adapter has no mutating method | `test_24_http_client_exposes_only_get_and_transport_refuses_other_methods_and_hosts`, `test_24_adapter_classes_have_no_mutating_methods` | Test results | As stated | Any other method or host | Local | Yes (B) | **Local ✔** |
| SEC-05 | A price change through this provider is refused before anything is sent | `test_24_a_price_change_is_refused_before_anything_is_sent`, `test_24_guarded_wrapper_refuses_a_provider_without_a_write_method` | Test results | Refused; zero requests | Request sent | Local | Yes (B) | **Local ✔** |
| SEC-06 | During the trial the live-mutation switches are off: `live_mutations_enabled: false`, `live_mutations_armed: false`, no scopes | T-00 (`python -m app.cli status`) | CLI output | As stated | Any switch set | Live (configuration) | Yes (A, B) | Untested |
| SEC-07 | The emergency stop is **on** for the whole trial (defence in depth: it blocks writes, not reads) | T-00 (`emergency-stop on`, `emergency-stop status`) | CLI output | `active: true` throughout | Off | Live (configuration) | Yes (A, B) | Untested |
| SEC-08 | Credential procedure: the key is entered only into the operator's own session, never into chat, the repository, `backend/.env` or shell history, and can be revoked at Agent Central at once | Review of the procedure (test plan §3) and the operator's confirmation | Signed-off procedure | Followed | Key in chat, repository, a file or history | Live (process) | Yes (A) | **Open** |
| SEC-09 | After the trial, no log, database or output contains the key | T-12 | Scan output | Zero matches | Any match: revoke the key immediately | Live | Yes (C) | Untested |
| SEC-10 | Only allowlisted read endpoints were called; no write was attempted anywhere | T-12 | Log excerpt `agent_central endpoint=…`; `price_operations` count; audit query | Endpoints ⊆ {account, listings, inventory, orders, order_items, offer_listings, fee_estimates}; 0 price operations; no `ReadOnlyViolation` | Anything else | Live | Yes (B, C) | Untested |

## 14. Operational readiness and rollback

| ID | Requirement | Verification method | Required evidence | Pass criteria | Failure criteria | Where | Blocking | Status |
|---|---|---|---|---|---|---|---|---|
| OPS-01 | The trial uses its own `DATA_DIR` and `LOG_DIR` outside the repository; the demo database `backend/data/fba_mock.db` (and WAL/SHM) is untouched | T-00 (`status` shows the database path); compare file timestamps before and after | `status` output; timestamps | Trial DB under the trial folder; demo files' timestamps unchanged | Trial writes into `backend/data` | Live (configuration) | Yes (A) | Untested |
| OPS-02 | The scheduler is not running; every sync is started by hand | T-00 (`SCHEDULER_ENABLED` unset/false; no `scheduler` command started) | Process list; `status` | No scheduler | Scheduler active | Live (configuration) | Yes (A) | Untested |
| OPS-03 | The machine has room: on 2026-10-30 a test run failed with only 30 MB free on C: (and about 137 MB free RAM) | Check free disk and RAM before starting | Free-space reading | ≥ 2 GB free disk (our recommendation); other heavy programs closed | Below that | Local | Yes (A) | **Open** (≈1 GB free after cleanup on 2026-10-30) |
| OPS-04 | The exact code version is identified. The work is **uncommitted** on HEAD `06be1cb`, and most new files are untracked, so `git diff` alone doesn't cover it | Preferred: a commit made with the owner's explicit approval before the trial. Otherwise, in Git Bash from the repository root: `git rev-parse HEAD` and `git ls-files -m -o --exclude-standard \| sort \| xargs sha256sum > <trial folder>/code-manifest.txt` (read-only; touches neither the index nor the working tree) | Commit hash, or HEAD plus the manifest file | Recorded before T-01 | Not recorded | Local | Yes (A) | **Open** |
| OPS-05 | After the trial the trial database is backed up for the record | T-14 (`python -m app.cli backup-db --dest <folder>`) | Backup path and verification output | Verified backup | None | Live | No | Untested |
| OPS-06 | Rollback returns the machine to mock mode: environment variables removed, processes stopped, key revoked or rotated if needed | T-14; `python -m app.cli status` shows `app_mode: mock` in a fresh shell | CLI output | As stated | Live settings remain | Live | Yes (C) | Untested |
| OPS-07 | The client receives an honest summary: what matched, what did not, what is unsupported, and which blockers remain | Gate C report | The report | Delivered; every failed or untested item named | Overstated results | Live | Yes (C) | Untested |

---

## Summary by state (2026-10-31)

### 1. Already tested locally (local fakes or code inspection; not proof of live compatibility)
* **Local ✔ (tests):** AUTH-01, AUTH-02 (local part), AUTH-03, AUTH-04, AUTH-07, AUTH-08, LST-01, LST-02, LST-03, INV-01..04, ORD-01..06, ORD-09, PRC-01..04, PRC-07 (partly), FEE-01, FEE-02, FEE-05, FRS-01..04, PAG-01..05, ERR-02 (fixed block), ERR-03..06, DSH-01..03, AH-01, AH-04, SEC-01..05. The tests for AUTH-01, AUTH-03 and the old ERR-01 behaviour (`Retry-After` ignored) cover a design the refreshed contract supersedes; they stay valid until the AUTH-10 / ERR-01 code change replaces them.
* **Code inspection only:** AH-02, FEE-03. **LST-04 has no test (a gap).**
* **Observed in a browser smoke whose script is not in the repository:** DSH-04, part of DSH-06.

### 1b. Verified in the refreshed OpenAPI (documentation only; not yet implemented)
* VEN-01, VEN-02: the `tool_access`, `key_scope` and `permissions` semantics.

### 1c. Requiring a future code change (plan in AGENT_CENTRAL_ADAPTER.md §8.6)
* AUTH-05, AUTH-10, AUTH-11, AUTH-12;
* ERR-01, plus the `Retry-After` part of ERR-02;
* PAG-07 reporting (P6), the optional FRS-04 UTC check (P5);
* status-page wording (P7);
* the spec pin in the tests (P1).

### 2. Awaiting vendor clarification
* **Blocking Gate A:**
  * VEN-12: the written response on file, as the primary source for the vendor-only answers;
  * VEN-04 residual (`data_through`, the `snapshot_date` basis, the `freshness_state` values), which needs a reviewer decision on criticality;
  * VEN-05 residual (header units; the quota duration without `Retry-After`).
* **Answered since 2026-10-30:** VEN-01 and VEN-02 (verified in the OpenAPI); VEN-05 and VEN-09 (vendor statements); VEN-04 in part (vendor statement).
* **Needs the owner's approval:** VEN-13 (decisions D1–D3).
* **Open, but not blocking a REST-only trial:** VEN-14 (MCP enforcement; side-effect tool names).
* **Blocking order acceptance:** VEN-06.
* **Non-blocking:** VEN-07, VEN-08, VEN-09 / PAG-07.
* **Depends on VEN-04:** FRS-05.
* **Record-keeping:** VEN-03 (the email is missing).
* **From the client, not the vendor:** VEN-10 (authorisation) and VEN-11 (cost confirmation).

### 3. Requiring a live read-only trial
* AUTH-02 (live part), AUTH-05 (a code change after VEN-01/02), AUTH-06, AUTH-09
* LST-05, LST-06, INV-05, INV-06, ORD-07, ORD-08
* PRC-05, PRC-06, FEE-04, FRS-06, PAG-06, ERR-07
* DSH-05, DSH-06 (with prior data)
* SEC-06..SEC-10
* OPS-01, OPS-02, OPS-05..OPS-07
* **Before the trial, locally:** OPS-03 and OPS-04.

### 4. Unsupported: another data source is needed
* **Account health (AH-03):** blocks every live write.
* **PPC (AH-04):** not built for this provider in this phase.
* **Brand, size variations, listing issues and suppression detail (LST-07).**
* **Fee estimates in the product table (FEE-03):** a migration would be needed.
* **Write verification:** no observation time exists (PRC-04).

---

## Acceptance gates

A gate is passed only when every item marked blocking for it is **Pass**. If the vendor or the client cannot provide a required answer, the gate stays closed and the item is recorded as a blocker. It is never waived.

### Gate A: before the trial
| Condition | Items |
|---|---|
| Vendor documents how read-only is verified (now `tool_access`, verified in the OpenAPI 2026-10-31), with the written response on file | VEN-01, VEN-02, VEN-12 |
| Vendor clarifies the critical timestamp and rate-limit questions | VEN-04, VEN-05, VEN-12 |
| The client explicitly authorises the connection (and the cost) | VEN-10, VEN-11 |
| Approved test key and a secure credential-handling procedure | SEC-08 |
| Test plan and emergency-stop procedure reviewed; safe configuration ready | SEC-06, SEC-07, OPS-01..OPS-04, VEN-13, this checklist and the test plan reviewed by the client |

**Current state (2026-10-31): Gate A is closed.** VEN-01 and VEN-02 now pass as documentation, but these remain open:
* VEN-04 (residual; reviewer decision needed);
* VEN-05 (residual);
* VEN-10 and VEN-11 (client authorisation and cost);
* VEN-12 (the written response on file);
* VEN-13 (decisions D1–D3);
* SEC-08 (credential procedure);
* OPS-03 (disk space);
* OPS-04 (code-version pinning);
* the AUTH-05/AUTH-10 code change, without which T-02 can't be run.

### Gate B: during the trial
| Condition | Items |
|---|---|
| Authentication and permission verification pass | AUTH-02 (live), AUTH-05, AUTH-06, AUTH-09, AUTH-10, AUTH-11, AUTH-12 |
| Sampled live data matches Seller Central within documented freshness limits | LST-05, INV-05, INV-06, ORD-07, ORD-08, PRC-05, FRS-05, FRS-06, PAG-06 |
| Errors and incomplete reads are clearly reported | ERR-07, DSH-06, PAG-06 |
| Mock data never appears in live mode | DSH-05 |
| No marketplace write is attempted | SEC-06, SEC-07, SEC-10 |

### Gate C: after the trial
| Condition | Items |
|---|---|
| Results and discrepancies documented | Trial record (test plan §6), OPS-05 |
| Unsupported features clearly identified | Summary group 4 above, in the client report |
| No unresolved critical security or data-integrity issue | SEC-09, SEC-10; every Gate B failure has a recorded cause and decision |
| The client receives an honest summary | OPS-07; rollback OPS-06 |
