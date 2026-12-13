import type { Metadata } from "next";
import { Live } from "@/components/Live";

export const metadata: Metadata = { title: "Live mode · Pagerless" };

export default function LivePage() {
  return (
    <article>
      <h1>Live mode</h1>
      <p className="lead">
        Break the real lab on your own machine, watch the agent investigate step by step as it happens, then approve its fix and see whether the alerts clear.
      </p>
      <Live />
      <section className="prose">
        <h2>Running it</h2>
        <p>Live mode needs the lab (Docker) and runs only on your machine. This page connects to it at 127.0.0.1; nothing is sent anywhere else.</p>
        <pre>{`make up        # the payments system, Grafana and the alert rules
make live      # the live server on 127.0.0.1:8787 (set GEMINI_API_KEY for the agent)
make console   # this site on http://localhost:3001, then open Live`}</pre>
        <p>
          The agent still only proposes. Approve runs one action from a fixed list (roll back, revert config, restart, raise a limit, add an index) on
          our own services, never on the partner bank, and anything else is shown as needing a person. A wrong diagnosis gets a fix that doesn&apos;t clear
          the alert, and the page says so. Whatever happens, the lab is put back to normal at the end.
        </p>
      </section>
    </article>
  );
}
