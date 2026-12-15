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
    assert [len(m["content"]) < 500 for m in view[1:]] == [True, True, False, False, False, False]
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
