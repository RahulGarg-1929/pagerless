// ledger: double-entry bookkeeping. Every captured payment becomes a debit on
// the customer pool and a credit on the merchant, and both balances move in
// the same transaction. A reconciliation job looks for double charges.
import Fastify from "fastify";
import { Pool } from "pg";
import { backgroundNoise, LiveState, log, meter } from "./common";

const state = new LiveState({ reconcileEveryS: 10 });
const pool = new Pool({ connectionString: process.env.DATABASE_URL, max: 20, connectionTimeoutMillis: 3000 });

const entriesTotal = meter.createCounter("ledger_entries_total", { description: "Ledger postings, by result" });
const dedupeCheck = meter.createHistogram("ledger_dedupe_query_seconds", { description: "Time spent checking whether a payment is already posted", unit: "s" });
let lastDuplicates = 0;
meter.createObservableGauge("ledger_reconciliation_duplicates", { description: "Client keys charged more than once in the last 2 minutes" })
  .addCallback((r) => r.observe(lastDuplicates));

export async function main() {
  state.start();
  const app = Fastify();

  app.post("/entries", async (req, reply) => {
    const { paymentId, clientKey, merchantId, amountPaise } = req.body as { paymentId: number; clientKey: string; merchantId: string; amountPaise: number };
    const client = await pool.connect();
    try {
      const t0 = performance.now();
      const seen = await client.query("select 1 from ledger_entries where payment_id = $1 limit 1", [paymentId]);
      dedupeCheck.record((performance.now() - t0) / 1000);
      if (seen.rows[0]) {
        entriesTotal.add(1, { result: "already_posted" });
        return reply.code(201).send({ ok: true, alreadyPosted: true });
      }

      await client.query("begin");
      // Lock both balances in a fixed order so concurrent postings cannot deadlock.
      // The defect switch flips the order for some requests, as a careless refactor would.
      const accounts = state.flag("lock_order_bug", false) && Math.random() < 0.5 ? [merchantId, "customer_pool"] : ["customer_pool", merchantId].sort();
      for (const id of accounts) {
        const delta = id === "customer_pool" ? -amountPaise : amountPaise;
        await client.query("update accounts set balance_paise = balance_paise + $1 where id = $2", [delta, id]);
        if (accounts[0] === id) await client.query("select pg_sleep(0.01)");
      }
      await client.query(
        "insert into ledger_entries (payment_id, client_key, account_id, direction, amount_paise) values ($1, $2, 'customer_pool', 'debit', $3), ($1, $2, $4, 'credit', $3)",
        [paymentId, clientKey, amountPaise, merchantId],
      );
      await client.query("commit");
      entriesTotal.add(1, { result: "posted" });
      return reply.code(201).send({ ok: true });
    } catch (e) {
      await client.query("rollback").catch(() => {});
      const message = (e as Error).message;
      entriesTotal.add(1, { result: message.includes("deadlock") ? "deadlock" : "error" });
      log("error", "ledger posting failed: " + message, { payment_id: paymentId, merchant: merchantId });
      return reply.code(500).send({ error: message });
    } finally {
      client.release();
    }
  });

  app.get("/health", async () => ({ ok: true }));

  // Reconciliation: the same client key credited twice means a customer paid twice.
  setInterval(async () => {
    try {
      const { rows } = await pool.query(
        "select client_key, count(*)::int as n from ledger_entries where created_at > now() - interval '2 minutes' and direction = 'credit' group by client_key having count(*) > 1",
      );
      lastDuplicates = rows.length;
      if (rows.length) {
        log("error", "reconciliation found double charges", { duplicate_keys: rows.length, example_key: rows[0].client_key, example_count: rows[0].n });
      }
    } catch (e) {
      log("warn", "reconciliation query failed", { error: String(e) });
    }
  }, Number(state.config.reconcileEveryS) * 1000).unref();

  backgroundNoise([
    ["info", "vacuum finished on accounts", { pages_removed: 12 }],
    ["warn", "long-running analytics query from read replica user", { seconds: 4 }],
  ]);

  await app.listen({ host: "0.0.0.0", port: 8082 });
  log("info", "ledger started", { port: 8082 });
}
