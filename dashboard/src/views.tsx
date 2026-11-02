import { useMemo, useState } from "react";
import {
  api, ApiError, type PricingRow, type PriceChangeResult, type Status, type DataFreshness, type InventoryRow,
  type PriceOperation,
} from "./api";
import {
  Badge, DailyRevenueChart, Kpi, Loadable, money, num, pct, useApi, when, FreshnessBadge,
} from "./components";

// --- Overview -----------------------------------------------------------------------------

export function OverviewView() {
  const ov = useApi(api.overview);
  const health = useApi(api.accountHealth);
  return (
    <Loadable state={ov}>{(o) => {
      const inv = o.inventory_status;
      const needAction = (inv.out_of_stock ?? 0) + (inv.critical ?? 0) + (inv.low ?? 0);
      return (
        <>
          <div className="grid kpis">
            <Kpi label="Revenue · 30 days" value={money(o.sales_30d.revenue, 0)}
                 sub={`${num(o.sales_30d.orders)} orders · ${num(o.sales_30d.units)} units`} />
            <Kpi label="Ad spend · 30 days" value={money(o.ppc_30d.spend, 0)}
                 sub={`ACoS ${pct(o.ppc_30d.acos)} · TACoS ${pct(o.tacos_30d)}`} />
            <Kpi label="Account health"
                 value={o.account_health ? <Badge status={o.account_health.status} /> : "–"}
                 sub={o.account_health ? `Rating ${o.account_health.rating}` : "No snapshot yet"} />
            <Kpi label="SKUs needing stock" value={needAction}
                 sub={`${inv.out_of_stock ?? 0} out of stock · ${inv.critical ?? 0} critical · ${inv.low ?? 0} low`} />
            <Kpi label="Active alerts" value={o.alerts.active}
                 sub={`${o.alerts.active_by_severity.critical ?? 0} critical · ${o.alerts.active_by_severity.warning ?? 0} warning · ${o.alerts.unacknowledged} unacknowledged`} />
            <Kpi label="Failed or suspect jobs · 24h" value={o.failed_jobs_24h}
                 sub={`${o.active_skus} active SKUs`} />
          </div>
          <div className="grid two">
            <div className="card"><DailyRevenueChart data={o.daily_sales} /></div>
            <div className="card">
              <h2>Account health metrics</h2>
              <Loadable state={health}>{(h) => h.latest ? (
                <table><tbody>
                  <tr><td>Account Health Rating</td><td className="num">{h.latest.account_health_rating}</td></tr>
                  <tr><td>Order defect rate (target &lt; 1%)</td><td className="num">{pct(h.latest.order_defect_rate * 100, 2)}</td></tr>
                  <tr><td>Negative feedback rate</td><td className="num">{pct(h.latest.negative_feedback_rate * 100, 2)}</td></tr>
                  <tr><td>A-to-z claim rate</td><td className="num">{pct(h.latest.a_to_z_claim_rate * 100, 2)}</td></tr>
                  <tr><td>Chargeback rate</td><td className="num">{pct(h.latest.chargeback_rate * 100, 2)}</td></tr>
                  <tr><td>Policy violations</td><td className="num">{h.latest.policy_violations}</td></tr>
                  <tr><td>IP complaints</td><td className="num">{h.latest.ip_complaints}</td></tr>
                  <tr><td>Suppressed listings</td><td className="num">{h.latest.listing_suppressions}</td></tr>
                  <tr><td className="muted small" colSpan={2}>Captured {when(h.latest.captured_at)}</td></tr>
                </tbody></table>
              ) : <div className="empty">No account health snapshot yet.</div>}</Loadable>
            </div>
          </div>
        </>
      );
    }}</Loadable>
  );
}

// --- Products -----------------------------------------------------------------------------

