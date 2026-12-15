import type { Metadata } from "next";
import { PlayStart } from "@/components/PlayStart";
import { getIndex, pct, runLabel } from "@/lib/data";
import { caseIds, opponent } from "@/lib/game";

const description = "Read the alert, logs and metrics from a real recorded outage, name the root cause, and see if you beat the AI on-call agent.";

export const metadata: Metadata = {
  title: "Can you beat the AI on-call? · Pagerless",
  description,
  openGraph: { title: "Can you beat the AI on-call?", description, images: ["/og.png"], type: "website" },
  twitter: { card: "summary_large_image", title: "Can you beat the AI on-call?", description, images: ["/og.png"] },
};

export default function Play() {
  const index = getIndex();
  const opp = opponent(index);
  const cases = caseIds(index);
  const two = index.incidents.filter((i) => i.faults.length > 1).length;
  return (
    <>
      <section className="hero">
        <p className="eyebrow">A game for on-call engineers</p>
        <h1>Can you beat the AI on-call?</h1>
        <p className="lead">
          You get paged. You see what the agent saw first: the alert, the metrics, the error summary, slow operations, recent changes and logs from a real recorded outage of a payments system.
          Name the root cause, then see the agent&apos;s answer and what was really broken.
        </p>
      </section>
      <PlayStart cases={cases} />
      {opp && (
        <section className="stats compact" aria-label="Your opponent">
          <div><b>{pct(opp.summary.accuracy)}</b><span>{runLabel(opp).who} ({runLabel(opp).model}) right on root cause</span></div>
          <div><b>{cases.length}</b><span>recorded cases, {two} with two faults</span></div>
          <div><b>{opp.summary.avg_tool_calls}</b><span>tool calls per case for the agent</span></div>
        </section>
      )}
      <section className="prose">
        <h2>How it is scored</h2>
        <p>The same rule grades you and the agent: name an accepted component and the right category for every fault that was injected. Half the cases have a harmless deploy right before the fault, as a red herring.</p>
      </section>
    </>
  );
}
