// payments: owns the payment record. Deduplicates by idempotency key, charges
// the partner bank (with retries), posts to the ledger, then publishes an event
// for the notifier.
import Fastify from "fastify";
import { Kafka, logLevel } from "kafkajs";
import { Pool, PoolClient } from "pg";
import { backgroundNoise, callJson, LiveState, log, meter, sleep } from "./common";

const state = new LiveState({ bankTimeoutMs: 2000, retries: 2, retryBackoffMs: 200, retryJitter: true, ledgerTimeoutMs: 5000 });
const pool = new Pool({ connectionString: process.env.DATABASE_URL, max: 10, connectionTimeoutMillis: 1000 });
const BANK_URL = process.env.BANK_URL ?? "http://localhost:8083";
const LEDGER_URL = process.env.LEDGER_URL ?? "http://localhost:8082";
const kafka = new Kafka({ clientId: "payments", brokers: (process.env.KAFKA_BROKERS ?? "localhost:9092").split(","), logLevel: logLevel.NOTHING });
const producer = kafka.producer();

const paymentsTotal = meter.createCounter("payments_total", { description: "Payments finished, by final status and bank" });
const bankCalls = meter.createCounter("payments_bank_calls_total", { description: "Calls made to the partner bank, by bank and outcome (retries count separately)" });
const leaked: PoolClient[] = [];

meter.createObservableGauge("payments_db_pool_connections", { description: "Postgres pool connections by state (total, idle, waiting requests)" })
  .addCallback((r) => {
    r.observe(pool.totalCount, { state: "total" });
    r.observe(pool.idleCount, { state: "idle" });
    r.observe(pool.waitingCount, { state: "waiting" });
  });

// A defect switch: some error paths forget to release their connection.
function release(client: PoolClient) {
  const leakRate = Number(state.flag("leak_connections", 0));
  if (leakRate > 0 && Math.random() < leakRate) {
    leaked.push(client);
    return;
  }
  client.release();
}

state.changed(() => {
  if (!state.flag("leak_connections", 0) && leaked.length) {
    leaked.splice(0).forEach((c) => c.release());
  }
});

type Outcome = "ok" | "declined" | "timeout" | "rate_limited" | "unavailable" | "error";

/** What a bank HTTP status means for the payment. */
export function classifyBankStatus(status: number): Outcome {
  return status === 200 ? "ok" : status === 402 ? "declined" : status === 429 ? "rate_limited" : status === 503 ? "unavailable" : "error";
}

/** Exponential backoff before retry number attempt+1; with jitter, a random wait between 0.5x and 1.5x. */
export function retryWaitMs(backoffMs: number, attempt: number, jitter: boolean, random: () => number = Math.random): number {
  const base = backoffMs * 2 ** attempt;
  return jitter ? base / 2 + random() * base : base;
}

/** The key payments are deduplicated on. The defect flag appends a timestamp, so client retries stop matching. */
export function idempotencyKeyFor(clientKey: string, includeTimestamp: boolean, nowMs: number = Date.now()): string {
  return includeTimestamp ? `${clientKey}:${nowMs}` : clientKey;
}

async function chargeBank(bank: string, amountPaise: number, paymentId: number): Promise<Outcome> {
  const { bankTimeoutMs, retries, retryBackoffMs, retryJitter } = state.config;
  let outcome: Outcome = "error";
  for (let attempt = 0; attempt <= Number(retries); attempt++) {
    try {
      const res = await callJson(`${BANK_URL}/charge`, { bank, amountPaise, reference: paymentId }, Number(bankTimeoutMs));
      outcome = classifyBankStatus(res.status);
    } catch (e) {
      outcome = (e as Error).name === "TimeoutError" ? "timeout" : "error";
    }
    bankCalls.add(1, { bank, outcome });
    if (outcome === "ok" || outcome === "declined") return outcome;
    if (attempt < Number(retries)) {
      const wait = retryWaitMs(Number(retryBackoffMs), attempt, Boolean(retryJitter));
      log("warn", "bank call failed, retrying", { bank, outcome, attempt: attempt + 1, wait_ms: Math.round(wait), payment_id: paymentId });
      await sleep(wait);
    }
  }
  return outcome;
}

