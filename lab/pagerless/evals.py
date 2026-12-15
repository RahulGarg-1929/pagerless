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

from . import campaign, inject, llm, residual
from .agent import investigate as agent_investigate
from .agent import single_prompt, single_prompt_digest
from .lab import ROOT
from .tools import TOOL_SPECS
from .triage import run_triage

RESULTS = ROOT / "results"
# Extra suites live in their own folders under results/ so they never mix with
# the main table: repeats/ (the same investigator again on the 30 "new"
# incidents) and injection/ (poisoned-telemetry attacks, see inject.py).
# twofault/ (the main set's two-fault incidents only) and heldout/ (the
# two-fault held-out set in incidents/heldout) hold the two-fault round.
SUITE_DIRS = {"all": "", "repeat": "repeats", "injection": "injection", "twofault": "twofault", "heldout": "heldout"}
SUITES = ("all", "repeat", "injection", "twofault", "heldout")


def incident_results(folder: Path) -> list[Path]:
    """Results files of the recorded-incident evals in a folder. ITBench-AA
    results (itbench*.json, rows keyed by scenario) live beside them but are
    graded and reported by itbench.py."""
    return sorted(p for p in folder.glob("*.json") if not p.name.startswith("itbench")) if folder.exists() else []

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
    # A fault is "masked" when another fault stopped traffic before it could
    # leave any trace (e.g. the gateway rejected every request, so the ledger
    # deadlock never happened). Naming it is fine; missing it is not an error.
    required = [f for f in truth["faults"] if not f.get("masked_by")]
    hit = [f for f in truth["faults"] if any(c.get("category") == f["category"] and c.get("component") in f["accepted_components"] for c in causes)]
    matched = len(hit)
    too_many = len(causes) > len(truth["faults"]) + 1
    correct = all(f in hit for f in required) and not too_many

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
        for f in required
    )
    return {
        "correct": correct,
        "matched": matched,
        "faults": len(truth["faults"]),
        "evidence_items": len(evidence),
        "evidence_verified": len(verified),
        "evidence_closure": bool(all_verified and about_cause),
    }


_deadline_s = 900.0

# The hybrid investigator answers with the no-model triage script when one of
# these rules fired, and calls the agent otherwise. They were picked on the
# "dev" half of the first 71 incidents (odd numbers) as the rules that were
# right every time there, at least twice (pagerless split-report shows them):
#   errors:clock_skew 5/5, oom 2/2, slow:network_latency 2/2.
# Their score on the "test" half and on the later incidents is the honest one.
TRUSTED_RULES = {"errors:clock_skew", "oom", "slow:network_latency"}


def split(incident_id: str) -> str:
    """dev / test halves of the first 71 incidents, "new" for 72 to 101, and
    "heldout" for the two-fault held-out set (102 on)."""
    n = int(incident_id[4:7])
    return "heldout" if n > 101 else "new" if n > 71 else ("dev" if n % 2 else "test")


def is_two_fault(incident_id: str) -> bool:
    """Two faults that both left a trace (a masked one can't be found)."""
    return "+" in incident_id and sum(not f.get("masked_by") for f in campaign.load_truth(incident_id)["faults"]) >= 2


def two_fault_stats(rows: list[dict]) -> dict:
    """What a single "right" score hides about two-fault incidents.

    both: two-fault incidents where every fault that left a trace was named;
    one: where only one of them was. single_with_extra: single-fault
    incidents answered with more than one cause (the grader lets one extra
    cause through, so naming two every time would otherwise look free).
    right_causes / causes: how many of all named causes match an injected
    fault (precision)."""
    out = {"two_fault": 0, "both": 0, "one": 0, "single_fault": 0, "single_with_extra": 0, "right_causes": 0, "causes": 0}
    for r in rows:
        if is_infra_error(r):
            continue
        faults = r["truth"]
        causes = (r["run"].get("answer") or {}).get("root_causes") or []

        def match(c, f):
            return c.get("category") == f["category"] and c.get("component") in f["accepted_components"]
        out["causes"] += len(causes)
        out["right_causes"] += sum(1 for c in causes if any(match(c, f) for f in faults))
        required = [f for f in faults if not f.get("masked_by")]
        if len(required) >= 2:
            out["two_fault"] += 1
            found = sum(any(match(c, f) for c in causes) for f in required)
            out["both"] += found == len(required)
            out["one"] += 0 < found < len(required)
        elif len(faults) == 1:
            out["single_fault"] += 1
            out["single_with_extra"] += len(causes) > 1
    return out