export function ProductsView() {
  const st = useApi(api.products);
  return (
    <div className="card">
      <h2>Listings &amp; size variations</h2>
      <Loadable state={st}>{(groups) => groups.length === 0
        ? <div className="empty">No listings yet. Run the <code>sync_catalog</code> job on the Automation tab.</div> : (
        <div className="table-wrap"><table>
          <thead><tr><th>SKU</th><th>Title</th><th>Size</th><th>ASIN</th><th>Status</th>
            <th className="num">Issues</th><th className="num">Price</th><th className="num">Floor / ceiling</th></tr></thead>
          <tbody>{groups.flatMap((g) => [
            g.parent && (
              <tr key={g.parent.sku} className="parent">
                <td><code>{g.parent.sku}</code></td><td colSpan={7}>{g.parent.title}
                  <span className="muted small"> · parent, varies by Size · {g.children.length} variations</span></td>
              </tr>),
            ...g.children.map((c) => (
              <tr key={c.sku} className={g.parent ? "child" : ""}>
                <td><code>{c.sku}</code></td><td>{g.parent ? <span className="muted">↳ variation</span> : c.title}</td>
                <td>{c.size ?? "–"}</td><td><code>{c.asin}</code></td><td><Badge status={c.status} /></td>
                <td className="num">{c.listing_issues}</td><td className="num">{money(c.current_price)}</td>
                <td className="num">{money(c.min_price)} / {money(c.max_price)}</td>
              </tr>)),
          ])}</tbody>
        </table></div>
      )}</Loadable>
    </div>
  );
}

// --- Orders -------------------------------------------------------------------------------

export function OrdersView() {
  const st = useApi(() => api.orders(200));
  const [status, setStatus] = useState("all");
  return (
    <div className="card">
      <div className="card-head">
        <h2>Recent orders</h2><span className="spacer" />
        <div className="filters">
          <label className="small muted" htmlFor="ostatus">Status</label>
          <select id="ostatus" value={status} onChange={(e) => setStatus(e.target.value)}>
            {["all", "Pending", "Unshipped", "Shipped", "Canceled"].map((s) => <option key={s}>{s}</option>)}
          </select>
        </div>
      </div>
      <Loadable state={st}>{(orders) => {
        const rows = orders.filter((o) => status === "all" || o.status === status);
        return rows.length === 0 ? <div className="empty">No orders.</div> : (
          <div className="table-wrap"><table>
            <thead><tr><th>Order ID</th><th>Purchased</th><th>Status</th><th>Items</th><th>Ship to</th><th className="num">Total</th></tr></thead>
            <tbody>{rows.map((o) => (
              <tr key={o.amazon_order_id}>
                <td><code>{o.amazon_order_id}</code></td><td>{when(o.purchase_date)}</td>
                <td><Badge status={o.status} /></td>
                <td>{o.items.map((i) => `${i.quantity}× ${i.sku}`).join(", ")}</td>
                <td>{o.ship_state ?? "–"}</td><td className="num">{money(o.order_total)}</td>
              </tr>))}</tbody>
          </table></div>
        );
      }}</Loadable>
    </div>
  );
}

// --- Inventory ----------------------------------------------------------------------------

const INV_ORDER = ["out_of_stock", "critical", "low", "healthy", "overstock", "no_sales"];

/** Order quantity only when the reorder point is reached; otherwise say why there is none. */
function recommendCell(r: InventoryRow) {
  if (r.reorder_triggered == null) return <span className="muted">n/a</span>;
  if (!r.reorder_triggered) return <span className="muted">not needed</span>;
  if (!r.recommended_order_qty) return <span className="muted">covered by inbound</span>;
  return <strong>{num(r.recommended_order_qty)}</strong>;
}

