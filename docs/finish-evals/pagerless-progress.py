#!/usr/bin/env python3
"""Read-only live view of the Pagerless eval queue. Refreshes every 30 s. Ctrl+C to close."""
import datetime, glob, json, os, time

R = "/mnt/d/pagerless/results"
LOG = os.path.expanduser("~/pagerless-overnight.log")
STATE = os.path.expanduser("~/pagerless-overnight.state")
G = "gemini_gemma-4-31b-it"
QUEUE = [("two-fault: agent-v3", f"twofault/agent-v3__{G}", 13),
         ("held-out: agent-v3", f"heldout/agent-v3__{G}", 20),
         ("held-out: single-prompt", f"heldout/single-prompt__{G}", 20),
         ("held-out: agent-v2", f"heldout/agent-v2__{G}", 20),
         ("injection: triage", "injection/triage", 28), ("injection: agent-v2", f"injection/agent-v2__{G}", 28),
         ("injection: single-prompt", f"injection/single-prompt__{G}", 28),
         ("repeat 2: agent-v2", f"repeats/agent-v2__{G}__rep2", 30), ("repeat 3: agent-v2", f"repeats/agent-v2__{G}__rep3", 30)]


def load(label):
    try:
        return json.load(open(f"{R}/{label}.json"))
    except Exception:
        return {}


while True:
    state = open(STATE).read().strip() if os.path.exists(STATE) else "?"
    out = [f"Pagerless evals   {datetime.datetime.now():%Y-%m-%d %H:%M:%S}   (refreshes every 30 s, Ctrl+C closes; read-only)", "", f"Now: {state}", ""]
    rows = [r for r in load(f"itbench__pagerless__{G}").get("rows", []) if not r.get("infra_error")]
    f = int(30 * len(rows) / 40)
    got = len(glob.glob("/mnt/d/itbench-aa/.done/Scenario-*"))
    score = f"score {sum(r['grade']['score'] for r in rows) / len(rows):.0%}" if rows else ""
    out.append(f" 0/5 {'DONE' if len(rows) >= 40 else ('RUN ' if 'itbench' in state.lower() else '    ')} {'ITBench (public)':25} [{'#' * f}{'-' * (30 - f)}] {len(rows):3}/40  {score}  downloaded {got}/40")
    for i, (name, label, total) in enumerate(QUEUE, 1):
        d = load(label)
        total = d.get("incidents_total", total)
        s = d.get("summary", {})
        n = s.get("incidents", 0)
        tag = "DONE" if d.get("complete") else ("RUN " if (label in state.split() or label.split("__")[0] in state.split()) else "    ")
        f = int(30 * n / total) if total else 0
        acc = f"right {s.get('accuracy', 0):.0%}  w/ evidence {s.get('right_with_evidence', 0):.0%}" if n else ""
        out.append(f" {i}/{len(QUEUE)} {tag} {name:25} [{'#' * f}{'-' * (30 - f)}] {n:3}/{total}  {acc}")
    jobs = [os.path.basename(j) for j in glob.glob(os.path.expanduser("~/pagerless-jobs/*.sh"))]
    if jobs:
        out.append("\nPriority jobs waiting: " + ", ".join(jobs))
    out.append("\nLast log lines:")
    try:
        with open(LOG, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 4000))
            out += ["  " + x[:150] for x in fh.read().decode(errors="replace").splitlines()[-5:]]
    except FileNotFoundError:
        pass
    os.system("clear")
    print("\n".join(out), flush=True)
    time.sleep(30)
