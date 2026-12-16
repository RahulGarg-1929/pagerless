"""ITBench-AA adapter: grading, sandbox, and the agent loop on a tiny fake scenario."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from pagerless import itbench, llm

TRUTH = """
fault:
- entity: {name: load-generator-pod-1, group_id: load-generator-pod-1, kind: Pod}
  category: Change
groups:
- {id: load-generator-pod-1, kind: Pod, filter: ['load-generator-.*'], namespace: otel-demo, root_cause: true}
- {id: load-generator-service-1, kind: Service, filter: ['load-generator\\b'], namespace: otel-demo}
- {id: frontend-proxy-service-1, kind: Service, filter: ['frontend-proxy\\b'], namespace: otel-demo}
- {id: frontend-proxy-pod-1, kind: Pod, filter: ['frontend-proxy-.*'], namespace: otel-demo}
- {id: load-generator-deploy-1, kind: Deployment, filter: ['load-generator\\b'], namespace: otel-demo}
aliases:
- [load-generator-pod-1, load-generator-deploy-1]
"""


def truth():
    import yaml
    return yaml.safe_load(TRUTH)


def ent(kind, name):
    return {"kind": kind, "name": name}


def test_grade_exact_root_cause_scores_one():
    g = itbench.grade({"root_causes": [ent("Pod", "load-generator-7d5756fbd9-zzj4z")]}, truth())
    assert g["score"] == 1.0 and g["found_all"]


def test_grade_extra_entity_lowers_precision():
    g = itbench.grade({"root_causes": [ent("Pod", "load-generator-7d5756fbd9-zzj4z"), ent("Service", "frontend-proxy")]}, truth())
    assert g["score"] == 0.5


def test_grade_missing_root_cause_scores_zero():
    g = itbench.grade({"root_causes": [ent("Service", "frontend-proxy")]}, truth())
    assert g["score"] == 0.0 and g["missed"] == ["load-generator-pod-1"]


def test_grade_alias_counts_and_kind_is_strict():
    assert itbench.grade({"root_causes": [ent("Deployment", "load-generator")]}, truth())["score"] == 1.0
    g = itbench.grade({"root_causes": [ent("Service", "load-generator")]}, truth())
    assert g["score"] == 0.0 and g["lenient"] == 1.0


def test_grade_no_answer():
    assert itbench.grade(None, truth())["score"] == 0.0


@pytest.fixture
def scenario(tmp_path: Path) -> Path:
    scen = tmp_path / "sre" / "Scenario-1"
    (scen / "alerts").mkdir(parents=True)
    (scen / "metrics").mkdir()
    (scen / "ground_truth.yaml").write_text(TRUTH)
    (scen / "alerts" / "alerts_in_alerting_state_2025.json").write_text(json.dumps([{"labels": {"alertname": "RequestErrorRate", "service_name": "frontend-proxy"}}]))
    (scen / "k8s_objects_raw.tsv").write_text("timestamp\tkind\tname\tbody\n1\tPod\tload-generator-7d5756fbd9-zzj4z\t{users: 500}\n1\tService\tfrontend-proxy\t{}\n")
    (scen / "k8s_events_raw.tsv").write_text("timestamp\treason\tobject\tmessage\n2\tScalingReplicaSet\tload-generator\tScaled up replica set load-generator-7d5756fbd9 to 1\n")
    (scen / "otel_logs_raw.tsv").write_text("ts\tservice\tbody\n3\tfrontend-proxy\tupstream overflow 503\n")
    return scen


def scripted(monkeypatch, steps):
    monkeypatch.setattr(llm, "make_provider", lambda model, tools=None, with_tools=True: llm.Scripted(model, tools, steps))


def test_local_sandbox_hides_ground_truth(scenario):
    with itbench.LocalSandbox(scenario) as box:
        assert "ground_truth" not in box.run("ls -R")
        assert "load-generator" in box.run("grep -h load k8s_objects_raw.tsv")


def test_cap_cuts_long_output():
    out = itbench.cap("x\n" * 10000, 1000)
    assert len(out) < 1200 and "output cut" in out


def test_agent_answers_and_self_checks(monkeypatch, scenario):
    final_bad = {"summary": "s", "root_causes": [ent("Pod", "load-generator-xyz")], "evidence": [{"result": "r2", "quote": "not there at all"}]}
    final_ok = {"summary": "s", "root_causes": [ent("Pod", "load-generator-7d5756fbd9-zzj4z")],
                "evidence": [{"result": "r2", "quote": "Scaled up replica set load-generator-7d5756fbd9 to 1"}]}
    scripted(monkeypatch, [{"tool": "run_shell", "args": {"command": "grep -h Scal k8s_events_raw.tsv"}},
                           {"final": json.dumps(final_bad)}, {"final": json.dumps(final_ok)}])
    run = itbench.investigate(scenario, "scripted:x", sandbox=itbench.LocalSandbox)
    assert run["answer"]["root_causes"][0]["name"] == "load-generator-7d5756fbd9-zzj4z"
    assert any(s["kind"] == "thought" and "load-generator-xyz" in s["text"] for s in run["steps"])
    assert run["steps"][0]["name"] == "digest" and "RequestErrorRate" in run["steps"][0]["text"]
    assert run["quotes_real"] == [1, 1]


def test_old_results_are_trimmed_in_requests():
    msgs = [{"role": "user", "content": "go"}] + [{"role": "tool", "name": "run_shell", "tool_call_id": str(i), "content": "y" * 2000} for i in range(6)]
    view = itbench._view(msgs, True)
    assert [len(m["content"]) < 500 for m in view[1:]] == [True, True, True, False, False, False]
    assert all(len(m["content"]) == 2000 for m in msgs[1:])


def test_run_eval_writes_results_and_resumes(monkeypatch, scenario, tmp_path):
    monkeypatch.setattr(itbench, "RESULTS", tmp_path / "results")
    final = {"summary": "s", "root_causes": [ent("Pod", "load-generator-7d5756fbd9-zzj4z")], "evidence": []}
    scripted(monkeypatch, [{"final": json.dumps(final)}])
    s = itbench.run_eval("pagerless", "scripted:x", root=tmp_path, local=True, workers=1, rpm=0)
    assert s["score"] == 1.0 and s["tasks"] == 1
    data = json.loads((tmp_path / "results" / "itbench__pagerless__scripted_x.json").read_text())
    assert data["rows"][0]["scenario"] == "Scenario-1"
    s2 = itbench.run_eval("pagerless", "scripted:x", root=tmp_path, local=True, workers=1, rpm=0)
    assert s2["runs"] == 1


@pytest.mark.skipif(not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode, reason="needs Docker")
def test_docker_sandbox_has_no_network_and_no_truth(scenario):
    with itbench.Sandbox(scenario) as box:
        assert box.run("cat ground_truth.yaml").strip() in ("", "(no output)")
        assert "load-generator" in box.run("cat k8s_objects_raw.tsv")
        assert "rror" in box.run("python3 -c \"import urllib.request; urllib.request.urlopen('http://1.1.1.1', timeout=3)\"")
        assert "ead-only" in box.run("touch x")


# ---- 16 Dec fixes: wrapped truth files, the second snapshot format, Docker failures

WRAPPED_TRUTH = """
apiVersion: v1
kind: GroundTruth
metadata: {name: s3}
spec:
  groups:
    - filter: ['flagd-config\\b']
      id: flagd-config-1
      kind: ConfigMap
      namespace: otel-demo
      root_cause: true
    - {id: flagd-pod-1, kind: Pod, filter: ['flagd-.*'], namespace: otel-demo}
  aliases:
    - [flagd-pod-1]
