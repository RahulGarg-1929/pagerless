import Link from "next/link";
import { baselineRun, clock, faultLabel, featuredRun, getIndex, orderedRuns, pct, runCount, runLabel, slug } from "@/lib/data";

const STEPS = [
  { n: "1", t: "Break it", d: "A fault injector breaks a live payments system: a dropped index, a deadlock, a slow bank, a bad config, a poison message and more." },
  { n: "2", t: "Page the agent", d: "The agent gets only the alert, plus 13 read-only tools over logs, traces, metrics and deploys, served over MCP." },
  { n: "3", t: "Investigate", d: "It calls tools, follows the evidence, and answers with a root cause, quoted evidence and a fix for a person to approve." },
  { n: "4", t: "Grade it", d: "The grader checks the answer against what was really broken, and checks every quote against the tool result it cites." },
];

export default function Home() {
  const index = getIndex();
  const featured = featuredRun(index);
  const baseline = baselineRun(index);
  const runs = orderedRuns(index).slice(0, 3);
  const tour = index.incidents.find((i) => featured && i.runs[featured.name]?.correct && i.faults.length === 1 && i.red_herring) ?? index.incidents[0];
  const isModel = featured && featured.agent !== "triage";
  return (
    <>
      <section className="hero">
        <p className="eyebrow">AI engineering · SRE · evals</p>
        <h1>An AI on-call engineer, graded against outages it never saw coming</h1>
        <p className="lead">
          A small UPI-style payments system is broken on purpose in 14 ways. Each time, an agent gets only the alert and a set of read-only tools.
          It has to name the root cause and quote the evidence. Every answer is checked against what was really broken.
        </p>
        {tour && (
          <p className="cta"><Link className="btn primary" href={`/incidents/${slug(tour.id)}/`}>Watch an investigation</Link> <Link className="btn" href="/play/">Can you beat the AI?</Link> <Link className="btn" href="/evals/">See the results</Link> <Link className="btn ghost" href="/how/">How it works</Link></p>
        )}
      </section>

      {featured && (
        <section className="stats" aria-label="Headline results">
          <div><b>{index.incidents.length}</b><span>recorded incidents, {new Set(index.incidents.flatMap((i) => i.faults.map((f) => f.fault))).size} fault types</span></div>
          <div>
            <b>{pct(featured.summary.accuracy)}</b>
            <span>root cause right · {runLabel(featured).who}{isModel ? ` (${runLabel(featured).model})` : ""}</span>
            {isModel && baseline && <small>vs {pct(baseline.summary.accuracy)} for a runbook script</small>}
            {featured.summary.incidents < (featured.incidents_total ?? 0) && <small>{runCount(featured)}</small>}
          </div>
          <div><b>{pct(featured.summary.right_with_evidence)}</b><span>right, with evidence that checks out</span></div>
          <div><b>{isModel ? `₹${featured.summary.inr_per_incident.toFixed(2)}` : "-"}</b><span>{isModel ? `per investigation, ${featured.summary.avg_tool_calls} tool calls on average` : "per investigation (no model run yet)"}</span></div>
        </section>
      )}

      <section className="steps" aria-label="How it works">
        {STEPS.map((s) => (
          <div key={s.n}><span className="step-n">{s.n}</span><b>{s.t}</b><p>{s.d}</p></div>
        ))}
      </section>

      <h2>Incidents</h2>
      {index.incidents.length === 0 ? (
        <p className="muted">No incidents exported yet. Run <code>make record</code> then <code>make console-data</code>.</p>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr><th>Incident</th><th>Alert</th><th>Fired (UTC)</th><th>What was broken</th>{runs.map((r) => <th key={r.name} title={runLabel(r).model}>{runLabel(r).who}</th>)}</tr>
            </thead>
            <tbody>
              {index.incidents.map((i) => (
                <tr key={i.id}>
                  <td><Link href={`/incidents/${slug(i.id)}/`}>{i.id.split("-").slice(0, 2).join("-")}</Link></td>
                  <td>{i.alert.name}</td>
                  <td className="mono">{clock(i.alert.fired_at)}</td>
                  <td>{faultLabel(i.faults)}</td>
                  {runs.map((r) => {
                    const v = i.runs[r.name];
                    return <td key={r.name}>{v ? <span className={v.correct ? "pill ok" : "pill bad"}>{v.correct ? "right" : "wrong"}</span> : <span className="muted small">not run</span>}</td>;
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
