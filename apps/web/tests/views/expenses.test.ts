// Bill entry and result screen (Slice 10, X7). All data is made up.
import assert from "node:assert/strict";
import { test } from "node:test";
import type { ExpenseAssessment, ExpenseCategory, ExpenseLineResult } from "../../src/api/types.js";
import { FORBIDDEN_WORDING, S } from "../../src/strings.js";
import { findAll, headings, textOf } from "../../src/ui/query.js";
import type { VNode } from "../../src/ui/h.js";
import { rupees } from "../../src/views/expenses/format.js";
import { mountExpenses } from "../../src/views/expenses/index.js";
import { FakeApi, buttonNamed, byId, click, fire, flush, hasId, makeCtx, problem } from "./document-helpers.js";

const POST = "POST /v1/private/expense-check";
const doc = (id: string, kind: string, status = "ready") => ({ id, kind, status, created_at: "2026-12-01T10:00:00Z" });
const DOCS = [doc("p1", "policy"), doc("p2", "policy", "processing"), doc("b1", "other"), doc("b2", "claim_form"), doc("o1", "other", "failed")];

const line = (over: Partial<ExpenseLineResult> = {}): ExpenseLineResult => ({
  index: 0, category: "room_rent", amount: "24000.00", days: 3, outcome: "appears_covered_with_limits", reason_codes: [],
  limit_amount: "15000.00", above_limit: "9000.00", copay_percent: null, copay_amount: null,
  texts: ["OUTCOME SENTENCE", "FIGURE SENTENCE"], citation_ids: ["ps1#a"], ...over,
});
const cite = (id: string, over: object = {}) => ({ id, source_type: "user_policy", document_id: "p1", version: null, page: 2, bbox: null, quote: `QUOTE ${id}`, passage_id: "ps1", read_by: "text_layer" as const, ...over });
const result = (over: Partial<ExpenseAssessment> = {}): ExpenseAssessment => ({
  lines: [line()], category_limits: [], bill_notes: [], citations: [cite("ps1#a")], notices: [], disclaimer: "SERVER DISCLAIMER", ...over,
});

async function screen(extra?: (a: FakeApi) => void, docs = DOCS) {
  const api = new FakeApi().on("GET /v1/documents", { documents: docs }).on("GET /v1/documents/p1", { ...doc("p1", "policy"), fields: [] });
  extra?.(api);
  const c = makeCtx(api);
  const handle = mountExpenses(c.ctx);
  await flush();
  return { api, handle, ...c };
}
type Screen = Awaited<ReturnType<typeof screen>>;

const inputs = (v: VNode, prefix: string) => findAll(v, (n) => String(n.attrs?.["id"] ?? "").startsWith(prefix) && (n.tag === "input" || n.tag === "select"));
function setLine(s: Screen, i: number, category: ExpenseCategory, amount: string, days?: string): void {
  const select = inputs(s.view(), "exp-cat-")[i] as VNode;
  const key = String(select.attrs?.["id"]).slice("exp-cat-".length);
  fire(select, "change", { value: category });
  fire(byId(s.view(), `exp-amt-${key}`), "input", { value: amount });
  if (days !== undefined) fire(byId(s.view(), `exp-days-${key}`), "input", { value: days });
}
async function submit(s: Screen): Promise<void> {
  fire(findAll(s.view(), (n) => n.tag === "form")[0] as VNode, "submit");
  await flush();
}
const posted = (s: Screen) => s.api.calls.filter((c) => c.method === "POST");

test("form: says only kinds of expense are checked, one daily rate per line, links to chat, one h1", async () => {
  const s = await screen();
  const t = textOf(s.view());
  assert.ok(t.includes(S.expenses.scope));
  assert.ok(t.includes(S.expenses.oneRate));
  assert.ok(t.includes(S.expenses.notSaved));
  assert.ok(findAll(s.view(), (n) => n.tag === "a" && n.attrs?.["href"] === "#/chat").length === 1);
  assert.deepEqual(headings(s.view()).filter((h) => h.level === 1).map((h) => h.text), [S.expenses.title]);
});

