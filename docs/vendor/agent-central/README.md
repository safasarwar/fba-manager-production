# Agent Central: vendor material intake

This folder holds **original vendor material only**: specifications and the vendor's written answers, exactly as received. The read-only adapter (milestone S5b) is built against these files and nothing else.
* **Status (2026-10-31):** the adapter is built from `openapi-v1.json` (2026-10-30) and tested against local fakes only.
* **New contract:** the vendor corrected `/v1/account`, and the current public contract is `openapi-v1-2026-10-31.json`. It documents `tool_access`, which is how a client tells that a key is read-only.
* **What still blocks it:** the adapter's start-up key check hasn't been rebuilt on that contract yet, so it still refuses every key. The plan is in [../../AGENT_CENTRAL_ADAPTER.md](../../AGENT_CENTRAL_ADAPTER.md) §8.6; the remaining blockers are in [../../AGENT_CENTRAL_GAPS.md](../../AGENT_CENTRAL_GAPS.md).

**Never put an API key, connector URL, token or any other credential in this folder, or anywhere in the repository.** Before saving output produced with a key, check that the key doesn't appear in it.

## Materials required

| # | Material | Suggested file name | Status |
|---|---|---|---|
| 1 | **REST OpenAPI specification** (the vendor names `https://mcp.agentcentral.to/v1/openapi.json`), unmodified | `openapi-v1.json` (2026-10-30, superseded), `openapi-v1-2026-10-31.json` (current) | **Both received** (see [SOURCES.md](SOURCES.md)). Reviewed: [REVIEW-openapi-v1-2026-10-30.md](REVIEW-openapi-v1-2026-10-30.md); changes: [CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md](CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md) |
| 2 | **MCP read-tool definitions and schemas**: the `tools/list` output (names, descriptions, `inputSchema`, any output schema) for the read tools for listings, own offers/prices, FBA inventory, orders and ads performance. Produced by the account owner with a **read-only** key; save the output only | `mcp-tools-<YYYY-MM-DD>.json` | not received |
| 3 | **Authentication and permission scopes**: key types, how scopes are set per area or tool, whether read-only is enforced server-side for REST **and** MCP, and how a client can confirm that a key is read-only | `auth-and-scopes-<YYYY-MM-DD>.md` (vendor text or answer) | **Answered for the REST key check:** `tool_access` in the 2026-10-31 OpenAPI (verified), and the vendor's written response (**not on file**; content known from the owner's summary). Whether MCP enforces the same configuration server-side: **not documented** |
| 4 | **Timestamp and freshness semantics** for each read: which field is the time the data was observed at Amazon, which is sync time, and how stale data is indicated | inside 1–2, or a vendor answer | **Partly answered by the vendor (not in the OpenAPI):** `generated_at` is a UTC response timestamp, not an Amazon observation time; `freshness_refreshed_at` marks completion of a targeted listing-offer observation, read together with its source and freshness states. **Still unknown:** `data_through`, the time-zone basis of `snapshot_date`, and the `freshness_state` / `freshness_request_state` values |
| 5 | **Pagination and rate limits**: limit/offset ranges, next-page and total fields, ordering stability; the 429 response body and headers (e.g. `Retry-After`) | inside 1, or a vendor answer | **Answered by the vendor (not in the OpenAPI, which still documents no 429 and no headers):** 429 carries `Retry-After`, `X-RateLimit-Limit` and `X-RateLimit-Remaining`; burst 120 requests/min per key, shared with MCP, with actual throughput possibly lower because of Amazon's limits; offset pagination is **not snapshot-stable**. **Still unknown:** the units of the `X-RateLimit-*` values, and how long `quota_exceeded` lasts |
| 6 | **Account health**: a documented endpoint or report-download path, **or** the vendor's explicit confirmation that it's unsupported | a vendor answer | not received |

Vendor answers to the due-diligence email go in `vendor-response-<YYYY-MM-DD>.md`, copied verbatim with sender and date.

## The vendor's written response on the `/v1/account` correction: NOT ON FILE

* **Status:** the response that confirmed the schema fix (received before 2026-10-31) is **not saved** in this folder.
* **What we know:** its content comes only from the account owner's summary in the S5d instruction (2026-10-31), and it has not been reconstructed.
* **To add it:** save it verbatim as `vendor-response-<date>.md`, with sender and date, and record it in [SOURCES.md](SOURCES.md).

