// Typed client for the FastAPI backend. All calls go through /api (proxied in dev).

export interface JobRun {
  id: number; job_name: string; trigger: string; idempotency_key: string | null;
  status: string; attempts: number; started_at: string; finished_at: string | null;
  duration_ms: number | null; error_type: string | null; error_message: string | null;
  result: Record<string, unknown> | null; mode: string;
}
/** active = open + acknowledged (listed on the Alerts tab); unacknowledged = open only. */
export interface AlertCounts {
  active: number; unacknowledged: number; active_by_severity: Record<string, number>;
}
/** Freshness of one data category, from its latest SUCCESSFUL sync (backend services/freshness.py). */
export interface DataFreshness {
  category: string; label: string; job_name: string;
  status: "fresh" | "stale" | "failed" | "partial" | "never_run" | "unknown";
  message: string; interval_minutes: number | null; stale_after_minutes: number | null;
  last_success_at: string | null; last_attempt_at: string | null;
  last_attempt_status: string | null; age_minutes: number | null;
}
export interface Status {
  version: string; mode: "mock" | "live"; notice: string;
  config: Record<string, unknown> & { live_mutations_armed: boolean; price_max_change_pct: number };
  counts: { products: number; orders: number };
  alerts: AlertCounts;
  last_runs: JobRun[]; freshness: DataFreshness[]; server_time: string;
}
/** revenue is null for live data: Amazon order totals are not confirmed as revenue. */
export interface DailySales { date: string; orders: number; units: number; revenue: number | null }
export interface Overview {
  sales_30d: { orders: number; units: number; revenue: number | null };
  ppc_30d: { spend: number; sales: number; acos: number | null; roas: number | null };
  tacos_30d: number | null;
  inventory_status: Record<string, number>;
  account_health: { status: string; rating: number; captured_at: string } | null;
  alerts: AlertCounts;
  failed_jobs_24h: number; active_skus: number; daily_sales: DailySales[];
}
export interface Product {
  sku: string; asin: string; parent_sku: string | null; is_parent: boolean; title: string;
  size: string | null; status: string; listing_issues: number; current_price: number | null;
  min_price: number | null; max_price: number | null; data_source: string;
}
export interface ProductGroup { parent: Product | null; children: Product[] }
export interface Order {
  amazon_order_id: string; purchase_date: string; status: string; order_total: number;
  ship_state: string | null; data_source: string; items: { sku: string; quantity: number }[];
}
export interface InventoryRow {
  sku: string; title: string; size: string | null; fulfillable: number | null; inbound: number | null;
  reserved: number | null; units_sold_30d: number; daily_velocity: number; days_of_cover: number | null;
  reorder_point: number; recommended_order_qty: number | null; status: string; data_source: string;
  inbound_basis: string;
  /** sellable stock <= reorder point; null = can't be determined */
  reorder_triggered: boolean | null;
  /** target stock level, NOT an order quantity */
  order_up_to_qty: number | null; recommendation_note: string;
}
export interface PricingRow {
  sku: string; title: string; size: string | null; current_price: number | null;
  min_price: number | null; max_price: number | null; buy_box_price: number | null;
  lowest_competitor_price: number | null; has_buy_box: boolean | null; offer_count: number | null;
  unit_margin: number | null; margin_pct: number | null; data_source: string;
}
export interface PpcCampaign {
  campaign_id: string; name: string; campaign_type: string; targeting_type: string; state: string;
  daily_budget: number; impressions: number; clicks: number; spend: number; sales: number;
  orders: number; acos: number | null; roas: number | null; ctr: number | null; cpc: number | null;
}
export interface Ppc { days: number; totals: Omit<PpcCampaign, "campaign_id" | "name" | "campaign_type" | "targeting_type" | "state" | "daily_budget">; campaigns: PpcCampaign[] }
export interface AccountHealth {
  latest: {
    captured_at: string; account_health_rating: number; order_defect_rate: number;
    negative_feedback_rate: number; a_to_z_claim_rate: number; chargeback_rate: number;
    policy_violations: number; ip_complaints: number; listing_suppressions: number; status: string;
  } | null;
}
export interface Alert {
  id: number; category: string; severity: "info" | "warning" | "critical"; title: string;
  message: string; status: string; last_seen_at: string; entity_id: string | null;
}
export interface Job {
  name: string; description: string; interval_minutes: number | null; last_run: JobRun | null;
}
export interface AuditEntry {
  id: number; ts: string; actor: string; action: string; entity_id: string | null; mode: string;
  outcome: string; before: Record<string, unknown> | null; after: Record<string, unknown> | null;
  details: Record<string, unknown> | null;
}
export interface PriceChangeResult {
  sku: string; outcome: string; old_price: number | null; new_price: number; message: string;
  audit_id: number; is_mock: boolean;
}

export interface Me {
  username: string; role: "viewer" | "operator" | "admin"; permissions: string[]; mfa_verified: boolean;
}

/** Fired on any 401 so the app can return to the login screen. */
export const UNAUTHORIZED_EVENT = "fba:unauthorized";

export class ApiError extends Error {
  constructor(public status: number, public body: unknown, message: string) { super(message); }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api${path}`, {
    ...init,
    credentials: "same-origin", // send the HttpOnly session cookie; JS never sees the token
    // X-FBA-Request is the CSRF header the backend requires on every state-changing request.
    headers: { "Content-Type": "application/json", "X-FBA-Request": "1", ...(init?.headers ?? {}) },
  });
  const body = await res.json().catch(() => null);
  if (res.status === 401 && path !== "/auth/login") window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
  if (!res.ok) {
    const detail = body?.detail ?? body?.error_message ?? res.statusText;
    throw new ApiError(res.status, body, typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return body as T;
}

export const api = {
  me: () => request<Me>("/auth/me"),
  login: (username: string, password: string) =>
    request<Me>("/auth/login", { method: "POST", body: JSON.stringify({ username, password }) }),
  logout: () => request<{ ok: boolean }>("/auth/logout", { method: "POST" }),
  status: () => request<Status>("/status"),
  overview: () => request<Overview>("/overview"),
  products: () => request<ProductGroup[]>("/products"),
  orders: (limit = 100) => request<Order[]>(`/orders?limit=${limit}`),
  inventory: () => request<InventoryRow[]>("/inventory"),
  pricing: () => request<PricingRow[]>("/pricing"),
  ppc: (days = 30) => request<Ppc>(`/ppc?days=${days}`),
  accountHealth: () => request<AccountHealth>("/account-health"),
  alerts: () => request<Alert[]>("/alerts"),
  ackAlert: (id: number) => request<Alert>(`/alerts/${id}/acknowledge`, { method: "POST" }),
  jobs: () => request<Job[]>("/jobs"),
  runs: () => request<JobRun[]>("/jobs/runs?limit=50"),
  runJob: (name: string) => request<JobRun>(`/jobs/${name}/run`, { method: "POST" }),
  audit: () => request<AuditEntry[]>("/audit?limit=100"),
  changePrice: (sku: string, new_price: number, reason: string, dry_run: boolean) =>
    request<PriceChangeResult>(`/pricing/${encodeURIComponent(sku)}/price-change`, {
      method: "POST", body: JSON.stringify({ new_price, reason, dry_run }),
    }),
};
