"""End to end against the running lab (Docker): traffic flows, a fault is
injected, the alert fires, the snapshot is recorded, the runbook script can
investigate it, and the system recovers. About four minutes.

Run with the lab up:  PAGERLESS_LIVE=1 .venv/bin/pytest tests/live -q   (or `make e2e`)
"""

import asyncio
import os
import random

import pytest

from pagerless import campaign, evals, faults, lab, telemetry
from pagerless.traffic import Traffic, run_for

pytestmark = pytest.mark.skipif(os.environ.get("PAGERLESS_LIVE") != "1", reason="needs the running lab: set PAGERLESS_LIVE=1")


def test_services_are_healthy():
    assert lab.healthy(timeout_s=60)


def test_payments_go_through():
    stats = asyncio.run(run_for(15, rps=20))
    total = sum(stats.values())
    assert total > 150, stats
    assert stats.get("200", 0) + stats.get("201", 0) > 0.9 * total, stats


def test_live_config_round_trip():
    try:
        lab.set_config("payments", "webhookMaxRetries", 9)
        assert lab.get_config("payments").get("webhookMaxRetries") == 9
    finally:
        lab.clear_config("payments")
    assert "webhookMaxRetries" not in lab.get_config("payments")


def test_record_and_investigate_one_incident(tmp_path, monkeypatch):
    monkeypatch.setattr(campaign, "INCIDENTS", tmp_path)

    async def go():
        traffic = Traffic(rps=25)
        traffic.start()
        try:
            truth = await campaign.run_incident("inc-e2e-clock_skew", ["clock_skew"], random.Random(1), log=print)
            await asyncio.sleep(20)
            quiet = await campaign.wait_quiet(120)
        finally:
            await traffic.stop()
        return truth, quiet, traffic.stats

    truth, quiet, stats = asyncio.run(go())
    assert truth["alert"], f"no alert fired; traffic {stats}"
    assert 0 < truth["alert"]["fired_at"] - truth["injected_at"] < faults.FAULTS["clock_skew"].alert_wait_s
    snap = campaign.load_snapshot("inc-e2e-clock_skew")
    assert snap["logs"] and snap["traces"] and snap["metrics"]
    assert any("token" in l["message"] for l in snap["logs"]), "the fault's own errors were captured"
    result = evals.investigate("inc-e2e-clock_skew", "triage", "")
    assert result["grade"]["correct"], result["run"]["answer"]
    assert quiet, f"still firing after the fault was cleared: {telemetry.firing_alerts()}"
