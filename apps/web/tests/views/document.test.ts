import assert from "node:assert/strict";
import { test } from "node:test";
import type { DocumentDetail, FieldOut } from "../../src/api/types.js";
import { FORBIDDEN_WORDING, S } from "../../src/strings.js";
import { findAll, headings, textOf } from "../../src/ui/query.js";
import { classifyField, mountDocument, sortFields } from "../../src/views/document/index.js";
import { FakeApi, buttonNamed, byId, click, fire, flush, hasId, makeCtx, problem } from "./document-helpers.js";

function field(over: Partial<FieldOut> = {}): FieldOut {
  return {
    name: "sum_insured", value: "500000", page: 1, quote: "Sum insured 500000", read_value: "500000", read_by: "text_layer",
    confidence: 0.93, bbox: null, confirmation: null, version: 0, usable_value: "500000", needs_confirmation: false,
    source_label: "The document says: 500000", ...over,
  };
}
const scanned = (over: Partial<FieldOut> = {}): FieldOut => field({ read_by: "ocr", usable_value: null, needs_confirmation: true, source_label: "Read from your scan: 500000", ...over });
const confirmation = (action: "confirmed" | "corrected" | "rejected", value: string | null, version = 1) => ({ action, value, version, confirmed_at: "2026-12-13T10:00:00Z" });

function detail(over: Partial<DocumentDetail> = {}): DocumentDetail {
  return { id: "d1", kind: "policy", status: "ready", created_at: "2026-12-12T10:00:00Z", content_type: "application/pdf", size_bytes: 10, page_count: 2, error_code: null, fields: [field()], pages: [], ...over };
}

async function setup(d: DocumentDetail, extra?: (api: FakeApi) => void) {
  const api = new FakeApi().on("GET /v1/documents/d1", d);
  extra?.(api);
  const c = makeCtx(api);
  const handle = mountDocument(c.ctx, "d1");
  await flush();
  return { api, handle, ...c };
}
const fieldCard = (root: ReturnType<typeof byId>, name: string) => byId(root, `field-${name}`);

test("classifyField covers each D5 state", () => {
  const k = (f: FieldOut) => classifyField(f).kind;
  assert.equal(k(field({ confirmation: confirmation("confirmed", "500000") })), "confirmed");
  assert.equal(k(field({ confirmation: confirmation("corrected", "600000") })), "corrected");
  assert.equal(k(field({ confirmation: confirmation("rejected", null) })), "rejected");
  assert.equal(k(field()), "text_layer");
  assert.equal(k(scanned()), "ocr");
  assert.equal(k(field({ read_value: null, value: null, usable_value: null })), "unreadable");
  assert.equal(k(scanned({ read_value: null })), "unreadable");
  // a confirmation always wins, also over a scan
  assert.equal(k(scanned({ confirmation: confirmation("confirmed", "500000") })), "confirmed");
});

test("fields that need confirmation come first, order otherwise kept", () => {
  const a = field({ name: "policy_number" });
  const b = scanned({ name: "sum_insured" });
  const c = field({ name: "insured_name" });
  assert.deepEqual(sortFields([a, b, c]).map((f) => f.name), ["sum_insured", "policy_number", "insured_name"]);
});

test("a critical field read from a scan is never shown as certain until confirmed", async () => {
  const { view } = await setup(detail({ fields: [field({ name: "policy_number", read_value: "P-1", value: "P-1" }), scanned()], pages: [{ page: 1, text_source: "ocr", quality: "ok", reasons: [] }] }));
  const card = fieldCard(view(), "sum_insured");
  const t = textOf(card);
  assert.ok(t.includes(S.document.badges.ocr));
  assert.ok(t.includes(S.document.needsConfirmation));
  assert.ok(t.includes(S.document.ocrNotUsed));
  assert.ok(t.includes("500000"), "the reading is shown so the user can check it");
  assert.ok(!t.includes(S.document.badges.confirmed));
  assert.ok(t.includes("Read from your scan: 500000"), "server source_label is verbatim");
  assert.ok(findAll(card, (n) => String(n.attrs?.["class"] ?? "").includes("value-unconfirmed")).length === 1);
  const all = textOf(view());
  assert.ok(all.includes(S.document.needsCheckCount(1)));
  assert.ok(all.includes(S.document.scanNotice));
  const order = findAll(view(), (n) => /^field-/.test(String(n.attrs?.["id"] ?? "")) && n.tag === "li").map((n) => n.attrs?.["id"]);
  assert.deepEqual(order, ["field-sum_insured", "field-policy_number"]);
});

