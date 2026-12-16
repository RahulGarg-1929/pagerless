"""Pagerless on a public benchmark: ITBench-AA (IBM Research and Artificial Analysis).

The 40 public SRE tasks are offline snapshots of the OpenTelemetry demo shop on
Kubernetes: alerts, Kubernetes events and objects, metrics, logs and traces.
The agent must name the minimal set of Kubernetes entities that caused the
incident. Data: huggingface.co/datasets/ArtificialAnalysis/ITBench-AA (sre/).

Scoring follows the published rule: a repeat scores 0 if it misses any
root-cause entity, otherwise its precision (true positives over everything it
named). The published leaderboard averages 59 tasks (40 public + 19 held out)
over 3 repeats; their prompt and matcher are not public, so ours are our own
(see grade()). A score here is close to theirs, not identical.

Two agents, both with one tool, a read-only shell inside a Docker container
with no network that sees the snapshot but not its ground_truth.yaml:
  plain     the shape of the reference harness: shell, task, answer.
  pagerless what Pagerless learnt on its own incidents: a starting digest
            (firing alerts, file layout, column headers), a guide to symptom
            versus cause, capped tool output and trimmed old results so a free
            key's 15K tokens a minute last, and a self-check that every quote
            is in the result it cites and every entity exists in the snapshot.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import llm
from .agent import extract_json, unverified_quotes
from .lab import ROOT

RESULTS = ROOT / "results"
# Bumped when the agent changes enough that older rows must not be mixed in.
# 2 (16 Dec): digest script, 15 commands, tighter output; Docker failures are infra errors.
AGENT_VERSION = 2
DATA_DIR = Path(os.environ.get("PAGERLESS_ITBENCH_DIR", "~/itbench-aa")).expanduser()
IMAGE = os.environ.get("PAGERLESS_ITBENCH_IMAGE", "python:3.12-slim")
WORKDIR = "/home/user"  # where the reference harness puts the snapshot
DATASET = "ArtificialAnalysis/ITBench-AA"

# ---------------------------------------------------------------- data


def scenario_dirs(root: Path | None = None) -> list[Path]:
    root = (root or DATA_DIR) / "sre"
    dirs = [p for p in root.glob("Scenario-*") if p.is_dir()]
    return sorted(dirs, key=lambda p: int(p.name.split("-")[1]))


def load_truth(scen: Path) -> dict:
    import yaml
    return yaml.safe_load((scen / "ground_truth.yaml").read_text())


def truth_body(truth: dict) -> dict:
    """Some ground-truth files wrap everything in a Kubernetes-style
    apiVersion/kind/metadata/spec envelope; the groups are then under spec."""
    if isinstance(truth, dict) and "groups" not in truth and isinstance(truth.get("spec"), dict):
        return truth["spec"]
    return truth


def download(scenarios: list[str] | None = None, root: Path | None = None) -> Path:
    """Downloads the public tasks (31 GB for all 40; about 1.2 GB each)."""
    from huggingface_hub import snapshot_download
    root = root or DATA_DIR
    patterns = [f"sre/{s}/*" for s in scenarios] + ["sre/data.jsonl"] if scenarios else ["sre/*"]
    snapshot_download(DATASET, repo_type="dataset", local_dir=str(root), allow_patterns=patterns, max_workers=4)
    return root


# ---------------------------------------------------------------- grading


def _matches(entity: dict, group: dict) -> bool:
    kind = str(entity.get("kind", "")).strip().lower()
    name = str(entity.get("name", "")).strip()
    if "/" in name:  # "otel-demo/cart" or "deployment/cart"
        name = name.rsplit("/", 1)[1]
    if kind != str(group.get("kind", "")).lower():
        return False
    ns = entity.get("namespace")
    if ns and group.get("namespace") and str(ns) != str(group["namespace"]):
        return False
    filters = group.get("filter") or [re.escape(str(group.get("id", "")))]
    # A pattern written "x\b" in double quotes reaches us as a backspace character.
    return any(re.match(str(f).replace("\x08", "\\b"), name) for f in filters)


def grade(answer: dict | None, truth: dict) -> dict:
    """Precision at full recall over root-cause entities.

    An entity matches a group when its kind is the group's kind and its name
    matches one of the group's filter patterns (anchored at the start, so the
    pod "cart-7d9f-x2" matches "cart-.*"). Groups listed together in "aliases"
    count as the same root cause. Every root-cause group must be matched, or
    the score is 0; then the score is matched entities over all entities named.
    "lenient" ignores the kind, for a sense of how many misses were only that.
    """
    truth = truth_body(truth)
    groups = {g["id"]: g for g in truth.get("groups") or []}
    roots = [gid for gid, g in groups.items() if g.get("root_cause")]
    alias: dict[str, set[str]] = {gid: {gid} for gid in groups}
    for names in truth.get("aliases") or []:
        members = set(names)
        for n in members:
            alias.setdefault(n, {n}).update(members)
    entities = []
    seen = set()
    for e in (answer or {}).get("root_causes") or []:
        if not isinstance(e, dict):
            continue
        key = (str(e.get("kind", "")).lower(), str(e.get("name", "")))
        if key not in seen:
            seen.add(key)
            entities.append(e)

    def score(match) -> tuple[float, int, list[str]]:
        tp = 0
        found: set[str] = set()
        for e in entities:
            hit = [r for r in roots if any(match(e, groups[a]) for a in alias.get(r, {r}) if a in groups)]
            if hit:
                tp += 1
                found.update(hit)
        missed = [r for r in roots if r not in found]
        s = 0.0 if (missed or not entities) else tp / len(entities)
        return s, tp, missed

    s, tp, missed = score(_matches)
    lenient, _, _ = score(lambda e, g: _matches({**e, "kind": g.get("kind")}, g))
    return {"score": round(s, 3), "lenient": round(lenient, 3), "found_all": not missed and bool(roots),
            "named": len(entities), "true_positives": tp, "missed": missed, "root_causes": roots}


# ---------------------------------------------------------------- sandbox

OUTPUT_CAP = int(os.environ.get("PAGERLESS_ITBENCH_OUTPUT_CAP", "2500"))
COMMAND_TIMEOUT = 120


class Sandbox:
    """A container with no network and a read-only view of one scenario.
    ground_truth.yaml is hidden behind an empty file."""

    def __init__(self, scen: Path):
        self.scen = scen
        self.name = f"pagerless-itb-{uuid.uuid4().hex[:8]}"

    def __enter__(self) -> "Sandbox":
        args = ["docker", "run", "-d", "--rm", "--name", self.name, "--network", "none", "--read-only",
                "--tmpfs", "/tmp:size=512m", "--memory", "3g", "-w", WORKDIR,
                "-v", f"{self.scen.resolve()}:{WORKDIR}:ro"]
        if (self.scen / "ground_truth.yaml").exists():
            args += ["-v", f"/dev/null:{WORKDIR}/ground_truth.yaml:ro"]
        subprocess.run(args + [IMAGE, "sleep", "infinity"], check=True, capture_output=True, text=True)
        return self

    def __exit__(self, *exc) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)

    def run(self, command: str, timeout: int = COMMAND_TIMEOUT) -> str:
        cmd = ["docker", "exec", self.name, "timeout", str(timeout), "bash", "-c", command]
        out = _run(cmd, timeout + 10)
        # Docker's own failures (daemon stopped, container gone) are not the
        # command's output: the run is broken, not wrong, and must not be scored.
        if any(s in out for s in DOCKER_DOWN):
            raise SandboxDown(out.strip()[:200])
        return out


DOCKER_DOWN = ("Cannot connect to the Docker daemon", "No such container", "is not running", "error during connect",
               "docker: command not found", "The system cannot find the file specified")


class SandboxDown(RuntimeError):
    """Docker stopped or the container vanished mid-run: an infrastructure error."""


def docker_ok() -> bool:
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class LocalSandbox:
    """For tests and machines without Docker: a temporary copy without the
    ground truth. Not isolated, so the eval refuses it unless asked."""

    def __init__(self, scen: Path):
        self.scen = scen

    def __enter__(self) -> "LocalSandbox":
        self.dir = Path(tempfile.mkdtemp(prefix="pagerless-itb-"))
        shutil.copytree(self.scen, self.dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("ground_truth.yaml"))
        return self

    def __exit__(self, *exc) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def run(self, command: str, timeout: int = COMMAND_TIMEOUT) -> str:
        return _run(["bash", "-c", command], timeout, cwd=self.dir)


def _run(cmd: list[str], timeout: int, cwd: Path | None = None) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, cwd=cwd)
    except subprocess.TimeoutExpired:
        return f"(command timed out after {timeout}s; narrow it, for example grep a smaller file or add head)"
    out = p.stdout + (("\n[stderr] " + p.stderr.strip()) if p.stderr.strip() else "")
    if p.returncode and not out.strip():
        out = f"(exit code {p.returncode}, no output)"
    return out or "(no output)"


def cap(text: str, limit: int = OUTPUT_CAP) -> str:
    if len(text) <= limit:
        return text
    head = text[: limit - 300]
    return head + f"\n... [output cut: {len(text):,} characters in all, {text.count(chr(10)) + 1:,} lines. Filter it (grep, awk, head, sort | uniq -c, python) to see the rest.]"


# ---------------------------------------------------------------- agents

TASK = f"""A Kubernetes application (the OpenTelemetry demo shop, namespace otel-demo) had an incident.
A snapshot of its telemetry is in {WORKDIR}: alerts, Kubernetes events and objects, metrics, logs and traces.
Find the root cause: the minimal set of independent Kubernetes entities (Deployment, Pod, Service, ConfigMap, Node, ...) where the fault started.
Do not list entities that only show symptoms or were affected downstream."""

ANSWER = """When you are done, reply with only a JSON object in a ```json block:
{
  "summary": "one or two sentences",
  "root_causes": [{"kind": "Pod", "name": "exact name from the snapshot", "namespace": "otel-demo", "explanation": "what went wrong there"}],
  "evidence": [{"result": "r3", "quote": "exact text copied from that result"}]
}"""

PLAIN_SYSTEM = f"""You are a site reliability engineer with a bash shell.
{TASK}
Use the run_shell tool to look at the files. You have at most {{budget}} commands.

{ANSWER}"""

PAGERLESS_SYSTEM = f"""You are an on-call site reliability engineer with a read-only bash shell.
{TASK}

How to work (lessons from Pagerless, an AI on-call agent):
- Start from the digest [r1]: it already summarizes alerts, Kubernetes events, objects whose spec or data changed (with the changed fields), pod restarts and error counts. Use commands only to confirm or rule out what it suggests.
- Alerts name where symptoms show, not the cause.
- Follow the dependency chain: callers' errors and latency are symptoms of the service they call. The root cause is where the problem started first.
- Look for what changed: a ConfigMap, Deployment, Service or other object whose spec or data changed is a prime suspect, and so are Kubernetes events (Warning, OOMKilled, BackOff, FailedScheduling, Unhealthy, ScalingReplicaSet), restarts, replica counts, resource limits, quotas, config changes, feature flags.
- Most incidents have one root cause. Name two only if two independent things broke. Every extra entity lowers your score, and missing the real one scores zero.
- Name the entity at the level where the fault is: a Pod when a specific pod is broken, a Deployment when its spec or rollout changed, a Service when routing broke, and so on. Use exact names from the snapshot.
- Files are large. Never cat a whole file: use head, grep, awk, cut, sort | uniq -c, or short python. Output over {OUTPUT_CAP} characters is cut.
- You have at most {{budget}} commands. Stop as soon as the evidence is clear.

{ANSWER}
Every evidence quote must be copied exactly from the result it cites (each result starts with its id, like [r3]). Give 2 to 5 quotes that show the cause, not just the symptom."""

TOOLS = [{"name": "run_shell", "description": f"Run a bash command in {WORKDIR} (read-only snapshot, no network). Returns stdout and stderr.",
          "params": {"command": ("string", True)}}]

DIGEST_CAP = 9000


def digest_command() -> str:
    """Runs itbench_digest.py inside the sandbox (standard library only)."""
    src = (Path(__file__).parent / "itbench_digest.py").read_text()
    return "python3 - <<'PAGERLESS_DIGEST'\n" + src + "\nPAGERLESS_DIGEST"

KEEP_FULL = 3  # the newest tool results stay whole; older ones are trimmed in later requests
TRIM_TO = 200


def _view(messages: list[dict], trim: bool) -> list[dict]:
    if not trim:
        return messages
    tool_idx = [i for i, m in enumerate(messages) if m["role"] == "tool"]
    old = set(tool_idx[:-KEEP_FULL])
    out = []
    for i, m in enumerate(messages):
        if i in old and len(m["content"]) > TRIM_TO:
            m = {**m, "content": m["content"][:TRIM_TO] + " ... [older result trimmed to save tokens; its id still counts for evidence]"}
        out.append(m)
    return out


def validate(answer: dict) -> list[str]:
    causes = answer.get("root_causes")
    if not isinstance(causes, list) or not causes:
        return ["root_causes must be a non-empty list of {kind, name}"]
    problems = [f"root cause {c!r} needs kind and name" for c in causes if not (isinstance(c, dict) and c.get("kind") and c.get("name"))]
    return problems


def _unknown_entities(answer: dict, box) -> list[str]:
    """Names in the answer that appear nowhere in the Kubernetes objects or events."""
    missing = []
    for c in answer.get("root_causes") or []:
        name = str(c.get("name", "")).rsplit("/", 1)[-1]
        if not name:
            continue
        found = box.run(f"grep -m1 -F -- {json.dumps(name)} k8s_objects_raw.tsv k8s_events_raw.tsv 2>/dev/null | head -c 1", timeout=60)
        if found.strip() in ("", "(no output)") or found.startswith("("):
            missing.append(name)
    return missing


def investigate(scen: Path, model: str, agent: str = "pagerless", budget: int = 0, deadline_s: float = 2400,
                sandbox=Sandbox, on_step=None) -> dict:
    """One task, one repeat. Returns the run: answer, steps, tokens, time, error."""
    pagerless = agent == "pagerless"
    budget = budget or (15 if pagerless else 100)
    system = (PAGERLESS_SYSTEM if pagerless else PLAIN_SYSTEM).replace("{budget}", str(budget))
    provider = llm.make_provider(model, tools=TOOLS)
    steps: list[dict] = []
    results: dict[str, str] = {}
    tin = tout = calls = repairs = 0
    answer = None
    error = ""
    t0 = time.time()
    waited = llm.track_waits()

    def remaining() -> float:
        return deadline_s - (time.time() - t0 - waited[0])

    def emit(kind: str, **kw) -> None:
        step = {"kind": kind, "at_s": round(time.time() - t0, 1), **kw}
        steps.append(step)
        if on_step:
            on_step(step)

    def ask(messages):
        for wait in (60.0, 180.0, None):
            try:
                return llm.complete_whole(provider, system, _view(messages, pagerless))
            except llm.ProviderUnavailable:
                if wait is None or wait > remaining():
                    raise
                time.sleep(wait)

    with sandbox(scen) as box:
        first = "Investigate this incident and find the root cause."
        if pagerless:
            digest = box.run(digest_command(), timeout=600)
            results["r1"] = digest
            emit("tool", name="digest", result_id="r1", text=cap(digest, DIGEST_CAP))
            first = f"[r1] Starting digest of the snapshot:\n{cap(digest, DIGEST_CAP)}\n\n{first}"
        messages: list[dict] = [{"role": "user", "content": first}]
        self_checked = not pagerless
        for _turn in range(budget + 5):
            if remaining() < 0:
                error = f"gave up after {deadline_s:.0f}s"
                break
            reply = ask(messages)
            tin += reply.input_tokens
            tout += reply.output_tokens
            if reply.tool_calls:
                messages.append({"role": "assistant", "content": reply.text, "tool_calls": reply.tool_calls, "raw": reply.raw})
                for call in reply.tool_calls:
                    calls += 1
                    if calls > budget:
                        text = "Command budget used up. Give your final JSON answer now."
                    elif call.name != "run_shell" or not str(call.args.get("command", "")).strip():
                        text = "Unknown tool or empty command. Use run_shell with a command."
                    else:
                        rid = f"r{len(results) + 1}"
                        out = box.run(str(call.args["command"]))
                        results[rid] = out
                        text = f"[{rid}] " + (cap(out) if pagerless else cap(out, 30000))
                        emit("tool", name="run_shell", args={"command": str(call.args["command"])[:500]}, result_id=rid, text=text[:1500])
                    messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name, "content": text})
                if calls >= budget:
                    messages.append({"role": "user", "content": "You have used your whole command budget. Reply now with only the final JSON answer."})
                continue
            parsed = extract_json(reply.text or "")
            problems = validate(parsed) if parsed else ["no JSON object found"]
            if not problems and not self_checked:
                self_checked = True
                bad = unverified_quotes(parsed, results)
                unknown = _unknown_entities(parsed, box)
                if bad or unknown:
                    notes = []
                    if bad:
                        notes.append("these evidence quotes are not in the results they cite: "
                                     + "; ".join(f"{e.get('result')}: {str(e.get('quote'))[:120]!r}" for e in bad))
                    if unknown:
                        notes.append("these entity names appear nowhere in k8s_objects_raw.tsv or k8s_events_raw.tsv: " + ", ".join(unknown))
                    emit("thought", text="Self-check: " + " / ".join(notes)[:600])
                    messages.append({"role": "assistant", "content": reply.text})
                    messages.append({"role": "user", "content": "Before you finish: " + ". Also, ".join(notes)
                                     + ". Fix them (exact quotes, exact entity names from the snapshot; you may run more commands), or drop them. Then reply with only the corrected JSON."})
                    continue
            if not problems:
                answer = parsed
                emit("final", text=(reply.text or "").strip()[:4000])
                break
            repairs += 1
            if repairs > 2:
                error = "invalid final answer: " + "; ".join(problems)
                emit("error", text=(reply.text or "").strip()[:2000])
                break
            messages.append({"role": "assistant", "content": reply.text or ""})
            messages.append({"role": "user", "content": "Your answer could not be used: " + "; ".join(problems) + ". Reply with only the corrected JSON."})
        else:
            error = "ran out of turns without an answer"
    return {"answer": answer, "steps": steps, "tool_calls": min(calls, budget), "input_tokens": tin, "output_tokens": tout,
            "seconds": round(time.time() - t0, 1), "error": error, "quotes_real": _quotes_real(answer, results)}


def _quotes_real(answer: dict | None, results: dict[str, str]) -> list[int]:
    ev = (answer or {}).get("evidence") or []
    return [len(ev) - len(unverified_quotes(answer, results)), len(ev)] if ev else [0, 0]


# ---------------------------------------------------------------- eval


def is_infra_error(row: dict) -> bool:
    return bool(row.get("infra_error"))


def summarize(rows: list[dict]) -> dict:
    rows = [r for r in rows if not is_infra_error(r)]
    if not rows:
        return {}
    n = len(rows)
    tasks = sorted({r["scenario"] for r in rows}, key=lambda s: int(s.split("-")[1]))
    per_task = {t: [r["grade"]["score"] for r in rows if r["scenario"] == t] for t in tasks}
    q = [r["run"]["quotes_real"] for r in rows]
    return {
        "tasks": len(tasks),
        "runs": n,
        # The headline, as published: mean over tasks of the mean over repeats.
        "score": round(sum(sum(v) / len(v) for v in per_task.values()) / len(tasks), 3),
        "lenient_score": round(sum(r["grade"]["lenient"] for r in rows) / n, 3),
        "found_all": round(sum(r["grade"]["found_all"] for r in rows) / n, 3),
        "answered": round(sum(1 for r in rows if r["run"]["answer"]) / n, 3),
        "quotes_real": round(sum(a for a, _ in q) / max(1, sum(b for _, b in q)), 3),
        "avg_commands": round(sum(r["run"]["tool_calls"] for r in rows) / n, 1),
        "avg_input_tokens": round(sum(r["run"]["input_tokens"] for r in rows) / n),
        "avg_output_tokens": round(sum(r["run"]["output_tokens"] for r in rows) / n),
        "minutes_per_run": round(sum(r["run"]["seconds"] for r in rows) / n / 60, 1),
    }


def run_eval(agent: str = "pagerless", model: str = "gemini:gemma-4-31b-it", repeats: int = 1, limit: int = 0,
             scenarios: list[str] | None = None, workers: int = 2, rpm: float = -1, name: str = "",
             resume: bool = True, local: bool = False, root: Path | None = None) -> dict:
    dirs = scenario_dirs(root)
    if scenarios:
        dirs = [d for d in dirs if d.name in scenarios]
    if limit:
        dirs = dirs[:limit]
    if not dirs:
        raise SystemExit(f"No scenarios in {(root or DATA_DIR) / 'sre'}. Run `pagerless itbench-download` first (31 GB for all 40).")
    if not local and not shutil.which("docker"):
        raise SystemExit("Docker is needed to run commands in a sandbox (or pass --local on a throwaway machine).")
    label = name or f"itbench__{agent}__{model.replace(':', '_').replace('/', '_')}"
    path = RESULTS / f"{label}.json"
    llm.set_rpm(llm.default_rpm(model) if rpm < 0 else rpm)
    llm.set_tpm(llm.default_tpm(model))
    kept: dict[tuple[str, int], dict] = {}
    if resume and path.exists():
        prev = json.loads(path.read_text())
        if prev.get("model") == model and prev.get("agent_version") == AGENT_VERSION:
            kept = {(r["scenario"], r["repeat"]): r for r in prev.get("rows", []) if not is_infra_error(r)}
    jobs = [(d, k) for k in range(1, repeats + 1) for d in dirs if (d.name, k) not in kept]
    print(f"ITBench-AA: {agent} ({model}) on {len(dirs)} tasks x {repeats} -> results/{label}.json", flush=True)
    if kept:
        print(f"  reusing {len(kept)} finished runs; {len(jobs)} to go (--fresh to start over)", flush=True)
    rows = list(kept.values())
    lock = threading.Lock()
    stop = threading.Event()

    def save() -> None:
        RESULTS.mkdir(exist_ok=True)
        data = {"benchmark": "ITBench-AA public SRE tasks", "agent": agent, "agent_version": AGENT_VERSION, "model": model,
                "summary": summarize(rows), "rows": sorted(rows, key=lambda r: (int(r["scenario"].split("-")[1]), r["repeat"]))}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(path)

    def one(scen: Path, k: int) -> dict | None:
        if stop.is_set():
            return None
        truth = load_truth(scen)
        if not local and not docker_ok():
            stop.set()
            print("  Docker is not running: stopping. Start Docker and run the same command to carry on.", flush=True)
            return None
        try:
            run = investigate(scen, model, agent, sandbox=LocalSandbox if local else Sandbox)
            row = {"scenario": scen.name, "repeat": k, "grade": grade(run["answer"], truth), "run": run}
            if run["error"].startswith("gave up after"):
                row["infra_error"] = True
        except llm.QuotaExhausted as e:
            stop.set()
            print(f"  daily quota used up ({e}); run the same command tomorrow to carry on", flush=True)
            return None
        except (llm.ProviderUnavailable, subprocess.CalledProcessError, SandboxDown) as e:
            if isinstance(e, (SandboxDown, subprocess.CalledProcessError)) and not local and not docker_ok():
                stop.set()
                print("  Docker stopped during a run: stopping. Start Docker and run the same command to carry on.", flush=True)
            row = {"scenario": scen.name, "repeat": k, "infra_error": True, "grade": grade(None, truth),
                   "run": {"answer": None, "steps": [], "tool_calls": 0, "input_tokens": 0, "output_tokens": 0, "seconds": 0, "error": str(e)[:300], "quotes_real": [0, 0]}}
        return row

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(one, d, k): (d, k) for d, k in jobs}
        for f in as_completed(futures):
            row = f.result()
            if row is None:
                continue
            with lock:
                rows.append(row)
                save()
                g = row["grade"]
                done = sum(1 for r in rows if not is_infra_error(r))
                status = "SKIP " + row["run"]["error"][:60] if is_infra_error(row) else f"score {g['score']:.2f}" + ("" if g["found_all"] else " (missed " + ", ".join(g["missed"]) + ")")
                print(f"  [{done}/{len(dirs) * repeats}] {row['scenario']} #{row['repeat']}: {status}  "
                      f"{row['run']['tool_calls']} cmds, {row['run']['input_tokens'] // 1000}K tokens, {row['run']['seconds'] / 60:.1f} min", flush=True)
    save()
    s = summarize(rows)
    if s:
        print(f"Score {s['score']:.1%} on {s['tasks']} tasks ({s['runs']} runs); found every root cause in {s['found_all']:.0%}; "
              f"{s['avg_commands']} commands and {s['avg_input_tokens'] // 1000}K input tokens a run", flush=True)
    return s
