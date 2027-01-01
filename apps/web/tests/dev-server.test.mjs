import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync } from "node:fs";
import http from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { CSP, createDevServer, routeFor } from "../tools/dev-server.mjs";

let pub, priv, web, base, dist;
const seen = { pub: [], priv: [] };

function listen(server) {
  return new Promise((res) => server.listen(0, "127.0.0.1", () => res(server.address().port)));
}

before(async () => {
  dist = mkdtempSync(join(tmpdir(), "web-dist-"));
  writeFileSync(join(dist, "index.html"), "<!doctype html><title>x</title>");
  writeFileSync(join(dist, "main.js"), "export {}");
  mkdirSync(join(dist, "sub"));
  writeFileSync(join(dist, "sub", "a.css"), "a{}");
  const mk = (name) =>
    http.createServer((req, res) => {
      seen[name].push({ method: req.method, url: req.url, headers: req.headers });
      if (req.url.startsWith("/v1/private/chat")) {
        res.writeHead(200, { "content-type": "text/event-stream" });
        res.write("event: stage\ndata: {}\n\n");
        setTimeout(() => res.end("event: final\ndata: {}\n\n"), 50);
        return;
      }
      let body = "";
      req.on("data", (c) => (body += c));
      req.on("end", () => {
        res.writeHead(200, { "content-type": "application/json", "set-cookie": "a=b", "x-from": name });
        res.end(JSON.stringify({ name, body }));
      });
    });
  pub = mk("pub");
  priv = mk("priv");
  const pp = await listen(pub);
  const rp = await listen(priv);
  web = createDevServer({ distDir: dist, publicApi: `http://127.0.0.1:${pp}`, privateApi: `http://127.0.0.1:${rp}` });
  const wp = await listen(web);
  base = `http://127.0.0.1:${wp}`;
});
after(() => { for (const s of [web, pub, priv]) s.close(); });

test("routeFor maps paths to the right app", () => {
  assert.equal(routeFor("/v1/chat"), "public");
  assert.equal(routeFor("/v1/chat?x=1"), "public");
  assert.equal(routeFor("/v1/auth/me"), "private");
  assert.equal(routeFor("/v1/documents/doc_1"), "private");
  assert.equal(routeFor("/v1/private/claims"), "private");
  assert.equal(routeFor("/v1/chatty"), null);
  assert.equal(routeFor("/v1/other"), null);
  assert.equal(routeFor("/main.js"), null);
});

test("static files carry the security headers and the exact CSP", async () => {
  const r = await fetch(`${base}/`);
  assert.equal(r.status, 200);
  assert.equal(r.headers.get("content-security-policy"), CSP);
  assert.equal(r.headers.get("referrer-policy"), "no-referrer");
  assert.equal(r.headers.get("x-content-type-options"), "nosniff");
  assert.equal(r.headers.get("x-frame-options"), "DENY");
  assert.equal(r.headers.get("permissions-policy"), "camera=(self), geolocation=(), microphone=()");
  assert.equal(r.headers.get("cache-control"), "no-cache");
  assert.match(r.headers.get("content-type"), /text\/html/);
  const js = await fetch(`${base}/main.js`);
  assert.match(js.headers.get("content-type"), /text\/javascript/);
  assert.equal(js.headers.get("cache-control"), "no-cache");
});

test("the CSP text has no unsafe-inline and no wildcard", () => {
  assert.ok(!/unsafe-|\*/.test(CSP));
  for (const d of ["default-src 'none'", "script-src 'self'", "style-src 'self'", "connect-src 'self'", "frame-ancestors 'none'", "base-uri 'none'", "object-src 'none'", "form-action 'self'"]) {
    assert.ok(CSP.includes(d), d);
  }
});

test("no path traversal, unknown files are 404 with headers", async () => {
  for (const p of ["/../package.json", "/%2e%2e/package.json", "/sub/../../x", "/nope.js"]) {
    const r = await fetch(`${base}${p}`);
    assert.equal(r.status, 404, p);
    assert.equal(r.headers.get("x-content-type-options"), "nosniff");
  }
  assert.equal((await fetch(`${base}/sub/a.css`)).status, 200);
});

test("unknown /v1 paths are 404 and reach no app", async () => {
  const before = seen.pub.length + seen.priv.length;
  const r = await fetch(`${base}/v1/other`);
  assert.equal(r.status, 404);
  assert.equal(seen.pub.length + seen.priv.length, before);
});

test("/v1/chat goes to the public app; auth to the private app; Origin and cookies pass through", async () => {
  const a = await fetch(`${base}/v1/chat`, { method: "POST", body: "{}", headers: { origin: "http://localhost:3000", cookie: "c=1", "x-requested-with": "guidance" } });
  assert.equal(a.headers.get("x-from"), "pub");
  const sent = seen.pub.at(-1);
  assert.equal(sent.headers.origin, "http://localhost:3000");
  assert.equal(sent.headers.cookie, "c=1");
  assert.equal(sent.headers["x-requested-with"], "guidance");
  const b = await fetch(`${base}/v1/auth/me`);
  assert.equal(b.headers.get("x-from"), "priv");
  assert.equal(b.headers.get("x-content-type-options"), "nosniff");
  assert.equal(seen.priv.at(-1).url, "/v1/auth/me");
});

test("request bodies and set-cookie headers are proxied", async () => {
  const r = await fetch(`${base}/v1/documents?kind=policy`, { method: "POST", body: "rawbytes", headers: { "content-type": "application/pdf" } });
  assert.equal((await r.json()).body, "rawbytes");
  assert.equal(r.headers.get("set-cookie"), "a=b");
  assert.equal(seen.priv.at(-1).url, "/v1/documents?kind=policy");
});

test("streams are piped without buffering until the end", async () => {
  const r = await fetch(`${base}/v1/private/chat?stream=1`, { method: "POST", body: "{}" });
  const reader = r.body.getReader();
  const t0 = Date.now();
  const first = await reader.read();
  assert.ok(new TextDecoder().decode(first.value).includes("event: stage"));
  assert.ok(Date.now() - t0 < 40, "first chunk arrived before the upstream finished");
  let rest = "";
  for (;;) { const c = await reader.read(); if (c.done) break; rest += new TextDecoder().decode(c.value); }
  assert.ok(rest.includes("event: final"));
});

test("an upstream that is down gives 502 with a fixed body", async () => {
  const dead = createDevServer({ distDir: dist, publicApi: "http://127.0.0.1:9", privateApi: "http://127.0.0.1:9" });
  const port = await listen(dead);
  const r = await fetch(`http://127.0.0.1:${port}/v1/chat`, { method: "POST", body: "{}" });
  assert.equal(r.status, 502);
  assert.match(r.headers.get("content-type"), /problem\+json/);
  dead.close();
});

test("staff mode proxies /library only; the customer mode never does", async () => {
  const staff = createDevServer({ distDir: dist, libraryApi: `http://127.0.0.1:${priv.address().port}` });
  const at = `http://127.0.0.1:${await listen(staff)}`;
  const r = await fetch(`${at}/library/queue`);
  assert.equal(r.headers.get("x-from"), "priv");
  assert.equal((await fetch(`${at}/v1/documents`)).status, 404);
  assert.equal((await fetch(`${base}/library/queue`)).status, 404);
  staff.close();
});
