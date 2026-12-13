import httpx
import pytest

from pagerless import llm


@pytest.fixture
def fake_http(monkeypatch):
    sleeps = []
    monkeypatch.setattr(llm.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(llm, "_rpm", 0.0)

    def install(handler):
        monkeypatch.setattr(llm, "_client", httpx.Client(transport=httpx.MockTransport(handler)))
        return sleeps
    return install


def test_rate_limit_is_retried_with_server_delay(fake_http):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(429, json={"error": {"code": 429, "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"}]}})
        return httpx.Response(200, json={"ok": True})

    sleeps = fake_http(handler)
    assert llm._post("https://x/y", {}, {}) == {"ok": True}
    assert sleeps == [38.0, 38.0]


def test_timeouts_are_retried_then_reported(fake_http):
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    fake_http(handler)
    with pytest.raises(RuntimeError, match="timed out"):
        llm._post("https://x/y", {}, {})


def test_client_errors_fail_fast(fake_http):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(400, json={"error": {"message": "API key not valid"}})

    fake_http(handler)
    with pytest.raises(RuntimeError, match="400"):
        llm._post("https://x/y", {}, {})
    assert len(calls) == 1


def test_requests_per_minute_cap(monkeypatch):
    sleeps = []
    monkeypatch.setattr(llm.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(llm, "_next_slot", 0.0)
    llm.set_rpm(30)
    try:
        for _ in range(3):
            llm._wait_for_slot()
    finally:
        llm.set_rpm(0)
    # the 2nd and 3rd requests wait about 2s and 4s
    assert len(sleeps) == 2 and 1.5 < sleeps[0] < 2.1 and 3.5 < sleeps[1] < 4.1


def _quota_body(quota_id):
    return {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "You exceeded your current quota, please check your plan and billing details.",
                      "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": quota_id, "quotaValue": "1000"}]},
                                  {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "20s"}]}}


def test_daily_quota_stops_immediately_but_per_minute_is_retried(fake_http):
    calls = []

    def daily(request):
        calls.append(1)
        return httpx.Response(429, json=_quota_body("GenerateRequestsPerDayPerProjectPerModel-FreeTier"))

    fake_http(daily)
    with pytest.raises(llm.QuotaExhausted):
        llm._post("https://x/y", {}, {})
    assert len(calls) == 1

    def per_minute(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(429, json=_quota_body("GenerateRequestsPerMinutePerProjectPerModel-FreeTier"))
        return httpx.Response(200, json={"ok": True})

    sleeps = fake_http(per_minute)
    assert llm._post("https://x/y", {}, {}) == {"ok": True}
    assert sleeps == [21.0]


def test_tokens_per_minute_cap(monkeypatch):
    sleeps, clock = [], [1000.0]
    monkeypatch.setattr(llm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(llm.time, "sleep", lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)))
    llm.set_tpm(10000)
    try:
        llm._wait_for_tokens(6000)   # goes now
        llm._wait_for_tokens(3000)   # still fits in the minute
        clock[0] += 10
        llm._wait_for_tokens(4000)   # would make 13K: waits until the first 6K is a minute old
        llm._wait_for_tokens(20000)  # bigger than the cap: waits for an empty minute
    finally:
        llm.set_tpm(0)
    assert sleeps == [50.0, 60.0]


def test_default_tpm(monkeypatch):
    monkeypatch.delenv("PAGERLESS_TPM", raising=False)
    assert llm.default_tpm("gemini:gemma-4-31b-it") == 14000
    assert llm.default_tpm("gemini:gemini-2.5-flash-lite") == 0
    monkeypatch.setenv("PAGERLESS_TPM", "0")
    assert llm.default_tpm("gemini:gemma-4-31b-it") == 0
