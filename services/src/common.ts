// Shared plumbing for every service: logging, metrics, live config and fault flags.
//
// Telemetry itself (traces, metrics and logs over OTLP) is started before this
// module loads, by `--require @opentelemetry/auto-instrumentations-node/register`.
// Here we only use the global OpenTelemetry API.
import { logs, metrics, SeverityNumber, trace } from "@opentelemetry/api";
import Redis from "ioredis";

export const SERVICE = process.env.SERVICE ?? "unknown";

const otelLogger = logs.getLogger("pagerless");
export const meter = metrics.getMeter("pagerless");

type Level = "debug" | "info" | "warn" | "error";
const SEVERITY: Record<Level, SeverityNumber> = {
  debug: SeverityNumber.DEBUG,
  info: SeverityNumber.INFO,
  warn: SeverityNumber.WARN,
  error: SeverityNumber.ERROR,
};

// Writes one structured log line to stdout and to OpenTelemetry. The active
// trace id is attached automatically, so a log line can be joined to its trace.
export function log(level: Level, message: string, attrs: Record<string, string | number | boolean> = {}) {
  const span = trace.getActiveSpan();
  const traceId = span?.spanContext().traceId;
  otelLogger.emit({
    severityNumber: SEVERITY[level],
    severityText: level.toUpperCase(),
    body: message,
    attributes: { ...attrs, "service.name": SERVICE },
  });
  const line = { ts: new Date().toISOString(), level, service: SERVICE, msg: message, ...attrs, ...(traceId ? { trace_id: traceId } : {}) };
  process.stdout.write(JSON.stringify(line) + "\n");
}

// lazyConnect: the connection opens on the first command, so importing this
// module (in unit tests, say) does not need a Redis server.
export const redis = new Redis(process.env.REDIS_URL ?? "redis://localhost:6379", { maxRetriesPerRequest: 2, lazyConnect: true });

// Live state the fault injector can change while the service runs.
//  - config: normal settings that a "deploy" can change (timeouts, retries, TTLs)
//  - flags:  switches that turn on a defect or a resource problem
//  - version: the deployed version string, bumped by a deploy
export type Json = string | number | boolean | null | Json[] | { [k: string]: Json };

export class LiveState<C extends Record<string, Json>> {
  config: C;
  flags: Record<string, Json> = {};
  version = "unknown";
  private onChange: Array<() => void> = [];

  constructor(private readonly defaults: C) {
    this.config = { ...defaults };
  }

  flag<T extends Json>(name: string, fallback: T): T {
    return (name in this.flags ? (this.flags[name] as T) : fallback);
  }

  changed(fn: () => void) {
    this.onChange.push(fn);
  }

  async poll() {
    const [rawConfig, rawFlags, version] = await Promise.all([
      redis.hgetall(`pl:config:${SERVICE}`),
      redis.hgetall(`pl:flags:${SERVICE}`),
      redis.get(`pl:version:${SERVICE}`),
    ]);
    this.apply(rawConfig, rawFlags, version);
  }

  /** Applies one read of the Redis hashes (values are JSON strings). Returns whether anything changed. */
  apply(rawConfig: Record<string, string>, rawFlags: Record<string, string>, version: string | null): boolean {
    const nextConfig = { ...this.defaults } as Record<string, Json>;
    for (const [k, v] of Object.entries(rawConfig)) nextConfig[k] = JSON.parse(v);
    const nextFlags: Record<string, Json> = {};
    for (const [k, v] of Object.entries(rawFlags)) nextFlags[k] = JSON.parse(v);

    const configDiff = Object.keys(nextConfig).filter((k) => JSON.stringify(nextConfig[k]) !== JSON.stringify(this.config[k]));
    if (configDiff.length) {
      for (const k of configDiff) {
        log("info", "config reloaded", { key: k, from: JSON.stringify(this.config[k] ?? null), to: JSON.stringify(nextConfig[k]) });
      }
    }
    if (version && version !== this.version) {
      if (this.version !== "unknown") log("info", "new version running", { version, previous: this.version });
      this.version = version;
    }
    const flagsChanged = JSON.stringify(nextFlags) !== JSON.stringify(this.flags);
    this.config = nextConfig as C;
    this.flags = nextFlags;
    if (configDiff.length || flagsChanged) this.onChange.forEach((fn) => fn());
    return configDiff.length > 0 || flagsChanged;
  }

  start() {
    const tick = () => this.poll().catch((e) => log("warn", "could not read live state", { error: String(e) }));
    tick();
    setInterval(tick, 1000).unref();
  }
}

// fetch with a hard timeout. Outbound calls are traced by the undici instrumentation.
export async function callJson(url: string, body: unknown, timeoutMs: number, headers: Record<string, string> = {}) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json", ...headers },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(timeoutMs),
  });
  const text = await res.text();
  let data: unknown = text;
  try {
    data = JSON.parse(text);
  } catch {
    /* keep raw text */
  }
  return { status: res.status, data: data as Record<string, any> };
}

// Process gauges every service reports: memory and CPU, so resource faults show up.
let lastCpu = process.cpuUsage();
let lastTime = Date.now();
meter.createObservableGauge("process_memory_rss_bytes", { description: "Resident memory of the service process" })
  .addCallback((r) => r.observe(process.memoryUsage().rss));
meter.createObservableGauge("process_cpu_utilization", { description: "Share of one CPU core used since the last read" })
  .addCallback((r) => {
    const now = Date.now();
    const cpu = process.cpuUsage(lastCpu);
    const elapsedUs = (now - lastTime) * 1000;
    lastCpu = process.cpuUsage();
    lastTime = now;
    if (elapsedUs > 0) r.observe((cpu.user + cpu.system) / elapsedUs);
  });

// Harmless background chatter, so an investigator cannot just grep for WARN.
export function backgroundNoise(lines: Array<[Level, string, Record<string, string | number>]>, everyMs = 7000) {
  setInterval(() => {
    if (Math.random() < 0.5) return;
    const [level, msg, attrs] = lines[Math.floor(Math.random() * lines.length)];
    log(level, msg, attrs);
  }, everyMs).unref();
}

export const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
