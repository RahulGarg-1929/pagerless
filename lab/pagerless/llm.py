"""Model providers behind one small interface, written against plain HTTP.

    provider:model, for example
      gemini:gemma-4-31b-it             needs GEMINI_API_KEY (free tier, own daily quota)
      gemini:gemini-2.5-flash-lite      needs GEMINI_API_KEY
      anthropic:claude-haiku-4-5        needs ANTHROPIC_API_KEY
      openai:gpt-4.1-mini               needs OPENAI_API_KEY
      groq:openai/gpt-oss-120b          needs GROQ_API_KEY
      openrouter:<vendor>/<model>:free  needs OPENROUTER_API_KEY
      cerebras:gpt-oss-120b             needs CEREBRAS_API_KEY
      nvidia:<vendor>/<model>           needs NVIDIA_API_KEY (build.nvidia.com)
      ollama:qwen3:4b                   a local model through Ollama's OpenAI-compatible API
      scripted:<path>                   replays a fixed list of steps (tests and demos)

A provider takes the conversation so far and returns either tool calls or a
final text, plus token counts for cost tracking.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import socket
import sys
import threading
import time
from dataclasses import dataclass, field

import httpx

from .tools import TOOL_SPECS

# Price per million tokens in US dollars (input, output). Check the provider's
# pricing page before quoting costs; these are only used to estimate.
PRICES_USD_PER_MTOK = {
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-3.1-flash-lite": (0.25, 1.50),
    "gemini-3-flash-preview": (0.50, 3.00),
    "gemini-3.5-flash": (1.50, 9.00),
    "gemma-4-26b-a4b-it": (0.0, 0.0),
    "gemma-4-31b-it": (0.0, 0.0),
    "claude-haiku-4-5": (1.00, 5.00),
    "gpt-4.1-mini": (0.40, 1.60),
}
USD_TO_INR = 85.0


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class Reply:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    # Provider-specific content to echo back verbatim on the next turn
    # (Gemini 3+ rejects function calls replayed without their thought signatures).
    raw: dict | None = None
    # True when the reply stopped at the output-token cap, so the text is cut off.
    truncated: bool = False


def cost_inr(model: str, input_tokens: int, output_tokens: int) -> float:
    name = model.split(":", 1)[-1]
    pin, pout = PRICES_USD_PER_MTOK.get(name, (0.0, 0.0))
    return (input_tokens * pin + output_tokens * pout) / 1e6 * USD_TO_INR


def _json_schema(spec: dict) -> dict:
    """Tools come either with a ready JSON schema ("schema", from the MCP server)
    or with the compact {"params": {name: (type, required)}} form."""
    if "schema" in spec:
        return spec["schema"]
    props, required = {}, []
    for name, (typ, req) in spec["params"].items():
        props[name] = {"type": typ}
        if req:
            required.append(name)
    return {"type": "object", "properties": props, "required": required}


# OpenAI-compatible hosts: base URL, key variable, and a requests-a-minute cap
# that fits their free tier (checked 10 Dec 2026; free tiers change often).
OPENAI_COMPATIBLE = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", 0),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", 3),          # 8K tokens a minute, 200K a day
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", 18),  # 20 a minute; 50 a day, 1,000 with $10 credit
    "cerebras": ("https://api.cerebras.ai/v1", "CEREBRAS_API_KEY", 5),       # gpt-oss-120b: 5 a minute, 1M tokens a day
    "nvidia": ("https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY", 35),  # about 40 a minute
    "ollama": ("http://localhost:11434/v1", "", 0),
}


def default_rpm(model: str) -> float:
    """A requests-a-minute cap that keeps a free key under its limit (0 = none)."""
    kind, _, name = model.partition(":")
    if kind == "gemini":
        # Gemma models on the Gemini API are limited by tokens a minute (about
        # 15K); an agent request is 2K to 5K tokens.
        return 6 if name.startswith("gemma") else 14
    return float(OPENAI_COMPATIBLE.get(kind, ("", "", 0))[2])


# Final answers are well under 2K tokens; the cap stops a model that loops
# from generating for minutes.
MAX_OUTPUT_TOKENS = int(os.environ.get("PAGERLESS_MAX_OUTPUT_TOKENS", "4096"))
# Thinking models (Gemma 4, Gemini 2.5+) spend output tokens on hidden reasoning
# before the answer, so a big prompt can use the whole cap and return no text.
# A cut-off reply is asked for once more with this larger cap.
MAX_OUTPUT_TOKENS_RETRY = int(os.environ.get("PAGERLESS_MAX_OUTPUT_TOKENS_RETRY", "16384"))


class Provider:
    """Messages are kept in a neutral form: {"role": "user"|"assistant"|"tool", ...}."""

    max_output_tokens: int = MAX_OUTPUT_TOKENS

    def __init__(self, model: str, tools: list[dict]):
        self.model = model
        self.tools = tools

    def complete(self, system: str, messages: list[dict]) -> Reply:  # pragma: no cover - interface
        raise NotImplementedError


# Network behaviour, tuned for free tiers and flaky home networks:
# - every request has a connect timeout and a read timeout, so nothing waits forever
# - rate limits (429) and overloads (5xx) are retried, honouring the server's retryDelay
# - an optional requests-per-minute cap keeps a free-tier key under its limit
# - IPv4 only by default: on some networks (WSL is a common one) IPv6 routes
#   exist but silently drop packets, and Python waits out the connect timeout
#   on every request before falling back. PAGERLESS_IPV6=1 allows IPv6 again.
TIMEOUT = httpx.Timeout(float(os.environ.get("PAGERLESS_HTTP_TIMEOUT", "180")), connect=15.0)
MAX_TRIES = 6
# Overloaded free servers (503) recover within minutes; give them longer than
# rate limits before giving up on an incident.
MAX_TRIES_OVERLOADED = 10
# httpx logs every request at INFO, which buries the eval's own progress lines.
logging.getLogger("httpx").setLevel(logging.WARNING)
_rpm = 0.0
_rate_lock = threading.Lock()
_next_slot = 0.0
_client: httpx.Client | None = None


class QuotaExhausted(RuntimeError):
    """The key's daily (or other long-window) quota is used up: retrying now is pointless."""


