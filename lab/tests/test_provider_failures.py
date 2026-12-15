"""What happens when the model provider fails or cuts a reply short in the
middle of an investigation.

Before: any provider error inside the agent's MCP session came out as
"ExceptionGroup: unhandled errors in a TaskGroup", the investigation's progress
was thrown away, and a used-up daily quota was not recognised, so the eval kept
going. A thinking model that spent its whole output cap on reasoning returned
no text and was graded as a wrong answer.
"""

import asyncio
import json

import httpx
import pytest

from pagerless import agent, evals, llm
from pagerless.agent import investigate, single_prompt

FINAL = {
    "summary": "Ledger deadlocks.",
    "root_causes": [{"component": "ledger", "category": "deadlock", "explanation": "lock order changed"}],
    "evidence": [{"result": "r1", "quote": "deadlock"}],
    "confidence": 0.8,
    "suggested_fix": {"action": "rollback", "target": "ledger", "description": "Roll back ledger"},
}


class Flaky(llm.Provider):
    """Plays a script; an exception in the script is raised instead of replying."""

    def __init__(self, script):
        super().__init__("scripted:x", [])
        self.script = list(script)
        self.calls = 0
        self.caps = []

    def complete(self, system, messages):
        self.calls += 1
        self.caps.append(self.max_output_tokens)
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, llm.Reply):
            return step
        if "final" in step:
            return llm.Reply(text="```json\n" + json.dumps(step["final"]) + "\n```", output_tokens=10)
        return llm.Reply(tool_calls=[llm.ToolCall(f"c{len(messages)}", step["tool"], step.get("args", {}))], output_tokens=5)


@pytest.fixture
def provider(monkeypatch):
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)
    monkeypatch.setattr(agent.asyncio, "sleep", fake_sleep)

    def install(script):
        p = Flaky(script)
        monkeypatch.setattr(llm, "make_provider", lambda model, with_tools=True, tools=None: p)
        return p, sleeps
    return install


def test_provider_outage_mid_investigation_keeps_progress(provider, snapshot):
    p, sleeps = provider([{"tool": "get_alert"}, {"tool": "error_summary"},
                          llm.ProviderUnavailable("503 from model provider: overloaded"),
                          {"tool": "list_deploys"}, {"final": FINAL}])
    run, inv = asyncio.run(investigate(snapshot, "scripted:x"))
    assert run.error == "" and run.answer == FINAL
    assert [s.name for s in run.steps if s.kind == "tool"] == ["get_alert", "error_summary", "list_deploys"]
    assert sleeps == [agent.TURN_RETRY_WAITS[0]]


def test_lasting_outage_raises_the_real_error_not_an_exception_group(provider, snapshot):
    p, sleeps = provider([{"tool": "get_alert"}] + [llm.ProviderUnavailable("503 from model provider: overloaded")] * 3)
    with pytest.raises(llm.ProviderUnavailable, match="503"):
        asyncio.run(investigate(snapshot, "scripted:x"))
    assert sleeps == list(agent.TURN_RETRY_WAITS)


def test_no_pause_that_would_overrun_the_deadline(provider, snapshot):
    p, sleeps = provider([llm.ProviderUnavailable("timed out")])
    with pytest.raises(llm.ProviderUnavailable):
        asyncio.run(investigate(snapshot, "scripted:x", deadline_s=30))
    assert sleeps == []


def test_quota_exhausted_is_raised_at_once_and_stops_the_eval(provider, snapshot, tmp_path, monkeypatch, capsys):
    p, sleeps = provider([{"tool": "get_alert"}, llm.QuotaExhausted("429 quota used up (PerDay)")])
    with pytest.raises(llm.QuotaExhausted):
        asyncio.run(investigate(snapshot, "scripted:x"))
    assert sleeps == []

    # Through the eval runner, with the real agent: the quota stop is recognised.
    monkeypatch.setattr(evals, "RESULTS", tmp_path)
    p, _ = provider([llm.QuotaExhausted("429 quota used up (PerDay)")] * 10)
    out = evals.run_eval("agent", "scripted:x", limit=2, name="scratch-quota", quiet=True, workers=1)
    errors = [r["run"]["error"] for r in out["rows"]]
    assert errors == ["QuotaExhausted: 429 quota used up (PerDay)"]  # the second incident never started
    assert "daily quota is used up" in capsys.readouterr().out


def test_other_errors_are_not_retried(provider, snapshot):
    p, sleeps = provider([RuntimeError("Set GEMINI_API_KEY to use Gemini models")])
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        asyncio.run(investigate(snapshot, "scripted:x"))
    assert sleeps == [] and p.calls == 1


def test_failed_tool_call_has_no_result_id(provider, snapshot):
    p, _ = provider([{"tool": "get_alert"}, {"tool": "get_trace"}, {"tool": "no_such_tool"}, {"final": FINAL}])
    run, inv = asyncio.run(investigate(snapshot, "scripted:x"))
    ids = [s.result_id for s in run.steps if s.kind == "tool"]
    # Before, both failed calls were labelled r1, so a quote could cite the wrong text.
    assert ids == ["r1", "", ""]


