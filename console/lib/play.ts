// Shared by the build and the browser for "Beat the AI on-call": the answer
// space, the grading rule and the shape of a revealed case. No Node imports.

/** The answer space the agent chooses from (lab/pagerless/faults.py CATEGORIES), in plain words. */
export const CATEGORIES: { id: string; label: string; hint: string }[] = [
  { id: "missing_index", label: "Missing index", hint: "A query lost its index and scans the whole table" },
  { id: "connection_leak", label: "Connection leak", hint: "Code never returns DB connections, so the pool runs dry" },
  { id: "dependency_latency", label: "Slow dependency", hint: "A downstream dependency became slow" },
  { id: "bad_config", label: "Bad config", hint: "A configuration change set a wrong value" },
  { id: "retry_storm", label: "Retry storm", hint: "Retries without backoff pile load on a struggling dependency" },
  { id: "poison_message", label: "Poison message", hint: "One malformed queue message blocks a consumer" },
  { id: "memory_leak", label: "Memory leak", hint: "A process keeps memory until it is killed and restarts" },
  { id: "cache_eviction", label: "Cache eviction", hint: "The cache ran out of memory and rejects writes" },
  { id: "code_defect", label: "Code defect", hint: "A code change introduced a logic bug" },
  { id: "rate_limited", label: "Rate limited", hint: "A third party rejects requests over its rate limit" },
  { id: "network_latency", label: "Network latency", hint: "The network between two services became slow" },
  { id: "deadlock", label: "Deadlock", hint: "Transactions lock rows in conflicting orders" },
  { id: "cpu_throttling", label: "CPU throttling", hint: "A container is starved of CPU" },
  { id: "clock_skew", label: "Clock skew", hint: "A server clock is wrong, breaking time checks" },
];

export const COMPONENTS = ["gateway", "payments", "ledger", "bank", "notifier", "postgres", "redis", "redpanda", "network"];

export const TOPOLOGY =
  "client → gateway → payments → bank (partner bank). payments → ledger goes through a network proxy. payments publishes events to redpanda, and notifier consumes them. gateway caches merchants in redis. payments and ledger use postgres.";

export type Reveal = {
  incident: string;
  slug: string;
  faults: { title: string; culprit: string; accepted: string[]; category: string; optional: boolean }[];
  redHerring: string | null;
  ai: { who: string; model: string; correct: boolean; summary: string; causes: { component: string; category: string }[]; toolCalls: number } | null;
  others: { who: string; correct: boolean }[];
};

/** Same rule as lab/pagerless/evals.py grade(): every required fault named, and not too many guesses. */
export function gradeGuess(guess: { component: string; category: string }[], faults: Reveal["faults"]) {
  const hit = faults.filter((f) => guess.some((g) => g.category === f.category && f.accepted.includes(g.component)));
  const correct = faults.filter((f) => !f.optional).every((f) => hit.includes(f)) && guess.length <= faults.length + 1;
  return { correct, matched: hit.length };
}

/** Case answers ride in the page lightly encoded, so view-source doesn't spoil the case at a glance. */
export function encodeReveal(r: Reveal) {
  const s = JSON.stringify(r);
  return typeof Buffer !== "undefined" ? Buffer.from(s, "utf8").toString("base64") : btoa(unescape(encodeURIComponent(s)));
}

export function decodeReveal(s: string): Reveal {
  return JSON.parse(decodeURIComponent(escape(atob(s))));
}
