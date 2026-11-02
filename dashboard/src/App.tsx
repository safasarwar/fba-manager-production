import { useCallback, useEffect, useState } from "react";
import { api, UNAUTHORIZED_EVENT, type EmergencyStop, type Me, type ProviderStatus } from "./api";
import { Badge, FreshnessPanel, FreshnessStrip, useApi, when } from "./components";
import { Login } from "./Login";
import {
  AlertsView, AutomationView, InventoryView, OperationsView, OrdersView, OverviewView, PpcView, PricingView,
  ProductsView,
  type Can,
} from "./views";

const TABS = ["Overview", "Products", "Orders", "Inventory", "Pricing", "Operations", "PPC", "Alerts", "Automation"] as const;
type Tab = (typeof TABS)[number];

/** Data categories each tab depends on (see backend services/freshness.py). */
const TAB_DATA: Record<Tab, string[]> = {
  Overview: ["orders", "ppc", "inventory", "account_health"], Products: ["listings"],
  Orders: ["orders"], Inventory: ["inventory", "orders"], Pricing: ["pricing", "listings"], Operations: [],
  PPC: ["ppc"], Alerts: [], Automation: [],
};

export default function App() {
  // undefined = still checking the session cookie, null = signed out
  const [me, setMe] = useState<Me | null | undefined>(undefined);

  useEffect(() => {
    api.me().then(setMe).catch(() => setMe(null));
    const onUnauthorized = () => setMe(null);
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
  }, []);

  if (me === undefined) return <div className="empty">Checking session…</div>;
  if (me === null) return <Login onLogin={setMe} />;
  return <Dashboard me={me} onSignedOut={() => setMe(null)} />;
}

const CATEGORY_LABELS: Record<string, string> = {
  listings: "Listings", orders: "Orders", inventory: "FBA inventory", pricing: "Pricing",
  account_health: "Account health", ppc: "PPC",
};

/** Result of the Agent Central key check (re-run at the start of every sync job). */
function KeyCheckLine({ check }: { check: NonNullable<ProviderStatus["key_check"]> }) {
  const sm = check.summary;
  const badge = check.status === "passed" ? <Badge status="succeeded" label="passed" />
    : check.status === "refused" ? <Badge status="blocked" label="refused" />
    : <Badge status="never_run" label="not checked yet" />;
  return (
    <li><span className="fw-label">Key check</span> {badge}{" "}
      <span className="muted">
        {check.message}
        {check.status === "passed" && sm && (
          ` Amazon writes enabled: ${sm.amazon_writes_enabled ? "yes" : "no"}; write tools: ${sm.write_tools ?? "?"}; ` +
          `side-effect tools: ${sm.state_side_effect_tools ?? "?"}; scope: ${sm.key_scope ?? "?"}.`)}
        {check.checked_at && ` Checked ${when(check.checked_at)}.`}
      </span></li>
  );
}

/** For a read-only provider: says so, shows whether its start-up key check let any sync run, and
 * lists the data it does not offer (shown as "not available", never as mock or estimated data). */
function ProviderNotice({ provider }: { provider: ProviderStatus }) {
  if (!provider.read_only) return null;
  const missing = Object.entries(provider.unsupported);
  return (
    <div className="freshness-warn" role="status">
      <strong>Data source: {provider.label}.</strong> Read-only: no price, advertising or listing
      change can be made through it.
      <ul>
        {provider.key_check && <KeyCheckLine check={provider.key_check} />}
        {missing.map(([cat, why]) => (
          <li key={cat}><span className="fw-label">{CATEGORY_LABELS[cat] ?? cat}</span>{" "}
            <Badge status="unsupported" label="not available" />{" "}
            <span className="muted">{why}</span></li>
        ))}
      </ul>
    </div>
  );
}

/** Red banner while the emergency stop is active (or its state is unknown); the switch itself
 * for users allowed to use it. The backend enforces the permissions and records every change. */
