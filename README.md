# Amazon FBA AI Management System

Management system for a US Amazon FBA seller account: listings and size variations, account health, orders, FBA inventory and replenishment, pricing, PPC, alerts, and scheduled automation with audit history.

> **Current state: not production-ready.** The working demo runs on **fictional mock data**. A read-only live SP-API integration (listings, orders, FBA inventory) is built and tested only against mocked responses. **No real Amazon account has been connected or verified**, the registration route is undecided, and pricing and account-health integrations don't exist yet.
>
> * Live setup, the registration-route comparison and the read-only `sp-api-check` command: [docs/SP_API_SETUP.md](docs/SP_API_SETUP.md)
> * Sync recovery rules: [docs/SP_API_SYNC_RECOVERY.md](docs/SP_API_SYNC_RECOVERY.md)
> * Schema assumptions: [docs/SP_API_SCHEMA_ASSUMPTIONS.md](docs/SP_API_SCHEMA_ASSUMPTIONS.md)
> * Architecture, phases and risks: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
> * Hosted mock-only demo, prepared but not deployed: temporary on Render ([docs/DEPLOYMENT_RENDER.md](docs/DEPLOYMENT_RENDER.md)) or persistent on Fly.io ([docs/DEPLOYMENT.md](docs/DEPLOYMENT.md))

```
backend/    FastAPI + SQLAlchemy API, jobs, scheduler, CLI, tests
dashboard/  React + Vite + TypeScript web dashboard
docs/       Architecture and roadmap
```

## Prerequisites

* Python 3.11+ (developed on 3.14, launched with `py` on Windows)
* Node.js 20+ (developed on 24)
* At least 8 GB of RAM recommended. The Vite build fails when the machine is out of memory.

## 1. Backend

```powershell
cd backend
py -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy .env.example .env          # optional: the defaults already mean mock mode
.venv\Scripts\python -m pytest  # run the test suite
.venv\Scripts\python -m uvicorn app.main:app --reload --port 8000
```

On first start in mock mode, the empty database `backend/data/fba_mock.db` is seeded automatically: about 60 days of orders, 17 SKUs in 5 product families, and 6 campaigns. Open http://127.0.0.1:8000/docs for the interactive API docs.

(macOS/Linux: `python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`, then use `.venv/bin/python`.)

### Create user accounts (first time)

