"""Runs incident campaigns: break the system, wait for an alert, record everything, repair.

    pagerless record --faults all --runs 6

Each incident goes through: reset -> at least 50 s of healthy traffic -> inject the
fault(s) (and maybe a harmless red-herring change) -> wait for an alert ->
keep recording 30 s -> snapshot -> repair.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import random
import time
from pathlib import Path

from . import faults, lab, telemetry
from .traffic import Traffic

INCIDENTS = lab.ROOT / "incidents"
# The two-fault held-out set (see faults.HELDOUT_PAIRS) lives in its own
# folder, so `make eval` and the headline table stay on the main 101.
HELDOUT = INCIDENTS / "heldout"
SETS = {"main": INCIDENTS, "heldout": HELDOUT}


def incident_dir(incident_id: str) -> Path:
    d = INCIDENTS / incident_id
    return d if d.exists() or not (HELDOUT / incident_id).exists() else HELDOUT / incident_id


def save_incident(incident_id: str, snapshot: dict | None, truth: dict, root: Path | None = None) -> None:
    d = (root or INCIDENTS) / incident_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "truth.json").write_text(json.dumps(truth, indent=2))
    if snapshot is not None:
        with gzip.open(d / "snapshot.json.gz", "wt") as f:
            json.dump(snapshot, f, separators=(",", ":"))


def load_snapshot(incident_id: str) -> dict:
    with gzip.open(incident_dir(incident_id) / "snapshot.json.gz", "rt") as f:
        return json.load(f)


def load_truth(incident_id: str) -> dict:
    return json.loads((incident_dir(incident_id) / "truth.json").read_text())


def list_incidents(only_alerted: bool = True, incident_set: str = "main") -> list[str]:
    root = SETS[incident_set]
    ids = sorted(p.name for p in root.iterdir() if (p / "truth.json").exists()) if root.exists() else []
    return [i for i in ids if not only_alerted or (root / i / "snapshot.json.gz").exists()]


def strip_reset_events(snapshot: dict, injected_at: float) -> int:
    """Drops container events caused by the lab's own reset before the fault
    (restoring the gateway's CPU limit), which are not part of the incident."""
    before = len(snapshot["events"])
    snapshot["events"] = [e for e in snapshot["events"] if not (e["event"] == "update" and e["ts"] < injected_at)]
    return before - len(snapshot["events"])


def tidy() -> int:
    """Applies strip_reset_events to every saved incident."""
    changed = 0
    for incident_id in list_incidents():
        snap, truth = load_snapshot(incident_id), load_truth(incident_id)
        if strip_reset_events(snap, truth["injected_at"]):
            save_incident(incident_id, snap, truth)
            changed += 1
    return changed


async def wait_quiet(max_s: float = 120) -> bool:
    """Waits until no alert is firing, so an incident never starts inside the last one."""
    deadline = time.time() + max_s
    while time.time() < deadline:
        if await asyncio.to_thread(telemetry.check_alerts) is None:
            return True
        await asyncio.sleep(5)
    return False


async def settle(log=print) -> None:
    """Quiet system or bust: if an alert is still firing after two minutes,
    restart every service and wait again."""
    if await wait_quiet():
        return
    firing = [a["name"] for a in await asyncio.to_thread(telemetry.firing_alerts)]
    log(f"  still firing after reset: {firing}; restarting services")
    await asyncio.to_thread(lab.restart_services)
    await asyncio.to_thread(lab.healthy)
    await asyncio.sleep(30)
    if not await wait_quiet():
        log(f"  still firing after restart: {[a['name'] for a in await asyncio.to_thread(telemetry.firing_alerts)]}")


async def run_incident(incident_id: str, fault_ids: list[str], rng: random.Random, log=print, root: Path | None = None) -> dict:
    await asyncio.to_thread(lab.reset)
    await asyncio.to_thread(faults.background_history, rng)
    await asyncio.sleep(25)
    await settle(log)
    await asyncio.to_thread(lab.refund_double_charges)
    await asyncio.sleep(25)

    window_start = time.time() - 60
    herring = None
    if rng.random() < 0.5:
        await asyncio.sleep(rng.uniform(0, 10))
        herring = await asyncio.to_thread(faults.red_herring, rng, [faults.FAULTS[f].culprit for f in fault_ids])
        await asyncio.sleep(rng.uniform(5, 25))

    already_firing = {a["name"] for a in await asyncio.to_thread(telemetry.firing_alerts)}
    if already_firing:
        log(f"  {incident_id}: ignoring alerts already firing before the fault: {sorted(already_firing)}")
    injected_at = time.time()
    params = {}
    for fid in fault_ids:
        params[fid] = await asyncio.to_thread(faults.FAULTS[fid].inject, rng)
    log(f"  {incident_id}: injected {fault_ids} {params}")

    alert = None
    wait_s = max(faults.FAULTS[f].alert_wait_s for f in fault_ids)
    while time.time() - injected_at < wait_s:
        await asyncio.sleep(5)
        alert = await asyncio.to_thread(telemetry.check_alerts, already_firing)
        if alert:
            break

    truth = {
        "id": incident_id,
        "faults": [
            {"fault": f, "category": faults.FAULTS[f].category, "culprit": faults.FAULTS[f].culprit, "accepted_components": faults.FAULTS[f].accepted, "title": faults.FAULTS[f].title, "params": params[f]}
            for f in fault_ids
        ],
        "injected_at": injected_at,
        "red_herring": herring,
        "alert": alert,
        "already_firing": sorted(already_firing),
    }
    snapshot = None
    if alert:
        log(f"  {incident_id}: alert {alert['name']} after {alert['fired_at'] - injected_at:.0f}s")
        await asyncio.sleep(30)
        window_end = time.time()
        await asyncio.sleep(8)  # let the last telemetry export land
        snapshot = await asyncio.to_thread(telemetry.capture_snapshot, incident_id, alert, window_start, window_end, injected_at)
        strip_reset_events(snapshot, injected_at)
        truth["window"] = snapshot["window"]
        log(f"  {incident_id}: snapshot {len(snapshot['logs'])} logs, {len(snapshot['traces'])} spans, {len(snapshot['deploys'])} deploys, {len(snapshot['events'])} events")
    else:
        log(f"  {incident_id}: no alert fired within {wait_s}s, kept as a miss")

    for fid in fault_ids:
        await asyncio.to_thread(faults.FAULTS[fid].clear)
    save_incident(incident_id, snapshot, truth, root)
    return truth


def plan(fault_ids: list[str], runs: int, pairs: int, seed: int, heldout_pairs: int = 0) -> list[list[str]]:
    """heldout_pairs records each of faults.HELDOUT_PAIRS that many times."""
    rng = random.Random(seed)
    items = [[f] for f in fault_ids for _ in range(runs)]
    items += [list(rng.choice(faults.PAIRS)) for _ in range(pairs)]
    items += [list(p) for p in faults.HELDOUT_PAIRS for _ in range(heldout_pairs)]
    rng.shuffle(items)
    return items


async def campaign(fault_ids: list[str], runs: int, pairs: int, seed: int, start_index: int | None = None, heldout_pairs: int = 0) -> None:
    rng = random.Random(seed)
    items = plan(fault_ids, runs, pairs, seed, heldout_pairs)
    # Numbering is by position in the plan, so a re-run with the same seed
    # resumes where an interrupted campaign stopped.
    n = start_index if start_index is not None else 1
    root = HELDOUT if heldout_pairs and not runs and not pairs else INCIDENTS
    traffic = Traffic(rps=25)
    traffic.start()
    try:
        for i, fids in enumerate(items):
            incident_id = f"inc-{n + i:03d}-{'+'.join(fids)}"
            if (root / incident_id / "truth.json").exists():
                print(f"[{i + 1}/{len(items)}] {incident_id}: already recorded, skipping", flush=True)
                continue
            print(f"[{i + 1}/{len(items)}] {incident_id}", flush=True)
            try:
                await run_incident(incident_id, fids, rng, log=lambda m: print(m, flush=True), root=root)
            except Exception as e:  # keep the campaign going; one broken run should not lose hours
                print(f"  {incident_id}: failed: {e}", flush=True)
                for fid in fids:
                    try:
                        await asyncio.to_thread(faults.FAULTS[fid].clear)
                    except Exception:
                        pass
    finally:
        await traffic.stop()
        await asyncio.to_thread(lab.reset)