class ProviderUnavailable(RuntimeError):
    """The provider stayed overloaded, rate limited or unreachable through every
    retry. It is temporary: trying again a few minutes later usually works."""


def _long_quota(r: httpx.Response) -> str:
    """The quota id when a 429 is about a per-day quota, else ''."""
    try:
        body = r.json()
    except ValueError:
        return ""
    text = json.dumps(body)
    for d in body.get("error", {}).get("details", []) if isinstance(body, dict) else []:
        for v in d.get("violations", []):
            qid = str(v.get("quotaId", ""))
            if "PerDay" in qid or "per_day" in qid.lower():
                return qid
    low = text.lower()
    if "PerDay" in text or any(k in low for k in ("per day", "per-day", "per_day", "(tpd)", "(rpd)", "insufficient_quota")):
        return "daily quota"
    return ""


def set_rpm(rpm: float) -> None:
    """Caps model requests per minute across all threads (0 = no cap)."""
    global _rpm
    _rpm = max(0.0, rpm)


def default_tpm(model: str) -> float:
    """Input tokens a minute a free key allows (0 = no cap). Gemma on the Gemini
    API is limited to about 15K, far below what a few requests a minute of a
    growing agent conversation send, which is what turned into floods of 429s
    and 503s. PAGERLESS_TPM overrides it."""
    if os.environ.get("PAGERLESS_TPM"):
        return float(os.environ["PAGERLESS_TPM"])
    kind, _, name = model.partition(":")
    return 14000.0 if kind == "gemini" and name.startswith("gemma") else 0.0


