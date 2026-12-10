"""The investigation tools: read-only views over one incident snapshot.

Every call returns plain text and is stored with an id (r1, r2, ...). The
agent must cite those ids as evidence, and the grader checks that each quote
really appears in the result it cites.

Nothing here can change the system. Fixes are only proposed, never run.
"""

from __future__ import annotations

import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

_NUM = re.compile(r"\b\d[\d_.:-]*\b")
_ID = re.compile(r"\b[0-9a-f]{12,}\b")


def pattern(message: str) -> str:
    """Collapses numbers and ids so repeated log lines group together."""
    return _NUM.sub("<n>", _ID.sub("<id>", message))


def clock(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M:%S")


@dataclass
class ToolResult:
    id: str
    tool: str
    args: dict
    text: str


HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def span_op(s: dict) -> tuple[str, str]:
    """(operation, target) for a span. Incoming HTTP spans are named after the
    method only and carry the Host header as server.address, which reads like a
    call to itself; label them as incoming instead."""
    name, attrs = s["name"], s["attrs"]
    if name in HTTP_METHODS and "url.full" not in attrs:
        route = attrs.get("http.route", "")
        return f"{name} {route}".strip() + " (incoming)", ""
    return name, attrs.get("server.address", "")


def span_error(s: dict) -> str:
    if s["status_message"]:
        return s["status_message"]
    code = s["attrs"].get("http.response.status_code")
    return f"HTTP {code}" if code else "error"


@dataclass
class Investigation:
    snapshot: dict
    use_service_map: bool = True
    results: list[ToolResult] = field(default_factory=list)

    # ---- plumbing -------------------------------------------------------
    @property
    def alert_ts(self) -> float:
        return self.snapshot["alert"]["fired_at"]

    def rel(self, ts: float) -> str:
        d = ts - self.alert_ts
        sign = "+" if d >= 0 else "-"
        return f"{clock(ts)} (alert{sign}{abs(d):.0f}s)"

    def call(self, tool: str, args: dict | None = None) -> ToolResult:
        args = {k: v for k, v in (args or {}).items() if v not in (None, "")}
        fn = getattr(self, f"tool_{tool}", None)
        if fn is None or (tool == "service_map" and not self.use_service_map):
            text = f"Unknown tool '{tool}'. Available: {', '.join(self.tool_names())}"
        else:
            try:
                text = fn(**args)
            except TypeError as e:
                text = f"Bad arguments for {tool}: {e}"
        result = ToolResult(f"r{len(self.results) + 1}", tool, args, text)
        self.results.append(result)
        return result

    def tool_names(self) -> list[str]:
        names = [n[5:] for n in dir(self) if n.startswith("tool_")]
        return [n for n in names if self.use_service_map or n != "service_map"]

    # ---- tools ----------------------------------------------------------
    def tool_get_alert(self) -> str:
        a = self.snapshot["alert"]
        w = self.snapshot["window"]
        return (
            f"ALERT {a['name']} fired at {clock(a['fired_at'])} UTC: {a['summary']}. "
            f"Value {a['value']} {a['unit']} (threshold {a['threshold']}).\n"
            f"Telemetry available from {self.rel(w['start'])} to {self.rel(w['end'])}."
        )

    def tool_service_map(self) -> str:
        spans = self.snapshot["traces"]
        by_id = {s["span_id"]: s for s in spans}
        edges: Counter = Counter()
        for s in spans:
            parent = by_id.get(s["parent_id"]) if s["parent_id"] else None
            if parent and parent["service"] != s["service"]:
                edges[(parent["service"], s["service"])] += 1
            a = s["attrs"]
            if "db.query.text" in a or "db.operation.name" in a:
                edges[(s["service"], "postgres")] += 1
            if s["name"].startswith(("get ", "set ", "incr", "expire", "hgetall", "GET ", "SET ")) or s["name"].lower().split(" ")[0] in ("get", "set", "incr", "expire", "hgetall"):
                edges[(s["service"], "redis")] += 1
            if "messaging.destination.name" in a:
                edges[(s["service"], "redpanda")] += 1
        lines = ["Calls seen in traces (caller -> callee: spans):"]
        for (a, b), n in sorted(edges.items()):
            lines.append(f"  {a} -> {b}: {n}")
        lines.append("Known topology: client -> gateway -> payments -> bank (partner bank simulator); payments -> ledger goes through a network proxy; payments publishes events to redpanda; notifier consumes them. Gateway caches merchants in redis. Payments and ledger use postgres.")
        return "\n".join(lines)

    def tool_list_metrics(self) -> str:
        return "\n".join(f"{name}: {m['description']}" for name, m in self.snapshot["metrics"].items())

    def tool_query_metric(self, name: str, filter: str = "") -> str:
        m = self.snapshot["metrics"].get(name)
        if not m:
            return f"No metric '{name}'. Call list_metrics to see the names."
        w = self.snapshot["window"]
        lines = [f"{name}: {m['description']}. 'early' = first 45 s of the window, 'late' = last 45 s."]
        shown = 0
        for s in m["series"]:
            label = ", ".join(f"{k}={v}" for k, v in s["labels"].items()) or "all"
            if filter and filter.lower() not in label.lower():
                continue
            pts = [(t, v) for t, v in s["points"] if v is not None]
            if not pts:
                continue
            early = [v for t, v in pts if t <= w["start"] + 45]
            late = [v for t, v in pts if t >= w["end"] - 45]
            peak_t, peak = max(pts, key=lambda p: p[1])
            step = max(1, len(pts) // 12)
            spark = " ".join(_fmt(v) for _, v in pts[::step])
            lines.append(
                f"  [{label}] early={_fmt(_mean(early))} late={_fmt(_mean(late))} peak={_fmt(peak)} at {self.rel(peak_t)}; over time: {spark}"
            )
            shown += 1
            if shown >= 15:
                lines.append("  (more series hidden; use filter)")
                break
        if shown == 0:
            lines.append("  no data" + (f" matching '{filter}'" if filter else ""))
        return "\n".join(lines)

    def _logs(self, service: str = "", level: str = "", query: str = "") -> list[dict]:
        out = []
        for l in self.snapshot["logs"]:
            if service and l["service"] != service:
                continue
            if level and l["level"] != level.lower():
                continue
            if query and query.lower() not in (l["message"] + " " + " ".join(f"{k}={v}" for k, v in l["attrs"].items())).lower():
                continue
            out.append(l)
        return out

    def tool_search_logs(self, query: str = "", service: str = "", level: str = "", limit: int = 25) -> str:
        logs = self._logs(service, level, query)
        if not logs:
            return "No log lines match."
        groups: dict[tuple, list[dict]] = defaultdict(list)
        for l in logs:
            groups[(l["service"], l["level"], pattern(l["message"]))].append(l)
        ranked = sorted(groups.items(), key=lambda kv: -len(kv[1]))[: int(limit)]
        lines = [f"{len(logs)} matching lines in {len(groups)} patterns (most frequent first):"]
        for (svc, lvl, _), items in ranked:
            ex = items[-1]
            attrs = " ".join(f"{k}={v}" for k, v in list(ex["attrs"].items())[:6])
            lines.append(f"  x{len(items)} [{svc}] {lvl.upper()} \"{ex['message']}\" {attrs} | first {self.rel(items[0]['ts'])}, last {self.rel(items[-1]['ts'])}")
        return "\n".join(lines)

    def tool_error_summary(self) -> str:
        w = self.snapshot["window"]
        mid = self.alert_ts - 30
        groups: dict[tuple, list[dict]] = defaultdict(list)
        for l in self.snapshot["logs"]:
            if l["level"] in ("warn", "error"):
                groups[(l["service"], l["level"], pattern(l["message"]))].append(l)
        if not groups:
            return "No warnings or errors in the window."
        lines = [f"Warnings and errors by pattern. 'before' = before {self.rel(mid)}, 'after' = from then to the end."]
        for (svc, lvl, _), items in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:20]:
            before = sum(1 for i in items if i["ts"] < mid)
            lines.append(f"  [{svc}] {lvl.upper()} \"{items[-1]['message']}\": before={before} after={len(items) - before}, first {self.rel(items[0]['ts'])}")
        return "\n".join(lines)

    def tool_slow_operations(self, service: str = "") -> str:
        mid = self.alert_ts - 30
        groups: dict[tuple, dict] = defaultdict(lambda: {"before": [], "after": [], "errors": 0, "codes": Counter()})
        for s in self.snapshot["traces"]:
            if service and s["service"] != service:
                continue
            name, target = span_op(s)
            key = (s["service"], name, target)
            groups[key]["before" if s["start"] < mid else "after"].append(s["duration_ms"])
            if s["status"] == "error":
                groups[key]["errors"] += 1
                groups[key]["codes"][span_error(s)] += 1
        if not groups:
            return "No spans" + (f" for {service}" if service else "")
        rows = []
        for (svc, name, target), g in groups.items():
            after = g["after"] or [0]
            rows.append((_p(after, 99), svc, name, target, g))
        rows.sort(reverse=True)
        lines = [f"Operations from traces, slowest first. Times in ms; 'before'/'after' split at {self.rel(mid)}. Traces are sampled toward slow and failed requests."]
        for p99, svc, name, target, g in rows[:15]:
            tgt = f" -> {target}" if target else ""
            lines.append(
                f"  [{svc}] {name}{tgt}: before p50={_fmt(_p(g['before'], 50))} p99={_fmt(_p(g['before'], 99))} (n={len(g['before'])}); "
                f"after p50={_fmt(_p(g['after'], 50))} p99={_fmt(p99)} (n={len(g['after'])}); errors={g['errors']}"
                + (" (" + ", ".join(f"{k} x{v}" for k, v in g["codes"].most_common(3)) + ")" if g["errors"] else "")
            )
        return "\n".join(lines)

    def tool_slowest_traces(self, limit: int = 3) -> str:
        roots = [s for s in self.snapshot["traces"] if not s["parent_id"]]
        roots.sort(key=lambda s: -s["duration_ms"])
        if not roots:
            return "No traces."
        return "\n".join(self._trace_text(r["trace_id"]) for r in roots[: int(limit)])

    def tool_get_trace(self, trace_id: str) -> str:
        return self._trace_text(trace_id)

    def tool_failed_traces(self, limit: int = 3) -> str:
        failed = sorted({s["trace_id"] for s in self.snapshot["traces"] if s["status"] == "error"})
        if not failed:
            return "No failed spans in the sampled traces."
        return f"{len(failed)} traces contain failed spans. Examples:\n" + "\n".join(self._trace_text(t) for t in failed[: int(limit)])

    def _trace_text(self, trace_id: str) -> str:
        spans = [s for s in self.snapshot["traces"] if s["trace_id"] == trace_id]
        if not spans:
            return f"Trace {trace_id} not found."
        children = defaultdict(list)
        ids = {s["span_id"] for s in spans}
        for s in spans:
            children[s["parent_id"] if s["parent_id"] in ids else None].append(s)
        lines = [f"Trace {trace_id}:"]

        def walk(parent, depth):
            for s in sorted(children[parent], key=lambda s: s["start"])[:12]:
                extra = []
                for k in ("http.response.status_code", "server.address", "db.query.text", "error.type"):
                    if k in s["attrs"]:
                        extra.append(f"{k}={str(s['attrs'][k])[:90]}")
                if s["status"] == "error":
                    extra.append(f"ERROR {span_error(s)[:120]}")
                lines.append(f"{'  ' * (depth + 1)}[{s['service']}] {span_op(s)[0]} {s['duration_ms']:.0f}ms {' '.join(extra)}")
                if depth < 6:
                    walk(s["span_id"], depth + 1)

        walk(None, 0)
        return "\n".join(lines)

    def tool_list_deploys(self) -> str:
        d = self.snapshot["deploys"]
        if not d:
            return "No deploys, config changes or migrations in the last 10 minutes."
        lines = ["Changes in the last 10 minutes (deploys, config changes, migrations):"]
        for e in d:
            lines.append(f"  {self.rel(e['ts'])} [{e['service']}] {e['kind']} {e['version']}: {e['summary']}")
        return "\n".join(lines)

    def tool_diff_config(self, service: str) -> str:
        changes = [e for e in self.snapshot["deploys"] if e["service"] == service and "config_before" in e]
        if not changes:
            return f"No config changes for {service} in the window."
        lines = []
        for e in changes:
            before, after = e["config_before"], e["config_after"]
            keys = sorted(set(before) | set(after))
            diff = [f"{k}: {before.get(k, '(default)')} -> {after.get(k)}" for k in keys if before.get(k) != after.get(k)]
            lines.append(f"{self.rel(e['ts'])} [{service}] {e['version']} \"{e['summary']}\": " + "; ".join(diff))
        return "\n".join(lines)

    def tool_container_events(self) -> str:
        ev = self.snapshot["events"]
        if not ev:
            return "No container restarts, kills or limit changes in the window."
        counts = Counter((e["service"], e["event"]) for e in ev)
        lines = ["Container events:"]
        for e in ev[:20]:
            code = f" exit_code={e['exit_code']}" if e.get("exit_code") not in (None, "") else ""
            lines.append(f"  {self.rel(e['ts'])} [{e['service']}] {e['event']}{code}")
        lines.append("Totals: " + ", ".join(f"{s} {k} x{n}" for (s, k), n in counts.items()))
        return "\n".join(lines)


def _mean(xs: list[float]) -> float | None:
    return statistics.fmean(xs) if xs else None


def _p(xs: list[float], q: int) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q / 100 * (len(xs) - 1))))]