**What the response says, per that summary.** These are vendor statements; each one is marked with whether the 2026-10-31 OpenAPI confirms it:

| Vendor statement | In `openapi-v1-2026-10-31.json`? |
|---|---|
| `tool_access.amazon_writes_enabled: false` and `tool_access.enabled_write_tools: []` together mean the key allows no Amazon-write tools | **Yes**: both fields are required, typed and described there |
| `key_scope` describes account coverage, not write access | **Yes** (field description; enum `tenant` / `marketplace` / `brand`) |
| `permissions` holds special capabilities and doesn't establish read-only status by itself | **Yes** (enum `agent_actions:read` / `fba_inbound:write`; "an empty array does not prove the key is read-only") |
| `enabled_state_side_effect_tools` lists local side effects that may create records or queue work without changing Amazon business state | **Yes**, in substance ("local workflow tools, such as targeted observation refreshes … do not write Amazon business state"). **The tool names are not enumerated** |
| `generated_at` is a UTC response timestamp, not an Amazon observation time | **No**: `ResponseMeta` is unchanged (date-time, no description) |
| `freshness_refreshed_at` records completion of a targeted listing-offer observation, to be read with its source and freshness states | **No**: no description in the schema |
| 429 responses include `Retry-After`, `X-RateLimit-Limit`, `X-RateLimit-Remaining` | **No**: no 429 response and no headers are documented |
| Burst 120 requests/min per key, shared with MCP; actual throughput may be lower | **No** |
| Offset pagination is not snapshot-stable | **No** (nothing about stability) |

## The vendor email of 2026-10-29: NOT ON FILE

* **Status:** `vendor-response-2026-10-29.md` does not exist. On 2026-10-30, a search of the whole user profile (`C:\Users\taj`, by file name and for "Agent Central" in .md/.txt/.eml/.msg files) found no copy. It has **not** been recreated from memory or from summaries.
* **To add it:** the account owner saves the original email here, verbatim with sender and date, and records it in [SOURCES.md](SOURCES.md).

**What the email reportedly says.** These are vendor statements, known only from the account owner's summary in a project instruction and **unverified**:
* REST `/v1` is read-only;
* MCP/CLI keys support configurable write permissions;
* live price and advertising changes use Amazon read-back;
* Seller Performance account-health reporting is unsupported.

**What the specification itself showed on 2026-10-30.** These are verified facts from `openapi-v1.json`, SHA-256 `4c64cc69…f67e6c27`; evidence in [REVIEW-openapi-v1-2026-10-30.md](REVIEW-openapi-v1-2026-10-30.md).
* **Updated for 2026-10-31:** the "Can a client tell?" row below is now **answered** by `tool_access` in `openapi-v1-2026-10-31.json`.
* **Unchanged:** every other row.

| Question | Verified in the specification | Not verifiable from it |
|---|---|---|
| Is REST read-only? | All 98 operations are `GET`; title "agentcentral read-only REST API" | Whether a key's *other* permissions (MCP/CLI) include writes |
| Can a client tell that a key is read-only? | `/v1/account` has `key_scope` and `permissions[]` | **Their values and meaning are undocumented** (blocking) |
| Account health | No account-health, seller-performance, policy or ODR endpoint exists | Whether it's unsupported everywhere (the email's claim) |
| Write verification via read-back | Live reads exist (offer listings, listing state, Ads entity state) | Any write behaviour; no read documents an observation time |
| Rate limits | Error codes `rate_limited` / `quota_exceeded` exist | Any 429 response, header (`Retry-After`) or quota window |

The adapter relies only on the right-hand side's absence: it treats everything undocumented as unknown (fail closed). No vendor statement is used as a technical specification.

## Rules for adding files
* **Record the source:** in [SOURCES.md](SOURCES.md) (create it on the first file), note for each file the original URL or sender, the retrieval or receipt date, and who added it.
* **Keep files unmodified.** Notes go in the review, not in the vendor file.
* **Review before use.** Each file is reviewed with [REVIEW_CHECKLIST.md](REVIEW_CHECKLIST.md) before any adapter code uses it.
* **Ask before any download.** Nothing here is downloaded, and Agent Central isn't contacted, without the account owner's separate authorisation.
