"""Parsing of Prometheus, Loki and Tempo responses, with HTTP mocked out."""

import pytest

from pagerless import telemetry


class Resp:
    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


@pytest.fixture
def http(monkeypatch):
    routes = {}

    def get(url, params=None, headers=None, timeout=None):
        for key, body in routes.items():
            if key in url and (not isinstance(body, dict) or "_match" not in body or body["_match"](params)):
                return Resp(body(params) if callable(body) else body)
        raise AssertionError(f"unexpected GET {url} {params}")

    monkeypatch.setattr(telemetry.httpx, "get", get)
    return routes


def _vector(v):
    return {"data": {"result": [{"metric": {}, "value": [0, str(v)]}]}} if v is not None else {"data": {"result": []}}


def test_prom_instant_handles_empty_and_nan(http):
    http["/api/v1/query"] = _vector(None)
    assert telemetry.prom_instant("x") is None
    http["/api/v1/query"] = _vector("NaN")
    assert telemetry.prom_instant("x") is None
    http["/api/v1/query"] = _vector(0.25)
    assert telemetry.prom_instant("x") == 0.25


def test_alerts_respect_thresholds_and_ignore(http):
    values = {r["expr"]: (r["threshold"] * 2 if r["op"] == ">" else r["threshold"] / 2) for r in telemetry.ALERT_RULES[:2]}
    http["/api/v1/query"] = lambda params: _vector(values.get(params["query"]))
    firing = telemetry.firing_alerts()
    names = [r["name"] for r in telemetry.ALERT_RULES[:2]]
    assert [a["name"] for a in firing] == names
    assert telemetry.check_alerts()["name"] == names[0]
    assert telemetry.check_alerts(ignore={names[0]})["name"] == names[1]
    assert telemetry.check_alerts(ignore=set(names)) is None


def test_capture_metrics_renames_labels_and_cleans_values(http):
    def body(params):
        return {"data": {"result": [{"metric": {"job": "ledger", "server_address": "postgres", "junk": "x"},
                                     "values": [[100.0, "1.5"], [105.0, "NaN"], [110.0, "+Inf"]]}]}}
    http["/api/v1/query_range"] = body
    out = telemetry.capture_metrics(100, 110)
    assert set(out) == set(telemetry.METRICS)
    name = next(n for n, (_, _, labels) in telemetry.METRICS.items() if "job" in labels)
    s = out[name]["series"][0]
    assert s["labels"].get("service") == "ledger" and "junk" not in s["labels"] and "job" not in s["labels"]
    assert s["points"] == [[100, 1.5], [105, None], [110, None]]


def test_capture_logs_sorts_and_drops_noise_labels(http):
    http["/loki/api/v1/query_range"] = {"data": {"result": [
        {"stream": {"service_name": "ledger", "severity_text": "ERROR", "host_name": "abc", "payment_id": "7"},
         "values": [["2000000000", "b"], ["1000000000", "a"]]},
    ]}}
    logs = telemetry.capture_logs(0, 3)
    assert [l["message"] for l in logs] == ["a", "b"]
    assert logs[0] == {"ts": 1.0, "service": "ledger", "level": "error", "message": "a", "attrs": {"payment_id": "7"}}


def _tempo_trace():
    def kv(k, v):
        return {"key": k, "value": {"stringValue": v}}
    return {"batches": [{
        "resource": {"attributes": [kv("service.name", "ledger")]},
        "scopeSpans": [{"spans": [
            {"spanId": "s1", "parentSpanId": "", "name": "POST /entries", "startTimeUnixNano": "1000000000", "endTimeUnixNano": "1250000000",
             "status": {"code": "STATUS_CODE_ERROR", "message": "deadlock detected"}, "attributes": [kv("http.route", "/entries"), kv("noise", "x")]},
            {"spanId": "s2", "parentSpanId": "s1", "name": "POST", "startTimeUnixNano": "1000000000", "endTimeUnixNano": "1001000000",
             "status": {}, "attributes": [kv("server.address", "lgtm")]},
        ]}],
    }]}


def test_fetch_trace_flattens_spans_and_skips_exporter(http):
    http["/api/traces/"] = _tempo_trace()
    spans = telemetry._fetch_trace("t1")
    assert len(spans) == 1
    s = spans[0]
    assert s["service"] == "ledger" and s["parent_id"] is None and s["status"] == "error"
    assert s["duration_ms"] == 250.0 and s["attrs"] == {"http.route": "/entries"} and s["status_message"] == "deadlock detected"


def test_capture_traces_dedupes_and_adds_a_baseline(http):
    queries = []

    def search(params):
        queries.append((params["q"], params["end"]))
        return {"traces": [{"traceID": "t1"}, {"traceID": "t2"}]}
    http["/api/search"] = search
    http["/api/traces/"] = _tempo_trace()
    spans = telemetry.capture_traces(100, 200, baseline_end=150)
    assert sorted({s["trace_id"] for s in spans}) == ["t1", "t2"] and len(spans) == 2
    assert ("{ }", 151) in queries and len(queries) == 4
