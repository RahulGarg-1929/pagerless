"""The residual-symptom check (agent-v3), its hybrid, and the two-fault stats.

The symptom tests run on real recorded incidents, so a change to the
detectors that breaks a case it used to get right shows up here."""

import asyncio
import json

import pytest

from pagerless import campaign, evals, llm, residual
from pagerless.agent import investigate
from pagerless.tools import Investigation

from test_improvements import GOOD, scripted


def inv(incident_id: str) -> Investigation:
    return Investigation(campaign.load_snapshot(incident_id))


def cause(fault: dict) -> dict:
    return {"component": fault["culprit"], "category": fault["category"]}


def required(incident_id: str) -> list[dict]:
    return [f for f in campaign.load_truth(incident_id)["faults"] if not f.get("masked_by")]


@pytest.mark.parametrize("incident_id", ["inc-004-bank_latency+memory_leak", "inc-063-missing_index+poison_message",
                                         "inc-085-connection_leak+network_latency", "inc-079-deadlock+clock_skew"])
def test_one_named_fault_leaves_the_other_unexplained(incident_id):
    a, b = required(incident_id)
    for named, missed in ((a, b), (b, a)):
        places = residual.leftover_places(inv(incident_id), [cause(named)])
        assert set(places) & set(missed["accepted_components"] + [missed["culprit"]]), (named["fault"], places)
    assert residual.unexplained(inv(incident_id), [cause(a), cause(b)]) == []


def test_main_set_rates_stay_where_they_were_tuned():
    """On the 101 it was tuned on: few false alarms, nearly every second fault flagged."""
    false_alarms = singles = flagged = directions = 0
    for i in campaign.list_incidents():
        if int(i[4:7]) > 101:
            continue  # held-out
        req = required(i)
        if len(req) == 1:
            singles += 1
            false_alarms += bool(residual.unexplained(inv(i), [cause(req[0])]))
        else:
            for named, missed in ((req[0], req[1]), (req[1], req[0])):
                directions += 1
                flagged += bool(set(residual.leftover_places(inv(i), [cause(named)])) & set(missed["accepted_components"]))
    assert singles == 88 and directions == 26
    assert false_alarms <= 3 and flagged >= 24


def test_symptoms_quote_tool_names_and_local_ones_need_their_own_cause():
    i = inv("inc-004-bank_latency+memory_leak")
    oom = next(s for s in residual.symptoms(i) if s.tool == "container_events")
    assert oom.where == "notifier" and oom.local
    assert not residual.explains("bank", oom) and residual.explains("notifier", oom)
    slow_bank = residual.Symptom("payments", False, "slow_operations", "x")
    assert residual.explains("bank", slow_bank)  # payments calls the bank
    assert not residual.explains("notifier", slow_bank)
    assert residual.explains("payments", residual.Symptom("bank", True, "error_summary", "x"), "retry_storm")


# Answers for inc-004 (slow bank + notifier memory leak) whose quotes are real.
BANK = {**GOOD, "root_causes": [{"component": "bank", "category": "dependency_latency", "explanation": "slow bank"}],
        "evidence": [{"result": "r1", "quote": "bank overloaded, shedding request"}]}
BOTH = {**BANK, "root_causes": BANK["root_causes"] + [{"component": "notifier", "category": "memory_leak", "explanation": "OOM"}],
        "evidence": BANK["evidence"] + [{"result": "r2", "quote": "[notifier] oom"}]}


def test_v3_looks_again_when_symptoms_are_left(monkeypatch):
    snap = campaign.load_snapshot("inc-004-bank_latency+memory_leak")
    seen = scripted(monkeypatch, [{"tool": "error_summary"}, {"final": json.dumps(BANK)},
                                  {"tool": "container_events"}, {"final": json.dumps(BOTH)}])
    run, inv = asyncio.run(investigate(snap, "scripted:x", version=3, budget=1))
    prompts = [m[-1]["content"] for _, m in seen]
    assert sum("does not explain them" in p for p in prompts) == 1
    assert any("in notifier" in p and "You have 5 more tool calls" in p for p in prompts)
    assert any(s.kind == "thought" and s.text.startswith("Residual check") for s in run.steps)
    assert run.tool_calls == 2 and run.answer == BOTH
    g = evals.grade(run.answer, campaign.load_truth("inc-004-bank_latency+memory_leak"), {r.id: r.text for r in inv.results})
    assert g["correct"] and g["matched"] == 2 and g["evidence_closure"]


