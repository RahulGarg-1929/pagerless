"""The fault catalogue: 14 ways to break the payments system, plus two-at-once incidents.

Each fault knows how to start and stop itself, and what the right answer is.
That answer becomes the ground truth the agent is graded against; the agent
never sees it.
"""

from __future__ import annotations

import random
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from . import lab

# The answer space the agent chooses from. Giving the agent a fixed list keeps
# grading automatic; the README discusses what that does and doesn't measure.
CATEGORIES = {
    "missing_index": "A database query lost its index and now scans the whole table",
    "connection_leak": "Code takes database connections and never gives them back, so the pool runs dry",
    "dependency_latency": "A downstream dependency became slow",
    "bad_config": "A configuration change set a wrong value",
    "retry_storm": "Retries without backoff multiply load on a struggling dependency",
    "poison_message": "One malformed queue message blocks a consumer",
    "memory_leak": "A process keeps memory it should free, until it is killed and restarts",
    "cache_eviction": "The cache ran out of memory: it evicts entries and rejects writes",
    "code_defect": "A code change introduced a logic bug",
    "rate_limited": "A third party is rejecting requests for exceeding its rate limit",
    "network_latency": "The network between two services became slow",
    "deadlock": "Database transactions lock rows in conflicting orders and deadlock",
    "cpu_throttling": "A container is starved of CPU",
    "clock_skew": "A server clock is wrong, breaking time-based checks",
}
COMPONENTS = ["gateway", "payments", "ledger", "bank", "notifier", "postgres", "redis", "redpanda", "network"]


@dataclass
class Fault:
    id: str
    category: str
    culprit: str
    accepted: list[str]
    title: str
    inject: Callable[[random.Random], dict]
    clear: Callable[[], None]
    alert_wait_s: int = 100
    notes: str = ""
    tags: list[str] = field(default_factory=list)


def _missing_index(rng):
    lab.psql("drop index if exists ledger_entries_payment_id_idx")
    lab.record_deploy("ledger", "migration", "0042_rebuild_ledger_indexes", "Rebuild indexes on ledger_entries to reclaim bloat")
    return {"table": "ledger_entries", "index": "ledger_entries_payment_id_idx"}


def _connection_leak(rng):
    rate = rng.choice([0.03, 0.05, 0.08])
    lab.set_flag("payments", "leak_connections", rate)
    lab.record_deploy("payments", "deploy", "v2.8.0", "Refactor error handling in the payment insert path")
    return {"leak_rate": rate}


def _bank_latency(rng):
    bank = rng.choice(["HDFC", "ICICI", "SBI"])
    extra = rng.choice([2500, 3500, 5000])
    lab.set_flag("bank", "slow_bank", {"bank": bank, "extraMs": extra})
    return {"bank": bank, "extra_ms": extra}


def _bad_config(rng):
    value = rng.choice([60, 90, 120])
    entry = lab.deploy_config("payments", {"bankTimeoutMs": value}, "config-2025", "Tighten outbound timeouts to fail fast")
    return {"key": "bankTimeoutMs", "value": value, "before": entry["config_before"].get("bankTimeoutMs", 2000)}


RETRY_DEFAULTS = {"retries": 2, "retryBackoffMs": 200, "retryJitter": True}  # payments' built-in settings


def _retry_storm(rng):
    retries = rng.choice([8, 10, 12])
    entry = lab.deploy_config("payments", {"retries": retries, "retryBackoffMs": 0, "retryJitter": False}, "config-2031",
                              "Retry failed bank calls straight away to lift the success rate")
    # The partner can serve about 45 charges a second (it is not in any config
    # the payments team can see). Normal traffic needs about 26.
    lab.set_flag("bank", "capacity_rps", 45)
    # The trigger: a short burst of bank errors, which the old retry settings
    # (2 retries with backoff and jitter) ride out. Immediate retries multiply
    # the load past the bank's capacity, and it stays overloaded after the
    # burst ends.
    delay, burst = rng.uniform(8, 15), rng.uniform(10, 15)

    def burst_on():
        lab.set_flag("bank", "error_rate", 0.6)
        threading.Timer(burst, lambda: lab.redis("HDEL", "pl:flags:bank", "error_rate")).start()
    threading.Timer(delay, burst_on).start()
    return {"retries": retries, "retryBackoffMs": 0, "before": {k: entry["config_before"].get(k, d) for k, d in RETRY_DEFAULTS.items()},
            "bank_capacity_rps": 45, "trigger": {"bank_error_rate": 0.6, "after_s": round(delay, 1), "for_s": round(burst, 1)}}


