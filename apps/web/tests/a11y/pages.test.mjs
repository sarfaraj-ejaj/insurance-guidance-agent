// Every screen of the built app, driven through the real shell with a scripted fetch, checked for
// accessibility structure and forbidden wording. All data is made up.
import assert from "node:assert/strict";
import { test } from "node:test";
import { checkPage } from "../../tools/check-a11y.mjs";
import { fakeDocument, textOf, walk } from "./fake-dom.mjs";

const built = "../../.test-build/src";
const { createShell } = await import(`${built}/shell.js`);
const { FORBIDDEN_WORDING } = await import(`${built}/strings.js`);

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const fail = (status, code) => new Response(JSON.stringify({ type: `urn:guidance:error:${code}`, detail: "Fixture detail.", request_id: "req_1" }), { status, headers: { "content-type": "application/problem+json" } });
const flush = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r)); };

const ME = { user_id: "u1" };
const summary = { id: "d1", kind: "policy", status: "ready", created_at: "2026-12-01T10:00:00Z" };
const field = (over) => ({ name: "sum_insured", value: "100", page: 1, quote: "q", read_value: "100", read_by: "text_layer", confidence: 0.9, bbox: null, confirmation: null, version: 0, usable_value: "100", needs_confirmation: false, source_label: "Page 1", ...over });
const detail = { ...summary, status: "ready", content_type: "application/pdf", size_bytes: 10, page_count: 1, error_code: null, pages: [{ page: 1, text_source: "ocr", quality: "poor", reasons: ["blurred"] }], fields: [field({ name: "policy_number", read_by: "ocr", needs_confirmation: true }), field({}), field({ name: "insured_name", read_value: null, value: null, usable_value: null })] };
const answer = { behaviour: "answer", message: "Fixture message.", disclaimer: "Fixture disclaimer.", request_id: "req_1", notices: ["Fixture scan notice."], scan_notice: true, answer: { answer_id: "a", question_id: "q", outcome: "appears_covered", support: "well_supported", claims: [], missing: ["m"], assumptions: ["a"], next_steps: ["n"], disclaimer: "d", generated_at: "2026-12-01T00:00:00Z", citations: [{ id: "c1", source_type: "user_policy", document_id: "d1", version: null, page: 1, bbox: null, quote: "Fixture quote.", passage_id: null, read_by: "ocr" }] } };
const item = { id: "it1", item_code: "claim_form", category: "document", found: false, label: "Claim form", detail: "Fill it in.", basis: null, citation: { source: "your_document", document_id: "d1", page: 1, quote: "Fixture quote.", passage_id: null, version: null, read_by: "ocr" }, due_date: "2026-12-30", due_basis: "policy", conflict: true, state: "todo" };
const kase = { id: "c1", status: "ready", progress: null, message: null, claim_type: "cashless", policy_document_id: "d1", admission_date: null, discharge_date: null, event_date: null, generated_at: "2026-12-01T00:00:00Z", newer_documents_since: 1, headings: { document: "Papers" }, items: [item], notices: ["Fixture notice."], checklist_note: "Fixture checklist note.", tick_note: "Fixture tick note.", disclaimer: "Fixture disclaimer." };

const expense = { lines: [{ index: 0, category: "medicines", amount: "100.00", days: null, outcome: "cannot_determine", reason_codes: [], limit_amount: null, above_limit: null, copay_percent: null, copay_amount: null, texts: ["Fixture line sentence."], citation_ids: ["c1"] }], category_limits: [], bill_notes: [{ code: "deductible", text: "Fixture bill note.", citation_ids: ["c1"] }], citations: answer.answer.citations, notices: ["Fixture scan notice."], disclaimer: "Fixture disclaimer." };

/** Render `hash` with the scripted routes ("METHOD /path" -> Response factory); returns the body tree. */
async function open(hash, routes = {}, { signedIn = true, act } = {}) {
  const doc = fakeDocument();
  const table = { "GET /v1/auth/me": () => (signedIn ? json(ME) : fail(401, "unauthenticated")), "GET /v1/documents": () => json({ documents: [summary] }), ...routes };
  globalThis.document = doc;
  globalThis.fetch = async (url, init) => {
    const key = `${init.method} ${url.split("?")[0]}`;
    assert.ok(table[key], `unscripted request ${key}`);
    return table[key]();
  };
  const win = { location: { hash }, addEventListener() {}, removeEventListener() {} };
  const shell = createShell({ doc, domDoc: doc, win, later: (fn) => void setImmediate(fn) });
  await shell.start();
  await flush();
  if (act) await act(doc.body);
  await flush();
  const snapshot = structuredClone(strip(doc.body));
  shell.show({ name: "not_found" }); // dispose timers
  return snapshot;
}
const strip = (e) => (typeof e === "string" ? e : { tag: e.tag, attrs: { ...e.attrs }, children: e.children.map(strip) });
const first = (body, tag) => walk(body).find((e) => e.tag === tag);
const submit = async (body) => { await first(body, "form").on.submit({ preventDefault() {} }); await flush(); };
const type = (body, tag, value) => first(body, tag).on.input({ target: { value } });
const ask = async (body) => { type(body, "textarea", "Fixture question"); await submit(body); };
const signInStep2 = async (body) => { type(body, "input", "9999000001"); await submit(body); };

