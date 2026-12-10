"""Control of the running lab: flags, config deploys, the database, the network and containers.

Everything here talks to the Docker Compose stack in the repository root.
Services read their flags and config from Redis every second.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ["docker", "compose", "-f", str(ROOT / "docker-compose.yml")]
SERVICES = ["gateway", "payments", "ledger", "bank", "notifier"]
DEFAULT_VERSIONS = {"gateway": "v3.4.1", "payments": "v2.7.3", "ledger": "v1.11.0", "bank": "v0.9.2", "notifier": "v2.2.0"}


def sh(args: list[str], input: str | None = None, check: bool = True) -> str:
    res = subprocess.run(args, input=input, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"{' '.join(args)} failed: {res.stderr.strip() or res.stdout.strip()}")
    return res.stdout


def container(service: str) -> str:
    return f"pagerless-{service}-1"


def redis(*args: str) -> str:
    return sh(["docker", "exec", container("redis"), "redis-cli", *args]).strip()


def psql(sql: str) -> str:
    return sh(["docker", "exec", container("postgres"), "psql", "-U", "pagerless", "-d", "pagerless", "-tAc", sql]).strip()


def set_flag(service: str, name: str, value) -> None:
    redis("HSET", f"pl:flags:{service}", name, json.dumps(value))


def clear_flags(service: str) -> None:
    redis("DEL", f"pl:flags:{service}")


def set_config(service: str, key: str, value) -> None:
    redis("HSET", f"pl:config:{service}", key, json.dumps(value))


def get_config(service: str) -> dict:
    raw = redis("HGETALL", f"pl:config:{service}").splitlines()
    return {raw[i]: json.loads(raw[i + 1]) for i in range(0, len(raw) - 1, 2)}


def clear_config(service: str) -> None:
    redis("DEL", f"pl:config:{service}")


def record_deploy(service: str, kind: str, version: str, summary: str, config_before: dict | None = None, config_after: dict | None = None, ts: float | None = None) -> dict:
    """Appends to the deploy log, the record a CD system would keep."""
    entry = {"ts": ts or time.time(), "service": service, "kind": kind, "version": version, "summary": summary}
    if config_before is not None:
        entry["config_before"] = config_before
        entry["config_after"] = config_after
    redis("RPUSH", "pl:deploys", json.dumps(entry))
    if kind in ("deploy", "rollback"):
        redis("SET", f"pl:version:{service}", version)
    return entry


def deploy_config(service: str, changes: dict, version: str, summary: str) -> dict:
    before = get_config(service)
    for k, v in changes.items():
        set_config(service, k, v)
    return record_deploy(service, "config", version, summary, before, {**before, **changes})


def deploys_between(start: float, end: float) -> list[dict]:
    rows = [json.loads(x) for x in redis("LRANGE", "pl:deploys", "0", "-1").splitlines() if x]
    return sorted((r for r in rows if start <= r["ts"] <= end), key=lambda r: r["ts"])


def toxiproxy(method: str, path: str, body: dict | None = None) -> None:
    httpx.request(method, f"http://localhost:8474{path}", json=body, timeout=5).raise_for_status()


def docker_events(since: float, until: float) -> list[dict]:
    """Container lifecycle events, like `kubectl get events`: restarts and out-of-memory kills."""
    out = sh(["docker", "events", "--since", str(int(since)), "--until", str(int(until) + 1), "--filter", "type=container", "--format", "{{json .}}"])
    events = []
    for line in out.splitlines():
        e = json.loads(line)
        name = e.get("Actor", {}).get("Attributes", {}).get("com.docker.compose.service")
        action = e.get("Action") or e.get("status")
        if name in SERVICES and action in ("die", "oom", "start", "restart", "kill", "update"):
            attrs = e.get("Actor", {}).get("Attributes", {})
            events.append({"ts": e.get("timeNano", 0) / 1e9, "service": name, "event": action, "exit_code": attrs.get("exitCode")})
    return events


def refund_double_charges() -> None:
    """Refunds double charges from the last incident, so reconciliation does not
    keep reporting them into the next one. Client retries of payments made
    during an idempotency incident can still double charge for a while after
    the fix, so the campaign calls this again just before the next window."""
    psql(
        "update ledger_entries set client_key = client_key || '#refunded-' || id "
        "where created_at > now() - interval '5 minutes' and client_key in ("
        "select client_key from ledger_entries where created_at > now() - interval '5 minutes' "
        "and direction = 'credit' group by client_key having count(*) > 1)"
    )


def restart_bloated(limit_mb: float = 200) -> list[str]:
    """Node rarely hands memory back to the OS after a burst (a slow bank can
    leave thousands of pending requests behind), so restart any service that is
    still bloated, as an on-call engineer would after the incident."""
    restarted = []
    for s in SERVICES:
        try:
            r = httpx.get("http://localhost:9090/api/v1/query", params={"query": f'process_memory_rss_bytes{{job="{s}"}}'}, timeout=5).json()
            values = [float(x["value"][1]) for x in r["data"]["result"]]
        except (httpx.HTTPError, KeyError, ValueError):
            continue
        if values and max(values) / 1e6 > limit_mb:
            sh(["docker", "restart", container(s)])
            restarted.append(s)
    return restarted


def restart_services() -> None:
    sh(["docker", "restart", *[container(s) for s in SERVICES]])


def reset() -> None:
    """Puts every knob back to normal, so the next incident starts from a healthy system."""
    for s in SERVICES:
        clear_flags(s)
        clear_config(s)
        redis("SET", f"pl:version:{s}", DEFAULT_VERSIONS[s])
    redis("CONFIG", "SET", "maxmemory", "0")
    restart_bloated()
    # Each incident gets its own change history; leftovers from the previous
    # incident would otherwise show up as unexplained deploys.
    redis("DEL", "pl:deploys")
    psql("create index if not exists ledger_entries_payment_id_idx on ledger_entries (payment_id)")
    refund_double_charges()
    try:
        toxiproxy("DELETE", "/proxies/payments_to_ledger/toxics/latency_downstream")
    except httpx.HTTPError:
        pass
    # Only touch the gateway's CPU limit if a fault changed it: a docker
    # "update" event would otherwise show up in every incident's container events.
    if sh(["docker", "inspect", "-f", "{{.HostConfig.NanoCpus}}", container("gateway")]).strip() != "1000000000":
        sh(["docker", "update", "--cpus", "1.0", container("gateway")])


def healthy(timeout_s: float = 120) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if httpx.get("http://localhost:8080/health", timeout=2).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(2)
    return False
