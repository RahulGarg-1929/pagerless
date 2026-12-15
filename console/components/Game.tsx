"use client";
// "Beat the AI on-call": the visitor reads the same first clues the agent
// had, names a root cause, then sees the agent's answer and the ground truth.
// Everything is in the page already; nothing here talks to a server or a model.
import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";
import { CATEGORIES, COMPONENTS, TOPOLOGY, decodeReveal, gradeGuess, type Reveal } from "@/lib/play";

type Guess = { component: string; category: string };
type Score = Record<string, { you: boolean; ai: boolean }>;
const KEY = "pagerless-play-v1";
const catLabel = (id: string) => CATEGORIES.find((c) => c.id === id)?.label ?? id;

export function loadScore(): Score {
  try {
    return JSON.parse(localStorage.getItem(KEY) ?? "{}") as Score;
  } catch {
    return {};
  }
}

export function tally(score: Score) {
  const rows = Object.values(score);
  return { played: rows.length, you: rows.filter((r) => r.you).length, ai: rows.filter((r) => r.ai).length };
}

export function nextCase(all: string[], score: Score, current?: string) {
  const fresh = all.filter((c) => !(c in score) && c !== current);
  const pool = fresh.length ? fresh : all.filter((c) => c !== current);
  return pool[Math.floor(Math.random() * pool.length)];
}

function elapsed(ms: number) {
  const s = Math.round(ms / 1000);
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
}

function CausePicker({ n, value, onChange, onRemove }: { n: number; value: Guess; onChange: (g: Guess) => void; onRemove?: () => void }) {
  return (
    <fieldset className="pick">
      <legend>
        {n === 0 ? "Root cause" : "Second root cause"}
        {onRemove && <button type="button" className="linkish" onClick={onRemove}>remove</button>}
      </legend>
      <p className="pick-q">Which component is at fault?</p>
      <div className="comp-grid" role="radiogroup" aria-label="Component">
        {COMPONENTS.map((c) => (
          <button type="button" key={c} role="radio" aria-checked={value.component === c} className={value.component === c ? "opt on" : "opt"} onClick={() => onChange({ ...value, component: c })}>
            {c}
          </button>
        ))}
      </div>
      <p className="pick-q">What went wrong?</p>
      <div className="cat-grid" role="radiogroup" aria-label="Category">
        {CATEGORIES.map((c) => (
          <button type="button" key={c.id} role="radio" aria-checked={value.category === c.id} className={value.category === c.id ? "cat on" : "cat"} onClick={() => onChange({ ...value, category: c.id })}>
            <b>{c.label}</b>
            <span>{c.hint}</span>
          </button>
        ))}
      </div>
    </fieldset>
  );
}

function Causes({ causes, faults }: { causes: Guess[]; faults: Reveal["faults"] }) {
  if (!causes.length) return <p className="muted small">No root cause given.</p>;
  return (
    <ul className="vs-causes">
      {causes.map((c, i) => {
        const hit = faults.some((f) => f.category === c.category && f.accepted.includes(c.component));
        return (
          <li key={i} className={hit ? "ok" : "bad"}>
            <span className="mark" aria-label={hit ? "matches" : "does not match"}>{hit ? "✓" : "✗"}</span>
            <span className="chip">{c.component}</span> {catLabel(c.category)}
          </li>
        );
      })}
    </ul>
  );
}

