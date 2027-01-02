// View gates (Slice 8 D14) measured on rendered screens: the real built app (shell, views, API
// client, SSE parser) driven with a scripted fetch and a minimal DOM. Fake data only; no browser.
//   node tools/check-views.mjs [--json FILE]      (after `npm run build`)
// Output is counts, sample sizes and scenario names, never page text. Exit 1 on any violation.
// `tamper` exists so the tests can prove every count is able to rise.
import { existsSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { fakeDocument, textOf, walk } from "../tests/a11y/fake-dom.mjs";
import { checkPage } from "./check-a11y.mjs";
import { jsonPath, makeReport, writeReport } from "./check-static.mjs";

export const VIEW_GATES = [
  "web_disclaimer_missing_count", "web_scan_notice_missing_count", "web_ocr_shown_as_final_count",
  "web_provenance_label_wrong_count", "web_partial_answer_shown_count", "web_csrf_header_missing_count",
  "web_token_or_text_in_url_count", "web_forbidden_wording_count", "web_a11y_structure_violation_count",
];

// ---- made-up data ---------------------------------------------------------------------------------
const PHONE = "9999000001";
const CODE = "123456";
const QUESTION = "Fixture question";
const QUOTE = "Fixture quote.";
const MESSAGE = "Fixture message.";
const DISCLAIMER = "Fixture disclaimer.";
const NOTICE = "Fixture scan notice.";

const summary = { id: "d1", kind: "policy", status: "ready", created_at: "2026-12-01T10:00:00Z" };
const field = (name, over = {}) => ({ name, value: "100", page: 1, quote: "q", read_value: "100", read_by: "text_layer", confidence: 0.9, bbox: null, confirmation: null, version: 0, usable_value: "100", needs_confirmation: false, source_label: "Fixture source", ...over });
const confirmation = (action, value) => ({ action, value, version: 1, confirmed_at: "2026-12-13T10:00:00Z" });
// One field per row of the D5 table, plus a non-critical scan reading.
const FIELDS = [
  ["sum_insured", "confirmed", field("sum_insured", { confirmation: confirmation("confirmed", "100") })],
  ["policy_start_date", "corrected", field("policy_start_date", { confirmation: confirmation("corrected", "200") })],
  ["policy_end_date", "rejected", field("policy_end_date", { confirmation: confirmation("rejected", null) })],
  ["insured_name", "text_layer", field("insured_name")],
  ["policy_number", "ocr", field("policy_number", { read_by: "ocr", usable_value: null, needs_confirmation: true })],
  ["product_name", "unreadable", field("product_name", { value: null, read_value: null, usable_value: null })],
  ["scan_extra", "ocr", field("scan_extra", { read_by: "ocr", usable_value: null })],
];
const detail = { ...summary, status: "ready", content_type: "application/pdf", size_bytes: 10, page_count: 1, error_code: null, pages: [{ page: 1, text_source: "ocr", quality: "poor", reasons: ["blurred"] }], fields: FIELDS.map((f) => f[2]) };

const citation = (read_by) => ({ id: "c1", source_type: "user_policy", document_id: "d1", version: null, page: 1, bbox: null, quote: QUOTE, passage_id: null, read_by });
const chat = (behaviour, over = {}, readBy = "text_layer") => ({
  behaviour, message: MESSAGE, disclaimer: DISCLAIMER, request_id: "req_1", notices: [], scan_notice: false,
  answer: behaviour === "answer" ? { answer_id: "a", question_id: "q", outcome: "appears_covered", support: "well_supported", claims: [], missing: ["m"], assumptions: ["a"], next_steps: ["n"], disclaimer: "d", generated_at: "2026-12-01T00:00:00Z", citations: [citation(readBy)] } : null,
  ...over,
});
const item = (readBy) => ({ id: "it1", item_code: "claim_form", category: "document", found: true, label: "Claim form", detail: "Fill it in.", basis: null, citation: { source: "your_document", document_id: "d1", page: 1, quote: QUOTE, passage_id: null, version: null, read_by: readBy }, due_date: "2026-12-30", due_basis: "policy", conflict: false, state: "todo" });
const claim = (readBy, notices) => ({ id: "c1", status: "ready", progress: null, message: null, claim_type: "cashless", policy_document_id: "d1", admission_date: null, discharge_date: null, event_date: null, generated_at: "2026-12-01T00:00:00Z", newer_documents_since: 1, headings: { document: "Papers" }, items: [item(readBy)], notices, checklist_note: "Fixture checklist note.", tick_note: "Fixture tick note.", disclaimer: DISCLAIMER });

const expense = (readBy, notices) => ({ lines: [{ index: 0, category: "medicines", amount: "100.00", days: null, outcome: "cannot_determine", reason_codes: [], limit_amount: null, above_limit: null, copay_percent: null, copay_amount: null, texts: [MESSAGE], citation_ids: ["c1"] }], category_limits: [], bill_notes: [], citations: [citation(readBy)], notices, disclaimer: DISCLAIMER });

// ---- scripted server ------------------------------------------------------------------------------
const json = (body, status = 200) => () => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const fail = (status, code) => () => new Response(JSON.stringify({ type: `urn:guidance:error:${code}`, detail: "Fixture detail.", request_id: "req_1" }), { status, headers: { "content-type": "application/problem+json" } });
const stream = (text) => () => new Response(text, { headers: { "content-type": "text/event-stream" } });
const stage = 'event: stage\ndata: {"stage":"analysing"}\n\n';
const finalData = JSON.stringify(chat("answer"));

// ---- acting on a page -----------------------------------------------------------------------------
const flush = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r)); };
const event = (value) => ({ preventDefault() {}, target: { value, checked: true } });
const find = (body, test, what) => {
  const e = walk(body).find(test);
  if (!e) throw new Error(`fixture page has no ${what}`);
  return e;
};
const fire = async (node, type, value) => {
  await node.on[type](event(value));
  await flush();
};
const askQuestion = async (body) => {
  await fire(find(body, (e) => e.tag === "textarea", "question box"), "input", QUESTION);
  await fire(find(body, (e) => e.tag === "form", "form"), "submit");
};
const sendPhone = async (body) => {
  await fire(find(body, (e) => e.tag === "input", "phone box"), "input", PHONE);
  await fire(find(body, (e) => e.tag === "form", "form"), "submit");
};
const checkBill = async (body) => {
  await fire(find(body, (e) => e.attrs.id === "exp-cat-1", "category"), "change", "medicines");
  await fire(find(body, (e) => e.attrs.id === "exp-amt-1", "amount box"), "input", "100");
  await fire(find(body, (e) => e.tag === "form", "form"), "submit");
};
const press = (name) => async (body) =>
  fire(find(body, (e) => e.tag === "button" && (e.attrs["aria-label"] ?? textOf(e)).startsWith(name), `"${name}" button`), "click");

