import { faultLabel, getIndex, orderedRuns, pct, runCount, runLabel } from "@/lib/data";

export default function Evals() {
  const index = getIndex();
  const faults = Array.from(new Set(index.incidents.map((i) => i.faults.map((f) => f.fault).join(" + ")))).sort();
  const runs = orderedRuns(index);
  const titleOf = (key: string) => faultLabel(index.incidents.find((i) => i.faults.map((f) => f.fault).join(" + ") === key)?.faults ?? []);
  return (
    <>
      <h1>Eval results</h1>
      <p className="lead">
        Every investigator sees the same recorded incidents. An answer counts as right only if it names an accepted component and the right category
        for every fault that was injected. Right, with evidence also needs every quote to really be in the tool result it cites, with at least one quote about the cause. Quotes real is the share of all quoted evidence that is genuine.
      </p>
      {index.runs.length === 0 ? (
        <p className="muted">No eval runs exported yet.</p>
      ) : (
        <>
          <div className="table-wrap">
            <table>
              <thead><tr><th>Investigator</th><th>Model</th><th>Incidents</th><th>Root cause right</th><th>Right, with evidence</th><th>Quotes real</th><th>Tool calls</th><th>Tokens in / out</th><th>₹ per incident</th><th>Seconds</th></tr></thead>
              <tbody>
                {runs.map((r) => (
                  <tr key={r.name}>
                    <td>{runLabel(r).who}</td><td>{runLabel(r).model}</td><td>{runCount(r)}</td>
                    <td><b>{pct(r.summary.accuracy)}</b></td><td>{pct(r.summary.right_with_evidence)}</td><td>{pct(r.summary.quotes_real)}</td>
                    <td>{r.summary.avg_tool_calls}</td><td>{r.summary.avg_input_tokens.toLocaleString()} / {r.summary.avg_output_tokens.toLocaleString()}</td>
                    <td>{r.summary.inr_per_incident.toFixed(3)}</td><td>{r.summary.seconds_per_incident}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <h2>By fault</h2>
          <div className="table-wrap">
            <table>
              <thead><tr><th>Fault</th>{runs.map((r) => <th key={r.name} title={runLabel(r).model}>{runLabel(r).who}</th>)}</tr></thead>
              <tbody>
                {faults.map((f) => (
                  <tr key={f}>
                    <td>{titleOf(f)} <span className="muted small mono">{f}</span></td>
                    {runs.map((r) => {
                      const items = index.incidents.filter((i) => i.faults.map((x) => x.fault).join(" + ") === f && i.runs[r.name]);
                      const ok = items.filter((i) => i.runs[r.name].correct).length;
                      const share = items.length ? ok / items.length : 0;
                      return <td key={r.name} className={items.length ? (share >= 0.75 ? "good" : share >= 0.4 ? "mid" : "poor") : ""}>{items.length ? `${ok}/${items.length}` : "-"}</td>;
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </>
  );
}

