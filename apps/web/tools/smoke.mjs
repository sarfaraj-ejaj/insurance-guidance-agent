// Headless browser smoke test (D13 item 4): drives the installed Edge/Chrome over the DevTools
// protocol with Node's built-in WebSocket, against the dev server and the A7 fixture API servers.
// No package, no download. Fake data only. Output is step names, pass/fail and ids: never a phone
// number, code, question, quote or document text.
//
//   node tools/smoke.mjs --app http://localhost:3000 --control http://127.0.0.1:18002
//   node tools/smoke.mjs --public URL --private URL --control URL      (starts the dev server on :3000)
//   node tools/smoke.mjs --serve                                       (inside the dev container)
// Env: SMOKE_APP, SMOKE_PUBLIC_API, SMOKE_PRIVATE_API, SMOKE_CONTROL, SMOKE_BROWSER.
// Without the servers or a browser it prints "skipped: <reason>" and exits 0: that is not a pass.
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import net from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { createDevServer } from "./dev-server.mjs";

const root = fileURLToPath(new URL("..", import.meta.url));
const dist = join(root, "dist");
const PHONE = "9999000001"; // made-up number; the fixture server's OTP sender only keeps it in memory
const QUESTION = "Is knee surgery covered?";

const { values: opt } = parseArgs({
  options: { app: { type: "string" }, public: { type: "string" }, private: { type: "string" }, control: { type: "string" }, browser: { type: "string" }, serve: { type: "boolean" }, python: { type: "string" } },
});

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const reachable = async (url) => {
  try {
    return await fetch(url, { signal: AbortSignal.timeout(5000) });
  } catch {
    return null;
  }
};

// ---- serve mode: fixture API, dev server and control forwarder in one container ------------------
async function serve() {
  const python = opt.python ?? `/opt/venv/${process.env.TASK ?? "main"}/bin/python`;
  const script = join(root, "..", "api", "tests", "fixture_server.py");
  const child = spawn(python, [script], { cwd: join(root, "..", ".."), env: { ...process.env, GUIDANCE_ENV: "test" }, stdio: ["ignore", "pipe", "inherit"] });
  child.on("exit", (code) => process.exit(code ?? 1));
  await new Promise((ready) => {
    createInterface({ input: child.stdout }).on("line", (l) => l.startsWith("FIXTURE_READY") && ready());
  });
  createDevServer({ distDir: dist }).listen(3000, "0.0.0.0");
  // The fixture binds 127.0.0.1 only, so the control app is forwarded to a port the host can publish.
  net.createServer((a) => {
    const b = net.connect(8002, "127.0.0.1");
    a.on("error", () => b.destroy());
    b.on("error", () => a.destroy());
    a.pipe(b).pipe(a);
  }).listen(18002, "0.0.0.0");
  console.info("SMOKE_READY app=http://localhost:3000 control=http://127.0.0.1:18002 (Ctrl+C stops)");
  for (const s of ["SIGINT", "SIGTERM"]) process.on(s, () => { child.kill(); process.exit(0); });
}

// ---- browser and DevTools protocol --------------------------------------------------------------
function findBrowser() {
  const given = opt.browser ?? process.env.SMOKE_BROWSER;
  if (given !== undefined) return existsSync(given) ? given : null;
  const bases = [process.env["ProgramFiles(x86)"], process.env.ProgramFiles, process.env.LOCALAPPDATA].filter(Boolean);
  const candidates = [
    ...bases.flatMap((b) => [join(b, "Microsoft/Edge/Application/msedge.exe"), join(b, "Google/Chrome/Application/chrome.exe")]),
    "/usr/bin/microsoft-edge", "/usr/bin/google-chrome", "/usr/bin/chromium", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
  ];
  return candidates.find((c) => existsSync(c)) ?? null;
}

async function launch(exe) {
  const profile = mkdtempSync(join(tmpdir(), "web-smoke-"));
  const proc = spawn(exe, ["--headless=new", "--remote-debugging-port=0", `--user-data-dir=${profile}`, "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync", "--disable-background-networking", "about:blank"], { stdio: "ignore" });
  const portFile = join(profile, "DevToolsActivePort");
  let page;
  for (let i = 0; i < 100 && !page; i++) {
    await sleep(200);
    if (!existsSync(portFile)) continue;
    const port = readFileSync(portFile, "utf8").split("\n")[0];
    const res = await reachable(`http://127.0.0.1:${port}/json/list`);
    page = res ? (await res.json()).find((t) => t.type === "page") : undefined;
  }
  const close = async (cdp) => {
    if (cdp) await Promise.race([cdp.send("Browser.close").catch(() => {}), sleep(3000)]);
    proc.kill();
    await sleep(500);
    try {
      rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
    } catch {
      console.info(`note: temporary browser profile left behind at ${profile}`);
    }
  };
  if (!page) {
    await close(null);
    throw new Error("the browser did not open its debugging port");
  }
  return { url: page.webSocketDebuggerUrl, close };
}

