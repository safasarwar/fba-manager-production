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

## Account-health gate (no changes unless health is verified)

A real marketplace change (today only price changes) is sent only when account health is verifiably healthy. The rules live in one place, `backend/app/health_gate.py`. They apply in **mock and live mode** and read only the local database: the account-health snapshots that `check_account_health` writes, and that job's run history. The gate never contacts Amazon.

| State | When | Real changes |
|---|---|---|
| `healthy` | The **latest** snapshot is from the current mode, valid, not dated in the future (5 min of clock skew allowed) and at most 12 h old (2× the 360-minute interval, the same limit as above). Its status is `healthy`, it reports no IP complaints, and no failed or suspect health check started after it was taken. | allowed |
| `unhealthy` | Status `at_risk` or `critical`, or one or more IP complaints | blocked |
| `stale` | Older than 12 h | blocked |
| `missing` | No snapshot has ever been recorded | blocked |
| `unverifiable` | The latest snapshot is from another mode, incomplete, invalid or dated in the future; a later health check failed; the job has no schedule to judge freshness by; or **any error** while checking | blocked |

Policy violations and suppressed listings raise alerts but don't block on their own.

* **Where it is checked.** In `change_price`, before the per-SKU claim is taken, and again under the claim just before the change is sent. The SP-API client the app hands out (`ClientFactory.sp_api()`) also checks it in `update_price` itself, so no other caller can skip it. A test makes sure nothing else in the app calls `update_price` or builds an unwrapped client.
* **When blocked,** nothing is sent and nothing is saved. The API answers **403** with `"error": "account_health_blocked"`, a `detail` message and a structured `health_gate` object (`state`, `reason`, `snapshot_id`, `captured_at`, …). The request is audited as `blocked`, with the same `health_gate` details. If even that audit row can't be written, the request fails and still nothing is sent.
* **Dry runs** still work while blocked. They record the gate's state in their response and audit row, and say plainly that they **don't authorize a real change**: the gate is checked again when one is requested.
* **Applied changes** record the snapshot that allowed them (`health_gate` in the audit details).
* **Never blocked:** the health check itself and every read-only sync. Running `check_account_health` (Automation → Run now, or the scheduler) is how a blocked account becomes unblocked once health is good again.
* `GET /api/account-health` returns the current gate state as `gate`. The dashboard doesn't show it yet.
* **There is no override and no exception for remedial changes.** A global emergency stop is a separate, future step.

**Limitations.**
* **Live mode has no account-health integration yet** (`get_account_health` isn't implemented), so it never has a live snapshot and the gate always blocks there. A mock snapshot never counts for live mode.
* **Every limit in this gate is defined by this application, not by Amazon.** None of them has been verified against official Amazon policy, and meeting them doesn't mean an account complies with Amazon's policies:
  * **The 12-hour freshness limit** is an app safeguard (2× the health check's interval), not an Amazon policy threshold.
  * **Blocking on IP complaints** is an app safeguard. It doesn't reflect how Amazon classifies account health.
  * **The 5-minute clock-skew allowance** is a technical tolerance for clock differences, not an Amazon rule.
  * **The `healthy` / `at_risk` / `critical` thresholds** (rating below 250 or 200, ODR at or above 0.75% or 1%) are this app's own conservative rules. They haven't been checked against Amazon's official rating bands.
* The gate is one safeguard among several. It **does not make live operation production-ready**: live changes still need the three live switches, an admin with two-factor authentication (not built yet), and live integrations that don't exist yet.
* Restoring an older backup brings back its older health snapshot, which will usually be stale or out of date. Changes stay blocked until a fresh health check runs.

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
