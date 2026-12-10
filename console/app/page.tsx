import Link from "next/link";
import { clock, faultLabel, featuredRun, getIndex, pct, slug } from "@/lib/data";

export default function Home() {
  const index = getIndex();
  const featured = featuredRun(index);
  const tour = index.incidents.find((i) => featured && i.runs[featured.name]?.correct && i.faults.length === 1) ?? index.incidents[0];
  return (
    <>
      <section className="hero">
        <h1>An AI on-call engineer, graded against outages it never saw coming</h1>
        <p className="lead">
          A small UPI-style payments system is broken on purpose in 13 ways. Each time, an agent gets only the alert and a set of read-only tools.
          It has to name the root cause and quote the evidence. Every answer is checked against what was really broken.
        </p>
        {tour && (
          <p><Link className="btn primary" href={`/incidents/${slug(tour.id)}/`}>Watch an investigation</Link> <Link className="btn" href="/evals/">See the results</Link></p>
        )}
      </section>

      {featured && (
        <section className="stats" aria-label="Headline results">
          <div><b>{featured.summary.incidents}</b><span>recorded incidents</span></div>
          <div><b>{pct(featured.summary.accuracy)}</b><span>root cause right ({featured.model ?? featured.agent})</span></div>
          <div><b>{pct(featured.summary.right_with_evidence)}</b><span>right, with evidence that checks out</span></div>
          <div><b>₹{featured.summary.inr_per_incident.toFixed(2)}</b><span>per investigation</span></div>
        </section>
      )}

      <h2>Incidents</h2>
      {index.incidents.length === 0 ? (
        <p className="muted">No incidents exported yet. Run <code>make record</code> then <code>make console-data</code>.</p>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr><th>Incident</th><th>Alert</th><th>Fired</th><th>What was broken</th>{index.runs.map((r) => <th key={r.name}>{r.agent === "triage" ? "Triage script" : r.model}</th>)}</tr>
            </thead>
            <tbody>
              {index.incidents.map((i) => (
                <tr key={i.id}>
                  <td><Link href={`/incidents/${slug(i.id)}/`}>{i.id.split("-").slice(0, 2).join("-")}</Link></td>
                  <td>{i.alert.name}</td>
                  <td className="mono">{clock(i.alert.fired_at)}</td>
                  <td>{faultLabel(i.faults)}</td>
                  {index.runs.map((r) => {
                    const v = i.runs[r.name];
                    return <td key={r.name}>{v ? <span className={v.correct ? "pill ok" : "pill bad"}>{v.correct ? "right" : "wrong"}</span> : "-"}</td>;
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