function EmergencyStopBar({ stop, can, onChange }: { stop?: EmergencyStop; can: Can; onChange: () => void }) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!stop) return null;
  const turnOn = !stop.active;
  const allowed = can(turnOn ? "emergency_stop:activate" : "emergency_stop:deactivate");
  const submit = async () => {
    setBusy(true); setError(null);
    try {
      await api.setEmergencyStop(turnOn, reason);
      setOpen(false); setReason(""); onChange();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally { setBusy(false); }
  };
  const form = allowed && (open ? (
    <span className="stop-form">
      <input type="text" placeholder="Reason (required)" value={reason} maxLength={500}
        onChange={(e) => setReason(e.target.value)} aria-label="Reason" />
      <button className={`btn sm${turnOn ? " danger" : ""}`} disabled={busy || reason.trim().length < 3}
        onClick={submit}>{turnOn ? "Confirm emergency stop" : "Confirm: lift the stop"}</button>
      <button className="btn sm" disabled={busy} onClick={() => { setOpen(false); setError(null); }}>Cancel</button>
      {error && <span className="small">{error}</span>}
    </span>
  ) : (
    <button className={`btn sm${turnOn ? " danger" : ""}`} onClick={() => setOpen(true)}>
      {turnOn ? "Emergency stop" : stop.readable ? "Lift the stop" : "Reset the stop state"}
    </button>
  ));
  if (!stop.active) return form ? <div className="stop-form" style={{ marginBottom: 14 }}>{form}</div> : null;
  return (
    <div className="banner stop" role="alert">
      <strong>{stop.readable ? "EMERGENCY STOP ACTIVE" : "EMERGENCY STOP STATE UNKNOWN"}</strong>
      <span className="grow">
        {stop.readable
          ? <>All marketplace changes are refused. Set by {stop.changed_by} {when(stop.changed_at)}: {stop.reason}</>
          : <>The stop state could not be read ({stop.error}), so every marketplace change is refused.</>}
        {" "}Requests sent before it was switched on are not recalled: check the price-change alerts.
      </span>
      {form}
    </div>
  );
}

function Dashboard({ me, onSignedOut }: { me: Me; onSignedOut: () => void }) {
  const [tab, setTab] = useState<Tab>("Overview");
  const [refreshKey, setRefreshKey] = useState(0);
  const status = useApi(api.status, [refreshKey]);
  const s = status.data;
  const live = s?.mode === "live";
  const provider = s?.provider;
  const pill = !s ? "" : !live ? "MOCK DATA"
    : provider?.name === "agent_central" ? "LIVE · AGENT CENTRAL (READ-ONLY)" : "LIVE ACCOUNT";
  const refresh = () => setRefreshKey((k) => k + 1);
  const can: Can = useCallback((p) => me.permissions.includes(p), [me]);
  const logout = async () => {
    try { await api.logout(); } finally { onSignedOut(); }
  };

  return (
    <div className="app">
      <header className="topbar">
        <h1>FBA Manager</h1>
        {s && <span className={`mode-pill${live ? " live" : ""}`}>{pill}</span>}
        <span className="spacer" />
        {s && <span className="muted small">Updated {when(s.server_time)} · v{s.version}</span>}
        <button className="btn sm" onClick={refresh}>Refresh</button>
        <span className="user-chip" title={`Permissions: ${me.permissions.join(", ")}`}>
          {me.username} · <strong>{me.role}</strong>
        </span>
        <button className="btn sm" onClick={logout}>Log out</button>
      </header>

      {status.error && (
        <div className="error-box">
          <strong>Backend status unavailable - data mode unknown.</strong> {status.error}. Do not treat
          any figures on this page as verified. Start the backend with{" "}
          <code>uvicorn app.main:app</code> in <code>backend/</code>.
        </div>
      )}
      {s && (
        <div className={`banner${live ? " live" : ""}`} role="status">
          <strong>{live ? "Live mode" : "Demo"}</strong>
          <span>
            {s.notice}
            {live && ` Live mutations are ${s.config.live_mutations_armed ? "ARMED" : "disabled"}.`}
          </span>
        </div>
      )}
      {s && provider && <ProviderNotice provider={provider} />}

      {s && <EmergencyStopBar stop={s.emergency_stop} can={can} onChange={status.reload} />}

      {s && <FreshnessPanel items={s.freshness ?? []} />}

      <nav className="tabs" role="tablist">
        {TABS.map((t) => (
          <button key={t} role="tab" aria-selected={tab === t} onClick={() => setTab(t)}>
            {t}
            {t === "Operations" && s && s.operations?.unresolved > 0 && (
              <span className="count critical" title={`${s.operations.unresolved} price change(s) with an unresolved outcome`}>
                {s.operations.unresolved}
              </span>
            )}
            {t === "Alerts" && s && s.alerts.unacknowledged > 0 && (
              <span className="count" title={`${s.alerts.unacknowledged} unacknowledged of ${s.alerts.active} active`}>
                {s.alerts.unacknowledged}
              </span>
            )}
          </button>
        ))}
      </nav>

      {s && <FreshnessStrip items={s.freshness ?? []} categories={TAB_DATA[tab]} />}

      <main key={`${tab}-${refreshKey}`}>
        {tab === "Overview" && <OverviewView />}
        {tab === "Products" && <ProductsView />}
        {tab === "Orders" && <OrdersView />}
        {tab === "Inventory" && <InventoryView />}
        {tab === "Pricing" && <PricingView status={s} can={can} />}
        {tab === "Operations" && <OperationsView onChange={status.reload} can={can} />}
        {tab === "PPC" && <PpcView />}
        {tab === "Alerts" && <AlertsView onChange={status.reload} can={can} />}
        {tab === "Automation" && <AutomationView onChange={status.reload} can={can} freshness={s?.freshness ?? []} />}
      </main>
    </div>
  );
}
