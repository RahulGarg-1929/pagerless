// Unit tests for the console's data helpers, plus checks that the exported
// data in public/data is complete and consistent. Run: npm test
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { test } from "node:test";

import { baselineRun, clock, faultLabel, featuredRun, getIncident, getIndex, getRunRow, orderedRuns, pct, runCount, runLabel, slug, unslug } from "../lib/data.ts";

const summary = (accuracy, incidents = 71) => ({ incidents, accuracy, partial: 0, evidence_closure: 0, answered: 1, avg_tool_calls: 0, avg_input_tokens: 0, avg_output_tokens: 0, inr_per_incident: 0, seconds_per_incident: 0 });
const run = (name, agent, model, accuracy, incidents, total) => ({ name, agent, model, created: "", summary: summary(accuracy, incidents), incidents_total: total });

test("slug and unslug round trip, including two-fault ids", () => {
  for (const id of ["inc-001-missing_index", "inc-061-deadlock+clock_skew", "inc-070-a+b+c"]) {
    assert.ok(!slug(id).includes("+"));
    assert.equal(unslug(slug(id)), id);
  }
  assert.equal(unslug("inc-061-deadlock%2Bclock_skew"), "inc-061-deadlock+clock_skew");
});

test("runLabel gives human names", () => {
  assert.deepEqual(runLabel(run("a", "agent", "gemini:gemini-2.5-flash-lite", 0)), { who: "AI agent", model: "gemini-2.5-flash-lite" });
  assert.deepEqual(runLabel(run("t", "triage", null, 0)), { who: "Runbook script", model: "no model" });
  assert.deepEqual(runLabel(run("o", "agent", "ollama:qwen3:8b", 0)), { who: "AI agent", model: "qwen3:8b" });
  assert.equal(runLabel(run("x", "custom", "m:x", 0)).who, "custom");
});

test("runCount shows partial runs", () => {
  assert.equal(runCount(run("a", "agent", "m:x", 0, 71, 71)), "71");
  assert.equal(runCount(run("a", "agent", "m:x", 0, 40, 71)), "40 of 71 so far");
  assert.equal(runCount(run("a", "agent", "m:x", 0, 71)), "71");
  assert.equal(runCount({ ...run("s", "single-prompt", "m:x", 0, 98, 101), tried_all: true }), "98 of 101; 3 timed out");
});

test("orderedRuns puts the agent first and the script last", () => {
  const index = { incidents: [], runs: [run("t", "triage", null, 0.9), run("s", "single-prompt", "m:x", 0.4), run("n", "agent-no-map", "m:x", 0.6), run("a", "agent", "m:x", 0.5)] };
  assert.deepEqual(orderedRuns(index).map((r) => r.name), ["a", "n", "s", "t"]);
  assert.equal(featuredRun(index).name, "a");
  assert.equal(baselineRun(index).name, "t");
  assert.equal(featuredRun({ runs: [], incidents: [] }), null);
  assert.equal(index.runs[0].name, "t", "sorting must not change the input");
});

test("formatting helpers", () => {
  assert.equal(pct(0.282), "28%");
  assert.equal(pct(undefined), "-");
  assert.equal(pct(0), "0%");
  assert.equal(clock(1796890809.5), "08:20:09");
  assert.equal(faultLabel([{ title: "A" }, { title: "B" }]), "A + B");
});

// ---- the exported data itself ------------------------------------------------

const index = getIndex();
const hasData = index.incidents.length > 0;

test("every incident in the index has a detail file", { skip: !hasData }, () => {
  for (const i of index.incidents) {
    const d = getIncident(i.id);
    assert.ok(d, i.id);
    assert.equal(d.alert.name, i.alert.name);
    assert.ok(d.window.start < d.alert.fired_at && d.alert.fired_at < d.window.end, i.id);
    assert.ok(Object.keys(d.charts).length === 3, i.id);
  }
});

test("every run result the index points to exists and agrees", { skip: !hasData }, () => {
  for (const i of index.incidents) {
    for (const [name, r] of Object.entries(i.runs)) {
      const row = getRunRow(name, i.id);
      assert.ok(row, `${name}/${i.id}`);
      assert.equal(row.grade.correct, r.correct);
      assert.equal(row.grade.evidence_closure, r.closure);
    }
  }
  for (const r of index.runs) {
    const files = fs.readdirSync(path.join("public", "data", "runs", r.name));
    assert.equal(files.length, r.summary.incidents, r.name);
    assert.ok(r.summary.incidents <= (r.incidents_total ?? r.summary.incidents));
  }
});

test("headline numbers match the rows", { skip: !hasData }, () => {
  for (const r of index.runs) {
    const right = index.incidents.filter((i) => i.runs[r.name]?.correct).length;
    assert.equal(Math.round((right / r.summary.incidents) * 1000) / 1000, r.summary.accuracy, r.name);
  }
});

test("game: grading matches the eval rule, and case files don't leak the answer", async () => {
  const { gradeGuess, encodeReveal, decodeReveal } = await import("../lib/play.ts");
  const { caseIds, getClues, getReveal, incidentForCase } = await import("../lib/game.ts");
  const two = [
    { title: "a", culprit: "bank", accepted: ["bank"], category: "dependency_latency", optional: false },
    { title: "b", culprit: "notifier", accepted: ["notifier"], category: "memory_leak", optional: false },
  ];
  assert.equal(gradeGuess([{ component: "bank", category: "dependency_latency" }], two).correct, false);
  assert.equal(gradeGuess([{ component: "bank", category: "dependency_latency" }, { component: "notifier", category: "memory_leak" }], two).correct, true);
  assert.equal(gradeGuess([{ component: "bank", category: "dependency_latency" }], [two[0], { ...two[1], optional: true }]).correct, true);
  assert.equal(gradeGuess([{ component: "payments", category: "dependency_latency" }], [two[0]]).correct, false);

  const cases = caseIds();
  assert.equal(new Set(cases).size, cases.length, "case numbers are unique");
  for (const no of cases) {
    const item = incidentForCase(no);
    assert.ok(item, no);
    assert.ok(!no.includes(item.faults[0].fault), "case number hides the fault");
    assert.ok(getClues(item.id).length >= 3, `${no} has clues`);
    const r = getReveal(item);
    assert.deepEqual(decodeReveal(encodeReveal(r)), r);
  }
});