There are no default accounts. From `backend\`, create one for yourself and, if needed, a read-only one for the client. You'll be prompted for the password, which isn't echoed: at least 12 characters, not containing the username.

```powershell
.venv\Scripts\python -m app.cli create-user <your-name> --role admin
.venv\Scripts\python -m app.cli create-user <client-name> --role viewer
.venv\Scripts\python -m app.cli list-users
```

Other commands: `set-password`, `set-role`, `deactivate`, `activate`, and `unlock` (clears a login lockout). Role and password changes sign that user out everywhere. Details are in [docs/AUTH_PROPOSAL.md](docs/AUTH_PROPOSAL.md).

## 2. Dashboard

In a second terminal:

```powershell
cd dashboard
npm install
npm run dev        # http://localhost:5173 (proxies /api to http://127.0.0.1:8000)
```

To point the dashboard at another backend, set `FBA_API_URL` before starting it. Use `npm run build` to produce `dashboard/dist/`. The backend serves that folder at http://127.0.0.1:8000/ whenever it exists, so a single process can run both.

## 3. CLI and scheduling

Run these from `backend/` with the venv's Python:

| Command | What it does |
|---|---|
| `python -m app.cli status` | Mode, non-secret config, recent runs |
| `python -m app.cli list-jobs` | Registered jobs and their intervals |
| `python -m app.cli seed-demo` | Runs every sync against the mock clients. Refuses in live mode. |
| `python -m app.cli run-job sync_orders [--key K]` | Runs one job now. Exit code 1 if it failed. |
| `python -m app.cli run-due` | One scheduler pass, meant for Windows Task Scheduler or cron |
| `python -m app.supervisor` | What the Docker image runs: the web server plus, with `SCHEDULER_ENABLED=true`, the scheduler as a second, restarted-on-exit process. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) |
| `python -m app.cli emergency-stop status\|on\|off [--reason R]` | Show or switch the emergency stop (audited, effective at once in every process) |
| `python -m app.cli price-change-resolve SKU --applied\|--not-applied --reason R` | Record the checked real outcome of an uncertain or mismatched price change. Nothing is sent |
| `python -m app.cli price-operations [--unresolved]` | List real price changes (state, prices, times, next step); read-only. The dashboard's **Operations** tab shows the same, with uncertain and mismatched ones first |
| `python -m app.cli recover-operations` | Classify price changes interrupted by a killed process (also automatic). Never resends anything |
| `python -m app.cli scheduler` | Runs the interval scheduler in the foreground. Only one scheduler is active at a time. Ctrl+C stops it safely; see [docs/SCHEDULING.md](docs/SCHEDULING.md) |

To run passes automatically on Windows, see [docs/SCHEDULING.md](docs/SCHEDULING.md). It uses `backend\scripts\run_due.cmd`, which forces mock mode. No task is installed for you.

Claude Code routines run in the cloud and **cannot reach this machine or its local database**. Use them for AI review tasks once the API is deployed, and don't use them as the operational scheduler. Details are in the architecture doc.

## Safety model

* `APP_MODE=mock` (default) or `live`. Each mode uses its own database file, and each database is pinned to the mode that created it. Live mode never falls back to mock data.
* A live write needs all three of `LIVE_MUTATIONS_ENABLED=true`, `LIVE_MUTATIONS_ACK=I_UNDERSTAND_THIS_CHANGES_THE_LIVE_AMAZON_ACCOUNT` and the scope (`pricing`, `ppc`, `listings`, `inventory`) listed in `LIVE_MUTATION_SCOPES`.
* Price changes default to `dry_run=true`. Each request is checked against the floor and ceiling, the maximum % change, the margin and a rolling 24-hour limit on total movement per SKU (`PRICE_MAX_DAILY_CHANGE_PCT`, default 20%). A SKU without a valid floor, ceiling or known current price can't be changed at all. Only one change per SKU can be in progress at a time, and every request is audited, including rejected and blocked ones. A change only counts as "applied" when the integration confirms it, and the new price and its audit row are saved in one transaction.
* **Account-health gate.** A real price change is sent only when the latest account-health check (from this mode) is healthy, at most 12 hours old, reports no IP complaints and wasn't followed by a failed check. Otherwise, or on any error while checking, it's refused with 403 `account_health_blocked`, and nothing is sent. This applies in mock and live mode. Dry runs still work but don't authorize anything. Live mode has no account-health integration yet, so it's always blocked there. The 12-hour limit, the IP-complaint rule, the 5-minute clock-skew allowance and the rating and order-defect-rate thresholds are all defined by this app, not by Amazon. They haven't been verified against Amazon policy and don't guarantee compliance with it. See [docs/DATA_FRESHNESS.md](docs/DATA_FRESHNESS.md#account-health-gate-no-changes-unless-health-is-verified).
* **Emergency stop.** One switch refuses every marketplace change, in mock and live mode, in every process at once and without a restart: `python -m app.cli emergency-stop on --reason "..."`, or the button on the dashboard (operators and admins may switch it on; only admins may lift it, and in live mode only from a two-factor-verified session). It's checked immediately before each change is sent, through the same gate as the switches and the health gate (`app/mutation_gate.py`). If its state can't be read, it counts as on. Every switch is audited with who, when and why, and a restore keeps the current state. **It can't recall a request that was already sent:** such a request completes or fails at the marketplace and is handled like any uncertain outcome (below).
* **Uncertain price changes are never resent.** A timeout, lost connection or any unexpected error after sending started is recorded as `uncertain` (an unconfirmed answer as `unconfirmed`), with an alert naming the operation, the SKU, the failure category and the next step. The SKU then refuses further real changes until the outcome is resolved, either by the `reconcile_price_changes` job, which reads the price back (verified means applied, a different price means a critical mismatch alert), or with `python -m app.cli price-change-resolve SKU --applied|--not-applied --reason "..."` after checking Seller Central. One that's still unresolved after `PRICE_UNCONFIRMED_ALERT_MINUTES` (default 30) escalates to critical. Rejected, blocked and failed changes raise one alert per SKU (dashboard only), cleared by the next applied change.
* **Every real price change is a durable operation** (`price_operations`). The intent is committed before anything can be sent, the gate (switches, account health, emergency stop) is checked again, and "submission began" is committed immediately before the request. The answer is recorded, then finalized; each step commits together with its audit row and alert. After a crash, recovery (at start-up, at the start of every `reconcile_price_changes` run and before any new change of that SKU; also `python -m app.cli recover-operations`) classifies each interrupted operation:
  * stopped **before submission**: `not_sent` (reliable, because sending only follows a committed submission marker);
  * stopped **after submission began**: `uncertain` (alert, never resent);
  * stopped **after a recorded confirmation**: finalized as `applied` from that evidence.

  It only touches operations whose per-SKU claim is gone, and it's idempotent. A database error at any step has the same effect as a crash there. Reconciliation accepts only a **fresh, unambiguous read-back** (observed after the submission began) as evidence; stale, unknown-age, contradicting or failed reads change nothing. Manual resolution: CLI, or `POST /api/pricing/{sku}/resolve` (admin; in live mode two-factor), with a reason, audited. **This doesn't make the external call exactly-once**: no provider contract guaranteeing that has been verified.
* **The write contract (S5a).** Every write is sent with the operation's own id as its **idempotency key**: one per operation, never reused. Live mode (or `REQUIRE_PROVIDER_IDEMPOTENCY=true`) refuses a provider that can't take one, and nothing is sent. Provider answers are typed: `accepted` / `confirmed` / `duplicate_blocked` / `partial` / `rejected`.
  * **None of them counts as applied.** Accepted and confirmed are read back at once. A fresh, provider-timestamped read-back showing the requested price records it as applied; another price is a critical mismatch; anything else leaves it awaiting verification (SKU refused).
  * Duplicate and partial answers are uncertain, and a rejection is a failure only if the provider states nothing changed.
  * A provider **preview** (if offered) must match the SKU, marketplace, current and proposed price before anything is sent.
  * None of this makes execution exactly-once; the key's retention is the provider's.
* **Schema version 4** adds the stop, the outbox and the operations. Older releases refuse a v4 database (`SchemaTooNewError`), so they can't write without these protections. A missing stop table or row is never recreated as "off": it stays STOPPED (critical start-up alert) until an admin runs `emergency-stop on|off --reason ...`.
* **Notifications are queued durably** (`notification_outbox`) and retried by `deliver_notifications`. They're marked delivered only after a 2xx from `NOTIFY_WEBHOOK_URL`. Without a webhook they're marked `unconfigured`: logged and shown as alerts, never reported as sent.
* Jobs get a DB lock (one run at a time), idempotency keys, transient-only retries with backoff, and a persistent run history. A failure raises an alert and a notification (log plus an optional webhook).
  * A running job renews its lock every `JOB_LOCK_TTL_SECONDS`/3 (default 180 s, so every minute), and each of its commits checks that it still holds the lock.
  * A run left `running` by a killed process is marked failed (`AbandonedRun`), with an alert, before the next run of that job, on each scheduler pass, and when the API starts.
  * Each job has a maximum runtime and a stall limit. A run that goes past either is recorded as failed (`JobTimedOut`), with an alert, and can't save anything from then on. Its lock is left to expire so the next run can start. See [docs/SCHEDULING.md](docs/SCHEDULING.md).
  * The `cleanup_auth` job deletes sessions and login-throttle records that have been unusable for 24 hours.
* Amazon SP-API rate limits are shared by every process that uses the database: the API server, the scheduler and `sp-api-check`. A 429 blocks that operation for all of them. If the shared state can't be checked, nothing is sent. Details are in [docs/SP_API_SYNC_RECOVERY.md](docs/SP_API_SYNC_RECOVERY.md).
* **Database safety.** SQLite allows one writer at a time, so write transactions are kept short:
  * A job may not call Amazon, or reach a checkpoint, while holding uncommitted changes. It fails with `WriteTransactionHeld` and nothing is sent.
  * A writer waits at most 15 s for another one. A job that times out on this fails with `DatabaseBusy`, is rolled back, and isn't retried in that run.
  * Schema creation and each migration run in a single transaction (`BEGIN IMMEDIATE`). A failed migration is rolled back completely and the error names its pre-migration backup. Several processes starting at once queue rather than race.
  * A confirmed price change never overwrites a stored price that changed while Amazon was being updated.
  * `restore-db` refuses (exit code 3, nothing changed) while the API server, scheduler or anything else has the database open. It copies the backup into the existing database in one transaction and revokes all sessions. It keeps the current user accounts (activation, roles, password hashes), the rate-limit state, lockouts and audit history, including the 24-hour price-limit history, and writes an audit row. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).
* Every API route except `/api/health` requires a login. Roles (viewer / operator / admin) are enforced by the backend. Sessions expire after 30 minutes idle or 8 hours, and every state-changing request needs the `X-FBA-Request` CSRF header. Live account changes also require two-factor authentication, which isn't built yet, so they're impossible.
* Responses carry a strict Content-Security-Policy (same-origin only, no framing), `X-Frame-Options: DENY`, `nosniff`, a Referrer-Policy and a Permissions-Policy. HSTS is added only when `ENVIRONMENT=production`, which is served over HTTPS.
* Credentials come from environment variables only. `.env` is git-ignored, and secrets are never logged or returned by the API.

## Going live (later phases, not yet possible)

1. The client provides SP-API app credentials, a seller refresh token, and Ads API access. Put them in `backend/.env` only.
2. Implement and test the Phase 2 read integrations in `backend/app/integrations/*/live.py`.
3. Run with `APP_MODE=live`. Mutations stay blocked until they're explicitly armed for one scope at a time, after the read-back verification for that scope has been built and tested.

**Agent Central (read-only, built but not usable yet):**
* **Selecting it:** `AMAZON_PROVIDER=agent_central` with the `AGENT_CENTRAL_API_KEY` host secret reads listings, FBA inventory, orders and live offers through Agent Central's read-only REST API.
* **No write path:** it can't change anything on Amazon.
* **Not available through it:** account health (so the account-health gate stays closed) and PPC. The dashboard shows them as "not available".
* **Why no sync runs today:** it refuses to start until the key can be verified as read-only against vendor documentation, and no such documentation exists yet.
* **Details:** [docs/AGENT_CENTRAL_ADAPTER.md](docs/AGENT_CENTRAL_ADAPTER.md) §8.5 and [docs/AGENT_CENTRAL_GAPS.md](docs/AGENT_CENTRAL_GAPS.md).