test("form: only ready policies, up to other ready documents, every control labelled", async () => {
  const s = await screen();
  assert.deepEqual(findAll(byId(s.view(), "exp-policy"), (n) => n.tag === "option").map((o) => o.attrs?.["value"]), ["p1"]);
  const boxes = findAll(s.view(), (n) => n.tag === "input" && n.attrs?.["type"] === "checkbox").map((n) => n.attrs?.["value"]);
  assert.deepEqual(boxes, ["b1", "b2"]);
  for (const n of findAll(s.view(), (x) => x.tag === "input" || x.tag === "select")) {
    const id = String(n.attrs?.["id"]);
    assert.equal(findAll(s.view(), (l) => l.tag === "label" && l.attrs?.["for"] === id).length, 1, id);
  }
  assert.equal(findAll(inputs(s.view(), "exp-cat-")[0] as VNode, (n) => n.tag === "option").length, 13, "12 categories and a prompt");
});

test("form: no ready policy says so and has no submit", async () => {
  const s = await screen(undefined, [doc("p2", "policy", "processing")]);
  assert.ok(textOf(s.view()).includes(S.expenses.policyNone));
  assert.equal(findAll(s.view(), (n) => n.tag === "form").length, 0);
});

test("form: warns about unconfirmed policy details", async () => {
  const s = await screen((a) => a.on("GET /v1/documents/p1", { ...doc("p1", "policy"), fields: [{ needs_confirmation: true }] }));
  assert.ok(textOf(s.view()).includes(S.expenses.unconfirmedWarning));
  assert.ok(findAll(s.view(), (n) => n.tag === "a" && n.attrs?.["href"] === "#/documents/p1").length === 1);
});

test("days is asked only for room rent and ICU, and focus stays on the category", async () => {
  const s = await screen();
  assert.equal(inputs(s.view(), "exp-days-").length, 0);
  for (const c of ["room_rent", "icu"] as const) {
    fire(inputs(s.view(), "exp-cat-")[0] as VNode, "change", { value: c });
    assert.equal(inputs(s.view(), "exp-days-").length, 1, c);
    assert.equal(s.state.focused.at(-1), inputs(s.view(), "exp-cat-")[0]?.attrs?.["id"]);
  }
  fire(inputs(s.view(), "exp-cat-")[0] as VNode, "change", { value: "medicines" });
  assert.equal(inputs(s.view(), "exp-days-").length, 0);
});

test("lines can be added up to 30 and removed, keeping what was typed", async () => {
  const s = await screen();
  setLine(s, 0, "medicines", "100");
  click(buttonNamed(s.view(), S.expenses.addLine));
  assert.equal(inputs(s.view(), "exp-cat-").length, 2);
  assert.equal(s.state.focused.at(-1), inputs(s.view(), "exp-cat-")[1]?.attrs?.["id"]);
  assert.equal(inputs(s.view(), "exp-amt-")[0]?.attrs?.["value"], "100");
  click(buttonNamed(s.view(), S.expenses.removeLine(2)));
  assert.equal(inputs(s.view(), "exp-cat-").length, 1);
  assert.equal(inputs(s.view(), "exp-amt-")[0]?.attrs?.["value"], "100");
  for (let i = 1; i < 30; i++) click(buttonNamed(s.view(), S.expenses.addLine));
  assert.equal(inputs(s.view(), "exp-cat-").length, 30);
  assert.throws(() => buttonNamed(s.view(), S.expenses.addLine));
});

test("submit posts ids, an optional date and the lines; amounts are strings; days only where asked", async () => {
  const s = await screen((a) => a.on(POST, result()));
  setLine(s, 0, "room_rent", "24,000", "3");
  click(buttonNamed(s.view(), S.expenses.addLine));
  setLine(s, 1, "medicines", " 1250.5 ");
  fire(byId(s.view(), "exp-admission"), "change", { value: "2026-11-02" });
  fire(findAll(s.view(), (n) => n.attrs?.["value"] === "b1")[0] as VNode, "change", { checked: true });
  await submit(s);
  assert.deepEqual(posted(s)[0]?.opts.json, {
    policy_document_id: "p1", supporting_document_ids: ["b1"], admission_date: "2026-11-02",
    lines: [{ category: "room_rent", amount: "24000", days: 3 }, { category: "medicines", amount: "1250.5" }],
  });
});

