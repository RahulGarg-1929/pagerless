"""The residual-symptom check: after an answer names its root causes, is
anything left that those causes can't explain?

Every setup used to name exactly one cause, so it never found both faults in
a two-fault incident. This module lists the incident's symptoms from the same
telemetry the tools show (no model), works out which of them the named causes
explain, and returns the rest. agent-v3 hands that rest back to the model and
asks it to look again before it answers.

A symptom is a place where something changed: a service that was OOM-killed,
an error pattern that took off, an operation that got slow, a metric that
moved. A named cause explains a symptom in its own component, and a
"propagated" symptom (slowness, failed calls) in any component that calls it,
directly or not: a slow bank makes payments and the gateway slow too. A local
symptom, such as an OOM kill, a consumer backlog or rejected tokens, is only
explained by a cause in that component.

The thresholds were set on incidents 1 to 101. Incidents 102 and later (the
two-fault held-out set) were recorded before this check was run on them.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass

from .tools import Investigation, pattern, span_op

# Who calls whom, synchronously (the notifier reads events from the queue on
# its own time, so nothing waits on it).
CALLERS = {
    "gateway": set(),
    "redis": {"gateway"},
    "payments": {"gateway"},
    "bank": {"payments", "gateway"},
    "network": {"payments", "gateway"},
    "ledger": {"network", "payments", "gateway"},
    "postgres": {"ledger", "network", "payments", "gateway"},
    "redpanda": set(),
    "notifier": set(),
}

# Components that stand for the same place (graded the same way too).
SAME = {
    "ledger": {"ledger", "postgres", "network"},
    "postgres": {"postgres", "ledger"},
    "network": {"network", "ledger"},
    "redis": {"redis", "gateway"},
    "notifier": {"notifier", "redpanda"},
    "redpanda": {"redpanda", "notifier"},
}

TARGETS = {"toxiproxy": "network", "postgres": "postgres", "bank": "bank", "payments": "payments", "redis": "redis", "ledger": "ledger"}

# Error messages that only say a call to someone else failed.
PROPAGATED = re.compile(r"timed? ?out|timeout|aborted|failed at|call failed|service failed|rejected entry|status update failed|retrying|unavailable|ECONNRESET|socket hang up|502|503|504", re.I)

# Messages that report on another component's work: the ledger's
# reconciliation finds double charges that payments made.
ABOUT = [(re.compile(r"double charge|duplicate", re.I), "payments")]

# Causes whose effects land below them, against the call direction: our own
# retries overload the partner bank.
ALSO_EXPLAINS = {"retry_storm": {"bank"}}


@dataclass
class Symptom:
    where: str  # component where it shows up
    local: bool  # only a cause in this component explains it
    tool: str  # the tool that shows it, so the agent can look
    text: str  # one line in the tool's own words

    def to_dict(self) -> dict:
        return {"where": self.where, "local": self.local, "tool": self.tool, "text": self.text}


def symptoms(inv: Investigation) -> list[Symptom]:
    snap = inv.snapshot
    mid = inv.alert_ts - 30
    out: list[Symptom] = []

    # 1. Container kills and restarts.
    seen = set()
    for e in snap["events"]:
        if e["event"] in ("oom", "die") and e["service"] not in seen:
            seen.add(e["service"])
            out.append(Symptom(e["service"], True, "container_events", f"[{e['service']}] {e['event']} at {inv.rel(e['ts'])}"))

    # 2. Error and warning patterns that took off.
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for l in snap["logs"]:
        if l["level"] in ("warn", "error"):
            groups[(l["service"], pattern(l["message"]))].append(l)
    for (svc, _), items in groups.items():
        before = sum(1 for i in items if i["ts"] < mid)
        after = len(items) - before
        msg = items[-1]["message"]
        local = not PROPAGATED.search(msg)
        where = next((c for rx, c in ABOUT if rx.search(msg)), svc)
        # One failing message can be a whole incident (a poison message), so a
        # local error counts from its first appearance; propagated ones need volume.
        if (local and before == 0 and after >= 1 and items[-1]["level"] == "error") or (after >= 10 and after >= 3 * before + 10):
            out.append(Symptom(where, local, "error_summary", f"[{svc}] {items[-1]['level'].upper()} \"{msg[:140]}\": before={before} after={after}"))

    # 3. Operations that got much slower.
    ops: dict[tuple, dict] = defaultdict(lambda: {"before": [], "after": []})
    for s in snap["traces"]:
        name, target = span_op(s)
        ops[(s["service"], name, target)]["before" if s["start"] < mid else "after"].append(s["duration_ms"])
    def slowed(g: dict) -> tuple[float, float] | None:
        b, a = sorted(g["before"]), sorted(g["after"])
        if len(b) < 3 or len(a) < 3:
            return None
        b50, a50 = b[len(b) // 2], a[len(a) // 2]
        return (b50, a50) if a50 >= 3 * b50 and a50 - b50 >= 150 else None

    slow = {k: v for k, g in ops.items() if (v := slowed(g))}
    incoming_slow = {svc for (svc, name, target) in slow if not target}
    # A call that is slow while the service it calls answers as fast as
    # before was slow at the caller's end (a starved CPU, say). When a
    # service has such a call, its other slow calls are blamed on it too.
    caller_side = {svc for (svc, name, target) in slow
                   if target in ("payments", "ledger", "bank") and target not in incoming_slow}
    for (svc, name, target), (b50, a50) in slow.items():
        where = TARGETS.get(target, svc) if target else svc
        if name.startswith("pg-pool.connect") or (svc in caller_side and target != "toxiproxy"):
            where = svc  # waiting on its own pool, or slow at its own end
        out.append(Symptom(where, False, "slow_operations", f"[{svc}] {name}{' -> ' + target if target else ''}: p50 {b50:.0f} ms before, {a50:.0f} ms after"))

    # 4. Metrics that only one kind of trouble moves.
    w = snap["window"]

    def early_late(metric: str, label: dict | None = None) -> list[tuple[dict, float, float, float]]:
        m = snap["metrics"].get(metric)
        res = []
        for s in (m or {}).get("series", []):
            if label and any(s["labels"].get(k) != v for k, v in label.items()):
                continue
            pts = [(t, v) for t, v in s["points"] if v is not None]
            early = [v for t, v in pts if t <= w["start"] + 45]
            late = [v for t, v in pts if t >= w["end"] - 45]
            if early and late:
                res.append((s["labels"], sum(early) / len(early), sum(late) / len(late), max(v for _, v in pts)))
        return res

    for labels, early, late, peak in early_late("notifier_consumer_lag"):
        if peak >= 50 and late >= 3 * early + 20:
            out.append(Symptom("notifier", True, "query_metric", f"notifier_consumer_lag early={early:.0f} late={late:.0f}"))
    for labels, early, late, peak in early_late("memory_rss_mb"):
        if peak >= 1.5 * early and peak - early >= 50:
            svc = labels.get("service", "?")
            out.append(Symptom(svc, True, "query_metric", f"memory_rss_mb {svc} early={early:.0f} peak={peak:.0f}"))
    for labels, early, late, peak in early_late("auth_failures_per_s"):
        if late >= 1 and late >= 5 * early + 1:
            out.append(Symptom("gateway", True, "query_metric", f"auth_failures_per_s {labels} early={early:.1f} late={late:.1f}"))
    for labels, early, late, peak in early_late("cache_hit_ratio"):
        if early - late >= 0.3:
            out.append(Symptom("redis", True, "query_metric", f"cache_hit_ratio early={early:.2f} late={late:.2f}"))
    for labels, early, late, peak in early_late("event_loop_delay_p99_s"):
        if late >= 0.2 and late >= 5 * early:
            svc = labels.get("service", "gateway")
            out.append(Symptom(svc, True, "query_metric", f"event_loop_delay_p99_s {svc} early={early:.3f} late={late:.3f}"))
    for labels, early, late, peak in early_late("ledger_duplicate_charges"):
        if peak >= 1 and early == 0:
            out.append(Symptom("payments", True, "query_metric", f"ledger_duplicate_charges peak={peak:.0f}"))
    return out


def explains(component: str, s: Symptom, category: str = "") -> bool:
    same = SAME.get(component, {component})
    if s.where in same or s.where in ALSO_EXPLAINS.get(category, set()):
        return True
    if s.local:
        return False
    return any(s.where in CALLERS.get(c, set()) for c in same)


def unexplained(inv: Investigation, causes: list[dict]) -> list[Symptom]:
    """Symptoms that none of the named causes ({component, category}) explain."""
    return [s for s in symptoms(inv) if not any(explains(str(c.get("component")), s, str(c.get("category", ""))) for c in causes)]


def leftover_places(inv: Investigation, causes: list[dict]) -> list[str]:
    """Components where unexplained symptoms show up, most symptoms first."""
    counts: dict[str, int] = defaultdict(int)
    for s in unexplained(inv, causes):
        counts[s.where] += 1
    return sorted(counts, key=lambda c: -counts[c])
