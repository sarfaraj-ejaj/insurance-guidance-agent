import assert from "node:assert/strict";
import { test } from "node:test";
import { FORBIDDEN_WORDING, S } from "../../src/strings.js";
import { findAll, headings, textOf } from "../../src/ui/query.js";
import { mountClaim } from "../../src/views/claim/index.js";
import { FakeApi, buttonNamed, byId, click, fire, flush, hasId, problem } from "./document-helpers.js";
import { DOCS, item, kase, makeClaimCtx } from "./claim-helpers.js";

const GET = "GET /v1/private/claims/clm_1";

async function setup(api: FakeApi) {
  api.on("GET /v1/documents", DOCS);
  const c = makeClaimCtx(api);
  const handle = mountClaim(c.ctx, "clm_1");
  await flush();
  return { api, handle, ...c };
}

test("generating: progressbar with a text alternative, polls 2s then slower, stops at ready", async () => {
  const api = new FakeApi().on(GET, kase({ status: "generating", progress: { done: 2, total: 5 }, items: [] }), kase({ status: "generating", progress: { done: 3, total: 5 }, items: [] }), kase());
  const { view, timers } = await setup(api);
  const bar = findAll(view(), (n) => n.attrs?.["role"] === "progressbar")[0];
  assert.ok(bar, "progressbar");
  assert.equal(bar.attrs?.["value"], "2");
  assert.equal(bar.attrs?.["max"], "5");
  assert.equal(bar.attrs?.["aria-valuetext"], S.claim.stepOf(2, 5));
  assert.ok(textOf(view()).includes("Step 2 of 5"));
  const live = findAll(view(), (n) => n.attrs?.["aria-live"] === "polite");
  assert.ok(live.length >= 1);
  assert.deepEqual(timers.delays(), [2000]);
  await timers.fireNext();
  assert.equal(api.count(GET), 2);
  assert.deepEqual(timers.delays(), [2000]);
  await timers.fireNext();
  assert.equal(api.count(GET), 3);
  assert.equal(timers.pending.size, 0, "no polling once ready");
  assert.ok(textOf(view()).includes("Forms to fill in"));
});

test("poll delays widen: 2s for the first 20s, then 4s, then 5s", async () => {
  const api = new FakeApi().on(GET, kase({ status: "generating", progress: { done: 1, total: 5 }, items: [] }));
  const { timers } = await setup(api);
  const seen: number[] = [];
  for (let i = 0; i < 30; i++) {
    const d = await timers.fireNext();
    if (d !== null) seen.push(d);
  }
  assert.deepEqual(seen.slice(0, 10), Array(10).fill(2000));
  assert.equal(seen[10], 4000);
  assert.equal(seen.at(-1), 5000);
});

test("after 3 minutes the longer-than-usual line shows and polling continues every 10s; after 15 minutes it stops with a check-again button", async () => {
  const api = new FakeApi().on(GET, kase({ status: "generating", progress: null, items: [] }));
  const { timers, view } = await setup(api);
  let waited = 0;
  let sawLong = false;
  let tenS = false;
  while (timers.pending.size > 0 && waited < 20 * 60_000) {
    const d = await timers.fireNext();
    waited += d ?? 0;
    if (waited >= 180_000 && !sawLong) {
      sawLong = textOf(view()).includes(S.claim.longerThanUsual);
      assert.ok(sawLong);
    }
    if (waited > 190_000 && d === 10_000) tenS = true;
  }
  assert.ok(tenS, "10s polling after 3 minutes");
  assert.ok(waited <= 15 * 60_000 + 10_000, `stopped near 15 minutes, was ${waited}`);
  assert.ok(textOf(view()).includes(S.claim.stoppedChecking));
  const before = api.count(GET);
  click(buttonNamed(view(), S.claim.checkAgain));
  await flush();
  assert.equal(api.count(GET), before + 1);
});