test("invalid lines are marked and nothing is sent", async () => {
  for (const [category, amount, days] of [
    ["", "100", undefined], ["medicines", "", undefined], ["medicines", "0", undefined], ["medicines", "-5", undefined],
    ["medicines", "1.234", undefined], ["medicines", "100000000.01", undefined], ["medicines", "abc", undefined],
    ["room_rent", "100", ""], ["room_rent", "100", "0"], ["icu", "100", "366"], ["icu", "100", "1.5"],
  ] as const) {
    const s = await screen();
    setLine(s, 0, category as ExpenseCategory, amount, days);
    await submit(s);
    const label = `${category}/${amount}/${days}`;
    assert.equal(posted(s).length, 0, label);
    assert.equal(s.state.focused.at(-1), "view-alert", label);
    const bad = findAll(s.view(), (n) => n.attrs?.["aria-invalid"] === "true");
    assert.equal(bad.length, 1, label);
    assert.ok(hasId(s.view(), String(bad[0]?.attrs?.["aria-describedby"])), label);
  }
});

test("more than 3 other documents is refused on the page", async () => {
  const s = await screen(undefined, [doc("p1", "policy"), ...["a", "b", "c", "d"].map((id) => doc(id, "other"))]);
  setLine(s, 0, "medicines", "10");
  for (const n of findAll(s.view(), (x) => x.attrs?.["type"] === "checkbox")) fire(n, "change", { checked: true });
  await submit(s);
  assert.equal(posted(s).length, 0);
  assert.ok(textOf(s.view()).includes(S.expenses.supportingTooMany));
});

async function checked(res: ExpenseAssessment, extra?: (a: FakeApi) => void) {
  const s = await screen((a) => {
    a.on(POST, res);
    extra?.(a);
  });
  setLine(s, 0, "room_rent", "24000", "3");
  await submit(s);
  return s;
}

test("result: server sentences, quote with page, disclaimer, scope, chat link; focus on the heading", async () => {
  const s = await checked(result({ notices: ["SERVER NOTICE"] }));
  const t = textOf(s.view());
  for (const x of ["OUTCOME SENTENCE", "FIGURE SENTENCE", "QUOTE ps1#a", "page 2", "SERVER NOTICE", "SERVER DISCLAIMER", S.expenses.scope, S.expenses.categories.room_rent, "₹24,000", S.expenses.days(3)]) assert.ok(t.includes(x), x);
  assert.ok(findAll(s.view(), (n) => n.tag === "a" && n.attrs?.["href"] === "#/chat").length === 1);
  assert.equal(findAll(s.view(), (n) => n.tag === "form").length, 0);
  assert.equal(s.state.focused.at(-1), "view-heading");
  assert.equal(findAll(s.view(), (n) => String(n.attrs?.["href"] ?? "").startsWith("#/documents/")).length, 0, "leaving would lose the bill");
});

test("result: the page adds no total and no forbidden wording of its own", async () => {
  const s = await checked(result({ lines: [line(), line({ index: 1, category: "medicines", amount: "500.00", days: null, outcome: "cannot_determine", limit_amount: null, above_limit: null, citation_ids: [] })] }));
  const t = textOf(s.view());
  assert.ok(!t.includes("24,500"));
  assert.equal(FORBIDDEN_WORDING.exec(t), null);
});