const billLine = async (body) => {
  await walk(body).find((e) => e.attrs.id === "exp-cat-1").on.change({ target: { value: "room_rent" } });
  await flush();
};
const checkBill = async (body) => {
  await billLine(body);
  await walk(body).find((e) => e.attrs.id === "exp-amt-1").on.input({ target: { value: "100" } });
  await walk(body).find((e) => e.attrs.id === "exp-days-1").on.input({ target: { value: "2" } });
  await submit(body);
};

const scenarios = [
  ["bill form", "#/expenses", { "GET /v1/documents/d1": () => json(detail) }, { act: billLine }, "Number of days"],
  ["bill form invalid", "#/expenses", { "GET /v1/documents/d1": () => json(detail) }, { act: async (b) => { await billLine(b); await submit(b); } }, "check the marked fields"],
  ["bill result", "#/expenses", { "GET /v1/documents/d1": () => json(detail), "POST /v1/private/expense-check": () => json(expense) }, { act: checkBill }, "Fixture bill note."],
  ["home idle", "#/", {}, { signedIn: false }, "Ask"],
  ["home answer", "#/", { "POST /v1/chat": () => json({ ...answer, answer: null }) }, { signedIn: false, act: ask }, "Fixture message."],
  ["home busy", "#/", { "POST /v1/chat": () => fail(503, "gateway_busy") }, { signedIn: false, act: ask }, "Fixture detail."],
  ["login phone", "#/login", {}, { signedIn: false }, "Mobile number"],
  ["login code and consent", "#/login", { "POST /v1/auth/otp/request": () => json({ status: "accepted", retry_after: 30 }, 202), "GET /v1/auth/consent": () => json({ version: "v1", text_ref: "r" }) }, { signedIn: false, act: signInStep2 }, "6-digit code"],
  ["account", "#/account", {}, {}, "Delete my account"],
  ["documents list", "#/documents", { "GET /v1/documents": () => json({ documents: [summary, { ...summary, id: "d2", status: "failed" }] }), "GET /v1/documents/d2": () => json({ ...detail, id: "d2", status: "failed" }) }, {}, "Delete"],
  ["documents empty", "#/documents", { "GET /v1/documents": () => json({ documents: [] }) }, {}, "not added any documents"],
  ["documents load error", "#/documents", { "GET /v1/documents": () => fail(500, "internal_error") }, {}, "Something went wrong"],
  ["document fields", "#/documents/d1", { "GET /v1/documents/d1": () => json(detail) }, {}, "Policy number"],
  ["document unreadable", "#/documents/d1", { "GET /v1/documents/d1": () => json({ ...detail, status: "needs_review", fields: [] }) }, {}, "Read again"],
  ["document editor", "#/documents/d1", { "GET /v1/documents/d1": () => json(detail) }, { act: async (b) => walk(b).find((e) => e.tag === "button" && textOf(e) === "Change it").on.click({}) }, "Correct value"],
  ["chat idle", "#/chat", {}, {}, "Your question"],
  ["chat answer", "#/chat", { "POST /v1/private/chat": () => json(answer) }, { act: ask }, "Fixture scan notice."],
  ["chat error", "#/chat", { "POST /v1/private/chat": () => fail(504, "request_timeout") }, { act: ask }, "Fixture detail."],
  ["claims list", "#/claims", { "GET /v1/private/claims": () => json({ cases: [{ id: "c1", status: "ready", claim_type: "cashless", generated_at: "2026-12-01T00:00:00Z", counts: { total: 2, done: 1 }, disclaimer: "d" }], disclaimer: "Fixture disclaimer." }) }, {}, "Start a new checklist"],
  ["claim new", "#/claims/new", { "GET /v1/documents/d1": () => json(detail) }, {}, "Build my checklist"],
  ["claim ready", "#/claims/c1", { "GET /v1/private/claims/c1": () => json(kase) }, {}, "Claim form"],
  ["claim generating", "#/claims/c1", { "GET /v1/private/claims/c1": () => json({ ...kase, status: "generating", progress: { done: 1, total: 2 }, items: [] }) }, {}, "Step 1 of 2"],
  ["claim failed", "#/claims/c1", { "GET /v1/private/claims/c1": () => json({ ...kase, status: "failed", message: "Fixture failure.", items: [] }) }, {}, "could not be built"],
  ["not found", "#/nowhere", {}, {}, "does not exist"],
];

for (const [name, hash, routes, opts, expected] of scenarios) {
  test(`${name}: structure and wording`, async () => {
    const body = await open(hash, routes, opts);
    const text = textOf(body);
    assert.ok(text.includes(expected), `the screen did not render "${expected}"`);
    assert.deepEqual(checkPage(body), []);
    assert.equal(FORBIDDEN_WORDING.exec(text)?.[0], undefined);
  });
}
