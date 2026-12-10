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
  for (const [url, text] of [["/", "Pagerless"], ["/evals/", "Fault"], ["/how/", "MCP"]]) {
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
