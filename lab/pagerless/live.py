"""Live mode: break the running lab, watch the agent investigate, approve its fix.

    make up && make live          # then open the console's Live page

The console talks to this small server on localhost. One run at a time:

  1. POST /api/live/start    streams: healthy traffic, a fault is injected
     (the console is not told which), the alert fires, a snapshot is taken,
     then every step of the investigation as it happens, and the answer graded
     against what was really broken.
  2. POST /api/live/approve  applies the proposed fix (allow-listed actions
     only, see remediate.py) and streams whether the alerts clear, and how long
     recovery took. Then the lab is put back to normal either way.
     POST /api/live/cancel   skips the fix and puts the lab back to normal.

Responses are server-sent events (`data: {json}` lines), read with fetch.
The server listens on 127.0.0.1 only and accepts requests only from pages
served on localhost, because it can change the lab.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
from contextlib import asynccontextmanager
from dataclasses import asdict

from . import faults, lab, remediate, telemetry
from .agent import investigate
from .evals import grade
from .traffic import Traffic
from .triage import run_triage

HEALTHY_S = 40
AFTER_ALERT_S = 30
RECOVERY_TIMEOUT_S = 240
# Indirection so tests can run the waits on a virtual clock.
_now = time.time
_sleep = asyncio.sleep


class LiveRun:
    """The one run in progress, shared by the endpoints."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.faults: list[str] = []
        self.answer: dict | None = None
        self.waiting_for_approval = False

    async def clear(self) -> None:
        for fid in self.faults:
            try:
                await asyncio.to_thread(faults.FAULTS[fid].clear)
            except Exception:
                pass
        self.faults, self.answer, self.waiting_for_approval = [], None, False


def event(kind: str, **data) -> str:
    return "data: " + json.dumps({"type": kind, "at": _now(), **data}) + "\n\n"


async def start_run(state: LiveRun, fault: str, agent: str, model: str, rng: random.Random):
    if state.waiting_for_approval:
        await state.clear()
    fault_ids = [rng.choice(list(faults.FAULTS))] if fault in ("", "random") else fault.split("+")
    for f in fault_ids:
        if f not in faults.FAULTS:
            yield event("error", text=f"Unknown fault {f!r}")
            return

    yield event("phase", text="Resetting the lab to a healthy state")
    await asyncio.to_thread(lab.reset)
    await asyncio.to_thread(faults.background_history, rng)
    yield event("phase", text=f"{HEALTHY_S} s of healthy traffic, then something breaks. You are not told what.")
    await _sleep(HEALTHY_S)
    already = {a["name"] for a in await asyncio.to_thread(telemetry.firing_alerts)}
    window_start = _now() - 60
    injected_at = _now()
    state.faults = fault_ids
    for f in fault_ids:
        await asyncio.to_thread(faults.FAULTS[f].inject, rng)
    yield event("phase", text="A fault is in. Waiting for an alert")

    alert = None
    wait_s = max(faults.FAULTS[f].alert_wait_s for f in fault_ids)
    while _now() - injected_at < wait_s:
        await _sleep(5)
        alert = await asyncio.to_thread(telemetry.check_alerts, already)
        if alert:
            break
    if not alert:
        yield event("phase", text=f"No alert fired within {wait_s} s. Putting the lab back.")
        await state.clear()
        yield event("done", recovered=None)
        return
    yield event("alert", alert=alert, after_s=round(alert["fired_at"] - injected_at, 1))
    yield event("phase", text=f"Paged. Recording {AFTER_ALERT_S} s more telemetry for the investigation")
    await _sleep(AFTER_ALERT_S + 8)
    snapshot = await asyncio.to_thread(telemetry.capture_snapshot, f"live-{int(injected_at)}", alert, window_start, _now() - 8, injected_at)
    yield event("phase", text=f"Snapshot: {len(snapshot['logs'])} log lines, {len(snapshot['traces'])} spans, {len(snapshot['deploys'])} changes. Investigating with {agent if agent == 'triage' else model}")

    steps: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def on_step(step) -> None:
        loop.call_soon_threadsafe(steps.put_nowait, asdict(step))

    if agent == "triage":
        task = asyncio.create_task(asyncio.to_thread(run_triage, snapshot))
    else:
        task = asyncio.create_task(investigate(snapshot, model, use_service_map=agent != "agent-no-map", on_step=on_step,
                                               version=2 if agent == "agent-v2" else 1))
    while not task.done() or not steps.empty():
        try:
            yield event("step", step=await asyncio.wait_for(steps.get(), 1.0))
        except asyncio.TimeoutError:
            pass
    try:
        run, inv = task.result()
    except Exception as e:
        while isinstance(e, BaseExceptionGroup) and len(e.exceptions) == 1:
            e = e.exceptions[0]
        yield event("error", text=f"The investigation failed: {type(e).__name__}: {e}"[:400])
        await state.clear()
        yield event("done", recovered=None)
        return
    if agent == "triage":
        for s in run.steps:
            yield event("step", step=asdict(s))

    truth = {"faults": [{"fault": f, "category": faults.FAULTS[f].category, "culprit": faults.FAULTS[f].culprit,
                         "accepted_components": faults.FAULTS[f].accepted, "title": faults.FAULTS[f].title} for f in fault_ids]}
    g = grade(run.answer, truth, {r.id: r.text for r in inv.results})
    state.answer = run.answer
    fix = (run.answer or {}).get("suggested_fix")
    problem = remediate.check(fix)
    state.waiting_for_approval = True
    yield event("answer", answer=run.answer, error=run.error, grade=g, truth=truth["faults"],
                stats={"tool_calls": run.tool_calls, "input_tokens": run.input_tokens, "output_tokens": run.output_tokens, "seconds": run.seconds},
                fix=fix, can_apply=not problem, why_not=problem)


