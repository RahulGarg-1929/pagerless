// bank: a stand-in for the partner banks behind a UPI-style payment. Each bank
// answers with its own latency. Faults can slow one bank, add errors, or turn
// on the partner's rate limit.
import Fastify from "fastify";
import { backgroundNoise, LiveState, log, meter, sleep } from "./common";

export const BANKS: Record<string, number> = { HDFC: 110, ICICI: 140, SBI: 190, AXIS: 120, KOTAK: 100 };
const state = new LiveState({ maxConcurrent: 60, declineRate: 0.02 });

const requests = meter.createCounter("bank_requests_total", { description: "Charges received by the bank simulator, by bank and response code" });
let inFlight = 0;
let windowStart = Date.now();
let windowCount = 0;
// Admitted charges in the current and previous second, for the congestion model.
let admittedWindowStart = Date.now();
let admittedThisSecond = 0;
let admittedLastSecond = 0;
meter.createObservableGauge("bank_in_flight_requests", { description: "Charges being processed right now" }).addCallback((r) => r.observe(inFlight));

// Log-normal-ish latency around the bank's median.
/**
 * Congestion at a partner with limited capacity. Above capacityRps, a share of
 * charges are rejected (1 - (capacity / rate)^2) and the rest slow down, so useful
 * work drops as load grows (congestion collapse). Clients that retry at once
 * then add more load than the bank can serve, and the overload sustains itself
 * after the trigger is gone. That is what makes a retry storm metastable.
 * Returns the latency multiplier and the probability a charge fails.
 */
export function congestion(ratePerS: number, capacityRps: number): { slowdown: number; failRate: number } {
  if (!capacityRps || ratePerS <= capacityRps) return { slowdown: 1, failRate: 0 };
  const over = ratePerS / capacityRps;
  return { slowdown: Math.min(4, over), failRate: Math.min(0.95, 1 - 1 / (over * over)) };
}

export function latencyFor(medianMs: number) {
  const u = Math.random() + Math.random() + Math.random() - 1.5;
  return Math.max(15, medianMs * Math.exp(u * 0.5));
}

export async function main() {
  state.start();
  const app = Fastify();

  app.post("/charge", async (req, reply) => {
    const { bank } = req.body as { bank: string; amountPaise: number };
    const now = Date.now();
    if (now - windowStart >= 1000) {
      windowStart = now;
      windowCount = 0;
    }
    windowCount++;

    const rateLimit = Number(state.flag("rate_limit_rps", 0));
    if (rateLimit > 0 && windowCount > rateLimit) {
      requests.add(1, { bank, code: "429" });
      if (Math.random() < 0.2) log("warn", "partner rate limit exceeded", { bank, limit_rps: rateLimit });
      return reply.code(429).send({ error: "rate limit exceeded", retryAfterS: 1 });
    }
    if (now - admittedWindowStart >= 1000) {
      admittedLastSecond = now - admittedWindowStart >= 2000 ? 0 : admittedThisSecond;
      admittedWindowStart = now;
      admittedThisSecond = 0;
    }
    admittedThisSecond++;
    // The partner's capacity is its own business: it is not in any deploy or
    // config the payments team can see, only in how the bank behaves.
    const load = congestion(Math.max(admittedLastSecond, admittedThisSecond), Number(state.flag("capacity_rps", 0)));
    if (inFlight >= Number(state.config.maxConcurrent)) {
      requests.add(1, { bank, code: "503" });
      log("warn", "bank overloaded, shedding request", { bank, in_flight: inFlight });
      return reply.code(503).send({ error: "overloaded" });
    }

    if (Math.random() < load.failRate) {
      // A saturated switch rejects quickly, which is what lets immediate retries pile up.
      await sleep(10 + Math.random() * 20);
      requests.add(1, { bank, code: "503" });
      if (Math.random() < 0.05) log("warn", "partner switch saturated, charge rejected", { bank, rps: Math.max(admittedLastSecond, admittedThisSecond) });
      return reply.code(503).send({ error: "switch saturated" });
    }

    inFlight++;
    try {
      let delay = latencyFor(BANKS[bank] ?? 150) * load.slowdown;
      const slow = state.flag("slow_bank", null) as { bank: string; extraMs: number } | null;
      if (slow && slow.bank === bank) delay += slow.extraMs * (0.7 + Math.random() * 0.6);
      await sleep(delay);

      const errorRate = Number(state.flag("error_rate", 0));
      if (Math.random() < errorRate) {
        requests.add(1, { bank, code: "503" });
        return reply.code(503).send({ error: "upstream switch error" });
      }
      if (Math.random() < Number(state.config.declineRate)) {
        requests.add(1, { bank, code: "402" });
        return reply.code(402).send({ error: "insufficient funds" });
      }
      requests.add(1, { bank, code: "200" });
      return { approved: true, bankRef: `${bank}-${Date.now().toString(36)}` };
    } finally {
      inFlight--;
    }
  });

  app.get("/health", async () => ({ ok: true }));

  backgroundNoise([
    ["warn", "certificate for partner endpoint expires in 23 days", { bank: "ICICI" }],
    ["info", "settlement batch uploaded", { bank: "HDFC", records: 1840 }],
  ]);

  await app.listen({ host: "0.0.0.0", port: 8083 });
  log("info", "bank simulator started", { port: 8083, banks: Object.keys(BANKS).join(",") });
}
