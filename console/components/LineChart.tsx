// A small multi-series line chart in plain SVG: one line per service,
// a dashed marker where the alert fired.
import type { Series } from "@/lib/data";

const COLORS: Record<string, string> = {
  gateway: "#2563eb",
  payments: "#d97706",
  ledger: "#7c3aed",
  bank: "#059669",
  notifier: "#db2777",
};

export function LineChart({ title, series, alertTs, start, end, unit }: { title: string; series: Series[]; alertTs: number; start: number; end: number; unit: string }) {
  const W = 340, H = 150, L = 40, R = 8, T = 22, B = 22;
  const values = series.flatMap((s) => s.points.map((p) => p[1])).filter((v): v is number => v != null && Number.isFinite(v));
  // A flat zero line still gets a readable axis (0 to 5% for ratios).
  const max = Math.max(unit === "ratio" ? 0.05 : 1e-6, ...values) * 1.1;
  const x = (t: number) => L + ((t - start) / Math.max(1, end - start)) * (W - L - R);
  const y = (v: number) => T + (1 - v / max) * (H - T - B);
  const fmt = (v: number) => (unit === "ratio" ? `${Math.round(v * 100)}%` : v >= 10 ? v.toFixed(0) : v >= 1 ? v.toFixed(1) : v === 0 ? "0" : v.toFixed(2));
  return (
    <figure className="chart">
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={title}>
        <text x={L} y={13} className="chart-title">{title}</text>
        {[0, 0.5, 1].map((f) => (
          <g key={f}>
            <line x1={L} x2={W - R} y1={y(max * f)} y2={y(max * f)} className="grid" />
            <text x={L - 4} y={y(max * f) + 3} textAnchor="end" className="tick">{fmt(max * f)}</text>
          </g>
        ))}
        <line x1={x(alertTs)} x2={x(alertTs)} y1={T} y2={H - B} className="alert-line" />
        <text x={x(alertTs) + 3} y={H - 8} className="tick">alert</text>
        {series.map((s) => {
          const pts = s.points.filter((p) => p[1] != null && Number.isFinite(p[1] as number));
          if (!pts.length) return null;
          const d = pts.map((p, i) => `${i ? "L" : "M"}${x(p[0]).toFixed(1)},${y(p[1] as number).toFixed(1)}`).join("");
          return <path key={s.label} d={d} fill="none" stroke={COLORS[s.label] ?? "#64748b"} strokeWidth={1.6} />;
        })}
      </svg>
      <figcaption>
        {series.map((s) => (
          <span key={s.label} className="legend">
            <i style={{ background: COLORS[s.label] ?? "#64748b" }} />
            {s.label}
          </span>
        ))}
      </figcaption>
    </figure>
  );
}
