import time

import pytest


@pytest.fixture
def snapshot():
    """A small hand-made incident: the ledger starts deadlocking after a deploy."""
    t = 1_800_000_000.0
    alert_ts = t + 90
    logs = [
        {"ts": t + 5, "service": "bank", "level": "warn", "message": "certificate for partner endpoint expires in 23 days", "attrs": {"bank": "ICICI"}},
        {"ts": t + 50, "service": "ledger", "level": "info", "message": "new version running", "attrs": {"version": "v1.12.0"}},
    ]
    for i in range(12):
        logs.append({"ts": t + 60 + i * 3, "service": "ledger", "level": "error", "message": "ledger posting failed: deadlock detected", "attrs": {"payment_id": str(2000100 + i)}})
        logs.append({"ts": t + 61 + i * 3, "service": "payments", "level": "error", "message": "ledger rejected entry", "attrs": {"status": "500"}})
    spans = [
        {"trace_id": "a" * 32, "span_id": "1", "parent_id": None, "service": "gateway", "name": "POST /pay", "start": t + 70, "duration_ms": 1300.0, "status": "error", "status_message": "", "attrs": {}},
        {"trace_id": "a" * 32, "span_id": "2", "parent_id": "1", "service": "payments", "name": "POST /payments", "start": t + 70.1, "duration_ms": 1250.0, "status": "error", "status_message": "", "attrs": {}},
        {"trace_id": "a" * 32, "span_id": "3", "parent_id": "2", "service": "ledger", "name": "POST /entries", "start": t + 70.2, "duration_ms": 1100.0, "status": "error", "status_message": "", "attrs": {}},
        {"trace_id": "a" * 32, "span_id": "4", "parent_id": "3", "service": "ledger", "name": "pg.query:UPDATE", "start": t + 70.3, "duration_ms": 1050.0, "status": "error", "status_message": "deadlock detected", "attrs": {"db.query.text": "update accounts set balance_paise = balance_paise + $1 where id = $2"}},
    ]
    return {
        "id": "inc-test",
        "window": {"start": t, "end": t + 130},
        "alert": {"name": "PaymentFailureRate", "summary": "More than 5% of payments are ending in failure", "value": 0.2, "threshold": 0.05, "unit": "ratio", "fired_at": alert_ts},
        "metrics": {
            "ledger_postings_per_s": {"description": "Ledger postings per second, by result", "series": [
                {"labels": {"result": "posted"}, "points": [[int(t + i * 5), 20.0] for i in range(27)]},
                {"labels": {"result": "deadlock"}, "points": [[int(t + i * 5), 0.0 if i < 11 else 3.0] for i in range(27)]},
            ]},
        },
        "logs": logs,
        "traces": spans,
        "deploys": [{"ts": t + 48, "service": "ledger", "kind": "deploy", "version": "v1.12.0", "summary": "Move balance updates into a shared helper"},
                    {"ts": t + 30, "service": "notifier", "kind": "deploy", "version": "v2.2.1", "summary": "Copy change in the receipt email footer"}],
        "events": [],
    }


@pytest.fixture
def truth():
    return {"id": "inc-test", "faults": [{"fault": "deadlock", "category": "deadlock", "culprit": "ledger", "accepted_components": ["ledger", "postgres"], "title": "", "params": {}}]}