"""


def test_grade_reads_truth_wrapped_in_spec():
    import yaml
    t = yaml.safe_load(WRAPPED_TRUTH)
    assert itbench.grade({"root_causes": [ent("ConfigMap", "flagd-config")]}, t)["score"] == 1.0
    g = itbench.grade({"root_causes": [ent("Pod", "flagd-86dff687b4-wtlq5")]}, t)
    assert g["root_causes"] == ["flagd-config-1"] and g["score"] == 0.0


def _tsv(path, header, rows):
    path.write_text("\t".join(header) + "\n" + "".join("\t".join(r) + "\n" for r in rows))


@pytest.fixture
def flat_scenario(tmp_path):
    """The second format: named columns, Kubernetes JSON in a body column."""
    scen = tmp_path / "sre" / "Scenario-3"
    (scen / "alerts").mkdir(parents=True)
    (scen / "metrics").mkdir()
    (scen / "ground_truth.yaml").write_text(WRAPPED_TRUTH)
    (scen / "alerts" / "alerts_at_2026-03-12T21-36-13.json").write_text(json.dumps(
        [{"labels": {"alertname": "RequestErrorRate", "namespace": "otel-demo", "service_name": "ad"}, "state": "firing", "activeAt": "2026-03-12T21:36:00Z"}]))
    cm = lambda v: json.dumps({"kind": "ConfigMap", "metadata": {"name": "flagd-config", "namespace": "otel-demo"},
                               "data": {"demo.flagd.json": json.dumps({"flags": {"adHighCpu": {"defaultVariant": v}}})}})
    _tsv(scen / "k8s_objects_raw.tsv", ["timestamp", "body", "namespace", "resource_type", "object_kind", "object_name", "api_version"],
         [["2026-03-12 21:30", cm("off"), "otel-demo", "configmaps", "ConfigMap", "flagd-config", "v1"],
          ["2026-03-12 21:35", cm("on"), "otel-demo", "configmaps", "ConfigMap", "flagd-config", "v1"]])
    _tsv(scen / "k8s_events_raw.tsv", ["timestamp", "namespace", "event_type", "reason", "message", "event_time", "event_count", "event_kind",
                                       "object_kind", "object_name", "object_namespace", "source_component"],
         [["2026-03-12 21:37", "otel-demo", "ADDED", "Unhealthy", "", "", "3", "Warning", "", "", "", ""],
          ["2026-03-12 21:37", "otel-demo", "ADDED", "Unhealthy", "Readiness probe failed", "", "3", "Warning", "Pod", "ad-85d5", "otel-demo", "kubelet"],
          ["2026-03-12 21:38", "otel-demo", "DELETED", "Unhealthy", "Readiness probe failed", "", "3", "Warning", "Pod", "ad-85d5", "otel-demo", "kubelet"],
          ["2026-03-12 21:30", "chaos-mesh", "ADDED", "ScalingReplicaSet", "Scaled down replica set x-1 from 1 to 0", "", "1", "Normal", "Deployment", "x", "chaos-mesh", "c"],
          ["2026-03-12 21:30", "otel-demo", "ADDED", "ScalingReplicaSet", "Scaled up replica set ad-1 from 0 to 1", "", "1", "Normal", "Deployment", "ad", "otel-demo", "c"]])
    _tsv(scen / "otel_traces_raw.tsv", ["timestamp", "trace_id", "span_id", "parent_span_id", "trace_state", "span_name", "span_kind",
                                        "service_name", "scope_name", "scope_version", "duration", "status_code", "status_message", "duration_ms"],
         [["t", "a", "b", "", "", "GetAds", "Server", "ad", "", "", "9", "Error", "", "9"]])
    (scen / "otel_logs_raw.tsv").write_text("timestamp\tseverity_text\tservice_name\tbody\n")
    return scen


def test_digest_reads_the_flat_format(flat_scenario):
    with itbench.LocalSandbox(flat_scenario) as box:
        d = box.run(itbench.digest_command(), timeout=60)
    assert "RequestErrorRate" in d and "otel-demo/ad" in d
    assert "ConfigMap otel-demo/flagd-config: 2 versions" in d and "adHighCpu.defaultVariant: off -> on" in d
    assert "Warning Unhealthy x3  Pod otel-demo/ad-85d5" in d and "ADDED" not in d and "DELETED" not in d
    assert d.index("Warning Unhealthy") < d.index("Normal ScalingReplicaSet") and "otel-demo/: " not in d
    assert "adHighCpu.defaultVariant = on" in d and "initial rollout: 1 deployments" in d
    assert "traces ad: 1 error spans of 1" in d
    assert "ground_truth" not in d and "Traceback" not in d


def test_digest_reads_the_otel_log_format(scenario):
    """The first format: OpenTelemetry log rows whose Body column is CSV-quoted Kubernetes JSON."""
    import csv
    header = ["Timestamp", "TimestampTime", "TraceId", "SpanId", "TraceFlags", "SeverityText", "SeverityNumber", "ServiceName", "Body"]
    pod = lambda restarts, reason: {"object": {"kind": "Pod", "metadata": {"name": "cart-1", "namespace": "otel-demo"},
                                               "spec": {"containers": [{"name": "cart", "resources": {"limits": {"memory": "64Mi" if reason else "1Gi"}}}]},
                                               "status": {"phase": "Running", "containerStatuses": [{"restartCount": restarts,
                                                          "lastState": {"terminated": {"reason": reason}} if reason else {}}]}}, "type": "MODIFIED"}
    event = {"object": {"apiVersion": "events.k8s.io/v1", "type": "Warning", "reason": "BackOff", "note": "Back-off restarting failed container",
                        "regarding": {"kind": "Pod", "name": "cart-1", "namespace": "otel-demo"}, "deprecatedCount": 4}}
    for name, rows in (("k8s_objects_raw.tsv", [pod(0, ""), pod(3, "OOMKilled")]), ("k8s_events_raw.tsv", [event])):
        with open(scenario / name, "w", newline="") as f:
            w = csv.writer(f, delimiter="\t")
            w.writerow(header)
            for i, b in enumerate(rows):
                w.writerow([f"2025-12-15 17:2{i}", "", "", "", "0", "", "0", "", json.dumps(b)])
    with itbench.LocalSandbox(scenario) as box:
        d = box.run(itbench.digest_command(), timeout=60)
    assert "Warning BackOff x4  Pod otel-demo/cart-1" in d
    assert "Pod otel-demo/cart-1: 2 versions" in d and "64Mi" in d
    assert "otel-demo/cart-1: phase=Running restarts=3 lastState.terminated=OOMKilled" in d
    assert "Traceback" not in d


def test_docker_failure_is_an_infra_error_not_a_score(monkeypatch, scenario, tmp_path):
    monkeypatch.setattr(itbench, "RESULTS", tmp_path / "results")
    monkeypatch.setattr(itbench, "docker_ok", lambda: True)

    class DeadDocker(itbench.LocalSandbox):
        def run(self, command, timeout=120):
            raise itbench.SandboxDown("Cannot connect to the Docker daemon at unix:///var/run/docker.sock")

    monkeypatch.setattr(itbench, "LocalSandbox", DeadDocker)
    scripted(monkeypatch, [{"final": "{}"}])
    s = itbench.run_eval("pagerless", "scripted:x", root=tmp_path, local=True, workers=1, rpm=0)
    assert s == {}
    rows = json.loads((tmp_path / "results" / "itbench__pagerless__scripted_x.json").read_text())["rows"]
    assert rows[0]["infra_error"] and "Docker daemon" in rows[0]["run"]["error"]


def test_docker_sandbox_raises_when_the_daemon_answer_is_an_error(monkeypatch):
    box = itbench.Sandbox(Path("/nonexistent"))
    monkeypatch.setattr(itbench, "_run", lambda cmd, timeout, cwd=None: "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?")
    with pytest.raises(itbench.SandboxDown):
        box.run("ls")


def test_old_agent_rows_are_not_resumed(monkeypatch, scenario, tmp_path):
    monkeypatch.setattr(itbench, "RESULTS", tmp_path / "results")
    (tmp_path / "results").mkdir()
    old = {"model": "scripted:x", "rows": [{"scenario": "Scenario-1", "repeat": 1, "grade": {"score": 0.0}, "run": {"answer": None}}]}
    (tmp_path / "results" / "itbench__pagerless__scripted_x.json").write_text(json.dumps(old))
    final = {"summary": "s", "root_causes": [ent("Pod", "load-generator-7d5756fbd9-zzj4z")], "evidence": []}
    scripted(monkeypatch, [{"final": json.dumps(final)}])
    assert itbench.run_eval("pagerless", "scripted:x", root=tmp_path, local=True, workers=1, rpm=0)["score"] == 1.0


def test_pattern_with_backspace_from_double_quoted_yaml():
    t = {"groups": [{"id": "c", "kind": "ConfigMap", "filter": ["flagd-config\b"], "root_cause": True}]}
    assert itbench.grade({"root_causes": [ent("ConfigMap", "flagd-config")]}, t)["score"] == 1.0
