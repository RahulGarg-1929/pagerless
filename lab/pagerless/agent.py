"""The investigation agent: a plain tool-use loop, no framework.

It gets the alert, calls read-only MCP tools within a budget, and must end
with a JSON answer that names the root cause and cites tool results as
evidence. It can propose a fix but has no way to run one.
"""

from __future__ import annotations

import asyncio
from typing import Callable
import json
import re
import time
from dataclasses import asdict, dataclass, field

from mcp.client.client import Client

from . import llm, residual
from .faults import CATEGORIES, COMPONENTS
from .mcp_server import build_server
from .tools import Investigation

SYSTEM = f"""You are an on-call engineer investigating a production incident in a payments system.

You can only look, never change anything: every tool is read-only. Investigate with the tools, then answer.

How to work:
- Start from the alert. Form a hypothesis, then look for evidence that confirms or rules it out.
- Symptoms often show up far from the cause. Follow the dependency chain from the alerting service to the component that started misbehaving first.
- Changes near the start of the incident are suspects, not proof. Some changes are harmless.
- You have at most {{budget}} tool calls. Stop early once the evidence is clear.

Components: {", ".join(COMPONENTS)}
Root-cause categories:
{chr(10).join(f"- {k}: {v}" for k, v in CATEGORIES.items())}

When you are done, reply with only a JSON object in a ```json block:
{{{{
  "summary": "one or two sentences a teammate can read in the incident channel",
  "root_causes": [{{{{"component": "<component>", "category": "<category>", "explanation": "what happened and why it caused the alert"}}}}],
  "evidence": [{{{{"result": "r3", "quote": "exact text copied from that tool result"}}}}],
  "confidence": 0.0,
  "suggested_fix": {{{{"action": "rollback | revert_config | restart | scale | add_index | fix_code | contact_partner | other", "target": "<component>", "description": "what a human should do"}}}}
}}}}
Rules for the answer:
- Usually there is one root cause; list two only if two independent things broke.
- Every evidence quote must be copied exactly from the tool result it cites (each result starts with its id, like [r3]). Quote the specific line or number, 5 to 30 words.
- Give 2 to 5 evidence items that together show the cause, not just the symptom.
"""


# Version 2 of the prompt (agent-v2) describes each category by the mechanism
# and the evidence that tells it apart from its look-alikes. Written after
# reading where version 1 went wrong: right service, wrong category in 11 of 19
# misses. The 30 incidents recorded on 13 Dec were never looked at while
# writing it, so they are the fair test of it.
CATEGORY_GUIDE = {
    "missing_index": "A query lost its index and scans the whole table: one database query got much slower, often right after a migration. A migration is a schema change, not a code_defect.",
    "connection_leak": "Code takes database connections and never returns them: 'timeout acquiring connection' or pool waits grow after a release.",
    "dependency_latency": "A downstream dependency became slow by itself (for example one partner bank). Callers' timeouts and retries are symptoms.",
    "bad_config": "A config change set a wrong value (for example a timeout far too low). The diff shows the bad value.",
    "retry_storm": "Our own retry settings (many retries, no backoff) multiply load on a dependency after a blip: outbound call rate jumps far above the request rate. Look for a retry config change.",
    "poison_message": "One malformed queue message blocks a consumer: lag climbs and the same message fails again and again.",
    "memory_leak": "Memory climbs until the process is OOM-killed and restarts. Errors and slowness around the restarts are symptoms of the leak.",
    "cache_eviction": "The cache ran out of memory: hit rate drops, writes are rejected (OOM command not allowed).",
    "code_defect": "A code change makes the service do the wrong thing (for example charging twice). Not slowness, not a schema change.",
    "rate_limited": "A third party answers 429 because we exceed its rate limit. Our retries of those 429s are a symptom.",
    "network_latency": "The network between two services became slow: one hop is slow while both ends are healthy.",
    "deadlock": "Transactions lock rows in conflicting orders: 'deadlock detected' errors.",
    "cpu_throttling": "A container is starved of CPU: every route of that service is slower and its event-loop delay is high, with no code or config change behind it.",
    "clock_skew": "A server clock is wrong: tokens look expired or not yet valid.",
}