test("a hidden tab does not call the server", async () => {
  const api = new FakeApi().on(GET, kase({ status: "generating", progress: null, items: [] }));
  api.on("GET /v1/documents", DOCS);
  const c = makeClaimCtx(api);
  let visible = false;
  c.ctx.visible = () => visible;
  mountClaim(c.ctx, "clm_1");
  await flush();
  const n = api.count(GET);
  await c.timers.fireNext();
  assert.equal(api.count(GET), n);
  visible = true;
  await c.timers.fireNext();
  assert.equal(api.count(GET), n + 1);
});

test("dispose clears the timer and ignores late answers", async () => {
  const api = new FakeApi().on(GET, kase({ status: "generating", progress: null, items: [] }));
  const { handle, timers, state } = await setup(api);
  handle.dispose();
  assert.equal(timers.pending.size, 0);
  const u = state.updates;
  await flush();
  assert.equal(state.updates, u);
});

test("ready: headings, labels, detail, not-found, due date, conflict, notices, notes and disclaimer verbatim", async () => {
  const items = [
    item({ id: "a", label: "Claim form", detail: "Send it within the time.", due_date: "2026-12-30", due_basis: "30 days after discharge" }),
    item({ id: "b", label: "Hospital bill", category: "bills", found: false, detail: "No bill found." }),
    item({ id: "c", label: "Discharge summary", category: "bills", conflict: true }),
  ];
  const { view } = await setup(new FakeApi().on(GET, kase({ items, notices: ["SCAN NOTICE FROM SERVER"] })));
  const t = textOf(view());
  for (const s of ["Forms to fill in", "Bills and reports", "Claim form", "Send it within the time.", "30 Dec 2026", "30 days after discharge", S.claim.notFoundInDocuments, S.claim.conflict, "SCAN NOTICE FROM SERVER", "CHECKLIST NOTE FROM SERVER", "TICK NOTE FROM SERVER", "DISCLAIMER FROM SERVER"]) {
    assert.ok(t.includes(s), s);
  }
  assert.deepEqual(headings(view()).filter((h) => h.level === 1).map((h) => h.text), [S.claim.title]);
  assert.ok(!FORBIDDEN_WORDING.test(t.replace("Send it within the time.", "")));
});

test("citations use the quote card: your document labelled, general information without a link", async () => {
  const items = [
    item({ id: "a", citation: { source: "your_document", document_id: "d1", page: 3, quote: "QUOTE <b>one</b>", passage_id: null, version: null, read_by: "ocr" } }),
    item({ id: "b", citation: { source: "general_information", document_id: null, page: null, quote: "GENERAL QUOTE", passage_id: "p1", version: "v1", read_by: "text_layer" } }),
  ];
  const { view } = await setup(new FakeApi().on(GET, kase({ items })));
  const quotes = findAll(view(), (n) => n.tag === "blockquote").map(textOf);
  assert.deepEqual(quotes, ["QUOTE <b>one</b>", "GENERAL QUOTE"]);
  assert.ok(textOf(view()).includes("Policy, 1 Dec 2026"));
  assert.ok(textOf(view()).includes(S.chat.ocrQuote));
  assert.equal(findAll(view(), (n) => n.tag === "a" && String(n.attrs?.["href"]) === "#/documents/d1").length, 1);
  assert.equal(findAll(view(), (n) => n.tag === "button" && textOf(n) === S.chat.showInPage).length, 0, "read-only");
});

test("ticking is optimistic, sends only the state, and keeps the server's answer", async () => {
  const api = new FakeApi().on(GET, kase());
  let release: (v: unknown) => void = () => undefined;
  api.on("PATCH /v1/private/claims/clm_1/items/it1", () => new Promise((r) => (release = r)) as unknown);
  const { view } = await setup(api);
  const sel = byId(view(), "state-it1");
  fire(sel, "change", { value: "done" });
  // pending: shows done at once, control disabled
  assert.equal(byId(view(), "state-it1").attrs?.["disabled"], true);
  assert.ok(textOf(view()).includes(S.claim.summary(1, 1)));
  const call = api.calls.find((c) => c.method === "PATCH");
  assert.deepEqual(call?.opts.json, { state: "done" });
  release({ ...item(), state: "done" });
  await flush();
  assert.equal(byId(view(), "state-it1").attrs?.["disabled"], undefined);
  assert.ok(textOf(view()).includes(S.claim.summary(1, 1)));
});

