# Authentication design

Status: **implemented** (commits `10fdb14`, `58390cc`), except two-factor authentication, which is planned below. What differs from the original proposal:

* The audit log is **admin-only**, so viewers (the client) don't see login failures or IP addresses.
* The per-IP login limit is 4× the per-username limit, because everyone shares `127.0.0.1` locally.
* The session cookie uses `Path=/`, and the `__Host-` prefix when Secure (production), instead of `Path=/api`.
* Live account mutations additionally require an **admin session that passed 2FA**. 2FA doesn't exist yet, so live mutations are impossible.

## Why

Today every `/api` route is open to anything that can reach the backend. The only protection is that it listens on `127.0.0.1`. Every action is recorded as actor `"dashboard"`, so the audit log can't say *who* acknowledged an alert, ran a job or changed a price. This must be fixed before any live data or any deployment.

## Options considered

| Option | Per-user audit | Effort | Verdict |
|---|---|---|---|
| Stay on localhost only (today) | No | None | Not authentication; fine for a single-user demo only |
| Basic auth in a reverse proxy | No (the app never learns the user) | Low | Rejected: no audit identity, sends the password on every request |
| One shared API token | No | Low | Rejected: no identity; the token ends up in browser storage |
| **App-managed users + server-side sessions** | **Yes** | **Medium (~1–2 days)** | **Recommended now** |
| Single sign-on with Google or Microsoft (OIDC) | Yes | Medium–high; needs a provider and internet access | Recommended later, when deployed (Phase 7); keeps the same session and role model |

## Recommended design

**Users.** A `users` table holds the username, an **argon2id** password hash (via the `argon2-cffi` package, the only new dependency), a role, an active flag, a count of failed logins, and a lockout end time. There are no default accounts and passwords are never stored in env vars. The first admin is created from the CLI: `python -m app.cli create-user <name> --role admin`, which asks for the password without echoing it (minimum 12 characters, common passwords rejected).

**Sessions.** A `sessions` table stores a 256-bit random token, **stored only as its SHA-256 hash**, along with the user, created / last-seen / expires times, IP, user agent and a revoked time. A session ends after 30 minutes idle and is always cut off after 8 hours. Logging out revokes it on the server side.

**Cookie.** `fba_session`: `HttpOnly`, `SameSite=Strict`, `Path=/api`, and `Secure` whenever HTTPS is used (a setting, required when deployed). The token is never readable by JavaScript and never kept in localStorage.

**CSRF protection.** `SameSite=Strict` plus two checks on every non-GET request: the `Origin` must be in `CORS_ORIGINS`, and the custom header `X-FBA-Request: 1` must be present. The dashboard's fetch wrapper adds it.

**Endpoints.** `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/me`. Every other `/api` route requires a valid session, enforced once at router level so a new route can't be left open by accident. `/api/health` stays public and returns only `{"ok": true}`.

**Roles** (always enforced on the server; the UI only hides buttons):

| Role | Can do |
|---|---|
| viewer | Read every tab |
| operator | viewer + acknowledge alerts, run read-only sync jobs, price-change **dry runs** |
| admin | operator + apply price changes, manage users |

In live mode (later), applying any account change also needs the admin to have **re-entered their password within the last 5 minutes**. Adding TOTP two-factor for admins is recommended before live changes are ever switched on.

**Brute-force protection.** Five failed logins lock the account for 15 minutes, plus a per-IP limit. Every failure gets the same generic message. Password checks are constant-time.

**Audit.** The actor becomes the username everywhere. New audit rows cover login success and failure, logout, alert acknowledgement and manual job runs. Price changes are already audited.

**Dashboard.** A login screen. Any 401 response returns to it. The header shows the user, their role and a logout button. Buttons are hidden by role.

## Tests to add with it

* Every route except `/api/health` returns 401 without a session. The test lists every route automatically, so a new endpoint can't slip through.
* Role matrix: viewer, operator and admin each get the right 200 / 403 on every POST route.
* CSRF: a POST without the header or from a bad Origin returns 403.
* Lockout after 5 failures; generic error text; expired and revoked sessions rejected.
* The audit actor equals the logged-in username.

## Two-factor authentication: the path before any live account change

Live mutations are blocked today by `app.safety.check_live_actor`: they need `role == "admin"` **and** `mfa_verified` on the session, and no session can have it yet. To unlock them deliberately:

1. Add TOTP (RFC 6238, e.g. the `pyotp` package). An encrypted `totp_secret` column on `users`, with the encryption key in a secrets manager rather than in `.env` or Git.
2. Enrolment from the CLI or an authenticated page: show a QR code once, confirm one code, set `mfa_enrolled_at`, and issue one-time recovery codes (stored hashed).
3. Login becomes password → TOTP code. Only then does the session get `mfa_verified=True`. Add a `mfa_verified_at` column to `user_sessions`.
4. Step-up: a live mutation needs `mfa_verified_at` within the last 5 minutes, otherwise the UI asks for a fresh code.
5. Require enrolment for every admin before setting `LIVE_MUTATIONS_ENABLED`. Tests: wrong or reused code rejected, codes throttled like passwords, recovery codes work once.

## Decisions made (Oct 2026)

* Initial roles: the owner is **admin**, the client is **viewer**. Operator exists but isn't granted by default.
* 2FA is required before any live account mutation (path above).
* Local-only during development; the `ENVIRONMENT=production` settings are ready for hosted HTTPS.

## Original open questions (answered above)

1. Who will log in at first (just you, or the client too), and which roles?
2. Should TOTP two-factor be part of this step, or deferred until before live changes?
3. Is "logged-in user on this PC only" (still bound to `127.0.0.1`) right until deployment?
