// notifier: reads payment events from the queue and sends receipts.
// Bad messages normally go to a dead-letter topic; a defect switch turns that
// off, so one bad message blocks its partition.
import Fastify from "fastify";
import { Kafka, logLevel } from "kafkajs";
import { backgroundNoise, LiveState, log, meter, sleep } from "./common";

const state = new LiveState({ receiptTemplate: "v3" });
const kafka = new Kafka({ clientId: "notifier", brokers: (process.env.KAFKA_BROKERS ?? "localhost:9092").split(","), logLevel: logLevel.NOTHING });
const consumer = kafka.consumer({ groupId: "notifier", retry: { retries: 1000, initialRetryTime: 500, maxRetryTime: 2000 } });
const producer = kafka.producer();
const admin = kafka.admin();

const receipts = meter.createCounter("notifier_receipts_sent_total", { description: "Receipts sent" });
const failures = meter.createCounter("notifier_message_failures_total", { description: "Messages that failed processing, by reason" });
let lag = 0;
meter.createObservableGauge("notifier_consumer_lag_messages", { description: "Messages waiting in the queue for the notifier" }).addCallback((r) => r.observe(lag));

const retained: Buffer[] = [];

export type PaymentEvent = { paymentId: number; merchantId: string; amountPaise: number; status: string };

export function parseEvent(raw: string): PaymentEvent {
  const e = JSON.parse(raw);
  if (typeof e.paymentId !== "number" || typeof e.status !== "string") throw new Error("event is missing paymentId or status");
  return e as PaymentEvent;
}

async function updateLag() {
  try {
    const [high, committed] = await Promise.all([
      admin.fetchTopicOffsets("payment-events"),
      admin.fetchOffsets({ groupId: "notifier", topics: ["payment-events"] }),
    ]);
    const done = new Map(committed[0].partitions.map((p) => [p.partition, Number(p.offset)]));
    lag = high.reduce((sum, p) => sum + Math.max(0, Number(p.high) - Math.max(0, done.get(p.partition) ?? 0)), 0);
  } catch {
    /* broker briefly unavailable */
  }
}

export async function main() {
  state.start();
  log("info", "notifier starting", { pid: process.pid });
  for (let i = 0; ; i++) {
    try {
      await Promise.all([consumer.connect(), producer.connect(), admin.connect()]);
      break;
    } catch (e) {
      if (i > 30) throw e;
      await sleep(2000);
    }
  }
  await consumer.subscribe({ topic: "payment-events", fromBeginning: false });
  setInterval(updateLag, 3000).unref();

  await consumer.run({
    eachMessage: async ({ partition, message }) => {
      const raw = message.value?.toString() ?? "";
      let event: PaymentEvent;
      try {
        event = parseEvent(raw);
      } catch (e) {
        failures.add(1, { reason: "bad_message" });
        if (state.flag("dlq_disabled", false)) {
          log("error", "failed to process message, will retry: " + (e as Error).message, { partition, offset: message.offset });
          await sleep(1000);
          throw e; // not committed: the same message comes back and blocks the partition
        }
        await producer.send({ topic: "payment-events-dlq", messages: [{ value: raw }] });
        log("warn", "moved bad message to dead-letter topic", { partition, offset: message.offset });
        return;
      }
      const leakKb = Number(state.flag("leak_kb_per_message", 0));
      if (leakKb > 0) retained.push(Buffer.alloc(leakKb * 1024, 1)); // a cache that is never evicted
      await sleep(5);
      receipts.add(1, { status: event.status });
    },
  });

  const app = Fastify();
  app.get("/health", async () => ({ ok: true, retainedBuffers: retained.length }));
  backgroundNoise([
    ["info", "receipt template cache refreshed", { template: "v3" }],
    ["warn", "sms provider latency above 800 ms", { provider: "msg91", p95_ms: 910 }],
  ]);
  await app.listen({ host: "0.0.0.0", port: 8084 });
  log("info", "notifier started", { port: 8084 });
}
