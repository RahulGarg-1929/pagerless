"""The eval harness: replay recorded incidents, run an investigator, grade it.

Grading has two parts:
  1. Root cause: did the answer name the right component and category for
     every injected fault? (Components the fault could fairly be pinned on,
     such as "ledger" or "postgres" for a missing index, are all accepted.)
  2. Evidence: is every quote really in the tool result it cites, and does
     the evidence point at the cause rather than only the symptom?
     "Evidence closure" means both hold.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import campaign, llm
from .agent import investigate as agent_investigate
from .agent import single_prompt
from .lab import ROOT
from .triage import run_triage

RESULTS = ROOT / "results"

# Words that tie a quote to a cause, per category. A quote that contains one of
# these, or the culprit's name, counts as evidence about the cause.
CAUSE_TERMS = {
    "missing_index": ["index", "migration", "dedupe", "ledger_entries", "already-posted"],
    "connection_leak": ["connection", "pool", "waiting", "v2.8.0"],
    "dependency_latency": ["bank", "hdfc", "icici", "sbi", "charge"],
    "bad_config": ["banktimeoutms", "config", "timeout"],
    "retry_storm": ["retr", "backoff", "bank call"],
    "poison_message": ["message", "offset", "lag", "dead-letter"],
    "memory_leak": ["memory", "oom", "die", "restart", "rss"],
    "cache_eviction": ["cache", "hit", "miss", "maxmemory", "oom command"],
    "code_defect": ["double", "duplicate", "idempotency", "v2.9.0"],
    "rate_limited": ["rate limit", "429"],
    "network_latency": ["ledger", "toxiproxy", "network", "8666"],
    "deadlock": ["deadlock"],
    "cpu_throttling": ["cpu", "event loop", "event_loop", "update"],
    "clock_skew": ["token", "expired", "iat", "not yet valid", "server_time"],
}


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("\\\"", '"')).strip().lower().strip('"')


def grade(answer: dict | None, truth: dict, results: dict[str, str]) -> dict:
    if not answer:
        return {"correct": False, "matched": 0, "faults": len(truth["faults"]), "evidence_items": 0, "evidence_verified": 0, "evidence_closure": False}
    causes = answer.get("root_causes", [])
    matched = 0
    for f in truth["faults"]:
        if any(c.get("category") == f["category"] and c.get("component") in f["accepted_components"] for c in causes):
            matched += 1
    too_many = len(causes) > len(truth["faults"]) + 1
    correct = matched == len(truth["faults"]) and not too_many

    evidence = answer.get("evidence", []) or []
    verified = []
    for e in evidence:
        text = results.get(str(e.get("result", "")), "")
        q = norm(str(e.get("quote", "")))
        if len(q) >= 6 and q in norm(text):
            verified.append(q)
    all_verified = bool(evidence) and len(verified) == len(evidence)
    about_cause = all(
        any(f["culprit"] in q or any(t in q for t in CAUSE_TERMS[f["category"]]) for q in verified)
        for f in truth["faults"]
    )
    return {
        "correct": correct,
        "matched": matched,
        "faults": len(truth["faults"]),
        "evidence_items": len(evidence),
        "evidence_verified": len(verified),
        "evidence_closure": bool(all_verified and about_cause),
    }


def investigate(incident_id: str, agent: str, model: str, on_step=None) -> dict:
    snapshot = campaign.load_snapshot(incident_id)
    if agent == "triage":
        run, inv = run_triage(snapshot)
    elif agent == "single-prompt":
        run, inv = asyncio.run(single_prompt(snapshot, model))
    elif agent in ("agent", "agent-no-map"):
        run, inv = asyncio.run(agent_investigate(snapshot, model, use_service_map=agent == "agent", on_step=on_step))
    else:
        raise ValueError(f"unknown agent {agent}")
    truth = campaign.load_truth(incident_id)
    results = {r.id: r.text for r in inv.results}
    return {"incident": incident_id, "truth": truth["faults"], "grade": grade(run.answer, truth, results), "run": run.to_dict()}


def smoke_subset(ids: list[str], n: int = 20) -> list[str]:
    if len(ids) <= n:
        return ids
    step = len(ids) / n
    return [ids[int(i * step)] for i in range(n)]


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {}
    g = [r["grade"] for r in rows]
    runs = [r["run"] for r in rows]
    return {
        "incidents": n,
        "accuracy": round(sum(x["correct"] for x in g) / n, 3),
        "partial": round(sum(x["matched"] / x["faults"] for x in g) / n, 3),
        "evidence_closure": round(sum(x["evidence_closure"] for x in g) / n, 3),
        # The headline: right root cause AND evidence that holds up.
        "right_with_evidence": round(sum(x["correct"] and x["evidence_closure"] for x in g) / n, 3),
        # Share of all quoted evidence that is really in the cited result (1 - fabrication rate).
        "quotes_real": round(sum(x["evidence_verified"] for x in g) / max(1, sum(x["evidence_items"] for x in g)), 3),
        "answered": round(sum(1 for r in runs if r["answer"]) / n, 3),
        "avg_tool_calls": round(sum(r["tool_calls"] for r in runs) / n, 2),
        "avg_input_tokens": round(sum(r["input_tokens"] for r in runs) / n),
        "avg_output_tokens": round(sum(r["output_tokens"] for r in runs) / n),
        "inr_per_incident": round(sum(r["cost_inr"] for r in runs) / n, 4),
        "seconds_per_incident": round(sum(r["seconds"] for r in runs) / n, 2),
    }


def _step_line(step) -> str:
    if step.kind == "tool":
        args = ", ".join(f"{k}={v}" for k, v in step.args.items())
        return f"{step.result_id or '--'} {step.name}({args})"[:110]
    if step.kind == "final":
        return "final answer"
    if step.kind == "error":
        return "unusable answer"
    return "thinking"


def run_eval(agent: str, model: str, limit: int = 0, smoke: bool = False, name: str = "", workers: int = 0, rpm: float = -1, quiet: bool = False) -> dict:
    ids = campaign.list_incidents()
    if smoke:
        ids = smoke_subset(ids)
    if limit:
        ids = ids[:limit]
    label = name or f"{agent}__{model.replace(':', '_').replace('/', '_')}" + ("__smoke" if smoke else "")
    if agent == "triage":
        label = name or ("triage__smoke" if smoke else "triage")
    uses_model = agent != "triage"
    if workers <= 0:
        # Free-tier keys allow only a few requests a minute; parallel workers just queue on the limit.
        workers = 1 if uses_model else 4
    if rpm < 0:
        rpm = 14 if model.startswith("gemini:") else 0
    llm.set_rpm(rpm if uses_model else 0)
    print(f"Evaluating {agent} ({model if uses_model else 'no model'}) on {len(ids)} incidents -> results/{label}.json", flush=True)
    if uses_model:
        print(f"  {workers} worker(s), " + (f"at most {rpm:g} model requests a minute (--rpm 0 to lift)" if rpm else "no request cap"), flush=True)

    total = len(ids)
    done = 0
    lock = threading.Lock()

    def say(msg: str) -> None:
        with lock:
            print(msg, flush=True)

    def one(i: str) -> dict:
        t = time.time()
        on_step = None
        if uses_model and not quiet:
            say(f"  ...  {i}")
            on_step = lambda st: say(f"         {i[:7]} {_step_line(st)}  ({time.time() - t:.0f}s)")
        try:
            return investigate(i, agent, model, on_step=on_step)
        except Exception as e:  # a crashed investigation is a wrong answer, not a crashed eval
            truth = campaign.load_truth(i)
            return {"incident": i, "truth": truth["faults"], "grade": grade(None, truth, {}), "run": {"answer": None, "steps": [], "tool_calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_inr": 0.0, "seconds": round(time.time() - t, 1), "error": str(e)[:500]}}

    t0 = time.time()
    rows: list[dict] = []
    with ThreadPoolExecutor(max(1, workers)) as pool:
        futures = [pool.submit(one, i) for i in ids]
        for fut in as_completed(futures):
            row = fut.result()
            rows.append(row)
            done += 1
            g = row["grade"]
            mark = "ok  " if g["correct"] else "MISS"
            causes = [f"{c.get('component')}/{c.get('category')}" for c in (row["run"]["answer"] or {}).get("root_causes", [])]
            what = ", ".join(causes) or "ERROR " + row["run"].get("error", "")[:160]
            say(f"  {mark} [{done}/{total}] {row['incident']:38} -> {what}  evidence {g['evidence_verified']}/{g['evidence_items']}{' closed' if g['evidence_closure'] else ''}")
    rows.sort(key=lambda r: r["incident"])

    errors = [r for r in rows if r["run"].get("error")]
    if uses_model and errors and len(errors) == len(rows):
        print(f"\nEvery investigation failed. First error: {errors[0]['run']['error']}\nCheck the key and network with: pagerless check-model --model {model}", flush=True)
    out = {"agent": agent, "model": model if uses_model else None, "name": label, "created": time.strftime("%Y-%m-%d %H:%M:%S"), "wall_seconds": round(time.time() - t0, 1), "summary": summarize(rows), "rows": rows}
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / f"{label}.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out["summary"], indent=2))
    return out


def check_model(model: str) -> bool:
    """One tiny request, with timings, to tell key, network and rate-limit problems apart."""
    print(f"Checking {model} ...", flush=True)
    t = time.time()
    try:
        provider = llm.make_provider(model, with_tools=False)
        reply = provider.complete("Reply with the single word OK.", [{"role": "user", "content": "Are you there?"}])
    except Exception as e:
        print(f"FAILED after {time.time() - t:.1f}s: {e}", flush=True)
        return False
    print(f"OK in {time.time() - t:.1f}s: {reply.text.strip()[:80]!r} ({reply.input_tokens} tokens in, {reply.output_tokens} out)", flush=True)
    return True
