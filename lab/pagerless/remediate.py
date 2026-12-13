"""Fixes a person can approve in live mode, from a fixed allow-list.

The agent only proposes a fix ({"action", "target"}). Nothing runs until a
person presses Approve in the console, and even then only these actions, on
our four services and Redis, exist (the bank is a partner's system). Anything else (contact the partner bank,
fix the code) is reported as needing a person and changes nothing.

Each action is what an on-call engineer would really do, not a back door to
the fault's own switch: a rollback undoes the service's flags, config and
version and redeploys it; a restart only restarts. So a wrong diagnosis gets a
fix that doesn't clear the alert, which is the point of checking.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import lab

ACTIONS = ("rollback", "revert_config", "restart", "scale", "add_index")
NEEDS_A_PERSON = ("contact_partner", "fix_code", "other")


@dataclass
class Outcome:
    ran: bool
    text: str


def _latest_change(service: str) -> dict | None:
    rows = [r for r in lab.deploys_between(0, 1e12) if r["service"] == service]
    return rows[-1] if rows else None


def rollback(target: str) -> str:
    last = _latest_change(target)
    if target == "ledger" and last and last["kind"] == "migration":
        lab.psql("create index if not exists ledger_entries_payment_id_idx on ledger_entries (payment_id)")
        lab.record_deploy("ledger", "rollback", last["version"] + "-down", f"Roll back migration {last['version']}")
        return f"Rolled back migration {last['version']} (index ledger_entries_payment_id_idx recreated)"
    lab.clear_flags(target)
    lab.clear_config(target)
    version = lab.DEFAULT_VERSIONS[target]
    lab.record_deploy(target, "rollback", version, f"Roll back {target} to {version}")
    lab.sh(["docker", "restart", lab.container(target)])
    return f"Rolled back {target} to {version} (flags and config reset, service redeployed)"


def revert_config(target: str) -> str:
    before = lab.get_config(target)
    if not before:
        return f"{target} has no config changes to revert"
    lab.clear_config(target)
    lab.record_deploy(target, "config", "revert", f"Revert config of {target}", before, {})
    return f"Reverted {target} config ({', '.join(sorted(before))}) to defaults"


def restart(target: str) -> str:
    lab.sh(["docker", "restart", lab.container(target)])
    return f"Restarted {target}"


def scale(target: str) -> str:
    if target == "gateway":
        lab.sh(["docker", "update", "--cpus", "1.0", lab.container("gateway")])
        return "Gave the gateway a full CPU"
    if target == "redis":
        lab.redis("CONFIG", "SET", "maxmemory", "0")
        return "Removed the Redis memory limit"
    return f"{target} has no CPU or memory limit to raise"


def add_index(target: str) -> str:
    lab.psql("create index if not exists ledger_entries_payment_id_idx on ledger_entries (payment_id)")
    return "Created index ledger_entries_payment_id_idx on ledger_entries (payment_id)"


# The bank is a partner's system: nothing here can roll it back or restart it.
OURS = [s for s in lab.SERVICES if s != "bank"]
RUN = {"rollback": rollback, "revert_config": revert_config, "restart": restart, "scale": scale, "add_index": add_index}
TARGETS = {"rollback": OURS, "revert_config": OURS, "restart": OURS + ["redis"], "scale": OURS + ["redis"], "add_index": ["ledger", "postgres"]}


def check(fix: dict | None) -> str:
    """Why a fix can't run, or "" if it can."""
    if not fix:
        return "The answer has no fix to apply."
    action, target = str(fix.get("action", "")), str(fix.get("target", ""))
    if action in NEEDS_A_PERSON or action not in RUN:
        return f"'{action}' can't be automated: {fix.get('description', '')}".strip()
    if target not in TARGETS[action]:
        return f"'{action}' is not allowed on '{target}'"
    return ""


def apply(fix: dict | None) -> Outcome:
    problem = check(fix)
    if problem:
        return Outcome(False, problem)
    target = "ledger" if fix["target"] == "postgres" else fix["target"]
    return Outcome(True, RUN[fix["action"]](target))
