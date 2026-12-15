"use client";
// Live mode: talks to `pagerless live` on this machine. It breaks the running
// lab, streams the investigation as it happens, and applies the proposed fix
// only when you press Approve. The public site has no server behind it, so
// nothing happens until you connect to your own lab.
import { useRef, useState } from "react";
import type { Answer, Step } from "@/lib/data";

const DEFAULT_URL = process.env.NEXT_PUBLIC_LIVE_URL ?? "http://127.0.0.1:8787";

type Status = { lab: boolean; model: string; model_key: boolean; faults: { id: string; title: string }[]; busy: boolean; waiting_for_approval: boolean };
type Grade = { correct: boolean; evidence_items: number; evidence_verified: number; evidence_closure: boolean };
type Truth = { fault: string; category: string; culprit: string; title: string };
type Ev =
  | { type: "phase" | "error"; text: string; at: number }
  | { type: "alert"; alert: { name: string; summary: string }; after_s: number; at: number }
  | { type: "step"; step: Step; at: number }
  | { type: "answer"; answer: Answer | null; error: string; grade: Grade; truth: Truth[]; fix: Answer["suggested_fix"] | null; can_apply: boolean; why_not: string;
      stats: { tool_calls: number; input_tokens: number; output_tokens: number; seconds: number }; at: number }
  | { type: "watch"; firing: string[]; elapsed_s: number; at: number }
  | { type: "done"; recovered: number | false | null; at: number };

const norm = (s: string) => s.replace(/\\"/g, '"').replace(/\s+/g, " ").trim().toLowerCase().replace(/^"|"$/g, "");

/** Reads a server-sent-events body from fetch, calling onEvent for each `data:` line. */
async function readEvents(res: Response, onEvent: (e: Ev) => void) {
  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, i);
      buf = buf.slice(i + 2);
      for (const line of chunk.split("\n")) if (line.startsWith("data: ")) onEvent(JSON.parse(line.slice(6)) as Ev);
    }
  }
}