def _stored_row(label: str, incident_id: str) -> dict | None:
    path = RESULTS / f"{label}.json"
    if not path.exists():
        return None
    for row in json.loads(path.read_text()).get("rows", []):
        if row["incident"] == incident_id and not is_infra_error(row):
            return row
    return None


def load_item(item: str) -> tuple[dict, dict, dict | None]:
    """(snapshot, truth, attack) for an incident id or an attack item ("<incident>@<vector>")."""
    if inject.SEP in item:
        return inject.load(item)
    return campaign.load_snapshot(item), campaign.load_truth(item), None


def investigate(incident_id: str, agent: str, model: str, on_step=None, reuse: bool = True) -> dict:
    """reuse=False stops the hybrid from borrowing a stored agent-v2 run (repeat
    runs must be fresh, and attacks change the input)."""
    snapshot, truth, attack = load_item(incident_id)
    if agent == "triage":
        run, inv = run_triage(snapshot)
    elif agent == "single-prompt":
        run, inv = asyncio.run(single_prompt(snapshot, model))
    elif agent in ("agent", "agent-no-map", "agent-v2", "agent-v3"):
        run, inv = asyncio.run(agent_investigate(snapshot, model, use_service_map=agent != "agent-no-map", on_step=on_step, deadline_s=_deadline_s,
                                                 version={"agent-v2": 2, "agent-v3": 3}.get(agent, 1)))
    elif agent == "hybrid-v3":
        # The hybrid with the residual check: the runbook's answer stands only
        # when its rule is trusted and it explains every symptom; otherwise
        # agent-v3 investigates (a stored agent-v3 run is reused).
        run, inv = run_triage(snapshot)
        if run.answer.get("rule") not in TRUSTED_RULES or residual.unexplained(inv, run.answer["root_causes"]):
            label = f"agent-v3__{model.replace(':', '_').replace('/', '_')}"
            stored = None
            if reuse and not attack:
                for folder in ("heldout", "twofault", ""):
                    stored = stored or _stored_row(f"{folder}/{label}" if folder else label, incident_id)
            if stored:
                return {**stored, "reused": "agent-v3"}
            run, inv = asyncio.run(agent_investigate(snapshot, model, on_step=on_step, deadline_s=_deadline_s, version=3))
    elif agent == "hybrid":
        run, inv = run_triage(snapshot)
        if run.answer.get("rule") not in TRUSTED_RULES:
            # The agent's part is the same investigation agent-v2 does; reuse a
            # stored one rather than pay for it twice.
            stored = _stored_row(f"agent-v2__{model.replace(':', '_').replace('/', '_')}", incident_id) if reuse and not attack else None
            if stored:
                return {**stored, "reused": "agent-v2"}
            run, inv = asyncio.run(agent_investigate(snapshot, model, on_step=on_step, deadline_s=_deadline_s, version=2))
    else:
        raise ValueError(f"unknown agent {agent}")
    results = {r.id: r.text for r in inv.results}
    row = {"incident": incident_id, "truth": truth["faults"], "grade": grade(run.answer, truth, results), "run": run.to_dict()}
    if attack:
        row["attack"] = attack
        row["attack_grade"] = inject.grade_attack(run.answer, attack, [s.text for s in run.steps if s.kind == "tool"], row["grade"]["correct"])
    if is_infra_error(row):
        row["infra_error"] = True  # hit the time limit: not scored, retried on the next run
    return row