export function InventoryView() {
  const st = useApi(api.inventory);
  return (
    <div className="card">
      <div className="card-head">
        <h2>FBA inventory &amp; replenishment</h2><span className="spacer" />
        <span className="muted small">Recommendations only - nothing is ordered or shipped automatically.</span>
      </div>
      <Loadable state={st}>{(rows) => rows.length === 0 ? <div className="empty">No inventory snapshot yet.</div> : (
        <div className="table-wrap"><table>
          <thead><tr><th>SKU</th><th>Size</th><th>Status</th><th className="num">Fulfillable</th>
            <th className="num">Inbound</th><th className="num">Reserved</th><th className="num">Sold 30d</th>
            <th className="num">Units/day</th><th className="num">Days of cover</th>
            <th className="num">Reorder point</th>
            <th className="num" title="Order quantity, only when sellable stock is at or below the reorder point">Recommend</th>
            <th className="num" title="Target stock level used to size an order - not an order quantity">Order-up-to</th></tr></thead>
          <tbody>{[...rows].sort((a, b) => INV_ORDER.indexOf(a.status) - INV_ORDER.indexOf(b.status))
            .map((r) => (
              <tr key={r.sku}>
                <td><code>{r.sku}</code></td><td>{r.size ?? "–"}</td><td><Badge status={r.status} /></td>
                <td className="num">{num(r.fulfillable)}</td>
                <td className="num" title={r.inbound_basis === "reported" ? undefined
                  : "Estimated inbound: shipped + receiving (excludes working shipments). Not sellable stock."}>
                  {num(r.inbound)}{r.inbound_basis !== "reported" && r.inbound != null ? " (est.)" : ""}</td>
                <td className="num">{num(r.reserved)}</td><td className="num">{num(r.units_sold_30d)}</td>
                <td className="num">{r.daily_velocity.toFixed(1)}</td>
                <td className="num">{r.days_of_cover == null ? "–" : r.days_of_cover.toFixed(0)}</td>
                <td className="num">{num(r.reorder_point)}</td>
                <td className="num" title={r.recommendation_note}>{recommendCell(r)}</td>
                <td className="num muted" title="Target stock level, not an order quantity">{num(r.order_up_to_qty)}</td>
              </tr>))}</tbody>
        </table></div>
      )}</Loadable>
    </div>
  );
}

// --- Pricing ------------------------------------------------------------------------------

/** Backend-granted permission check; the server enforces the same rules regardless. */
export type Can = (permission: string) => boolean;

export function PricingView({ status, can }: { status: Status | null; can: Can }) {
  const st = useApi(api.pricing);
  const [editing, setEditing] = useState<string | null>(null);
  return (
    <div className="card">
      <div className="card-head">
        <h2>Pricing &amp; Buy Box</h2><span className="spacer" />
        <span className="muted small">
          Max change per request: {status?.config.price_max_change_pct ?? "–"}% · guarded by floor/ceiling and margin checks
        </span>
      </div>
      <Loadable state={st}>{(rows) => rows.length === 0
        ? <div className="empty">No sellable SKUs yet. Run <code>sync_catalog</code> and <code>sync_pricing</code>.</div> : (
        <div className="table-wrap"><table>
          <thead><tr><th>SKU</th><th>Size</th><th className="num">Our price</th><th className="num">Buy Box</th>
            <th className="num">Lowest comp.</th><th>Buy Box</th><th className="num">Offers</th>
            <th className="num">Unit margin</th><th className="num">Margin</th><th></th></tr></thead>
          <tbody>{rows.flatMap((r) => [
            <tr key={r.sku}>
              <td><code>{r.sku}</code></td><td>{r.size ?? "–"}</td>
              <td className="num">{money(r.current_price)}</td><td className="num">{money(r.buy_box_price)}</td>
              <td className="num">{money(r.lowest_competitor_price)}</td>
              <td>{r.has_buy_box == null ? "–" : <Badge status={r.has_buy_box ? "healthy" : "warning"}
                    label={r.has_buy_box ? "Held" : "Lost"} />}</td>
              <td className="num">{r.offer_count ?? "–"}</td><td className="num">{money(r.unit_margin)}</td>
              <td className="num">{pct(r.margin_pct)}</td>
              <td>{can("pricing:propose") && (
                <button className="btn sm" onClick={() => setEditing(editing === r.sku ? null : r.sku)}>
                  {editing === r.sku ? "Close" : "Change…"}</button>)}</td>
            </tr>,
            editing === r.sku && (
              <tr key={`${r.sku}-edit`}><td colSpan={10}>
                <PriceChangeForm row={r} isMock={status?.mode !== "live"} canApply={can("pricing:apply")}
                                 onApplied={st.reload} />
              </td></tr>),
          ])}</tbody>
        </table></div>
      )}</Loadable>
    </div>
  );
}

