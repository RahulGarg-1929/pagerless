"""The improvement round: agent v2 (category guide + quote self-check), the
hybrid investigator, and the dev / test / new split the report uses."""

import asyncio
import json

from pagerless import evals, llm
from pagerless.agent import CATEGORY_GUIDE, investigate, system_prompt, unverified_quotes
from pagerless.faults import CATEGORIES

GOOD = {
    "summary": "Ledger deadlocks.",
    "root_causes": [{"component": "ledger", "category": "deadlock", "explanation": "lock order"}],
    "evidence": [{"result": "r1", "quote": "ledger posting failed: deadlock detected"}],
    "confidence": 0.8,
    "suggested_fix": {"action": "rollback", "target": "ledger", "description": "Roll back ledger"},
}
MADE_UP = {**GOOD, "evidence": [{"result": "r1", "quote": "ledger lock wait timeout exceeded"}]}


def scripted(monkeypatch, steps):
    seen = []

    def make(model, with_tools=True, tools=None):
        p = llm.Scripted("scripted:x", tools or [], steps)
        real = p.complete
        p.complete = lambda system, messages: (seen.append((system, [dict(m) for m in messages])), real(system, messages))[1]
        return p
    monkeypatch.setattr(llm, "make_provider", make)
    return seen


def test_guide_covers_every_category_and_keeps_the_answer_format():
    assert set(CATEGORY_GUIDE) == set(CATEGORIES)
    v2 = system_prompt(2).format(budget=12)
    assert "pick by the mechanism" in v2 and '"root_causes"' in v2 and "at most 12 tool calls" in v2
    assert system_prompt(1).format(budget=12) != v2


def test_v2_asks_once_for_exact_quotes(monkeypatch, snapshot):
    seen = scripted(monkeypatch, [{"tool": "error_summary"}, {"final": json.dumps(MADE_UP)}, {"final": json.dumps(GOOD)}])
    run, inv = asyncio.run(investigate(snapshot, "scripted:x", version=2))
    assert run.answer == GOOD
    assert "not in the results they cite" in seen[-1][1][-1]["content"]
    assert any(s.kind == "thought" and s.text.startswith("Self-check") for s in run.steps)
    assert unverified_quotes(run.answer, {r.id: r.text for r in inv.results}) == []


def test_v2_keeps_a_still_wrong_answer_after_one_check(monkeypatch, snapshot):
    scripted(monkeypatch, [{"tool": "error_summary"}, {"final": json.dumps(MADE_UP)}, {"final": json.dumps(MADE_UP)}])
    run, _ = asyncio.run(investigate(snapshot, "scripted:x", version=2))
    assert run.answer == MADE_UP  # graded as it is; the grader catches the quote


def test_v1_does_not_self_check(monkeypatch, snapshot):
    scripted(monkeypatch, [{"tool": "error_summary"}, {"final": json.dumps(MADE_UP)}])
    run, _ = asyncio.run(investigate(snapshot, "scripted:x"))
    assert run.answer == MADE_UP


def test_split():
    assert [evals.split(i) for i in ("inc-001-x", "inc-002-x", "inc-071-x", "inc-072-x", "inc-101-x")] == ["dev", "test", "dev", "new", "new"]


def test_hybrid_trusts_only_its_rules(monkeypatch, tmp_path):
    from pagerless import campaign
    monkeypatch.setattr(evals, "RESULTS", tmp_path)
    ids = campaign.list_incidents()
    clock = next(i for i in ids if i.endswith("-clock_skew"))
    deadlock = next(i for i in ids if i.endswith("-deadlock"))
    # A stored agent-v2 run for the deadlock incident is reused, not paid for again.
    stored = evals.investigate(deadlock, "triage", "")
    stored["run"]["input_tokens"] = 1234
    (tmp_path / "agent-v2__scripted_x.json").write_text(json.dumps({"rows": [stored]}))
    row = evals.investigate(clock, "hybrid", "scripted:x")
    assert row["run"]["answer"]["rule"] == "errors:clock_skew" and row["run"]["input_tokens"] == 0 and row["grade"]["correct"]
    row = evals.investigate(deadlock, "hybrid", "scripted:x")
    assert row["reused"] == "agent-v2" and row["run"]["input_tokens"] == 1234
    s = evals.summarize([evals.investigate(clock, "hybrid", "scripted:x"), row])
    assert s["model_used"] == 0.5
