# SP-API setup and access check

> **Status:** nothing in this project has contacted Amazon yet. The access check below has only been tested against mocked HTTP. Run it against a real account only with the account owner's explicit approval.

## 1. Registration route: UNRESOLVED

How this project will be authorized to read the client's US seller account **has not been decided**. It must be confirmed with the client, and where needed with Amazon, before anyone registers anything. **Don't ask the client to register or authorize an app until this is settled.**

The options as Amazon documents them. These are summaries, not recommendations; check the linked pages for current terms.

| Route | What Amazon documents | Open question for this project |
|---|---|---|
| **Private application** | Built for an organization's own internal use and self-authorized from Seller Central (or the Solution Provider Portal). For Seller Central, the **Primary User** of the account must self-authorize, producing a refresh token. Draft apps can be self-authorized. ([Authorize private applications](https://developer-docs.amazon/sp-api/docs/self-authorization)) | Whether an outside developer may own a private app that reads *the client's* seller account, or whether the client must register it under their own developer profile. Amazon's seller-side docs don't clearly cover agencies. |
| **Public application** | For developers serving multiple selling partners. Each partner authorizes through an OAuth flow, and an Appstore listing and developer profile review are involved. ([Register as a public developer](https://developer-docs.amazon.com/sp-api/lang-US/docs/register-as-a-public-developer)) | Whether the review, listing and authorization limits are appropriate for a single-client engagement. |
| **Service-provider arrangement** | Amazon has programmes for third parties working for sellers (Solution Provider Portal, and user permissions on the seller's own account). | Which of these, if any, grants **API** authorization (a refresh token) on the client's behalf, as opposed to Seller Central user access. To be confirmed with Amazon. |

Whichever route is chosen:
* **Roles:** request only **Inventory and Order Tracking** and **Amazon Fulfillment**, with no restricted (personal-data) roles. Amazon reviews role requests, so approval isn't guaranteed.
* **Secrets:** the LWA client ID and secret, the refresh token and the seller ID (Merchant Token) go only into `backend/.env` on the machine that runs the sync. They're never sent by email or chat, and never committed to Git.

## 2. Configure (once a route is approved)

In `backend/.env`, which is git-ignored:

```
APP_MODE=live
SP_API_LWA_CLIENT_ID=...
SP_API_LWA_CLIENT_SECRET=...
SP_API_REFRESH_TOKEN=...
SP_API_SELLER_ID=...            # Merchant Token, required for the listings check
SP_API_MARKETPLACE_ID=ATVPDKIKX0DER
```

Live account changes remain impossible regardless: two-factor authentication isn't built, and the live-mutation switches stay off.

## 3. Run the read-only access check

From `backend\`:

```powershell
# 1) Plan only: prints the exact request, sends NOTHING, exits with 9.
.venv\Scripts\python -m app.cli sp-api-check

# 2) Only with the account owner's approval: 1 token exchange + 1 read request.
.venv\Scripts\python -m app.cli sp-api-check --confirm
.venv\Scripts\python -m app.cli sp-api-check --operation inventory --confirm
```

**What it sends.** With `--confirm`, it sends one token request, then **one** GET. Retries happen only under the existing bounded policy (`SP_API_MAX_RETRIES`, default 4), and only for throttling, server errors or timeouts.

| `--operation` | Request | Verifies role |
|---|---|---|
| `listings` (default) | `GET /listings/2021-08-01/items/{sellerId}?marketplaceIds=ATVPDKIKX0DER&includedData=summaries&pageSize=1` (Listings Items API `searchListingsItems`) | Inventory and Order Tracking |
| `inventory` | `GET /fba/inventory/v1/summaries?granularityType=Marketplace&granularityId=ATVPDKIKX0DER&marketplaceIds=ATVPDKIKX0DER&details=true` (FBA Inventory API `getInventorySummaries`, first page) | Amazon Fulfillment |

It never calls the Orders API and never requests buyer or recipient data. It prints statuses, Amazon request IDs and record **counts** only. It never prints credentials, tokens, headers or response contents. It doesn't touch the database or the sync jobs.

**How to read the result.** The check has two separate stages:
1. **Token exchange OK** proves only that Login with Amazon accepts the credentials. It does **not** prove the seller authorized the app or that any role is granted.
2. **API authorization OK** proves that the seller authorization and the one role behind that operation work for the marketplace. It says nothing about other operations or roles.

| Exit code | Meaning |
|---|---|
| 0 | Passed: both stages OK and the response matches the documented schema |
| 2 | Configuration missing (names the variables; nothing sent) |
| 3 | Token rejected by Login with Amazon (API not attempted) |
| 4 | Login with Amazon unavailable |
| 5 | Token OK, but **API access denied** (missing role, app not authorized for this seller or marketplace, or token refused) |
| 6 | Throttled, timed out or server error after bounded retries (access not determined) |
| 7 | Request rejected (4xx), or the response isn't the documented structure |
| 8 | Access works, but records don't match the documented schema (see `SP_API_SCHEMA_ASSUMPTIONS.md`) |
| 9 | Not run: `--confirm` wasn't given, so nothing was sent |

A passing check is a protocol and authorization check for one operation. It doesn't mean the live syncs are ready. Their recovery rules and schema assumptions (see `SP_API_SYNC_RECOVERY.md` and `SP_API_SCHEMA_ASSUMPTIONS.md`) still need reviewing against real responses. The same is true of Amazon's sandbox: a sandbox pass is a protocol test only, not proof that the client's account works.
