# Live SP-API syncs: progress, recovery and data rules

Applies only when `APP_MODE=live`. Mock mode uses the original mock jobs and is unaffected. Everything here is **read-only**:
* All requests are GET, and only `searchListingsItems`, `searchOrders` and `getInventorySummaries` are allowed.
* Buyer and recipient data are never requested.
* Pricing and account-health reads stay disabled.

Nothing has been run against a real account yet. All behaviour below is tested against a scripted fake Amazon.

## Job outcomes

| Status | Meaning |
|---|---|
| `succeeded` | The sync is complete and every record validated |
| `partial` | Progress was saved but more data remains (rate-limit budget or page cap). The next run resumes. Not a success: the data set is incomplete. The API answers 202. |
| `suspect` | Data was refused (malformed record, wrong currency, pagination loop, count mismatch, implausibly empty). Nothing from the offending page or snapshot was saved, and a critical alert is raised. |
| `failed` | An error (network/5xx after bounded retries, auth, a database error). Saved progress is kept. |

## Orders: incremental and resumable

* **Windows** are based on `lastUpdatedTime`. The first sync covers the last 60 days. After that, each window is `[watermark − 15 min, now − 3 min]`.
  * The window end is fixed when the window opens. Changes made while paging land in the next window.
  * The 15-minute overlap re-reads borderline updates.
  * The end lags `now` by 3 minutes because Amazon requires `lastUpdatedBefore` to be at least 2 minutes in the past.
* **Atomic checkpoint.** Each page's orders and the next pagination token are committed in one database transaction. The checkpoint can therefore never point past data that wasn't saved. After a crash, a database error or a rejected page, the next run continues from the last saved page. *(Tested by `test_database_failure_never_advances_checkpoint_past_unsaved_data` and `test_interrupted_pagination_resumes_from_checkpoint`.)*
* **Watermark.** It advances to the window end only after the window's last page has been saved.
* **Idempotency.**
  * Orders are upserted by order ID, and an order's lines are replaced, never appended. Re-reading a page or an overlapping window never duplicates rows.
  * The same order appearing on two pages keeps its latest state.
* **Expired or invalid pagination tokens.** Amazon says tokens expire after 24 hours.
  * A saved token older than 23 hours isn't used at all.
  * If Amazon rejects a token (HTTP 4xx), the window restarts from page 1, at most once per run. Pages already saved are simply re-read.
* **Pagination loop.** A `nextToken` that was already used makes the run `suspect`. Pages saved earlier in the window are kept, and the checkpoint stays on the last good page.
* **Rate limits.** `searchOrders` allows about 1 call every 3 minutes after a burst of 20. When the client's wait budget (`SP_API_MAX_WAIT_SECONDS`) is used up, the run ends as `partial` with everything so far saved. A run is also capped at 50 pages. If a window stays open for more than 6 hours, an "Order sync is behind" alert is raised.
* **First live sync.** If it finds no orders at all, it's `suspect`.

## Listings and FBA inventory: all-or-nothing snapshots

* All pages are fetched and validated **before** anything is written. Then everything is saved in one transaction.
* An interruption, a malformed record, a pagination loop or a page-limit hit saves **nothing**, and the next run starts again from page 1. Inventory tokens expire after 30 seconds, so a later resume isn't possible anyway.
* **Listings:**
  * the number of unique SKUs must equal Amazon's `numberOfResults`
  * more than 1,000 SKUs (the documented `searchListingsItems` ceiling) is `suspect`, because a Reports API sync would be needed
  * a SKU seen on two pages keeps its most recently updated version
* **Inventory:** a SKU on two pages is `suspect`.

## Bad data

`require_clean()` runs on every page. A single rejected record makes the run `suspect`, and nothing from that page is saved, so partial data is never presented as a complete sync. Rejection reasons name the record and the rule broken, never field values or personal data.

## Currency

Phase 2 supports only the US marketplace. Any amount (order total, line price or listing price) whose currency isn't `USD` rejects the record, which makes the run `suspect`. Nothing is converted or assumed to be USD.

## Order totals are not revenue

`orders.order_total` holds Amazon's `proceeds.grandTotal` **as reported**, and missing totals stay `NULL`. Until the tax and shipping treatment is confirmed, live mode:
* returns `revenue: null` from `/api/orders/summary` and `/api/overview`
* sets TACoS to `null`
* reports the sum separately as `order_total`, with an explanatory note and a count of orders without a total

The dashboard says revenue isn't shown for live data.

## FBA inventory quantities

* Working, shipped and receiving inbound quantities are stored separately (`inventory_details`), exactly as reported. Missing means `NULL`, never 0.
* `inventory_snapshots.inbound` holds an **estimate** for live data: shipped + receiving, excluding working. If either part is unreported, the estimate is `NULL`.
* The estimate is labelled `inbound_basis = "estimated_shipped_plus_receiving"` and shown as "(est.)" in the dashboard.
* It is **never** added to fulfillable stock or days of cover. It's used only to reduce the suggested reorder quantity.
* An unreported fulfillable quantity gives inventory status `unknown`, with no reorder suggestion.

## Retries

* The SP-API client retries 429, 5xx and network errors a bounded number of times (`SP_API_MAX_RETRIES`, default 4), within its wait budget.
* These errors are marked `job_retry = False`, so the job runner doesn't start another round of retries in the same run. A persistent 5xx therefore costs at most 5 requests per run, not 15.
* The scheduler waits a full job interval after a `failed`, `suspect` or `partial` run before trying again.

## Cancellation (timeouts, stop requests, lost locks)

* Every sync checks in before each page request and before a snapshot's write phase, and every save is checked too. A cancelled run therefore sends no further requests and saves nothing more. The cause can be the watchdog (`JobTimedOut`, see `SCHEDULING.md`), a scheduler stop (`interrupted`) or a lost lock (`LockLostError`).
* **Orders** keep every page saved before the cancellation, together with its checkpoint. The next run resumes from the last saved page.
* **Listings and FBA inventory** snapshots save nothing when cancelled. The next run starts again from page 1.

## Known limitations

* **Unverified formats.** Response formats come from Amazon's documentation and haven't been checked against real responses (see `SP_API_SCHEMA_ASSUMPTIONS.md`).
* **Token re-use assumption.** Requests made with a `paginationToken` re-send the original filters; Amazon documents only that `includedData` may change between pages.
* **Rate limits are tracked per process.** Two processes syncing at once may be throttled; this is handled by retries and the `partial` outcome.
* **No schema migrations.** Existing SQLite files keep their original column constraints, because `create_all` doesn't alter tables. A live database should start fresh, and Alembic migrations are still to do.
