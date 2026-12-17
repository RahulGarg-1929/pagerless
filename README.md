# Pagerless

**I break a UPI-style payments system in 14 realistic ways, then grade an AI on-call agent on whether it finds the cause and proves it.**

[See the results](results/README.md) · [How it works](#how-it-works) · [Where it fails](#limitations)

![The agent investigating a recorded outage in the Pagerless console: tool calls, then the root cause with every evidence quote checked](docs/replay.gif)

- **83% of 101 outages diagnosed with real evidence** on a free open-weights model (Gemma 4 31B, ₹0). The first version of the agent managed 54%.
- **The gains held on 30 outages recorded after the changes were made** (15 → 20 right), so they aren't tuned to the test set.
- **Two faults at once was the gap: every setup found only one.** A residual-symptom check now finds both in 6 of 13, and in 6 of 19 on [20 held-out outages](#two-fault-outages) it never saw. That is up from 0 and 1, but it's still the weakest spot.

The system is five TypeScript services with real telemetry. The agent investigates each outage the way an on-call engineer would, starting from only the alert and read-only tools (logs, traces, metrics, deploys). It has to name the root cause, quote the evidence, and propose a fix that a person approves. An eval harness replays every recorded incident and checks the answer against what was really broken, including whether every quote is really in the tool output it cites.

![Bar chart: AI agent v2 and the hybrid 83% right with evidence, single prompt 65%, agent without the service map 61%, first agent 54%, runbook script 31%](docs/results.svg)

**Built with** TypeScript, Node.js, Fastify, PostgreSQL, Redis, Redpanda (Kafka API), Docker Compose, OpenTelemetry, Grafana (Prometheus, Loki, Tempo), Toxiproxy, Python, the Model Context Protocol (MCP), Next.js, React and GitHub Actions. Every published result uses **Gemma 4 31B** through the Gemini API. The model client also supports Claude, OpenAI, Groq, OpenRouter, Cerebras, NVIDIA and Ollama, but those weren't used for the numbers here.

<!-- RESULTS:START -->
**Results on 101 recorded incidents** (full table and per-fault breakdown in [results/README.md](results/README.md)):

| Investigator | Model | Root cause right (95% CI) | Right, with evidence | Quotes real | Tool calls | ₹ per incident |
| --- | --- | --- | --- | --- | --- | --- |
| **AI agent v2 (category guide, quote self-check)** | gemma-4-31b-it | 83% (75–90) | 83% | 100% | 8.62 | 0.000 |
| **Hybrid: runbook rules first, agent v2 otherwise** | gemma-4-31b-it | 83% (75–90) | 83% | 100% | 7.04 | 0.000 |
| Single prompt, no tools (98 of 101; 3 timed out on every try) | gemma-4-31b-it | 69% (60–79) | 65% | 97% | 0.0 | 0.000 |
| AI agent, no service map | gemma-4-31b-it | 67% (58–76) | 61% | 96% | 8.78 | 0.000 |
| AI agent with MCP tools | gemma-4-31b-it | 64% (54–73) | 54% | 95% | 9.45 | 0.000 |
| Runbook script, no model | none | 31% (22–40) | 31% | 100% | 2.0 | 0.000 |
<!-- RESULTS:END -->

## Why this exists

Production incidents are where a lot of engineering time goes, and "AI SRE" agents that investigate them are one of the fastest-moving areas in developer tools. Published benchmarks show even strong models get the root cause wrong a good part of the time, and often can't back up the answers they get right. I wanted to measure that myself, on a system I understand end to end, with a grader that checks the evidence and not only the verdict.

## How it works

```mermaid
flowchart LR
  T[Traffic generator] --> G[gateway]
  G --> P[payments] --> B[bank simulator]
  P -->|via Toxiproxy| L[ledger]
  P --> K[(Redpanda)] --> N[notifier]
  G --> R[(Redis)]
  P --> DB[(Postgres)]
  L --> DB
  G & P & L & B & N -. OpenTelemetry .-> O[Grafana LGTM: logs, traces, metrics]
  F[Fault injector] -->|breaks| G & P & L & B & N & DB & R
  F --> GT[Ground truth]
  O --> S[Incident snapshot]
  S --> M[MCP server: 13 read-only tools]
  M <--> A[Investigation agent]
  A --> E[Eval harness]
  GT --> E
  A --> C[Incident console]
```

| Part | What it is | Where |
| --- | --- | --- |
| Payments system | Five TypeScript services (Fastify): **gateway** (auth, rate limits, merchant cache), **payments** (idempotency keys, bank calls with retries, ledger posting, events), **ledger** (double-entry bookkeeping, reconciliation), **bank** (partner-bank simulator), **notifier** (queue consumer). Postgres, Redis, Redpanda (Kafka API), Toxiproxy. | `services/`, `docker-compose.yml` |
| Telemetry | OpenTelemetry auto-instrumentation plus custom metrics and structured logs, into Grafana's LGTM container (Prometheus, Loki, Tempo). | `services/src/common.ts` |
| Traffic | About 25 payments a second from 5,000 simulated app users across 5 banks. 5% of requests are retried with the same idempotency key, like mobile clients on bad networks. | `lab/pagerless/traffic.py` |
| Faults | 14 faults switched on through flags, config deploys, the database, the network and container limits, plus two-at-once incidents. Every incident starts with routine deploys in its change history, and half also get a harmless deploy right before the fault as a red herring. | `lab/pagerless/faults.py` |
| Alerts and snapshots | Prometheus alert rules open each incident. The lab records logs, traces, metrics, deploys and container events around it, so every investigator sees identical evidence. | `lab/pagerless/telemetry.py`, `campaign.py` |
| Tools | 13 read-only tools over a snapshot, served over MCP. Every result gets an id like `r3`. | `lab/pagerless/tools.py`, `mcp_server.py` |
| Agent | A plain tool-use loop (no framework) with a 12-call budget. It ends with structured JSON: root cause, evidence quotes, confidence, and a proposed fix. Works with Gemini, Claude, OpenAI or any OpenAI-compatible endpoint. | `lab/pagerless/agent.py`, `llm.py` |
| Grader | Right component and category for every injected fault, and **evidence closure**: every quote must really be in the result it cites, and at least one must be about the cause. The headline number is "right, with evidence": both at once. | `lab/pagerless/evals.py` |
| Console | A static Next.js site that replays incidents and investigations, step by step, with each evidence quote checked. | `console/` |

### The faults

| Fault | What is broken | How it is injected |
| --- | --- | --- |
| missing_index | A migration drops the index the ledger's dedupe check uses; 1.5M rows get scanned per payment | `DROP INDEX` + migration entry in the deploy log |
| connection_leak | A payments release forgets to return some DB connections, so the pool runs dry | Defect switch + deploy v2.8.0 |
| bank_latency | One partner bank becomes several seconds slower | Bank simulator latency for one bank |
| bad_config | A config change sets the bank timeout to 60 to 120 ms | Config deploy with before/after values |
| poison_message | One malformed event blocks the notifier because dead-lettering is off | Defect switch + a bad message on the topic |
| memory_leak | The notifier keeps a buffer per message until it hits its 300 MB limit and is killed | Defect switch; Docker OOM-kills and restarts it |
| cache_eviction | Redis `maxmemory` is set below what it already uses; it evicts and rejects writes | `CONFIG SET maxmemory` |
| idempotency_bug | A release changes how idempotency keys are built, so client retries charge customers twice | Defect switch + deploy v2.9.0 |
| rate_limited | The partner bank starts rate limiting at 12 to 16 requests a second | Bank simulator returns 429 |
| network_latency | The network between payments and ledger gets 0.9 to 2.5 s slower | Toxiproxy latency toxic |
| deadlock | A new settlement sweep locks accounts in the opposite order to postings | Defect switch + deploy v1.12.0 |
| cpu_throttling | The gateway container gets 1.5 to 2% of a CPU | `docker update --cpus` |
| clock_skew | The gateway's clock drifts 10 to 15 minutes, so valid tokens look expired or from the future | Clock offset in the token check |
| retry_storm | A config change makes payments retry failed bank calls 8 to 12 times with no backoff. A short burst of bank errors then multiplies the load past the bank's capacity, and the overload outlasts the burst | Config deploy + a 10 to 15 s bank error burst; the bank simulator rejects work it has no capacity for |

The agent is told the list of categories and components to choose from, which keeps grading automatic. It is never told which fault was injected, when, or whether a nearby deploy matters.

### The tools the agent can use

`get_alert`, `service_map`, `list_metrics`, `query_metric`, `error_summary`, `search_logs`, `slow_operations`, `slowest_traces`, `failed_traces`, `get_trace`, `list_deploys`, `diff_config`, `container_events`. All are read-only and marked so in their MCP annotations. The agent can propose a rollback, restart or config revert, but nothing in the code path can run one; the console's Approve button is where a person would take over.

You can point any MCP client at an incident:

```bash
PAGERLESS_INCIDENT=inc-035-deadlock lab/.venv/bin/pagerless mcp
```

### Baselines

The agent is compared with three simpler investigators on the same snapshots:

| Investigator | What it does |
| --- | --- |
| `triage` | No model. A scripted runbook: an OOM-killed container means a memory leak; otherwise blame the service whose errors grew most and guess the category from keywords; otherwise follow the slowest traces down to the span with the most time of its own. |
| `single-prompt` | One model call with the alert and a fixed digest (errors, slow operations, deploys), no tools. |
| `agent-no-map` | The full agent without the `service_map` tool, to see how much the topology helps. |

## Run it

You need Python 3.11+ and [uv](https://docs.astral.sh/uv/) for the evals, plus Docker and Node.js 22 if you want to run the payments system or the console. Step-by-step setup for Windows, every common error and its fix, and Vercel deployment are in the [runbook](docs/RUNBOOK.md).

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh   # installs uv; open a new shell afterwards
make setup      # Python lab, services and console dependencies
make test       # about 230 unit and integration tests, no Docker needed
```

### Evaluate an agent (no Docker needed)

The recorded incidents are in the repository, so evals only need a model key. The default model is Google's open-weights **Gemma 4 31B**, which is free on a Google AI Studio key and has its own daily quota, separate from the Gemini models.

```bash
export GEMINI_API_KEY=...       # https://aistudio.google.com/apikey
make check-model                # two tiny requests: the key and network work, and the model calls tools
make eval                       # the agent on all 101 incidents, with live progress
make baselines                  # triage script, single prompt, agent without the service map
make report                     # results/README.md and the table at the top of this file
make console-data && make console   # http://localhost:3001
```

`make eval` prints every tool call as it happens, and caps its request rate to fit the model's free tier. The agent sends 5 to 13 requests per incident, about 47,000 input tokens in all (each request resends the conversation so far). On Gemma that's at most 6 requests a minute, paced to about 14,000 input tokens a minute (its limit is about 15,000). Gemma takes 20 to 90 seconds to answer and its free servers are often busy (HTTP 503, retried with backoff), so the eval runs 4 investigations side by side and a full run takes 6 to 8 hours; when the API rate-limits anyway, it waits the time the API asks for and says so. To try a few incidents first: `lab/.venv/bin/pagerless eval --limit 5`. If a daily quota runs out, the eval stops cleanly and the same command carries on the next day.

Other models, free and paid, with their limits are in the [runbook](docs/RUNBOOK.md#other-models). Paid models work the same way: `MODEL=anthropic:claude-haiku-4-5`, `MODEL=openai:gpt-4.1-mini`, `MODEL=gemini:gemini-2.5-flash`. Lift the rate cap with `lab/.venv/bin/pagerless eval --rpm 0 --workers 4`. Check `PRICES_USD_PER_MTOK` in `lab/pagerless/llm.py` against the provider's current pricing before quoting costs.

Investigate a single incident and see the full answer:

```bash
lab/.venv/bin/pagerless investigate inc-035-deadlock --model gemini:gemma-4-31b-it
```

### Run the lab and record incidents (optional)

```bash
make up         # the payments system + Grafana at http://localhost:3000
make record     # about 4 hours; leaves incidents/ with snapshots and ground truth
```

### Windows, and when something hangs

Everything runs inside WSL 2. Setup steps, and a table of every common error with its fix, are in the [runbook](docs/RUNBOOK.md#windows-wsl-2).

### Live mode: break the lab, approve the fix

The console's **Live** page drives the running lab on your machine. Press *Break something*: after 40 s of healthy traffic a fault is injected (a random one, unless you pick it), the alert fires, and you watch each tool call of the investigation (agent v2 by default) as it happens. The answer is graded against what was really broken. If the proposed fix is on the allow-list, *Approve* applies it and the page reports whether the alerts clear and how long recovery took; then the lab is put back to normal either way.

```bash
make up && make live            # live server on 127.0.0.1:8787 (GEMINI_API_KEY for the agent; the triage script needs no key)
make console                    # http://localhost:3001/live/
```

The agent never gets a write tool. Approve runs one of five actions (roll back, revert config, restart, raise a CPU or memory limit, add the index) on our own services and Redis, never on the partner bank; "contact the partner" or "fix the code" is shown as needing a person. A rollback undoes the service's flags, config and version and redeploys it, the way a real one would, so a wrong diagnosis gets a fix that doesn't clear the alert. The server listens on 127.0.0.1 and accepts requests only from pages on localhost. Code: `lab/pagerless/live.py`, `remediate.py`, `console/components/Live.tsx`.

### Deploy the console

The console is a static export. On Vercel: import the repository, set the root directory to `console`, and deploy (no environment variables). After an eval, `make finish`, commit and push; Vercel redeploys with the new results. Details in the [runbook](docs/RUNBOOK.md#deploy-the-console-on-vercel-free).

## Design decisions

- **Snapshots for evals, live mode for the demo.** Agents are graded on recorded snapshots, so every model sees identical evidence, re-runs cost only tokens, and the public demo needs no servers. Live mode investigates the running lab the same way, but its results aren't repeatable, so they never go into the eval numbers. The research benchmark [Cloud-OpsBench](https://arxiv.org/abs/2603.00468) takes the same approach.
- **Evidence closure, not only accuracy.** A right answer with invented evidence is a lucky guess. The grader checks every quote against the tool result it cites.
- **Read-only by construction.** The tools can't change anything, and fixes are proposals. This is the "excessive agency" risk from the OWASP Top 10 for LLM applications, designed out rather than prompted away.
- **No agent framework.** The loop is about 150 lines, so every token, tool call and budget decision is visible and testable.
- **Red herrings.** Half the incidents include an unrelated deploy nearby, because "blame the latest deploy" is the first heuristic any investigator reaches for.
- **Real faults where possible.** The dropped index, the deadlock, the OOM kill, the network latency, the CPU limit and the Redis memory limit are real mechanisms in real software, not simulated log lines. Some faults use defect switches in the code (a leak, a key-format bug) because that is how such bugs behave once deployed.

## How it's tested

| Layer | What the tests check |
| --- | --- |
| Recorded incidents | All 101 are well formed: the alert fires after the fault and was not already firing, lab resets don't leak in, red herrings never land on the culprit, every tool works on every incident, and every fault left evidence some tool can find (or is marked as hidden by the other fault, in 5 two-fault incidents). |
| Grader | Right and wrong answers, accepted alternative components, invented quotes, quotes cited from the wrong result, symptom-only evidence, two-fault incidents, faults hidden by another fault. |
| Agent and model clients | Request payloads for Gemini, Claude, OpenAI and Ollama; Gemini thought signatures; rate limits, daily quotas, timeouts and retries against mocked HTTP; a run that stops on quota resumes where it left off. |
| MCP server | A real MCP client lists the read-only tools and calls them in the same process. |
| Telemetry capture | Parsing of Prometheus, Loki and Tempo responses, NaN and Inf values, alert thresholds. |
| Report, export, CLI | Results files to the results table, the README block and the console data, in a temp folder; partial runs and runs that never reached an incident. |
| Services (TypeScript) | Bank status handling, retry backoff, idempotency keys, token checks, live config reloads, and the HTTP client against a local server, including timeouts. |
| Console | Data helpers, the exported data's consistency, every page rendered in headless Chromium with no errors and no broken links, and the Live page's whole flow (connect, break, stream, approve, recovered) against a stand-in server. |
| Live mode | The server's event stream, approve and cancel against a fake lab and a scripted model; the fix allow-list; that only localhost pages may call it; that the lab is reset whatever happens. |
| Live lab | `make e2e` starts traffic, injects a fault, waits for the alert, records the incident, checks the runbook script solves it, and checks the system recovers. Runs in CI on demand and weekly. |

`make test` runs everything except the live lab in a few seconds. If a truth file changes, `make finish` regrades stored results from the tool output saved in each run, so no model calls are repeated.

## Improvement round

The first agent got 64% of root causes right, and only 54% with evidence. Most misses named the right service but the wrong kind of fault (a missing index called a code defect, CPU throttling called a code defect, a memory leak called slow dependency). Two changes, chosen by looking only at the odd-numbered "dev" incidents:

- **Agent v2** adds a short guide to telling the fault categories apart, and a self-check: before answering, every quote is checked against the tool result it cites, and the model gets one turn to repair any that aren't there.
- **Hybrid** runs three runbook rules first that were never wrong on dev (clock skew, out-of-memory, network latency), and calls agent v2 only when none of them fires. The model was needed on 75% of incidents.

| | dev (36) | test (35) | new (30, recorded after the changes) | all 101, with evidence |
| --- | --- | --- | --- | --- |
| AI agent | 28 | 22 | 15 | 54% |
| AI agent v2 | 33 | 31 | 20 | 83% |
| Hybrid | 33 | 31 | 20 | 83% |

The gain holds on incidents the changes were not tuned on: +9 on test and +5 on the new set. Every quote v2 and hybrid gave was real. Hybrid matches v2's accuracy with about a fifth fewer tool calls and input tokens.

## Two-fault outages

Every investigator used to stop after the louder fault, so none found both faults in a two-fault outage. Agent v3 keeps v2's prompt word for word and adds one check before it answers. A no-model step ([`residual.py`](lab/pagerless/residual.py)) lists the outage's symptoms from the telemetry: OOM kills, error patterns that took off, operations that slowed down, and metrics such as consumer lag. It removes the symptoms the named cause explains, meaning those in its own service and slowness in the services that call it. If anything is left, the agent is shown the leftovers and gets 5 more tool calls to look into them.

To keep the test fair, I recorded a **held-out set** of 20 more two-fault outages on 10 fault pairs that never appear in the main set, after the check was written (`incidents/heldout/`). In one of them the memory leak is masked, so 19 count for "both found".

| Investigator | Both faults found, main (13) | Both faults found, held-out (19) | Root cause right, held-out (20) |
| --- | --- | --- | --- |
| **Agent v3** (v2 + residual check) | **6** | **6** | **35%** |
| Hybrid v3 (runbook rules only when they explain every symptom) | not run | 6 | 35% |
| Agent v2 | 0 | 1 | 10% |
| Single prompt | 0 | 0 | 6% (17 scored; 3 failed on provider timeouts and 429s) |
| Runbook script | 0 | 0 | 5% |

Given one real cause, the check points at the missed fault in 25 of 26 cases on the main set, where it was tuned, and in 37 of 38 on the held-out set, so the check itself generalises. The bottleneck is now the model. It usually looks again when prompted, then keeps its single answer. Agent v3 has not been run on the 88 single-fault outages yet. Offline, the check fires on only 3 of agent v2's 83 single-fault answers there, so little should change. The full table is in [results/README.md](results/README.md#two-fault-incidents).

## Limitations

- The system is small (five services) and the faults are ones I designed, so the agent is investigating a world its author knows. Real incidents are messier.
- Categories come from a fixed list given to the agent. That makes grading automatic, but it is easier than open-ended diagnosis.
- Each fault has been recorded a handful of times. Per-fault accuracy has wide error bars; treat differences of one or two incidents as noise.
- Evidence closure checks that quotes are real and touch the cause; it does not prove the reasoning between them is sound.
- In 5 of the 18 two-fault incidents, one fault stopped requests before they reached the other fault's service, so the second fault left no trace (for example, the deadlock never happened because no request reached the ledger). The truth files mark these as `masked_by`, and the grader doesn't require them.
- Two-fault outages are still the weakest spot. Even with the residual check, agent v3 finds both faults in only 6 of 13 (main) and 6 of 19 (held-out). See [Two-fault outages](#two-fault-outages).
- The model runs used Gemma 4 31B on a free API key, so one model and no repeat runs. Three single-prompt incidents timed out on every attempt and are left out of its score.
- The traffic generator, the bank and the notifier's receipts are simulated. No real money moves anywhere.

## Repository layout

```
services/   the five TypeScript services, Dockerfile, database schema
lab/        Python: traffic, faults, telemetry capture, tools, MCP server, agent, evals, tests
incidents/  recorded incidents: snapshot.json.gz (what the agent can see) and truth.json (what it can't)
results/    eval runs as JSON, and results/README.md
console/    the static incident console (Next.js)
```

## Licence

MIT