async function connect(url) {
  const ws = new WebSocket(url);
  await new Promise((ok, no) => {
    ws.onopen = ok;
    ws.onerror = () => no(new Error("could not attach to the browser"));
  });
  let id = 0;
  const waiting = new Map();
  const listeners = [];
  ws.onmessage = (m) => {
    const d = JSON.parse(m.data);
    if (d.id === undefined) return void listeners.forEach((f) => f(d.method, d.params));
    const w = waiting.get(d.id);
    waiting.delete(d.id);
    if (d.error) w?.no(new Error(`protocol error ${d.error.code}`));
    else w?.ok(d.result);
  };
  return {
    send: (method, params = {}) => new Promise((ok, no) => { waiting.set(++id, { ok, no }); ws.send(JSON.stringify({ id, method, params })); }),
    on: (f) => listeners.push(f),
  };
}

/** A tiny valid one-page PDF with a made-up line of text. */
function fakePdf() {
  const stream = "BT /F1 12 Tf 20 100 Td (Fixture policy page. Fake data only.) Tj ET";
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
    `<< /Length ${stream.length} >>\nstream\n${stream}\nendstream`,
    "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
  ];
  let out = "%PDF-1.4\n";
  const offsets = objects.map((o, i) => {
    const at = out.length;
    out += `${i + 1} 0 obj\n${o}\nendobj\n`;
    return at;
  });
  const xref = out.length;
  out += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n${offsets.map((o) => `${String(o).padStart(10, "0")} 00000 n \n`).join("")}`;
  return `${out}trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
}