export function Game({ caseNo, cases, clues, data }: { caseNo: string; cases: string[]; clues: { label: string; text: string }[]; data: string }) {
  const [tab, setTab] = useState(0);
  const [guesses, setGuesses] = useState<Guess[]>([{ component: "", category: "" }]);
  const [result, setResult] = useState<{ reveal: Reveal; correct: boolean; ms: number; next: string } | null>(null);
  const [score, setScore] = useState<Score>({});
  const [copied, setCopied] = useState(false);
  const started = useRef(0);
  const revealRef = useRef<HTMLElement>(null);
  const ready = guesses.every((g) => g.component && g.category);
  const totals = useMemo(() => tally(score), [score]);

  useEffect(() => {
    started.current = Date.now();
    setScore(loadScore());
  }, []);

  useEffect(() => {
    if (result) revealRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [result]);

  function submit() {
    if (!ready) return;
    const reveal = decodeReveal(data);
    const { correct } = gradeGuess(guesses, reveal.faults);
    const next = { ...loadScore(), [caseNo]: { you: correct, ai: !!reveal.ai?.correct } };
    try {
      localStorage.setItem(KEY, JSON.stringify(next));
    } catch {
      /* private mode: score just isn't kept */
    }
    setScore(next);
    setResult({ reveal, correct, ms: Date.now() - started.current, next: nextCase(cases, next, caseNo) });
  }

  async function share() {
    if (!result) return;
    const verdict = result.correct && !result.reveal.ai?.correct ? "I beat the AI on-call" : result.correct ? "I matched the AI on-call" : "The AI on-call beat me";
    const text = `${verdict} on Pagerless case ${caseNo}. Running score: me ${totals.you}/${totals.played}, AI ${totals.ai}/${totals.played}. Can you do better?`;
    const url = `${location.origin}/play/`;
    try {
      if (navigator.share) await navigator.share({ text, url });
      else await navigator.clipboard.writeText(`${text} ${url}`);
      setCopied(true);
    } catch {
      /* dismissed */
    }
  }

  const r = result?.reveal;
  const verdict = !result ? null
    : result.correct && !r?.ai?.correct ? { cls: "win", head: "You beat the AI", sub: "You found it and the agent didn't." }
    : result.correct ? { cls: "tie", head: "You matched the AI", sub: "You both named the root cause." }
    : r?.ai?.correct ? { cls: "lose", head: "The AI wins this one", sub: "The agent named the root cause and you missed it." }
    : { cls: "lose", head: "Nobody got this one", sub: "Neither you nor the agent named the root cause." };

  return (
    <>
      <section className="clues" aria-label="Clues">
        <div className="clue-tabs" role="tablist">
          {clues.map((c, i) => (
            <button key={c.label} role="tab" aria-selected={tab === i} className={tab === i ? "tab on" : "tab"} onClick={() => setTab(i)}>
              {c.label}
            </button>
          ))}
        </div>
        <pre className="clue-body" role="tabpanel">{clues[tab]?.text}</pre>
        <details className="topo">
          <summary>How the system fits together</summary>
          <p>{TOPOLOGY}</p>
        </details>
      </section>

      {!result ? (
        <section className="diagnose" aria-label="Your diagnosis">
          <h2>Your diagnosis</h2>
          <p className="muted small">Pick a component and what went wrong. Some incidents have two faults at once, so you can name a second cause.</p>
          {guesses.map((g, i) => (
            <CausePicker
              key={i}
              n={i}
              value={g}
              onChange={(v) => setGuesses((gs) => gs.map((x, j) => (j === i ? v : x)))}
              onRemove={i > 0 ? () => setGuesses((gs) => gs.slice(0, i)) : undefined}
            />
          ))}
          <div className="submit-bar">
            {guesses.length < 2 && (
              <button type="button" className="btn" onClick={() => setGuesses((gs) => [...gs, { component: "", category: "" }])}>+ Second cause</button>
            )}
            <button type="button" className="btn primary" disabled={!ready} onClick={submit}>
              {ready ? "Lock in my answer" : "Pick a cause first"}
            </button>
          </div>
        </section>
      ) : (
        <section className="reveal" ref={revealRef} aria-live="polite">
          <div className={`verdict-big ${verdict!.cls}`}>
            <b>{verdict!.head}</b>
            <span>{verdict!.sub} You took {elapsed(result.ms)}.</span>
          </div>

          <div className="vs">
            <div className="vs-card">
              <h3>You</h3>
              <p className={result.correct ? "pill ok" : "pill bad"}>{result.correct ? "right" : "wrong"}</p>
              <Causes causes={guesses} faults={r!.faults} />
            </div>
            <div className="vs-card">
              <h3>{r!.ai ? `${r!.ai.who} · ${r!.ai.model}` : "AI agent"}</h3>
              {r!.ai ? (
                <>
                  <p className={r!.ai.correct ? "pill ok" : "pill bad"}>{r!.ai.correct ? "right" : "wrong"}</p>
                  <Causes causes={r!.ai.causes} faults={r!.faults} />
                  <p className="small">{r!.ai.summary}</p>
                  <p className="muted small">{r!.ai.toolCalls} tool calls over logs, traces, metrics and deploys.</p>
                </>
              ) : (
                <p className="muted small">The agent has no recorded run for this incident.</p>
              )}
            </div>
            <div className="vs-card truth-card">
              <h3>What was really broken</h3>
              <ul className="vs-causes">
                {r!.faults.map((f) => (
                  <li key={f.title}>
                    <b>{f.title}</b>
                    <div><span className="chip">{f.culprit}</span> {catLabel(f.category)}{f.optional && <span className="muted small"> · hidden by the other fault, optional</span>}</div>
                  </li>
                ))}
              </ul>
              {r!.redHerring && <p className="muted small">Red herring: {r!.redHerring} landed just before, and had nothing to do with it.</p>}
            </div>
          </div>

          {r!.others.length > 0 && (
            <p className="others small">
              <span className="muted">Other investigators: </span>
              {r!.others.map((o) => (
                <span key={o.who} className={o.correct ? "pill ok" : "pill bad"}>{o.who} {o.correct ? "✓" : "✗"}</span>
              ))}
            </p>
          )}

          <div className="scoreline" aria-label="Running score">
            <div><b>{totals.you}/{totals.played}</b><span>you</span></div>
            <div><b>{totals.ai}/{totals.played}</b><span>the AI, same cases</span></div>
          </div>

          <div className="cta">
            <Link className="btn primary" href={`/play/${result.next}/`}>Next case →</Link>
            <Link className="btn" href={`/incidents/${r!.slug}/`}>Watch the AI investigate</Link>
            <button type="button" className="btn" onClick={share}>{copied ? "Copied" : "Share result"}</button>
          </div>
        </section>
      )}
    </>
  );
}
