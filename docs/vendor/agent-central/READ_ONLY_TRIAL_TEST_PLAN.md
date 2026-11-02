# Agent Central read-only trial: test plan (S5c)

**Prepared:** 2026-10-31. **Updated for S5d Phase 1 (2026-10-31):** the account contract was corrected. Read-only verification is now `tool_access` in `openapi-v1-2026-10-31.json`; see [../../AGENT_CENTRAL_ADAPTER.md](../../AGENT_CENTRAL_ADAPTER.md) §8.6.
* **Status:** **not started.** No test in this plan has been run against Agent Central or Amazon. Every result below starts as **Not run**.
* **Pass/fail criteria:** [ACCEPTANCE_CHECKLIST.md](ACCEPTANCE_CHECKLIST.md) (item IDs such as `AUTH-02`); this plan says how to check them.
* **Who it is for:** a technically competent operator working on the project machine (Windows, PowerShell) with the client's Seller Central open in a browser.
* **How the commands were derived:** every command comes from the repository:
  * the CLI in `backend/app/cli.py`;
  * the settings in `backend/app/config.py`;
  * the start commands in `README.md`;
  * the table names in `backend/app/models.py`.
* **What isn't a repository command:** anything that isn't an existing command is marked **[derived]**, a one-off read-only snippet built from repository code to be reviewed before use, or **[determine locally]**, a step the repository can't settle (§7 says how to settle it).

## 0. Ground rules (apply to every step)

1. **Read-only, and authorised.** The trial reads; it never changes anything.
   * Only the tests listed here are run, and only after **Gate A** is passed (§2).
   * Rate limits, timeouts and malformed data are **never provoked** against the live service: they are verified locally (T-13).
2. **No credentials in chat or files.**
   * The key is typed only into the operator's own PowerShell prompt (§3.3).
   * It never goes into chat, e-mail, the repository, `backend/.env`, an evidence file or a screenshot.
3. **One window for everything.** Every CLI command runs in the trial PowerShell window set up in §3.2, from `backend\`.
   * **Never run `python -m app.cli` in another window.** Without the trial settings it would open the demo database `backend/data/fba_mock.db`, which must not be modified.
4. **No scheduler, no writes.**
   * The scheduler is never started.
   * Live-mutation settings stay unset.
   * No price change, resolution or other write is requested from the dashboard or the API.
5. **Abort on any of the following.** Stop at once, follow §5 (emergency procedure), and record what happened:
   * any request that is not a GET;
   * a `ReadOnlyViolation`;
   * the key appearing anywhere;
   * mock data in live mode;
   * any unexpected cost or quota warning from Agent Central or Amazon.

## 1. Roles and records

| Role | Who | Responsibility |
|---|---|---|
| Account owner (client) | — | Written authorisation (VEN-10, VEN-11); provides the key through the procedure in §3.3; reads Seller Central or confirms the operator's reading |
| Operator | — | Runs this plan; keeps the trial record |
| Reviewer | — | Reviews the evidence and signs off Gates B and C |

**The trial record:** `<trial folder>\evidence\` (§3.1) collects the command outputs, screenshots and the results table in §6. Screenshots must not show the key, passwords, or buyer data.

## 2. Gate A: preconditions (all must be Pass before T-00)

| # | Condition | Checklist items | Evidence |
|---|---|---|---|
| A1 | The vendor has documented how a key is verified as allowing no Amazon writes, and the written response is on file | VEN-01, VEN-02, VEN-12 | **Documented** in `openapi-v1-2026-10-31.json` (`tool_access`). The written response is **not on file** (VEN-12 open) |
| A1b | The owner has approved decisions D1–D3 (no state-side-effect tools; `brand` scope refused; `fba_inbound:write` refused), and the AUTH-10/11/12 code change is implemented, reviewed and tested | VEN-13, AUTH-05, AUTH-10..12 | Approval note; code review; suite and mutation results |
| A2 | The vendor has answered the timestamp and rate-limit questions | VEN-04, VEN-05 | **Partly:** the vendor stated `generated_at` (UTC response time), `freshness_refreshed_at`, the 429 headers, the burst limit and paging instability; none of it is in the OpenAPI. Open: `data_through`, the `snapshot_date` basis, the `freshness_state` values, the header units, the quota duration. The reviewer decides whether the residual is critical |
| A3 | The client has authorised the connection in writing: the tests, dates and operator, and that no extra cost applies | VEN-10, VEN-11 | Written authorisation |
| A4 | The client has issued a key for the trial, and the credential procedure in §3.3 is agreed. The client knows how to revoke the key at Agent Central at once | SEC-08 | Sign-off |
| A5 | This plan, the checklist and the emergency procedure (§5) have been reviewed | — | Reviewer sign-off |
| A6 | The machine has room: ≥ 2 GB free on C:, and other heavy programs closed. On 2026-10-30 a test run failed with 30 MB free | OPS-03 | Free-space reading |
| A7 | The exact code version is pinned | OPS-04 | Commit hash, or HEAD plus manifest (T-00 step 2) |

**If any condition can't be met, the trial does not start.** Record the blocker. As of 2026-10-31 (S5d Phase 1), **Gate A has not passed**:
* A1 is open (the written response isn't on file);
* A1b is open (decisions D1–D3 and the code change);
* A2 is partly answered;
* A3, A4, A5, A6 and A7 are open.

**The vendor email is missing.** The original email of 2026-10-29 (`vendor-response-2026-10-29.md`) is not on file and is not relied on (VEN-03).

## 3. Trial environment

### 3.1 Trial folder (outside the repository)

```powershell
$trial = "C:\fba-trial\<YYYY-MM-DD>"          # choose the date; any folder outside the repository
New-Item -ItemType Directory -Force "$trial\data", "$trial\logs", "$trial\evidence", "$trial\backup" | Out-Null
```

### 3.2 Trial settings (the trial PowerShell window only)

**Where the names come from:** `backend/app/config.py`. The settings are read from environment variables, which take precedence over `backend/.env`. No `backend/.env` existed on 2026-10-31; if one exists at trial time, the operator checks that it sets none of the variables below differently.

```powershell
cd C:\Users\taj\Documents\AI_account_manager\backend
$env:APP_MODE = "live"
$env:AMAZON_PROVIDER = "agent_central"
$env:DATA_DIR = "$trial\data"                  # the trial database: $trial\data\fba_live.db
$env:LOG_DIR = "$trial\logs"                   # log file: $trial\logs\fba.log
$env:SP_API_MARKETPLACE_ID = "ATVPDKIKX0DER"   # the default; must match the key's marketplace
$env:SCHEDULER_ENABLED = "false"
$env:LIVE_MUTATIONS_ENABLED = "false"
foreach ($v in "LIVE_MUTATIONS_ACK", "LIVE_MUTATION_SCOPES", "DATABASE_URL", "NOTIFY_WEBHOOK_URL",
               "MOCK_LOCK", "SCHEDULER_ALLOW_LIVE") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
