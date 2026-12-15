// Renders the built static site (console/out) in a real browser and checks
// every page loads without errors and every internal link works.
// Run after `npx next build`: npm run test:pages
import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import { createRequire } from "node:module";
import path from "node:path";
import { after, before, test } from "node:test";

const OUT = path.resolve("out");
const require = createRequire(import.meta.url);
let chromium = null;
try { ({ chromium } = require("playwright")); } catch { /* not installed: skip */ }
const skip = !fs.existsSync(OUT) ? "no build: run `npx next build` first" : !chromium ? "playwright is not installed" : false;

const TYPES = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".json": "application/json", ".png": "image/png", ".txt": "text/plain", ".svg": "image/svg+xml" };
let server, base, browser;

before(async () => {
  if (skip) return;
  server = http.createServer((req, res) => {
    let p = decodeURIComponent(new URL(req.url, "http://x").pathname);
    let file = path.join(OUT, p);
    if (!file.startsWith(OUT)) { res.writeHead(403).end(); return; }
    if (fs.existsSync(file) && fs.statSync(file).isDirectory()) file = path.join(file, "index.html");
    if (!fs.existsSync(file)) { res.writeHead(404).end("not found"); return; }
    res.writeHead(200, { "content-type": TYPES[path.extname(file)] ?? "application/octet-stream" }).end(fs.readFileSync(file));
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  base = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch();
});

after(async () => {
  await browser?.close();
  server?.close();
});

async function visit(url) {
  const page = await browser.newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  page.on("console", (m) => m.type() === "error" && errors.push(m.text()));
  const res = await page.goto(base + url, { waitUntil: "networkidle" });
  return { page, res, errors };
}

const index = fs.existsSync("public/data/index.json") ? JSON.parse(fs.readFileSync("public/data/index.json", "utf8")) : { incidents: [] };
const slug = (id) => id.replace(/\+/g, "--");

test("main pages render without errors", { skip }, async () => {
  for (const [url, text] of [["/", "Pagerless"], ["/evals/", "Fault"], ["/how/", "MCP"], ["/live/", "make live"]]) {
    const { page, res, errors } = await visit(url);
    assert.equal(res.status(), 200, url);
    if (text) assert.ok((await page.textContent("body")).includes(text), `${url} should mention ${text}`);
    assert.deepEqual(errors, [], url);
    await page.close();
  }
});

test("a one-fault and a two-fault incident render with their charts", { skip: skip || index.incidents.length === 0 }, async () => {
  const single = index.incidents.find((i) => i.faults.length === 1);
  const pair = index.incidents.find((i) => i.faults.length === 2);
  for (const inc of [single, pair].filter(Boolean)) {
    const { page, res, errors } = await visit(`/incidents/${slug(inc.id)}/`);
    assert.equal(res.status(), 200, inc.id);
    const body = await page.textContent("body");
    assert.ok(body.includes(inc.alert.name), inc.id);
    for (const f of inc.faults) assert.ok(body.includes(f.title), `${inc.id} shows ${f.title}`);
    assert.ok((await page.locator("svg").count()) >= 3, `${inc.id} has charts`);
    assert.deepEqual(errors, [], inc.id);
    await page.close();
  }
});

test("every internal link on the home and evals pages resolves", { skip }, async () => {
  const seen = new Set();
  for (const url of ["/", "/evals/"]) {
    const { page } = await visit(url);
    const hrefs = await page.$$eval("a[href^='/']", (as) => as.map((a) => a.getAttribute("href")));
    await page.close();
    for (const h of hrefs) seen.add(h.split("#")[0]);
  }
  assert.ok(seen.size > 3);
  for (const h of seen) {
    const res = await fetch(base + h);
    assert.equal(res.status, 200, h);
  }
});

// A stand-in for `pagerless live` that speaks the same protocol, so the Live
// page's whole flow (connect, break, stream, approve, recovered) runs in a browser.
test("live page: connect, break, stream the investigation, approve the fix", { skip }, async () => {
  const sse = (res, events) => {
    res.writeHead(200, { "content-type": "text/event-stream", "access-control-allow-origin": "*" });
    for (const e of events) res.write(`data: ${JSON.stringify({ at: Date.now() / 1000, ...e })}\n\n`);
    res.end();
  };
  const answer = {
    summary: "Ledger v1.12.0 locks rows in the wrong order.",
    root_causes: [{ component: "ledger", category: "deadlock", explanation: "lock order" }],
    evidence: [{ result: "r1", quote: "deadlock detected" }],
    suggested_fix: { action: "rollback", target: "ledger", description: "Roll back ledger" },
  };
  const fake = http.createServer((req, res) => {
    if (req.method === "OPTIONS") {
      res.writeHead(204, { "access-control-allow-origin": "*", "access-control-allow-headers": "content-type", "access-control-allow-methods": "GET, POST" }).end();
    } else if (req.url === "/api/live/status") {
      res.writeHead(200, { "content-type": "application/json", "access-control-allow-origin": "*" })
        .end(JSON.stringify({ lab: true, model: "scripted:x", model_key: true, faults: [{ id: "deadlock", title: "Ledger locks balances in conflicting order" }], busy: false, waiting_for_approval: false }));
    } else if (req.url === "/api/live/start") {
      sse(res, [
        { type: "phase", text: "40 s of healthy traffic" },
        { type: "alert", alert: { name: "PaymentFailureRate", summary: "More than 5% of payments are failing" }, after_s: 12 },
        { type: "step", step: { kind: "tool", name: "error_summary", args: {}, result_id: "r1", text: "[r1] ledger posting failed: deadlock detected", at_s: 1 } },
        { type: "answer", answer, error: "", grade: { correct: true, evidence_items: 1, evidence_verified: 1, evidence_closure: true },
          truth: [{ fault: "deadlock", category: "deadlock", culprit: "ledger", title: "Ledger locks balances in conflicting order" }],
          fix: answer.suggested_fix, can_apply: true, why_not: "", stats: { tool_calls: 1, input_tokens: 100, output_tokens: 10, seconds: 3 } },
      ]);
    } else if (req.url === "/api/live/approve") {
      sse(res, [{ type: "phase", text: "Rolled back ledger to v1.11.0" }, { type: "watch", firing: [], elapsed_s: 10 }, { type: "done", recovered: 20 }]);
    } else res.writeHead(404).end();
  });
  await new Promise((r) => fake.listen(0, "127.0.0.1", r));
  try {
    const { page, errors } = await visit("/live/");
    await page.fill("input[aria-label='Live server address']", `http://127.0.0.1:${fake.address().port}`);
    await page.click("text=Connect to my lab");
    await page.click("text=Break something");
    await page.waitForSelector("text=Paged: PaymentFailureRate");
    await page.waitForSelector("text=✓ found in r1");
    await page.waitForSelector("text=Ledger locks balances in conflicting order (ledger, deadlock)");
    await page.click("text=Approve fix");
    await page.waitForSelector("text=Recovered");
    assert.ok((await page.textContent("body")).includes("20s after the fix was applied"));
    assert.deepEqual(errors, []);
    await page.close();
  } finally {
    fake.close();
  }
});

test("the game plays a case end to end", { skip: skip || index.incidents.length === 0 }, async () => {
  const { page, res, errors } = await visit("/play/");
  assert.equal(res.status(), 200);
  await page.click("text=Start a random case");
  await page.waitForURL(/\/play\/\d{3}\/$/);
  await page.locator("button.opt").first().click();
  await page.locator("button.cat").first().click();
  await page.click("text=Lock in my answer");
  await page.waitForSelector(".verdict-big");
  assert.ok((await page.textContent(".reveal")).includes("What was really broken"));
  await page.click("text=Next case");
  await page.waitForSelector("text=Your diagnosis");
  assert.deepEqual(errors, []);
  await page.close();
});