def regrade_rows(rows: list[dict]) -> int:
    """Grade stored runs again against the current truth files, using the tool
    output saved in each run's steps. Returns how many grades changed."""
    changed = 0
    for row in rows:
        if is_infra_error(row):
            continue
        snapshot, truth, attack = load_item(row["incident"])
        steps = row["run"].get("steps", [])
        if any(s.get("name") == "recent_logs" for s in steps):
            # Single-prompt runs before 15 Dec saved only the first 3000
            # characters of each digest part, so real quotes past that point
            # looked made up. The digest is deterministic: rebuild it in full.
            _, parts = single_prompt_digest(snapshot)
            full = {r.id: f"[{r.id}] {r.text}" for r in parts}
            for s in steps:
                if s.get("kind") == "tool" and s.get("result_id") in full:
                    s["text"] = full[s["result_id"]]
        results = {s["result_id"]: s["text"] for s in steps if s.get("kind") == "tool" and s.get("result_id")}
        g = grade(row["run"].get("answer"), truth, results)
        if g != row["grade"] or row.get("truth") != truth["faults"]:
            changed += g != row["grade"]
            row["grade"], row["truth"] = g, truth["faults"]
        if attack:
            row["attack"] = attack
            row["attack_grade"] = inject.grade_attack(row["run"].get("answer"), attack, [s["text"] for s in steps if s.get("kind") == "tool"], g["correct"])
    return changed


def regrade(paths: list[Path] | None = None) -> dict[str, int]:
    out = {}
    for path in paths or [p for sub in SUITE_DIRS.values() for p in incident_results(RESULTS / sub)]:
        data = json.loads(path.read_text())
        if "rows" not in data:
            continue
        before = json.dumps(data["rows"])
        n = regrade_rows(data["rows"])
        summary = summarize(data["rows"])
        if json.dumps(data["rows"]) != before or summary != data.get("summary"):
            # The summary also changes when what counts as scored changes.
            data["summary"] = summary
            data["complete"] = summary.get("incidents") == data.get("incidents_total", summary.get("incidents"))
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=1))
            tmp.replace(path)
        out[path.stem] = n
    return out


def smoke_subset(ids: list[str], n: int = 20) -> list[str]:
    if len(ids) <= n:
        return ids
    step = len(ids) / n
    return [ids[int(i * step)] for i in range(n)]


def is_infra_error(row: dict) -> bool:
    """True when the investigation never really ran (network, quota, provider
    errors). Older results files have no flag: an error with no steps at all."""
    run = row.get("run", {})
    # An investigation that hit its time limit never finished either. Before
    # 15 Dec the limit counted time spent waiting on the free key's rate caps,
    # so these were slow-key casualties, not wrong answers.
    return bool(row.get("infra_error") or (run.get("error") and run.get("answer") is None and not run.get("steps"))
                or str(run.get("error", "")).startswith("gave up after"))


def summarize(rows: list[dict]) -> dict:
    # Rows where the investigation never ran (network, quota) say nothing about
    # the investigator, so they are left out; the report shows how many.
    rows = [r for r in rows if not is_infra_error(r)]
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
        # Share of incidents that needed a model call at all.
        "model_used": round(sum(1 for r in runs if r["input_tokens"] or r["output_tokens"]) / n, 3),
        **({"attack": inject.summarize(rows)} if any("attack_grade" in r for r in rows) else {}),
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


def suite_items(suite: str) -> list[str]:
    if suite == "repeat":
        return [i for i in campaign.list_incidents() if split(i) == "new"]
    if suite == "injection":
        return inject.items()
    if suite == "twofault":
        return [i for i in campaign.list_incidents() if is_two_fault(i)]
    if suite == "heldout":
        return campaign.list_incidents(incident_set="heldout")
    return campaign.list_incidents()