// ---- the flow -----------------------------------------------------------------------------------
async function flow(cdp, app, control) {
  const origin = new URL(app).origin;
  const seen = { foreign: 0, badHeaders: 0, textInUrl: 0, consoleErrors: 0, requests: 0 };
  let otp = "";
  cdp.on((method, p) => {
    if (method === "Network.requestWillBeSent") {
      const u = new URL(p.request.url);
      if (!u.protocol.startsWith("http")) return;
      seen.requests++;
      if (u.origin !== origin) seen.foreign++;
      const decoded = decodeURIComponent(p.request.url + (p.documentURL ?? ""));
      if ([PHONE, otp, QUESTION].some((s) => s !== "" && decoded.includes(s))) seen.textInUrl++;
      const h = Object.fromEntries(Object.entries(p.request.headers).map(([k, v]) => [k.toLowerCase(), v]));
      if (p.request.method !== "GET" && (h["x-requested-with"] !== "guidance" || h["x-client"] !== undefined)) seen.badHeaders++;
    } else if (method === "Runtime.exceptionThrown" || (method === "Runtime.consoleAPICalled" && p.type === "error")) seen.consoleErrors++;
  });
  await cdp.send("Network.enable");
  await cdp.send("Runtime.enable");
  await cdp.send("Page.enable");
  await cdp.send("DOM.enable");
  await cdp.send("Emulation.setDeviceMetricsOverride", { width: 360, height: 740, deviceScaleFactor: 1, mobile: true });
  await cdp.send("Page.addScriptToEvaluateOnNewDocument", { source: "window.__csp = 0; document.addEventListener('securitypolicyviolation', () => window.__csp++);" });

  const run = async (expression) => {
    const r = await cdp.send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails) throw new Error("page script failed");
    return r.result.value;
  };
  const q = JSON.stringify;
  const waitFor = async (expression, what, ms = 20_000) => {
    for (const end = Date.now() + ms; Date.now() < end; await sleep(100)) {
      if (await run(`Boolean(${expression})`)) return;
    }
    throw new Error(`timed out waiting for ${what}`);
  };
  const has = (sel) => `document.querySelector(${q(sel)})`;
  const click = async (sel) => {
    await waitFor(`${has(sel)} && !${has(sel)}.disabled`, sel);
    await run(`${has(sel)}.click()`);
  };
  const fill = async (sel, value, event = "input") => {
    await waitFor(has(sel), sel);
    await run(`(() => { const e = ${has(sel)}; e.value = ${q(value)}; e.dispatchEvent(new Event(${q(event)}, { bubbles: true })); })()`);
  };
  const go = async (hash) => {
    await run(`location.hash = ${q(hash)}`);
    await sleep(150);
  };

  const results = [];
  const step = async (name, fn) => {
    try {
      const note = await fn();
      results.push(true);
      console.info(`pass  ${name}${note ? ` (${note})` : ""}`);
    } catch (e) {
      results.push(false);
      // Only this file's own fixed messages: never page or server text.
      console.info(`fail  ${name}: ${e instanceof Error ? e.message : "error"}`);
    }
  };
  let userId = "";
  let documentId = "";

  await step("load page", async () => {
    await cdp.send("Page.navigate", { url: `${origin}/` });
    await waitFor(has("#view h1"), "the first heading");
  });

  await step("sign in with the fixture OTP", async () => {
    await go("#/login");
    await fill("#login-phone", PHONE);
    await click("#view form button[type=submit]");
    await waitFor(has("#login-code"), "the code step");
    const res = await reachable(`${control}/otp?phone=${encodeURIComponent(`+91${PHONE}`)}`);
    if (!res?.ok) throw new Error("the control server gave no code");
    otp = (await res.json()).code;
    await fill("#login-code", otp);
    await waitFor(`${has("#login-consent")} && !${has("#login-consent")}.disabled`, "the consent box", 5000).then(() => click("#login-consent"));
    await click("#view form button[type=submit]");
    await waitFor("location.hash === '#/documents'", "the documents screen");
  });

  await step("__Host- session cookie sticks on http://localhost (R3)", async () => {
    const { cookies } = await cdp.send("Network.getCookies", { urls: [`${origin}/`] });
    const c = cookies.find((x) => x.name === "__Host-guidance_session");
    if (!c) throw new Error("the browser did not keep the cookie");
    if (!c.secure || !c.httpOnly || c.sameSite !== "Strict" || c.path !== "/") throw new Error("cookie flags are wrong");
    await cdp.send("Page.reload");
    await sleep(500);
    await waitFor(has("#view h1"), "the reload");
    const me = await run("fetch('/v1/auth/me').then(async (r) => ({ status: r.status, id: r.ok ? (await r.json()).user_id : '' }))");
    if (me.status !== 200) throw new Error(`/v1/auth/me answered ${me.status} after a reload`);
    userId = me.id;
    return `Secure HttpOnly SameSite=Strict, still signed in after reload; user ${userId}`;
  });

  const dir = mkdtempSync(join(tmpdir(), "web-smoke-pdf-"));
  await step("upload a fake PDF", async () => {
    const file = join(dir, "fake.pdf");
    writeFileSync(file, fakePdf(), "latin1");
    await go("#/documents");
    await waitFor(has("#doc-file"), "the upload form");
    const { root: doc } = await cdp.send("DOM.getDocument");
    const { nodeId } = await cdp.send("DOM.querySelector", { nodeId: doc.nodeId, selector: "#doc-file" });
    await cdp.send("DOM.setFileInputFiles", { nodeId, files: [file] });
    await waitFor(has(".doc-list .chip-ready"), "the document to become ready", 40_000);
    return `document ${await run(`${has(".doc-list li")}.id.replace('doc-', '')`)}`;
  });
  rmSync(dir, { recursive: true, force: true });

  await step("seed the quoted fixture policy", async () => {
    const res = userId ? await fetch(`${control}/seed?user_id=${encodeURIComponent(userId)}`, { method: "POST" }) : null;
    if (!res?.ok) throw new Error("the control server could not seed");
    documentId = (await res.json()).document_id;
    return `document ${documentId}`;
  });

  await step("ask a question: stage labels, answer, disclaimer", async () => {
    await go("#/chat");
    await waitFor(has("#question"), "the question box");
    await run(`(() => { window.__stages = []; new MutationObserver((list) => { for (const m of list) for (const n of m.addedNodes) { const s = n.nodeType === 1 && (n.matches('.status') ? n : n.closest('.status')); if (s && n.textContent) window.__stages.push(n.textContent); } }).observe(document.getElementById('view'), { childList: true, subtree: true }); })()`);
    await fill("#question", QUESTION);
    await click("#view form button[type=submit]");
    await waitFor(has(".answer-card .disclaimer"), "the answer");
    if (!(await run(`${has(".answer-card .disclaimer")}.textContent.trim().length > 0`))) throw new Error("the disclaimer is empty");
    const stages = await run("new Set(window.__stages).size");
    if (stages === 0) throw new Error("no stage label was shown");
    return `${stages} distinct stage labels, ${await run("document.querySelectorAll('.answer-card .citation').length")} citations`;
  });

  await step("create a claim: progress and checklist", async () => {
    await go("#/claims/new");
    await waitFor(`${has("#claim-policy")}`, "the claim form");
    await fill("#claim-policy", documentId, "change");
    await run(`(() => { window.__progress = false; new MutationObserver(() => { if (document.querySelector('.generating')) window.__progress = true; }).observe(document.getElementById('view'), { childList: true, subtree: true }); })()`);
    await click("form.claim-form button[type=submit]");
    await waitFor("/^#\\/claims\\/(?!new$)/.test(location.hash)", "the claim screen");
    await waitFor(has(".claim-item"), "the checklist", 60_000);
    if (!(await run(`Boolean(${has(".view-claim .ready > .disclaimer")})`))) throw new Error("the checklist has no disclaimer");
    const shown = await run("window.__progress");
    return `claim ${await run("location.hash.split('/').pop()")}, progress view ${shown ? "seen" : "not seen (the fixture finished first)"}, ${await run("document.querySelectorAll('.claim-item').length")} items`;
  });

  await step("no sideways scroll at 360 px", async () => {
    if (await run("document.documentElement.scrollWidth > window.innerWidth")) throw new Error("the page is wider than the screen");
  });

  await step("sign out", async () => {
    await go("#/account");
    await waitFor(has(".account .actions button:not([disabled])"), "the account screen");
    await run(`${has(".account .actions button")}.click()`);
    await waitFor("location.hash === '#/login'", "the sign-in screen");
  });

  await step("no CSP violation, console error, foreign request, stored data or unsafe request", async () => {
    const stored = await run("localStorage.length + sessionStorage.length + document.cookie.length");
    const counts = { csp: await run("window.__csp"), console: seen.consoleErrors, foreign: seen.foreign, storage: stored, csrf: seen.badHeaders, textInUrl: seen.textInUrl };
    const bad = Object.entries(counts).filter(([, n]) => n !== 0);
    if (bad.length > 0) throw new Error(bad.map(([k, n]) => `${k}=${n}`).join(" "));
    return `${seen.requests} requests`;
  });

  console.info("not exercised: busy and timeout screens (the fixture server cannot force them), field confirmation, axe-core (not approved)");
  return results;
}