_tpm = 0.0
_sent: list[tuple[float, int]] = []  # (when, estimated tokens) for the last minute


def set_tpm(tpm: float) -> None:
    """Caps estimated input tokens a minute across all threads (0 = no cap)."""
    global _tpm
    _tpm = max(0.0, tpm)
    _sent.clear()


def estimate_tokens(payload: dict) -> int:
    # About 4 characters a token for English and JSON; close enough for pacing.
    return len(json.dumps(payload)) // 4


def _wait_for_tokens(n: int) -> None:
    """Waits until sending n more tokens keeps the last minute under the cap.
    A request bigger than the whole cap waits for an empty minute and goes alone."""
    if not _tpm:
        return
    with _rate_lock:
        now = time.monotonic()
        _sent[:] = [(t, k) for t, k in _sent if t > now - 60]
        start = now
        for t in sorted({now} | {t + 60 for t, _ in _sent}):
            if t < now:
                continue
            if sum(k for u, k in _sent if u > t - 60) + n <= _tpm:
                start = t
                break
        else:
            start = max([now] + [t + 60 for t, _ in _sent])
        _sent.append((start, n))
    if start > now:
        if start - now >= 5:
            _note(f"pacing to stay under {_tpm:.0f} tokens a minute, waiting {start - now:.0f}s")
        _pause(start - now)


def _ipv4_only() -> None:
    """Like curl -4: look up IPv4 addresses only. Binding to an IPv4 address
    alone still lets the resolver ask for IPv6 records, which can stall on
    some networks (WSL is one) for longer than any request timeout."""
    if os.environ.get("PAGERLESS_IPV6") or getattr(socket.getaddrinfo, "_pagerless", False):
        return
    real = socket.getaddrinfo

    def getaddrinfo(host, port, family=0, *args, **kwargs):
        return real(host, port, socket.AF_INET if family in (0, socket.AF_UNSPEC) else family, *args, **kwargs)
    getaddrinfo._pagerless = True
    socket.getaddrinfo = getaddrinfo


def _http() -> httpx.Client:
    global _client
    _ipv4_only()
    if _client is None:
        transport = httpx.HTTPTransport(retries=1) if os.environ.get("PAGERLESS_IPV6") else httpx.HTTPTransport(local_address="0.0.0.0", retries=1)
        _client = httpx.Client(timeout=TIMEOUT, transport=transport)
    return _client


# Seconds spent waiting on purpose (our own rate caps, backoff before a retry)
# by the investigation that set this. asyncio.to_thread copies the context, so
# waits in worker threads are added to the same list. An investigation's time
# limit leaves these out: it is there to stop a stuck investigation, not one
# that is slow because a free key only allows a few requests a minute.
_waited: contextvars.ContextVar[list[float] | None] = contextvars.ContextVar("pagerless_waited", default=None)


def track_waits() -> list[float]:
    box = [0.0]
    _waited.set(box)
    return box


def _pause(seconds: float) -> None:
    box = _waited.get()
    if box is not None:
        box[0] += seconds
    time.sleep(seconds)


def _wait_for_slot() -> None:
    global _next_slot
    if not _rpm:
        return
    with _rate_lock:
        now = time.monotonic()
        slot = max(now, _next_slot)
        _next_slot = slot + 60.0 / _rpm
    if slot > now:
        _pause(slot - now)


def _retry_delay(r: httpx.Response, attempt: int) -> float:
    """Seconds to wait before retrying: the server's retryDelay or Retry-After if given."""
    try:
        for d in r.json().get("error", {}).get("details", []):
            if "retryDelay" in d:
                return min(65.0, float(str(d["retryDelay"]).rstrip("s")) + 1)
    except (ValueError, AttributeError):
        pass
    try:
        return min(65.0, float(r.headers.get("retry-after", "")) + 0.5)
    except ValueError:
        pass
    return min(65.0, 5.0 * (attempt + 1))