def system_prompt(version: int = 1) -> str:
    # Version 3 (agent-v3) keeps version 2's prompt word for word; what it
    # adds is the residual check in investigate(), so any change in the
    # results comes from the check alone.
    if version == 1:
        return SYSTEM
    cats = "\n".join(f"- {k}: {v}" for k, v in CATEGORY_GUIDE.items())
    head, _, tail = SYSTEM.partition("Root-cause categories:\n")
    tail = tail.split("\n\nWhen you are done", 1)[1]
    return (head + "Root-cause categories (pick by the mechanism, not by the service that alerted):\n" + cats
            + "\n\nWhen you are done" + tail)


def unverified_quotes(answer: dict, results: dict[str, str]) -> list[dict]:
    """Evidence items whose quote is not in the result they cite, checked the way the grader does."""
    def norm(x: str) -> str:
        return re.sub(r"\s+", " ", x.replace('\\"', '"')).strip().lower().strip('"')
    bad = []
    for e in answer.get("evidence") or []:
        q = norm(str(e.get("quote", "")))
        if len(q) < 6 or q not in norm(results.get(str(e.get("result", "")), "")):
            bad.append(e)
    return bad


@dataclass
class Step:
    kind: str  # "tool" | "thought" | "final" | "error"
    name: str = ""
    args: dict = field(default_factory=dict)
    result_id: str = ""
    text: str = ""
    at_s: float = 0.0


@dataclass
class Run:
    answer: dict | None
    steps: list[Step]
    tool_calls: int
    input_tokens: int
    output_tokens: int
    cost_inr: float
    seconds: float
    error: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        return d


def extract_json(text: str) -> dict | None:
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates = [m.group(1)] if m else []
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for c in candidates:
        try:
            v = json.loads(c)
            if isinstance(v, dict):
                return v
        except json.JSONDecodeError:
            continue
    return None


def validate(answer: dict) -> list[str]:
    problems = []
    causes = answer.get("root_causes")
    if not isinstance(causes, list) or not causes:
        problems.append("root_causes must be a non-empty list")
    else:
        for c in causes:
            if c.get("component") not in COMPONENTS:
                problems.append(f"unknown component {c.get('component')!r}; use one of {COMPONENTS}")
            if c.get("category") not in CATEGORIES:
                problems.append(f"unknown category {c.get('category')!r}; use one of {list(CATEGORIES)}")
    if not isinstance(answer.get("evidence"), list) or not answer["evidence"]:
        problems.append("evidence must be a non-empty list of {result, quote}")
    return problems


# The residual check (agent-v3): extra tool calls the agent gets to chase
# symptoms its answer doesn't explain, and how many symptoms it is shown.
RESIDUAL_EXTRA_CALLS = 5
RESIDUAL_SHOWN = 6


def residual_prompt(causes: list[dict], left: list[residual.Symptom], extra: int) -> str:
    named = ", ".join(f"{c.get('category')} in {c.get('component')}" for c in causes)
    lines = "\n".join(f"- in {s.where}: {s.text} (shown by {s.tool})" for s in left[:RESIDUAL_SHOWN])
    return ("Before you finish, check your answer against everything that went wrong. A root cause explains symptoms in its own "
            "component and in the services that call it, but these symptoms are elsewhere, so your answer does not explain them:\n"
            + lines + "\n\nYou named: " + named + f". You have {extra} more tool calls. Look at these symptoms with the tools. "
            "If they come from a second, independent fault, add it to root_causes with its own evidence and keep the first. "
            "If they are only a side effect of what you found, or harmless noise, keep your answer and say why in the explanation. "
            "Evidence must still quote tool results, not this message. Then reply with only the final JSON.")


# When the provider stays unavailable through all of llm._post's retries, the
# investigation pauses and asks again instead of throwing away the steps so far.
TURN_RETRY_WAITS = (60.0, 180.0)


async def _ask(provider: llm.Provider, system: str, messages: list[dict], remaining: Callable[[], float]) -> llm.Reply:
    for wait in (*TURN_RETRY_WAITS, None):
        try:
            return await asyncio.to_thread(llm.complete_whole, provider, system, messages)
        except llm.ProviderUnavailable as e:
            if wait is None or wait > remaining():
                raise
            llm._note(f"model still unavailable ({str(e)[:80]}); keeping this investigation's progress and asking again in {wait:.0f}s")
            await asyncio.sleep(wait)
    raise AssertionError("unreachable")