def _poison_message(rng):
    lab.set_flag("notifier", "dlq_disabled", True)
    time.sleep(2.5)  # services read flags every second; let the notifier pick it up first
    bad = rng.choice(['{"paymentId": "2001337", "status": 7}', '{"payment_id": 2001337, "state": "captured"}', "PAYMENT 2001337 captured"])
    subprocess.run(["docker", "exec", "-i", lab.container("redpanda"), "rpk", "topic", "produce", "payment-events"], input=bad + "\n", capture_output=True, text=True, check=True)
    return {"message": bad}


def _clear_poison():
    lab.clear_flags("notifier")
    # A non-JSON message makes the Kafka client stop the consumer for good, so
    # recovery is what an on-call engineer would do: restart the notifier.
    lab.sh(["docker", "restart", lab.container("notifier")])


def _memory_leak(rng):
    kb = rng.choice([250, 350])
    lab.set_flag("notifier", "leak_kb_per_message", kb)
    return {"kb_per_message": kb, "memory_limit_mb": 300}


def _clear_memory_leak():
    lab.clear_flags("notifier")
    lab.sh(["docker", "restart", lab.container("notifier")])


def _cache_eviction(rng):
    used = int([l for l in lab.redis("INFO", "memory").splitlines() if l.startswith("used_memory:")][0].split(":")[1])
    lab.redis("CONFIG", "SET", "maxmemory-policy", "volatile-lru")
    limit = max(1_000_000, used - 150_000)
    lab.redis("CONFIG", "SET", "maxmemory", str(limit))
    return {"maxmemory_bytes": limit, "used_bytes": used, "policy": "volatile-lru"}


def _clear_cache():
    lab.redis("CONFIG", "SET", "maxmemory", "0")


def _idempotency_bug(rng):
    lab.set_flag("payments", "idempotency_key_includes_timestamp", True)
    lab.record_deploy("payments", "deploy", "v2.9.0", "Move idempotency key generation into a shared helper")
    return {}


def _rate_limited(rng):
    rps = rng.choice([12, 16])
    lab.set_flag("bank", "rate_limit_rps", rps)
    return {"limit_rps": rps}