async function main() {
  const skip = (why) => console.info(`skipped: ${why}`);
  const control = (opt.control ?? process.env.SMOKE_CONTROL)?.replace(/\/$/, "");
  let app = opt.app ?? process.env.SMOKE_APP;
  const publicApi = opt.public ?? process.env.SMOKE_PUBLIC_API;
  const privateApi = opt.private ?? process.env.SMOKE_PRIVATE_API;
  if (!control || (!app && !(publicApi && privateApi))) return skip("no fixture server given (--app or --public/--private, and --control; see README)");
  if (app && !["localhost", "127.0.0.1"].includes(new URL(app).hostname)) return skip("the app URL is not local");
  const health = await reachable(`${control}/healthz`);
  if (!health?.ok || (await health.json().catch(() => ({}))).service !== "fixture-control") return skip("the fixture control server is not reachable");
  const exe = findBrowser();
  if (exe === null) return skip("no Edge or Chrome found");

  let own = null;
  if (!app) {
    if (!existsSync(join(dist, "index.html"))) return skip("dist/ is missing (run npm run build)");
    own = createDevServer({ distDir: dist, publicApi, privateApi });
    // Port 3000 is in the API's allowed origins.
    await new Promise((ok, no) => own.once("error", no).listen(3000, "127.0.0.1", ok));
    app = "http://localhost:3000";
  }
  try {
    if (!(await reachable(app))?.ok) return skip("the web app is not reachable");
    const browser = await launch(exe);
    let cdp = null;
    try {
      cdp = await connect(browser.url);
      const results = await flow(cdp, app, control);
      const failed = results.filter((r) => !r).length;
      console.info(failed === 0 ? `smoke: passed (${results.length} steps)` : `smoke: FAILED (${failed} of ${results.length} steps)`);
      process.exitCode = failed === 0 ? 0 : 1;
    } finally {
      await browser.close(cdp);
    }
  } finally {
    own?.closeAllConnections();
    own?.close();
  }
}

await (opt.serve ? serve() : main());