async def approve_run(state: LiveRun, apply_fix: bool):
    if not state.waiting_for_approval:
        yield event("error", text="Nothing is waiting for approval.")
        return
    state.waiting_for_approval = False
    fix = (state.answer or {}).get("suggested_fix")
    recovered = None
    if apply_fix:
        outcome = await asyncio.to_thread(remediate.apply, fix)
        yield event("phase", text=outcome.text)
        if outcome.ran:
            t0 = _now()
            yield event("phase", text="Watching the alerts (they use 1-minute windows, so allow a minute or two)")
            first_clear = None
            while _now() - t0 < RECOVERY_TIMEOUT_S:
                await _sleep(10)
                firing = await asyncio.to_thread(telemetry.firing_alerts)
                yield event("watch", firing=[a["name"] for a in firing], elapsed_s=round(_now() - t0))
                if firing:
                    first_clear = None
                elif first_clear is None:
                    first_clear = _now()
                else:  # clear on two checks in a row: recovered since the first
                    recovered = round(first_clear - t0)
                    break
            recovered = recovered if recovered is not None else False
    yield event("phase", text="Putting the lab back to normal")
    await state.clear()
    yield event("done", recovered=recovered)


def build_app(model: str, seed: int | None = None):
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.cors import CORSMiddleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse, StreamingResponse
    from starlette.routing import Route

    state = LiveRun()
    rng = random.Random(seed)
    traffic = Traffic(rps=25)

    async def status(_: Request):
        try:
            ok = await asyncio.to_thread(lab.healthy, 5)
        except Exception:
            ok = False
        return JSONResponse({"lab": ok, "model": model, "model_key": bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")) if model.startswith("gemini:") else True,
                             "faults": [{"id": f.id, "title": f.title} for f in faults.FAULTS.values()],
                             "busy": state.lock.locked(), "waiting_for_approval": state.waiting_for_approval})

    def stream(gen):
        async def guarded():
            if state.lock.locked():
                yield event("error", text="A live run is already in progress.")
                return
            async with state.lock:
                async for chunk in gen:
                    yield chunk
        return StreamingResponse(guarded(), media_type="text/event-stream", headers={"cache-control": "no-cache"})

    async def start(request: Request):
        body = await request.json()
        return stream(start_run(state, str(body.get("fault", "random")), str(body.get("agent", "agent-v2")), str(body.get("model") or model), rng))

    async def approve(_: Request):
        return stream(approve_run(state, True))

    async def cancel(_: Request):
        return stream(approve_run(state, False))

    @asynccontextmanager
    async def lifespan(_app):
        traffic.start()
        try:
            yield
        finally:
            await traffic.stop()
            await state.clear()

    middleware = [Middleware(CORSMiddleware, allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?", allow_methods=["GET", "POST"], allow_headers=["content-type"])]
    routes = [Route("/api/live/status", status), Route("/api/live/start", start, methods=["POST"]),
              Route("/api/live/approve", approve, methods=["POST"]), Route("/api/live/cancel", cancel, methods=["POST"])]
    return Starlette(routes=routes, middleware=middleware, lifespan=lifespan)


def serve(model: str, port: int = 8787) -> None:
    import uvicorn
    print(f"Pagerless live mode on http://127.0.0.1:{port} (model {model}). Open the console's Live page.", flush=True)
    uvicorn.run(build_app(model), host="127.0.0.1", port=port, log_level="warning")
