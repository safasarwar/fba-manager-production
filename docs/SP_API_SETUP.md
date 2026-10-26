# SP-API setup guide (Phase 2, read-only)

> **Not production-ready.** No real Amazon account has been connected or verified. The live SP-API code has only been tested against mocked HTTP responses built from Amazon's documentation. Don't use this system for live account management.

Amazon documentation checked: **2026-10-23**. Amazon changes these pages and policies; re-check the links before acting.

---

## 1. Registration route: UNRESOLVED DECISION

**No registration route has been selected.** The choice depends on three things:

1. **The client's account.** Who the Primary User is, whether the client is willing to register a developer profile themselves, and whether they'll self-authorize.
2. **Our status.** Whether we act as the client's in-house developer, register our own developer profile, or join Amazon's service-provider programme.
3. **Amazon's requirements and review.** Amazon decides who may register and which roles are granted. **Approval isn't guaranteed, and this guide doesn't predict timelines.**

**Don't ask the client to register or authorize any application until this decision has been made with them and, where needed, confirmed with Amazon.**

### 1.1 What Amazon documents for each route

| | **Private application** | **Public application** | **Service-provider access** |
|---|---|---|---|
| **Intended for** | An organization integrating *its own* business. Registration option: "Private Developer: I build application(s) that integrate my own company with Amazon Services APIs." Amazon: "Private applications are available only to your organization." | Developers whose applications "serve sellers, vendors, or both". | "Third-party companies or professionals who help sellers manage and grow their businesses by offering specialized services". The Service Provider Network covers categories such as account management. |
| **Where registered** | Seller Central → Apps and Services → Develop Apps, or the Solution Provider Portal for migrated users. Developer profile with "Private Developer" data access. | Solution Provider Portal (Settings → Developer Profile) or Seller Central → Apps and Services → Develop Apps, choosing "Public Developer". | Solution Provider Portal, which "operates independently" of Seller Central. One administrator registers for the organization and manages permissions. |
| **Prerequisites stated by Amazon** | Developer profile: contact details, data access, roles, use cases, security controls. Agree to the Solution Provider Portal Agreement, Acceptable Use Policy and Data Protection Policy. Identity and business documents may be requested. | As for private, plus a **publicly available website** describing services to sellers ("under construction" or "log-in only" sites aren't accepted), and listing in the Selling Partner Appstore. | Organization registration, service categories and requested roles, all reviewed. |
| **How the seller authorizes API access** | **Self-authorization only**, at most 10. For Seller Central, "you must be the **Primary User** of that account" to self-authorize. Each authorization produces a refresh token. | **OAuth.** The seller authorizes through the website workflow or the Appstore. Unlisted (draft) apps are limited to 25 OAuth authorizations (`version=beta` for drafts); listed apps are unlimited. Sellers must reauthorize every 365 days and whenever a role is added. | **Not documented as an API-token route.** Amazon's service-provider pages cover registration, permissions and roles but don't describe how a seller's refresh token is issued through this programme. Seller Central or partner permissions are *account* access, which is a different thing from SP-API authorization. |
| **Approval** | Amazon evaluates the profile and opens a case. You must answer follow-up questions within **5 days** or the case closes. "The decision to grant or deny … access is made based on the information that you provide." | Standard review of functionality, policy compliance and data security, with the same 5-day reply rule. Restricted (PII) roles add more review stages; this project requests none. | Registration and roles are reviewed. Amazon verifies the identity of service-provider account owners. |
| **Who must act** | The **client's organization** registers. The **client's Primary User** self-authorizes. | **We** register and get approved, then the **client** authorizes our app through OAuth. | **We** register as a service provider. The **client** grants permissions. The API authorization step is unclear and would still need one of the other routes. |

### 1.2 Questions to settle before choosing

* **Private app:** can a private application owned by an outside developer read *the client's* account, given "available only to your organization"? Or must the client register it under their own developer profile and run or host the integration as theirs?
* **Public app:** is a public developer profile and OAuth authorization appropriate for one client? Amazon expects Appstore listing, and an unlisted app is capped at 25 authorizations and requires yearly reauthorization.
* **Service provider:** does service-provider status lead to any SP-API authorization for the client's data, or only to Seller Central account access? This needs confirming with Amazon.
* For any route: who is the Primary User, and who will hold and protect the refresh token?

## 2. Roles, seller authorization and token exchange are three different things

| Step | What it means | Who controls it | How you know it worked |
|---|---|---|---|
| **Role approval** | Amazon grants the *developer profile and app* permission to call certain operations | Amazon (review) | Roles shown as approved on the developer profile and selectable on the app |
| **Seller authorization** | The *seller* authorizes the app for their account, producing a refresh token | The client: Primary User self-authorization (private) or OAuth (public) | A refresh token exists for that seller and app |
| **Token exchange** | Our software swaps the refresh token for a 1-hour access token | Login with Amazon | `sp-api-check` stage 1 |
| **API authorization** | A real read call succeeds for the seller, marketplace and role | All three steps above | `sp-api-check` stage 2 |

A successful token exchange proves only stage 3. A 403 at stage 4 usually means the role isn't granted or the seller hasn't authorized the app for that marketplace.

### Roles this project would request (least privilege, no restricted roles)

| Data | Operation (version) | Role(s) Amazon lists (any one is enough) | Role we'd request |
|---|---|---|---|
| Listings and size variations | Listings Items `searchListingsItems` (2021-08-01) | Inventory and Order Tracking; Product Listing | **Inventory and Order Tracking** |
| Orders | Orders `searchOrders` (**v2026-01-01**; v0 must be migrated off by 2027-03-27) | Includes Inventory and Order Tracking, among many others | **Inventory and Order Tracking** |
| FBA inventory | FBA Inventory `getInventorySummaries` (v1) | Amazon Fulfillment; Product Listing | **Amazon Fulfillment** |

**Amazon roles aren't read-only.** "Inventory and Order Tracking" also allows editing and deleting listings. This project enforces read-only access in code: a GET-only transport, an allow-list of three operations, and refusal of buyer and recipient data sets. Pricing and account-health reads would need further roles (e.g. Pricing, Selling Partner Insights) and aren't implemented.

## 3. Credential handling

* `backend/.env` only, on the machine that runs the system. It's git-ignored. Never commit it, email it, paste it into chat or put it in tickets.
* Values: `SP_API_LWA_CLIENT_ID`, `SP_API_LWA_CLIENT_SECRET`, `SP_API_REFRESH_TOKEN`, `SP_API_SELLER_ID` (Merchant Token), and `SP_API_MARKETPLACE_ID=ATVPDKIKX0DER`.
* The client should ideally enter the values themselves, or share them through a password manager.
* Access tokens live only in memory. Logs are scrubbed of anything token-shaped and of every registered secret.
* Generating a new refresh token doesn't invalidate earlier ones. If a token is exposed, revoke the app's authorization in Seller Central and authorize again.

## 4. The read-only access check

```powershell
cd backend
# Default: prints the plan only. NOTHING is sent. Exit code 9.
.venv\Scripts\python -m app.cli sp-api-check
.venv\Scripts\python -m app.cli sp-api-check --operation inventory

# --confirm MAKES REAL REQUESTS to Amazon: 1 token exchange + 1 read request
# (+ bounded retries on throttling, 5xx or timeouts only).
# Run only with the account owner's explicit approval.
.venv\Scripts\python -m app.cli sp-api-check --confirm
.venv\Scripts\python -m app.cli sp-api-check --operation inventory --confirm
```

| `--operation` | Exact request | Verifies |
|---|---|---|
| `listings` (default) | `GET /listings/2021-08-01/items/{SP_API_SELLER_ID}?marketplaceIds=ATVPDKIKX0DER&includedData=summaries&pageSize=1` | Inventory and Order Tracking |
| `inventory` | `GET /fba/inventory/v1/summaries?granularityType=Marketplace&granularityId=ATVPDKIKX0DER&marketplaceIds=ATVPDKIKX0DER&details=true` | Amazon Fulfillment |

It never calls the Orders API and never requests buyer or recipient data. It prints statuses, request IDs and record counts only. It doesn't touch the jobs. With `--confirm` it opens the configured database (creating or migrating it with a backup if needed) **only** to share the SP-API rate limits with the running app. It writes nothing else there. Without `--confirm` nothing is opened.

| Exit | Meaning |
|---|---|
| 0 | Passed: token exchange and one read request OK, and the response matches the documented schema |
| 2 | Configuration missing (variable names shown; nothing sent) |
| 3 | Token rejected by Login with Amazon (API not attempted) |
| 4 | Login with Amazon unavailable |
| 5 | Token OK, but API access denied: role not granted, app not authorized for this seller or marketplace, or token refused |
| 6 | Throttled, timed out or server error after bounded retries (access not determined) |
| 7 | Request rejected (4xx) or unexpected response structure |
| 8 | Access OK, but records don't match the documented schema |
| 9 | Not run (no `--confirm`) |

A pass covers **one operation and one role only**. Amazon's sandbox is a protocol test, not proof that the client's account works.

## 5. Live-sync limitations (all still open)

* **Real response formats are unverified.** The models and mapping follow Amazon's documentation; every assumption is listed in [SP_API_SCHEMA_ASSUMPTIONS.md](SP_API_SCHEMA_ASSUMPTIONS.md). That includes the business meaning of `proceeds.grandTotal`, which is therefore never shown as revenue.
* **The order backfill takes time.** The first sync covers 60 days. `searchOrders` allows a burst of 20 calls, then roughly one every 3 minutes, at up to 100 orders per page. A large backfill therefore spans several runs, each ending as `partial` with progress saved. Real duration depends on the account's order volume and Amazon's actual limits for it, and hasn't been measured.
* **Rate limits are shared through the database** by every process using it: the API server, the scheduler and `sp-api-check`. See `SP_API_SYNC_RECOVERY.md`. Separate installations on the same seller account don't coordinate.
* **Database migrations are needed.** Existing SQLite files keep their original column rules because there are no migrations yet (Alembic is planned). A live database must start fresh, and a hosted Postgres database needs proper migrations first.
* **Pricing and account-health integrations are missing.** In live mode these jobs fail clearly with "not implemented". They don't fall back to mock data.
* **Listings cap.** `searchListingsItems` pages through at most 1,000 SKUs; larger catalogs would need the Reports API.
* **No live writes of any kind.** Live account mutations also need two-factor authentication, which isn't built.
* **Other gaps** are recorded in [SP_API_SYNC_RECOVERY.md](SP_API_SYNC_RECOVERY.md): the pagination-filter assumption, and that the dashboard changes for live data haven't been checked in a browser.

## 6. Production readiness

**Not production-ready.** Before any live account management:
1. A registration route is agreed with the client and confirmed against Amazon's requirements.
2. Amazon approves the roles, and the client authorizes the app.
3. The read-only check passes, with the owner's approval, and real responses are reviewed against the schema assumptions.
4. Database migrations, a hosted deployment with HTTPS, backups and monitoring are in place.
5. Pricing, account health and two-factor authentication are built before any related live feature is enabled.

## Sources (checked 2026-10-23)

* [Register as a Private SP-API Developer](https://developer-docs.amazon/sp-api/docs/register-as-a-private-developer)
* [Register as a Public SP-API Developer](https://developer-docs.amazon/sp-api/docs/register-as-a-public-developer)
* [Register as a Service Provider (Setup and Migration)](https://developer-docs.amazon/sp-api/docs/register-as-a-service-provider)
* [Amazon Service Provider Network overview](https://developer.amazonservices.com/service-provider-network/amazon-service-provider-network-overview)
* [Authorize Private Applications (self-authorization)](https://developer-docs.amazon/sp-api/docs/self-authorization)
* [Authorize Public Applications](https://developer-docs.amazon/sp-api/docs/authorize-public-applications)
* [Website Authorization Workflow](https://developer-docs.amazon/sp-api/docs/website-authorization-workflow)
* [Application Authorization Limits](https://developer-docs.amazon/sp-api/docs/application-authorization-limits)
* [Selling Partner API Roles](https://developer-docs.amazon/sp-api/docs/roles-in-the-selling-partner-api)
* [Role Mappings for SP-API Operations](https://developer-docs.amazon/sp-api/docs/role-mappings)
* [Connecting to the SP-API (LWA token exchange)](https://developer-docs.amazon/sp-api/docs/connecting-to-the-selling-partner-api)
* [SP-API no longer requires AWS IAM or Signature V4](https://developer-docs.amazon.com/sp-api/changelog/sp-api-will-no-longer-require-aws-iam-or-aws-signature-version-4)
* [Orders API v2026-01-01 announcement](https://developer-docs.amazon.com/sp-api/changelog/new-introducing-the-orders-api-v2026-01-01)
* [Onboarding: Prepare for registration](https://developer-docs.amazon/sp-api/docs/onboarding-step-1-prepare-for-registration)