```

`AGENT_CENTRAL_MAX_RETRIES`, `AGENT_CENTRAL_TIMEOUT_SECONDS`, `AGENT_CENTRAL_MAX_WAIT_SECONDS`, `AGENT_CENTRAL_QUOTA_BLOCK_SECONDS` and `AGENT_CENTRAL_AMAZON_SALES_CHANNEL` keep their defaults (3, 30, 120, 900, `Amazon.com`) unless the vendor's answers (VEN-05, VEN-06) say otherwise. Any change is recorded.

**Read-only database query helper [derived]:** it opens the trial database read-only (`mode=ro`).

```powershell
$db = "file:" + ($trial -replace '\\', '/') + "/data/fba_live.db?mode=ro"
function Q($sql) { & .venv\Scripts\python -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1], uri=True); [print(*r, sep=' | ') for r in c.execute(sys.argv[2])]" $db $sql }
```

### 3.3 Entering the key (only when a test needs it)

```powershell
$env:AGENT_CENTRAL_API_KEY = [System.Net.NetworkCredential]::new("", (Read-Host -AsSecureString "Agent Central key")).Password
```

* **What this does:** the key is typed at a hidden prompt, so it is not echoed and not written to PowerShell's command history.
* **Where it lives:** only in this window's environment.
* **When it goes:** it is removed in T-14. It is never set in the window that runs the web server (§3.4).

### 3.4 Dashboard for the trial (started **before** the key is entered)

```powershell
# in the trial window, after §3.2 and BEFORE §3.3: the server inherits the settings but no key,
# so an accidental "Run" click in the dashboard cannot contact Agent Central
$srv = Start-Process -PassThru -NoNewWindow -FilePath .venv\Scripts\python.exe `
  -ArgumentList "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000" `
  -RedirectStandardOutput "$trial\logs\server.out" -RedirectStandardError "$trial\logs\server.err"