test("a failed tick rolls back and shows an error; a conflict reloads the checklist", async () => {
  const api = new FakeApi().on(GET, kase(), kase({ items: [item({ state: "not_applicable" })] }));
  api.on("PATCH /v1/private/claims/clm_1/items/it1", problem(503, "gateway_busy", "Busy now.", { requestId: "req_9" }), problem(409, "conflict"));
  const { view, state } = await setup(api);
  fire(byId(view(), "state-it1"), "change", { value: "done" });
  await flush();
  assert.ok(textOf(view()).includes(S.claim.summary(0, 1)), "rolled back");
  assert.ok(textOf(view()).includes("Busy now."));
  assert.ok(findAll(view(), (n) => n.attrs?.["role"] === "alert").length >= 1);
  assert.equal(state.focused.at(-1), "view-alert");
  fire(byId(view(), "state-it1"), "change", { value: "done" });
  await flush();
  assert.equal(api.count(GET), 2, "reloaded after 409");
  assert.ok(textOf(view()).includes(S.errors.changed));
  const opts = findAll(byId(view(), "state-it1"), (n) => n.tag === "option" && n.attrs?.["selected"] === true).map((n) => n.attrs?.["value"]);
  assert.deepEqual(opts, ["not_applicable"]);
});

test("failed: the server message verbatim and Try again starts a new claim with the same inputs, then goes to it", async () => {
  const failed = kase({ status: "failed", message: "FAILED MESSAGE FROM SERVER", items: [], claim_type: "cashless", admission_date: "2026-12-01" });
  const api = new FakeApi().on(GET, failed).on("POST /v1/private/claims", { case_id: "clm_2", status: "generating" });
  const { view, navigated } = await setup(api);
  assert.ok(textOf(view()).includes("FAILED MESSAGE FROM SERVER"));
  assert.ok(textOf(view()).includes("DISCLAIMER FROM SERVER"));
  click(buttonNamed(view(), S.claim.failedTryAgain));
  await flush();
  const post = api.calls.find((c) => c.method === "POST");
  assert.deepEqual(post?.opts.json, { claim_type: "cashless", policy_document_id: "d1", admission_date: "2026-12-01", discharge_date: null, event_date: null });
  assert.deepEqual(navigated, ["#/claims/clm_2"]);
});

test("failed try-again error (limit reached) shows the server's own text", async () => {
  const api = new FakeApi().on(GET, kase({ status: "failed", message: "x", items: [] })).on("POST /v1/private/claims", problem(409, "claim_limit", "You can keep at most 10 checklists. Delete one first."));
  const { view } = await setup(api);
  click(buttonNamed(view(), S.claim.failedTryAgain));
  await flush();
  assert.ok(textOf(view()).includes("You can keep at most 10 checklists. Delete one first."));
});

test("newer documents offer a refresh; the answer replaces the checklist; busy shows a status", async () => {
  const api = new FakeApi().on(GET, kase({ newer_documents_since: 2 }));
  let release: (v: unknown) => void = () => undefined;
  api.on("POST /v1/private/claims/clm_1/refresh", () => new Promise((r) => (release = r)) as unknown);
  const { view } = await setup(api);
  assert.ok(textOf(view()).includes(S.claim.newerDocuments(2)));
  click(buttonNamed(view(), S.claim.refresh));
  assert.ok(textOf(view()).includes(S.claim.refreshing));
  assert.equal(buttonNamed(view(), S.claim.refresh).attrs?.["disabled"], true);
  release(kase({ newer_documents_since: 0, items: [item({ label: "Rebuilt item" })] }));
  await flush();
  assert.ok(textOf(view()).includes("Rebuilt item"));
  assert.ok(!textOf(view()).includes(S.claim.newerDocuments(2)));
  assert.ok(textOf(view()).includes(S.claim.refreshed));
});