// ---- scenarios ------------------------------------------------------------------------------------
// disclaimer: the page must show the response's disclaimer. scan: the page reads something by OCR;
// `server` notices must appear, otherwise one of the page's own scan lines must.
function scenarios(S) {
  const out = [];
  const add = (name, hash, routes, opts = {}) => out.push({ name, hash, routes, ...opts });
  const asked = { act: askQuestion, disclaimer: true };
  add("home answer", "#/", { "POST /v1/chat": json(chat("answer", { answer: null })) }, { ...asked, signedIn: false, shows: MESSAGE });
  for (const b of ["abstain", "refuse", "ask_clarification", "redirect_to_signin"]) {
    add(`home ${b}`, "#/", { "POST /v1/chat": json(chat(b)) }, { ...asked, signedIn: false, shows: MESSAGE });
  }
  add("home busy", "#/", { "POST /v1/chat": fail(503, "gateway_busy") }, { act: askQuestion, signedIn: false, shows: "Fixture detail." });
  add("login code", "#/login", { "POST /v1/auth/otp/request": json({ status: "accepted", retry_after: 30 }, 202), "GET /v1/auth/consent": json({ version: "v1", text_ref: "r" }) }, { act: sendPhone, signedIn: false, shows: "6-digit code" });
  add("account sign out", "#/account", { "POST /v1/auth/logout": () => new Response(null, { status: 204 }) }, { act: press(S.account.logout) });
  add("documents list", "#/documents", {}, { shows: S.common.delete });
  add("document fields", "#/documents/d1", { "GET /v1/documents/d1": json(detail) }, { fields: FIELDS, scan: { server: [], page: [S.document.scanNotice] } });
  add("document confirm", "#/documents/d1", { "GET /v1/documents/d1": json(detail), "PUT /v1/documents/d1/fields/policy_number": fail(409, "version_conflict") }, { act: press(S.document.confirmFor("Policy number")) });
  add("chat idle", "#/chat", {}, { shows: S.chat.questionLabel });
  for (const b of ["answer", "abstain", "refuse", "ask_clarification", "redirect_to_signin"]) {
    add(`chat ${b}`, "#/chat", { "POST /v1/private/chat": json(chat(b)) }, { ...asked, shows: MESSAGE });
  }
  add("chat streamed answer", "#/chat", { "POST /v1/private/chat": stream(`${stage}event: final\ndata: ${finalData}\n\n`) }, { ...asked, shows: MESSAGE });
  add("chat scan answer", "#/chat", { "POST /v1/private/chat": json(chat("answer", { notices: [NOTICE], scan_notice: true }, "ocr")) }, { ...asked, scan: { server: [NOTICE], page: [] } });
  add("chat scan answer without a server notice", "#/chat", { "POST /v1/private/chat": json(chat("answer", {}, "ocr")) }, { ...asked, scan: { server: [], page: [S.chat.scanNoticeFallback] } });
  add("claim ready", "#/claims/c1", { "GET /v1/private/claims/c1": json(claim("text_layer", [])) }, { disclaimer: true, shows: "Claim form" });
  add("claim scan", "#/claims/c1", { "GET /v1/private/claims/c1": json(claim("ocr", [NOTICE])) }, { disclaimer: true, scan: { server: [NOTICE], page: [] } });
  add("claim scan without a server notice", "#/claims/c1", { "GET /v1/private/claims/c1": json(claim("ocr", [])) }, { disclaimer: true, scan: { server: [], page: [S.chat.ocrQuote, S.chat.scanNoticeFallback] } });
  add("claim tick", "#/claims/c1", { "GET /v1/private/claims/c1": json(claim("text_layer", [])), "PATCH /v1/private/claims/c1/items/it1": fail(500, "internal_error") }, { act: async (b) => fire(find(b, (e) => e.tag === "select", "tick control"), "change", "done") });
  const bill = (readBy, notices) => ({ "GET /v1/documents/d1": json(detail), "POST /v1/private/expense-check": json(expense(readBy, notices)) });
  add("bill result", "#/expenses", bill("text_layer", []), { act: checkBill, disclaimer: true, shows: MESSAGE });
  add("bill scan result", "#/expenses", bill("ocr", [NOTICE]), { act: checkBill, disclaimer: true, scan: { server: [NOTICE], page: [] } });
  add("bill scan without a server notice", "#/expenses", bill("ocr", []), { act: checkBill, disclaimer: true, scan: { server: [], page: [S.chat.ocrQuote] } });
  // Streams that end without a `final` event: nothing of the answer may be on the page.
  const cuts = {
    "chat cut after stage": stage,
    "chat cut mid final": `${stage}event: final\ndata: ${finalData.slice(0, finalData.length - 40)}`,
    "chat cut before the blank line": `${stage}event: final\ndata: ${finalData}\n`,
    "chat error event": `${stage}event: error\ndata: {"code":"request_timeout","status":504,"detail":"Fixture detail."}\n\n`,
  };
  for (const [name, text] of Object.entries(cuts)) add(name, "#/chat", { "POST /v1/private/chat": stream(text) }, { act: askQuestion, cut: true });
  return out;
}

