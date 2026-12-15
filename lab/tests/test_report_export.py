"""Results files -> regrade -> results/README.md, the main README table and the
console's data folder, all in a temp folder."""

import json

import pytest

from pagerless import campaign, evals, export, report

IDS = campaign.list_incidents()[:3]
pytestmark = pytest.mark.skipif(len(IDS) < 3, reason="needs recorded incidents")


def _results_file(path, name, agent, model, rows, total=None):
    data = {"agent": agent, "model": model, "name": name, "created": "2026-12-10T00:00:00Z", "wall_seconds": 1.0,
            "summary": evals.summarize(rows), "rows": rows}
    if total:
        data["incidents_total"] = total
    path.joinpath(f"{name}.json").write_text(json.dumps(data))


@pytest.fixture
def results_dir(tmp_path, monkeypatch):
    res = tmp_path / "results"
    res.mkdir()
    (tmp_path / "README.md").write_text("# Pagerless\n\n<!-- RESULTS:START -->\nold\n<!-- RESULTS:END -->\n\nrest\n")
    for mod in (evals, report, export):
        monkeypatch.setattr(mod, "RESULTS", res)
    monkeypatch.setattr(export, "OUT", tmp_path / "console-data")
    monkeypatch.setattr(export.campaign, "list_incidents", lambda only_alerted=True: IDS)

    # ITBench-AA results sit in the same folder but have rows keyed by scenario.
    res.joinpath("itbench__pagerless__gemini_x.json").write_text(json.dumps(
        {"benchmark": "ITBench-AA public SRE tasks", "agent": "pagerless", "model": "gemini:x", "summary": {"score": 0.5},
         "rows": [{"scenario": "Scenario-1", "repeat": 1, "grade": {"score": 0.5}, "run": {"answer": None, "error": ""}}]}))
    triage = [evals.investigate(i, "triage", "") for i in IDS]
    _results_file(res, "triage", "triage", "", triage)
    # A model run that stopped early: one incident done, one never ran (network).
    done = dict(triage[0], run=dict(triage[0]["run"]))
    infra = {"incident": IDS[1], "truth": triage[1]["truth"], "grade": evals.grade(None, campaign.load_truth(IDS[1]), {}),
             "infra_error": True, "run": {"answer": None, "steps": [], "tool_calls": 0, "input_tokens": 0, "output_tokens": 0,
                                         "cost_inr": 0, "seconds": 0, "error": "ConnectError"}}
    _results_file(res, "agent__gemini_x", "agent", "gemini:x", [done, infra], total=3)
    # A finished run that tried every incident; one timed out on every attempt.
    v2_rows = [dict(triage[0], run=dict(triage[0]["run"])), dict(triage[2], run=dict(triage[2]["run"])), infra]
    _results_file(res, "agent-v2__gemini_x", "agent-v2", "gemini:x", v2_rows, total=3)
    _results_file(res, "smoke-triage", "triage", "", triage[:1])
    return tmp_path


def test_report_tables(results_dir):
    text = report.write_report()
    assert "| triage | triage | none | 3 |" in text
    assert "1 of 3 (partial)" in text
    header = None  # every row has as many cells as its table's header
    for line in text.splitlines():
        if not line.startswith("|"):
            header = None
        elif header is None:
            header = line.count("|")
        else:
            assert line.count("|") == header, line
    main = (results_dir / "README.md").read_text()
    assert "old" not in main and main.endswith("<!-- RESULTS:END -->\n\nrest\n")
    assert "AI agent with MCP tools (1 of 3 so far)" in main
    assert "**AI agent v2 (category guide, quote self-check)** (2 of 3; 1 timed out on every try)" in main
    assert "smoke" not in main.split("RESULTS:START")[1]
    svg = (results_dir / "docs" / "results.svg").read_text()
    assert svg.startswith("<svg") and "AI agent v2" in svg and "smoke" not in svg


def test_export_console(results_dir):
    export.export_console()
    out = results_dir / "console-data"
    index = json.loads((out / "index.json").read_text())
    assert [r["name"] for r in index["runs"]] == ["agent-v2__gemini_x", "agent__gemini_x", "triage"]
    assert {r["name"]: r["incidents_total"] for r in index["runs"]} == {"agent-v2__gemini_x": 3, "agent__gemini_x": 3, "triage": 3}
    assert {r["name"]: r["tried_all"] for r in index["runs"]} == {"agent-v2__gemini_x": True, "agent__gemini_x": False, "triage": True}
    assert [i["id"] for i in index["incidents"]] == IDS
    # The run that never reached incident 2 has no row for it: the console shows "not run".
    assert "agent__gemini_x" in index["incidents"][0]["runs"] and "agent__gemini_x" not in index["incidents"][1]["runs"]
    assert not (out / "runs" / "agent__gemini_x" / f"{IDS[1]}.json").exists()
    detail = json.loads((out / "incidents" / f"{IDS[0]}.json").read_text())
    assert set(detail["charts"]) == set(export.CHART_METRICS) and detail["counts"]["logs"] > 0


def test_regrade_is_a_no_op_when_truth_is_unchanged(results_dir):
    before = (results_dir / "results" / "triage.json").read_text()
    assert evals.regrade()["triage"] == 0
    assert (results_dir / "results" / "triage.json").read_text() == before


def test_regrade_picks_up_a_truth_change(results_dir, monkeypatch):
    real = campaign.load_truth
    # Pretend the first incident's fault was really a different category: the stored "right" answer becomes wrong.
    def changed(i):
        t = real(i)
        if i == IDS[0]:
            t["faults"] = [dict(f, category="deadlock") for f in t["faults"]]
        return t
    monkeypatch.setattr(evals.campaign, "load_truth", changed)
    stored = json.loads((results_dir / "results" / "triage.json").read_text())
    was_right = stored["rows"][0]["grade"]["correct"]
    n = evals.regrade()
    after = json.loads((results_dir / "results" / "triage.json").read_text())
    assert not after["rows"][0]["grade"]["correct"]
    assert after["rows"][0]["truth"][0]["category"] == "deadlock"
    assert n["triage"] == (1 if was_right else 0)
    assert after["summary"] == evals.summarize(after["rows"])