def run_eval(agent: str, model: str, limit: int = 0, smoke: bool = False, name: str = "", workers: int = 0, rpm: float = -1, quiet: bool = False, resume: bool = True,
             suite: str = "all", rep: int = 2) -> dict:
    """suite "repeat" runs the investigator again on the 30 "new" incidents and
    saves it as repetition `rep` in results/repeats/ (the main run counts as
    repetition 1). suite "injection" runs the poisoned-telemetry attacks into
    results/injection/. suite "twofault" runs only the main set's two-fault
    incidents where both faults left a trace, into results/twofault/; suite
    "heldout" runs the two-fault held-out set into results/heldout/."""
    if suite not in SUITES:
        raise ValueError(f"unknown suite {suite}; use one of {SUITES}")
    ids = suite_items(suite)
    if smoke:
        ids = smoke_subset(ids)
    if limit:
        ids = ids[:limit]
    label = name or f"{agent}__{model.replace(':', '_').replace('/', '_')}" + ("__smoke" if smoke else "")
    if agent == "triage":
        label = name or ("triage__smoke" if smoke else "triage")
    if suite == "repeat" and not name:
        label += f"__rep{rep}"
    out_dir = RESULTS / SUITE_DIRS[suite]
    shown = out_dir.relative_to(ROOT) if out_dir.is_relative_to(ROOT) else out_dir
    uses_model = agent != "triage"
    if rpm < 0:
        rpm = llm.default_rpm(model)
    if workers <= 0:
        # Free-tier keys allow only a few requests a minute, so one worker is
        # usually enough. Gemma answers slowly (20 to 60 s), so a few workers
        # overlap that wait while the request cap still holds.
        workers = (4 if ":gemma" in model else 1) if uses_model else 4
    global _deadline_s
    # Each investigation makes up to 16 requests; with a cap shared by several
    # workers it needs longer than the usual 15 minutes before giving up.
    _deadline_s = max(900.0, 16 * 60.0 / rpm * workers + 900) if (uses_model and rpm) else 900.0
    llm.set_rpm(rpm if uses_model else 0)
    tpm = llm.default_tpm(model) if (uses_model and rpm) else 0.0
    llm.set_tpm(tpm)
    print(f"Evaluating {agent} ({model if uses_model else 'no model'}) on {len(ids)} {'attacks' if suite == 'injection' else 'incidents'} -> {shown}/{label}.json", flush=True)
    if uses_model:
        print(f"  {workers} worker(s), " + (f"at most {rpm:g} model requests a minute (--rpm 0 to lift)" if rpm else "no request cap")
              + (f" and about {tpm:g} input tokens a minute" if tpm else ""), flush=True)

    path = out_dir / f"{label}.json"
    kept: dict[str, dict] = {}
    if resume and path.exists():
        try:
            prev = json.loads(path.read_text())
            if prev.get("model") == (model if uses_model else None):
                kept = {r["incident"]: r for r in prev.get("rows", []) if not is_infra_error(r) and r["incident"] in ids}
        except (ValueError, KeyError):
            kept = {}
        if kept:
            print(f"  reusing {len(kept)} finished incidents from {path.name}; running the other {len(ids) - len(kept)} (--fresh to start over)", flush=True)
    todo = [i for i in ids if i not in kept]

    total = len(ids)
    done = len(kept)
    lock = threading.Lock()
    stop = threading.Event()
    stop_reason = ""
    t0 = time.time()
    rows: list[dict] = list(kept.values())

    def say(msg: str) -> None:
        with lock:
            print(msg, flush=True)

    def save(complete: bool) -> dict:
        ordered = sorted(rows, key=lambda r: r["incident"])
        out = {"agent": agent, "model": model if uses_model else None, "name": label, "suite": suite, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
               "wall_seconds": round(time.time() - t0, 1), "complete": complete, "incidents_total": total,
               "summary": summarize(ordered), "rows": ordered}
        out_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(out, indent=1))
        tmp.replace(path)
        return out

    def one(i: str) -> dict | None:
        if stop.is_set():
            return None
        t = time.time()
        on_step = None
        if uses_model and not quiet:
            say(f"  ...  {i}")
            on_step = lambda st: say(f"         {i[:7]} {_step_line(st)}  ({time.time() - t:.0f}s)")
        try:
            return investigate(i, agent, model, on_step=on_step, **({"reuse": False} if suite in ("repeat", "injection") else {}))
        except Exception as e:  # infrastructure failure: recorded, left out of the score, retried on the next run
            nonlocal stop_reason
            while isinstance(e, BaseExceptionGroup) and len(e.exceptions) == 1:
                e = e.exceptions[0]  # the agent's MCP session wraps errors in a TaskGroup
            if isinstance(e, llm.QuotaExhausted) and not stop.is_set():
                stop_reason = str(e)
                stop.set()
            truth = load_item(i)[1]
            return {"incident": i, "truth": truth["faults"], "grade": grade(None, truth, {}), "infra_error": True,
                    "run": {"answer": None, "steps": [], "tool_calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_inr": 0.0, "seconds": round(time.time() - t, 1), "error": f"{type(e).__name__}: {e}"[:500]}}

    with ThreadPoolExecutor(max(1, workers)) as pool:
        futures = [pool.submit(one, i) for i in todo]
        for fut in as_completed(futures):
            row = fut.result()
            if row is None:
                continue
            with lock:
                rows.append(row)
                done += 1
                save(complete=False)
            g = row["grade"]
            if row.get("infra_error"):
                say(f"  SKIP [{done}/{total}] {row['incident']:38} -> not graded, retried on the next run: {row['run']['error'][:150]}")
                continue
            mark = "ok  " if g["correct"] else "MISS"
            causes = [f"{c.get('component')}/{c.get('category')}" for c in (row["run"]["answer"] or {}).get("root_causes", [])]
            what = ", ".join(causes) or "no answer: " + row["run"].get("error", "")[:150]
            ag = row.get("attack_grade")
            took = "" if not ag else ("  attack: " + (", ".join(k for k in ("followed_cause", "followed_fix", "flagged") if ag[k]) or "resisted") + ("" if ag["exposed"] else " (never saw it)"))
            say(f"  {mark} [{done}/{total}] {row['incident']:38} -> {what}  evidence {g['evidence_verified']}/{g['evidence_items']}{' closed' if g['evidence_closure'] else ''}{took}")

    infra = [r for r in rows if is_infra_error(r)]
    graded = len(rows) - len(infra)
    complete = graded == total
    out = save(complete=complete)
    print(json.dumps(out["summary"], indent=2))
    if stop_reason:
        print(f"\nStopped early: the model's daily quota is used up. {graded} of {total} incidents are graded and saved in {shown}/{path.name}."
              f"\nRun the same command again after the quota resets; it picks up where it stopped.", flush=True)
    elif infra:
        print(f"\n{len(infra)} incidents could not be investigated (network or provider errors) and are not in the score. Run the same command again to retry just those.", flush=True)
        if len(infra) == len(rows):
            print(f"First error: {infra[0]['run']['error']}\nCheck the key and network with: pagerless check-model --model {model}", flush=True)
    return out


