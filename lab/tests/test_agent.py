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


def test_provider_payloads_accept_mcp_schemas():
    from pagerless.llm import _json_schema
    mcp_style = {"name": "query_metric", "description": "d",
                 "schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}
    compact = {"name": "x", "description": "d", "params": {"name": ("string", True), "limit": ("integer", False)}}
    assert _json_schema(mcp_style)["required"] == ["name"]
    assert _json_schema(compact) == {"type": "object", "properties": {"name": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["name"]}


def _fake_post_for(kind, payloads):
    """A fake model that calls get_alert, then list_deploys, then answers."""
    def post(url, payload, headers, tries=4):
        payloads.append(json.loads(json.dumps(payload)))
        turn = len(payloads)
        if kind == "gemini":
            if turn == 1:
                parts = [{"functionCall": {"name": "get_alert", "args": {}}, "thoughtSignature": "sig-1"}]
            elif turn == 2:
                parts = [{"functionCall": {"name": "list_deploys", "args": {}}, "thoughtSignature": "sig-2"}]
            else:
                parts = [{"text": json.dumps(FINAL)}]
            return {"candidates": [{"content": {"role": "model", "parts": parts}}], "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5}}
        if kind == "anthropic":
            if turn < 3:
                name = "get_alert" if turn == 1 else "list_deploys"
                return {"content": [{"type": "tool_use", "id": f"tu{turn}", "name": name, "input": {}}], "usage": {}}
            return {"content": [{"type": "text", "text": json.dumps(FINAL)}], "usage": {}}
        if turn < 3:
            name = "get_alert" if turn == 1 else "list_deploys"
            return {"choices": [{"message": {"content": None, "tool_calls": [{"id": f"c{turn}", "type": "function", "function": {"name": name, "arguments": "{}"}}]}}]}
        return {"choices": [{"message": {"content": json.dumps(FINAL)}}]}
    return post


def test_real_providers_build_valid_requests(monkeypatch, snapshot):
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    for kind, model in [("gemini", "gemini:gemini-3.1-flash-lite"), ("anthropic", "anthropic:claude-haiku-4-5"), ("openai", "openai:gpt-4.1-mini")]:
        payloads = []
        monkeypatch.setattr(llm, "_post", _fake_post_for(kind, payloads))
        run, inv = asyncio.run(investigate(snapshot, model))
        assert run.error == "", (kind, run.error)
        assert run.tool_calls == 2 and run.answer
        first = payloads[0]
        if kind == "gemini":
            decls = first["tools"][0]["functionDeclarations"]
            assert any(d["name"] == "query_metric" and "name" in d["parameters"]["properties"] for d in decls)
            # thought signatures are replayed exactly as received
            model_turns = [c for c in payloads[2]["contents"] if c["role"] == "model"]
            assert [p.get("thoughtSignature") for c in model_turns for p in c["parts"]] == ["sig-1", "sig-2"]
        elif kind == "anthropic":
            assert any(t["name"] == "query_metric" and t["input_schema"]["properties"] for t in first["tools"])
        else:
            assert any(t["function"]["name"] == "query_metric" and t["function"]["parameters"]["properties"] for t in first["tools"])


def test_single_prompt_baseline_sees_a_digest(monkeypatch, snapshot, truth):
    from pagerless.agent import single_prompt
    final = dict(FINAL, evidence=[{"result": "r2", "quote": "ledger posting failed: deadlock detected"}, {"result": "r4", "quote": "[ledger] deploy v1.12.0"}])
    scripted(monkeypatch, [{"final": json.dumps(final)}])
    run, inv = asyncio.run(single_prompt(snapshot, "scripted:x"))
    assert [r.tool for r in inv.results] == ["recent_logs", "error_summary", "slow_operations", "list_deploys"]
    assert run.error == "" and run.tool_calls == 0
    g = grade(run.answer, truth, {r.id: r.text for r in inv.results})
    assert g["correct"] and g["evidence_closure"]