def _network_latency(rng):
    ms = rng.choice([900, 1500, 2500])
    lab.toxiproxy("POST", "/proxies/payments_to_ledger/toxics", {"name": "latency_downstream", "type": "latency", "stream": "downstream", "attributes": {"latency": ms, "jitter": ms // 5}})
    return {"from": "payments", "to": "ledger", "latency_ms": ms}


def _clear_network():
    lab.toxiproxy("DELETE", "/proxies/payments_to_ledger/toxics/latency_downstream")


def _deadlock(rng):
    lab.set_flag("ledger", "lock_order_bug", True)
    lab.record_deploy("ledger", "deploy", "v1.12.0", "Add a settlement sweep for merchant balances")
    return {}


def _cpu_throttling(rng):
    cpus = rng.choice([0.015, 0.02])
    lab.sh(["docker", "update", "--cpus", str(cpus), lab.container("gateway")])
    return {"cpus": cpus}


def _clear_cpu():
    lab.sh(["docker", "update", "--cpus", "1.0", lab.container("gateway")])


def _clock_skew(rng):
    offset = rng.choice([-1, 1]) * rng.choice([600_000, 900_000])
    lab.set_flag("gateway", "clock_offset_ms", offset)
    return {"offset_ms": offset}


def _clear(service):
    return lambda: lab.clear_flags(service)


def _clear_config(service):
    def clear():
        lab.clear_config(service)
        lab.clear_flags(service)
        lab.clear_flags("bank")
        lab.clear_config("bank")
    return clear


def _clear_index():
    lab.psql("create index if not exists ledger_entries_payment_id_idx on ledger_entries (payment_id)")


def _clear_version(service):
    def clear():
        lab.clear_flags(service)
        lab.redis("SET", f"pl:version:{service}", lab.DEFAULT_VERSIONS[service])
    return clear


FAULTS: dict[str, Fault] = {f.id: f for f in [
    Fault("missing_index", "missing_index", "ledger", ["ledger", "postgres"], "Index dropped by a migration", _missing_index, _clear_index),
    Fault("connection_leak", "connection_leak", "payments", ["payments"], "Payments leaks database connections", _connection_leak, _clear_version("payments")),
    Fault("bank_latency", "dependency_latency", "bank", ["bank"], "One partner bank is slow", _bank_latency, _clear("bank")),
    Fault("bad_config", "bad_config", "payments", ["payments"], "Bank timeout set far too low", _bad_config, _clear_config("payments")),
    Fault("poison_message", "poison_message", "notifier", ["notifier"], "A malformed event blocks the notifier", _poison_message, _clear_poison),
    Fault("memory_leak", "memory_leak", "notifier", ["notifier"], "Notifier leaks memory until it is killed", _memory_leak, _clear_memory_leak),
    Fault("cache_eviction", "cache_eviction", "redis", ["redis", "gateway"], "Redis memory limit set below what it already uses", _cache_eviction, _clear_cache),
    Fault("idempotency_bug", "code_defect", "payments", ["payments"], "Idempotency keys stop matching, so retries charge twice", _idempotency_bug, _clear_version("payments")),
    Fault("rate_limited", "rate_limited", "bank", ["bank"], "Partner bank starts rate limiting", _rate_limited, _clear("bank")),
    Fault("network_latency", "network_latency", "network", ["network", "ledger"], "Slow network between payments and ledger", _network_latency, _clear_network),
    Fault("deadlock", "deadlock", "ledger", ["ledger", "postgres"], "Ledger locks balances in conflicting order", _deadlock, _clear_version("ledger")),
    Fault("cpu_throttling", "cpu_throttling", "gateway", ["gateway"], "Gateway container starved of CPU", _cpu_throttling, _clear_cpu),
    Fault("clock_skew", "clock_skew", "gateway", ["gateway"], "Gateway clock drifted by minutes", _clock_skew, _clear("gateway")),
    Fault("retry_storm", "retry_storm", "payments", ["payments"], "Immediate retries overload the bank after a short error burst", _retry_storm, _clear_config("payments")),
]}

# Pairs on different services, so both can show up. In practice a fault that
# rejects requests at the gateway can starve the other one of traffic; when a
# recorded incident shows no trace of a fault, its truth marks it masked_by
# and the grader treats it as optional (see evals.grade).
PAIRS = [
    ("bank_latency", "memory_leak"),
    ("deadlock", "clock_skew"),
    ("missing_index", "poison_message"),
    ("rate_limited", "cache_eviction"),
    ("connection_leak", "network_latency"),
    ("bad_config", "memory_leak"),
    ("retry_storm", "memory_leak"),
    ("retry_storm", "cache_eviction"),
]

# The two-fault held-out set (inc-102 and later): pairs that never appear in
# PAIRS, so a fix for the two-fault gap that was built by reading the 13
# two-fault incidents above can't simply have learnt these combinations.
# Recorded once, before the residual check was run on any of them.
HELDOUT_PAIRS = [
    ("missing_index", "memory_leak"),
    ("deadlock", "poison_message"),
    ("network_latency", "memory_leak"),
    ("bank_latency", "poison_message"),
    ("connection_leak", "memory_leak"),
    ("rate_limited", "memory_leak"),
    ("bad_config", "poison_message"),
    ("deadlock", "bank_latency"),
    ("connection_leak", "bank_latency"),
    ("missing_index", "rate_limited"),
]

# Harmless changes that land near the fault, so "blame the latest deploy" is not enough.
RED_HERRINGS = [
    ("notifier", "deploy", "v2.2.1", "Copy change in the receipt email footer"),
    ("gateway", "deploy", "v3.4.2", "Bump fastify patch version"),
    ("bank", "deploy", "v0.9.3", "Add HDFC sandbox endpoint for tests"),
    ("ledger", "deploy", "v1.11.1", "Add index on accounts.updated_at for reports"),
    ("payments", "config", "config-2024", "Raise merchant webhook retry limit"),
    ("gateway", "config", "config-2023", "Lower log level for /health"),
]


# Routine changes that were already live before the incident. Every incident
# starts with two of these in its history, so "the only recent deploy" is never
# a free hint.
BACKGROUND_CHANGES = [
    ("gateway", "Add request id to access logs"),
    ("gateway", "Upgrade node base image to 24.11"),
    ("payments", "Add merchant category to payment events"),
    ("payments", "Remove unused refund feature flag"),
    ("ledger", "Add daily balance export job"),
    ("ledger", "Tidy up posting validation errors"),
    ("bank", "Add AXIS bank simulator profile"),
    ("bank", "Log partner response codes"),
    ("notifier", "Switch SMS templates to the new sender id"),
    ("notifier", "Batch email sends per merchant"),
]


def background_history(rng: random.Random, n: int = 2) -> list[dict]:
    now = time.time()
    picks = rng.sample(BACKGROUND_CHANGES, n)
    ages = sorted((rng.uniform(150, 450) for _ in picks), reverse=True)
    return [lab.record_deploy(svc, "deploy", lab.DEFAULT_VERSIONS[svc], summary, ts=now - age) for (svc, summary), age in zip(picks, ages)]


def red_herring(rng: random.Random, culprits: list[str]) -> dict | None:
    options = [r for r in RED_HERRINGS if r[0] not in culprits]
    if not options:
        return None
    service, kind, version, summary = rng.choice(options)
    if kind == "config":
        # A real config change that is harmless: it reloads and logs like any other.
        key = "webhookMaxRetries" if service == "payments" else "healthLogLevel"
        value = 8 if service == "payments" else "debug"
        return lab.deploy_config(service, {key: value}, version, summary)
    return lab.record_deploy(service, kind, version, summary)