export async function main() {
  state.start();
  for (let i = 0; ; i++) {
    try {
      await producer.connect();
      break;
    } catch (e) {
      if (i > 30) throw e;
      await sleep(2000);
    }
  }
  const app = Fastify();

  app.post("/payments", async (req, reply) => {
    const body = req.body as { merchantId: string; amountPaise: number; bank: string; idempotencyKey: string };
    let client: PoolClient;
    try {
      client = await pool.connect();
    } catch (e) {
      log("error", "could not get a database connection", { error: String((e as Error).message), waiting: pool.waitingCount });
      paymentsTotal.add(1, { status: "db_unavailable", bank: body.bank });
      return reply.code(503).send({ error: "database busy" });
    }

    let paymentId: number;
    try {
      // The idempotency key makes client retries safe: the same key returns the same payment.
      const key = idempotencyKeyFor(body.idempotencyKey, Boolean(state.flag("idempotency_key_includes_timestamp", false)));
      const existing = await client.query("select id, status from payments where idempotency_key = $1", [key]);
      if (existing.rows[0]) {
        release(client);
        return { paymentId: Number(existing.rows[0].id), status: existing.rows[0].status, replayed: true };
      }
      const inserted = await client.query(
        "insert into payments (idempotency_key, merchant_id, amount_paise, bank, status) values ($1, $2, $3, $4, 'pending') on conflict (idempotency_key) do nothing returning id",
        [key, body.merchantId, body.amountPaise, body.bank],
      );
      if (!inserted.rows[0]) {
        release(client);
        return reply.code(409).send({ error: "payment already in progress" });
      }
      paymentId = Number(inserted.rows[0].id);
    } catch (e) {
      client.release();
      log("error", "payment insert failed", { error: String(e) });
      return reply.code(500).send({ error: "internal error" });
    }
    release(client);

    const outcome = await chargeBank(body.bank, body.amountPaise, paymentId);
    let status: string = outcome === "ok" ? "captured" : outcome === "declined" ? "declined" : "failed";
    if (outcome !== "ok" && outcome !== "declined") {
      log("error", "payment failed at bank", { bank: body.bank, outcome, payment_id: paymentId });
    }

    if (status === "captured") {
      try {
        const res = await callJson(`${LEDGER_URL}/entries`, { paymentId, clientKey: body.idempotencyKey, merchantId: body.merchantId, amountPaise: body.amountPaise }, Number(state.config.ledgerTimeoutMs));
        if (res.status !== 201) {
          status = "ledger_failed";
          log("error", "ledger rejected entry", { status: res.status, error: String(res.data?.error ?? ""), payment_id: paymentId });
        }
      } catch (e) {
        status = "ledger_failed";
        log("error", "ledger call failed", { error: String(e), payment_id: paymentId });
      }
    }

    pool.query("update payments set status = $1 where id = $2", [status, paymentId]).catch((e) => log("error", "status update failed", { error: String(e) }));
    producer
      .send({ topic: "payment-events", messages: [{ key: String(paymentId), value: JSON.stringify({ paymentId, merchantId: body.merchantId, amountPaise: body.amountPaise, status }) }] })
      .catch((e) => log("error", "could not publish payment event", { error: String(e) }));
    paymentsTotal.add(1, { status, bank: body.bank });
    const code = status === "captured" ? 201 : status === "declined" ? 402 : 502;
    return reply.code(code).send({ paymentId, status });
  });

  app.get("/health", async () => ({ ok: true }));

  backgroundNoise([
    ["info", "fx rates refreshed", { source: "rbi-ref", pairs: 12 }],
    ["warn", "merchant webhook url returned 410, will retry later", { merchant: "m_17" }],
    ["warn", "settlement file arrived late", { bank: "SBI", minutes_late: 4 }],
  ]);

  await app.listen({ host: "0.0.0.0", port: 8081 });
  log("info", "payments started", { port: 8081 });
}
