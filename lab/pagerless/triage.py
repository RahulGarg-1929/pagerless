"""Baseline with no model: the runbook an on-call engineer might script.

1. A container was OOM-killed: blame it for a memory leak.
2. Otherwise blame the service whose errors grew the most after the incident
   started, and guess the category from keywords in its top error.
3. Otherwise follow the slowness down: among the operations that got slow,
   take the deepest one (the fastest of the slow ones, since callers include
   their callees' time) and blame its service. A slow database query means a
   missing index, a slow call through the network proxy means network latency.

It uses the same read-only tools as the agent, so its evidence is graded the
same way.
"""

from __future__ import annotations

import re
import time
from collections import Counter, defaultdict

from .agent import Run, Step
from .tools import Investigation, span_op

KEYWORDS = [
    (r"deadlock", "deadlock"),
    (r"rate limit|429", "rate_limited"),
    (r"expired|not yet valid|clock", "clock_skew"),
    (r"double|duplicate", "code_defect"),
    (r"connection|pool", "connection_leak"),
    (r"message|offset|partition", "poison_message"),
    (r"memory|oom", "memory_leak"),
    (r"cache", "cache_eviction"),
    (r"config", "bad_config"),
    (r"retry|retrying", "retry_storm"),
    (r"timeout|timed out|slow", "dependency_latency"),
]


def guess_category(text: str) -> str:
    for pat, cat in KEYWORDS:
        if re.search(pat, text, re.I):
            return cat
    return "dependency_latency"


def run_triage(snapshot: dict) -> tuple[Run, Investigation]:
    t0 = time.time()
    inv = Investigation(snapshot)
    steps = []
    events = inv.call("container_events")
    steps.append(Step("tool", "container_events", {}, events.id, f"[{events.id}] {events.text}"))
    oom = re.search(r"^\s+(.*?\[(\w+)\] oom)$", events.text, re.M)
    if oom:
        service = oom.group(2)
        return _finish(inv, steps, t0, service, "memory_leak", [{"result": events.id, "quote": oom.group(1)}], f"{service} was OOM-killed", "oom")
    errors = inv.call("error_summary")
    steps.append(Step("tool", "error_summary", {}, errors.id, f"[{errors.id}] {errors.text}"))
    best = None
    for line in errors.text.splitlines()[1:]:
        m = re.match(r'\s+\[(\w+)\] (WARN|ERROR) "(.*)": before=(\d+) after=(\d+)', line)
        if not m:
            continue
        svc, _lvl, msg, before, after = m.group(1), m.group(2), m.group(3), int(m.group(4)), int(m.group(5))
        growth = after - 2 * before
        if growth > 3 and (best is None or growth > best[0]):
            best = (growth, svc, msg, line.strip())

    if best:
        _, service, msg, quote_line = best
        category = guess_category(msg)
        evidence = [{"result": errors.id, "quote": f'"{msg}"'}]
        summary = f"{service} errors jumped: {msg}"
        rule = f"errors:{category}"
    else:
        slow = inv.call("slow_operations")
        steps.append(Step("tool", "slow_operations", {}, slow.id, f"[{slow.id}] {slow.text}"))
        service, target = _critical_path_culprit(inv.snapshot)
        line = next((l.strip() for l in slow.text.splitlines()[1:] if l.strip().startswith(f"[{service}]") and (not target or f"-> {target}" in l)), "")
        category = {"postgres": "missing_index", "toxiproxy": "network_latency"}.get(target, "dependency_latency")
        if target == "toxiproxy":
            service = "network"
        evidence = [{"result": slow.id, "quote": line[:120]}] if line else []
        summary = f"No error growth; the deepest slow operation is in {service}"
        rule = f"slow:{category}"
    return _finish(inv, steps, t0, service, category, evidence, summary, rule)


def _critical_path_culprit(snapshot: dict) -> tuple[str, str]:
    by_trace = defaultdict(list)
    for sp in snapshot["traces"]:
        by_trace[sp["trace_id"]].append(sp)
    roots = sorted((sp for sp in snapshot["traces"] if not sp["parent_id"]), key=lambda sp: -sp["duration_ms"])[:10]
    votes: Counter = Counter()
    for root in roots:
        spans = by_trace[root["trace_id"]]
        child_ms = defaultdict(float)
        for sp in spans:
            child_ms[sp["parent_id"]] += sp["duration_ms"]
        worst = max(spans, key=lambda sp: sp["duration_ms"] - child_ms[sp["span_id"]])
        _, target = span_op(worst)
        votes[(worst["service"], target)] += 1
    if not votes:
        return "gateway", ""
    return votes.most_common(1)[0][0]


def _finish(inv, steps, t0, service, category, evidence, summary, rule):
    answer = {
        "rule": rule,
        "summary": summary,
        "root_causes": [{"component": service, "category": category, "explanation": "Chosen by runbook rules"}],
        "evidence": evidence,
        "confidence": 0.3,
        "suggested_fix": {"action": "other", "target": service, "description": "Escalate to the owning team"},
    }
    steps.append(Step("final", text=summary))
    return Run(answer, steps, len(inv.results), 0, 0, 0.0, round(time.time() - t0, 3)), inv
