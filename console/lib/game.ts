// Build-time data for "Beat the AI on-call": a case file per incident made
// only of what an on-call engineer would look at first, and the answers to
// reveal afterwards. Nothing here calls a model; it reads public/data.
import { featuredRun, getIndex, getRunRow, orderedRuns, runLabel, type Index, type IncidentListItem, type RunInfo } from "./data.ts";
import type { Reveal } from "./play.ts";

export { CATEGORIES, COMPONENTS, TOPOLOGY } from "./play.ts";

// The tool results shown as clues, in the order a person would open them.
// Each is a no-argument tool, so every investigator saw the same text.
const CLUES: { tool: string; label: string; maxLines: number }[] = [
  { tool: "error_summary", label: "Errors", maxLines: 14 },
  { tool: "slow_operations", label: "Slow operations", maxLines: 12 },
  { tool: "list_deploys", label: "Changes", maxLines: 20 },
  { tool: "container_events", label: "Containers", maxLines: 14 },
  { tool: "recent_logs", label: "Recent logs", maxLines: 30 },
];

export type Clue = { label: string; text: string };

/** Case numbers hide the fault name that incident ids carry: inc-017-deadlock → "017". */
export const caseNo = (id: string) => id.slice(4, 7);

export function caseIds(index: Index = getIndex()) {
  return index.incidents.map((i) => caseNo(i.id));
}

export function incidentForCase(no: string, index: Index = getIndex()): IncidentListItem | null {
  return index.incidents.find((i) => caseNo(i.id) === no) ?? null;
}

/** The AI the visitor plays against: agent v2 (the best agent) when it exists, else the featured run. */
export function opponent(index: Index = getIndex()): RunInfo | null {
  return index.runs.find((r) => r.agent === "agent-v2") ?? featuredRun(index);
}

function trim(text: string, maxLines: number) {
  // Drop the result id and the trace/span ids, which matter to tools, not to people reading on a phone.
  const lines = text.replace(/^\[r\d+\] ?/, "").replace(/ (span_id|trace_id)=[0-9a-f]+/g, "").split("\n");
  return lines.length > maxLines ? [...lines.slice(0, maxLines), `… ${lines.length - maxLines} more lines`].join("\n") : lines.join("\n");
}

export function getClues(id: string, index: Index = getIndex()): Clue[] {
  const found: Record<string, string> = {};
  for (const run of orderedRuns(index)) {
    const row = getRunRow(run.name, id);
    for (const s of row?.run.steps ?? []) {
      if (s.kind === "tool" && Object.keys(s.args).length === 0 && !(s.name in found)) found[s.name] = s.text;
    }
  }
  return CLUES.filter((c) => found[c.tool]).map((c) => ({ label: c.label, text: trim(found[c.tool], c.maxLines) }));
}

export function getReveal(item: IncidentListItem, index: Index = getIndex()): Reveal {
  const opp = opponent(index);
  const row = opp ? getRunRow(opp.name, item.id) : null;
  return {
    incident: item.id,
    slug: item.id.replace(/\+/g, "--"),
    faults: item.faults.map((f) => ({ title: f.title, culprit: f.culprit, accepted: f.accepted_components, category: f.category, optional: !!f.masked_by })),
    redHerring: item.red_herring ? `[${item.red_herring.service}] ${item.red_herring.version}: ${item.red_herring.summary}` : null,
    ai: opp && row
      ? {
          ...runLabel(opp),
          correct: row.grade.correct,
          summary: row.run.answer?.summary ?? row.run.error ?? "No usable answer",
          causes: (row.run.answer?.root_causes ?? []).map((c) => ({ component: c.component, category: c.category })),
          toolCalls: row.run.tool_calls,
        }
      : null,
    others: orderedRuns(index)
      .filter((r) => r.name !== opp?.name && item.runs[r.name])
      .map((r) => ({ who: runLabel(r).who, correct: item.runs[r.name].correct })),
  };
}
