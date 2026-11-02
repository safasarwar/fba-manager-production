# Deploying the mock-only client demo (Fly.io)

> **Status: prepared, not deployed.** No hosting resources exist. The Docker image has **not** been built yet, because the development PC has no Docker. Build and test it before the first deployment (step 3 below).
>
> **What this is:** a **mock-only demo** that can never contact Amazon. It isn't a production system for live account management.

## 1. Why this architecture (decided 2026-10-24)

One Fly.io Machine runs one Docker container. The container serves the dashboard and the API from **one origin**, with SQLite on a **persistent Fly volume** mounted at `/data`.

| Requirement | How it's met |
|---|---|
| Stable URL | `https://<app>.fly.dev` is fixed by the app name and stays the same across deploys. A client-owned custom domain is even more stable: it survives a change of host. |
| Data and accounts survive restarts and deploys | The SQLite database lives on the volume, not in the container. Deploys replace the container, not the volume. |
| Backups | Fly takes daily volume snapshots (14-day retention in `fly.toml`); on-volume backups via `fba backup-db`; copies kept off-host by downloading. |
| No Amazon access | The image contains a `MOCK_LOCK` file. The app refuses to start in live mode, with live-mutation settings, or with any Amazon credential set, and the SP-API client refuses to build. |
| Docker | Native on Fly. Built from `Dockerfile` (Node build stage, then Python runtime). |

