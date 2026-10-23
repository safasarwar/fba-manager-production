# Data freshness and reorder recommendations

## Data freshness (stale-data warnings)

Each dashboard data category is refreshed by one sync job. Freshness is computed by `backend/app/services/freshness.py` from the job history (`job_runs`) and returned in `GET /api/status` as `freshness`.

| Category | Job | Sync interval | Stale after (2× interval) |
|---|---|---|---|
| Listings | `sync_catalog` | 360 min | 12 h |
| Orders | `sync_orders` | 30 min | 60 min |
| FBA inventory | `sync_inventory` | 60 min | 2 h |
| Pricing | `sync_pricing` | 60 min | 2 h |
| Account health | `check_account_health` | 360 min | 12 h |
| PPC | `sync_ppc` | 360 min | 12 h |

**Threshold.** `STALE_AFTER_FACTOR = 2`, so one missed scheduled run is tolerated. Age is measured from the **completion time of the latest successful sync**, never from the latest attempt. Ages are calculated on the server and timestamps are returned in UTC; the dashboard shows them in the viewer's local time.

| Status | When |
|---|---|
| `fresh` | Last success is within the threshold, and no failed or partial attempt came after it |
| `stale` | Last success is older than the threshold |
| `failed` | A failed or suspect attempt is newer than the last success (even if that success is recent), or no sync has ever succeeded |
| `partial` | A partial (incomplete, progress saved) attempt is newer than the last success |
| `never_run` | The job has never run, so freshness is unknown |
| `unknown` | The last success has no completion time. No age is invented. |

Skipped (`skipped_locked` / `skipped_duplicate`) and still-running jobs don't count as attempts.

**In the dashboard:**
* A warning panel lists every category that isn't fresh.
* Each tab shows a "Data freshness" line for the categories it depends on.
* The Automation tab shows "Last attempt" and "Last success" separately.

**Refresh button.** It now reloads `/api/status`, and with it the freshness panel and header counts. Before this change, the `useApi` hook never re-ran for a stable loader such as `api.status`, so Refresh only reloaded the current tab.

**Note on the demo database.** Its jobs last ran when it was seeded or synced, so it correctly shows as stale until the jobs run again (Automation → Run now, or a scheduler pass).

## Reorder recommendations

Implemented in `backend/app/services/inventory.py` (`replenishment_decision`). Defaults: lead time 30 days, safety 14, target cover 60.

* **Sales rate** = units sold in the last 30 days (excluding cancelled orders) ÷ 30.
* **Reorder point** = sales rate × (lead + safety days), rounded up.
* **Order-up-to level** = sales rate × (lead + safety + target days), rounded up. This is a *target stock level*, not an order quantity (`order_up_to_qty`).
* **A replenishment is recommended only when sellable (fulfillable) stock is at or below the reorder point.** Then `recommended_order_qty` = order-up-to − (sellable + inbound), never below 0.
* **Inbound units are never counted as sellable.** They don't affect whether a reorder is triggered; they only reduce the quantity. If inbound already covers the gap, the quantity is 0 ("covered by inbound").
* **Above the reorder point:** `reorder_triggered = false` and `recommended_order_qty = 0` ("not needed").
* **Missing or negative sellable stock, or no sales in 30 days:** `reorder_triggered = null` and `recommended_order_qty = null` ("n/a"), with `recommendation_note` explaining why.
* **Exactly at the reorder point:** the status shows **low**, never healthy.

**Example** (1 unit/day → reorder point 44, order-up-to 104):

| Sellable stock | Inbound | Result |
|---|---|---|
| 45 | 0 | not needed (0) |
| 44 | 0 | order 60 |
| 10 | 0 | order 94 |
| 0 | 0 | order 104 |
| 40 | 10 | order 54 (trigger uses the 40 sellable only) |
| 0 | 500 | triggered, covered by inbound (0) |
| missing | any | n/a: can't calculate |