def _note(msg: str) -> None:
    print(f"    [model] {msg}", file=sys.stderr, flush=True)


class _heartbeat:
    """Says so every 30 s while a request is still waiting, so a slow model
    never looks like a hang."""

    EVERY = 30.0

    def __enter__(self):
        self._stop = threading.Event()
        t0 = time.monotonic()

        def beat():
            while not self._stop.wait(self.EVERY):
                _note(f"still waiting for the model ({time.monotonic() - t0:.0f}s; gives up at {TIMEOUT.read:.0f}s)")
        threading.Thread(target=beat, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        return False


def _hard_timeout_post(url: str, payload: dict, headers: dict) -> httpx.Response:
    """httpx's timeouts cover connecting and each read, but not name lookup,
    and on some networks (WSL's NAT is one) a connection can stall in ways
    they don't catch. This puts a wall-clock limit on the whole request: the
    stuck request is abandoned in its thread and a fresh connection is used."""
    global _client
    box: dict = {}
    client = _http()

    def run():
        try:
            box["r"] = client.post(url, json=payload, headers=headers)
        except BaseException as e:  # handed back to the caller below
            box["e"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(TIMEOUT.read + 20)
    if t.is_alive():
        _client = None  # never reuse a connection pool with a stuck request in it
        raise httpx.ReadTimeout(f"no complete reply within {TIMEOUT.read + 20:.0f}s")
    if "e" in box:
        raise box["e"]
    return box["r"]


def _post(url: str, payload: dict, headers: dict, tries: int = MAX_TRIES) -> dict:
    overloaded = False
    for attempt in range(max(tries, MAX_TRIES_OVERLOADED)):
        if attempt >= tries and not overloaded:
            break
        _wait_for_slot()
        _wait_for_tokens(estimate_tokens(payload))
        try:
            with _heartbeat():
                r = _hard_timeout_post(url, payload, headers)
        except httpx.TimeoutException as e:
            if attempt >= tries - 1:
                raise ProviderUnavailable(f"model provider timed out ({type(e).__name__}); check your network, or run `pagerless check-model`") from e
            _note(f"request timed out ({type(e).__name__}), retrying ({attempt + 2}/{tries})")
            continue
        except httpx.TransportError as e:
            if attempt >= tries - 1:
                raise ProviderUnavailable(f"could not reach model provider: {e}") from e
            _note(f"network error ({e}), retrying in 5s ({attempt + 2}/{tries})")
            _pause(5)
            continue
        if r.status_code == 429 and (quota := _long_quota(r)):
            raise QuotaExhausted(f"429 quota used up ({quota}): {r.text[:300]}")
        overloaded = r.status_code in (500, 502, 503, 504, 529)
        if (r.status_code == 429 and attempt < tries - 1) or (overloaded and attempt < max(tries, MAX_TRIES_OVERLOADED) - 1):
            delay = _retry_delay(r, attempt) if r.status_code == 429 else min(60.0, 5.0 * 2 ** attempt)
            what = "rate limited" if r.status_code == 429 else "provider overloaded"
            _note(f"{r.status_code} {what}, waiting {delay:.0f}s ({attempt + 2}/{MAX_TRIES_OVERLOADED if overloaded else tries})")
            _pause(delay)
            continue
        if r.status_code == 429 or overloaded:
            raise ProviderUnavailable(f"{r.status_code} from model provider: {r.text[:400]}")
        if r.status_code >= 400:
            raise RuntimeError(f"{r.status_code} from model provider: {r.text[:400]}")
        return r.json()
    raise ProviderUnavailable("model provider kept failing")


def complete_whole(provider: Provider, system: str, messages: list[dict]) -> Reply:
    """provider.complete, but a reply cut off at the output cap (usually because
    a thinking model spent the cap on reasoning) is asked for once more with a
    larger cap. Token counts include both attempts."""
    reply = provider.complete(system, messages)
    if not reply.truncated or reply.tool_calls or provider.max_output_tokens >= MAX_OUTPUT_TOKENS_RETRY:
        return reply
    _note(f"reply cut off at {provider.max_output_tokens} output tokens; asking again with up to {MAX_OUTPUT_TOKENS_RETRY}")
    cap = provider.max_output_tokens
    provider.max_output_tokens = MAX_OUTPUT_TOKENS_RETRY
    try:
        again = provider.complete(system, messages)
    finally:
        provider.max_output_tokens = cap
    again.input_tokens += reply.input_tokens
    again.output_tokens += reply.output_tokens
    return again


class OpenAICompatible(Provider):
    def __init__(self, model: str, tools: list[dict], base_url: str, api_key: str | None, key_var: str = ""):
        super().__init__(model, tools)
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key  # None: no key needed (local); "": needed but not set
        self.key_var = key_var

    def complete(self, system, messages):
        msgs = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "user":
                msgs.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                entry = {"role": "assistant", "content": m.get("content") or None}
                if m.get("tool_calls"):
                    entry["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.args)}} for c in m["tool_calls"]]
                msgs.append(entry)
            else:
                msgs.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
        payload = {
            "model": self.model.split(":", 1)[1],
            "messages": msgs,
            "temperature": 0,
            "max_tokens": self.max_output_tokens,
        }
        if self.tools:
            payload["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": _json_schema(t)}} for t in self.tools]
        if self.api_key == "":
            raise RuntimeError(f"Set {self.key_var} to use {self.model.split(':', 1)[0]} models")
        headers = {"authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        data = _post(f"{self.base_url}/chat/completions", payload, headers)
        if not data.get("choices"):
            raise RuntimeError(f"no choices in the provider's reply: {json.dumps(data)[:300]}")
        finish = data["choices"][0].get("finish_reason")
        choice = data["choices"][0]["message"]
        calls = []
        for c in choice.get("tool_calls") or []:
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(ToolCall(c["id"], c["function"]["name"], args))
        usage = data.get("usage", {})
        return Reply(choice.get("content") or "", calls, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0), truncated=finish == "length")


class Gemini(Provider):
    def complete(self, system, messages):
        contents = []
        for m in messages:
            if m["role"] == "user":
                contents.append({"role": "user", "parts": [{"text": m["content"]}]})
            elif m["role"] == "assistant":
                if m.get("raw") and "gemini_parts" in m["raw"]:
                    parts = m["raw"]["gemini_parts"]
                else:
                    parts = [{"text": m["content"]}] if m.get("content") else []
                    parts += [{"functionCall": {"name": c.name, "args": c.args}} for c in m.get("tool_calls", [])]
                contents.append({"role": "model", "parts": parts})
            else:
                part = {"functionResponse": {"name": m["name"], "response": {"result": m["content"]}}}
                if contents and contents[-1]["role"] == "user" and "functionResponse" in contents[-1]["parts"][0]:
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
        payload = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents, "generationConfig": {"temperature": 0, "maxOutputTokens": self.max_output_tokens}}
        if not system:
            payload.pop("systemInstruction")
        elif getattr(self, "fold_system", False) and contents:
            # Some Gemma versions on the Gemini API reject system instructions:
            # put them at the top of the first user turn instead.
            payload.pop("systemInstruction")
            first = contents[0]["parts"]
            contents[0] = {"role": "user", "parts": [{"text": system + "\n\n"}] + first}
        if self.tools:
            payload["tools"] = [{"functionDeclarations": [{"name": t["name"], "description": t["description"], **({"parameters": _json_schema(t)} if _json_schema(t)["properties"] else {})} for t in self.tools]}]
        name = self.model.split(":", 1)[1]
        key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not key:
            raise RuntimeError("Set GEMINI_API_KEY to use Gemini models")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{name}:generateContent"
        try:
            data = _post(url, payload, {"x-goog-api-key": key})
        except RuntimeError as e:
            if "systemInstruction" not in payload or not str(e).startswith("400") or "nstruction" not in str(e):
                raise
            self.fold_system = True
            return self.complete(system, messages)
        candidate = (data.get("candidates") or [{}])[0]
        parts = candidate.get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        calls = [ToolCall(f"call_{i}", p["functionCall"]["name"], p["functionCall"].get("args", {})) for i, p in enumerate(parts) if "functionCall" in p]
        usage = data.get("usageMetadata", {})
        return Reply(text, calls, usage.get("promptTokenCount", 0), usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0),
                     raw={"gemini_parts": parts} if parts else None, truncated=candidate.get("finishReason") == "MAX_TOKENS")


