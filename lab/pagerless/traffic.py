"""Steady customer traffic against the gateway, like a small UPI app at lunchtime.

About 5% of requests are retried with the same idempotency key, the way mobile
clients retry after a flaky network. That is what makes an idempotency bug
visible as double charges.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import random
import time
import uuid

import httpx

SECRET = b"pagerless-demo-secret"
BANKS = ["HDFC", "ICICI", "SBI", "AXIS", "KOTAK"]
BANK_WEIGHTS = [30, 25, 25, 10, 10]


def make_token(sub: str, now: float | None = None, ttl_s: int = 300) -> str:
    now = int(now if now is not None else time.time())
    payload = base64.urlsafe_b64encode(json.dumps({"sub": sub, "iat": now, "exp": now + ttl_s}).encode()).rstrip(b"=")
    sig = base64.urlsafe_b64encode(hmac.new(SECRET, payload, hashlib.sha256).digest()).rstrip(b"=")
    return f"{payload.decode()}.{sig.decode()}"


class Traffic:
    def __init__(self, base_url: str = "http://localhost:8080", rps: float = 25.0):
        self.base_url = base_url
        self.rps = rps
        self.stats: dict[str, int] = {}
        self._task: asyncio.Task | None = None
        self._client: httpx.AsyncClient | None = None

    async def _one(self, key: str | None = None, retry: bool = True) -> None:
        assert self._client
        key = key or str(uuid.uuid4())
        body = {
            "merchantId": f"m_{random.randint(1, 50)}",
            "amountPaise": random.randint(100, 500000),
            "bank": random.choices(BANKS, BANK_WEIGHTS)[0],
            "idempotencyKey": key,
        }
        headers = {"authorization": f"Bearer {make_token('app-user-' + str(random.randint(1, 5000)))}"}
        try:
            res = await self._client.post(f"{self.base_url}/pay", json=body, headers=headers, timeout=10)
            code = str(res.status_code)
        except (httpx.HTTPError, RuntimeError):
            code = "client_timeout"
        self.stats[code] = self.stats.get(code, 0) + 1
        if retry and random.random() < 0.05:
            await asyncio.sleep(random.uniform(0.3, 1.5))
            await self._one(key, retry=False)

    async def _run(self) -> None:
        limits = httpx.Limits(max_connections=400, max_keepalive_connections=100)
        async with httpx.AsyncClient(limits=limits) as client:
            self._client = client
            pending: set[asyncio.Task] = set()
            while True:
                t = asyncio.create_task(self._one())
                pending.add(t)
                t.add_done_callback(pending.discard)
                await asyncio.sleep(random.expovariate(self.rps))

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass


async def run_for(seconds: float, rps: float = 25.0) -> dict[str, int]:
    t = Traffic(rps=rps)
    t.start()
    await asyncio.sleep(seconds)
    await t.stop()
    return t.stats


if __name__ == "__main__":
    print(asyncio.run(run_for(20)))
