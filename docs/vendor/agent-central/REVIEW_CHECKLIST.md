# Agent Central specification review checklist

Fill in one copy per vendor file (e.g. `REVIEW-openapi-v1-<date>.md`) before any adapter code relies on it.
* **What to record:** for each item, record *documented* (with the exact location in the file), *not documented*, or *contradicts* (with the conflicting source).
* **Don't fill gaps:** a gap stays a gap; it isn't filled with an assumption.

**File reviewed:**
**Source and date (from SOURCES.md):**
**Reviewer / date:**

## 1. Schema completeness
- [ ] Every read operation we plan to use is present: listings, own offers/current prices, FBA inventory, orders (headers and items), ads performance
- [ ] Each has a complete request schema (path and query parameters, types, ranges, defaults)
- [ ] Each has a complete success-response schema (no untyped `object` where we need fields)
- [ ] Each has an error-response schema
- [ ] The version and stability rules are stated (the vendor's prose says: "read fields by name, tolerate new ones")

## 2. Required fields
- [ ] Fields marked required vs optional, for every field the adapter would map (SKU, ASIN, price and currency, quantities, order id and status, dates)
- [ ] Nullability is stated (null vs absent vs empty)
- [ ] Units and formats are stated (money as number or string, currency, date-time format and time zone)
- [ ] Enumerations listed (e.g. listing and order statuses)

## 3. Pagination and filtering
- [ ] Paging mechanism (limit/offset, cursor), ranges and defaults
- [ ] Next-page indicator and/or total count fields
- [ ] Ordering is stable across pages (or the documented risk is noted)
- [ ] Filters: names, semantics (e.g. order dates: purchase date vs last-updated), inclusive or exclusive bounds
- [ ] Behaviour when a list is truncated

## 4. Errors and rate limits
- [ ] Error codes and HTTP statuses match the documented set (`invalid_request`, `unauthorized`, `domain_not_enabled`, `connection_required`, `forbidden`, `not_found`, `rate_limited`, `quota_exceeded`, `upstream_unavailable`, `internal_error`) or the differences are listed
- [ ] 429 responses: body, headers (`Retry-After` or similar), burst vs quota
- [ ] Timeouts and upstream (Amazon) failures are distinguishable from our own errors
- [ ] Which errors are safe to retry

## 5. Authentication
- [ ] Auth scheme and header (the vendor's prose says: bearer key, server-side only)
- [ ] Key formats (no real key is recorded here)
- [ ] Key rotation and revocation behaviour (old key rejected with which error)

## 6. Permissions (must establish read-only)
- [ ] How permissions and scopes are expressed per area or tool
- [ ] Read-only enforcement is server-side for **REST** (documented error for a write)
- [ ] Read-only enforcement is server-side for **MCP** (documented error for a write tool)
- [ ] A way for the client to **confirm** a key is read-only (an endpoint or field). If none exists, the adapter must fail closed and this is a blocker

## 7. Timestamps and freshness
- [ ] For each read: is there a field for when the data was **observed at Amazon**? Its name and format
- [ ] Is there a separate sync or refresh time? Its name and format
- [ ] How stale data is indicated (and the documented cadence per data type)
- [ ] No field is treated as an observation time unless the specification says it is one. Retrieval time is **never** used as freshness

## 8. Unsupported and limited capabilities
- [ ] Account health: a documented endpoint or report download, **or** explicit confirmation that it's unsupported. If unsupported, the adapter reports "unsupported", never derived or empty data
- [ ] Operations that are only available over MCP, not REST (listed)
- [ ] Data limitations (e.g. active listings only, snapshots, attribution windows, excluded channels)
- [ ] Anything a marketing page claims that the specification doesn't contain (listed as unverified)

## 9. Outcome
- [ ] Operations confirmed for the adapter: …
- [ ] Gaps that block the adapter: …
- [ ] Gaps that limit it (documented as unsupported): …
- [ ] Capability matrix and gaps documents updated with the exact file and location: yes / no