// ---- rendering ------------------------------------------------------------------------------------
const snapshot = (e) => {
  if (typeof e === "string") return e;
  const copy = new e.constructor(e.tag);
  copy.attrs = { ...e.attrs };
  copy.children = e.children.map(snapshot);
  return copy;
};

async function render(createShell, sc, tamper, requests) {
  const doc = fakeDocument();
  const table = {
    "GET /v1/auth/me": sc.signedIn === false ? fail(401, "unauthenticated") : json({ user_id: "u1" }),
    "GET /v1/documents": json({ documents: [summary] }),
    ...sc.routes,
  };
  globalThis.document = doc;
  globalThis.fetch = async (url, init) => {
    const req = { method: init.method, url: String(url), headers: new Headers(init.headers) };
    const reply = table[`${req.method} ${req.url.split("?")[0]}`];
    if (!reply) throw new Error(`fixture "${sc.name}": unscripted ${req.method} ${req.url.split("?")[0]}`);
    tamper.request?.(req);
    requests.push(req);
    return reply();
  };
  const win = { location: { hash: sc.hash }, addEventListener() {}, removeEventListener() {} };
  const shell = createShell({ doc, domDoc: doc, win, later: (fn) => void setImmediate(fn) });
  try {
    await shell.start();
    await flush();
    await sc.act?.(doc.body);
    await flush();
    const body = snapshot(doc.body);
    tamper.tree?.(sc.name, body);
    return { body, hash: win.location.hash };
  } finally {
    shell.show({ name: "not_found" }); // dispose timers
  }
}

