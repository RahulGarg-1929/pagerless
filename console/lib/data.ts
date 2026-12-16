// Build-time data access. Everything comes from public/data, written by
// `pagerless export-console`. Pages read it with fs during `next build`.
import fs from "node:fs";
import path from "node:path";

const DATA = path.join(process.cwd(), "public", "data");

export type Fault = { fault: string; category: string; culprit: string; accepted_components: string[]; title: string; params: Record<string, unknown>; masked_by?: string; masked_note?: string };
export type Alert = { name: string; summary: string; value: number; threshold: number; unit: string; fired_at: number };
export type Deploy = { ts: number; service: string; kind: string; version: string; summary: string; config_before?: Record<string, unknown>; config_after?: Record<string, unknown> };
export type RunSummary = {
  incidents: number; accuracy: number; partial: number; evidence_closure: number; right_with_evidence?: number; quotes_real?: number; answered: number;
  avg_tool_calls: number; avg_input_tokens: number; avg_output_tokens: number; inr_per_incident: number; seconds_per_incident: number;
};
export type RunInfo = { name: string; agent: string; model: string | null; created: string; summary: RunSummary; incidents_total?: number; tried_all?: boolean };
export type IncidentListItem = {
  id: string; alert: Alert; faults: Fault[]; red_herring: Deploy | null;
  runs: Record<string, { correct: boolean; closure: boolean; causes: string[] }>;
};
export type Index = { runs: RunInfo[]; incidents: IncidentListItem[] };
export type Series = { label: string; points: [number, number | null][] };
export type IncidentDetail = {
  id: string; alert: Alert; faults: Fault[]; red_herring: Deploy | null; window: { start: number; end: number };
  charts: Record<string, { description: string; series: Series[] }>;
  deploys: Deploy[]; events: { ts: number; service: string; event: string; exit_code?: string }[];
  counts: { metrics?: number; logs: number; spans: number; traces: number };
};
export type Step = { kind: "tool" | "thought" | "final" | "error"; name: string; args: Record<string, unknown>; result_id: string; text: string; at_s: number };
export type Answer = {
  summary?: string;
  root_causes?: { component: string; category: string; explanation?: string }[];
  evidence?: { result: string; quote: string }[];
  confidence?: number;
  suggested_fix?: { action: string; target: string; description: string };
};
export type RunRow = {
  incident: string;
  truth: Fault[];
  grade: { correct: boolean; matched: number; faults: number; evidence_items: number; evidence_verified: number; evidence_closure: boolean };
  run: { answer: Answer | null; steps: Step[]; tool_calls: number; input_tokens: number; output_tokens: number; cost_inr: number; seconds: number; error: string };
};

function read<T>(...parts: string[]): T | null {
  const file = path.join(DATA, ...parts);
  if (!fs.existsSync(file)) return null;
  return JSON.parse(fs.readFileSync(file, "utf8")) as T;
}

export function getIndex(): Index {
  return read<Index>("index.json") ?? { runs: [], incidents: [] };
}

export function getIncident(id: string): IncidentDetail | null {
  return read<IncidentDetail>("incidents", `${id}.json`);
}

export function getRunRow(run: string, id: string): RunRow | null {
  return read<RunRow>("runs", run, `${id}.json`);
}

const AGENT_LABELS: Record<string, string> = {
  agent: "AI agent",
  "agent-v2": "AI agent v2",
  hybrid: "Hybrid: rules, then agent v2",
  "agent-no-map": "AI agent, no service map",
  "single-prompt": "Single prompt, no tools",
  triage: "Runbook script",
  "agent-v3": "AI agent v3 (residual check)",
  "hybrid-v3": "Hybrid v3: rules, then agent v3",
};

/** Human names for a run: "AI agent" and "gemini-2.5-flash-lite", or "Runbook script" and "no model". */
export function runLabel(r: RunInfo) {
  return { who: AGENT_LABELS[r.agent] ?? r.agent, model: r.model ? r.model.split(":").slice(1).join(":") : "no model" };
}

/** "71", "98 of 101; 3 timed out" for a finished run, or "40 of 71 so far" for one still going or stopped at a quota. */
export function runCount(r: RunInfo) {
  const total = r.incidents_total ?? r.summary.incidents;
  if (r.summary.incidents >= total) return `${total}`;
  return r.tried_all ? `${r.summary.incidents} of ${total}; ${total - r.summary.incidents} timed out` : `${r.summary.incidents} of ${total} so far`;
}

// Runs in display order: the full agent first, then other model runs by accuracy, the runbook script last.
export function orderedRuns(index: Index): RunInfo[] {
  const rank = (r: RunInfo) => (r.agent === "agent" ? 0 : r.agent === "triage" ? 2 : 1);
  return [...index.runs].sort((a, b) => rank(a) - rank(b) || b.summary.accuracy - a.summary.accuracy);
}

// The run to show first: the full agent if there is one, else the best model run, else the script.
export function featuredRun(index: Index): RunInfo | null {
  return orderedRuns(index)[0] ?? null;
}

export function baselineRun(index: Index): RunInfo | null {
  return index.runs.find((r) => r.agent === "triage") ?? null;
}

// Incident ids for two-fault incidents contain "+", which static hosts treat
// inconsistently in paths. URLs use a slug instead.
export const slug = (id: string) => id.replace(/\+/g, "--");
export const unslug = (s: string) => decodeURIComponent(s).replace(/--/g, "+");

export const pct = (x: number | undefined | null) => (x == null ? "-" : `${Math.round(x * 100)}%`);

export function clock(ts: number) {
  return new Date(ts * 1000).toISOString().slice(11, 19);
}

export function faultLabel(faults: Fault[]) {
  return faults.map((f) => f.title).join(" + ");
}
