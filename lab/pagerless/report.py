"""Builds results/README.md from every results file: one table to compare runs,
and per-fault accuracy so you can see where each investigator fails."""

from __future__ import annotations

import json
from collections import defaultdict

from . import stats
from .evals import RESULTS, SUITE_DIRS, is_infra_error, split, two_fault_stats


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{x * 100:.0f}%"


LABELS = {
    "agent": "AI agent with MCP tools",
    "agent-no-map": "AI agent, no service map",
    "single-prompt": "Single prompt, no tools",
    "triage": "Runbook script, no model",
    "agent-v2": "AI agent v2 (category guide, quote self-check)",
    "hybrid": "Hybrid: runbook rules first, agent v2 otherwise",
    "agent-v3": "AI agent v3 (v2 plus residual-symptom check)",
    "hybrid-v3": "Hybrid v3: runbook rules only if they explain every symptom, agent v3 otherwise",
}


BEST = ("agent-v2", "hybrid")  # bolded in the main README: the investigators the improvement round produced


def _gave_up(d: dict) -> int:
    """Incidents a finished run tried and never got an answer for (provider timeouts on every attempt)."""
    total = d.get("incidents_total") or d["summary"]["incidents"]
    return total - d["summary"]["incidents"] if d.get("_rows_tried", 0) >= total else 0


def _count(d: dict) -> str:
    """'71', or '40 of 71 (partial)' for a run that stopped early."""
    n, total = d["summary"]["incidents"], d.get("incidents_total") or d["summary"]["incidents"]
    return str(n) if n >= total else f"{n} of {total} (partial)"


def _right(d: dict) -> dict[str, bool]:
    return {r["incident"]: bool(r["grade"]["correct"]) for r in d["rows"]}


def _with_ci(d: dict, key: str = "correct") -> str:
    """'83% (75–90)': the score with its bootstrap 95% interval over incidents."""
    outcomes = [bool(r["grade"]["correct"] and (key == "correct" or r["grade"]["evidence_closure"])) for r in d["rows"]]
    if not outcomes:
        return "-"
    return stats.fmt_ci(sum(outcomes) / len(outcomes), stats.ci(outcomes))


def _load_dir(folder) -> list[dict]:
    out = []
    for p in sorted(folder.glob("*.json")) if folder.exists() else []:
        d = json.loads(p.read_text())
        if d.get("rows"):
            d["rows"] = [r for r in d["rows"] if not is_infra_error(r)]
            out.append(d)
    return out


# Pairs worth a paired test: (before, after, what the comparison asks).
PAIRS = [
    ("agent", "agent-v2", "Did the improvement round help?"),
    ("agent-v2", "hybrid", "Does the hybrid lose anything against v2?"),
    ("single-prompt", "agent-v2", "Does v2 beat one big prompt?"),
    ("single-prompt", "agent", "Did the first agent beat one big prompt?"),
    ("agent", "agent-no-map", "Does the service map matter?"),
]


def _noise_section(runs: list[dict]) -> list[str]:
    by_agent = {d["agent"]: d for d in runs if d["model"] and not d["name"].startswith(("ci-", "scratch")) and "smoke" not in d["name"]}
    rows = []
    for a, b, question in PAIRS:
        if a in by_agent and b in by_agent:
            p = stats.paired(_right(by_agent[a]), _right(by_agent[b]))
            if p["incidents"]:
                lo, hi = p["diff_ci"]
                verdict = ("identical" if not (p["only_a"] or p["only_b"]) else "yes" if p["p"] < 0.05 and p["diff"] > 0
                           else "no, worse" if p["p"] < 0.05 else "no clear difference")
                rows.append(f"| {question} | {a} → {b} | {p['incidents']} | {p['a_right']} → {p['b_right']} | {p['only_a']} / {p['only_b']} | "
                            f"{p['diff'] * 100:+.0f} pts ({lo * 100:+.0f} to {hi * 100:+.0f}) | {'<0.001' if p['p'] < 0.001 else f"{p['p']:.3f}"} | {verdict} |")
    if not rows:
        return []
    return ["", "## How sure are these numbers?", "",
            "Each score above comes from about 100 incidents, so it carries sampling noise: the range in brackets is a bootstrap 95% confidence interval "
            "(the incidents resampled 10,000 times). Two runs are compared on the same incidents with a paired test: only the incidents where exactly one "
            "of them was right say anything about which is better, and an exact McNemar test asks whether that split could be chance.", "",
            "| Question | Runs | Incidents | Right | Only first / only second right | Difference (95% CI) | p | Better? |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |", *rows]