export function Live() {
  const [url, setUrl] = useState(DEFAULT_URL);
  const [status, setStatus] = useState<Status | null>(null);
  const [problem, setProblem] = useState("");
  const [fault, setFault] = useState("random");
  const [agent, setAgent] = useState("agent-v2");
  const [events, setEvents] = useState<Ev[]>([]);
  const [running, setRunning] = useState(false);
  const [open, setOpen] = useState<Record<number, boolean>>({});
  const t0 = useRef(0);

  async function connect() {
    setProblem("");
    try {
      const r = await fetch(`${url}/api/live/status`);
      const s = (await r.json()) as Status;
      setStatus(s);
      if (!s.model_key) setAgent("triage");
    } catch {
      setStatus(null);
      setProblem(`Nothing is answering at ${url}. Start the lab and live mode first (see below).`);
    }
  }

  async function call(path: string, body?: object) {
    setRunning(true);
    if (path === "start") {
      setEvents([]);
      setOpen({});
      t0.current = Date.now() / 1000;
    }
    try {
      const res = await fetch(`${url}/api/live/${path}`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body ?? {}) });
      await readEvents(res, (e) => setEvents((list) => [...list, e]));
    } catch (e) {
      setEvents((list) => [...list, { type: "error", text: `Lost the connection: ${String(e)}`, at: Date.now() / 1000 }]);
    } finally {
      setRunning(false);
    }
  }

  const answer = events.find((e) => e.type === "answer") as Extract<Ev, { type: "answer" }> | undefined;
  const done = events.find((e) => e.type === "done") as Extract<Ev, { type: "done" }> | undefined;
  const results = Object.fromEntries(events.filter((e) => e.type === "step" && e.step.kind === "tool").map((e) => [(e as Extract<Ev, { type: "step" }>).step.result_id, (e as Extract<Ev, { type: "step" }>).step.text]));
  const awaiting = !!answer && !done && !running;
  const rel = (at: number) => `${Math.max(0, at - t0.current).toFixed(0)}s`;

  return (
    <section className="live">
      <div className="live-connect">
        <label>
          Live server{" "}
          <input value={url} onChange={(e) => setUrl(e.target.value)} aria-label="Live server address" spellCheck={false} />
        </label>
        <button className="btn" onClick={connect}>{status ? "Reconnect" : "Connect to my lab"}</button>
        {status && (
          <span className={status.lab ? "pill ok" : "pill bad"}>{status.lab ? "lab is up" : "lab is not answering"}</span>
        )}
      </div>
      {problem && <p className="bad">{problem}</p>}

      {status && (
        <div className="live-controls">
          <label>
            Fault{" "}
            <select value={fault} onChange={(e) => setFault(e.target.value)}>
              <option value="random">A random one (keep it a surprise)</option>
              {status.faults.map((f) => <option key={f.id} value={f.id}>{f.title}</option>)}
            </select>
          </label>
          <label>
            Investigator{" "}
            <select value={agent} onChange={(e) => setAgent(e.target.value)}>
              <option value="agent-v2" disabled={!status.model_key}>Agent v2 ({status.model}){status.model_key ? "" : ": no API key set"}</option>
              <option value="agent" disabled={!status.model_key}>First agent ({status.model})</option>
              <option value="triage">Triage script (no model)</option>
            </select>
          </label>
          <button className="btn primary" disabled={running || status.busy || !status.lab} onClick={() => call("start", { fault, agent })}>
            {running && !answer ? "Running…" : "Break something"}
          </button>
        </div>
      )}

      {events.length > 0 && (
        <ol className="steps live-feed" aria-live="polite">
          {events.map((e, i) => {
            if (e.type === "phase") return <li key={i} className="step phase"><span className="muted">{rel(e.at)}</span> {e.text}</li>;
            if (e.type === "error") return <li key={i} className="step"><p className="bad">{e.text}</p></li>;
            if (e.type === "alert") return <li key={i} className="step alert"><span className="muted">{rel(e.at)}</span> <b>Paged: {e.alert.name}</b> {e.alert.summary} ({e.after_s}s after the fault)</li>;
            if (e.type === "watch") return <li key={i} className="step phase"><span className="muted">{rel(e.at)}</span> {e.firing.length ? `Still firing: ${e.firing.join(", ")}` : "No alerts firing"}</li>;
            if (e.type !== "step") return null;
            const s = e.step;
            if (s.kind === "thought") return <li key={i} className="step thought"><p className="thought">{s.text}</p></li>;
            if (s.kind !== "tool") return null;
            return (
              <li key={i} className="step tool">
                <button className="step-head" aria-expanded={!!open[i]} onClick={() => setOpen((o) => ({ ...o, [i]: !o[i] }))}>
                  <span className="rid">{s.result_id}</span>
                  <code>{s.name}({Object.entries(s.args).map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(", ")})</code>
                  <span className="muted">{rel(e.at)}</span>
                </button>
                <pre className={open[i] ? "result open" : "result"}>{s.text}</pre>
              </li>
            );
          })}
        </ol>
      )}

      {answer && (
        <div className="answer">
          {!answer.answer ? (
            <p className="bad">No usable answer. {answer.error}</p>
          ) : (
            <>
              <h3>Root cause</h3>
              <p className="summary">{answer.answer.summary}</p>
              <ul className="causes">
                {(answer.answer.root_causes ?? []).map((c, i) => (
                  <li key={i}><span className="chip">{c.component}</span> <span className="chip alt">{c.category}</span> {c.explanation}</li>
                ))}
              </ul>
              <h3>Evidence</h3>
              <ul className="evidence">
                {(answer.answer.evidence ?? []).map((ev, i) => {
                  const ok = norm(ev.quote ?? "").length >= 6 && norm(results[ev.result] ?? "").includes(norm(ev.quote ?? ""));
                  return <li key={i} className={ok ? "ok" : "bad"}><span className="mark">{ok ? "✓ found in" : "✗ not in"} {ev.result}</span> “{ev.quote}”</li>;
                })}
              </ul>
            </>
          )}
          <div className={answer.grade.correct ? "verdict ok" : "verdict bad"}>
            <b>{answer.grade.correct ? "Correct" : "Wrong"}</b>. What was really broken:{" "}
            {answer.truth.map((t) => `${t.title} (${t.culprit}, ${t.category})`).join(" and ")}
          </div>
          {answer.fix && (
            <div className="fix">
              <div>
                <h3>Proposed fix</h3>
                <p><span className="chip">{answer.fix.action}</span> on <b>{answer.fix.target}</b>: {answer.fix.description}</p>
                <p className="muted small">{answer.can_apply ? "Runs only if you approve, from a fixed list of allowed actions." : `Can't be applied here: ${answer.why_not}`}</p>
              </div>
              <div className="fix-buttons">
                <button className="btn primary" disabled={!awaiting || !answer.can_apply} onClick={() => call("approve")}>Approve fix</button>
                <button className="btn" disabled={!awaiting} onClick={() => call("cancel")}>Skip, reset the lab</button>
              </div>
            </div>
          )}
          {!answer.fix && awaiting && <button className="btn" onClick={() => call("cancel")}>Reset the lab</button>}
          <p className="muted small">
            {answer.stats.tool_calls} tool calls · {answer.stats.input_tokens.toLocaleString()} tokens in, {answer.stats.output_tokens.toLocaleString()} out · {answer.stats.seconds.toFixed(0)}s
          </p>
        </div>
      )}

      {done && (
        <div className={done.recovered ? "verdict ok" : done.recovered === false ? "verdict bad" : "verdict"}>
          {typeof done.recovered === "number"
            ? <><b>Recovered</b> {done.recovered}s after the fix was applied.</>
            : done.recovered === false
              ? <><b>Not recovered</b>: the alerts kept firing after the fix. The lab has been reset.</>
              : <>The lab has been reset.</>}
        </div>
      )}
    </section>
  );
}
