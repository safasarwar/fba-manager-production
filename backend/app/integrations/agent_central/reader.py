"""Read-only Agent Central reader: the documented REST GET endpoints the dashboard needs.

KEY CHECK (fail closed). Contract: docs/vendor/agent-central/openapi-v1-2026-10-31.json,
`RestV1AccountResponse` ("key_scope and permissions alone do not determine read-only access;
check tool_access.amazon_writes_enabled"). GET /v1/account is checked at the start of every sync
job (live_agent_central._reader) and before any other data read older than KEY_RECHECK_SECONDS.
The key is accepted only if `tool_access` shows no Amazon-write tool AND no state-side-effect
tool, the key is active, covers the whole marketplace (scope tenant/marketplace, never brand),
holds no write-gate permission (fba_inbound:write), has the inventory domain and a connected
Seller Central, and every required field is present with its documented type. A key is never
taken to be read-only because of its key_scope, an empty permissions list, or REST being GET-only.
The values checked are copied from the specification; nothing undocumented is accepted.

PAGINATION (R3) is conservative. A read is complete only when the provider says so:
  * `next_offset` advances the read; one that does not move forward is suspect (a loop);
  * the documented offset maximum (10,000) is never exceeded: the read stops and is marked
    incomplete;
  * `next_offset: null` with `more_rows_possible: true`, or a full page with no paging
    information, is incomplete - never assumed to be the end;
  * the same key twice across pages makes the read suspect (unstable offset paging).

NOT OFFERED (never estimated): account health (no endpoint, R8) - account_health() raises
ProviderCapabilityUnsupported, so the account-health gate stays closed. There is no write method
at all, and no write verification: no read carries an observation time (R7).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from app.config import Settings
from app.integrations.agent_central.http import (
    LIMIT_MAX,
    OFFSET_MAX,
    AcResponse,
    AgentCentralHttpClient,
    AgentCentralMalformedResponse,
)
from app.integrations.agent_central.mapping import (
    AcFeeEstimate,
    AcInventory,
    AcListing,
    AcOfferSummary,
    AcOrder,
    AcOrderItem,
    ReadResult,
    SourceDates,
    code_value,
    map_fee_estimate,
    map_inventory,
    map_listing,
    map_offer_row,
    map_order,
    map_order_item,
    source_dates,
    summarize_offers,
)
from app.integrations.base import (
    AccountHealthDTO,
    LiveIntegrationNotImplemented,
    PermanentIntegrationError,
    PriceQuoteDTO,
    ProviderCapabilityUnsupported,
)
from app.integrations.sp_api.mapping import (
    MalformedRecordsError,
    RejectedRecord,
    currency_for,
    require_clean,
)
from app.jobs.sanity import SuspectDataError

# From RestV1AccountResponse (openapi-v1-2026-10-31.json): the documented values...
DOCUMENTED_KEY_SCOPES = frozenset({"tenant", "marketplace", "brand"})
DOCUMENTED_STATUSES = frozenset({"active", "expired", "past_due", "canceled", "suspended",
                                 "revoked", "no_amazon"})
DOCUMENTED_PERMISSIONS = frozenset({"agent_actions:read", "fba_inbound:write"})
PERMISSIONS_SEMANTICS = "special_capabilities_not_general_write_scope"
TOOL_ACCESS_BASIS = "key_configuration"
# ...and the subset accepted for this strictly read-only adapter (owner decisions 2026-10-31):
ACCEPTED_KEY_SCOPES = frozenset({"tenant", "marketplace"})   # brand may cover part of a catalog
ACCEPTED_PERMISSIONS = frozenset({"agent_actions:read"})      # fba_inbound:write is a write gate
ACCEPTED_STATE_SIDE_EFFECT_TOOLS: frozenset[str] = frozenset()  # none (names undocumented)
REQUIRED_DOMAIN = "inventory"   # "Requires the 'inventory' domain" on every endpoint we read
KEY_RECHECK_SECONDS = 300.0

PAGE_LIMIT = LIMIT_MAX
MAX_PAGES = OFFSET_MAX // PAGE_LIMIT + 1     # offsets 0, 1000, ..., 10000

ACCOUNT_HEALTH_UNSUPPORTED = (
    "Agent Central does not provide account health: its REST API has no account-health, "
    "seller-performance or policy endpoint. Nothing was read and nothing is estimated from "
    "other data, so the account-health gate stays closed.")


# Data categories (services/freshness.py) this provider does not offer: shown as "unsupported".
UNSUPPORTED_CATEGORIES = {
    "account_health": "Not offered by Agent Central (no account-health endpoint). Live price "
                      "changes stay blocked by the account-health gate.",
    "ppc": "Not built for Agent Central in this phase (campaign metrics have no date dimension; "
           "state and budget need a live per-profile read).",
}


class AgentCentralKeyUnverified(PermanentIntegrationError):
    """The start-up key check did not pass. No data request was made."""


@dataclass(frozen=True)
class KeyCheck:
    passed: bool
    reasons: tuple[str, ...]
    # Non-secret facts for job results and the status page. NEVER key_prefix (a prefix of the
    # secret), tenant_id or connection_id.
    summary: dict


_MISSING = object()


def _is_str_list(v) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _has_type(v, kind) -> bool:
    """JSON types as documented; booleans never count as numbers."""
    if kind == "str_list":
        return _is_str_list(v)
    if kind == "num_list":
        return isinstance(v, list) and all(
            isinstance(x, (int, float, Decimal)) and not isinstance(x, bool) for x in v)
    if kind is int:
        return isinstance(v, int) and not isinstance(v, bool)
    return isinstance(v, kind)


def check_account(data, *, marketplace_id: str) -> KeyCheck:
    """Pure check of a /v1/account `data` object. Every rule refuses on its own; anything
    missing, null where the schema says non-null, or of the wrong type refuses."""
    reasons: list[str] = []
    if not isinstance(data, dict):
        return KeyCheck(False, ("account data is not an object",), {})

    def field(name, kind, *, nullable=False, where=data, label=None):
        label = label or name
        v = where.get(name, _MISSING) if isinstance(where, dict) else _MISSING
        if v is _MISSING:
            reasons.append(f"{label} is missing")
            return _MISSING
        if v is None:
            if not nullable:
                reasons.append(f"{label} is null")
                return _MISSING
            return None
        if not _has_type(v, kind):
            reasons.append(f"{label} has the wrong type")
            return _MISSING
        return v

    # every required field of RestV1AccountResponse.data, with its documented type
    api_version = field("api_version", str)
    field("tenant_id", str)
    field("key_prefix", str, nullable=True)
    scope = field("key_scope", str)
    status = field("status", str)
    mp = field("marketplace_id", str)
    field("connection_id", str, nullable=True)
    tz = field("reporting_time_zone", str, nullable=True)
    domains = field("enabled_domains", "str_list")
    perms = field("permissions", "str_list")
    semantics = field("permissions_semantics", str)
    tools = field("tool_access", dict)
    field("ads_profile_ids", "num_list")
    field("max_exposure_lookback_days", int, nullable=True)
    conns = field("connections", dict)

    if api_version is not _MISSING and api_version != "v1":
        reasons.append("api_version is not v1")
    if status is not _MISSING and status != "active":
        reasons.append(f"key status is '{code_value(status)}', not active"
                       if status in DOCUMENTED_STATUSES else "key status is undocumented")
    if mp is not _MISSING and mp != marketplace_id:
        reasons.append(f"the key is for marketplace {code_value(mp)}, not {marketplace_id}")
    if scope is not _MISSING:
        if scope not in DOCUMENTED_KEY_SCOPES:
            reasons.append("key_scope is undocumented")
        elif scope not in ACCEPTED_KEY_SCOPES:
            reasons.append(f"key_scope '{scope}' covers only part of the account (coverage, not "
                           "access); only tenant or marketplace is accepted")
    if perms is not _MISSING:
        unknown = sorted({p for p in perms if p not in DOCUMENTED_PERMISSIONS})
        refused = sorted({p for p in perms if p in DOCUMENTED_PERMISSIONS}
                         - ACCEPTED_PERMISSIONS)
        if unknown:
            reasons.append(f"{len(unknown)} undocumented permission value(s)")
        if refused:
            reasons.append("permission(s) not accepted for a read-only key: " + ", ".join(refused))
    if semantics is not _MISSING and semantics != PERMISSIONS_SEMANTICS:
        reasons.append("permissions_semantics does not match the specification")
    if domains is not _MISSING and REQUIRED_DOMAIN not in domains:
        reasons.append(f"the '{REQUIRED_DOMAIN}' domain is not enabled")

    writes = write_tools = side_tools = _MISSING
    if tools is not _MISSING:
        basis = field("basis", str, where=tools, label="tool_access.basis")
        writes = field("amazon_writes_enabled", bool, where=tools,
                       label="tool_access.amazon_writes_enabled")
        write_tools = field("enabled_write_tools", "str_list", where=tools,
                            label="tool_access.enabled_write_tools")
        side_tools = field("enabled_state_side_effect_tools", "str_list", where=tools,
                           label="tool_access.enabled_state_side_effect_tools")
        if basis is not _MISSING and basis != TOOL_ACCESS_BASIS:
            reasons.append("tool_access.basis is not key_configuration")
        if writes is True:
            reasons.append("tool_access.amazon_writes_enabled is true: the key allows Amazon "
                           "writes")
        if write_tools is not _MISSING and write_tools:
            reasons.append(f"tool_access.enabled_write_tools lists {len(write_tools)} write "
                           "tool(s): " + ", ".join(sorted(code_value(x) for x in write_tools)[:10]))
        if writes is False and write_tools not in (_MISSING, []):
            reasons.append("contradictory tool_access: amazon_writes_enabled is false but write "
                           "tools are listed")
        if writes is True and write_tools == []:
            reasons.append("contradictory tool_access: amazon_writes_enabled is true but no "
                           "write tool is listed")
        if side_tools is not _MISSING:
            refused = sorted({x for x in side_tools if x not in ACCEPTED_STATE_SIDE_EFFECT_TOOLS})
            if refused:
                reasons.append(f"tool_access.enabled_state_side_effect_tools lists "
                               f"{len(refused)} tool(s) (none are accepted): "
                               + ", ".join(code_value(x) for x in refused[:10]))

    seller = (field("seller_central", dict, where=conns, label="connections.seller_central")
              if conns is not _MISSING else _MISSING)
    if conns is not _MISSING:
        ads = field("amazon_ads", dict, where=conns, label="connections.amazon_ads")
        for name, node in (("seller_central", seller), ("amazon_ads", ads)):
            if node is not _MISSING:
                field("connected", bool, where=node, label=f"connections.{name}.connected")
                field("connected_at", str, nullable=True, where=node,
                      label=f"connections.{name}.connected_at")
    if seller is not _MISSING and seller.get("connected") is False:
        reasons.append("Seller Central is not connected")

    summary = {k: v for k, v in {
        "key_scope": scope, "status": status, "enabled_domains": domains,
        "permissions": perms, "amazon_writes_enabled": writes,
        "write_tools": len(write_tools) if isinstance(write_tools, list) else None,
        "state_side_effect_tools": len(side_tools) if isinstance(side_tools, list) else None,
        "reporting_time_zone": tz,
    }.items() if v is not _MISSING}
    return KeyCheck(not reasons, tuple(dict.fromkeys(reasons)), summary)


class AgentCentralReader:
    provider = "agent_central"

    def __init__(self, http: AgentCentralHttpClient, settings: Settings, *,
                 clock: Callable[[], float] = time.monotonic):
        self.http = http
        self.marketplace_id = settings.sp_api_marketplace_id
        self.currency = currency_for(self.marketplace_id)
        self.amazon_sales_channel = settings.agent_central_amazon_sales_channel
        self._clock = clock
        self.key_verified = False
        self._verified_at: float | None = None
        self.last_check: KeyCheck | None = None

    # -- start-up key check -----------------------------------------------------------------

    def verify_key(self) -> KeyCheck:
        """GET /v1/account and check it. Any failure (including 401/403, which propagate)
        leaves the key unverified, so no data request follows."""
        self.key_verified, self._verified_at = False, None
        resp = self.http.get("account")
        check = check_account(resp.data, marketplace_id=self.marketplace_id)
        self.last_check = check
        if not check.passed:
            raise AgentCentralKeyUnverified(
                "Agent Central key check refused: " + "; ".join(check.reasons)
                + ". No data was requested.")
        self.key_verified, self._verified_at = True, self._clock()
        return check

    def _require_verified(self) -> None:
        if (not self.key_verified or self._verified_at is None
                or self._clock() - self._verified_at > KEY_RECHECK_SECONDS):
            self.verify_key()

    # -- paged reads ------------------------------------------------------------------------

    def _read_all(self, name: str, params: dict, mapper: Callable, key: Callable,
                  checkpoint: Callable[[], None] | None = None) -> ReadResult:
        self._require_verified()
        result: ReadResult = ReadResult()
        seen: set = set()
        offset = 0
        while True:
            if checkpoint:
                checkpoint()
            resp = self.http.get(name, {**params, "limit": PAGE_LIMIT, "offset": offset})
            result.pages += 1
            if result.retrieved_at is None:
                result.retrieved_at, result.generated_at = resp.retrieved_at, resp.generated_at
            for i, raw in enumerate(resp.data):
                rec = mapper(raw, offset + i, currency=self.currency)
                if isinstance(rec, RejectedRecord):
                    result.rejected.append(rec)
                    continue
                k = key(rec)
                if k in seen:
                    raise SuspectDataError(
                        f"{name}: the same record ({str(k)[:64]}) was returned twice while "
                        "paging; the data changed during the read. Nothing was saved.")
                seen.add(k)
                result.records.append(rec)
            next_offset = self._next_offset(name, resp, offset)
            if next_offset is None:
                return result
            if isinstance(next_offset, str):  # an "incomplete" reason, not an offset
                result.complete, result.incomplete_reason = False, next_offset
                return result
            if next_offset > OFFSET_MAX or result.pages >= MAX_PAGES:
                result.complete = False
                result.incomplete_reason = (f"more rows exist beyond the documented offset limit "
                                            f"of {OFFSET_MAX}")
                return result
            offset = next_offset

    @staticmethod
    def _next_offset(name: str, resp: AcResponse, offset: int) -> int | str | None:
        """The next offset; None when the read is complete; a str reason when it is not."""
        pag = resp.meta.get("pagination")
        full = len(resp.data) >= PAGE_LIMIT
        if pag is None:
            return "a full page came back without paging information" if full else None
        if not isinstance(pag, dict):
            raise AgentCentralMalformedResponse(f"{name}: meta.pagination is not an object")
        nxt, more = pag.get("next_offset"), pag.get("more_rows_possible")
        if nxt is not None and (isinstance(nxt, bool) or not isinstance(nxt, int)):
            raise AgentCentralMalformedResponse(f"{name}: next_offset is not an integer")
        if more is not None and not isinstance(more, bool):
            raise AgentCentralMalformedResponse(f"{name}: more_rows_possible is not a boolean")
        if nxt is not None:
            if nxt <= offset:
                raise SuspectDataError(f"{name}: pagination did not advance (next_offset "
                                       f"{nxt} after offset {offset}). Nothing was saved.")
            return nxt
        if more is True:
            return "the provider reports more rows but gave no next offset"
        if more is None and full:
            return "a full page came back without a definite end of data"
        return None

    def listings(self, checkpoint=None) -> ReadResult[AcListing]:
        r = self._read_all("listings", {"sort_by": "sku", "sort_order": "asc"}, map_listing,
                           key=lambda x: x.sku, checkpoint=checkpoint)
        r.source = source_dates("snapshot_date", [x.snapshot_date for x in r.records])
        return r

    def inventory(self, checkpoint=None) -> ReadResult[AcInventory]:
        # The endpoint documents one row per SKU/ASIN/condition, but our snapshot holds one row
        # per SKU. How several rows of one SKU (e.g. two conditions) should combine is not
        # documented, so such a SKU makes the read suspect rather than being merged or picked by
        # guesswork. The identical row twice is a paging problem and is reported as such.
        r = self._read_all("inventory", {"sort_by": "sku", "sort_order": "asc"}, map_inventory,
                           key=lambda x: (x.sku, x.condition, x.asin), checkpoint=checkpoint)
        by_sku: dict[str, list] = {}
        for x in r.records:
            by_sku.setdefault(x.sku, []).append(x)
        multi = {sku: rows for sku, rows in by_sku.items() if len(rows) > 1}
        if multi:
            sku, rows = sorted(multi.items())[0]
            conditions = ", ".join(sorted(code_value(x.condition or "none") for x in rows))
            raise SuspectDataError(
                f"inventory: {len(multi)} SKU(s) have several rows (e.g. {sku[:64]}: "
                f"{len(rows)} rows, conditions {conditions}). Combining them into one snapshot "
                "is not documented, so nothing was saved.")
        r.source = source_dates("snapshot_date", [x.snapshot_date for x in r.records])
        return r

    def orders(self, start: date, end: date, checkpoint=None) -> ReadResult[AcOrder]:
        """Orders PURCHASED in [start, end] (inclusive UTC dates; the documented filter). Both
        dates are always sent: the document contradicts itself on the default range (R3)."""
        r = self._read_all("orders", {"start_date": start.isoformat(),
                                      "end_date": end.isoformat(), "sort_by": "order_id",
                                      "sort_order": "asc"},
                           map_order, key=lambda x: x.order_id, checkpoint=checkpoint)
        r.source = SourceDates(
            None, note="orders carry purchase dates only; no sync or update time is documented")
        return r

    def order_items(self, start: date, end: date, checkpoint=None) -> ReadResult[AcOrderItem]:
        return self._read_all("order_items", {"start_date": start.isoformat(),
                                              "end_date": end.isoformat(),
                                              "sort_by": "order_id", "sort_order": "asc"},
                              map_order_item, key=lambda x: x.order_item_id,
                              checkpoint=checkpoint)

    def amazon_orders(self, orders: list[AcOrder]) -> tuple[list[AcOrder], dict[str, int]]:
        """Only orders sold on this marketplace: (kept, {other channel value: count excluded})."""
        kept, excluded = [], {}
        for o in orders:
            if o.sales_channel == self.amazon_sales_channel:
                kept.append(o)
            else:
                key = code_value(o.sales_channel)
                excluded[key] = excluded.get(key, 0) + 1
        return kept, excluded

    def fee_estimates(self, checkpoint=None) -> ReadResult[AcFeeEstimate]:
        r = self._read_all("fee_estimates", {"view": "current", "sort_by": "sku",
                                             "sort_order": "asc"},
                           map_fee_estimate, key=lambda x: x.sku, checkpoint=checkpoint)
        r.source = source_dates("snapshot_date", [x.snapshot_date for x in r.records])
        return r

    # -- live per-ASIN read -----------------------------------------------------------------

    def offer_summary(self, asin: str, warnings: list[str],
                      rejected: list[RejectedRecord]) -> AcOfferSummary | None:
        """One live offer-listings read (consumes Amazon quota; 503 on Amazon throttling). The
        rows carry no time: the observation time of the result is unknown."""
        self._require_verified()
        resp = self.http.get("offer_listings", {"asin": asin, "item_condition": "New",
                                                "customer_type": "Consumer"})
        rows = []
        for i, raw in enumerate(resp.data):
            rec = map_offer_row(raw, i, currency=self.currency)
            if isinstance(rec, RejectedRecord):
                rejected.append(rec)
            elif rec.asin is not None and rec.asin != asin:
                rejected.append(RejectedRecord("offer", asin, ("row for another ASIN",)))
            else:
                rows.append(rec)
        return summarize_offers(asin, rows, warnings)

    def price_quotes(self, sku_asins: dict[str, str], warnings: list[str],
                     rejected: list[RejectedRecord],
                     checkpoint=None) -> dict[str, AcOfferSummary]:
        """sku -> summary. An ASIN shared by several SKUs is ambiguous (which offer is which?)
        and skipped with a warning."""
        by_asin: dict[str, list[str]] = {}
        for sku, asin in sku_asins.items():
            by_asin.setdefault(asin, []).append(sku)
        out = {}
        for asin, skus in sorted(by_asin.items()):
            if len(skus) > 1:
                warnings.append(f"{asin}: shared by SKUs {', '.join(sorted(skus))[:120]}; "
                                "own offer cannot be matched to one SKU; no price quote")
                continue
            if checkpoint:
                checkpoint()
            summary = self.offer_summary(asin, warnings, rejected)
            if summary is not None:
                out[skus[0]] = summary
        return out

    # -- not offered ------------------------------------------------------------------------

    def account_health(self) -> AccountHealthDTO:
        raise ProviderCapabilityUnsupported(ACCOUNT_HEALTH_UNSUPPORTED)


class AgentCentralSellingPartnerApi:
    """The SellingPartnerApi read contract served by Agent Central, for callers that use it
    (price read-back during reconciliation). READ-ONLY: it has no update_price and no
    preview_price, and declares no write contract, so services/pricing.py refuses any write
    before the gate is even reached."""

    is_mock = False
    supports_idempotency = False
    supports_preview = False

    def __init__(self, reader: AgentCentralReader):
        self._reader = reader

    def get_pricing(self, skus: list[str]) -> list[PriceQuoteDTO]:
        listings = self._reader.listings()
        require_clean(listings, "Agent Central listings")
        asins = {x.sku: x.asin for x in listings.records if x.sku in set(skus) and x.asin}
        warnings: list[str] = []
        rejected: list[RejectedRecord] = []
        summaries = self._reader.price_quotes(asins, warnings, rejected)
        if rejected:
            raise MalformedRecordsError("Agent Central offer listings", rejected)
        return [to_quote(sku, s) for sku, s in summaries.items()]

    def get_account_health(self) -> AccountHealthDTO:
        return self._reader.account_health()

    def _not_used(self, operation: str):
        raise LiveIntegrationNotImplemented(
            f"Agent Central: '{operation}' is served by the paged sync jobs, not this client. "
            "No data was fetched.")

    def list_catalog(self):
        self._not_used("list_catalog")

    def list_orders(self, since: datetime, until: datetime):
        self._not_used("list_orders")

    def get_inventory(self):
        self._not_used("get_inventory")


class AgentCentralAdvertisingApi:
    """Advertising through Agent Central is not built in this phase (read-only REST offers it,
    but metrics have no date dimension and campaign state/budget need a live per-profile read
    whose budget semantics are undocumented). Nothing is returned - never mock data."""

    is_mock = False
    REASON = ("Agent Central advertising sync is not implemented in this phase: /v1/ads/"
              "campaigns has no date dimension, state or budget (R8). No data was fetched.")

    def list_campaigns(self):
        raise LiveIntegrationNotImplemented(self.REASON)

    def get_campaign_metrics(self, start: date, end: date):
        raise LiveIntegrationNotImplemented(self.REASON)


def to_quote(sku: str, s: AcOfferSummary) -> PriceQuoteDTO:
    # observed_at stays None: no Agent Central read documents an observation time (R7), so a
    # quote from it can never verify a price change (services/pricing.py).
    return PriceQuoteDTO(sku=sku, our_price=float(s.our_price),
                         buy_box_price=float(s.buy_box_price) if s.buy_box_price is not None
                         else None,
                         lowest_competitor_price=float(s.lowest_competitor_price)
                         if s.lowest_competitor_price is not None else None,
                         has_buy_box=s.has_buy_box, offer_count=s.offer_count, observed_at=None)
