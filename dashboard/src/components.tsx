import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import type { DailySales, DataFreshness } from "./api";

// --- formatting ---------------------------------------------------------------------------

export const money = (v: number | null | undefined, digits = 2) =>
  v == null ? "–" : v.toLocaleString("en-US", { style: "currency", currency: "USD",
    minimumFractionDigits: digits, maximumFractionDigits: digits });
export const num = (v: number | null | undefined) => (v == null ? "–" : v.toLocaleString("en-US"));
export const pct = (v: number | null | undefined, digits = 1) =>
  v == null ? "–" : `${v.toFixed(digits)}%`;
export const when = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "–";

// --- data loading -------------------------------------------------------------------------

export function useApi<T>(load: () => Promise<T>, deps: unknown[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const run = useCallback(load, deps);
  const reload = useCallback(() => {
    setLoading(true);
    run().then((d) => { setData(d); setError(null); })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [run]);
  // `deps` must re-trigger the fetch even when `load` is a stable function (e.g. api.status):
  // useCallback returns that same function, so depending on `reload` alone never re-runs.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(reload, [reload, ...deps]);
  return { data, error, loading, reload };
}

export function Loadable<T>({ state, children }: {
  state: { data: T | null; error: string | null; loading: boolean };
  children: (data: T) => ReactNode;
}) {
  if (state.error) return <div className="error-box"><strong>Could not load:</strong> {state.error}</div>;
  if (state.data == null) return <div className="empty">{state.loading ? "Loading…" : "No data"}</div>;
  return <>{children(state.data)}</>;
}

// --- status badge (color is never the only signal: icon + label always present) ----------

type Tone = "good" | "warning" | "serious" | "critical" | "neutral";
const TONES: Record<string, Tone> = {
  healthy: "good", succeeded: "good", active: "good", enabled: "good", applied: "good",
  resolved: "good", Shipped: "good", info: "neutral",
  low: "warning", warning: "warning", at_risk: "warning", skipped_locked: "warning", interrupted: "warning",
  acknowledged: "neutral", proposed: "neutral", no_change: "neutral", Pending: "neutral", Unshipped: "neutral",
  overstock: "serious", rejected: "serious", unconfirmed: "serious", paused: "neutral",
  critical: "critical", out_of_stock: "critical", failed: "critical", suspect: "critical", blocked: "critical",
  suppressed: "critical", Canceled: "serious", open: "warning",
  fresh: "good", stale: "warning", partial: "warning", never_run: "serious", unknown: "warning",
  unsupported: "serious", dated: "good",
  // price operations (backend app/operations.py)
  verified: "good", resolved_applied: "good", resolved_not_applied: "neutral", not_sent: "neutral",
  intent: "neutral", submitting: "neutral", confirmed: "neutral", uncertain: "critical",
  mismatch: "critical",
};
const ICONS: Record<Tone, string> = { good: "✓", warning: "!", serious: "▲", critical: "✕", neutral: "•" };

export function Badge({ status, label }: { status: string; label?: string }) {
  const tone = TONES[status] ?? "neutral";
  return (
    <span className={`badge ${tone}`}>
      <span className="dot" aria-hidden>{ICONS[tone]}</span>
      {label ?? status.replace(/_/g, " ")}
    </span>
  );
}

export function Kpi({ label, value, sub }: { label: string; value: ReactNode; sub?: ReactNode }) {
  return (
    <div className="card kpi">
      <div className="label">{label}</div>
      <div className="value">{value}</div>
      {sub && <div className="sub">{sub}</div>}
    </div>
  );
}

// --- single-series daily bar chart with hover tooltip + table fallback --------------------

export function DailyRevenueChart({ data }: { data: DailySales[] }) {
  const wrap = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(720);
  const [hover, setHover] = useState<number | null>(null);
  const [asTable, setAsTable] = useState(false);

  useEffect(() => {
    if (!wrap.current) return;
    const ro = new ResizeObserver(([e]) => setWidth(Math.max(280, e.contentRect.width)));
    ro.observe(wrap.current);
    return () => ro.disconnect();
  }, []);

  const height = 220, padL = 52, padB = 24, padT = 8;
  const max = Math.max(1, ...data.map((d) => d.revenue ?? 0));
  const step = niceStep(max / 4);
  const top = Math.ceil(max / step) * step;
  const plotW = width - padL, plotH = height - padB - padT;
  const slot = plotW / data.length;
  const barW = Math.max(2, slot - 2); // 2px surface gap between adjacent bars
  const y = (v: number) => padT + plotH - (v / top) * plotH;
  const ticks = Array.from({ length: Math.round(top / step) + 1 }, (_, i) => i * step);
  const labelEvery = Math.ceil(data.length / Math.max(2, Math.floor(plotW / 70)));

  return (
    <div>
      <div className="card-head">
        <h2>Daily revenue · last {data.length} days</h2>
        <span className="spacer" />
        <button className="btn sm" onClick={() => setAsTable((v) => !v)}>
          {asTable ? "Show chart" : "Show table"}
        </button>
      </div>
      {data.every((d) => d.orders === 0) ? (
        <div className="empty">No sales recorded in this period.</div>
      ) : data.every((d) => d.revenue == null) ? (
        <div className="empty">Revenue isn't shown for live data yet: Amazon order totals are not
          confirmed as revenue (tax/shipping treatment unverified).</div>
      ) : asTable ? (
        <div className="table-wrap">
          <table>
            <thead><tr><th>Date</th><th className="num">Orders</th><th className="num">Units</th><th className="num">Revenue</th></tr></thead>
            <tbody>{data.map((d) => (
              <tr key={d.date}><td>{d.date}</td><td className="num">{d.orders}</td>
                <td className="num">{d.units}</td><td className="num">{money(d.revenue)}</td></tr>
            ))}</tbody>
          </table>
        </div>
      ) : (
        <div className="chart" ref={wrap} onMouseLeave={() => setHover(null)}>
          <svg viewBox={`0 0 ${width} ${height}`} role="img"
               aria-label={`Daily revenue bar chart, ${data.length} days, peak ${money(max, 0)}`}>
            <g className="axis">
              {ticks.map((t) => (
                <g key={t}>
                  <line className="gridline" x1={padL} x2={width} y1={y(t)} y2={y(t)} />
                  <text x={padL - 8} y={y(t) + 4} textAnchor="end">{money(t, 0)}</text>
                </g>
              ))}
              {data.map((d, i) => i % labelEvery === 0 && (
                <text key={d.date} x={padL + i * slot + slot / 2} y={height - 6} textAnchor="middle">
                  {d.date.slice(5)}
                </text>
              ))}
            </g>
            {data.map((d, i) => {
              const x = padL + i * slot + 1, h = Math.max(0, y(0) - y(d.revenue ?? 0));
              return (
                <g key={d.date}>
                  <rect className="hit" x={padL + i * slot} y={padT} width={slot} height={plotH}
                        onMouseEnter={() => setHover(i)} />
                  <path className={`bar${hover === i ? " active" : ""}`} pointerEvents="none"
                        d={roundedTop(x, y(0), barW, h, Math.min(4, barW / 2))} />
                </g>
              );
            })}
          </svg>
          {hover != null && (
            <div className="tooltip" style={{
              left: `${((padL + hover * slot + slot / 2) / width) * 100}%`,
              top: `${(y(data[hover].revenue ?? 0) / height) * 100}%`,
            }}>
              <div className="t">{data[hover].date}</div>
              <div>Revenue <strong>{money(data[hover].revenue)}</strong></div>
              <div className="muted">{data[hover].orders} orders · {data[hover].units} units</div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function niceStep(raw: number) {
  const p = 10 ** Math.floor(Math.log10(raw || 1));
  const n = raw / p;
  return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * p;
}

function roundedTop(x: number, base: number, w: number, h: number, r: number) {
  if (h <= 0) return "";
  r = Math.min(r, h);
  return `M${x},${base} V${base - h + r} Q${x},${base - h} ${x + r},${base - h} ` +
    `H${x + w - r} Q${x + w},${base - h} ${x + w},${base - h + r} V${base} Z`;
}

// --- data freshness -------------------------------------------------------------------------

const FRESHNESS_LABEL: Record<DataFreshness["status"], string> = {
  fresh: "fresh", stale: "stale", failed: "last sync failed", partial: "incomplete",
  never_run: "never synced", unknown: "freshness unknown", unsupported: "not available",
};

/** The provider's documented source date, kept apart from our sync time. Never derived from a
 * retrieval time: "unknown" says so when the provider gives none. */
export function sourceText(f: DataFreshness): string | null {
  if (f.source_status === "unknown") return "Amazon source date unknown";
  if (f.source_as_of) {
    return `Amazon data dated ${f.source_as_of}${f.source_status === "stale" ? " (stale)" : ""}`;
  }
  return null;
}

/** Relative age from the backend's own clock (age_minutes), so browser clock skew can't distort it. */
export function ago(minutes: number | null): string {
  if (minutes == null) return "unknown";
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 48 * 60) return `${Math.floor(minutes / 60)} h ago`;
  return `${Math.floor(minutes / (24 * 60))} days ago`;
}

export function FreshnessBadge({ f }: { f: DataFreshness }) {
  return <Badge status={f.status} label={FRESHNESS_LABEL[f.status] ?? f.status} />;
}

function successText(f: DataFreshness) {
  return f.last_success_at
    ? `last successful sync ${ago(f.age_minutes)} (${when(f.last_success_at)})`
    : "no successful sync recorded";
}

/** Warning listing every category that is not fresh; a quiet one-liner when all are fresh. */
export function FreshnessPanel({ items }: { items: DataFreshness[] }) {
  if (!items.length) return null;
  const problems = items.filter((f) => f.status !== "fresh");
  if (!problems.length) {
    return <div className="freshness-ok small muted">All data synced within expected intervals.</div>;
  }
  return (
    <div className="freshness-warn" role="status">
      <strong>Some data may be out of date.</strong> Figures below reflect the last successful sync.
      <ul>
        {problems.map((f) => (
          <li key={f.category}>
            <span className="fw-label">{f.label}</span> <FreshnessBadge f={f} />{" "}
            <span className="muted">{f.message}</span>
            {f.last_success_at && <span className="muted small"> · synced {when(f.last_success_at)}</span>}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Compact per-tab line: freshness of the categories this view depends on. */
export function FreshnessStrip({ items, categories }: { items: DataFreshness[]; categories: string[] }) {
  const shown = categories.map((c) => items.find((f) => f.category === c))
    .filter((f): f is DataFreshness => f !== undefined);
  if (!shown.length) return null;
  return (
    <div className="freshness-strip small">
      <span className="muted">Data freshness:</span>
      {shown.map((f) => (
        <span key={f.category} className="fs-item" title={f.message}>
          {f.label} <FreshnessBadge f={f} />{" "}
          <span className="muted">{f.status === "unsupported" ? f.message : successText(f)}</span>
          {sourceText(f) && <span className="muted"> · {sourceText(f)}</span>}
        </span>
      ))}
    </div>
  );
}