test("result: a category limit's quote sits on that category's first line only; bill notes are quoted", async () => {
  const lines = [0, 1].map((index) => line({ index, category: "medicines", days: null, limit_amount: null, above_limit: null, citation_ids: [], texts: [`T${index}`] }));
  const s = await checked(result({
    lines,
    category_limits: [{ category: "medicines", total: "48000.00", limit_amount: "40000.00", above_limit: "8000.00", citation_ids: ["cap"] }],
    bill_notes: [{ code: "deductible", text: "NOTE TEXT", citation_ids: ["ded"] }],
    citations: [cite("cap"), cite("ded")],
  }));
  const [first, second] = findAll(s.view(), (n) => n.attrs?.["class"] === "expense-line");
  assert.ok(textOf(first as VNode).includes("QUOTE cap"));
  assert.ok(!textOf(second as VNode).includes("QUOTE cap"));
  const t = textOf(s.view());
  assert.ok(t.includes("NOTE TEXT") && t.includes("QUOTE ded"));
  const ids = findAll(s.view(), (n) => n.attrs?.["id"] !== undefined).map((n) => n.attrs?.["id"]);
  assert.equal(new Set(ids).size, ids.length, "unique ids");
});

test("result: a scanned quote is labelled, a regulation quote shows its publisher", async () => {
  const s = await checked(result({
    lines: [line({ citation_ids: ["ps1#a", "reg"] })],
    citations: [cite("ps1#a", { read_by: "ocr" }), cite("reg", { source_type: "regulation", document_id: "lib1", publisher: "FIXTURE PUBLISHER", effective_from: "2025-01-01" })],
  }));
  const t = textOf(s.view());
  assert.ok(t.includes(S.chat.ocrQuote));
  assert.ok(t.includes("FIXTURE PUBLISHER"));
});

test("result: show in page text loads the page and highlights the quote", async () => {
  const s = await checked(result(), (a) => a.on("GET /v1/documents/p1/pages/2", { page: 2, text: "before QUOTE ps1#a after", text_source: "text_layer", quality: "good" }));
  click(buttonNamed(s.view(), S.chat.showInPage));
  await flush();
  assert.equal(findAll(s.view(), (n) => n.tag === "mark").length, 1);
  click(buttonNamed(s.view(), S.chat.hidePage));
  assert.equal(findAll(s.view(), (n) => n.tag === "mark").length, 0);
});

test("changing the lines returns to the form with what was typed", async () => {
  const s = await checked(result());
  click(buttonNamed(s.view(), S.expenses.edit));
  assert.equal(inputs(s.view(), "exp-amt-")[0]?.attrs?.["value"], "24000");
  assert.equal(inputs(s.view(), "exp-days-")[0]?.attrs?.["value"], "3");
  assert.ok(!textOf(s.view()).includes("OUTCOME SENTENCE"));
});

test("errors keep the form and show no result; no double submit", async () => {
  for (const [err, shown] of [
    [problem(503, "assessment_failed"), S.errors.server],
    [problem(409, "policy_required", "SERVER REFUSAL"), "SERVER REFUSAL"],
    [problem(503, "gateway_busy", "SERVER BUSY"), "SERVER BUSY"],
  ] as const) {
    const s = await screen((a) => a.on(POST, err));
    setLine(s, 0, "medicines", "10");
    const form = findAll(s.view(), (n) => n.tag === "form")[0] as VNode;
    fire(form, "submit");
    fire(form, "submit");
    await flush();
    assert.equal(posted(s).length, 1);
    assert.ok(textOf(s.view()).includes(shown), shown);
    assert.equal(s.state.focused.at(-1), "view-alert");
    assert.equal(inputs(s.view(), "exp-amt-")[0]?.attrs?.["value"], "10");
  }
});

test("a disposed screen ignores a late reply", async () => {
  let release: (v: unknown) => void = () => undefined;
  const s = await screen((a) => a.on(POST, () => new Promise((r) => (release = r))));
  setLine(s, 0, "medicines", "10");
  await submit(s);
  assert.ok(textOf(s.view()).includes(S.expenses.checking));
  s.handle.dispose();
  const before = s.state.updates;
  release(result());
  await flush();
  assert.equal(s.state.updates, before);
});

test("rupees: Indian grouping, paise only when there are any, no float rounding", () => {
  assert.equal(rupees("24000.00"), "₹24,000");
  assert.equal(rupees("123456.5"), "₹1,23,456.50");
  assert.equal(rupees("100000000"), "₹10,00,00,000");
  assert.equal(rupees("999.99"), "₹999.99");
});