def _clean_schema(schema: dict) -> dict:
    """Keeps the part of JSON Schema every provider accepts."""
    props = {k: {"type": v.get("type", "string")} for k, v in schema.get("properties", {}).items()}
    return {"type": "object", "properties": props, "required": schema.get("required", [])}


async def investigate(snapshot: dict, model: str, budget: int = 12, use_service_map: bool = True,
                      on_step: Callable[[Step], None] | None = None, deadline_s: float = 900, version: int = 1) -> tuple[Run, Investigation]:
    """on_step is called for every step as it happens (progress output).
    deadline_s bounds the investigation's own time: waits for the rate caps and
    retry backoff are left out (see llm.track_waits), so a slow free key can't
    turn into a "wrong" answer.
    version 2 uses the sharper category guide and checks its own quotes
    before answering (one chance to fix any that aren't in the cited result).
    version 3 is version 2 plus the residual check: when the answer leaves
    symptoms unexplained (see residual.py), the agent is shown them once and
    gets RESIDUAL_EXTRA_CALLS more tool calls to look before it answers."""
    inv = Investigation(snapshot, use_service_map=use_service_map)
    steps: list[Step] = []
    t0 = time.time()
    tin = tout = 0
    answer = None
    error = ""
    failure: BaseException | None = None
    waited = llm.track_waits()

    def remaining() -> float:
        return deadline_s - (time.time() - t0 - waited[0])
    async with Client(build_server(inv)) as client:
        # An exception raised inside this block reaches the caller wrapped twice
        # in ExceptionGroups by the MCP client's task groups, which hid the real
        # error ("unhandled errors in a TaskGroup") and kept the eval from
        # noticing a used-up quota. Provider errors are caught here and raised
        # again once the session is closed.
        try:
            listed = await client.list_tools()
            tools = [{"name": t.name, "description": t.description or "", "schema": _clean_schema(t.input_schema)} for t in listed.tools]
            provider = llm.make_provider(model, tools=tools)
            system = system_prompt(version).format(budget=budget)
            alert = inv.tool_get_alert()
            messages: list[dict] = [{"role": "user", "content": f"{alert}\n\nInvestigate this incident and find the root cause."}]
            calls = 0
            repairs = 0
            self_checked = version < 2
            residual_done = version < 3
            turns = budget + 4
            def emit(step: Step) -> None:
                steps.append(step)
                if on_step:
                    on_step(step)

            turn = 0
            while turn < turns:
                turn += 1
                if remaining() < 0:
                    error = f"gave up after {deadline_s:.0f}s"
                    break
                reply = await _ask(provider, system, messages, remaining)
                tin += reply.input_tokens
                tout += reply.output_tokens
                if reply.text and reply.tool_calls:
                    emit(Step("thought", text=reply.text.strip(), at_s=round(time.time() - t0, 2)))
                if reply.tool_calls:
                    messages.append({"role": "assistant", "content": reply.text, "tool_calls": reply.tool_calls, "raw": reply.raw})
                    for call in reply.tool_calls:
                        calls += 1
                        if calls > budget:
                            text = "Tool budget used up. Give your final JSON answer now."
                            rid = ""
                        else:
                            before = len(inv.results)
                            res = await client.call_tool(call.name, call.args)
                            text = "".join(getattr(c, "text", "") for c in res.content)
                            # A call that failed (unknown tool, bad arguments) adds no result, so it has no id to cite.
                            rid = inv.results[-1].id if len(inv.results) > before else ""
                        emit(Step("tool", call.name, call.args, rid, text, round(time.time() - t0, 2)))
                        messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name, "content": text})
                    if calls >= budget:
                        messages.append({"role": "user", "content": "You have used your whole tool budget. Reply now with only the final JSON answer."})
                    continue
                parsed = extract_json(reply.text)
                problems = validate(parsed) if parsed else ["no JSON object found"]
                if not problems and not self_checked:
                    self_checked = True
                    bad = unverified_quotes(parsed, {r.id: r.text for r in inv.results})
                    if bad:
                        emit(Step("thought", text=f"Self-check: {len(bad)} quote(s) not found in the cited results; asking for exact quotes.", at_s=round(time.time() - t0, 2)))
                        messages.append({"role": "assistant", "content": reply.text})
                        listing = "; ".join(f"{e.get('result')}: {str(e.get('quote'))[:120]!r}" for e in bad)
                        messages.append({"role": "user", "content": "Before you finish: these evidence quotes are not in the results they cite: " + listing
                                         + ". Copy each quote exactly from the cited result (same words, numbers and punctuation), cite the right result, or drop it. Reply with only the corrected JSON."})
                        continue
                if not problems and not residual_done:
                    residual_done = True
                    left = residual.unexplained(inv, parsed["root_causes"])
                    if left:
                        emit(Step("thought", text=f"Residual check: {len(left)} symptom(s) the answer does not explain, in "
                                  + ", ".join(dict.fromkeys(s.where for s in left)) + "; looking again.", at_s=round(time.time() - t0, 2)))
                        budget += RESIDUAL_EXTRA_CALLS
                        turns += RESIDUAL_EXTRA_CALLS + 2
                        self_checked = False  # check the quotes of the new answer too
                        messages.append({"role": "assistant", "content": reply.text})
                        messages.append({"role": "user", "content": residual_prompt(parsed["root_causes"], left, RESIDUAL_EXTRA_CALLS)})
                        continue
                if not problems:
                    answer = parsed
                    emit(Step("final", text=reply.text.strip(), at_s=round(time.time() - t0, 2)))
                    break
                repairs += 1
                if repairs > 2:
                    error = "invalid final answer: " + "; ".join(problems)
                    emit(Step("error", text=reply.text.strip()[:2000], at_s=round(time.time() - t0, 2)))
                    break
                messages.append({"role": "assistant", "content": reply.text})
                messages.append({"role": "user", "content": "Your answer could not be used: " + "; ".join(problems) + ". Reply with only the corrected JSON."})
            if answer is None and not error:
                error = "ran out of turns without an answer"
        except Exception as e:
            failure = e
    if failure is not None:
        raise failure
    run = Run(answer, steps, min(calls, budget), tin, tout, round(llm.cost_inr(model, tin, tout), 4), round(time.time() - t0, 2), error)
    return run, inv