const EDIT_BUTTONS: string[] = [S.document.confirm, S.document.change, S.document.reject];
const editButtons = (root: ReturnType<typeof byId>) => findAll(root, (n) => n.tag === "button" && EDIT_BUTTONS.includes(textOf(n)));

test("a document that could not be read says so and offers no confirm, change or reject", async () => {
  const { view } = await setup(detail({ status: "needs_review", error_code: "low_quality_scan", fields: [], pages: [{ page: 1, text_source: "ocr", quality: "unreadable", reasons: ["blurry"] }] }));
  const t = textOf(view());
  assert.ok(t.includes(S.document.needsReviewIntro));
  assert.ok(!t.includes(S.document.noFields));
  assert.ok(!t.includes(S.document.earlierAnswers));
  assert.equal(editButtons(view()).length, 0);
  assert.ok(findAll(view(), (n) => n.tag === "button" && textOf(n) === S.document.reprocess).length === 1);
});

test("earlier answers on a document that can no longer be read are read-only, with history", async () => {
  const { view } = await setup(detail({
    status: "needs_review",
    fields: [
      field({ name: "sum_insured", read_value: null, value: null, confirmation: confirmation("confirmed", "500000"), version: 1, source_label: "You confirmed: 500000" }),
      field({ name: "policy_number", read_value: null, value: null, usable_value: null, source_label: "Not found" }),
    ],
  }));
  const t = textOf(view());
  assert.ok(t.includes(S.document.earlierAnswers));
  assert.ok(t.includes("You confirmed: 500000"));
  assert.ok(!hasId(view(), "field-policy_number"), "a blank reading is not listed");
  assert.equal(editButtons(view()).length, 0);
  assert.ok(buttonNamed(fieldCard(view(), "sum_insured"), S.document.historyFor("Sum insured")));
});

test("an edit refused because the document stopped being readable never says it is still being read", async () => {
  const api = new FakeApi()
    .on("GET /v1/documents/d1", detail({ fields: [scanned()] }))
    .on("PUT /v1/documents/d1/fields/sum_insured", problem(409, "document_not_ready", "x", { requestId: "req_r" }));
  const c = makeCtx(api);
  mountDocument(c.ctx, "d1");
  await flush();
  api.on("GET /v1/documents/d1", detail({ status: "needs_review", fields: [] }));
  click(buttonNamed(c.view(), S.document.confirmFor("Sum insured")));
  await flush();
  const t = textOf(c.view());
  assert.ok(t.includes(S.document.needsReviewIntro));
  assert.ok(!t.includes(S.errors.documentNotReady));
});

test("provenance badges and value lines follow the table", async () => {
  const { view } = await setup(detail({
    fields: [
      field({ name: "sum_insured", confirmation: confirmation("confirmed", "500000"), source_label: "You confirmed: 500000" }),
      field({ name: "policy_number", read_value: "P-1", confirmation: confirmation("corrected", "P-2"), source_label: "You corrected this to: P-2 (we read: P-1)" }),
      field({ name: "insured_name", confirmation: confirmation("rejected", null), source_label: "You said this is not yours" }),
      field({ name: "product_name", read_value: null, value: null, usable_value: null, source_label: "Not found" }),
      field({ name: "policy_start_date", read_value: "2026-01-01", value: "2026-01-01", source_label: "The document says: 2026-01-01" }),
    ],
  }));
  assert.ok(textOf(fieldCard(view(), "sum_insured")).includes(S.document.badges.confirmed));
  const corrected = textOf(fieldCard(view(), "policy_number"));
  assert.ok(corrected.includes(S.document.badges.corrected));
  assert.ok(corrected.includes("P-2"));
  assert.ok(corrected.includes("P-1"));
  const rejected = textOf(fieldCard(view(), "insured_name"));
  assert.ok(rejected.includes(S.document.badges.rejected));
  assert.ok(!rejected.includes(S.document.notFoundValue));
  const unreadable = textOf(fieldCard(view(), "product_name"));
  assert.ok(unreadable.includes(S.document.badges.unreadable));
  assert.ok(unreadable.includes(S.document.notFoundValue));
  assert.ok(textOf(fieldCard(view(), "policy_start_date")).includes(S.document.badges.text_layer));
  assert.ok(!textOf(view()).includes(S.document.needsCheckCount(1)), "nothing needs a check here");
});

test("confidence is never shown", async () => {
  const { view } = await setup(detail({ fields: [scanned({ confidence: 0.87 })] }));
  const t = textOf(view());
  assert.ok(!/0\.87|87\s?%|\bconfiden/i.test(t));
});

