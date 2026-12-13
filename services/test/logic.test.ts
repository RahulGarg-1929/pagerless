// Unit tests for the services' pure logic. They import the real modules; the
// Redis client connects lazily, so no Redis, Postgres or Kafka is needed.
import { strict as assert } from "node:assert";
import { createHmac } from "node:crypto";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";
import { after, describe, it } from "node:test";

import { congestion, latencyFor } from "../src/bank";
import { callJson, LiveState, redis } from "../src/common";
import { checkToken } from "../src/gateway";
import { parseEvent } from "../src/notifier";
import { classifyBankStatus, idempotencyKeyFor, retryWaitMs } from "../src/payments";

after(() => redis.disconnect());

function token(claims: object, secret = "dev-secret") {
  const payload = Buffer.from(JSON.stringify(claims)).toString("base64url");
  return `Bearer ${payload}.${createHmac("sha256", secret).update(payload).digest("base64url")}`;
}

describe("gateway token check", () => {
  const now = 1_800_000_000_000;
  const s = now / 1000;

  it("accepts a valid token", () => {
    assert.deepEqual(checkToken(token({ sub: "u1", iat: s - 10, exp: s + 300 }), now), { ok: true, sub: "u1" });
  });
  it("rejects a missing or malformed header", () => {
    assert.deepEqual(checkToken(undefined, now), { ok: false, reason: "missing token" });
    assert.deepEqual(checkToken("Basic abc", now), { ok: false, reason: "missing token" });
    assert.deepEqual(checkToken("Bearer nodot", now), { ok: false, reason: "malformed token" });
  });
  it("rejects a token signed with another secret", () => {
    assert.deepEqual(checkToken(token({ sub: "u1", iat: s, exp: s + 300 }, "other"), now), { ok: false, reason: "bad signature" });
  });
  it("rejects expired tokens, which is what a clock running fast looks like", () => {
    assert.deepEqual(checkToken(token({ sub: "u1", iat: s - 600, exp: s - 1 }), now), { ok: false, reason: "token expired" });
  });
  it("rejects tokens from the future beyond 30 s of skew, which is what a slow clock looks like", () => {
    assert.equal(checkToken(token({ sub: "u1", iat: s + 25, exp: s + 300 }), now).ok, true);
    assert.deepEqual(checkToken(token({ sub: "u1", iat: s + 31, exp: s + 300 }), now), { ok: false, reason: "token not yet valid (iat in the future)" });
  });
});

describe("payments", () => {
  it("maps bank responses to outcomes", () => {
    assert.deepEqual([200, 402, 429, 503, 500, 404].map(classifyBankStatus), ["ok", "declined", "rate_limited", "unavailable", "error", "error"]);
  });
  it("backs off exponentially", () => {
    assert.deepEqual([0, 1, 2].map((a) => retryWaitMs(200, a, false)), [200, 400, 800]);
  });
  it("keeps jittered waits between half and one and a half times the base", () => {
    assert.equal(retryWaitMs(200, 1, true, () => 0), 200);
    assert.equal(retryWaitMs(200, 1, true, () => 0.999999), 200 + 0.999999 * 400);
    for (let i = 0; i < 200; i++) {
      const w = retryWaitMs(200, 2, true);
      assert.ok(w >= 400 && w <= 1200, String(w));
    }
  });
  it("uses the client's key unless the defect is on", () => {
    assert.equal(idempotencyKeyFor("k-1", false, 5), "k-1");
    assert.equal(idempotencyKeyFor("k-1", true, 5), "k-1:5");
    assert.notEqual(idempotencyKeyFor("k-1", true, 5), idempotencyKeyFor("k-1", true, 6)); // why retries double charge
  });
});