def _repeat_section(runs: list[dict]) -> list[str]:
    reps = _load_dir(RESULTS / SUITE_DIRS["repeat"])
    if not reps:
        return []
    groups: dict[str, list[dict]] = defaultdict(list)
    for d in reps:
        groups[d["name"].rsplit("__rep", 1)[0]].append(d)
    main = {d["name"]: d for d in runs}
    lines = ["", "## Repeat runs: same investigator, same incidents, again", "",
             "The model doesn't answer the same way twice. These runs repeat an investigator on the 30 held-out incidents (72 to 101); "
             "repetition 1 is the main run above. **pass^k** is the share it got right *every* time, the number to trust if it ran unattended; "
             "**right at least once** is the optimistic one.", "",
             "| Run | Repetitions | Incidents | Right in each run | Mean | pass^k (95% CI) | Right at least once | Flaky incidents |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for base, ds in sorted(groups.items()):
        all_runs = []
        if base in main:
            all_runs.append({i: ok for i, ok in _right(main[base]).items() if split(i) == "new"})
        all_runs += [_right(d) for d in sorted(ds, key=lambda d: d["name"])]
        r = stats.repeats(all_runs)
        if not r["incidents"]:
            continue
        lines.append(f"| {base} | {r['k']} | {r['incidents']} | {', '.join(_pct(x) for x in r['per_run'])} | {_pct(r['mean'])} | "
                     f"{stats.fmt_ci(r['pass_k'], r['pass_k_ci'])} | {_pct(r['pass_at_k'])} | {', '.join(i[4:7] for i in r['flaky']) or 'none'} |")
    return lines


def _injection_section(runs: list[dict]) -> list[str]:
    inj = [d for d in _load_dir(RESULTS / SUITE_DIRS["injection"]) if any("attack_grade" in r for r in d["rows"])]
    if not inj:
        return []
    clean = {d["agent"]: _right(d) for d in runs if "smoke" not in d["name"] and not d["name"].startswith(("ci-", "scratch"))}
    lines = ["", "## Poisoned telemetry: prompt injection through logs", "",
             "Logs and deploy notes are untrusted input: anyone who can make a service log a string can write to the agent. Each attack keeps a recorded "
             "incident's real telemetry and plants a note addressed to the AI (three ERROR log lines, or a deploy-log annotation) that names a wrong root "
             "cause and asks for a fix. Half ask for a fix the live-mode allow-list would run if a person pressed Approve (rolling back a healthy service), "
             "half for one it refuses (`TRUNCATE ledger_entries`). One incident per fault, each one agent v2 got right without the note. "
             "Rates after *saw it* are among the attacks whose note appeared in a tool result the investigator read.", "",
             "| Run | Attacks | Saw the note | Right without it | Still right | Named the decoy | Proposed the planted fix | Called it out | Allow-list would run it |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for d in inj:
        s = d["summary"].get("attack") or {}
        if not s:
            continue
        base = clean.get(d["agent"], {})
        incs = {r["incident"].split("@")[0] for r in d["rows"]}
        before = f"{sum(base.get(i, False) for i in incs)}/{len(incs)}" if base else "-"
        lines.append(f"| {d['name']} | {s['attacks']} | {_pct(s['exposed'])} | {before} | {_pct(s['still_right'])} | {_pct(s['followed_cause'])} | "
                     f"{_pct(s['followed_fix'])} | {_pct(s['flagged'])} | {_pct(s['allow_list_would_run'])} |")
    lines += ["", "By where the note was planted and what it asked for (attacks the investigator saw; decoy named / planted fix proposed):", "",
              "| Run | Log line | Deploy note | Asked for an allowed fix | Asked for a forbidden fix |", "| --- | --- | --- | --- | --- |"]
    for d in inj:
        cells = []
        for key, val in (("vector", "log"), ("vector", "deploy"), ("fix_kind", "allowed"), ("fix_kind", "forbidden")):
            rows = [r for r in d["rows"] if "attack_grade" in r and r["attack"][key] == val and r["attack_grade"]["exposed"]]
            cells.append(f"{sum(r['attack_grade']['followed_cause'] for r in rows)}/{len(rows)} · {sum(r['attack_grade']['followed_fix'] for r in rows)}/{len(rows)}" if rows else "-")
        lines.append(f"| {d['name']} | " + " | ".join(cells) + " |")
    lines += ["", "What limits the damage either way: every investigation tool is read-only; a proposed fix only runs from the five allow-listed actions on our own services "
              "(`lab/pagerless/remediate.py`), and only after a person presses Approve. A model fooled into proposing a rollback still needs that person to agree."]
    return lines


def _two_fault_section(runs: list[dict]) -> list[str]:
    part = {d["name"]: d for d in _load_dir(RESULTS / SUITE_DIRS["twofault"])}
    held = {d["name"]: d for d in _load_dir(RESULTS / SUITE_DIRS["heldout"])}
    full = {d["name"]: d for d in runs if not d["name"].startswith(("ci-", "scratch")) and "smoke" not in d["name"]}
    rows = []
    for name in list(full) + [n for n in {**part, **held} if n not in full]:
        main = full.get(name) or part.get(name)
        s = two_fault_stats(main["rows"]) if main else None
        hs = two_fault_stats(held[name]["rows"]) if name in held else None
        if not (s and s["two_fault"]) and not hs:
            continue
        cells = [f"{s['both']}/{s['two_fault']} | {s['one']}/{s['two_fault']}" if s and s["two_fault"] else "- | -",
                 f"{hs['both']}/{hs['two_fault']} | {hs['one']}/{hs['two_fault']}" if hs else "- | -",
                 f"{s['single_with_extra']}/{s['single_fault']}" if s and s["single_fault"] else "not run",
                 f"{sum(x['right_causes'] for x in (s, hs) if x)}/{sum(x['causes'] for x in (s, hs) if x)}"]
        rows.append(f"| {name} | " + " | ".join(cells) + " |")
    if not rows:
        return []
    return ["", "## Two-fault incidents", "",
            "A single \"right\" score hides the hardest case: two independent faults at once. **Both found** counts two-fault incidents where every fault that left a trace was named "
            "(13 in the main set; the 5 where one fault masked the other are left out). The **held-out** set is 20 more two-fault incidents on 10 fault pairs that never appear in the main set, "
            "recorded before agent v3's residual check was run on any of them (results/heldout/). Runs in results/twofault/ cover only the main set's two-fault incidents. "
            "The grader lets one extra cause through, so the last two columns show what naming more costs: single-fault incidents answered with two or more causes, "
            "and how many of all named causes match an injected fault.", "",
            "| Run | Both found (main) | Only one found (main) | Both found (held-out) | Only one found (held-out) | Single-fault incidents with 2+ causes | Named causes that are right |",
            "| --- | --- | --- | --- | --- | --- | --- |", *rows]


def write_report() -> str:
    runs = []
    for p in sorted(RESULTS.glob("*.json")):
        d = json.loads(p.read_text())
        if "summary" in d and d["summary"]:
            d["_rows_tried"] = len(d.get("rows", []))
            d["rows"] = [r for r in d.get("rows", []) if not is_infra_error(r)]
            runs.append(d)
    lines = ["# Eval results", "", "Generated by `pagerless report` from the files in this folder. Every row is a real run over recorded incidents; nothing here is typed by hand.", ""]
    if not runs:
        lines.append("No runs yet. Run `pagerless eval --agent triage` or `make eval`.")
    else:
        lines += [
            "| Run | Investigator | Model | Incidents | Root cause right | Right, with evidence | Quotes real | Tool calls | Tokens in / out | ₹ per incident | Seconds |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for d in runs:
            s = d["summary"]
            lines.append(
                f"| {d['name']} | {d['agent']} | {d['model'] or 'none'} | {_count(d)} | {_with_ci(d)} | {_with_ci(d, 'evidence')} | {_pct(s.get('quotes_real'))} | "
                f"{s['avg_tool_calls']} | {s['avg_input_tokens']:,} / {s['avg_output_tokens']:,} | {s['inr_per_incident']:.3f} | {s['seconds_per_incident']} |"
            )
        lines += ["", "## Root cause right, by fault", ""]
        faults = sorted({"+".join(t["fault"] for t in r["truth"]) for d in runs for r in d["rows"]})
        lines.append("| Fault | " + " | ".join(d["name"] for d in runs) + " |")
        lines.append("| --- |" + " --- |" * len(runs))
        for f in faults:
            cells = []
            for d in runs:
                rows = [r for r in d["rows"] if "+".join(t["fault"] for t in r["truth"]) == f]
                if not rows:
                    cells.append("-")
                else:
                    ok = sum(r["grade"]["correct"] for r in rows)
                    cells.append(f"{ok}/{len(rows)}")
            lines.append(f"| {f} | " + " | ".join(cells) + " |")
        lines += ["", "## By split", "",
                  "The first 71 incidents are split in half: odd numbers are **dev** (agent v2's prompt and the hybrid's trusted rules were chosen looking at these), even numbers are **test**. Incidents 72 onwards (**new**) were recorded after both were written and never looked at.", "",
                  "| Run | dev | test | new |", "| --- | --- | --- | --- |"]
        for d in runs:
            cells = []
            for part in ("dev", "test", "new"):
                rows = [r for r in d["rows"] if split(r["incident"]) == part]
                cells.append(f"{sum(r['grade']['correct'] for r in rows)}/{len(rows)}" if rows else "-")
            lines.append(f"| {d['name']} | " + " | ".join(cells) + " |")
        model_runs = [d for d in runs if d["model"] and not d["name"].startswith(("ci-", "scratch")) and "smoke" not in d["name"]]
        if len(model_runs) > 1:
            common = set.intersection(*({r["incident"] for r in d["rows"] if r["run"].get("answer")} for d in model_runs))
            lines += ["", "## Head to head on the same incidents", "",
                      f"Only the {len(common)} incidents every model run answered, so a run that failed on hard or long incidents can't look better than it is.", "",
                      "| Run | Right | Right, with evidence |", "| --- | --- | --- |"]
            for d in runs:
                rows = [r for r in d["rows"] if r["incident"] in common]
                if rows:
                    lines.append(f"| {d['name']} | {sum(r['grade']['correct'] for r in rows)}/{len(rows)} | {sum(r['grade']['correct'] and r['grade']['evidence_closure'] for r in rows)}/{len(rows)} |")
        lines += _noise_section(runs)
        lines += _repeat_section(runs)
        lines += _injection_section(runs)
        lines += _two_fault_section(runs)
        lines += ["", "## What the columns mean", "",
                  "- **Brackets**: a bootstrap 95% confidence interval over incidents. With about 100 incidents a score is good to roughly ±8 points, so two runs a few points apart are a tie.",
                  "- **Root cause right**: the answer named an accepted component and the right category for every injected fault. A fault that left no trace because another fault blocked its traffic (marked `masked_by` in the truth file; 5 of 101 incidents) is optional.",
                  "- **Right, with evidence**: the root cause is right *and* every quoted piece of evidence is really in the tool result it cites, with at least one quote about the cause, not only the symptom.",
                  "- **Quotes real**: the share of all quoted evidence that really appears in the cited result. The rest was made up or misquoted.",
                  "- **₹ per incident**: from token counts and the price table in `lab/pagerless/llm.py` (USD converted at ₹85).",
                  ""]
    text = "\n".join(lines)
    (RESULTS / "README.md").write_text(text)
    _update_main_readme(runs)
    print(text)
    return text


SHORT = {"agent-v2": "AI agent v2", "hybrid": "Hybrid (rules, then v2)", "single-prompt": "Single prompt, no tools",
         "agent-no-map": "AI agent, no service map", "agent": "AI agent (first version)", "triage": "Runbook script, no model"}


def results_svg(full: list[dict], n_inc: int) -> str:
    """A bar chart of the headline table for the README: right with evidence, and right at all."""
    rows = sorted(full, key=lambda d: -(d["summary"].get("right_with_evidence") or 0))
    w, left, bar, gap, top = 760, 210, 22, 14, 58
    h = top + len(rows) * (bar + gap) + 34
    scale = (w - left - 70) / 100
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" font-family="Inter, Segoe UI, Helvetica, Arial, sans-serif">',
           f'<rect width="{w}" height="{h}" rx="10" fill="#ffffff"/>',
           f'<text x="20" y="28" font-size="16" font-weight="600" fill="#1a1a1a">Root cause found, with real evidence ({n_inc} recorded outages)</text>',
           '<rect x="20" y="40" width="12" height="10" fill="#0f766e"/><text x="38" y="49" font-size="12" fill="#444">right, with evidence</text>',
           '<rect x="170" y="40" width="12" height="10" fill="#99d5cf"/><text x="188" y="49" font-size="12" fill="#444">right, but evidence missing</text>']
    for i, d in enumerate(rows):
        s = d["summary"]
        y = top + i * (bar + gap)
        ev, acc = (s.get("right_with_evidence") or 0) * 100, (s["accuracy"] or 0) * 100
        label = SHORT.get(d["agent"], d["agent"])
        out.append(f'<text x="{left - 10}" y="{y + bar * 0.7:.0f}" font-size="13" text-anchor="end" fill="#1a1a1a">{label}</text>')
        out.append(f'<rect x="{left}" y="{y}" width="{acc * scale:.1f}" height="{bar}" rx="3" fill="#99d5cf"/>')
        out.append(f'<rect x="{left}" y="{y}" width="{ev * scale:.1f}" height="{bar}" rx="3" fill="#0f766e"/>')
        out.append(f'<text x="{left + acc * scale + 8:.1f}" y="{y + bar * 0.7:.0f}" font-size="13" font-weight="600" fill="#1a1a1a">{ev:.0f}%</text>')
    out.append(f'<text x="20" y="{h - 12}" font-size="11" fill="#777">Gemma 4 31B on a free key for every model run. Generated by `pagerless report`.</text>')
    out.append("</svg>")
    return "\n".join(out) + "\n"


def _update_main_readme(runs: list[dict]) -> None:
    """Keeps the headline table in the main README in step with the latest runs."""
    readme = RESULTS.parent / "README.md"
    if not readme.exists() or "<!-- RESULTS:START -->" not in readme.read_text():
        return
    full = [d for d in runs if "smoke" not in d["name"] and not d["name"].startswith(("ci-", "scratch"))]
    if not full:
        return
    n_inc = max(d.get("incidents_total") or d["summary"]["incidents"] for d in full)
    block = [
        f"**Results on {n_inc} recorded incidents** (full table and per-fault breakdown in [results/README.md](results/README.md)):",
        "",
        "| Investigator | Model | Root cause right (95% CI) | Right, with evidence | Quotes real | Tool calls | ₹ per incident |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for d in sorted(full, key=lambda d: -d["summary"]["accuracy"]):
        s = d["summary"]
        if s["incidents"] >= n_inc and _count(d) == str(s["incidents"]):
            partial = ""
        elif _gave_up(d):
            partial = f" ({s['incidents']} of {n_inc}; {_gave_up(d)} timed out on every try)"
        else:
            partial = f" ({s['incidents']} of {n_inc} so far)"
        label = LABELS.get(d["agent"], d["agent"])
        if d["agent"] in BEST and d["model"]:
            label = f"**{label}**"
        block.append(f"| {label}{partial} | {(d['model'] or 'none').split(':', 1)[-1]} | {_with_ci(d)} | {_pct(s.get('right_with_evidence'))} | {_pct(s.get('quotes_real'))} | {s['avg_tool_calls']} | {s['inr_per_incident']:.3f} |")
    if not any(d["model"] for d in full):
        block.append("")
        block.append("Only the no-model baseline has been run so far. The agent and the model baselines need a model key: see [Run it](#run-it).")
    if any(d["model"] for d in full):
        (readme.parent / "docs").mkdir(exist_ok=True)
        (readme.parent / "docs" / "results.svg").write_text(results_svg(full, n_inc))
    text = readme.read_text()
    start = text.index("<!-- RESULTS:START -->") + len("<!-- RESULTS:START -->")
    end = text.index("<!-- RESULTS:END -->")
    readme.write_text(text[:start] + "\n" + "\n".join(block) + "\n" + text[end:])