class Anthropic(Provider):
    def complete(self, system, messages):
        msgs = []
        for m in messages:
            if m["role"] == "user":
                msgs.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                content = [{"type": "text", "text": m["content"]}] if m.get("content") else []
                content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.args} for c in m.get("tool_calls", [])]
                msgs.append({"role": "assistant", "content": content})
            else:
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                if msgs and msgs[-1]["role"] == "user" and isinstance(msgs[-1]["content"], list):
                    msgs[-1]["content"].append(block)
                else:
                    msgs.append({"role": "user", "content": [block]})
        payload = {"model": self.model.split(":", 1)[1], "max_tokens": self.max_output_tokens, "system": system, "messages": msgs, "temperature": 0}
        if self.tools:
            payload["tools"] = [{"name": t["name"], "description": t["description"], "input_schema": _json_schema(t)} for t in self.tools]
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("Set ANTHROPIC_API_KEY to use Anthropic models")
        data = _post("https://api.anthropic.com/v1/messages", payload, {"x-api-key": key, "anthropic-version": "2023-06-01"})
        text = "".join(b.get("text", "") for b in data["content"] if b["type"] == "text")
        calls = [ToolCall(b["id"], b["name"], b.get("input", {})) for b in data["content"] if b["type"] == "tool_use"]
        usage = data.get("usage", {})
        return Reply(text, calls, usage.get("input_tokens", 0), usage.get("output_tokens", 0), truncated=data.get("stop_reason") == "max_tokens")


