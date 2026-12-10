"use client";
// Replays a recorded investigation step by step: each tool call, what it
// returned, then the answer with every evidence quote checked against the
// result it cites. Nothing here talks to a server.
import { useEffect, useMemo, useState } from "react";
import type { RunRow } from "@/lib/data";

const norm = (s: string) => s.replace(/\\"/g, '"').replace(/\s+/g, " ").trim().toLowerCase().replace(/^"|"$/g, "");

export function Replay({ runs }: { runs: { name: string; label: string; row: RunRow }[] }) {
  const [active, setActive] = useState(0);
  const [shown, setShown] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [open, setOpen] = useState<Record<number, boolean>>({});
  const [approved, setApproved] = useState(false);
  const row = runs[active]?.row;
  const steps = useMemo(() => (row ? row.run.steps.filter((s) => s.kind !== "final") : []), [row]);
  const total = steps.length + 1;

  useEffect(() => {
    setShown(0);
    setPlaying(false);
    setOpen({});
    setApproved(false);
  }, [active]);

  useEffect(() => {
    if (!playing) return;
    if (shown >= total) {
      setPlaying(false);
      return;
    }
    const t = setTimeout(() => setShown((n) => n + 1), 900);
    return () => clearTimeout(t);
  }, [playing, shown, total]);

  if (!row) return <p className="muted">No recorded investigations for this incident yet.</p>;
  const results = Object.fromEntries(row.run.steps.filter((s) => s.kind === "tool").map((s) => [s.result_id, s.text]));
  const answer = row.run.answer;
  const done = shown >= total;

  return (
    <section className="replay" aria-live="polite">
      <div className="replay-bar">
        <div className="tabs" role="tablist" aria-label="Investigator">
          {runs.map((r, i) => (
            <button key={r.name} role="tab" aria-selected={i === active} className={i === active ? "tab on" : "tab"} onClick={() => setActive(i)}>
              {r.label}
            </button>
          ))}
        </div>
        <div className="controls">
          <button className="btn primary" onClick={() => { if (done) setShown(0); setPlaying(true); }}>{done ? "Replay" : playing ? "Playing…" : shown ? "Continue" : "Play investigation"}</button>
          <button className="btn" onClick={() => { setPlaying(false); setShown(total); }}>Show all</button>
        </div>
      </div>

      <ol className="steps">
        {steps.slice(0, shown).map((s, i) => (
          <li key={i} className={`step ${s.kind}`}>
            {s.kind === "thought" ? (
              <p className="thought">{s.text}</p>
            ) : s.kind === "error" ? (
              <p className="bad">The model's final answer could not be used: {s.text.slice(0, 300)}</p>
            ) : (
              <>
                <button className="step-head" aria-expanded={!!open[i]} onClick={() => setOpen((o) => ({ ...o, [i]: !o[i] }))}>
                  <span className="rid">{s.result_id}</span>
                  <code>{s.name}({Object.entries(s.args).map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(", ")})</code>
                  <span className="muted">{s.at_s ? `${s.at_s.toFixed(1)}s` : ""}</span>
                </button>
                <pre className={open[i] ? "result open" : "result"}>{s.text}</pre>
              </>
            )}
          </li>
        ))}
      </ol>

      {done && (
        <div className="answer">
          {!answer ? (
            <p className="bad">No usable answer. {row.run.error}</p>
          ) : (
            <>
              <h3>Root cause</h3>
              <p className="summary">{answer.summary}</p>
              <ul className="causes">
                {(answer.root_causes ?? []).map((c, i) => (
                  <li key={i}><span className="chip">{c.component}</span> <span className="chip alt">{c.category}</span> {c.explanation}</li>
                ))}
              </ul>
              <h3>Evidence</h3>
              <ul className="evidence">
                {(answer.evidence ?? []).map((e, i) => {
                  const ok = norm(e.quote ?? "").length >= 6 && norm(results[e.result] ?? "").includes(norm(e.quote ?? ""));
                  return (
                    <li key={i} className={ok ? "ok" : "bad"}>
                      <span className="mark">{ok ? "✓ found in" : "✗ not in"} {e.result}</span> “{e.quote}”
                    </li>
                  );
                })}
              </ul>
              {answer.suggested_fix && (
                <div className="fix">
                  <div>
                    <h3>Proposed fix</h3>
                    <p><span className="chip">{answer.suggested_fix.action}</span> on <b>{answer.suggested_fix.target}</b>: {answer.suggested_fix.description}</p>
                    <p className="muted small">The agent has no way to change the system. A person approves every fix.</p>
                  </div>
                  <button className="btn" disabled={approved} onClick={() => setApproved(true)}>{approved ? "Approved (replay: nothing runs)" : "Approve fix"}</button>
                </div>
              )}
              <p className="muted small">
                {row.run.tool_calls} tool calls · {row.run.input_tokens.toLocaleString()} tokens in, {row.run.output_tokens.toLocaleString()} out · ₹{row.run.cost_inr.toFixed(3)} · {row.run.seconds.toFixed(1)}s
              </p>
            </>
          )}
          <div className={row.grade.correct ? "verdict ok" : "verdict bad"}>
            <b>{row.grade.correct ? "Correct" : "Wrong"}</b> against ground truth ·{" "}
            evidence {row.grade.evidence_verified}/{row.grade.evidence_items} quotes verified{row.grade.evidence_closure ? ", closes the case" : ""}
          </div>
        </div>
      )}
    </section>
  );
}
