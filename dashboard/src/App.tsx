import { useCallback, useEffect, useState } from "react";
import { api, UNAUTHORIZED_EVENT, type Me } from "./api";
import { FreshnessPanel, FreshnessStrip, useApi, when } from "./components";
import { Login } from "./Login";
import {
  AlertsView, AutomationView, InventoryView, OrdersView, OverviewView, PpcView, PricingView, ProductsView,
  type Can,
} from "./views";

const TABS = ["Overview", "Products", "Orders", "Inventory", "Pricing", "PPC", "Alerts", "Automation"] as const;
type Tab = (typeof TABS)[number];

/** Data categories each tab depends on (see backend services/freshness.py). */
const TAB_DATA: Record<Tab, string[]> = {
  Overview: ["orders", "ppc", "inventory", "account_health"], Products: ["listings"],
  Orders: ["orders"], Inventory: ["inventory", "orders"], Pricing: ["pricing", "listings"],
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

function Dashboard({ me, onSignedOut }: { me: Me; onSignedOut: () => void }) {
  const [tab, setTab] = useState<Tab>("Overview");
  const [refreshKey, setRefreshKey] = useState(0);
  const status = useApi(api.status, [refreshKey]);
  const s = status.data;
  const live = s?.mode === "live";
  const refresh = () => setRefreshKey((k) => k + 1);
  const can: Can = useCallback((p) => me.permissions.includes(p), [me]);
  const logout = async () => {
    try { await api.logout(); } finally { onSignedOut(); }
  };

  return (
    <div className="app">
      <header className="topbar">
        <h1>FBA Manager</h1>
        {s && <span className={`mode-pill${live ? " live" : ""}`}>{live ? "LIVE ACCOUNT" : "MOCK DATA"}</span>}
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

      {s && <FreshnessPanel items={s.freshness ?? []} />}

      <nav className="tabs" role="tablist">
        {TABS.map((t) => (
          <button key={t} role="tab" aria-selected={tab === t} onClick={() => setTab(t)}>
            {t}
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
        {tab === "PPC" && <PpcView />}
        {tab === "Alerts" && <AlertsView onChange={status.reload} can={can} />}
        {tab === "Automation" && <AutomationView onChange={status.reload} can={can} freshness={s?.freshness ?? []} />}
      </main>
    </div>
  );
}