class Scripted(Provider):
    """Replays steps from a JSON file: [{"tool": name, "args": {...}}, ..., {"final": "..."}]."""

    def __init__(self, model, tools, steps: list[dict] | None = None):
        super().__init__(model, tools)
        if steps is None:
            steps = json.loads(open(model.split(":", 1)[1]).read())
        self.steps = list(steps)

    def complete(self, system, messages):
        step = self.steps.pop(0) if self.steps else {"final": "{}"}
        if "final" in step:
            return Reply(text=step["final"] if isinstance(step["final"], str) else json.dumps(step["final"]))
        return Reply(tool_calls=[ToolCall(f"s{len(messages)}", step["tool"], step.get("args", {}))])


def make_provider(model: str, with_tools: bool = True, tools: list[dict] | None = None) -> Provider:
    tools = (tools if tools is not None else TOOL_SPECS) if with_tools else []
    kind = model.split(":", 1)[0]
    if kind == "gemini":
        return Gemini(model, tools)
    if kind == "anthropic":
        return Anthropic(model, tools)
    if kind == "ollama":
        return OpenAICompatible(model, tools, os.environ.get("OLLAMA_URL", OPENAI_COMPATIBLE["ollama"][0]), None)
    if kind in OPENAI_COMPATIBLE:
        base, key_var, _ = OPENAI_COMPATIBLE[kind]
        base = os.environ.get(f"{kind.upper()}_BASE_URL", base)
        return OpenAICompatible(model, tools, base, os.environ.get(key_var, ""), key_var)
    if kind == "scripted":
        return Scripted(model, tools)
    raise ValueError(f"Unknown provider in '{model}'. Use one of: gemini, anthropic, {', '.join(OPENAI_COMPATIBLE)}, scripted")