def _fmt(v: float | None) -> str:
    if v is None:
        return "-"
    if abs(v) >= 100:
        return f"{v:.0f}"
    if abs(v) >= 1:
        return f"{v:.2f}"
    return f"{v:.3f}"


# Tool descriptions given to the model, in one place for every provider.
TOOL_SPECS = [
    {"name": "get_alert", "description": "The alert that opened this incident and the time window of the telemetry.", "params": {}},
    {"name": "service_map", "description": "Which services call which, from traces, plus the known topology.", "params": {}},
    {"name": "list_metrics", "description": "Names and descriptions of the metrics you can query.", "params": {}},
    {"name": "query_metric", "description": "One metric over the incident window: early vs late averages, the peak, and a timeline. Use filter to narrow labels, e.g. 'service=payments'.", "params": {"name": ("string", True), "filter": ("string", False)}},
    {"name": "error_summary", "description": "Warning and error log patterns by service, counted before and after the incident started.", "params": {}},
    {"name": "search_logs", "description": "Search log lines (grouped by pattern, most frequent first). All arguments optional.", "params": {"query": ("string", False), "service": ("string", False), "level": ("string", False), "limit": ("integer", False)}},
    {"name": "slow_operations", "description": "Span durations by operation from traces, before vs after, slowest first. Optional service filter.", "params": {"service": ("string", False)}},
    {"name": "slowest_traces", "description": "The slowest request traces as call trees.", "params": {"limit": ("integer", False)}},
    {"name": "failed_traces", "description": "Example traces containing failed spans, as call trees.", "params": {"limit": ("integer", False)}},
    {"name": "get_trace", "description": "One trace by id, as a call tree.", "params": {"trace_id": ("string", True)}},
    {"name": "list_deploys", "description": "Deploys, config changes and migrations in the last 10 minutes.", "params": {}},
    {"name": "diff_config", "description": "What a config change changed for a service.", "params": {"service": ("string", True)}},
    {"name": "container_events", "description": "Container restarts, kills, out-of-memory events and CPU limit changes.", "params": {}},
]