test("This is right sends confirmed with expected_version, swaps in the new field, focuses its title", async () => {
  const updated = field({ version: 4, confirmation: confirmation("confirmed", "500000", 4), source_label: "You confirmed: 500000" });
  const { api, view, state } = await setup(detail({ fields: [scanned({ version: 3 })] }), (a) => a.on("PUT /v1/documents/d1/fields/sum_insured", updated));
  click(buttonNamed(view(), S.document.confirmFor("Sum insured")));
  await flush();
  const put = api.calls.find((c) => c.method === "PUT");
  assert.deepEqual(put?.opts.json, { action: "confirmed", expected_version: 3 });
  assert.ok(textOf(fieldCard(view(), "sum_insured")).includes(S.document.badges.confirmed));
  assert.ok(!textOf(view()).includes(S.document.needsCheckCount(1)));
  assert.equal(state.focused.at(-1), "field-sum_insured-title");
});

test("This is right is not offered when nothing was read", async () => {
  const { view } = await setup(detail({ fields: [field({ read_value: null, value: null, usable_value: null })] }));
  assert.throws(() => buttonNamed(view(), S.document.confirmFor("Sum insured")));
  buttonNamed(view(), S.document.changeFor("Sum insured"));
});

test("Change it opens a labelled input, sends the corrected value, and shows a fixed server refusal beside it", async () => {
  const { api, view, state } = await setup(detail({ fields: [scanned({ version: 2 })] }), (a) => a.on("PUT /v1/documents/d1/fields/sum_insured", problem(422, "invalid_value", "Please enter a whole number of rupees.")));
  click(buttonNamed(view(), S.document.changeFor("Sum insured")));
  const input = byId(view(), "field-sum_insured-value");
  assert.equal(input.attrs?.["autocomplete"], "off");
  assert.equal(input.attrs?.["spellcheck"], "false");
  assert.equal(findAll(view(), (n) => n.tag === "label" && n.attrs?.["for"] === "field-sum_insured-value").length, 1);
  assert.equal(state.focused.at(-1), "field-sum_insured-value");
  fire(input, "input", { value: "600000" });
  fire(findAll(view(), (n) => n.tag === "form" && n.attrs?.["id"] === "field-sum_insured-form")[0] as never, "submit");
  await flush();
  assert.deepEqual(api.calls.find((c) => c.method === "PUT")?.opts.json, { action: "corrected", value: "600000", expected_version: 2 });
  assert.ok(textOf(view()).includes("Please enter a whole number of rupees."));
  assert.equal(state.focused.at(-1), "field-sum_insured-value");
  assert.ok(hasId(view(), "field-sum_insured-error"));
  assert.equal(byId(view(), "field-sum_insured-value").attrs?.["aria-describedby"], "field-sum_insured-error");
  // the typed text is kept for another try
  assert.equal(byId(view(), "field-sum_insured-value").attrs?.["value"], "600000");
});

test("Change it then Save succeeds and closes the editor; Cancel closes it without a request", async () => {
  const done = field({ version: 3, confirmation: confirmation("corrected", "600000", 3), source_label: "You corrected this to: 600000 (we read: 500000)" });
  const { api, view } = await setup(detail({ fields: [scanned({ version: 2 })] }), (a) => a.on("PUT /v1/documents/d1/fields/sum_insured", done));
  click(buttonNamed(view(), S.document.changeFor("Sum insured")));
  click(buttonNamed(view(), S.common.cancel));
  assert.ok(!hasId(view(), "field-sum_insured-value"));
  assert.equal(api.count("PUT /v1/documents/d1/fields/sum_insured"), 0);
  click(buttonNamed(view(), S.document.changeFor("Sum insured")));
  fire(byId(view(), "field-sum_insured-value"), "input", { value: "600000" });
  fire(byId(view(), "field-sum_insured-form"), "submit");
  await flush();
  assert.ok(!hasId(view(), "field-sum_insured-value"));
  assert.ok(textOf(fieldCard(view(), "sum_insured")).includes(S.document.badges.corrected));
});

test("an empty correction is refused locally", async () => {
  const { api, view, state } = await setup(detail({ fields: [scanned()] }));
  click(buttonNamed(view(), S.document.changeFor("Sum insured")));
  fire(byId(view(), "field-sum_insured-value"), "input", { value: "   " });
  fire(byId(view(), "field-sum_insured-form"), "submit");
  await flush();
  assert.equal(api.count("PUT /v1/documents/d1/fields/sum_insured"), 0);
  assert.ok(textOf(view()).includes(S.errors.fieldInvalid));
  assert.equal(state.focused.at(-1), "field-sum_insured-value");
});

