"use client";
// The /play landing: start a random unplayed case, and see your running score
// against the AI, kept in this browser only.
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { loadScore, nextCase, tally } from "./Game";

type Score = ReturnType<typeof loadScore>;

export function PlayStart({ cases }: { cases: string[] }) {
  const router = useRouter();
  const [score, setScore] = useState<Score | null>(null);
  useEffect(() => setScore(loadScore()), []);
  const t = score ? tally(score) : null;

  function reset() {
    try {
      localStorage.removeItem("pagerless-play-v1");
    } catch {
      /* nothing kept */
    }
    setScore({});
  }

  return (
    <>
      <p className="cta">
        <button type="button" className="btn primary big" onClick={() => router.push(`/play/${nextCase(cases, score ?? {})}/`)}>
          {t?.played ? "Play another case" : "Start a random case"}
        </button>
        <Link className="btn" href={`/play/${cases[0]}/`}>Start at case {cases[0]}</Link>
      </p>
      {t && t.played > 0 && (
        <section className="mine" aria-label="Your cases">
          <div className="scoreline">
            <div><b>{t.you}/{t.played}</b><span>you</span></div>
            <div><b>{t.ai}/{t.played}</b><span>the AI, same cases</span></div>
          </div>
          <div className="case-grid">
            {cases.map((c) => {
              const s = score![c];
              const cls = !s ? "" : s.you && !s.ai ? "win" : s.you ? "tie" : "lose";
              return (
                <Link key={c} href={`/play/${c}/`} className={`case ${cls}`} title={s ? `You ${s.you ? "right" : "wrong"}, AI ${s.ai ? "right" : "wrong"}` : "Not played"}>
                  {c}
                </Link>
              );
            })}
          </div>
          <p className="muted small">Green: you beat the AI. Teal: you both got it. Red: you missed it. Kept in this browser only. <button type="button" className="linkish" onClick={reset}>Reset my score</button></p>
        </section>
      )}
    </>
  );
}
