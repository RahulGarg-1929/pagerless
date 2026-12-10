"""Reading the lab's telemetry: alert rules, the metric catalogue, and snapshot capture.

A snapshot is everything an on-call engineer could look at for one incident:
logs from Loki, traces from Tempo, metrics from Prometheus, the deploy log and
container events. Snapshots let every agent investigate identical evidence,
and let the public demo replay incidents without running the system.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from . import lab

PROM = "http://localhost:9090"
LOKI = "http://localhost:3100"
TEMPO = "http://localhost:3200"
NOT_EXPORTER = 'server_address!="lgtm"'

# Alert rules, the way a team would write them in Prometheus. The first one to
# fire opens the incident and is the only thing the agent is told up front.
ALERT_RULES = [
    {
        "name": "GatewayHighLatency",
        "summary": "p99 latency of /pay at the gateway is above 1.5 s",
        "expr": 'histogram_quantile(0.99, sum by (le) (rate(http_server_request_duration_seconds_bucket{job="gateway"}[1m])))',
        "op": ">", "threshold": 1.5, "unit": "s",
    },
    {
        "name": "GatewayErrorRate",
        "summary": "More than 5% of /pay requests at the gateway are failing",
        "expr": 'sum(rate(http_server_request_duration_seconds_count{job="gateway",http_response_status_code=~"5..|401"}[1m])) / sum(rate(http_server_request_duration_seconds_count{job="gateway"}[1m]))',
        "op": ">", "threshold": 0.05, "unit": "ratio",
    },
    {
        "name": "PaymentFailureRate",
        "summary": "More than 5% of payments are ending in failure",
        "expr": 'sum(rate(payments_total{status!~"captured|declined"}[1m])) / sum(rate(payments_total[1m]))',
        "op": ">", "threshold": 0.05, "unit": "ratio",
    },
    {
        "name": "NotifierLagHigh",
        "summary": "More than 300 payment events are waiting for the notifier",
        "expr": "max(notifier_consumer_lag_messages)",
        "op": ">", "threshold": 300, "unit": "messages",
    },
    {
        "name": "ServiceMemoryHigh",
        "summary": "A container is using more than 240 MB of its 300 MB memory limit",
        # Only the notifier runs with a memory limit; the others have none to approach.
        "expr": 'max(process_memory_rss_bytes{job="notifier"}) / 1e6',
        "op": ">", "threshold": 240, "unit": "MB",
    },
    {
        "name": "DoubleChargesDetected",
        "summary": "Ledger reconciliation found customers charged twice",
        "expr": "max(ledger_reconciliation_duplicates)",
        "op": ">", "threshold": 0, "unit": "keys",
    },
    {
        "name": "MerchantCacheHitRateLow",
        "summary": "Gateway merchant cache hit rate is below 60%",
        "expr": 'sum(rate(gateway_merchant_cache_total{result="hit"}[1m])) / sum(rate(gateway_merchant_cache_total[1m]))',
        "op": "<", "threshold": 0.6, "unit": "ratio",
    },
]

# Metrics the investigation tools can query, by friendly name.
METRICS = {
    "requests_per_s": ("Inbound HTTP requests per second, by service", 'sum by (job) (rate(http_server_request_duration_seconds_count[30s]))', ["job"]),
    "error_ratio": ("Share of inbound requests answered with 5xx or 401, by service", 'sum by (job) (rate(http_server_request_duration_seconds_count{http_response_status_code=~"5..|401"}[30s])) / sum by (job) (rate(http_server_request_duration_seconds_count[30s]))', ["job"]),
    "p99_latency_s": ("p99 inbound request latency in seconds, by service", 'histogram_quantile(0.99, sum by (job, le) (rate(http_server_request_duration_seconds_bucket[30s])))', ["job"]),
    "outbound_p99_latency_s": ("p99 latency of outbound HTTP calls in seconds, by calling service and target", f'histogram_quantile(0.99, sum by (job, server_address, le) (rate(http_client_request_duration_seconds_bucket{{{NOT_EXPORTER}}}[30s])))', ["job", "server_address"]),
    "outbound_requests_per_s": ("Outbound HTTP calls per second, by calling service and target", f'sum by (job, server_address) (rate(http_client_request_duration_seconds_count{{{NOT_EXPORTER}}}[30s]))', ["job", "server_address"]),
    "db_query_p99_s": ("p99 database query time in seconds, by service and operation", 'histogram_quantile(0.99, sum by (job, db_operation_name, le) (rate(db_client_operation_duration_seconds_bucket[30s])))', ["job", "db_operation_name"]),
    "db_pool_connections": ("Payments Postgres pool connections, by state (total, idle, waiting)", "max by (state) (payments_db_pool_connections)", ["state"]),
    "bank_responses_per_s": ("Responses from the bank simulator per second, by bank and HTTP code", "sum by (bank, code) (rate(bank_requests_total[30s]))", ["bank", "code"]),
    "bank_in_flight": ("Charges in progress at the bank simulator", "max(bank_in_flight_requests)", []),
    "payments_per_s": ("Finished payments per second, by status", "sum by (status) (rate(payments_total[30s]))", ["status"]),
    "payment_bank_calls_per_s": ("Calls from payments to the bank per second, by outcome (each retry counts)", "sum by (outcome) (rate(payments_bank_calls_total[30s]))", ["outcome"]),
    "ledger_dedupe_query_p99_s": ("p99 time of the ledger's already-posted check, in seconds", "histogram_quantile(0.99, sum by (le) (rate(ledger_dedupe_query_seconds_bucket[30s])))", []),
    "ledger_postings_per_s": ("Ledger postings per second, by result", "sum by (result) (rate(ledger_entries_total[30s]))", ["result"]),
    "ledger_duplicate_charges": ("Client keys credited more than once in the last 2 minutes (reconciliation)", "max(ledger_reconciliation_duplicates)", []),
    "notifier_consumer_lag": ("Payment events waiting for the notifier", "max(notifier_consumer_lag_messages)", []),
    "notifier_receipts_per_s": ("Receipts sent per second", "sum(rate(notifier_receipts_sent_total[30s]))", []),
    "notifier_failures_per_s": ("Notifier message failures per second, by reason", "sum by (reason) (rate(notifier_message_failures_total[30s]))", ["reason"]),
    "memory_rss_mb": ("Resident memory in MB, by service", "max by (job) (process_memory_rss_bytes) / 1e6", ["job"]),
    "cpu_utilization": ("CPU used as a share of one core, by service", "max by (job) (process_cpu_utilization)", ["job"]),
    "event_loop_delay_p99_s": ("Node.js event loop delay p99 in seconds, by service (high means the process is starved or blocked)", "max by (job) (nodejs_eventloop_delay_p99_seconds)", ["job"]),
    "cache_hit_ratio": ("Gateway merchant cache hit ratio", 'sum(rate(gateway_merchant_cache_total{result="hit"}[30s])) / sum(rate(gateway_merchant_cache_total[30s]))', []),
    "auth_failures_per_s": ("Requests rejected at the gateway token check per second, by reason", "sum by (reason) (rate(gateway_auth_failures_total[30s]))", ["reason"]),
}


def prom_instant(expr: str) -> float | None:
    r = httpx.get(f"{PROM}/api/v1/query", params={"query": expr}, timeout=10).json()
    res = r.get("data", {}).get("result", [])
    if not res:
        return None
    v = float(res[0]["value"][1])
    return None if v != v else v  # NaN means no data


def firing_alerts() -> list[dict]:
    out = []
    for rule in ALERT_RULES:
        v = prom_instant(rule["expr"])
        if v is None:
            continue
        if (rule["op"] == ">" and v > rule["threshold"]) or (rule["op"] == "<" and v < rule["threshold"]):
            out.append({"name": rule["name"], "summary": rule["summary"], "value": round(v, 4), "threshold": rule["threshold"], "unit": rule["unit"], "fired_at": time.time()})
    return out


def check_alerts(ignore: set[str] | frozenset = frozenset()) -> dict | None:
    """The first firing alert, skipping any that were already firing before the fault."""
    return next((a for a in firing_alerts() if a["name"] not in ignore), None)


def _clean(v: float) -> float | None:
    return None if v != v or v in (float("inf"), float("-inf")) else round(v, 5)


def capture_metrics(start: float, end: float) -> dict:
    out = {}
    for name, (desc, expr, labels) in METRICS.items():
        r = httpx.get(f"{PROM}/api/v1/query_range", params={"query": expr, "start": start, "end": end, "step": 5}, timeout=30).json()
        series = []
        for s in r.get("data", {}).get("result", []):
            lbl = {("service" if k == "job" else "target" if k == "server_address" else k): v for k, v in s["metric"].items() if k in labels}
            points = [[int(float(t)), _clean(float(v))] for t, v in s["values"]]
            series.append({"labels": lbl, "points": points})
        out[name] = {"description": desc, "series": series}
    return out


SKIP_LABELS = {"host_arch", "host_name", "observed_timestamp", "scope_name", "service_name_extracted", "telemetry_sdk_language", "telemetry_sdk_name", "telemetry_sdk_version", "detected_level", "severity_number", "severity_text", "service_name", "os_type", "process_pid", "flags"}


def capture_logs(start: float, end: float, limit: int = 5000) -> list[dict]:
    r = httpx.get(f"{LOKI}/loki/api/v1/query_range", params={"query": '{service_name=~".+"}', "start": int(start * 1e9), "end": int(end * 1e9), "limit": limit, "direction": "forward"}, timeout=60).json()
    lines = []
    for stream in r.get("data", {}).get("result", []):
        labels = stream["stream"]
        attrs = {k: v for k, v in labels.items() if k not in SKIP_LABELS}
        for ts, body in stream["values"]:
            lines.append({"ts": int(ts) / 1e9, "service": labels.get("service_name"), "level": labels.get("severity_text", "INFO").lower(), "message": body, "attrs": attrs})
    lines.sort(key=lambda l: l["ts"])
    return lines


def _trace_ids(start: float, end: float, q: str, limit: int) -> list[str]:
    r = httpx.get(f"{TEMPO}/api/search", params={"q": q, "start": int(start), "end": int(end) + 1, "limit": limit}, timeout=30).json()
    return [t["traceID"] for t in r.get("traces", [])]


def _fetch_trace(trace_id: str) -> list[dict]:
    r = httpx.get(f"{TEMPO}/api/traces/{trace_id}", headers={"accept": "application/json"}, timeout=30).json()
    spans = []
    for batch in r.get("batches", r.get("resourceSpans", [])):
        res_attrs = {a["key"]: list(a["value"].values())[0] for a in batch.get("resource", {}).get("attributes", [])}
        service = res_attrs.get("service.name", "?")
        for scope in batch.get("scopeSpans", batch.get("instrumentationLibrarySpans", [])):
            for s in scope.get("spans", []):
                attrs = {a["key"]: list(a["value"].values())[0] for a in s.get("attributes", [])}
                if attrs.get("server.address") == "lgtm":
                    continue
                keep = {k: v for k, v in attrs.items() if k in ("http.route", "http.request.method", "http.response.status_code", "url.full", "server.address", "db.query.text", "db.operation.name", "messaging.destination.name", "error.type")}
                start_ns, end_ns = int(s["startTimeUnixNano"]), int(s["endTimeUnixNano"])
                status = s.get("status", {})
                spans.append({
                    "trace_id": trace_id, "span_id": s["spanId"], "parent_id": s.get("parentSpanId") or None,
                    "service": service, "name": s["name"], "start": start_ns / 1e9, "duration_ms": round((end_ns - start_ns) / 1e6, 2),
                    "status": "error" if status.get("code") in (2, "STATUS_CODE_ERROR") else "ok",
                    "status_message": status.get("message", ""), "attrs": keep,
                })
    return spans


def capture_traces(start: float, end: float, baseline_end: float | None = None) -> list[dict]:
    """Slow and failed traces from the whole window, plus an unbiased sample of
    ordinary traces from before the alert, so 'before vs after' has a baseline."""
    ids: list[str] = []
    queries = [(start, end, "{ duration > 800ms }", 80), (start, end, "{ status = error }", 80), (start, end, "{ }", 120)]
    if baseline_end:
        queries.append((start, baseline_end, "{ }", 60))
    for qs, qe, q, limit in queries:
        for t in _trace_ids(qs, qe, q, limit):
            if t not in ids:
                ids.append(t)
    with ThreadPoolExecutor(8) as pool:
        traces = list(pool.map(_fetch_trace, ids))
    return [s for spans in traces for s in spans]


def capture_snapshot(incident_id: str, alert: dict, start: float, end: float, injected_at: float | None = None) -> dict:
    baseline_end = min(alert["fired_at"] - 30, injected_at or alert["fired_at"])
    return {
        "id": incident_id,
        "window": {"start": start, "end": end},
        "alert": alert,
        "metrics": capture_metrics(start, end),
        "logs": capture_logs(start, end),
        "traces": capture_traces(start, end, baseline_end=baseline_end),
        "deploys": lab.deploys_between(start - 600, end),
        "events": lab.docker_events(start, end),
    }