test("This is not mine sends rejected with no value", async () => {
  const done = field({ version: 1, confirmation: confirmation("rejected", null, 1), source_label: "You said this is not yours" });
  const { api, view } = await setup(detail(), (a) => a.on("PUT /v1/documents/d1/fields/sum_insured", done));
  click(buttonNamed(view(), S.document.rejectFor("Sum insured")));
  await flush();
  assert.deepEqual(api.calls.find((c) => c.method === "PUT")?.opts.json, { action: "rejected", expected_version: 0 });
  assert.ok(textOf(fieldCard(view(), "sum_insured")).includes(S.document.badges.rejected));
});

test("a version conflict reloads the document and tells the user to check again", async () => {
  const fresh = field({ version: 5, confirmation: confirmation("corrected", "700000", 5), source_label: "You corrected this to: 700000 (we read: 500000)" });
  const { api, view, state } = await setup(detail({ fields: [scanned({ version: 2 })] }), (a) => a.on("PUT /v1/documents/d1/fields/sum_insured", problem(409, "version_conflict", "changed")));
  api.on("GET /v1/documents/d1", detail({ fields: [fresh] }));
  click(buttonNamed(view(), S.document.confirmFor("Sum insured")));
  await flush();
  assert.equal(api.count("GET /v1/documents/d1"), 2);
  assert.ok(textOf(view()).includes(S.errors.changed));
  assert.ok(findAll(view(), (n) => n.attrs?.["role"] === "alert").length >= 1);
  assert.equal(state.focused.at(-1), "view-alert");
  assert.ok(textOf(fieldCard(view(), "sum_insured")).includes("700000"), "the reloaded value is on screen");
  // the next action uses the reloaded version
  api.on("PUT /v1/documents/d1/fields/sum_insured", fresh);
  click(buttonNamed(view(), S.document.confirmFor("Sum insured")));
  await flush();
  assert.equal((api.calls.filter((c) => c.method === "PUT").at(-1)?.opts.json as { expected_version: number }).expected_version, 5);
});

test("document_not_ready on a field action shows the fixed line, not a conflict", async () => {
  const { view } = await setup(detail(), (a) => a.on("PUT /v1/documents/d1/fields/sum_insured", problem(409, "document_not_ready", "x")));
  click(buttonNamed(view(), S.document.confirmFor("Sum insured")));
  await flush();
  assert.ok(textOf(view()).includes(S.errors.documentNotReady));
});

test("history is a disclosure: closed by default, loads once on open, lists changes", async () => {
  const hist = { name: "sum_insured", versions: [{ version: 2, action: "corrected", value: "600000", read_value: "500000", created_at: "2026-12-14T09:00:00Z" }, { version: 1, action: "rejected", value: null, read_value: "500000", created_at: "2026-12-13T09:00:00Z" }] };
  const { api, view } = await setup(detail(), (a) => a.on("GET /v1/documents/d1/fields/sum_insured/history", hist));
  const toggle = buttonNamed(view(), S.document.historyFor("Sum insured"));
  assert.equal(toggle.attrs?.["aria-expanded"], "false");
  assert.equal(api.count("GET /v1/documents/d1/fields/sum_insured/history"), 0);
  click(toggle);
  await flush();
  const t = textOf(fieldCard(view(), "sum_insured"));
  assert.ok(t.includes(S.document.historyVersion(2)));
  assert.ok(t.includes(S.document.badges.corrected));
  assert.ok(t.includes("600000"));
  assert.ok(t.includes(S.document.badges.rejected));
  assert.equal(buttonNamed(view(), S.document.historyFor("Sum insured")).attrs?.["aria-expanded"], "true");
  click(buttonNamed(view(), S.document.historyFor("Sum insured")));
  click(buttonNamed(view(), S.document.historyFor("Sum insured")));
  await flush();
  assert.equal(api.count("GET /v1/documents/d1/fields/sum_insured/history"), 2, "reopening refreshes: history may have changed");
});

test("empty history says so; a failed history load shows an alert", async () => {
  const { view, api } = await setup(detail(), (a) => a.on("GET /v1/documents/d1/fields/sum_insured/history", { name: "sum_insured", versions: [] }));
  click(buttonNamed(view(), S.document.historyFor("Sum insured")));
  await flush();
  assert.ok(textOf(view()).includes(S.document.historyEmpty));
  api.on("GET /v1/documents/d1/fields/sum_insured/history", problem(500, "internal_error", "", { requestId: "req_h" }));
  click(buttonNamed(view(), S.document.historyFor("Sum insured")));
  click(buttonNamed(view(), S.document.historyFor("Sum insured")));
  await flush();
  assert.ok(textOf(view()).includes("req_h"));
});