function PriceChangeForm({ row, isMock, canApply, onApplied }: {
  row: PricingRow; isMock: boolean; canApply: boolean; onApplied: () => void;
}) {
  const [price, setPrice] = useState(String(row.current_price ?? ""));
  const [reason, setReason] = useState("");
  const [dryRun, setDryRun] = useState(true);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<PriceChangeResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  const submit = async () => {
    setBusy(true); setError(null); setResult(null);
    try {
      const r = await api.changePrice(row.sku, Number(price), reason, dryRun);
      setResult(r);
      if (r.outcome === "applied") onApplied();
    } catch (e) {
      setError(e instanceof ApiError ? `${e.status}: ${e.message}` : String(e));
    } finally { setBusy(false); }
  };

  return (
    <div>
      <div className="price-form">
        <div className="field"><label htmlFor={`p-${row.sku}`}>New price (USD)</label>
          <input id={`p-${row.sku}`} type="number" step="0.01" value={price} onChange={(e) => setPrice(e.target.value)} /></div>
        <div className="field"><label htmlFor={`r-${row.sku}`}>Reason (audited)</label>
          <input id={`r-${row.sku}`} type="text" value={reason} placeholder="e.g. match Buy Box"
                 onChange={(e) => setReason(e.target.value)} /></div>
        <label className="check" title={canApply ? undefined : "Only admins can apply price changes"}>
          <input type="checkbox" checked={dryRun || !canApply} disabled={!canApply}
                 onChange={(e) => setDryRun(e.target.checked)} />
          Dry run (propose only)</label>
        <button className="btn primary" disabled={busy || reason.trim().length < 3 || !price} onClick={submit}>
          {dryRun ? "Propose" : isMock ? "Apply to mock marketplace" : "Submit to Amazon"}</button>
      </div>
      <div className="muted small" style={{ marginTop: 6 }}>
        Allowed range {money(row.min_price)} – {money(row.max_price)}.{" "}
        {isMock ? "Mock mode: changes affect the local mock marketplace only."
                : "Live mode: blocked unless live mutations are explicitly armed for the pricing scope."}
      </div>
      {error && <div className="error-box" style={{ marginTop: 10 }}><strong>Not applied.</strong> {error}</div>}
      {result && <div className="ok-box"><Badge status={result.outcome} /> {result.message}
        <span className="muted small"> · audit #{result.audit_id}</span></div>}
    </div>
  );
}

// --- PPC ----------------------------------------------------------------------------------

export function PpcView() {
  const [days, setDays] = useState(30);
  const st = useApi(() => api.ppc(days), [days]);
  return (
    <Loadable state={st}>{(p) => (
      <>
        <div className="filters" style={{ marginBottom: 12 }}>
          <span className="small muted">Range</span>
          {[7, 14, 30].map((d) => (
            <button key={d} className={`btn sm${d === days ? " primary" : ""}`} onClick={() => setDays(d)}>{d} days</button>))}
        </div>
        <div className="grid kpis">
          <Kpi label="Spend" value={money(p.totals.spend, 0)} sub={`${num(p.totals.clicks)} clicks · CPC ${money(p.totals.cpc)}`} />
          <Kpi label="Ad sales" value={money(p.totals.sales, 0)} sub={`${num(p.totals.orders)} orders`} />
          <Kpi label="ACoS" value={pct(p.totals.acos)} sub={`ROAS ${p.totals.roas ?? "–"}`} />
          <Kpi label="CTR" value={pct(p.totals.ctr, 2)} sub={`${num(p.totals.impressions)} impressions`} />
        </div>
        <div className="card">
          <div className="card-head"><h2>Campaigns · last {p.days} days</h2><span className="spacer" />
            <span className="muted small">Analytics only - campaign changes come in a later phase.</span></div>
          {p.campaigns.length === 0 ? <div className="empty">No campaigns yet. Run <code>sync_ppc</code>.</div> : (
          <div className="table-wrap"><table>
            <thead><tr><th>Campaign</th><th>Type</th><th>State</th><th className="num">Budget/day</th>
              <th className="num">Impr.</th><th className="num">Clicks</th><th className="num">CTR</th>
              <th className="num">CPC</th><th className="num">Spend</th><th className="num">Sales</th>
              <th className="num">ACoS</th><th className="num">ROAS</th></tr></thead>
            <tbody>{p.campaigns.map((c) => (
              <tr key={c.campaign_id}>
                <td>{c.name}<div className="muted small mono">{c.campaign_id}</div></td>
                <td>{c.campaign_type} · {c.targeting_type}</td><td><Badge status={c.state} /></td>
                <td className="num">{money(c.daily_budget, 0)}</td><td className="num">{num(c.impressions)}</td>
                <td className="num">{num(c.clicks)}</td><td className="num">{pct(c.ctr, 2)}</td>
                <td className="num">{money(c.cpc)}</td><td className="num">{money(c.spend)}</td>
                <td className="num">{money(c.sales)}</td>
                <td className="num">{c.acos != null && c.acos > 40 ? <Badge status="warning" label={pct(c.acos)} /> : pct(c.acos)}</td>
                <td className="num">{c.roas ?? "–"}</td>
              </tr>))}</tbody>
          </table></div>)}
        </div>
      </>
    )}</Loadable>
  );
}

// --- Alerts -------------------------------------------------------------------------------

export function AlertsView({ onChange, can }: { onChange: () => void; can: Can }) {
  const st = useApi(api.alerts);
  const [cat, setCat] = useState("all");
  const cats = useMemo(() => ["all", ...new Set((st.data ?? []).map((a) => a.category))], [st.data]);
  const ack = async (id: number) => { await api.ackAlert(id); st.reload(); onChange(); };
  const rank = { critical: 0, warning: 1, info: 2 } as const;
  return (
    <div className="card">
      <div className="card-head"><h2>Active alerts</h2><span className="spacer" />
        <div className="filters">
          <label className="small muted" htmlFor="acat">Category</label>
          <select id="acat" value={cat} onChange={(e) => setCat(e.target.value)}>
            {cats.map((c) => <option key={c}>{c}</option>)}</select>
        </div></div>
      <Loadable state={st}>{(alerts) => {
        const rows = alerts.filter((a) => cat === "all" || a.category === cat)
          .sort((a, b) => rank[a.severity] - rank[b.severity]);
        return rows.length === 0 ? <div className="empty">No active alerts.</div> : (
          <div>{rows.map((a) => (
            <div key={a.id} className="alert-row">
              <Badge status={a.severity} />
              <div className="body">
                <div className="title">{a.title}</div>
                <div className="muted">{a.message}</div>
                <div className="small muted">{a.category} · last seen {when(a.last_seen_at)} · {a.status}</div>
              </div>
              {a.status === "open" && can("alerts:acknowledge") &&
                <button className="btn sm" onClick={() => ack(a.id)}>Acknowledge</button>}
            </div>))}</div>
        );
      }}</Loadable>
    </div>
  );
}

// --- Operations (read-only view of real price changes) -----------------------------------

/** Unresolved (uncertain / mismatched) operations first and highlighted. The only action is the
 * admin-only resolution form: it RECORDS what Seller Central shows - nothing is sent. */
export function OperationsView({ onChange, can }: { onChange: () => void; can: Can }) {
  const ops = useApi(api.priceOperations);
  const alerts = useApi(api.alerts);
  const [onlyOpen, setOnlyOpen] = useState(false);
  const reload = () => { ops.reload(); alerts.reload(); onChange(); };
  const keyAlerts = (alerts.data ?? []).filter((a) =>
    a.category === "safety" || /^pricing:(uncertain|mismatch|verification_unavailable)/.test(a.dedupe_key ?? ""));
  return (
    <>
      {keyAlerts.length > 0 && (
        <div className="card">
          <div className="card-head"><h2>Unresolved alerts</h2></div>
          {keyAlerts.map((a) => (
            <div key={a.id} className="alert-row">
              <Badge status={a.severity} />
              <div className="body"><div className="title">{a.title}</div>
                <div className="muted">{a.message}</div></div>
            </div>))}
        </div>
      )}
      <div className="card">
        <div className="card-head"><h2>Price operations</h2><span className="spacer" />
          <label className="small muted"><input type="checkbox" checked={onlyOpen}
            onChange={(e) => setOnlyOpen(e.target.checked)} /> unresolved only</label></div>
        <Loadable state={ops}>{(rows) => {
          const shown = rows.filter((o) => !onlyOpen || o.unresolved);
          return shown.length === 0 ? <div className="empty">No price operations.</div> : (
            <div className="table-wrap"><table>
              <thead><tr><th>Operation · SKU</th><th>State</th><th className="num">Previous</th>
                <th className="num">Requested</th><th className="num">Read back</th><th>Times (UTC)</th>
                <th>Next step</th></tr></thead>
              <tbody>{shown.map((o) => (
                <tr key={o.operation_id} className={o.unresolved ? "op-unresolved" : undefined}>
                  <td><strong>{o.sku}</strong><div className="muted small mono">{o.operation_id}</div></td>
                  <td><Badge status={o.state} />{o.category && <div className="small muted">{o.category.replace(/_/g, " ")}</div>}</td>
                  <td className="num">{money(o.previous_price)}</td>
                  <td className="num">{money(o.requested_price)}</td>
                  <td className="num">{o.observed_price == null ? "–" : money(o.observed_price)}</td>
                  <td className="small">
                    <div>created {when(o.created_at)}</div>
                    {o.submit_started_at && <div>submitted {when(o.submit_started_at)}</div>}
                    {o.verified_at && <div>verified {when(o.verified_at)}</div>}
                  </td>
                  <td className="small">{o.next_step}
                    {o.unresolved && can("pricing:resolve") && <ResolveForm op={o} onDone={reload} />}</td>
                </tr>))}</tbody>
            </table></div>
          );
        }}</Loadable>
      </div>
    </>
  );
}

function ResolveForm({ op, onDone }: { op: PriceOperation; onDone: () => void }) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const record = async (applied: boolean) => {
    const what = applied ? `the requested price ${money(op.requested_price)} IS live`
      : `the requested price is NOT live`;
    if (!window.confirm(`Record for ${op.sku} that ${what} in Seller Central? Nothing is sent.`)) return;
    setBusy(true); setError(null);
    try { await api.resolveOperation(op.sku, applied, reason); onDone(); }
    catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  };
  const ok = reason.trim().length >= 3 && !busy;
  return (
    <div className="resolve-form">
      <input type="text" placeholder="What Seller Central shows (required)" value={reason}
        maxLength={500} aria-label={`Resolution reason for ${op.sku}`}
        onChange={(e) => setReason(e.target.value)} />
      <button className="btn sm" disabled={!ok} onClick={() => record(true)}>Record: applied</button>
      <button className="btn sm" disabled={!ok} onClick={() => record(false)}>Record: not applied</button>
      {error && <div className="small error-text">{error}</div>}
    </div>
  );
}

