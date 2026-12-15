"""Command line for the lab, the agent and the evals. Run `pagerless --help`."""

from __future__ import annotations

import argparse
import asyncio
import sys


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="pagerless", description="Incident lab, investigation agent and eval harness")
    sub = p.add_subparsers(dest="cmd", required=True)

    rec = sub.add_parser("record", help="Run fault campaigns against the live lab and record incidents")
    rec.add_argument("--faults", default="all", help="Comma-separated fault ids, or 'all'")
    rec.add_argument("--runs", type=int, default=6, help="Incidents per fault")
    rec.add_argument("--pairs", type=int, default=6, help="Extra incidents with two faults at once")
    rec.add_argument("--seed", type=int, default=7)
    rec.add_argument("--heldout-pairs", type=int, default=0, help="Record each held-out two-fault pair (faults.HELDOUT_PAIRS) this many times")
    rec.add_argument("--start", type=int, default=None, help="Number of the first new incident (default 1); use it to add a batch after the existing ones")

    sub.add_parser("faults", help="List the fault catalogue")

    inv = sub.add_parser("investigate", help="Investigate one recorded incident and print the answer")
    inv.add_argument("incident")
    inv.add_argument("--agent", default="agent", help="agent | agent-v2 | agent-v3 | hybrid | hybrid-v3 | agent-no-map | single-prompt | triage")
    inv.add_argument("--model", default="gemini:gemma-4-31b-it")

    ev = sub.add_parser("eval", help="Run an agent over recorded incidents and grade it against ground truth")
    ev.add_argument("--agent", default="agent", help="agent | agent-v2 | agent-v3 | hybrid | hybrid-v3 | agent-no-map | single-prompt | triage")
    ev.add_argument("--model", default="gemini:gemma-4-31b-it")
    ev.add_argument("--limit", type=int, default=0, help="Only the first N incidents (0 = all)")
    ev.add_argument("--smoke", action="store_true", help="A fixed 20-incident subset, for CI")
    ev.add_argument("--name", default="", help="Name for the results file")
    ev.add_argument("--workers", type=int, default=0, help="Parallel investigations (default: 1 with a model, 4 for triage)")
    ev.add_argument("--rpm", type=float, default=-1, help="Max model requests a minute (default: 14 for Gemini free tier, else no cap; 0 = no cap)")
    ev.add_argument("--quiet", action="store_true", help="Only print one line per finished incident")
    ev.add_argument("--set", default="main", choices=["main", "heldout"], help="main: the 101 incidents; heldout: the two-fault held-out set")
    ev.add_argument("--only", default="", choices=["", "two-fault"], help="Only the two-fault incidents of the set")
    ev.add_argument("--fresh", action="store_true", help="Ignore an earlier results file for this run and start over")
    cm = sub.add_parser("check-model", help="Send one tiny request to the model, to check the key and the network")
    cm.add_argument("--model", default="gemini:gemma-4-31b-it")

    sub.add_parser("tidy", help="Remove lab-reset artifacts from recorded incidents")
    sub.add_parser("regrade", help="Grade stored results again against the current truth files")
    sub.add_parser("report", help="Rebuild results/README.md from every results file")
    sub.add_parser("export-console", help="Write incidents and results into the console's public data folder")
    lv = sub.add_parser("live", help="Live mode for the console: break the running lab, investigate, approve the fix")
    lv.add_argument("--model", default="gemini:gemma-4-31b-it")
    lv.add_argument("--port", type=int, default=8787)
    sub.add_parser("mcp", help="Serve the investigation tools over MCP (stdio); set PAGERLESS_INCIDENT")

    args = p.parse_args(argv)

    if args.cmd == "record":
        from . import campaign, faults
        ids = list(faults.FAULTS) if args.faults == "all" else args.faults.split(",")
        asyncio.run(campaign.campaign(ids, args.runs, args.pairs, args.seed, start_index=args.start, heldout_pairs=args.heldout_pairs))
    elif args.cmd == "live":
        from .live import serve
        serve(args.model, args.port)
    elif args.cmd == "faults":
        from . import faults
        for f in faults.FAULTS.values():
            print(f"{f.id:18} {f.category:20} {f.culprit:10} {f.title}")
    elif args.cmd == "investigate":
        import json
        from . import evals
        result = evals.investigate(args.incident, args.agent, args.model)
        print(json.dumps(result, indent=2))
    elif args.cmd == "eval":
        from . import evals
        evals.run_eval(args.agent, args.model, limit=args.limit, smoke=args.smoke, name=args.name, workers=args.workers, rpm=args.rpm, quiet=args.quiet, resume=not args.fresh, incident_set=args.set, only=args.only)
    elif args.cmd == "check-model":
        from . import evals
        raise SystemExit(0 if evals.check_model(args.model) else 1)
    elif args.cmd == "regrade":
        from .evals import regrade
        for run, n in regrade().items():
            print(f"{run}: {n} grade(s) changed")
    elif args.cmd == "tidy":
        from .campaign import tidy
        print(f"Tidied {tidy()} incidents")
    elif args.cmd == "report":
        from . import report
        report.write_report()
    elif args.cmd == "export-console":
        from . import export
        export.export_console()
    elif args.cmd == "mcp":
        from . import mcp_server
        mcp_server.main()


if __name__ == "__main__":
    main(sys.argv[1:])
