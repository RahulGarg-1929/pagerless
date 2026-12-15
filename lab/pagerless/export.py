"""Writes what the console needs into console/public/data, as static JSON.

The console is a static site: it replays recorded incidents and recorded
investigations, so it can be hosted for free and needs no backend.
"""

from __future__ import annotations

import json
import shutil

from . import campaign
from .evals import RESULTS, incident_results, is_infra_error
from .lab import ROOT

OUT = ROOT / "console" / "public" / "data"
CHART_METRICS = ["requests_per_s", "error_ratio", "p99_latency_s"]


def _chart(snapshot: dict) -> dict:
    charts = {}
    for name in CHART_METRICS:
        m = snapshot["metrics"].get(name, {"series": [], "description": ""})
        charts[name] = {"description": m["description"], "series": [{"label": s["labels"].get("service", "all"), "points": s["points"]} for s in m["series"] if s["labels"].get("service") in ("gateway", "payments", "ledger", "bank", "notifier")]}
    return charts


def export_console() -> None:
    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "incidents").mkdir(parents=True)
    (OUT / "runs").mkdir()

    runs = []
    for p in incident_results(RESULTS):
        d = json.loads(p.read_text())
        if not d.get("rows") or not d.get("summary") or "smoke" in d["name"] or d["name"].startswith(("ci-", "scratch")):
            continue
        runs.append({"name": d["name"], "agent": d["agent"], "model": d["model"], "created": d["created"], "summary": d["summary"],
                     "incidents_total": d.get("incidents_total") or d["summary"]["incidents"],
                     # every incident was tried; the ones missing timed out on every attempt (not a run still going)
                     "tried_all": len(d["rows"]) >= (d.get("incidents_total") or d["summary"]["incidents"])})
        run_dir = OUT / "runs" / d["name"]
        run_dir.mkdir()
        for r in d["rows"]:
            if is_infra_error(r):
                continue  # never investigated (network or quota): shown as "not run"
            (run_dir / f"{r['incident']}.json").write_text(json.dumps(r, separators=(",", ":")))

    incidents = []
    for i in campaign.list_incidents():
        truth = campaign.load_truth(i)
        snap = campaign.load_snapshot(i)
        per_run = {}
        for run in runs:
            f = OUT / "runs" / run["name"] / f"{i}.json"
            if f.exists():
                row = json.loads(f.read_text())
                ans = row["run"]["answer"] or {}
                per_run[run["name"]] = {"correct": row["grade"]["correct"], "closure": row["grade"]["evidence_closure"], "causes": [f"{c.get('component')}/{c.get('category')}" for c in ans.get("root_causes", [])]}
        incidents.append({"id": i, "alert": truth["alert"], "faults": truth["faults"], "red_herring": truth.get("red_herring"), "runs": per_run})
        detail = {"id": i, "alert": truth["alert"], "faults": truth["faults"], "red_herring": truth.get("red_herring"), "window": snap["window"],
                  "charts": _chart(snap), "deploys": snap["deploys"], "events": snap["events"],
                  "counts": {"metrics": len(snap["metrics"]), "logs": len(snap["logs"]), "spans": len(snap["traces"]), "traces": len({s["trace_id"] for s in snap["traces"]})}}
        (OUT / "incidents" / f"{i}.json").write_text(json.dumps(detail, separators=(",", ":")))

    (OUT / "index.json").write_text(json.dumps({"runs": runs, "incidents": incidents}, indent=1))
    print(f"Wrote {len(incidents)} incidents and {len(runs)} runs to {OUT}")