SINGLE_PROMPT = """You are an on-call engineer. Below is the alert and a fixed digest of the incident:
recent logs, a summary of warnings and errors, the slowest operations, and recent changes.
You cannot ask for anything else. Find the root cause. Reply with only the JSON answer
described in your instructions, citing evidence by the result ids below.

{alert}

{digest}"""


def single_prompt_digest(snapshot: dict) -> tuple[Investigation, list]:
    """The fixed digest the single-prompt baseline gets: recent logs, then three tools."""
    from .tools import ToolResult
    inv = Investigation(snapshot)
    logs = snapshot["logs"][-150:]
    text = "\n".join(f"{inv.rel(l['ts'])} [{l['service']}] {l['level'].upper()} {l['message']} " + " ".join(f"{k}={v}" for k, v in l["attrs"].items()) for l in logs)
    inv.results.append(ToolResult("r1", "recent_logs", {}, text))
    return inv, [inv.results[0]] + [inv.call(t) for t in ("error_summary", "slow_operations", "list_deploys")]


async def single_prompt(snapshot: dict, model: str) -> tuple[Run, Investigation]:
    """Baseline: one model call, no tools, a fixed digest of the incident."""
    t0 = time.time()
    inv, parts = single_prompt_digest(snapshot)
    digest = "\n\n".join(f"[{r.id}] ({r.tool})\n{r.text}" for r in parts)
    provider = llm.make_provider(model, with_tools=False)
    system = SYSTEM.format(budget=0)
    messages = [{"role": "user", "content": SINGLE_PROMPT.format(alert=inv.tool_get_alert(), digest=digest)}]
    waited = llm.track_waits()
    reply = await _ask(provider, system, messages, lambda: 900 - (time.time() - t0 - waited[0]))
    parsed = extract_json(reply.text)
    problems = validate(parsed) if parsed else ["no JSON object found"]
    # The whole text, as the model saw it: the grader and regrade check quotes against it.
    steps = [Step("tool", r.tool, {}, r.id, f"[{r.id}] {r.text}", 0.0) for r in parts]
    steps.append(Step("final", text=reply.text.strip(), at_s=round(time.time() - t0, 2)))
    run = Run(parsed if not problems else None, steps, 0, reply.input_tokens, reply.output_tokens, round(llm.cost_inr(model, reply.input_tokens, reply.output_tokens), 4), round(time.time() - t0, 2), "" if not problems else "; ".join(problems))
    return run, inv
