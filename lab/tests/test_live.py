"""Live mode and the approve flow, against a fake lab (no Docker, no model).

The real thing is exercised by hand with `make up && make live`; these tests
pin down the protocol the console relies on, the allow-list, and that the lab
is always put back to normal."""

import json

import pytest
from starlette.testclient import TestClient

from pagerless import faults, lab, live, llm, remediate, telemetry

FINAL = {
    "summary": "Ledger v1.12.0 deadlocks.",
    "root_causes": [{"component": "ledger", "category": "deadlock", "explanation": "lock order"}],
    "evidence": [{"result": "r1", "quote": "deadlock detected"}],
    "confidence": 0.9,
    "suggested_fix": {"action": "rollback", "target": "ledger", "description": "Roll back ledger to v1.11.0"},
}


@pytest.fixture
def fake_lab(monkeypatch, snapshot):
    did = []
    firing = {"now": []}

    clock = [1_900_000_000.0]

    async def virtual_sleep(s):
        clock[0] += s
    monkeypatch.setattr(live, "_sleep", virtual_sleep)
    monkeypatch.setattr(live, "_now", lambda: clock[0])
    monkeypatch.setattr(live, "HEALTHY_S", 0)
    monkeypatch.setattr(lab, "reset", lambda: did.append("reset"))
    monkeypatch.setattr(lab, "healthy", lambda timeout_s=120: True)
    monkeypatch.setattr(faults, "background_history", lambda rng: [])
    monkeypatch.setattr(telemetry, "firing_alerts", lambda: firing["now"])
    monkeypatch.setattr(telemetry, "check_alerts", lambda ignore=frozenset(): snapshot["alert"])
    monkeypatch.setattr(telemetry, "capture_snapshot", lambda *a, **k: snapshot)
    f = faults.FAULTS["deadlock"]
    monkeypatch.setattr(f, "inject", lambda rng: did.append("inject") or {})
    monkeypatch.setattr(f, "clear", lambda: did.append("clear"))
    monkeypatch.setattr(remediate, "RUN", {**remediate.RUN, "rollback": lambda t: did.append(f"rollback {t}") or f"Rolled back {t}"})
    script = [{"tool": "error_summary"}, {"final": "```json\n" + json.dumps(FINAL) + "\n```"}]
    monkeypatch.setattr(llm, "make_provider", lambda model, with_tools=True, tools=None: llm.Scripted("scripted:x", tools or [], list(script)))
    return did, firing


class FakeTraffic:
    def __init__(self, rps=25):
        pass

    def start(self):
        pass

    async def stop(self):
        pass


def events(resp):
    return [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: ")]


@pytest.fixture
def client(monkeypatch, fake_lab):
    monkeypatch.setattr(live, "Traffic", FakeTraffic)
    with TestClient(live.build_app("scripted:x", seed=1)) as c:
        yield c


@pytest.mark.parametrize("agent", ["agent-v2", "agent"])
def test_break_investigate_approve(client, fake_lab, agent):
    did, firing = fake_lab
    ev = events(client.post("/api/live/start", json={"fault": "deadlock", "agent": agent}))
    kinds = [e["type"] for e in ev]
    assert kinds[0] == "phase" and "alert" in kinds and kinds[-1] == "answer"
    assert kinds.index("alert") < kinds.index("step")
    # The fault is only named once the answer is in.
    assert not any("deadlock" in json.dumps(e) for e in ev[: kinds.index("answer")] if e["type"] != "step")
    answer = ev[-1]
    assert answer["grade"]["correct"] and answer["can_apply"] and answer["truth"][0]["fault"] == "deadlock"
    assert did == ["reset", "inject"]

    ev = events(client.post("/api/live/approve"))
    assert ev[0]["text"] == "Rolled back ledger"
    assert ev[-1] == {**ev[-1], "type": "done", "recovered": 10}  # clear at the first check, confirmed by the second
    assert did == ["reset", "inject", "rollback ledger", "clear"]

    # Nothing left to approve.
    assert events(client.post("/api/live/approve"))[0]["type"] == "error"


def test_cancel_puts_the_lab_back_without_a_fix(client, fake_lab):
    did, _ = fake_lab
    events(client.post("/api/live/start", json={"fault": "deadlock"}))
    ev = events(client.post("/api/live/cancel"))
    assert ev[-1]["type"] == "done" and ev[-1]["recovered"] is None
    assert did == ["reset", "inject", "clear"]


def test_fix_that_does_not_help_is_reported(client, fake_lab):
    did, firing = fake_lab
    events(client.post("/api/live/start", json={"fault": "deadlock"}))
    firing["now"] = [{"name": "PaymentFailureRate"}]
    ev = events(client.post("/api/live/approve"))
    assert ev[-1]["recovered"] is False
    assert did[-1] == "clear"  # cleaned up anyway


def test_status_and_unknown_fault(client):
    s = client.get("/api/live/status").json()
    assert s["lab"] and len(s["faults"]) == len(faults.FAULTS)
    assert events(client.post("/api/live/start", json={"fault": "gremlins"}))[0]["type"] == "error"


def test_only_local_pages_may_call_it(client):
    ok = client.get("/api/live/status", headers={"origin": "http://localhost:3001"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:3001"
    bad = client.get("/api/live/status", headers={"origin": "https://evil.example"})
    assert "access-control-allow-origin" not in bad.headers


@pytest.mark.parametrize("fix,ok", [
    ({"action": "rollback", "target": "payments"}, True),
    ({"action": "add_index", "target": "postgres"}, True),
    ({"action": "scale", "target": "gateway"}, True),
    ({"action": "rollback", "target": "bank"}, False),       # a partner's system
    ({"action": "contact_partner", "target": "bank"}, False),
    ({"action": "fix_code", "target": "payments"}, False),
    ({"action": "rm -rf", "target": "payments"}, False),
    ({"action": "restart", "target": "postgres"}, False),
    (None, False),
])
def test_allow_list(fix, ok):
    assert (remediate.check(fix) == "") == ok
