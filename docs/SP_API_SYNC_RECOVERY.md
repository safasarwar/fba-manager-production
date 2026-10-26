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

* The SP-API client retries 429, 5xx and network errors a bounded number of times (`SP_API_MAX_RETRIES`, default 4), within its wait budget. A 429 is retried only after the shared limiter's wait (see below), and only if that wait fits the budget.
* These errors are marked `job_retry = False`, so the job runner doesn't start another round of retries in the same run. A persistent 5xx therefore costs at most 5 requests per run, not 15.
* The scheduler waits a full job interval after a `failed`, `suspect` or `partial` run before trying again.
* **No request while holding the database write lock.** Before every SP-API request the job's session must have no uncommitted changes. The order sync commits each page, and the snapshots write only after their last page. A violation fails the run with `WriteTransactionHeld` before anything is sent.
* **Database busy.** If another process holds SQLite's write lock for more than 15 s, the attempt fails with `DatabaseBusy` and is rolled back. Saved order pages and their checkpoint are kept, and a listings or inventory snapshot saves nothing. The run isn't retried within the same run; the next scheduled run resumes.

## Rate limits shared between processes

The API server (**Run now**), the scheduler and `sp-api-check --confirm` all use **one allowance per operation**. It's stored in the database table `api_rate_limits`, never in a process's memory, so a restarted process or a second one can't assume capacity that's already been used.

* **Buckets:** one per SP-API operation (`sp_api:searchOrders`, `sp_api:searchListingsItems`, `sp_api:getInventorySummaries`). Each starts with Amazon's documented default rate and burst. Operations never block each other. One database belongs to one seller account and app, which is the scope Amazon applies its limits to.
* **Before each request**, one short transaction refills the bucket for the time that has passed and works out the wait: either the bucket is empty, or the operation is blocked after a 429.
  * If the wait is longer than `SP_API_MAX_WAIT_SECONDS`, nothing is reserved and the sync pauses with progress saved (`partial`).
  * Otherwise a token is reserved with a compare-and-set, so two processes can never take the same capacity, and the transaction is committed.
  * Only then does the client wait. No database transaction is held open while waiting or during the request.
* **Response headers:** `x-amzn-RateLimit-Limit` (requests per second) updates the stored rate for every process; missing or invalid values are ignored. Amazon doesn't report burst sizes, so the documented defaults are kept.
* **HTTP 429:** the bucket is emptied and the operation is blocked for **every process**:
  * until `Retry-After` (seconds or an HTTP date, capped at 1 hour);
  * or, without a usable header, for one refill interval or the client's backoff delay, whichever is longer.
  * The retry then waits in the limiter. For `searchOrders` the refill interval (about 3 minutes) exceeds the 120 s budget, so the run pauses instead of sending a retry that is bound to fail.
* **Failing safe:** if the shared state can't be read or written (database error, a lock held too long, or a reservation that keeps losing to other processes), **no request is sent**. The call fails as a rate-limit error and the sync pauses. There's no fallback to a per-process limiter.
* **Cancellation:** waiting for a slot happens in slices of 1 s inside jobs. A stop request, watchdog timeout or lost lock ends the wait, nothing is sent, and the reserved slot is returned.
* **Stale state and crashes:** time is the computer's clock. A process that crashed after reserving a slot only makes the others wait until the bucket refills. An expired 429 block is ignored, and if the clock moves backwards no refill credit is given.

## Cancellation (timeouts, stop requests, lost locks)

* Every sync checks in before each page request and before a snapshot's write phase, and every save is checked too. A cancelled run therefore sends no further requests and saves nothing more. The cause can be the watchdog (`JobTimedOut`, see `SCHEDULING.md`), a scheduler stop (`interrupted`) or a lost lock (`LockLostError`).
* **Orders** keep every page saved before the cancellation, together with its checkpoint. The next run resumes from the last saved page.
* **Listings and FBA inventory** snapshots save nothing when cancelled. The next run starts again from page 1.

## Known limitations

* **Unverified formats.** Response formats come from Amazon's documentation and haven't been checked against real responses (see `SP_API_SCHEMA_ASSUMPTIONS.md`).
* **Token re-use assumption.** Requests made with a `paginationToken` re-send the original filters; Amazon documents only that `includedData` may change between pages.
* **Rate limits are shared only between processes on the same database file.** Two separate installations using the same seller account and app don't coordinate. The limits also assume the machine's clock is reasonably accurate.
* **No schema migrations.** Existing SQLite files keep their original column constraints, because `create_all` doesn't alter tables. A live database should start fresh, and Alembic migrations are still to do.
