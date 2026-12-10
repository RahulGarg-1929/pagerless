// gateway: the public entry point. Checks the caller's token, rate-limits per
// merchant, looks the merchant up (Redis cache in front of Postgres) and
// forwards the payment to the payments service.
import { createHmac, timingSafeEqual } from "node:crypto";
import Fastify from "fastify";
import { Pool } from "pg";
import { backgroundNoise, callJson, LiveState, log, meter, redis } from "./common";

const state = new LiveState({ merchantCacheTtlS: 60, paymentsTimeoutMs: 8000, rateLimitPerMerchantPerS: 20 });
const db = new Pool({ connectionString: process.env.DATABASE_URL, max: 10, connectionTimeoutMillis: 2000 });
const PAYMENTS_URL = process.env.PAYMENTS_URL ?? "http://localhost:8081";
const SECRET = process.env.TOKEN_SECRET ?? "dev-secret";

const cacheLookups = meter.createCounter("gateway_merchant_cache_total", { description: "Merchant lookups by cache result (hit or miss)" });
const authFailures = meter.createCounter("gateway_auth_failures_total", { description: "Requests rejected at token check, by reason" });

// Tokens are base64url(JSON {sub, iat, exp}) + "." + HMAC-SHA256 signature.
export function checkToken(header: string | undefined, nowMs: number): { ok: true; sub: string } | { ok: false; reason: string } {
  if (!header?.startsWith("Bearer ")) return { ok: false, reason: "missing token" };
  const [payload, sig] = header.slice(7).split(".");
  if (!payload || !sig) return { ok: false, reason: "malformed token" };
  const expected = createHmac("sha256", SECRET).update(payload).digest("base64url");
  if (expected.length !== sig.length || !timingSafeEqual(Buffer.from(expected), Buffer.from(sig))) return { ok: false, reason: "bad signature" };
  const claims = JSON.parse(Buffer.from(payload, "base64url").toString()) as { sub: string; iat: number; exp: number };
  const now = Math.floor(nowMs / 1000);
  if (claims.iat > now + 30) return { ok: false, reason: "token not yet valid (iat in the future)" };
  if (claims.exp < now) return { ok: false, reason: "token expired" };
  return { ok: true, sub: claims.sub };
}

async function merchant(id: string) {
  const key = `merchant:${id}`;
  const cached = await redis.get(key);
  if (cached) {
    cacheLookups.add(1, { result: "hit" });
    return JSON.parse(cached) as { id: string; name: string };
  }
  cacheLookups.add(1, { result: "miss" });
  // Deliberately "heavier" lookup: real gateways join risk and settings tables here.
  const { rows } = await db.query("select id, name, pg_sleep(0.08) from merchants where id = $1", [id]);
  if (!rows[0]) return null;
  const value = { id: rows[0].id, name: rows[0].name };
  const ttl = Number(state.config.merchantCacheTtlS);
  await redis.set(key, JSON.stringify(value), "EX", Math.max(1, ttl));
  return value;
}

export async function main() {
  state.start();
  const app = Fastify();

  // Anything that escapes a handler is logged before Fastify turns it into a 500.
  app.setErrorHandler((err, _req, reply) => {
    log("error", "request failed: " + (err as Error).message, { route: "/pay" });
    reply.code(500).send({ error: "internal error" });
  });

  app.post("/pay", async (req, reply) => {
    const clockOffset = Number(state.flag("clock_offset_ms", 0));
    const auth = checkToken(req.headers.authorization, Date.now() + clockOffset);
    if (!auth.ok) {
      authFailures.add(1, { reason: auth.reason });
      log("warn", "rejected request: " + auth.reason, { route: "/pay", server_time: new Date(Date.now() + clockOffset).toISOString() });
      return reply.code(401).send({ error: auth.reason });
    }
    const body = req.body as { merchantId: string; amountPaise: number; bank: string; idempotencyKey: string };

    const windowKey = `rl:${body.merchantId}:${Math.floor(Date.now() / 1000)}`;
    const count = await redis.incr(windowKey);
    if (count === 1) await redis.expire(windowKey, 2);
    if (count > Number(state.config.rateLimitPerMerchantPerS)) return reply.code(429).send({ error: "merchant rate limit" });

    const m = await merchant(body.merchantId);
    if (!m) return reply.code(404).send({ error: "unknown merchant" });

    try {
      const res = await callJson(`${PAYMENTS_URL}/payments`, body, Number(state.config.paymentsTimeoutMs));
      if (res.status >= 500) log("error", "payments service failed", { status: res.status, error: String(res.data?.error ?? "") });
      return reply.code(res.status).send(res.data);
    } catch (e) {
      log("error", "payments service unreachable or timed out", { error: String(e) });
      return reply.code(504).send({ error: "payments timeout" });
    }
  });

  app.get("/health", async () => ({ ok: true }));

  backgroundNoise([
    ["warn", "slow client upload", { route: "/pay", bytes_per_s: 1200 }],
    ["info", "tls session resumed", { cipher: "TLS_AES_128_GCM_SHA256" }],
    ["warn", "deprecated header x-client-version used", { client: "android-5.2" }],
  ]);

  await app.listen({ host: "0.0.0.0", port: 8080 });
  log("info", "gateway started", { port: 8080 });
}
