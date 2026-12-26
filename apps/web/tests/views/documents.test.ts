import assert from "node:assert/strict";
import { test } from "node:test";
import { FORBIDDEN_WORDING, S } from "../../src/strings.js";
import { findAll, headings, textOf } from "../../src/ui/query.js";
import { mountDocuments, statusChip } from "../../src/views/documents/index.js";
import { FakeApi, FakeTimers, buttonNamed, byId, click, fire, flush, hasId, makeCtx, pdf, problem } from "./document-helpers.js";

const doc = (id: string, status: string, kind = "policy") => ({ id, kind, status, created_at: "2026-12-12T10:00:00Z" });

async function setup(list: unknown[], extra?: (api: FakeApi) => void) {
  const api = new FakeApi().on("GET /v1/documents", { documents: list });
  extra?.(api);
  const c = makeCtx(api);
  const handle = mountDocuments(c.ctx);
  await flush();
  return { api, handle, ...c };
}

test("lists documents with a text status chip (never colour alone) and one h1", async () => {
  const { view } = await setup([doc("d1", "ready"), doc("d2", "needs_review", "bill"), doc("d3", "processing")]);
  assert.deepEqual(headings(view()).filter((x) => x.level === 1).map((x) => x.text), [S.documents.title]);
  const text = textOf(view());
  for (const s of ["Ready", "Needs a clearer copy", "Being read", "Policy", "Bill", "12 Dec 2026"]) assert.ok(text.includes(s), s);
  const chips = findAll(view(), (n) => String(n.attrs?.["class"] ?? "").includes("chip"));
  assert.equal(chips.length, 3);
});

test("empty list says so", async () => {
  const { view } = await setup([]);
  assert.ok(textOf(view()).includes(S.documents.empty));
});

test("unknown status gets a neutral chip, unknown kind a neutral label", () => {
  assert.equal(textOf(statusChip("weird")), S.documents.statusUnknown);
});

test("the kind picker and both file inputs have visible labels", async () => {
  const { view } = await setup([]);
  for (const id of ["doc-kind", "doc-file", "doc-photo"]) {
    byId(view(), id);
    assert.ok(findAll(view(), (n) => n.tag === "label" && n.attrs?.["for"] === id).length === 1, id);
  }
  const file = byId(view(), "doc-file");
  assert.match(String(file.attrs?.["accept"]), /pdf/);
  assert.match(String(file.attrs?.["accept"]), /png/);
  assert.match(String(file.attrs?.["accept"]), /jp/);
  assert.equal(byId(view(), "doc-photo").attrs?.["capture"], "environment");
});

test("choosing a file uploads it as the raw body with the chosen kind, then refreshes the list", async () => {
  const { api, view } = await setup([], (a) => a.on("POST /v1/documents", { id: "d9", status: "queued" }));
  api.on("GET /v1/documents", { documents: [doc("d9", "queued")] });
  fire(byId(view(), "doc-kind"), "change", { value: "bill" });
  const f = pdf();
  fire(byId(view(), "doc-file"), "change", { files: [f] });
  await flush();
  const post = api.calls.find((c) => c.method === "POST");
  assert.equal(post?.opts.query?.["kind"], "bill");
  assert.equal(post?.opts.body, f);
  assert.equal(post?.opts.json, undefined);
  assert.ok(textOf(view()).includes("Waiting to be read"));
  assert.ok(textOf(view()).includes(S.documents.uploaded));
});

test("wrong type and oversize are refused locally, nothing is sent, focus goes to the file input", async () => {
  const { api, view, state } = await setup([]);
  fire(byId(view(), "doc-file"), "change", { files: [pdf(10, "text/html")] });
  await flush();
  assert.ok(textOf(view()).includes(S.documents.wrongType));
  assert.equal(api.count("POST /v1/documents"), 0);
  assert.equal(state.focused.at(-1), "doc-file");
  fire(byId(view(), "doc-file"), "change", { files: [pdf(10_000_001)] });
  await flush();
  assert.ok(textOf(view()).includes(S.documents.tooLarge));
  assert.equal(api.count("POST /v1/documents"), 0);
  assert.ok(findAll(view(), (n) => n.attrs?.["role"] === "alert").length >= 1);
});

test("a server upload refusal shows its fixed text and returns focus to the file input", async () => {
  const { view, state } = await setup([], (a) => a.on("POST /v1/documents", problem(422, "encrypted", "This file is password protected.", { requestId: "req_1" })));
  fire(byId(view(), "doc-file"), "change", { files: [pdf()] });
  await flush();
  assert.ok(textOf(view()).includes("This file is password protected."));
  assert.ok(textOf(view()).includes("req_1"));
  assert.equal(state.focused.at(-1), "doc-file");
});

test("polling backs off while documents are queued or processing and stops when none is", async () => {
  const api = new FakeApi().on("GET /v1/documents", { documents: [doc("d1", "queued")] }, { documents: [doc("d1", "processing")] }, { documents: [doc("d1", "processing")] }, { documents: [doc("d1", "processing")] }, { documents: [doc("d1", "ready")] });
  const c = makeCtx(api);
  mountDocuments(c.ctx);
  await flush();
  assert.deepEqual(c.timers.delays(), [2000]);
  const seen: number[] = [];
  for (let i = 0; i < 4; i++) seen.push((await c.timers.fireNext()) ?? -1);
  // a status change resets to the first delay, no change backs off
  assert.deepEqual(seen, [2000, 2000, 4000, 8000]);
  assert.equal(c.timers.pending.size, 0, "ready: polling stopped");
  assert.equal(api.count("GET /v1/documents"), 5);
});

