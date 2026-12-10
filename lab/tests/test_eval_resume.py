import json

from pagerless import campaign, evals, llm
from pagerless.evals import grade


def fake_investigate(fail_after):
    calls = []

    def run(incident_id, agent, model, on_step=None):
        calls.append(incident_id)
        if len(calls) > fail_after:
            raise llm.QuotaExhausted("429 quota used up (GenerateRequestsPerDayPerProjectPerModel-FreeTier)")
        truth = campaign.load_truth(incident_id)
        answer = {"root_causes": [{"component": f["culprit"], "category": f["category"]} for f in truth["faults"]], "evidence": []}
        return {"incident": incident_id, "truth": truth["faults"], "grade": grade(answer, truth, {}),
                "run": {"answer": answer, "steps": [{"kind": "final"}], "tool_calls": 1, "input_tokens": 10, "output_tokens": 5, "cost_inr": 0.0, "seconds": 0.1, "error": ""}}
    return run, calls


def test_quota_stops_the_run_and_the_next_run_resumes(monkeypatch, tmp_path):
    monkeypatch.setattr(evals, "RESULTS", tmp_path)
    ids = campaign.list_incidents()[:6]
    if len(ids) < 6:
        return  # needs the recorded incidents
    run, calls = fake_investigate(fail_after=3)
    monkeypatch.setattr(evals, "investigate", run)
    out = evals.run_eval("agent", "gemini:x", limit=6, rpm=0)
    saved = json.loads((tmp_path / "agent__gemini_x.json").read_text())
    assert saved["complete"] is False
    assert out["summary"]["incidents"] == 3  # quota failures are not scored as wrong answers
    assert len(calls) == 4  # stopped after the first quota error instead of burning through the rest

    run2, calls2 = fake_investigate(fail_after=100)
    monkeypatch.setattr(evals, "investigate", run2)
    out2 = evals.run_eval("agent", "gemini:x", limit=6, rpm=0)
    assert sorted(calls2) == sorted(ids[3:])  # only the missing ones
    assert out2["complete"] and out2["summary"]["incidents"] == 6 and out2["summary"]["accuracy"] == 1.0
