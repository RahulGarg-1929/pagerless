"""The fault catalogue, the campaign plan and the helpers that keep recorded
incidents honest (red herrings, background history, reset clean-up)."""

import random

import pytest

from pagerless import campaign, faults
from pagerless.evals import CAUSE_TERMS


def test_every_fault_is_well_defined():
    assert len(faults.FAULTS) == 13
    for fid, f in faults.FAULTS.items():
        assert f.id == fid
        assert f.category in faults.CATEGORIES
        assert f.culprit in faults.COMPONENTS and f.culprit in f.accepted
        assert set(f.accepted) <= set(faults.COMPONENTS)
        assert callable(f.inject) and callable(f.clear) and f.title


def test_every_category_has_cause_terms():
    assert set(CAUSE_TERMS) == set(faults.CATEGORIES)
    assert all(CAUSE_TERMS[c] and all(t == t.lower() for t in CAUSE_TERMS[c]) for c in CAUSE_TERMS)


def test_pairs_use_real_faults_on_different_services():
    for a, b in faults.PAIRS:
        assert a in faults.FAULTS and b in faults.FAULTS
        assert faults.FAULTS[a].culprit != faults.FAULTS[b].culprit


def test_plan_is_deterministic_and_complete():
    ids = list(faults.FAULTS)
    p = campaign.plan(ids, runs=5, pairs=6, seed=7)
    assert p == campaign.plan(ids, runs=5, pairs=6, seed=7)
    assert len(p) == 13 * 5 + 6 == 71
    singles = [x[0] for x in p if len(x) == 1]
    assert all(singles.count(f) == 5 for f in ids)
    assert all(tuple(x) in faults.PAIRS for x in p if len(x) == 2)
    assert p != campaign.plan(ids, runs=5, pairs=6, seed=8)


@pytest.fixture
def recorded(monkeypatch):
    calls = []

    def record_deploy(service, kind, version, summary, ts=None):
        e = {"service": service, "kind": kind, "version": version, "summary": summary, "ts": ts}
        calls.append(e)
        return e

    def deploy_config(service, config, version, summary):
        e = {"service": service, "kind": "config", "version": version, "summary": summary, "config_after": config}
        calls.append(e)
        return e

    monkeypatch.setattr(faults.lab, "record_deploy", record_deploy)
    monkeypatch.setattr(faults.lab, "deploy_config", deploy_config)
    return calls


def test_red_herring_never_lands_on_a_culprit(recorded):
    rng = random.Random(1)
    for _ in range(200):
        culprits = rng.sample(["gateway", "payments", "ledger", "bank", "notifier"], 2)
        h = faults.red_herring(rng, culprits)
        assert h["service"] not in culprits


def test_red_herring_config_changes_are_harmless_keys(recorded):
    rng = random.Random(3)
    seen = [faults.red_herring(rng, []) for _ in range(100)]
    configs = [h for h in seen if h["kind"] == "config"]
    assert configs and all(set(h["config_after"]) <= {"webhookMaxRetries", "healthLogLevel"} for h in configs)


def test_no_red_herring_when_every_service_is_a_culprit(recorded):
    assert faults.red_herring(random.Random(0), ["gateway", "payments", "ledger", "bank", "notifier"]) is None


def test_background_history_is_old_and_in_order(recorded):
    history = faults.background_history(random.Random(5))
    assert len(history) == 2 and len({(h["service"], h["summary"]) for h in history}) == 2
    ages = [h["ts"] for h in history]
    assert ages == sorted(ages)
    import time
    assert all(150 <= time.time() - t <= 451 for t in ages)


def test_strip_reset_events_only_drops_updates_before_the_fault():
    snap = {"events": [
        {"event": "update", "ts": 10, "service": "gateway"},
        {"event": "oom", "ts": 11, "service": "notifier"},
        {"event": "update", "ts": 30, "service": "gateway"},
        {"event": "die", "ts": 31, "service": "notifier"},
    ]}
    assert campaign.strip_reset_events(snap, injected_at=20) == 1
    assert [e["ts"] for e in snap["events"]] == [11, 30, 31]
    assert campaign.strip_reset_events(snap, injected_at=20) == 0