const hasClass = (e, name) => String(e.attrs.class ?? "").split(" ").includes(name);
// Text nodes are joined with a space, so a sentence split across nodes still reads as one.
const textFlat = (n) => textOf(n).replace(/\s+/g, " ");

export async function measureViews({ builtDir, tamper = {} }) {
  const load = (file) => import(pathToFileURL(join(builtDir, file)).href);
  const { createShell } = await load("shell.js");
  const { S, FORBIDDEN_WORDING } = await load("strings.js");
  const metrics = Object.fromEntries(VIEW_GATES.map((g) => [g, 0]));
  const checked = Object.fromEntries(VIEW_GATES.map((g) => [g, 0]));
  const violations = [];
  const check = (gate, scenario, ok, detail = "") => {
    checked[gate]++;
    if (ok) return;
    metrics[gate]++;
    violations.push({ gate, scenario, detail });
  };

  const saved = { document: globalThis.document, fetch: globalThis.fetch };
  try {
    for (const sc of scenarios(S)) {
      const requests = [];
      const { body, hash } = await render(createShell, sc, tamper, requests);
      const text = textFlat(body);
      const name = sc.name;
      // A scenario that did not reach its screen would pass every check by showing nothing.
      if (sc.shows && !text.includes(sc.shows)) throw new Error(`fixture "${name}" did not render its screen`);

      if (sc.disclaimer) check("web_disclaimer_missing_count", name, walk(body).some((e) => hasClass(e, "disclaimer") && textFlat(e).includes(DISCLAIMER)));
      if (sc.scan) {
        const { server, page } = sc.scan;
        check("web_scan_notice_missing_count", name, server.length > 0 ? server.every((n) => text.includes(n)) : page.some((n) => text.includes(n)));
      }
      for (const [fieldName, kind, f] of sc.fields ?? []) {
        const card = walk(body).find((e) => e.attrs.id === `field-${fieldName}`);
        const all = card ? walk(card) : [];
        const badges = all.filter((e) => hasClass(e, "badge"));
        check("web_provenance_label_wrong_count", name, badges.length === 1 && hasClass(badges[0], `badge-${kind}`) && textFlat(badges[0]) === S.document.badges[kind], fieldName);
        if (f.read_by === "ocr" && f.confirmation === null) {
          const cardText = card ? textFlat(card) : "";
          const unconfirmed =
            !cardText.includes(S.document.badges.confirmed) &&
            cardText.includes(S.document.ocrNotUsed) &&
            all.some((e) => hasClass(e, "value-unconfirmed")) &&
            (!f.needs_confirmation || cardText.includes(S.document.needsConfirmation));
          check("web_ocr_shown_as_final_count", name, unconfirmed, fieldName);
        }
      }
      if (sc.cut) {
        const leaked = [MESSAGE, QUOTE, DISCLAIMER].some((s) => text.includes(s)) || walk(body).some((e) => hasClass(e, "answer-card"));
        check("web_partial_answer_shown_count", name, !leaked);
      }

      for (const r of requests) {
        if (r.method !== "GET") check("web_csrf_header_missing_count", name, r.headers.get("x-requested-with") === "guidance" && !r.headers.has("x-client"), r.method);
        const where = decodeURIComponent(`${r.url} ${hash}`);
        check("web_token_or_text_in_url_count", name, ![PHONE, CODE, QUESTION, QUOTE].some((s) => where.includes(s)));
      }
      check("web_forbidden_wording_count", name, !FORBIDDEN_WORDING.test(text));
      const a11y = checkPage(body);
      checked.web_a11y_structure_violation_count++;
      metrics.web_a11y_structure_violation_count += a11y.length;
      for (const rule of a11y) violations.push({ gate: "web_a11y_structure_violation_count", scenario: name, detail: rule.split(":")[0] });
    }
  } finally {
    Object.assign(globalThis, saved);
  }
  return { metrics, checked, violations };
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const dist = join(fileURLToPath(new URL("..", import.meta.url)), "dist");
  if (!existsSync(join(dist, "shell.js"))) {
    console.error("dist/ is missing: run `npm run build` first");
    process.exit(1);
  }
  const { metrics, checked, violations } = await measureViews({ builtDir: dist });
  for (const g of VIEW_GATES) console.info(`${g}=${metrics[g]} (${checked[g]} checked)`);
  for (const v of violations) console.error(`${v.gate}: ${v.scenario} ${v.detail}`);
  const out = jsonPath(process.argv);
  if (out) writeReport(out, makeReport("check-views", metrics, checked));
  process.exit(violations.length === 0 ? 0 : 1);
}