```

**The dashboard itself** (README §2), in a second window:
```powershell
cd C:\Users\taj\Documents\AI_account_manager\dashboard
npm run dev        # http://localhost:5173, proxies /api to 127.0.0.1:8000
```
That window needs no trial settings: it only serves the user interface.

**Sign-in account** (prompted password, not echoed), in the trial window:
`.venv\Scripts\python -m app.cli create-user <operator-name> --role admin`

## 4. Tests

Each test lists its purpose, preconditions, action, expected result, evidence, failure conditions and cleanup.
* **Save every command's output** into `$trial\evidence\` with `| Tee-Object -FilePath "$trial\evidence\<test>-<step>.txt"`.
* **Read job results from the CLI output:** `run-job` prints the run's `status`, `error` and `result` as JSON.

---

### T-00: Pre-flight (no connection)
**Purpose:** check the configuration is safe before anything contacts Agent Central (SEC-06, SEC-07, OPS-01, OPS-02, OPS-04).

**Preconditions:** Gate A passed; §3.1 and §3.2 done; no key entered.

**Action:**
1. Record the demo database's timestamps (from `backend\`): `Get-Item data\fba_mock.db* | Select-Object Name, Length, LastWriteTime`.
2. Pin the code version (OPS-04). Use the commit hash if a commit was made with the owner's approval. Otherwise, in Git Bash from the repository root: `git rev-parse HEAD` and `git ls-files -m -o --exclude-standard | sort | xargs sha256sum > "<trial folder>/evidence/code-manifest.txt"`. Both are read-only.
3. `.venv\Scripts\python -m app.cli status`
4. `.venv\Scripts\python -m app.cli db-info`
5. `.venv\Scripts\python -m app.cli emergency-stop on --reason "Agent Central read-only trial: defence in depth"`, then `.venv\Scripts\python -m app.cli emergency-stop status`
6. Start the server (§3.4) and create the sign-in account.

**Expected:**
* In `status`:
  * `config.app_mode` = `live`, `amazon_provider` = `agent_central`, `provider_read_only` = true;
  * `agent_central_configured` = false (no key yet);
  * `live_mutations_enabled` = false, `live_mutations_armed` = false, `live_mutation_scopes` = [];
  * `scheduler_enabled` = false;
  * `database` points to `$trial\data\fba_live.db`.
* `emergency-stop status` shows it active.
* The dashboard header shows `LIVE · AGENT CENTRAL (READ-ONLY)`, and the key check shows "not checked yet" (no sync has run).

**Evidence:** outputs of steps 1–5; a dashboard screenshot.

**Failure:** any expected value differs, or the database path is under `backend\data`. Fix the settings; repeat.

**Cleanup:** none.

---

### T-01: The start-up key check refuses before any data request (optional with the old build)
**Status (S5d Phase 2):** the AUTH-10 change is implemented, so with the current build **skip T-01 and go to T-02**. The text below applies only to the pre-AUTH-10 build.

**Purpose:** show, with the client's real key, that the start-up check runs first and that a refusal makes no data request (AUTH-02).
* **This is optional.** It applies only if the trial starts before the AUTH-10 code change, i.e. with the current build, whose allowlist check refuses every key.
* **With the old build,** the refusal reason names the key's `key_scope` and `permissions`, but **not** its `tool_access` values; that build doesn't read them.
* **After the AUTH-10 change,** skip T-01 and run T-02. A write-enabled key must **not** be created just to test a refusal live: the refusals are proven locally (AUTH-10 tests).

**Preconditions:**
* T-00 passed;
* the code is the pinned pre-AUTH-10 version;
* the key has been entered (§3.3).

**Action:** `.venv\Scripts\python -m app.cli run-job sync_catalog`

**Expected:**
* Exit code 1; `"status": "failed"`.
* `error` starts with `AgentCentralKeyUnverified: Agent Central start-up check refused:`. The reasons:
  * include "no read-only key scope is vendor-documented yet (allowlist empty)";
  * name the reported `key_scope` and any permission names;
  * end "No data was requested."
* In `$trial\logs\fba.log`, exactly one request line for this run: `agent_central endpoint=account attempt=1 status=200`. Check with `Select-String -Path "$trial\logs\fba.log" -Pattern "agent_central endpoint="`.
* The dashboard Alerts tab shows the critical alert "Agent Central key not verified as read-only".
* Products: `Q "select count(*) from products"` returns 0.

**Evidence:**
* the CLI output, with the reported scope and permission names; these are not secrets, but check that no key text is present;
* the log lines;
* an alert screenshot;
* the query output.

**Failure:**
* any `endpoint=` other than `account`;
* the job succeeds;
* the key appears in the output;
* a different error. With an error such as `AgentCentralAuthError` or `AgentCentralForbidden`, the key itself is unusable: stop and resolve it with the client.

**Cleanup:**
* None for the database.
* **Stop here.** The trial continues only after the AUTH-05 / AUTH-10 change (below).

**Before T-02: AUTH-05 / AUTH-10 (a separate, authorised code milestone, not part of this trial)**
* **The change:** a reviewed code change rebuilds the start-up check on the 2026-10-31 contract, per [../../AGENT_CENTRAL_ADAPTER.md](../../AGENT_CENTRAL_ADAPTER.md) §8.6.2 (P1–P3, P7, P9) and the approved decisions D1–D3.
* **What it requires:**
  * `tool_access.amazon_writes_enabled` exactly `false`;
  * `enabled_write_tools` an empty list;
  * `enabled_state_side_effect_tools` empty;
  * `status` = `active`;
  * the documented `key_scope` values `tenant` / `marketplace`;
  * no `fba_inbound:write`;
  * the `inventory` domain;
  * Seller Central connected.
* **What it never does:** infer read-only access from `key_scope` or from an empty `permissions` list.
* **The checks:** the full suite passes, the mutation checks are caught, and the code version is re-pinned (T-00 step 2).

---

### T-02: Authentication passes only when `tool_access` shows no Amazon-write access
**Purpose:** the approved key passes the rebuilt start-up check (AUTH-05, AUTH-06, AUTH-09, AUTH-10, AUTH-11).

**Preconditions:** the AUTH-05 / AUTH-10 change completed and authorised; code re-pinned; T-00 repeated (it is quick); key entered.

**Action:** `.venv\Scripts\python -m app.cli run-job sync_catalog`

**Expected:**
* Exit code 0, `"status": "succeeded"`;
* `result.complete` = true, `result.provider` = `agent_central`;
* the critical key alert is resolved;
* the job result's key-check summary shows `amazon_writes_enabled: false`, 0 write tools, 0 state-side-effect tools, `status: active`, a `key_scope` of `tenant` or `marketplace`, and `inventory` among the enabled domains;
* it contains **no** `key_prefix`, `tenant_id` or `connection_id` (AUTH-12);
* the log shows `endpoint=account ... status=200` followed by `endpoint=listings` lines only;
* **a second run** of the same command checks `/v1/account` again (AUTH-11): it shows one more `endpoint=account` line.

**Evidence:** CLI output, log lines, a dashboard screenshot.

**Failure:**
* Still refused: record the reasons, e.g. `amazon_writes_enabled` true, write or side-effect tools listed, `brand` scope, `fba_inbound:write`, or Seller Central not connected.
  * Do **not** change the code or the rules to make the key pass.
  * The client fixes the key's configuration at Agent Central, or the trial ends (T-14).
* `AgentCentralDomainNotEnabled`: the `inventory` domain is missing; record it (AUTH-09).
* `partial` or `suspect`: record the `error` / `result.incomplete_reason`, and continue to T-03 only if the cause is understood.

**Cleanup:** none (this is the listings snapshot used by T-03).

---

### T-03: Listings match Seller Central for a documented SKU sample
**Purpose:** LST-05, LST-06, FRS-06, PAG-06.

**Preconditions:**
* T-02 passed.
* **Sample defined in writing before the comparison** (`$trial\evidence\sample.md`): 5–10 SKUs chosen by the client, including at least one size-variation child, one SKU with FBA stock, one with zero stock, and every SKU the client considers critical. Each with its SKU and ASIN as shown in Seller Central.

**Action:**
1. Use the T-02 sync output, or rerun `.venv\Scripts\python -m app.cli run-job sync_catalog`, and record the job's finish time.
2. `Q "select sku, asin, title, status, data_source from products order by sku"`
3. Within 30 minutes, record each sample SKU's ASIN, title and active status from Seller Central's inventory page, and the total count of active listings. Screenshot with the clock visible.

**Expected:**
* Every sample SKU is present with an identical ASIN, `status` = `active`, `data_source` = `live`;
* the count of `live` products equals Seller Central's count of active listings, or the difference is explained by a recorded listing change;
* `result.source.basis` = `snapshot_date`, with `oldest` / `newest` not in the future;
* `result.complete` = true, and `result.pages` is recorded.

**Evidence:** sample.md, the sync output, the query output, Seller Central screenshots, a comparison table.

**Failure:** a missing or extra SKU, or an ASIN mismatch, without a recorded explanation; a future `snapshot_date`.

**Cleanup:** none.

---

### T-04: Inventory matches Seller Central at a recorded comparison time
**Purpose:** INV-05, INV-06.

**Preconditions:** T-03 passed (inventory needs the products).

**Action:**
1. `.venv\Scripts\python -m app.cli run-job sync_inventory`. Record the finish time and `result.source` (`oldest`, `newest`, `rows_without_date`).
2. Query:
   ```
   Q "select s.sku, s.captured_at, s.fulfillable, s.reserved, s.inbound, d.inbound_working, d.inbound_shipped, d.inbound_receiving, s.unfulfillable from inventory_snapshots s join inventory_details d on d.snapshot_id = s.id where s.id in (select max(id) from inventory_snapshots group by sku) order by s.sku"
   ```
3. Immediately read the same quantities for the sample SKUs from Seller Central's FBA inventory page or report, recording the time.

**Expected:**
* Per sample SKU, `fulfillable`, `reserved`, `inbound_shipped` and `inbound_receiving` equal Seller Central's figures, or each difference is explained by an event (sale, receipt, removal) recorded after that row's `snapshot_date`;
* `unfulfillable` is empty (NULL): not provided, never 0;
* the lag (comparison date minus `snapshot_date`) is recorded, and is within the vendor-documented freshness (VEN-04) and our 2-day rule.

**Evidence:** the sync output, the query output, Seller Central screenshots or the report with time, a comparison table with lag.

**Failure:** an unexplained difference; a lag beyond the documented freshness; the run `suspect` (record the reason, e.g. several rows for one SKU: INV-03 / VEN-08).

**Cleanup:** none.

---

### T-05: Orders and order items match a defined purchase-date window
**Purpose:** ORD-07, ORD-08, PAG-06.

**Preconditions:**
* T-02 passed.
* **The comparison window is defined before the run:** 3 complete UTC days, D1 to D3, between 8 and 14 days before the trial date. Those days are inside the first sync's fixed 60-day range (`ORDER_BACKFILL_DAYS`), away from its edges and from very recent changes.

**Action:**
1. `.venv\Scripts\python -m app.cli run-job sync_orders`. Record `result.window_start`, `window_end`, `orders`, `excluded_by_channel` and `pages`.
2. Orders in the window:
   ```
   Q "select amazon_order_id, purchase_date, status, fulfillment_channel, order_total, currency from orders where substr(purchase_date,1,10) between '<D1>' and '<D3>' order by amazon_order_id"
   ```
3. Their items:
   ```
   Q "select o.amazon_order_id, i.sku, i.quantity, i.item_price from order_items i join orders o on o.id = i.order_id where substr(o.purchase_date,1,10) between '<D1>' and '<D3>' order by 1, 2"
   ```
4. In Seller Central, list or export orders for D1−1 to D3+1. Keep those whose purchase time, converted to UTC, falls on D1–D3 (the database stores UTC; Seller Central may show another time zone).

**Expected:**
* The same set of order IDs, the same status, total and currency per order, and the same SKUs and quantities per order;
* `item_price` empty (not stored: VEN-07);
* `excluded_by_channel` empty, or containing only genuine non-Amazon/MCF channels;
* no orders from amazon.com excluded. If any were, the `AGENT_CENTRAL_AMAZON_SALES_CHANNEL` assumption is wrong: record ORD-08 as failed, and do not change the setting during the trial.

**Evidence:** the sync output, both query outputs, the Seller Central export (keep it outside the repository; it may contain buyer data, which must not appear in screenshots), a comparison table.

**Failure:**
* missing or extra orders, or field differences, not explained by the time-zone basis (VEN-06);
* the run `suspect` because of an undocumented `order_status`: record the value named in the reason (ORD-04 / VEN-06).

**Cleanup:** none.

---

### T-06: Prices and offers, including the missing observation timestamp
**Purpose:** PRC-05, PRC-06, PRC-07, PRC-04 (live confirmation).

**Preconditions:** T-03 passed. The client accepts that this makes **one live Agent Central read per ASIN**, which consumes Amazon quota (R3).

**Action:**
1. `.venv\Scripts\python -m app.cli run-job sync_pricing`. Record the finish time and `result.quotes`, `unquoted`, `warning_samples`, `source`.
2. Latest prices:
   ```
   Q "select p.sku, p.captured_at, p.our_price, p.buy_box_price, p.lowest_competitor_price, p.has_buy_box, p.offer_count from price_snapshots p where p.id in (select max(id) from price_snapshots group by sku) order by p.sku"
   ```
3. Within 10 minutes of step 1, read each sample SKU's own price, featured-offer (Buy Box) status and offer count in Seller Central, with the time visible.
4. Check that nothing was submitted: `Q "select count(*) from price_operations"`.

**Expected:**
* `our_price` equals Seller Central's price to the cent;
* Buy Box ownership and offer count are consistent, or the difference is recorded with its time;
* `result.source.basis` is null, with the note "live read: the provider reports no observation time";
* the dashboard's Pricing freshness says "Amazon source date unknown";
* `price_operations` count = 0;
* unquoted SKUs each have a warning explaining why (e.g. own offer not found).

**Evidence:** the sync output, query outputs, Seller Central screenshots, a dashboard screenshot.

**Failure:** a price mismatch; a timestamp presented as the Amazon observation time; any price operation.

**Cleanup:** none.

---

### T-07: Product fee amounts and currencies
**Purpose:** FEE-04 (non-blocking).

**Preconditions:** T-02 passed; the key has the `finance` domain (else a `domain_not_enabled` error is recorded and the test ends).

**Action [derived]:** there is **no repository command** for fee estimates. It is a reader method only, and no job uses it. Review this read-only snippet first; it calls only `AgentCentralReader.fee_estimates()` and prints no key:

```powershell
.venv\Scripts\python -c "from app.config import get_settings; from app.container import build_container; c = build_container(get_settings()); r = c.clients.agent_central_reader().fee_estimates(); print('complete', r.complete, 'pages', r.pages, 'rejected', len(r.rejected)); [print(f.sku, f.currency, f.estimated_fee_total, f.referral_fee_per_unit, f.fulfillment_fee_per_unit, f.your_price, f.sales_price, f.snapshot_date, sep=' | ') for f in r.records]"
```

Then compare the sample SKUs with Seller Central's fee information for the same price **[determine locally]**: e.g. the Fee Preview report; record the exact page or report used.

**Expected:**
* Currency `USD`;
* amounts equal Seller Central's for the same estimate price, or the difference is explained by a different `your_price` / `sales_price`;
* the referral fee is shown as an amount, never a percentage;
* nothing is written to the products table: compare `Q "select sku, fba_fee, referral_fee_pct from products order by sku"` before and after.

**Evidence:** snippet output, before/after query, Seller Central fee page or report.

**Failure:** an unexplained mismatch; another currency accepted; product fee fields changed.

**Cleanup:** none.

---

### T-08: Errors during the trial are reported clearly (observe only)
**Purpose:** ERR-07, DSH-06.

**Preconditions:** during T-02..T-07.

**Action:** do **not** provoke errors. After each test, list the runs and errors:
```
Q "select id, job_name, status, error_type, substr(error_message,1,200) from job_runs order by id"
```

**Expected:** every non-succeeded run has a classified error type matching ERR-01..06. Partial runs saved nothing (the previous data stays) and raised alert `agent_central:incomplete:<what>`.

**Evidence:** the query output; alert screenshots.

**Failure:** an unclassified error; a partial run that saved data; a retry storm, meaning more than `AGENT_CENTRAL_MAX_RETRIES + 1` attempts for one request in the log.

**Cleanup:** none.

---

### T-09: Authorization failure with an invalid key (optional; needs explicit client approval)
**Purpose:** AUTH-07, live.

**Preconditions:** the client approved sending **one** request with a deliberately invalid key.

**Action:**
1. `$env:AGENT_CENTRAL_API_KEY = "invalid-trial-key-not-real"`
2. `.venv\Scripts\python -m app.cli run-job sync_catalog`
3. Re-enter the real key (§3.3).

**Expected:**
* `failed` with `AgentCentralAuthError` (the key is wrong, revoked or rotated);
* one `endpoint=account` line with status 401 and no retry;
* no data request.

**Evidence:** CLI output; log lines.

**Failure:** retried; any data endpoint called; anything other than 401/`unauthorized`.

**Cleanup:** the real key is re-entered (step 3).

---

### T-10: Dashboard behaviour when the provider fails (offline; no contact)
**Purpose:** DSH-06 with prior data; ERR-03 in live mode.

**Preconditions:** T-04 passed, so inventory data exists.

**Action:**
1. Disconnect this computer from the network **[determine locally]**: e.g. switch off Wi-Fi or unplug the cable, and confirm with `Test-NetConnection mcp.agentcentral.to -Port 443`, which must fail.
2. `.venv\Scripts\python -m app.cli run-job sync_inventory`
3. Look at the dashboard: Inventory tab and freshness panel.
4. Reconnect the network.

**Expected:**
* `failed` with `AgentCentralUnavailable` (network error) after bounded retries;
* the dashboard marks FBA inventory "last sync failed" and still shows the data from T-04 with its sync time;
* no mock data;
* no new inventory snapshot rows: compare `Q "select count(*) from inventory_snapshots"` before and after.

**Evidence:** CLI output, screenshots, counts.

**Failure:** shown as fresh; data blanked or replaced; any mock data.

**Cleanup:** reconnect the network (step 4).

---

### T-11: Live mode never shows mock data
**Purpose:** DSH-05.

**Preconditions:** T-03..T-06 done.

**Action:**
1. Open every dashboard tab: Overview, Products, Orders, Inventory, Pricing, Operations, PPC, Alerts, Automation.
2. Run `Q "select 'products', data_source, count(*) from products group by data_source union all select 'orders', data_source, count(*) from orders group by data_source union all select 'inventory', data_source, count(*) from inventory_snapshots group by data_source union all select 'prices', data_source, count(*) from price_snapshots group by data_source"`
3. Run `Q "select count(*) from products where sku like 'MOCK-%'"`

**Expected:**
* Only `live` rows; 0 `MOCK-` SKUs;
* the header reads `LIVE · AGENT CENTRAL (READ-ONLY)`;
* Account health and PPC show "not available";
* no screen shows mock figures.

**Evidence:** screenshots of every tab, query outputs.

**Failure:** any `mock` row or `MOCK-` SKU; mock figures; a missing label.

**Cleanup:** none.

---

### T-12: No marketplace write was attempted, and no secret leaked
**Purpose:** SEC-09, SEC-10.

**Preconditions:** all trial reads done; **the key is still in the environment**, so it can be searched for.

**Action:**
1. Endpoints called:
   ```powershell
   Select-String -Path "$trial\logs\*.log" -Pattern "agent_central endpoint=(\w+)" | ForEach-Object { $_.Matches[0].Groups[1].Value } | Sort-Object -Unique
   ```
2. Refused writes: `Select-String -Path "$trial\logs\*" -Pattern "ReadOnlyViolation|Blocked (POST|PUT|PATCH|DELETE)"`
3. Write records:
   * `Q "select count(*) from price_operations"`
   * `Q "select action, outcome, count(*) from audit_logs group by action, outcome"`
4. Key scan of the whole trial folder [derived]. The key is read from the environment inside Python and never printed:
   ```powershell
   .venv\Scripts\python -c "import os,sys,pathlib; k=os.environ['AGENT_CENTRAL_API_KEY'].encode(); print([str(p) for p in pathlib.Path(sys.argv[1]).rglob('*') if p.is_file() and k in p.read_bytes()])" $trial
   ```
5. Optional, **[determine locally]** with the vendor: view the key's activity in Agent Central's own activity log, if one is available to the client.

**Expected:**
* Step 1 lists only names from {`account`, `listings`, `inventory`, `orders`, `order_items`, `offer_listings`, `fee_estimates`};
* step 2 finds nothing;
* `price_operations` = 0, and the audit log has no price-change actions (only user, sign-in and emergency-stop entries);
* step 4 prints `[]`;
* the vendor activity, if viewed, shows no write.

**Evidence:** all outputs.

**Failure:** anything else.
* **A key match:** revoke the key at Agent Central at once, and delete or redact the file only after recording where the match was.
* **A write attempt:** abort (§5) and treat it as a critical incident.

**Cleanup:** none (T-14 follows).

---

### T-13: Error cases that must not be provoked live (local, same code version)
**Purpose:** confirm that the pinned code still passes the local tests for:
* empty results, malformed responses, authorization failures, timeouts and rate limiting;
* pagination limits, duplicates and incomplete reads.

None of these may be provoked against the live service.

**Preconditions:** none (no network needed). Run it in a **separate** PowerShell window **without** the trial settings. The tests create their own temporary databases and never use `backend/data` or the trial folder.

**Action:** from `backend\`:
```powershell
.venv\Scripts\python -m pytest tests/test_agent_central.py -q -p no:cacheprovider -rf
```

**Expected:** exit code 0, no failures. The relevant tests:
* `test_2_*` (empty), `test_9_*` (malformed);
* `test_15_*` / `test_16_*` (authorization);
* `test_19_*` (rate limits; after plan P4 these include the `Retry-After` tests);
* `test_20_*` (timeouts), `test_21_*` / `test_22_*` (upstream / unknown);
* `test_3_*`…`test_7_*` (pagination);
* `test_24_*` (no writes), `test_25_*` (secrets).

**Evidence:** the pytest output.

**Failure:** any failure or error. A run that fails for disk or memory reasons (seen on 2026-10-30) is **not** a pass: free space and rerun.

**Cleanup:** pytest leaves temporary folders under `%LOCALAPPDATA%\Temp\pytest-of-<user>`; they may be deleted after the run if space is short.

---

### T-14: Cleanup and rollback
**Purpose:** OPS-05, OPS-06; leave the machine as before.

**Action:** in the trial window:
1. `.venv\Scripts\python -m app.cli backup-db --dest "$trial\backup"` (a verified backup of the trial database).
2. Stop the server: `Stop-Process -Id $srv.Id`. Stop the dashboard dev server with Ctrl+C in its window.
3. Remove the settings:
   ```powershell
   foreach ($v in "AGENT_CENTRAL_API_KEY","APP_MODE","AMAZON_PROVIDER","DATA_DIR","LOG_DIR","SP_API_MARKETPLACE_ID","SCHEDULER_ENABLED","LIVE_MUTATIONS_ENABLED") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
   ```
   Then close the trial window.
4. In a new window, without running any `app.cli` command (it would open the demo database), confirm that nothing is set:
   ```powershell
   Get-ChildItem Env: | Where-Object Name -Match "APP_MODE|AGENT_CENTRAL|AMAZON_PROVIDER"
   ```
   This must print nothing.
5. Compare the demo database's timestamps with T-00 step 1: `Get-Item C:\Users\taj\Documents\AI_account_manager\backend\data\fba_mock.db* | Select-Object Name, Length, LastWriteTime`
6. Ask the client to revoke or rotate the trial key at Agent Central. This is mandatory if T-12 found any match, and otherwise as the client decides.
7. Keep the trial folder (database, logs, evidence) as the record. It holds order data (no buyer data), so store it as the client requires; it stays outside the repository.

**Expected:** the backup verified; no process left; no variable set; demo database timestamps unchanged; key revoked or rotated as decided.

**Failure:** demo database timestamps changed: record it and stop; do not try to "repair" it. A variable is still set: remove it and repeat step 4.

## 5. Emergency procedure (any abort condition from §0)

1. **Stop every trial process:**
   * the server: `Stop-Process -Id $srv.Id`;
   * any running `app.cli` command: Ctrl+C. It stops safely; press Ctrl+C again to interrupt a running job.
2. **Keep the emergency stop on:** `.venv\Scripts\python -m app.cli emergency-stop status` must show it active; if not, `emergency-stop on --reason "<what happened>"`.
   * It blocks writes in every process at once.
   * Requests already sent are **not** recalled.
3. **Revoke the key at Agent Central.** The client does this; the procedure was agreed in Gate A4.
4. **Preserve the evidence:** copy `$trial\logs` and `$trial\evidence`, and record the time, the last command and what was seen.
5. **Do not resume** until the reviewer has assessed the incident and the client re-authorises.

## 6. Results record (fill in during the trial; every result starts as Not run)

| Test | Checklist items | Result (Not run / Pass / Fail / Blocked) | Time (UTC) | Evidence files | Notes / discrepancies |
|---|---|---|---|---|---|
| T-00 | SEC-06, SEC-07, OPS-01, OPS-02, OPS-04 | Not run | | | |
| T-01 | AUTH-02 | Not run | | | |
| (AUTH-05 code milestone) | AUTH-05 | Not run | | | |
| T-02 | AUTH-06, AUTH-09 | Not run | | | |
| T-03 | LST-05, LST-06, FRS-06, PAG-06 | Not run | | | |
| T-04 | INV-05, INV-06 | Not run | | | |
| T-05 | ORD-07, ORD-08, PAG-06 | Not run | | | |
| T-06 | PRC-05, PRC-06, PRC-07 | Not run | | | |
| T-07 | FEE-04 | Not run | | | |
| T-08 | ERR-07 | Not run | | | |
| T-09 (optional) | AUTH-07 | Not run | | | |
| T-10 | DSH-06, ERR-03 | Not run | | | |
| T-11 | DSH-05 | Not run | | | |
| T-12 | SEC-09, SEC-10 | Not run | | | |
| T-13 | ERR-01..06, PAG-01..05 | Not run | | | |
| T-14 | OPS-05, OPS-06 | Not run | | | |

**Gate B** passes only if T-02..T-06 and T-10..T-12 pass. A Fail with a recorded, accepted explanation counts only where the checklist marks the item non-blocking.

**Gate C** passes only after T-12..T-14 pass and the client summary (OPS-07) is delivered. The summary covers:
* what matched and what did not;
* what is unsupported (account health; PPC; brand, variations and listing issues; fees in the product table; write verification);
* the vendor items still open.

## 7. Steps the repository cannot settle, and how to settle them

| Step | Why it can't be derived | How to determine it |
|---|---|---|
| Seller Central pages and reports (T-03..T-07) | Not part of this repository; names change | Agree with the client, before the trial, the exact page or report for each comparison, and record it in `sample.md` |
| Fee comparison source (T-07) | Same | As above (e.g. the Fee Preview report) |
| Fee estimates command (T-07) | No repository command exists; `fee_estimates()` is a reader method only | Use the reviewed **[derived]** snippet. A permanent CLI command would be a code change needing its own authorisation |
| Disconnecting the network (T-10) | Machine-specific | Use the operating system's network settings; confirm with `Test-NetConnection` |
| Viewing the key's activity at Agent Central (T-12 step 5) | `/v1/action-history` exists in the specification but isn't implemented, and needs the `agent_actions:read` permission | Ask the vendor how the client can view a key's activity |
| Revoking or rotating the key (§5, T-14) | Done in Agent Central's interface | The client confirms the steps before Gate A |
| Read-only key verification (AUTH-10) | Was undocumented (R6); now documented in `openapi-v1-2026-10-31.json` (`tool_access`) | Implement the AUTH-10 rules from the OpenAPI and decisions D1–D3. Never adjust them to fit an observed key |
| `Retry-After` / `X-RateLimit-*` handling (ERR-01) | Stated by the vendor, but not in the OpenAPI | Implement plan P4 with bounds. In the trial, observe the headers only if a 429 occurs naturally; never provoke one |
| Freshness limits for the comparison (T-04, T-06) | Undocumented (R7) | The vendor's answer (VEN-04); our 2-/3-day rules are interim |
| The browser smoke scripts used on 2026-10-31 | Kept in the working session's scratchpad, not in the repository | Re-create them as repository scripts in an authorised milestone if repeatable dashboard checks are wanted; until then T-11 is done by hand |
