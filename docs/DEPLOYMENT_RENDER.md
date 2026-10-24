# Temporary client demo on Render (free, mock-locked)

> **Status: prepared, not deployed.** No Render service or GitHub repository exists yet.
>
> **What this is:** a temporary, **mock-only** demo URL so the client can review the dashboard. It can never contact Amazon and isn't production hosting. For a persistent demo, see [DEPLOYMENT.md](DEPLOYMENT.md) (Fly.io).

## 1. What to expect

| Topic | Behaviour on Render's free plan |
|---|---|
| URL | `https://<service>.onrender.com`. Dashboard and API share this one origin. |
| Build | Render builds the repo's `Dockerfile` on its servers. No local Docker is needed. |
| Data | **Ephemeral.** Every restart, redeploy or spin-down starts with an empty database. It's re-seeded with fictional data, and the two accounts are re-created from the `BOOTSTRAP_*` secrets. Acknowledged alerts and audit history don't survive. |
| Sleep | Spins down after 15 minutes without traffic. The next visit waits about a minute for Render, plus the app's start and seed time (estimate: 1–2 minutes in total). |
| Sessions | Lost on every restart. Users simply sign in again. |
| Restarts | Render "might restart a Free web service at any time". |
| Shell / backups | No shell and no disk on the free plan. There's nothing to back up: all data is fictional and regenerated. |
| Limits | 750 free instance hours a month (enough for one service). If you exceed the bandwidth or build minutes without a card on file, services are suspended rather than charged. With a card on file, Render bills overages. |
| Background jobs | None run on their own. The web app has no scheduler, and admins can trigger mock jobs with **Run now**. |

## 2. Safety settings (all in `render.yaml`)

| Setting | Value | Why |
|---|---|---|
| `APP_MODE` / `MOCK_LOCK` | `mock` / `true` | Also fixed in the image, which contains a `MOCK_LOCK` file. Startup refuses live mode, live-mutation settings and any Amazon credential. |
| `ENVIRONMENT` | `production` | `__Host-` Secure cookies, `https` origins only, no `/docs` |
| `PORT` | `8080` | The image listens on 8080. |
| `ALLOWED_HOSTS` | `<service>.onrender.com` | Other Host headers get 400. `/api/health` is exempt. |
| `CORS_ORIGINS` | `https://<service>.onrender.com` | Also used by the CSRF origin check |
| Health check | `/api/health` | Render waits for it before routing traffic. |
| Auto-deploy | `off` | Deploy manually until the demo has been reviewed. |
| `CLIENT_IP_HEADER` | **leave unset** | Render's `X-Forwarded-For` can reportedly be spoofed by clients. The per-username lockout still applies. |

**Never set** `SP_API_*`, `ADS_API_*` or `LIVE_MUTATIONS_*`.

## 3. Accounts (secrets entered in the Render dashboard)

| Secret | Example | Role |
|---|---|---|
| `BOOTSTRAP_ADMIN_USERNAME` / `BOOTSTRAP_ADMIN_PASSWORD` | `demo-admin` | Admin (you) |
| `BOOTSTRAP_VIEWER_USERNAME` / `BOOTSTRAP_VIEWER_PASSWORD` | `client-review` | **Read-only viewer** (the client): no Run now, no acknowledging, no price changes |

* Use different, unique passwords from a password manager: at least 12 characters, not containing the username.
* **Keep these secrets set.** The disk is ephemeral, so they re-create the accounts after every restart.
* A password changed in the app doesn't survive a restart. Change the secret instead.
* Send the client's password separately from the URL, for example by phone or a password-manager share.

## 4. Deploy steps (only after approval)

1. Create a **private** GitHub repository, for example `fba-manager-demo`, and push the prepared export to it.
2. In Render: **New → Blueprint**, connect GitHub with access to **only that repository**, and select it.
3. Enter the four `BOOTSTRAP_*` secrets when prompted, check the free plan and the Virginia region, then apply.
4. Wait for the deploy to show **Live**. If the service URL isn't `fba-manager-demo.onrender.com`, change `ALLOWED_HOSTS` and `CORS_ORIGINS` to the real hostname (**Environment** tab). Saving them redeploys.
5. Verify:
   * `https://<service>.onrender.com` shows the login page and the **MOCK DATA** label.
   * Admin login works.
   * The viewer login works and has no Run now buttons.
   * `https://<service>.onrender.com/docs` returns 404.
6. Share the URL and viewer login with the client. Warn them that the first visit after a quiet period can take a minute or two.

**Updates:** push to the repository, then click **Manual Deploy → Deploy latest commit**. A deploy resets all demo data.

**Take it down:** in the service's **Settings**, choose **Suspend** or **Delete Web Service**, then delete or archive the GitHub repository and revoke Render's GitHub access.

## 5. Privacy

* The URL is public and protected only by the login. The data is fictional.
* GitHub and Render hold the source code: application code, tests, docs and deployment files. No databases, backups, logs, `.env` files or credentials are in the repository.
* Render stores the `BOOTSTRAP_*` values as environment variables. Render also passes environment variables to the Docker build as build arguments, but the `Dockerfile` declares none, so they aren't baked into the image.
