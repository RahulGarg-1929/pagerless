"""Baseline with no model: the triage script an on-call engineer might write.

Blame the service whose errors grew the most after the incident started, and
guess the category from keywords in its top error. If nothing errors, blame
the service whose operations slowed down the most. It uses the same read-only
tools as the agent, so its evidence can be graded the same way.
"""

from __future__ import annotations

import re
import time

from .agent import Run, Step
from .tools import Investigation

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
    else:
        slow = inv.call("slow_operations")
        steps.append(Step("tool", "slow_operations", {}, slow.id, f"[{slow.id}] {slow.text}"))
        first = next((l for l in slow.text.splitlines()[1:] if l.strip().startswith("[")), "")
        m = re.match(r"\s+\[(\w+)\] (.*?):", first)
        service = m.group(1) if m else "gateway"
        category = "dependency_latency"
        evidence = [{"result": slow.id, "quote": first.strip()[:120]}] if first else []
        summary = f"No error growth; {service} has the slowest operations"

    answer = {
        "summary": summary,
        "root_causes": [{"component": service, "category": category, "explanation": "Chosen by error growth and keywords"}],
        "evidence": evidence,
        "confidence": 0.3,
        "suggested_fix": {"action": "other", "target": service, "description": "Escalate to the owning team"},
    }
    steps.append(Step("final", text=summary))
    return Run(answer, steps, len(inv.results), 0, 0, 0.0, round(time.time() - t0, 3)), inv