**Cost (official Fly pricing, checked 2026-10-24).** New organizations get **no free tier**: there's only a trial of 2 machine-hours or 7 days, and a card is required after that. This setup is:
* `shared-cpu-1x`, 512 MB, always on: **$3.69/month**
* 1 GB volume: **$0.15/month**
* snapshots: $0.08/GB-month of stored snapshot data, first 10 GB free each month (snapshots are incremental; a 1 GB volume stays well inside the free amount)
* shared IPv4 and IPv6: free (don't add a dedicated IPv4, which is $2/month)
* outbound data (North America): $0.02/GB
* a volume is billed on its provisioned size even when detached or its Machine is stopped; a stopped Machine also bills $0.15/GB-month for its root filesystem

**Expect about $3.84/month** plus a few cents of bandwidth (prices for `iad`; other regions cost more). This is an estimate, not a cap.

**About unexpected charges.** Fly's pricing page documents **no spending cap**. The bill is bounded by configuration instead:
* exactly one Machine and no autoscaling
* no dedicated IPv4
* a small volume

Check the billing page monthly. Optionally switch to stop-when-idle (see `fly.toml`) to cut compute cost, at the price of cold starts.

**Why not $0.** Render's free tier has an ephemeral disk that wipes accounts and data, no shell, and Render says not to use it for production. Pairing Render free with Neon's free Postgres would persist data, but both sleep, both free tiers can change, and the app would have to move to Postgres. Oracle's Always Free tier is a self-managed server with capacity and reclaim risks. None of these meets the persistence, availability and no-rebuild requirements as well as this setup.

## 2. Configuration

Set in `fly.toml`. Not secret:

| Variable | Value | Purpose |
|---|---|---|
| `APP_MODE` | `mock` | Fixed. Live mode is refused by the image lock. |
| `MOCK_LOCK` | `true` | Environment lock, in addition to the image's `MOCK_LOCK` file |
| `ENVIRONMENT` | `production` | Secure `__Host-` cookies, `https`-only origins, no `/docs`, `ALLOWED_HOSTS` required |
| `ALLOWED_HOSTS` | `<app>.fly.dev` (and the custom domain, if any) | Host-header allow-list. `/api/health` is exempt for platform checks. |
| `CORS_ORIGINS` | `https://<app>.fly.dev` | Allowed browser origins, also used by the CSRF origin check |
| `CLIENT_IP_HEADER` | `Fly-Client-IP` | The real client IP for login throttling. This header is set by Fly's proxy. |
| `DATA_DIR` / `LOG_DIR` | `/data`, `/data/logs` | On the persistent volume |
| `MOCK_AUTO_SEED` | `true` | Seeds fictional data **only into an empty database** (first start) |
| `BACKUP_KEEP` | `14` | Number of `fba backup-db` backups kept on the volume |
| `SCHEDULER_ENABLED` | `true` | Runs the interval scheduler as a second supervised process next to the web server (see "Processes" below). Mock jobs only: the image is mock-locked |
| `kill_signal` / `kill_timeout` (top level) | `SIGTERM` / `40` | Time for a graceful stop: the supervisor waits 20 s, sends a second signal, then kills after 10 s more |

**Processes.** The container's main process is a small supervisor (`python -m app.supervisor`, see `backend/app/supervisor.py`). It runs:
* **web:** uvicorn with one worker (dashboard + API; jobs start only from **Run now**). If it exits, the supervisor stops everything and exits non-zero, so Fly restarts the Machine.
* **scheduler:** the existing `app.cli scheduler` loop, started once `/api/health` answers. If it exits for any reason, it's restarted after a backoff (5 s doubling to 5 min). Only one scheduler can be active per database (the `scheduler:singleton` lock), so a manual `fba scheduler` or a second Machine on the same database runs nothing.
* The scheduler logs to `/data/logs/fba-scheduler.log`, the web server to `fba.log`; both also go to `fly logs`.
* `GET /api/status` (signed in) shows `scheduler.active`: whether a scheduler currently holds a live lock.

Secrets, set with `fly secrets set`, never in files:

| Secret | Purpose |
|---|---|
| `BOOTSTRAP_ADMIN_USERNAME` / `BOOTSTRAP_ADMIN_PASSWORD` | Creates your admin account on first start **only if it doesn't exist**. It's never overwritten later. |
| `BOOTSTRAP_VIEWER_USERNAME` / `BOOTSTRAP_VIEWER_PASSWORD` | Creates the client's read-only account the same way |

Passwords must be at least 12 characters and mustn't contain the username. Generate them with a password manager. **After the first successful start, remove the password secrets** (`fly secrets unset ...`). The accounts stay in the database.

**Never set** any `SP_API_*`, `ADS_API_*` or `LIVE_MUTATIONS_*` value on this app. The mock-locked image refuses to start if one is set.

## 3. Before the first deployment (on a machine with Docker)

```bash
# 1. Build (about 2 GB of free RAM recommended)
docker build -t fba-manager-demo .

# 2. First start with bootstrap accounts, detached
docker volume create fba_demo_data
docker run -d --name fba1 -p 8080:8080 -v fba_demo_data:/data \
  -e ALLOWED_HOSTS=localhost -e CORS_ORIGINS=https://localhost \
  -e BOOTSTRAP_ADMIN_USERNAME=demo-admin -e BOOTSTRAP_ADMIN_PASSWORD='<12+ chars>' \
  -e BOOTSTRAP_VIEWER_USERNAME=demo-client -e BOOTSTRAP_VIEWER_PASSWORD='<12+ chars>' \
  fba-manager-demo
curl -s http://localhost:8080/api/health          # HTTP 200
curl -s -o /dev/null -w "%{http_code}\n" -H "Host: evil.example" http://localhost:8080/api/status   # 400
docker top fba1                                   # supervisor, uvicorn AND the scheduler run as uid 10001 / fba, not root
docker exec fba1 fba status                       # after ~1 min: recent_runs include trigger "scheduler"
docker exec fba1 id fba                           # uid=10001(fba) gid=...(fba)
docker exec fba1 fba db-info                      # integrity ok, data_mode mock, users 2
docker exec fba1 fba backup-db                    # integrity ok
docker logs fba1 2>&1 | grep -c '<the password>'   # 0

# 3. Restart WITHOUT the bootstrap secrets: data and accounts must persist
docker stop -t 40 fba1                            # graceful: SIGTERM to both processes
docker logs fba1 2>&1 | grep -E "stopped \(code|Scheduler stopped"   # both stopped cleanly, no kill
docker rm fba1
docker run -d --name fba2 -p 8080:8080 -v fba_demo_data:/data \
  -e ALLOWED_HOSTS=localhost -e CORS_ORIGINS=https://localhost fba-manager-demo
docker exec fba2 fba db-info                      # same users/orders/job_runs counts as before
docker rm -f fba2

# 4. The mock lock must refuse each of these (container exits, log says "mock-locked")
for extra in "-e APP_MODE=live" "-e LIVE_MUTATIONS_ENABLED=true" "-e SP_API_REFRESH_TOKEN=FAKE"; do
  docker run --rm -v fba_demo_data:/data -e ALLOWED_HOSTS=localhost \
    -e CORS_ORIGINS=https://localhost $extra fba-manager-demo 2>&1 | grep -m1 "mock-locked"
done

# 5. Clean up
docker volume rm fba_demo_data
```

Then open http://localhost:8080 in Chrome and sign in as both users. Chrome treats `localhost` as a secure origin, so the production `__Host-` cookie works there; this was verified without Docker. Other browsers may refuse the cookie over plain http.

## 4. Deploy (only after approval)

1. Install `flyctl` and run `fly auth signup` (or `login`). A card is required after the trial. Review the billing settings.
2. Choose the permanent app name, replace every `CHANGE-ME` in `fly.toml`, and run `fly apps create <app>`.
3. Run `fly secrets set BOOTSTRAP_ADMIN_USERNAME=... BOOTSTRAP_ADMIN_PASSWORD=... BOOTSTRAP_VIEWER_USERNAME=... BOOTSTRAP_VIEWER_PASSWORD=...`
4. Run `fly deploy`. It builds the image on Fly's remote builder (this uploads the source to Fly), creates the `fba_data` volume (`initial_size`) and starts **one** Machine. Fly's docs: a process group with mounted volumes gets only one Machine, because volumes aren't replicated.
5. Run `fly status` and `fly volumes list`. There must be exactly one Machine and one volume. **Never run `fly scale count 2` (or higher).** Each extra Machine gets its own new, empty volume, Fly doesn't replicate data between volumes, and users would see different data depending on which Machine served them.
6. Open `https://<app>.fly.dev`, sign in, check the dashboard, then run `fly secrets unset BOOTSTRAP_ADMIN_PASSWORD BOOTSTRAP_VIEWER_PASSWORD`.
7. Take the first backup: `fly ssh console -C "fba backup-db"`.

**Updates:** `fly deploy`. The URL and volume stay the same. Deploys are rolling and there's one Machine, so expect a short restart. Schema changes run automatically at start, after a verified pre-migration backup, each in a single transaction. A failed migration is rolled back completely; the error names the backup and the database stays at its previous version.

## 5. Backup, rollback and recovery

* **On-volume backups.** Run `fly ssh console -C "fba backup-db"`, ideally before every deploy. To download a copy: `fly ssh sftp get /data/backups/<file>.db ./<file>.db`. **Keep off-host copies.** On-volume backups are lost with the volume.
* **Volume snapshots.** Daily and automatic, kept 14 days (`snapshot_retention`; a changed value applies only to new snapshots). Fly says snapshots "may not have your latest data" and "shouldn't be your primary backup method". Treat them as a second line behind downloaded backups.
  * List: `fly volumes list`, then `fly volumes snapshots list <volume-id>`.
  * Restore (from Fly's docs; **not rehearsed for this app**): `fly scale count 0` (destroys the Machine; the old volume is kept and still billed), then `fly scale count 1 --with-new-volumes --from-snapshot <snapshot-id>`. Check the data, then delete the old volume only once you're sure: `fly volumes destroy <old-volume-id>`.
* **Restore a database file** (offline; **not rehearsed on Fly**, so try it in local Docker first):
  1. Park the app without serving: `fly machine update <machine-id> --command "sleep infinity" -y`. Health checks will fail, and the site is down until step 3.
  2. `fly ssh console -C "fba restore-db /data/backups/<file>.db --yes"`. The current database is saved to `/data/backups` first. To restore a downloaded file, upload it first (for example with `fly ssh sftp shell` and `put`).
     * **Refused while anything has the database open.** If the API server, scheduler, another CLI command or a database browser still has it open, `restore-db` exits with code **3** ("The database is in use … Nothing was changed"). Stop that process and run the command again.
     * The backup is checked first: integrity, data mode, a schema version this release supports, that it is an FBA Manager database, and that it isn't the live file or locked by another program. A failed check changes nothing. The data mode and schema version are checked again just before the copy, in case the file changed in between.
     * The backup is copied **into** the existing database file in one SQLite transaction. The file is never replaced, and `-wal`/`-shm` are never deleted by hand. SQLite folds any data still in `-wal` into the database (and into the safety copy) first. An error or a crash during the copy leaves the previous database.
     * **Everyone has to sign in again:** all sessions are revoked.
     * **The current security state is kept, not rolled back to the backup's.** This covers user accounts (activation, roles, password hashes), the Amazon rate-limit state, active login lockouts and the audit history, including the price changes behind the 24-hour limit. So an older backup can't reactivate an account, bring back an old password, restore a higher role or reset the price limit. Accounts that exist only in the backup aren't restored, and the output lists them. If the current database has no accounts at all, the backup's are kept. If any of this can't be matched to the backup's tables, the restore is refused and nothing is changed.
     * Stale job and scheduler locks are cleared. The restore, and what was kept, is written to the audit log.
     * Job-run and alert numbers are never reused, because the kept audit history refers to them. If the current database has used numbers beyond the backup's, one permanent `db_restore` job run and one resolved "Database restored from a backup" alert mark the gap. New runs and alerts are numbered after it, so an audit entry from before the restore never points at a newer run or alert. Don't delete these markers.
     * **If anything fails,** the error says whether the database was changed (normally it wasn't) and gives the path of the verified safety copy. An incomplete safety copy is removed, or named if it couldn't be. Restoring into a database that doesn't exist yet never leaves a partial file, and never overwrites one that another process created meanwhile.
     * A backup from an older release is migrated (after another backup) the next time the app starts. One from a newer release is refused.
  3. Put the normal command back: `fly machine update <machine-id> --command "python -m app.supervisor" -y`. Then check `fly status` and sign in.
* **Code rollback.** Find the previous image in `fly releases --image` and run `fly deploy --image <previous-image>`. If the newer release migrated the schema, an older image **refuses to start** (`SchemaTooNewError`) rather than corrupt data. In that case restore the matching pre-migration backup as well.
* **What deploys and rollbacks do not touch:** the volume. A bad deploy can't delete data. Data is lost by destroying the volume or the app (`fly apps destroy`), by changing `primary_region` or the mount `source` (a new empty volume is created), by scaling above one Machine (see step 5), or by a failure of the server's drive since the last off-host backup.
* **Lost access.** Run `fly ssh console -C "fba create-user <name> --role admin"` or `fba set-password <name>`.
* **Emergency stop.** Run `fly ssh console -C 'fba emergency-stop on --reason "<why>"'`, or use the dashboard's red button (operator or admin). It takes effect at once for the web server and the scheduler, with no restart, and every later marketplace change is refused. Check with `fba emergency-stop status`; lift it with `fba emergency-stop off --reason "<why>"` (on the dashboard: admin only, and in live mode only from a two-factor-verified session, which doesn't exist yet).
  * A request already sent when the stop goes on **is not recalled**. Look at the price-change alerts: an uncertain one is verified by `reconcile_price_changes` (every 15 min) or resolved with `fba price-change-resolve <SKU> --applied|--not-applied --reason "<what Seller Central shows>"`.
  * A restore keeps the current stop state; an older backup can't lift it. If the state can't be read (row missing, invalid value, database error), the stop counts as on. `fba emergency-stop off --reason "..."` writes a fresh row.
  * **Not rehearsed on Fly.** Try it on the deployed demo: switch it on, attempt a price change (expect 403 `emergency_stop_active`), then switch it off.
  * A **missing or invalid stop** (table or row lost, bad value) counts as on, raises a critical "state UNKNOWN" alert at start-up, and is **never** recreated as "off". Record the decision explicitly with `fba emergency-stop on|off --reason "..."` (audited as a repair).
* **Interrupted price changes.** Recovery runs at start-up, every 15 minutes (`reconcile_price_changes`) and before any new change of the same SKU; `fba recover-operations` runs it by hand. It only touches an operation whose per-SKU claim is gone or expired (up to 5 minutes after a crash). What it can establish after a process dies:

  | The process died… | What is known | Recorded as |
  |---|---|---|
  | before the intent was committed | nothing was sent; there is no record (the claim expires) | nothing |
  | after the intent, before "submission began" was committed | **not sent**: the request is only made after that commit | `not_sent` |
  | after submission began, before the outcome was recorded (including after the provider answered) | **unknown**: it may or may not have reached Amazon, and a provider's answer isn't proof anyway | `uncertain`: alert, notification, SKU refused, never resent |
  | after recording the outcome | everything | nothing to do |

  Since S5a no change is ever "applied" on the provider's word. `accepted` or `confirmed` answers are verified by an immediate read-back. Only a fresh, provider-timestamped read-back showing the requested price records it as applied (operation `verified`); otherwise it stays `unconfirmed` (SKU refused) until the reconcile job or an admin resolves it. A legacy `confirmed` record (written by older releases) is recovered as `unconfirmed`, never as applied.

  An `uncertain` change is resolved only by a fresh read-back that shows the requested price (`verified`) or another price (`mismatch`: critical, SKU stays refused). Otherwise an admin checks Seller Central and records the result (`fba price-change-resolve <SKU> --applied|--not-applied --reason "..."` or `POST /api/pricing/<SKU>/resolve`). The old price showing, a failed read or a stale one never counts as proof that it was not applied. Live mode has no price read-back yet, so there every uncertain change needs manual resolution.
* **Schema versions at start-up.** The web server, the scheduler and every CLI command that opens the app refuse to start, so nothing can be written, when the database's version stamp is:
  * newer than the release (`SchemaTooNewError`);
  * not a whole number ≥ 1 (`SchemaInvalidError`);
  * missing on a database that already has later-schema features (`SchemaInvalidError`, instead of re-running migrations as if it were a release-0.1 file).

  A new database gets its stamp in the same transaction that creates it.
* **Code rollback across a schema change (avoid it: prefer rolling forward with a fix).** Releases from before v4 have no emergency stop and no operation records, and they refuse a v4 database. If you must go back:
  1. Switch the emergency stop **on** (`fba emergency-stop on --reason "rollback"`) and wait until `fba price-operations` shows nothing in `intent`/`submitting`/`confirmed`.
  2. Resolve every unresolved operation (`fba price-operations --unresolved`): verify, or record it with `price-change-resolve` after checking Seller Central.
  3. Save the evidence: `fba price-operations > operations-<date>.json` and `fba backup-db`. Keep both, plus the current database file; they are the only record of those operations.
  4. Stop the app, `fba restore-db <the *pre-migration-v3-to-v4* backup> --yes`, then deploy the old image.
  5. Remember that the old release enforces **no** emergency stop. Keep `LIVE_MUTATIONS_ENABLED` off until you roll forward again; rolling forward migrates again and starts with the stop off.
* **Concurrency: what is and isn't guaranteed.**
  * **Same database (one machine or one volume):** at most one worker submits a change for a SKU at a time.
    * The per-SKU claim (`job_locks`) is **fenced**: a worker must prove it still holds an *unexpired* claim when it writes the intent, when it commits "submission began", and as its last check before sending (together with the operation still being "submitting"). A worker that paused past its lease stops there, sends nothing and records `not_sent`.
    * Recovery never treats an expired claim as proof that the worker stopped. An operation that may have been sent becomes `uncertain`, and that blocks the SKU.
    * Every state change is a compare-and-set, and the local price update is too, so a stale worker can't overwrite newer state.
  * **Not protected:**
    * A worker that passed its last check and then stalls *inside* the request: its bytes may reach Amazon minutes later. Its operation is then `uncertain` and the SKU stays blocked until a read-back or an admin resolves it.
    * Two deployments with **separate databases** (e.g. Render and Fly, or two Fly Machines with their own volumes). Nothing local can coordinate them. Run exactly one deployment against a seller account.
    * No provider-side fencing token is known (SP-API or Agent Central). Agent Central's documented `idempotency_key` would only stop a *repeat of the same operation*, and its retention is unconfirmed.
  * **The stop check and the request can't be atomic.** The last checks run immediately before the call: the gate in the price workflow, then the fence, then the gate again inside the integration client. A stop switched on after that can't recall a request already on its way.
  * **No exactly-once guarantee.** A request sent with an unrecorded result is uncertain until verified; it's never resent.

## 6. Handover to the client

* Add the client to a Fly organization they control, or move the app with `fly apps move <app> --org <client-org>`. You must be a member of both organizations. The app name, URL, Machines, volume data, secrets and certificates move with it. Expect up to a few minutes of downtime, and take a backup first.
* Optionally point a client-owned domain at the app (`fly certs add <domain>`), and add the domain to `ALLOWED_HOSTS` and `CORS_ORIGINS`.
* Hand over the backups, `docs/`, and the admin account. The client should then change passwords.

## 7. Known limitations

* **Not production-ready for live account management**, and not connected to Amazon.
* **The image hasn't been built or run yet** (no Docker on the development PC). Step 3 is required.
* **Single Machine, single volume:** this deliberately goes against Fly's recommendation of at least two Machines and two volumes. There's no high availability, deploys and restarts mean brief downtime, and if the host's drive fails, the app is down and any data newer than the last snapshot or off-host backup is lost.
* **Health checks don't restart the app.** They gate deploys. Fly's default restart policy (`on-failure`) restarts only a process that exits with an error, so a hung but still-running process stays hung until someone runs `fly machine restart`.
* **Shutdown:** `fly.toml` sets `kill_signal = "SIGTERM"` and `kill_timeout = 40`; the supervisor forwards the signal to both processes. A job still running after the grace period is interrupted, and one killed outright is recovered after its lock expires (3 min). SQLite's WAL journal makes an abrupt stop safe.
* **Scheduling is verified by tests only, not on Fly.** Not yet measured: memory with two Python processes in 512 MB, and signal handling inside the real image (the supervisor runs as PID 1). Check both in step 3 before relying on scheduled runs.
* **Health checks cover the web server only.** A scheduler that keeps crashing is restarted with backoff but doesn't fail the health check; watch `scheduler.active` in `/api/status` and `fba-scheduler.log`.
* **SQLite on one volume:** suited to this single-instance demo. Scaling out would need Postgres.
* **Scheduled syncs run mock jobs only.** This image can't contact Amazon.
* **Notifications** need `NOTIFY_WEBHOOK_URL` (a Fly secret). Without it, uncertain-outcome and emergency-stop notifications are only logged and shown as dashboard alerts (outbox status `unconfigured`).
* **No spending cap** on Fly: monitor billing.
