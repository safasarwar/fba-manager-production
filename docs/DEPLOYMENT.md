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
* snapshots: free under 10 GB
* shared IPv4 and IPv6: free (don't add a dedicated IPv4, which is $2/month)
* outbound data: $0.02/GB

**Expect about $3.84/month** plus a few cents of bandwidth.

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

Secrets, set with `fly secrets set`, never in files:

| Secret | Purpose |
|---|---|
| `BOOTSTRAP_ADMIN_USERNAME` / `BOOTSTRAP_ADMIN_PASSWORD` | Creates your admin account on first start **only if it doesn't exist**. It's never overwritten later. |
| `BOOTSTRAP_VIEWER_USERNAME` / `BOOTSTRAP_VIEWER_PASSWORD` | Creates the client's read-only account the same way |

Passwords must be at least 12 characters and mustn't contain the username. Generate them with a password manager. **After the first successful start, remove the password secrets** (`fly secrets unset ...`). The accounts stay in the database.

**Never set** any `SP_API_*`, `ADS_API_*` or `LIVE_MUTATIONS_*` value on this app. The mock-locked image refuses to start if one is set.

## 3. Before the first deployment (on a machine with Docker)

```bash
docker build -t fba-manager-demo .
docker volume create fba_demo_data
docker run --rm -p 8080:8080 -v fba_demo_data:/data \
  -e ALLOWED_HOSTS=localhost -e CORS_ORIGINS=https://localhost \
  -e BOOTSTRAP_ADMIN_USERNAME=demo-admin -e BOOTSTRAP_ADMIN_PASSWORD='<12+ chars>' \
  fba-manager-demo
```

Then check:
* http://localhost:8080 shows the login page, and you can sign in.
* After `docker stop` and running again, the account and data are still there.
* `docker run ... -e APP_MODE=live fba-manager-demo` **refuses to start**.

## 4. Deploy (only after approval)

1. Install `flyctl` and run `fly auth signup` (or `login`). A card is required after the trial. Review the billing settings.
2. Choose the permanent app name, replace every `CHANGE-ME` in `fly.toml`, and run `fly apps create <app>`.
3. Run `fly secrets set BOOTSTRAP_ADMIN_USERNAME=... BOOTSTRAP_ADMIN_PASSWORD=... BOOTSTRAP_VIEWER_USERNAME=... BOOTSTRAP_VIEWER_PASSWORD=...`
4. Run `fly deploy`. It builds the image remotely, creates the `fba_data` volume (`initial_size`) and starts **one** Machine.
5. Run `fly scale count 1` and `fly status`. There must be exactly one Machine, because one volume means one Machine.
6. Open `https://<app>.fly.dev`, sign in, check the dashboard, then run `fly secrets unset BOOTSTRAP_ADMIN_PASSWORD BOOTSTRAP_VIEWER_PASSWORD`.
7. Take the first backup: `fly ssh console -C "fba backup-db"`.

**Updates:** `fly deploy`. The URL and volume stay the same. Deploys are rolling and there's one Machine, so expect a short restart. Schema changes run automatically at start, after a verified pre-migration backup.

## 5. Backup, rollback and recovery

* **On-volume backups.** Run `fly ssh console -C "fba backup-db"`, ideally before every deploy. To download a copy: `fly ssh sftp get /data/backups/<file>.db`. Keep off-host copies.
* **Volume snapshots.** Daily and automatic. List them with `fly volumes list` and `fly volumes snapshots list <volume-id>`. Restore by creating a new volume from a snapshot (`fly volumes create fba_data --snapshot-id <id>`), then deploying with only that volume attached.
* **Restore a database file** (offline):
  1. `fly scale count 0`. The Machine stops; the volume is kept.
  2. Start a one-off Machine with the volume and run `fba restore-db /data/backups/<file>.db --yes`. The current database is saved first.
  3. `fly scale count 1`.
* **Code rollback.** Find the previous image in `fly releases --image` and run `fly deploy --image <previous-image>`. If the newer release migrated the schema, an older image **refuses to start** (`SchemaTooNewError`) rather than corrupt data. In that case restore the matching pre-migration backup as well.
* **Lost access.** Run `fly ssh console -C "fba create-user <name> --role admin"` or `fba set-password <name>`.

## 6. Handover to the client

* Add the client to a Fly organization they control, or move the app with `fly apps move <app> --org <client-org>`. The app name and URL stay the same.
* Optionally point a client-owned domain at the app (`fly certs add <domain>`), and add the domain to `ALLOWED_HOSTS` and `CORS_ORIGINS`.
* Hand over the backups, `docs/`, and the admin account. The client should then change passwords.

## 7. Known limitations

* **Not production-ready for live account management**, and not connected to Amazon.
* **The image hasn't been built or run yet** (no Docker on the development PC). Step 3 is required.
* **Single Machine:** there's no high availability, and deploys and restarts mean brief downtime. Fly's own platform reliability applies.
* **SQLite on one volume:** suited to this single-instance demo. Scaling out would need Postgres.
* **No scheduled syncs** run in the container, so mock data shows as stale until an admin uses Run now. This is by design for the demo.
* **No spending cap** on Fly: monitor billing.
