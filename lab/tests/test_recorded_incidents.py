"""Integration tests over the 101 recorded incidents in the repository: the data
is sound, every tool works on every incident, and each one is solvable."""

import json

import pytest

from pagerless import campaign, faults
from pagerless.evals import CAUSE_TERMS, RESULTS, investigate
from pagerless.tools import Investigation

IDS = campaign.list_incidents()
pytestmark = pytest.mark.skipif(not IDS, reason="no recorded incidents")

# Every tool with arguments that make sense on any incident.
CALLS = [
    ("get_alert", {}), ("service_map", {}), ("list_metrics", {}), ("query_metric", {"name": "error_ratio"}),
    ("query_metric", {"name": "p99_latency_s", "filter": "gateway"}), ("error_summary", {}), ("search_logs", {"query": "fail"}),
    ("search_logs", {"service": "payments", "level": "error"}), ("slow_operations", {}), ("slow_operations", {"service": "ledger"}),
    ("slowest_traces", {"limit": 2}), ("failed_traces", {"limit": 2}), ("list_deploys", {}), ("diff_config", {"service": "payments"}),
    ("container_events", {}),
]


@pytest.fixture(scope="module")
def loaded():
    return {i: (campaign.load_snapshot(i), campaign.load_truth(i)) for i in IDS}


def test_the_set_covers_every_fault(loaded):
    seen = {f["fault"] for _, t in loaded.values() for f in t["faults"]}
    assert seen == set(faults.FAULTS)
    assert len(IDS) >= 70


@pytest.mark.parametrize("incident_id", IDS)
def test_incident_is_well_formed(loaded, incident_id):
    snap, truth = loaded[incident_id]
    alert = truth["alert"]
    assert alert and snap["alert"]["name"] == alert["name"]
    assert snap["window"]["start"] < truth["injected_at"] < alert["fired_at"] < snap["window"]["end"]
    assert alert["fired_at"] - truth["injected_at"] < 120, "the alert must follow the fault, not precede it"
    assert alert["name"] not in truth.get("already_firing", [])
    for f in truth["faults"]:
        assert f["category"] in faults.CATEGORIES and f["culprit"] in f["accepted_components"]
    assert snap["logs"] and snap["traces"] and snap["metrics"]
    assert all(snap["window"]["start"] - 1 <= l["ts"] <= snap["window"]["end"] + 1 for l in snap["logs"])
    assert not [e for e in snap["events"] if e["event"] == "update" and e["ts"] < truth["injected_at"]], "lab reset leaked into the incident"
    herring = truth.get("red_herring")
    if herring:
        assert herring["service"] not in {f["culprit"] for f in truth["faults"]}


@pytest.mark.parametrize("incident_id", IDS)
def test_every_tool_works_and_evidence_for_the_cause_exists(loaded, incident_id):
    snap, truth = loaded[incident_id]
    inv = Investigation(snap)
    texts = []
    for name, args in CALLS:
        r = inv.call(name, args)
        assert r.text and not r.text.startswith(("Unknown tool", "Bad arguments")), (name, r.text[:200])
        texts.append(r.text.lower())
    assert [r.id for r in inv.results] == [f"r{i + 1}" for i in range(len(CALLS))]
    everything = "\n".join(texts)
    # Solvable: for each injected fault, some tool output mentions its cause.
    # A fault marked masked_by left no trace because the other fault blocked
    # traffic first; the marker must be accurate in both directions.
    for f in truth["faults"]:
        found = any(t in everything for t in CAUSE_TERMS[f["category"]])
        if f.get("masked_by"):
            assert not found and f["masked_by"] in {g["fault"] for g in truth["faults"]}, f"{f['fault']} is marked masked but has evidence"
        else:
            assert found, f"no evidence for {f['fault']} in any tool output"


def test_stored_baseline_results_match_the_code():
    """results/triage.json must be what the current triage code produces."""
    path = RESULTS / "triage.json"
    if not path.exists():
        pytest.skip("no stored triage run")
    stored = {r["incident"]: r for r in json.loads(path.read_text())["rows"]}
    for i in IDS[:25]:
        fresh = investigate(i, "triage", "")
        assert fresh["grade"] == stored[i]["grade"], i
        assert fresh["run"]["answer"]["root_causes"] == stored[i]["run"]["answer"]["root_causes"], i
