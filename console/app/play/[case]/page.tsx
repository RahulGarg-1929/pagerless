import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Game } from "@/components/Game";
import { LineChart } from "@/components/LineChart";
import { clock, getIncident, getIndex, pct } from "@/lib/data";
import { caseIds, getClues, getReveal, incidentForCase } from "@/lib/game";
import { encodeReveal } from "@/lib/play";

export function generateStaticParams() {
  const ids = caseIds().map((c) => ({ case: c }));
  return ids.length ? ids : [{ case: "none" }];
}

export const dynamicParams = false;

export async function generateMetadata({ params }: { params: Promise<{ case: string }> }): Promise<Metadata> {
  const no = (await params).case;
  const item = incidentForCase(no);
  return { title: `Case ${no}: ${item?.alert.name ?? ""} · Beat the AI on-call` };
}

export default async function CasePage({ params }: { params: Promise<{ case: string }> }) {
  const no = (await params).case;
  const index = getIndex();
  const item = incidentForCase(no, index);
  const inc = item && getIncident(item.id);
  if (!item || !inc) notFound();
  const cases = caseIds(index);
  const a = inc.alert;
  const v = (x: number) => (a.unit === "ratio" ? pct(x) : `${Number(x.toFixed(2))}${a.unit === "s" ? " s" : ""}`);

  return (
    <>
      <p className="crumbs"><Link href="/play/">Beat the AI on-call</Link> / Case {no} of {cases.length}</p>
      <section className="alert-card" role="alert">
        <div className="sev">PAGE</div>
        <div>
          <h1>{a.name}</h1>
          <p>{a.summary}. Value <b>{v(a.value)}</b> against a threshold of {v(a.threshold)}, fired at {clock(a.fired_at)} UTC.</p>
        </div>
      </section>
      <section className="charts" aria-label="Key metrics">
        <LineChart title="Requests per second" series={inc.charts.requests_per_s?.series ?? []} alertTs={a.fired_at} start={inc.window.start} end={inc.window.end} unit="rps" />
        <LineChart title="Error ratio" series={inc.charts.error_ratio?.series ?? []} alertTs={a.fired_at} start={inc.window.start} end={inc.window.end} unit="ratio" />
        <LineChart title="p99 latency (s)" series={inc.charts.p99_latency_s?.series ?? []} alertTs={a.fired_at} start={inc.window.start} end={inc.window.end} unit="s" />
      </section>
      <Game key={no} caseNo={no} cases={cases} clues={getClues(item.id, index)} data={encodeReveal(getReveal(item, index))} />
    </>
  );
}
