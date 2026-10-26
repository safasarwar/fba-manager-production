# Architecture, phases, dependencies and risks

## Architecture

```
 dashboard/ (React + Vite + TS)  ──/api──►  backend/ (FastAPI)
                                              │
                    ┌─────────────────────────┼──────────────────────────┐
                    │ api/routes.py           │ cli.py (cron / routines) │
                    └───────────┬─────────────┴──────────────┬───────────┘
                                ▼                            ▼
                        services/ (pure logic)        jobs/runner.py  ◄── jobs/scheduler.py
                        inventory, pricing,           locks · idempotency · retries
                        reporting, alerts             run history · failure alerts
                                │                            │
                                ▼                            ▼
                        safety.py (mutation guard)   integrations/factory.py  (APP_MODE)
                                │                    ├─ sp_api/mock.py   sp_api/live.py
                                │                    └─ ads_api/mock.py  ads_api/live.py
                                ▼
                  SQLAlchemy models ─► SQLite (one DB file per mode) / Postgres later
                  audit_logs · job_runs · job_locks · alerts · products · orders · …
```

Key rules, enforced in code and covered by tests:

| Rule | Where |
|---|---|
| Mock and live never share a database; a DB is pinned to its mode on creation | `db.init_db`, `config._validate` |
| Every record carries `data_source`; every response carries `X-Data-Mode` | `models.py`, `main.py` |
| Live mode has no mock fallback; unimplemented live calls raise, they never return data | `integrations/*/live.py`, `factory.py` |
| Live writes need `LIVE_MUTATIONS_ENABLED` + exact `LIVE_MUTATIONS_ACK` + scope listed | `safety.check_mutation_allowed` |
| A write is "applied" only when the integration returns `confirmed=True` | `services/pricing.change_price` |
| Every account-affecting request is audited, including rejected / blocked / failed ones | `audit.record_audit` |
| One concurrent run per job; idempotency keys stop duplicate scheduled runs | `jobs/runner.py`, `jobs/scheduler.py` |
| Only transient errors (throttling / 5xx) retry, with exponential backoff; each attempt is its own transaction | `jobs/runner.py` |
| Failures are persisted, raise a de-duplicated alert, and notify (log + optional webhook) | `jobs/runner._on_failure`, `notifications.py` |

## Phases

| Phase | Scope | Status |
|---|---|---|
| **1. Foundation + mock demo** | Config/modes, DB, audit, job runner, scheduler, CLI, mock SP-API/Ads clients, read-only sync jobs, alerts, replenishment calc, guarded price change (mock), dashboard, tests | **Done** |
| 2. SP-API read integration | LWA auth, rate limiting, Orders (v2026-01-01), FBA Inventory, Listings: **built, mock-HTTP tested only**. Still to do: registration route (unresolved), first real or sandbox verification, Alembic migrations, Postgres option, Reports API for >1,000 SKUs. Pricing and account-health reads moved to later phases. | **In progress: not verified against Amazon** |
| 3. Account health + listing monitoring | Account Health / performance notifications, listing issue reports, suppressed-listing detection, notification routing (Slack/email) | |
| 4. Pricing analysis + controlled changes | Rules engine (floor/ceiling, margin, Buy Box), proposal queue with human approval, Listings Items PATCH behind `pricing` scope, read-back verification | |
| 5. Ads API analytics + optimisation | Ads reports v3, search-term analysis, bid/budget proposals, approval queue, `ppc` scope writes with read-back | |
| 6. Listing creation incl. size variations | Product type definitions, JSON-schema validation, parent/child variation families, submit via Listings Items API, `listings` scope, issue tracking until ACCEPTED/BUYABLE | |
| 7. Hardening + deployment | Auth on the dashboard/API, secrets manager, hosted Postgres, process supervisor, backups, monitoring | |

## Scheduling and Claude Code routines

* **Operational jobs** (syncs every 30–360 min) run where the database lives: `python -m app.cli scheduler` (foreground loop) or `python -m app.cli run-due` from Windows Task Scheduler / cron. Idempotency keys make an overlapping loop + cron pass safe.
* **Claude Code routines** run in Anthropic's cloud against a clone of the repo. They **cannot reach this local machine, `localhost`, or the local SQLite file.** They suit AI-review work — e.g. a weekly PPC review that reads an authenticated, deployed API (Phase 7) and opens an issue/PR or posts a summary, or a routine that drafts listing copy into the repo for human review. Don't use them as the primary operational scheduler, and don't give them live-mutation credentials.

## Dependencies

* Backend: Python ≥ 3.11 (tested on 3.14), FastAPI, Uvicorn, SQLAlchemy 2, Pydantic 2 / pydantic-settings, httpx, pytest.
* Dashboard: Node ≥ 20 (tested on 24), React 19, Vite 7, TypeScript 5.9.
* Later phases: Alembic, a Postgres driver, possibly `python-amazon-sp-api` or a thin in-house client (decision in Phase 2), a secrets manager.
* External access (client must provide): a registered SP-API developer profile + app, the seller's authorization (refresh token) for the US marketplace, an Amazon Ads API client + profile id, and approved roles (Inventory and Order Tracking, Pricing, Product Listing, Amazon Fulfillment, Brand Analytics as needed). Restricted roles (PII: buyer address) are **not** needed for this scope and should not be requested.

## Risks

| Risk | Mitigation |
|---|---|
| Unintended live changes (wrong price, budget blow-up) | Triple switch + per-scope allow list, dry run by default, floor/ceiling + max % change + margin checks, audit of every attempt, read-back verification before reporting success (Phases 4–5), human approval queue |
| Mock data mistaken for live data | Separate DB per mode, DB pinned to mode, `data_source` on every row, `MOCK` prefixes on IDs, banner + header in the UI |
| SP-API / Ads API throttling and quota | Per-operation rate limits shared by all processes through the database, 429 / `Retry-After` blocks for every process, transient-only retries, Reports API for bulk data |
| Access approval delays (developer registration, role approval, Ads API access) | Start the application early; build against recorded fixtures |
| Credential leakage | Env vars only, `.env` git-ignored, `SecretStr`, secrets never logged or returned by `/api/status`; secrets manager in Phase 7 |
| Amazon policy (automated pricing/listing rules, data protection policy) | Stay within approved roles, no buyer PII storage, keep audit trail |
| SQLite limits under concurrent writers | WAL + busy timeout now; Postgres for the deployed system |
| Reporting lag (Ads data is 1–3 days late, order statuses change) | Lookback windows on every sync (orders 3 days, PPC 30 days) with idempotent upserts |
| Long jobs outliving the lock TTL | TTL configurable; add lock heartbeat when live syncs are built |
| Low-resource host (this dev machine: 3.5 GB RAM) | Bulk inserts for order sync; recommend ≥ 8 GB for development |
