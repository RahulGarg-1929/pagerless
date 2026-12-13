export default function How() {
  return (
    <article className="prose">
      <h1>How Pagerless works</h1>
      <p className="lead">Five parts: a payments system, a fault injector, read-only investigation tools, an agent, and a grader.</p>
      <ol>
        <li><b>The payments system.</b> Five TypeScript services (gateway, payments, ledger, a partner-bank simulator, notifier) on Postgres, Redis and Redpanda, all sending traces, metrics and logs through OpenTelemetry into Grafana's LGTM stack. A traffic generator plays a UPI app at lunchtime, including clients that retry with the same idempotency key.</li>
        <li><b>The fault injector.</b> 14 faults: a dropped index, a connection leak, a slow bank, a bad timeout config, a poison message, a memory leak, cache eviction, an idempotency bug, partner rate limiting, network latency, a deadlock, CPU throttling, clock skew and a retry storm, plus two-at-once incidents. Every incident has routine deploys in its history, and half also get a harmless deploy right before the fault as a red herring. The injector writes down the right answer and never shows it to the agent.</li>
        <li><b>Alerts and snapshots.</b> Prometheus-style alert rules open the incident. The lab then records logs, traces, metrics, deploys and container events around it, so every investigator sees identical evidence and this site can replay it.</li>
        <li><b>The tools.</b> 13 read-only tools served over MCP: alerts, service map, metrics, log search, error summary, slow operations, traces, deploys, config diffs and container events. Every result gets an id like r3.</li>
        <li><b>The agent.</b> A plain tool-use loop with a budget of 12 calls. It must answer in JSON: the root cause, quotes from tool results as evidence, and a proposed fix that a person approves.</li>
        <li><b>The grader.</b> Right means the right component and category for every injected fault. An answer is right with evidence when, on top of that, every quote is really in the result it cites and at least one is about the cause. A no-model triage script runs as a baseline.</li>
      </ol>
      <p>Source, setup and limitations are in the <a href="https://github.com/RahulGarg-1929/pagerless">README</a>.</p>
    </article>
  );
}
