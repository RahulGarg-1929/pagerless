"""Free-tier providers: presets, rate caps, quota detection, and the
check-model command, all against mocked HTTP."""

import json

import httpx
import pytest

from pagerless import evals, llm


@pytest.fixture
def fake_http(monkeypatch):
    sleeps, seen = [], []
    monkeypatch.setattr(llm.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(llm, "_rpm", 0.0)

    def install(handler):
        def wrapped(request):
            seen.append(request)
            return handler(request)
        monkeypatch.setattr(llm, "_client", httpx.Client(transport=httpx.MockTransport(wrapped)))
        return seen, sleeps
    return install


def _openai_reply(text="", calls=()):
    msg = {"role": "assistant", "content": text or None,
           "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}} for i, (n, a) in enumerate(calls)] or None}
    return {"choices": [{"message": msg}], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}


@pytest.mark.parametrize("model,host,key_var,sent_model", [
    ("groq:openai/gpt-oss-120b", "api.groq.com", "GROQ_API_KEY", "openai/gpt-oss-120b"),
    ("openrouter:qwen/qwen3-coder:free", "openrouter.ai", "OPENROUTER_API_KEY", "qwen/qwen3-coder:free"),
    ("cerebras:gpt-oss-120b", "api.cerebras.ai", "CEREBRAS_API_KEY", "gpt-oss-120b"),
    ("nvidia:openai/gpt-oss-120b", "integrate.api.nvidia.com", "NVIDIA_API_KEY", "openai/gpt-oss-120b"),
])
def test_openai_compatible_hosts(fake_http, monkeypatch, model, host, key_var, sent_model):
    monkeypatch.setenv(key_var, "k-123")
    seen, _ = fake_http(lambda r: httpx.Response(200, json=_openai_reply(calls=[("get_alert", {})])))
    reply = llm.make_provider(model).complete("sys", [{"role": "user", "content": "go"}])
    req = seen[0]
    assert req.url.host == host and req.url.path.endswith("/chat/completions")
    assert req.headers["authorization"] == "Bearer k-123"
    body = json.loads(req.content)
    assert body["model"] == sent_model and body["tools"]
    assert reply.tool_calls[0].name == "get_alert" and reply.input_tokens == 10


def test_missing_key_names_the_variable(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="Set GROQ_API_KEY"):
        llm.make_provider("groq:openai/gpt-oss-120b").complete("s", [{"role": "user", "content": "x"}])


def test_unknown_provider_lists_the_options():
    with pytest.raises(ValueError, match="groq.*openrouter"):
        llm.make_provider("nope:model")


def test_default_rate_caps_fit_free_tiers():
    assert llm.default_rpm("gemini:gemma-4-31b-it") == 6
    assert llm.default_rpm("gemini:gemini-2.5-flash-lite") == 14
    assert llm.default_rpm("groq:openai/gpt-oss-120b") == 3
    assert llm.default_rpm("openrouter:x/y:free") == 18
    assert llm.default_rpm("anthropic:claude-haiku-4-5") == 0
    assert llm.default_rpm("ollama:qwen3:8b") == 0


@pytest.mark.parametrize("body", [
    {"error": {"message": "Rate limit reached for model `openai/gpt-oss-120b` on tokens per day (TPD): Limit 200000, Used 199000", "type": "tokens", "code": "rate_limit_exceeded"}},
    {"error": {"message": "Rate limit exceeded: free-models-per-day. Add 10 credits to unlock 1000 free model requests per day", "code": 429}},
])
def test_daily_limits_of_other_hosts_stop_the_run(fake_http, body):
    seen, sleeps = fake_http(lambda r: httpx.Response(429, json=body))
    with pytest.raises(llm.QuotaExhausted):
        llm._post("https://x/y", {}, {})
    assert len(seen) == 1 and not sleeps


def test_per_minute_limits_wait_for_retry_after(fake_http):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "7.66"}, json={"error": {"message": "Rate limit reached on tokens per minute (TPM)"}})
        return httpx.Response(200, json={"ok": True})

    _, sleeps = fake_http(handler)
    assert llm._post("https://x/y", {}, {}) == {"ok": True}
    assert sleeps == [pytest.approx(8.16)]