def test_cut_off_answer_is_asked_again_with_a_bigger_cap(provider, snapshot):
    cut = llm.Reply(text="", output_tokens=4093, truncated=True)
    p, _ = provider([cut, {"final": FINAL}])
    run, _ = asyncio.run(single_prompt(snapshot, "scripted:x"))
    assert run.answer == FINAL and run.error == ""
    assert p.caps == [llm.MAX_OUTPUT_TOKENS, llm.MAX_OUTPUT_TOKENS_RETRY]
    assert run.output_tokens == 4093 + 10
    assert p.max_output_tokens == llm.MAX_OUTPUT_TOKENS  # restored afterwards


def test_cut_off_twice_is_graded_as_no_answer(provider, snapshot):
    cut = llm.Reply(text='```json\n{"summary": "half', output_tokens=4093, truncated=True)
    p, _ = provider([cut, cut])
    run, _ = asyncio.run(single_prompt(snapshot, "scripted:x"))
    assert run.answer is None and p.calls == 2


@pytest.fixture
def fake_http(monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    monkeypatch.setattr(llm, "_rpm", 0.0)

    def install(handler):
        monkeypatch.setattr(llm, "_client", httpx.Client(transport=httpx.MockTransport(handler)))
    return install


@pytest.mark.parametrize("model,env,body", [
    ("gemini:gemma-4-31b-it", "GEMINI_API_KEY",
     {"candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True}]}, "finishReason": "MAX_TOKENS"}],
      "usageMetadata": {"promptTokenCount": 9000, "candidatesTokenCount": 0, "thoughtsTokenCount": 4093}}),
    ("groq:openai/gpt-oss-120b", "GROQ_API_KEY",
     {"choices": [{"message": {"role": "assistant", "content": "{\"summ"}, "finish_reason": "length"}], "usage": {}}),
    ("anthropic:claude-haiku-5-5", "ANTHROPIC_API_KEY",
     {"content": [{"type": "text", "text": "{\"summ"}], "stop_reason": "max_tokens", "usage": {}}),
])
def test_providers_report_cut_off_replies(fake_http, monkeypatch, model, env, body):
    monkeypatch.setenv(env, "k")
    fake_http(lambda r: httpx.Response(200, json=body))
    assert llm.make_provider(model, with_tools=False).complete("s", [{"role": "user", "content": "x"}]).truncated


@pytest.mark.parametrize("status,kind", [(503, llm.ProviderUnavailable), (429, llm.ProviderUnavailable), (400, RuntimeError)])
def test_post_marks_temporary_failures(fake_http, status, kind):
    fake_http(lambda r: httpx.Response(status, json={"error": {"code": status}}))
    with pytest.raises(kind) as e:
        llm._post("https://x/y", {}, {})
    assert (e.type is llm.ProviderUnavailable) == (kind is llm.ProviderUnavailable)


def test_waiting_on_the_rate_cap_does_not_count_against_the_time_limit(provider, snapshot, monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)

    class Paced(Flaky):
        def complete(self, system, messages):
            llm._pause(600)  # ten minutes queued behind the free key's rate cap
            return super().complete(system, messages)
    p = Paced([{"tool": "get_alert"}, {"tool": "error_summary"}, {"final": FINAL}])
    monkeypatch.setattr(llm, "make_provider", lambda model, with_tools=True, tools=None: p)
    run, _ = asyncio.run(investigate(snapshot, "scripted:x", deadline_s=60))
    assert run.error == "" and run.answer == FINAL


def test_hitting_the_time_limit_is_not_scored(provider, snapshot, monkeypatch):
    from pagerless import campaign
    provider([{"tool": "get_alert"}] * 5)
    monkeypatch.setattr(evals, "_deadline_s", -1.0)
    row = evals.investigate(campaign.list_incidents()[0], "agent", "scripted:x")
    assert row["infra_error"] and row["run"]["error"].startswith("gave up")
    assert evals.is_infra_error({"run": {"error": "gave up after 1540s", "answer": None, "steps": [{"kind": "tool"}]}})


def test_regrade_rebuilds_cut_off_single_prompt_digests():
    from pagerless import campaign
    from pagerless.agent import single_prompt_digest
    # An incident whose digest has text past 3000 characters, quoted there.
    for iid in campaign.list_incidents():
        _, parts = single_prompt_digest(campaign.load_snapshot(iid))
        long = next((r for r in parts if len(r.text) > 3500), None)
        late = [l.strip()[:80] for l in (long.text[3000:].splitlines() if long else []) if len(l.strip()) > 20 and l.strip()[:80] not in long.text[:3000]]
        if late:
            break
    quote = late[0]
    truth = campaign.load_truth(iid)
    answer = {"root_causes": [{"component": f["culprit"], "category": f["category"]} for f in truth["faults"]],
              "evidence": [{"result": long.id, "quote": quote}]}
    steps = [{"kind": "tool", "name": r.tool, "args": {}, "result_id": r.id, "text": f"[{r.id}] {r.text[:3000]}"} for r in parts]
    row = {"incident": iid, "truth": truth["faults"], "grade": evals.grade(answer, truth, {s["result_id"]: s["text"] for s in steps}),
           "run": {"answer": answer, "steps": steps}}
    assert row["grade"]["evidence_verified"] == 0  # what the old files say
    evals.regrade_rows([row])
    assert row["grade"]["evidence_verified"] == 1
    assert len(next(s for s in steps if s["result_id"] == long.id)["text"]) > 3000  # the console sees it too