describe("bank simulator", () => {
  it("keeps latency within the log-normal band around the median and never below 15 ms", () => {
    for (let i = 0; i < 2000; i++) {
      const v = latencyFor(140);
      assert.ok(v >= 15 && v <= 140 * Math.exp(0.75) + 1e-9, String(v));
    }
    for (let i = 0; i < 200; i++) assert.ok(latencyFor(10) >= 15);
  });

  it("congests only above its capacity, and loses useful work as load grows", () => {
    assert.deepEqual(congestion(200, 0), { slowdown: 1, failRate: 0 });
    assert.deepEqual(congestion(40, 45), { slowdown: 1, failRate: 0 });
    const at90 = congestion(90, 45);
    assert.equal(at90.slowdown, 2);
    assert.equal(at90.failRate, 0.75);
    // Charges served: 45 at capacity, fewer once overloaded (congestion collapse).
    assert.ok(90 * (1 - at90.failRate) < 45);
    assert.ok(congestion(10000, 45).failRate <= 0.95 && congestion(10000, 45).slowdown <= 4);
  });
});

describe("notifier", () => {
  it("parses good events and rejects malformed ones", () => {
    assert.deepEqual(parseEvent('{"paymentId": 7, "merchantId": "m_1", "amountPaise": 100, "status": "captured"}').paymentId, 7);
    assert.throws(() => parseEvent('{"paymentId": "7", "status": "captured"}'), /missing paymentId or status/);
    assert.throws(() => parseEvent('{"payment_id": 7, "state": "captured"}'), /missing paymentId or status/);
    assert.throws(() => parseEvent("PAYMENT 7 captured"), SyntaxError); // the variant that stops the Kafka consumer
  });
});

describe("live state", () => {
  it("starts from defaults and applies JSON overrides, flags and versions", () => {
    const st = new LiveState({ bankTimeoutMs: 2000, retries: 2 });
    let changes = 0;
    st.changed(() => changes++);
    assert.equal(st.apply({}, {}, null), false);
    assert.equal(changes, 0);
    assert.equal(st.apply({ bankTimeoutMs: "60" }, { leak_connections: "0.3" }, "v2.8.0"), true);
    assert.deepEqual(st.config, { bankTimeoutMs: 60, retries: 2 });
    assert.equal(st.flag("leak_connections", 0), 0.3);
    assert.equal(st.flag("missing", "fallback"), "fallback");
    assert.equal(st.version, "v2.8.0");
    assert.equal(changes, 1);
    assert.equal(st.apply({ bankTimeoutMs: "60" }, { leak_connections: "0.3" }, "v2.8.0"), false, "same values are not a change");
    assert.equal(st.apply({}, {}, "v2.8.0"), true, "clearing the override restores the default");
    assert.deepEqual(st.config, { bankTimeoutMs: 2000, retries: 2 });
    assert.equal(changes, 2);
  });
});

describe("callJson", () => {
  const server = createServer((req, res) => {
    if (req.url === "/slow") return void setTimeout(() => res.end("{}"), 500);
    if (req.url === "/text") return void res.writeHead(502).end("bad gateway");
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => res.writeHead(201, { "content-type": "application/json" }).end(JSON.stringify({ echo: JSON.parse(body), auth: req.headers.authorization })));
  });
  const base = new Promise<string>((resolve) => server.listen(0, "127.0.0.1", () => resolve(`http://127.0.0.1:${(server.address() as AddressInfo).port}`)));
  after(() => server.close());

  it("posts JSON and parses the reply", async () => {
    const res = await callJson(`${await base}/echo`, { a: 1 }, 1000, { authorization: "Bearer x" });
    assert.equal(res.status, 201);
    assert.deepEqual(res.data, { echo: { a: 1 }, auth: "Bearer x" });
  });
  it("keeps a non-JSON body as text", async () => {
    const res = await callJson(`${await base}/text`, {}, 1000);
    assert.equal(res.status, 502);
    assert.equal(res.data as unknown, "bad gateway");
  });
  it("gives up after the timeout with a TimeoutError", async () => {
    await assert.rejects(callJson(`${await base}/slow`, {}, 100), (e: Error) => e.name === "TimeoutError");
  });
});