test("refresh timeout shows the timeout error box with a retry", async () => {
  const api = new FakeApi().on(GET, kase({ newer_documents_since: 1 })).on("POST /v1/private/claims/clm_1/refresh", problem(504, "request_timeout", "That took too long."));
  const { view } = await setup(api);
  click(buttonNamed(view(), S.claim.refresh));
  await flush();
  assert.ok(textOf(view()).includes("That took too long."));
  assert.ok(buttonNamed(view(), S.common.tryAgain));
});

test("saving dates sends all three (null when empty) and replaces the checklist", async () => {
  const api = new FakeApi().on(GET, kase()).on("PATCH /v1/private/claims/clm_1", kase({ admission_date: "2026-12-01", items: [item({ due_date: "2026-12-31", due_basis: "BASIS" })] }));
  const { view } = await setup(api);
  fire(byId(view(), "claim-admission"), "change", { value: "2026-12-01" });
  fire(byId(view(), "claim-discharge"), "change", { value: "" });
  const form = findAll(view(), (n) => n.tag === "form" && n.on?.["submit"] !== undefined).find((f) => findAll(f, (n) => n.attrs?.["id"] === "claim-admission").length > 0);
  assert.ok(form);
  fire(form, "submit");
  await flush();
  const call = api.calls.find((c) => c.method === "PATCH" && !c.path.includes("/items/"));
  assert.deepEqual(call?.opts.json, { admission_date: "2026-12-01", discharge_date: null, event_date: null });
  assert.ok(textOf(view()).includes("31 Dec 2026"));
  assert.ok(textOf(view()).includes(S.claim.saved));
});

test("delete needs a confirmation, then goes to the list", async () => {
  const api = new FakeApi().on(GET, kase()).on("DELETE /v1/private/claims/clm_1", undefined);
  const { view, navigated } = await setup(api);
  click(buttonNamed(view(), S.claim.remove));
  assert.equal(api.count("DELETE /v1/private/claims/clm_1"), 0);
  assert.ok(textOf(view()).includes(S.claim.removeConfirm));
  click(buttonNamed(view(), S.claim.removeConfirmFor));
  await flush();
  assert.equal(api.count("DELETE /v1/private/claims/clm_1"), 1);
  assert.deepEqual(navigated, ["#/claims"]);
});

test("load errors: busy shows the server text, countdown and a retry; 404 has no retry; focus moves to the alert", async () => {
  const busy = problem(503, "gateway_busy", "We are busy.");
  busy.retryAfterSeconds = 7;
  const api = new FakeApi().on(GET, busy, kase());
  const { view, state } = await setup(api);
  assert.ok(textOf(view()).includes("We are busy."));
  assert.ok(textOf(view()).includes(S.errors.retryIn(7)));
  assert.equal(state.focused.at(-1), "view-alert");
  click(buttonNamed(view(), S.common.tryAgain));
  await flush();
  assert.ok(textOf(view()).includes("Forms to fill in"));
  const api2 = new FakeApi().on(GET, problem(404, "not_found", "Claim checklist not found."));
  const s2 = await setup(api2);
  assert.ok(textOf(s2.view()).includes(S.errors.notFound));
  assert.equal(findAll(s2.view(), (n) => n.tag === "button" && textOf(n) === S.common.tryAgain).length, 0);
});

test("a poll that fails with busy keeps polling state visible and offers retry, not silent retry", async () => {
  const api = new FakeApi().on(GET, kase({ status: "generating", progress: { done: 1, total: 5 }, items: [] }), problem(503, "gateway_busy", "Busy."));
  const { view, timers } = await setup(api);
  await timers.fireNext();
  assert.ok(textOf(view()).includes("Busy."));
  assert.equal(timers.pending.size, 0, "no silent retry");
  assert.ok(hasId(view(), "view-alert"));
});

test("the page's own state words never imply approval or payment", async () => {
  const { view } = await setup(new FakeApi().on(GET, kase({ items: [item({ state: "done" })] })));
  const own = [...Object.values(S.claim.states), S.claim.summary(1, 1), S.claim.stateLegend].join(" ");
  assert.ok(!FORBIDDEN_WORDING.test(own));
  assert.ok(view());
});