def test_gemma_without_system_instructions_falls_back(fake_http, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")

    def handler(request):
        body = json.loads(request.content)
        if "systemInstruction" in body:
            return httpx.Response(400, json={"error": {"code": 400, "message": "Developer instruction is not enabled for models/gemma-4-31b-it"}})
        assert body["contents"][0]["parts"][0]["text"].startswith("SYSTEM")
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"functionCall": {"name": "get_alert", "args": {}}}]}}], "usageMetadata": {"promptTokenCount": 5}})

    seen, _ = fake_http(handler)
    p = llm.make_provider("gemini:gemma-4-31b-it")
    assert p.complete("SYSTEM", [{"role": "user", "content": "go"}]).tool_calls[0].name == "get_alert"
    assert p.complete("SYSTEM", [{"role": "user", "content": "go"}]).tool_calls  # remembers: no second 400
    assert len(seen) == 3


def test_check_model_tests_tool_calling(fake_http, monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    replies = iter([_openai_reply("OK"), _openai_reply(calls=[("get_alert", {})])])
    fake_http(lambda r: httpx.Response(200, json=next(replies)))
    assert evals.check_model("groq:openai/gpt-oss-120b")
    out = capsys.readouterr().out
    assert "Tool calling OK" in out and "at most 3 requests a minute" in out


def test_check_model_fails_when_the_model_will_not_call_tools(fake_http, monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    replies = iter([_openai_reply("OK"), _openai_reply("I would look at the alert.")])
    fake_http(lambda r: httpx.Response(200, json=next(replies)))
    assert not evals.check_model("groq:openai/gpt-oss-120b")
    assert "instead of calling a tool" in capsys.readouterr().out


def test_slow_requests_print_a_heartbeat(monkeypatch, capsys):
    import time as _time
    monkeypatch.setattr(llm._heartbeat, "EVERY", 0.05)
    monkeypatch.setattr(llm, "_rpm", 0.0)

    def handler(request):
        _time.sleep(0.18)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(llm, "_client", httpx.Client(transport=httpx.MockTransport(handler)))
    assert llm._post("https://x/y", {}, {}) == {"ok": True}
    err = capsys.readouterr().err
    assert "still waiting for the model" in err


def test_a_request_that_never_finishes_is_abandoned(monkeypatch):
    import threading as _th
    monkeypatch.setattr(llm, "TIMEOUT", httpx.Timeout(0.05, connect=0.05))
    monkeypatch.setattr(llm, "_rpm", 0.0)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    release = _th.Event()
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            release.wait(5)  # stalls past every httpx timeout
        return httpx.Response(200, json={"ok": True})

    real_join = _th.Thread.join
    monkeypatch.setattr(_th.Thread, "join", lambda self, timeout=None: real_join(self, 0.2 if timeout else None))
    mock = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(llm, "_http", lambda: mock)
    try:
        assert llm._post("https://x/y", {}, {}) == {"ok": True}
    finally:
        release.set()
    assert len(calls) == 2


def test_output_length_is_capped(fake_http, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    seen, _ = fake_http(lambda r: httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}))
    llm.make_provider("gemini:gemma-4-31b-it", with_tools=False).complete("s", [{"role": "user", "content": "x"}])
    assert json.loads(seen[0].content)["generationConfig"]["maxOutputTokens"] == llm.MAX_OUTPUT_TOKENS


def test_overloaded_servers_get_longer_backoff(fake_http):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503 if len(calls) < 8 else 200, json={"ok": True} if len(calls) >= 8 else {"error": {"code": 503}})

    _, sleeps = fake_http(handler)
    assert llm._post("https://x/y", {}, {}) == {"ok": True}
    assert len(calls) == 8 and sleeps == [5, 10, 20, 40, 60, 60, 60]


def test_mcp_taskgroup_errors_are_unwrapped_and_skipped(tmp_path, monkeypatch, capsys):
    from pagerless import campaign
    monkeypatch.setattr(evals, "RESULTS", tmp_path)

    def boom(*a, **k):
        raise ExceptionGroup("unhandled errors in a TaskGroup", [RuntimeError("503 from model provider: overloaded")])
    monkeypatch.setattr(evals, "investigate", boom)
    out = evals.run_eval("agent", "scripted:x", limit=1, name="scratch-eg", quiet=True)
    row = out["rows"][0]
    assert row["infra_error"] and row["run"]["error"].startswith("RuntimeError: 503")
    assert "retried on the next run" in capsys.readouterr().out