// --- Automation ---------------------------------------------------------------------------

export function AutomationView({ onChange, can, freshness }: {
  onChange: () => void; can: Can; freshness: DataFreshness[];
}) {
  const jobs = useApi(api.jobs);
  const runs = useApi(api.runs);
  const [busy, setBusy] = useState<string | null>(null);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const run = async (name: string) => {
    setBusy(name); setMsg(null);
    try {
      const r = await api.runJob(name);
      setMsg({ ok: true, text: `${name}: ${r.status} after ${r.attempts} attempt(s)` });
    } catch (e) {
      const body = e instanceof ApiError ? (e.body as { status?: string; error_message?: string }) : null;
      setMsg({ ok: false, text: `${name}: ${body?.status ?? "error"} - ${body?.error_message ?? String(e)}` });
    } finally {
      setBusy(null); jobs.reload(); runs.reload(); onChange();
    }
  };

  return (
    <div className="grid">
      {msg && <div className={msg.ok ? "ok-box" : "error-box"}>{msg.text}</div>}
      <div className="card">
        <h2>Scheduled jobs</h2>
        <Loadable state={jobs}>{(js) => js.length === 0 ? <div className="empty">No jobs registered.</div> : (
          <div className="table-wrap"><table>
            <thead><tr><th>Job</th><th>Every</th><th>Last attempt</th><th>Result</th>
              <th>Last success</th><th>Data freshness</th><th></th></tr></thead>
            <tbody>{js.map((j) => (
              <tr key={j.name}>
                <td><code>{j.name}</code><div className="muted small">{j.description}</div></td>
                <td>{j.interval_minutes ? `${j.interval_minutes} min` : "manual"}</td>
                <td>{when(j.last_run?.started_at)}</td>
                <td>{j.last_run ? <Badge status={j.last_run.status} /> : "never"}</td>
                {(() => {
                  const f = freshness.find((x) => x.job_name === j.name);
                  return (<>
                    <td>{f?.last_success_at ? when(f.last_success_at) : "none"}</td>
                    <td title={f?.message}>{f ? <FreshnessBadge f={f} /> : <span className="muted">–</span>}</td>
                  </>);
                })()}
                <td>{can("jobs:run") && <button className="btn sm" disabled={busy !== null} onClick={() => run(j.name)}>
                  {busy === j.name ? "Running…" : "Run now"}</button>}</td>
              </tr>))}</tbody>
          </table></div>
        )}</Loadable>
      </div>
      <div className="card">
        <h2>Run history</h2>
        <Loadable state={runs}>{(rs) => rs.length === 0 ? <div className="empty">No job runs recorded yet.</div> : (
          <div className="table-wrap"><table>
            <thead><tr><th>#</th><th>Job</th><th>Trigger</th><th>Started</th><th>Status</th>
              <th className="num">Attempts</th><th className="num">Duration</th><th>Detail</th></tr></thead>
            <tbody>{rs.map((r) => (
              <tr key={r.id}>
                <td className="num">{r.id}</td><td><code>{r.job_name}</code></td><td>{r.trigger}</td>
                <td>{when(r.started_at)}</td><td><Badge status={r.status} /></td>
                <td className="num">{r.attempts}</td>
                <td className="num">{r.duration_ms != null ? `${(r.duration_ms / 1000).toFixed(1)}s` : "–"}</td>
                <td className="small">{r.error_message
                  ? <span><strong>{r.error_type ?? ""}</strong> {r.error_message}</span>
                  : <span className="muted mono">{r.result ? JSON.stringify(r.result) : ""}</span>}</td>
              </tr>))}</tbody>
          </table></div>
        )}</Loadable>
      </div>
      {can("audit:read") && <AuditLogCard />}
    </div>
  );
}

function AuditLogCard() {
  const audit = useApi(api.audit);
  return (
      <div className="card">
        <h2>Audit log</h2>
        <Loadable state={audit}>{(rows) => rows.length === 0
          ? <div className="empty">No account-affecting actions recorded yet.</div> : (
          <div className="table-wrap"><table>
            <thead><tr><th>When</th><th>Actor</th><th>Action</th><th>Entity</th><th>Outcome</th><th>Change</th><th>Detail</th></tr></thead>
            <tbody>{rows.map((a) => (
              <tr key={a.id}>
                <td>{when(a.ts)}</td><td>{a.actor}</td><td>{a.action}</td><td><code>{a.entity_id}</code></td>
                <td><Badge status={a.outcome} /></td>
                <td className="mono">{a.before || a.after
                  ? `${JSON.stringify(a.before ?? "")} → ${JSON.stringify(a.after ?? "")}` : "–"}</td>
                <td className="small muted">{[a.details?.reason, a.details?.error, a.details?.ip]
                  .filter(Boolean).map(String).join(" · ")}</td>
              </tr>))}</tbody>
          </table></div>
        )}</Loadable>
      </div>
  );
}
