import asyncio
import json

from pagerless import llm
from pagerless.agent import extract_json, investigate, validate
from pagerless.evals import grade
from pagerless.triage import run_triage

FINAL = {
    "summary": "Ledger v1.12.0 locks balances in conflicting order; postings deadlock and payments fail.",
    "root_causes": [{"component": "ledger", "category": "deadlock", "explanation": "lock order changed"}],
    "evidence": [{"result": "r2", "quote": "ledger posting failed: deadlock detected"}, {"result": "r3", "quote": "[ledger] deploy v1.12.0"}],
    "confidence": 0.8,
    "suggested_fix": {"action": "rollback", "target": "ledger", "description": "Roll back ledger to v1.11.0"},
}


def scripted(monkeypatch, steps):
    real = llm.make_provider
    monkeypatch.setattr(llm, "make_provider", lambda model, with_tools=True, tools=None: llm.Scripted("scripted:x", tools or [], steps))
    return real


def test_agent_loop_over_mcp_and_grading(monkeypatch, snapshot, truth):
    scripted(monkeypatch, [{"tool": "get_alert"}, {"tool": "error_summary"}, {"tool": "list_deploys"}, {"final": "```json\n" + json.dumps(FINAL) + "\n```"}])
    run, inv = asyncio.run(investigate(snapshot, "scripted:x"))
    assert run.error == ""
    assert run.tool_calls == 3
    assert [s.name for s in run.steps if s.kind == "tool"] == ["get_alert", "error_summary", "list_deploys"]
    g = grade(run.answer, truth, {r.id: r.text for r in inv.results})
    assert g["correct"] and g["evidence_closure"]


def test_budget_is_enforced(monkeypatch, snapshot):
    scripted(monkeypatch, [{"tool": "get_alert"}] * 20 + [{"final": json.dumps(FINAL)}])
    run, inv = asyncio.run(investigate(snapshot, "scripted:x", budget=4))
    assert len(inv.results) == 4
    assert run.tool_calls == 4
    # A model that keeps asking for tools after the budget gets no more results and no answer.
    assert run.answer is None and run.error


def test_invalid_answer_gets_repaired_then_given_up(monkeypatch, snapshot):
    bad = {**FINAL, "root_causes": [{"component": "kafka", "category": "gremlins"}]}
    scripted(monkeypatch, [{"final": json.dumps(bad)}] * 3)
    run, _ = asyncio.run(investigate(snapshot, "scripted:x"))
    assert run.answer is None and "invalid final answer" in run.error


def test_extract_and_validate():
    assert extract_json("noise ```json\n{\"a\": 1}\n``` more") == {"a": 1}
    assert extract_json("no json here") is None
    assert validate(FINAL) == []


def test_triage_baseline(snapshot, truth):
    run, inv = run_triage(snapshot)
    g = grade(run.answer, truth, {r.id: r.text for r in inv.results})
    assert run.answer["root_causes"][0]["component"] in ("ledger", "payments")