def test_v3_answers_at_once_when_everything_is_explained(monkeypatch):
    snap = campaign.load_snapshot("inc-004-bank_latency+memory_leak")
    seen = scripted(monkeypatch, [{"tool": "error_summary"}, {"tool": "container_events"}, {"final": json.dumps(BOTH)}])
    run, _ = asyncio.run(investigate(snap, "scripted:x", version=3))
    assert run.answer == BOTH and len(seen) == 3


def test_v3_asks_only_once_and_v2_never(monkeypatch):
    snap = campaign.load_snapshot("inc-004-bank_latency+memory_leak")
    seen = scripted(monkeypatch, [{"tool": "error_summary"}] + [{"final": json.dumps(BANK)}] * 6)
    run, _ = asyncio.run(investigate(snap, "scripted:x", version=3))
    assert sum("does not explain them" in m[-1]["content"] for _, m in seen) == 1 and run.answer == BANK
    seen = scripted(monkeypatch, [{"tool": "error_summary"}] + [{"final": json.dumps(BANK)}] * 6)
    run, _ = asyncio.run(investigate(snap, "scripted:x", version=2))
    assert not any("does not explain them" in m[-1]["content"] for _, m in seen)


def test_v3_extra_calls_extend_the_budget(monkeypatch):
    snap = campaign.load_snapshot("inc-004-bank_latency+memory_leak")
    steps = [{"tool": "error_summary"}, {"final": json.dumps(BANK)}] + [{"tool": "container_events"}] * 5 + [{"final": json.dumps(BOTH)}]
    scripted(monkeypatch, steps)
    run, _ = asyncio.run(investigate(snap, "scripted:x", version=3, budget=1))
    assert run.tool_calls == 6 and run.answer is not None


def test_hybrid_v3_keeps_the_runbook_only_when_it_explains_everything(monkeypatch, tmp_path):
    monkeypatch.setattr(evals, "RESULTS", tmp_path)
    clock = next(i for i in campaign.list_incidents() if i.endswith("-clock_skew"))
    two = "inc-004-bank_latency+memory_leak"  # the runbook's OOM rule names only the memory leak
    stored = evals.investigate(two, "triage", "")
    stored["run"]["input_tokens"] = 99
    (tmp_path / "agent-v3__scripted_x.json").write_text(json.dumps({"rows": [stored]}))
    row = evals.investigate(clock, "hybrid-v3", "scripted:x")
    assert row["run"]["input_tokens"] == 0 and row["grade"]["correct"]
    row = evals.investigate(two, "hybrid-v3", "scripted:x")
    assert row["reused"] == "agent-v3" and row["run"]["input_tokens"] == 99


def test_two_fault_stats_and_split():
    t = campaign.load_truth("inc-004-bank_latency+memory_leak")["faults"]
    one = {"component": "bank", "category": "dependency_latency"}
    two = {"component": "notifier", "category": "memory_leak"}
    wrong = {"component": "gateway", "category": "cpu_throttling"}
    single = campaign.load_truth("inc-001-poison_message")["faults"]
    rows = [{"truth": t, "run": {"answer": {"root_causes": [one, two]}}},
            {"truth": t, "run": {"answer": {"root_causes": [one]}}},
            {"truth": single, "run": {"answer": {"root_causes": [{"component": "notifier", "category": "poison_message"}, wrong]}}}]
    s = evals.two_fault_stats(rows)
    assert (s["two_fault"], s["both"], s["one"], s["single_fault"], s["single_with_extra"], s["right_causes"], s["causes"]) == (2, 1, 1, 1, 1, 4, 5)
    assert evals.split("inc-102-a+b") == "heldout" and evals.split("inc-101-a") == "new"


def test_heldout_two_fault_set():
    """The 20 held-out incidents (10 pairs never in the main set), recorded
    after the check was written. Measured once, on 15 Dec: 37 of 38."""
    ids = campaign.list_incidents(incident_set="heldout")
    assert len(ids) == 20
    flagged = directions = 0
    for i in ids:
        req = required(i)
        if len(req) < 2:
            assert residual.unexplained(inv(i), [cause(req[0])]) == []
            continue
        for named, missed in ((req[0], req[1]), (req[1], req[0])):
            directions += 1
            flagged += bool(set(residual.leftover_places(inv(i), [cause(named)])) & set(missed["accepted_components"]))
        assert residual.unexplained(inv(i), [cause(f) for f in req]) == []
    assert directions == 38 and flagged >= 37
    assert evals.suite_items("heldout") == ids and len(evals.suite_items("twofault")) == 13