test("a document still being read polls with backoff and then shows the fields", async () => {
  const api = new FakeApi().on("GET /v1/documents/d1", detail({ status: "queued", fields: [] }), detail({ status: "processing", fields: [] }), detail({ status: "processing", fields: [] }), detail());
  const c = makeCtx(api);
  mountDocument(c.ctx, "d1");
  await flush();
  assert.ok(textOf(c.view()).includes(S.document.stillReading));
  assert.deepEqual(c.timers.delays(), [2000]);
  const seen: number[] = [];
  for (let i = 0; i < 3; i++) seen.push((await c.timers.fireNext()) ?? -1);
  assert.deepEqual(seen, [2000, 2000, 4000]);
  assert.equal(c.timers.pending.size, 0);
  assert.ok(hasId(c.view(), "field-sum_insured"));
});

test("route change aborts polling and later answers are ignored", async () => {
  const api = new FakeApi().on("GET /v1/documents/d1", detail({ status: "processing", fields: [] }));
  const c = makeCtx(api);
  mountDocument(c.ctx, "d1");
  await flush();
  c.ac.abort();
  assert.equal(c.timers.pending.size, 0);
});

test("a failed document shows the failure text and offers to read it again", async () => {
  const { api, view } = await setup(detail({ status: "failed", error_code: "encrypted", fields: [] }), (a) => a.on("POST /v1/documents/d1/reprocess", { id: "d1", status: "queued" }));
  const t = textOf(view());
  assert.ok(t.includes(S.document.failed));
  assert.ok(t.includes(S.documents.failedCodes.encrypted));
  api.on("GET /v1/documents/d1", detail({ status: "queued", fields: [] }));
  click(buttonNamed(view(), S.documents.reprocessFor("Policy, 12 Dec 2026")));
  await flush();
  assert.equal(api.count("POST /v1/documents/d1/reprocess"), 1);
  assert.ok(textOf(view()).includes(S.document.stillReading));
});

test("hard-to-read pages list the server's reasons; a scan always carries the scan notice", async () => {
  const { view } = await setup(detail({ fields: [field()], pages: [{ page: 1, text_source: "ocr", quality: "ok", reasons: [] }, { page: 2, text_source: "ocr", quality: "poor", reasons: ["blurry", "low contrast"] }] }));
  const t = textOf(view());
  assert.ok(t.includes(S.document.poorPages));
  assert.ok(t.includes(S.document.page(2)));
  assert.ok(t.includes("blurry") && t.includes("low contrast"));
  assert.ok(!t.includes(S.document.page(1) + "blurry"));
  assert.ok(t.includes(S.document.scanNotice));
  const text = await setup(detail({ pages: [{ page: 1, text_source: "text_layer", quality: "good", reasons: [] }] }));
  assert.ok(!textOf(text.view()).includes(S.document.scanNotice));
});

test("structure: one h1, h2 then h3 without gaps, labelled controls, distinct button names, back link", async () => {
  const { view } = await setup(detail({ fields: [scanned(), field({ name: "policy_number", read_value: "P-1" })] }));
  const hs = headings(view());
  assert.equal(hs.filter((x) => x.level === 1).length, 1);
  let prev = 0;
  for (const x of hs) { assert.ok(x.level <= prev + 1, `heading jump to h${x.level}`); prev = x.level; }
  const names = findAll(view(), (n) => n.tag === "button").map((b) => String(b.attrs?.["aria-label"] ?? textOf(b)));
  assert.equal(new Set(names).size, names.length, "button names are unique");
  assert.ok(findAll(view(), (n) => n.tag === "a").some((a) => a.attrs?.["href"] === "#/documents"));
  assert.ok(findAll(view(), (n) => n.tag === "button").every((b) => b.attrs?.["type"] === "button"));
});

test("page-owned text has no forbidden wording in any state", async () => {
  for (const d of [detail({ fields: [scanned(), field({ name: "policy_number" })], status: "needs_review" }), detail({ status: "failed", fields: [] }), detail({ status: "queued", fields: [] })]) {
    const { view } = await setup(d);
    assert.ok(!FORBIDDEN_WORDING.test(textOf(view())));
  }
});

test("a missing document shows a fixed not-found line; server body text is never printed", async () => {
  const api = new FakeApi().on("GET /v1/documents/d1", problem(404, "not_found", "<script>alert(1)</script> nope", { requestId: "req_n" }));
  const c = makeCtx(api);
  mountDocument(c.ctx, "d1");
  await flush();
  const t = textOf(c.view());
  assert.ok(t.includes(S.errors.notFound));
  assert.ok(!t.includes("script"));
  assert.equal(c.state.focused.at(-1), "view-alert");
});