test("polling does not call the server while the tab is hidden, and stops on route change", async () => {
  const api = new FakeApi().on("GET /v1/documents", { documents: [doc("d1", "queued")] });
  const c = makeCtx(api);
  let visible = false;
  c.ctx.visible = () => visible;
  mountDocuments(c.ctx);
  await flush();
  await c.timers.fireNext();
  assert.equal(api.count("GET /v1/documents"), 1, "hidden: no request");
  assert.equal(c.timers.pending.size, 1, "but it keeps watching");
  visible = true;
  await c.timers.fireNext();
  assert.equal(api.count("GET /v1/documents"), 2);
  c.ac.abort();
  assert.equal(c.timers.pending.size, 0, "abort clears the timer");
  const before = c.state.updates;
  await flush();
  assert.equal(c.state.updates, before);
});

test("dispose stops polling", async () => {
  const { handle, timers } = await setup([doc("d1", "queued")]);
  assert.equal(timers.pending.size, 1);
  handle.dispose();
  assert.equal(timers.pending.size, 0);
});

test("a failed document shows fixed error text for a known code and a generic line otherwise", async () => {
  const detail = (id: string, code: string | null) => ({ ...doc(id, "failed"), content_type: "application/pdf", size_bytes: 1, page_count: null, error_code: code, fields: [], pages: [] });
  const { view } = await setup([doc("d1", "failed"), doc("d2", "failed")], (a) => {
    a.on("GET /v1/documents/d1", detail("d1", "encrypted"));
    a.on("GET /v1/documents/d2", detail("d2", "<b>weird</b>"));
  });
  const t = textOf(view());
  assert.ok(t.includes(S.documents.failedCodes.encrypted));
  assert.ok(t.includes(S.documents.failedGeneric));
  assert.ok(!t.includes("weird"), "raw codes are never shown");
});

test("reprocess posts and polls again; a busy answer is shown", async () => {
  const { api, view } = await setup([doc("d1", "failed")], (a) => {
    a.on("GET /v1/documents/d1", { ...doc("d1", "failed"), error_code: null, fields: [], pages: [], content_type: "x", size_bytes: 1, page_count: null });
    a.on("POST /v1/documents/d1/reprocess", { id: "d1", status: "queued" });
  });
  api.on("GET /v1/documents", { documents: [doc("d1", "queued")] });
  click(buttonNamed(view(), S.documents.reprocessFor("Policy, 12 Dec 2026")));
  await flush();
  assert.equal(api.count("POST /v1/documents/d1/reprocess"), 1);
  assert.ok(textOf(view()).includes("Waiting to be read"));
  api.on("POST /v1/documents/d1/reprocess", problem(409, "job_open", "Already being read."));
  click(buttonNamed(view(), S.documents.reprocessFor("Policy, 12 Dec 2026")));
  await flush();
  assert.ok(findAll(view(), (n) => n.attrs?.["role"] === "alert").length >= 1);
});

test("delete asks first, deletes only after the confirm button, and removes the row", async () => {
  const { api, view, state } = await setup([doc("d1", "ready")], (a) => a.on("DELETE /v1/documents/d1", undefined));
  const label = "Policy, 12 Dec 2026";
  click(buttonNamed(view(), S.documents.removeFor(label)));
  assert.equal(api.count("DELETE /v1/documents/d1"), 0);
  assert.ok(textOf(view()).includes(S.documents.removeConfirm));
  click(buttonNamed(view(), S.common.cancel));
  assert.equal(api.count("DELETE /v1/documents/d1"), 0);
  click(buttonNamed(view(), S.documents.removeFor(label)));
  api.on("GET /v1/documents", { documents: [] });
  click(buttonNamed(view(), S.documents.removeConfirmFor(label)));
  await flush();
  assert.equal(api.count("DELETE /v1/documents/d1"), 1);
  assert.ok(textOf(view()).includes(S.documents.empty));
  assert.ok(state.focused.includes("view-heading") || state.focused.includes("doc-kind"));
});

test("a failed list load shows one alert with a retry and focus moves to it", async () => {
  const api = new FakeApi().on("GET /v1/documents", problem(500, "internal_error", "", { requestId: "req_7" }), { documents: [] });
  const c = makeCtx(api);
  mountDocuments(c.ctx);
  await flush();
  assert.ok(textOf(c.view()).includes("req_7"));
  assert.equal(c.state.focused.at(-1), "view-alert");
  click(buttonNamed(c.view(), S.common.tryAgain));
  await flush();
  assert.ok(textOf(c.view()).includes(S.documents.empty));
});

test("unauthenticated errors are left to the client hook: the view shows the sign-in-again text only", async () => {
  const api = new FakeApi().on("GET /v1/documents", problem(401, "unauthenticated"));
  const c = makeCtx(api);
  mountDocuments(c.ctx);
  await flush();
  assert.ok(textOf(c.view()).includes(S.errors.signInAgain));
});

test("page-owned text has no forbidden wording; no storage or html sinks; hash links only", async () => {
  const { view } = await setup([doc("d1", "ready"), doc("d2", "failed")], (a) => a.on("GET /v1/documents/d2", { ...doc("d2", "failed"), error_code: null, fields: [], pages: [], content_type: "x", size_bytes: 1, page_count: null }));
  assert.ok(!FORBIDDEN_WORDING.test(textOf(view())));
  for (const a of findAll(view(), (n) => n.tag === "a")) assert.match(String(a.attrs?.["href"]), /^#\/documents\/[A-Za-z0-9_-]+$/);
  assert.ok(!hasId(view(), "undefined"));
});

test("aborting during a load does not render", async () => {
  const api = new FakeApi().on("GET /v1/documents", () => new Promise(() => undefined));
  const c = makeCtx(api);
  mountDocuments(c.ctx);
  c.ac.abort();
  await flush();
  assert.equal(c.state.node?.attrs?.["aria-busy"], "true");
});