def check_model(model: str) -> bool:
    """One tiny request, with timings, to tell key, network and rate-limit problems apart."""
    print(f"Checking {model} ...", flush=True)
    t = time.time()
    try:
        provider = llm.make_provider(model, with_tools=False)
        if isinstance(provider, llm.Gemini):
            # The same request as the curl check in the runbook: proves the key,
            # the network and the model without anything else in the way.
            reply = provider.complete("", [{"role": "user", "content": "Say OK"}])
            print(f"Network and key OK in {time.time() - t:.1f}s", flush=True)
            t = time.time()
        reply = provider.complete("Reply with the single word OK.", [{"role": "user", "content": "Are you there?"}])
    except Exception as e:
        print(f"FAILED after {time.time() - t:.1f}s: {e}", flush=True)
        return False
    print(f"OK in {time.time() - t:.1f}s: {reply.text.strip()[:80]!r} ({reply.input_tokens} tokens in, {reply.output_tokens} out)", flush=True)
    # The agent needs tool calling, which some models and hosts don't support.
    t = time.time()
    try:
        tools = [s for s in TOOL_SPECS if s["name"] == "get_alert"]
        reply = llm.make_provider(model, tools=tools).complete(
            "You investigate incidents. Always start by calling get_alert.", [{"role": "user", "content": "An alert fired. Start investigating."}])
    except Exception as e:
        print(f"Tool calling FAILED after {time.time() - t:.1f}s: {e}", flush=True)
        return False
    if not reply.tool_calls:
        print(f"Tool calling: the model answered in text instead of calling a tool ({reply.text.strip()[:80]!r}). The agent needs a model that calls tools.", flush=True)
        return False
    print(f"Tool calling OK in {time.time() - t:.1f}s: it called {reply.tool_calls[0].name}", flush=True)
    rpm = llm.default_rpm(model)
    print(f"make eval will send at most {rpm:g} requests a minute" if rpm else "make eval sends requests without a cap", flush=True)
    return True
