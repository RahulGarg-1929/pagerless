import Link from "next/link";
import { notFound } from "next/navigation";
import { LineChart } from "@/components/LineChart";
import { Replay } from "@/components/Replay";
import { clock, getIncident, getIndex, getRunRow, pct, slug, unslug } from "@/lib/data";

export function generateStaticParams() {
  const ids = getIndex().incidents.map((i) => ({ id: slug(i.id) }));
  return ids.length ? ids : [{ id: "none" }];
}

export const dynamicParams = false;

export default async function IncidentPage({ params }: { params: Promise<{ id: string }> }) {
  const id = unslug((await params).id);
  const index = getIndex();
  const inc = getIncident(id);
  if (!inc) notFound();
  const ordered = [...index.runs].sort((a, b) => Number(b.agent !== "triage") - Number(a.agent !== "triage") || b.summary.accuracy - a.summary.accuracy);
  const runs = ordered
    .map((r) => ({ name: r.name, label: r.agent === "triage" ? "Triage script (no model)" : `${r.agent} · ${r.model}`, row: getRunRow(r.name, id) }))
    .filter((r): r is { name: string; label: string; row: NonNullable<typeof r.row> } => r.row !== null);
  const pos = index.incidents.findIndex((i) => i.id === id);
  const next = index.incidents[pos + 1];
  const alertTs = inc.alert.fired_at;
  const rel = (ts: number) => `${ts - alertTs >= 0 ? "+" : "−"}${Math.abs(ts - alertTs).toFixed(0)}s`;

  return (
    <>
      <p className="crumbs"><Link href="/">Incidents</Link> / {id}{next && <> · <Link href={`/incidents/${slug(next.id)}/`}>next incident →</Link></>}</p>
      <section className="alert-card" role="alert">
        <div className="sev">ALERT</div>
        <div>
          <h1>{inc.alert.name}</h1>
          <p>{inc.alert.summary}. Value <b>{inc.alert.unit === "ratio" ? pct(inc.alert.value) : inc.alert.value}</b> against a threshold of {inc.alert.unit === "ratio" ? pct(inc.alert.threshold) : inc.alert.threshold}, fired at {clock(alertTs)} UTC.</p>
          <p className="muted small">The agent starts from this alert alone. Telemetry recorded: {inc.counts.logs.toLocaleString()} log lines, {inc.counts.traces} traces ({inc.counts.spans.toLocaleString()} spans), {inc.counts.metrics ?? Object.keys(inc.charts).length} metrics.</p>
        </div>
      </section>

      <section className="charts" aria-label="Key metrics">
        <LineChart title="Requests per second" series={inc.charts.requests_per_s?.series ?? []} alertTs={alertTs} start={inc.window.start} end={inc.window.end} unit="rps" />
        <LineChart title="Error ratio" series={inc.charts.error_ratio?.series ?? []} alertTs={alertTs} start={inc.window.start} end={inc.window.end} unit="ratio" />
        <LineChart title="p99 latency (s)" series={inc.charts.p99_latency_s?.series ?? []} alertTs={alertTs} start={inc.window.start} end={inc.window.end} unit="s" />
      </section>

      <h2>Investigation</h2>
      <Replay runs={runs} />

      <details className="truth">
        <summary>Reveal what was really broken</summary>
        <ul>
          {inc.faults.map((f) => (
            <li key={f.fault}><b>{f.title}</b> · component <span className="chip">{f.culprit}</span> · category <span className="chip alt">{f.category}</span> <span className="muted small">{JSON.stringify(f.params)}</span></li>
          ))}
        </ul>
        {inc.red_herring && <p>Red herring: a harmless change landed nearby: <b>[{inc.red_herring.service}] {inc.red_herring.version}</b> “{inc.red_herring.summary}” at alert{rel(inc.red_herring.ts)}.</p>}
        {inc.deploys.length > 0 && (
          <>
            <h3>Changes the agent could see</h3>
            <ul>{inc.deploys.map((d, i) => <li key={i} className="mono small">alert{rel(d.ts)} [{d.service}] {d.kind} {d.version}: {d.summary}</li>)}</ul>
          </>
        )}
      </details>
    </>
  );
}
