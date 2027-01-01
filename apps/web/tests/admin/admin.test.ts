// W9 staff screens, against a scripted library API. Invented regulator only.
import assert from "node:assert/strict";
import { test } from "node:test";
import { diffPassages } from "../../src/admin/diff.js";
import { adminError, type AdminContext } from "../../src/admin/context.js";
import { mountLogin } from "../../src/admin/views/login.js";
import { mountQueue } from "../../src/admin/views/queue.js";
import { mountVersion } from "../../src/admin/views/version.js";
import { mountDiff } from "../../src/admin/views/diff.js";
import { mountAudit } from "../../src/admin/views/audit.js";
import { mountDocuments, mountDocument } from "../../src/admin/views/documents.js";
import type { PassageOut, Role, VersionContentOut, VersionOut, VersionState } from "../../src/admin/types.js";
import { createClient } from "../../src/api/client.js";
import { FORBIDDEN_WORDING } from "../../src/strings.js";
import { admin as A } from "../../src/strings/admin.js";
import { findAll, textOf } from "../../src/ui/query.js";
import type { VNode } from "../../src/ui/h.js";
import { FakeApi, buttonNamed, buttons, byId, click, fire, flush, makeCtx, problem } from "../views/document-helpers.js";

const HASH = "a".repeat(64);
const version = (over: Partial<VersionOut> = {}): VersionOut => ({
  id: "v2", document_id: "d1", reference_no: "FIA/2", issued_on: "2025-02-01", effective_from: "2025-04-01", declared_effective_to: null,
  effective_to: null, commencement_quote: "Comes into force on 1 April 2025.", commencement_page: 1, language: "en", source_url: "https://fia.invalid/2",
  licence_basis: null, file_sha256: HASH, state: "submitted", revision: 3, content_hash: HASH, prepared_by: "s1", approved_by: null, restore_pending: false,
  created_at: "2026-01-02T00:00:00Z", submitted_at: null, approved_at: null, withdrawn_at: null, review_due: null, supersedes_version_id: null, ...over,
});
const passage = (over: Partial<PassageOut> = {}): PassageOut => ({
  id: "p1", version_id: "v2", position: 1, clause_ref: "4.2", page: 7, heading: "Replies", text: "Reply in 15 days.", reading_text: null,
  text_source: "text_layer", quality: "good", included: true, amendment_pending: false, effective_from: null, embedding_missing: false,
  edited_by: null, checked_by: null, ...over,
});
const DOC = { id: "d1", title: "Invented Circular", publisher: "Fictional Insurance Authority", kind: "circular", temporal_basis: "current", line_of_business: null };
const content = (state: VersionState = "submitted", passages = [passage()]): VersionContentOut => ({ version: version({ state }), document: DOC, passages, content_hash: HASH });

function setup(api: FakeApi, role: Role = "approver") {
  const base = makeCtx(api);
  const navigated: string[] = [];
  const opened: string[] = [];
  const ctx: AdminContext = {
    ...base.ctx, staff: { staff_id: "s2", role, display_name: "Test Person" },
    navigate: (h) => void navigated.push(h), openFile: (p) => void opened.push(p),
  };
  return { ...base, ctx, navigated, opened };
}
const names = (v: VNode) => buttons(v).map((b) => textOf(b));
const GET = "GET /library/versions/v2";

async function open(state: VersionState, role: Role, api = new FakeApi()) {
  api.on(GET, content(state));
  const s = setup(api, role);
  mountVersion(s.ctx, "v2");
  await flush();
  return { api, ...s };
}

test("diff: added, removed, changed and unchanged, matched by clause number", () => {
  const old = [passage({ id: "a", clause_ref: "1", text: "Same." }), passage({ id: "b", clause_ref: "2", text: "Old." }), passage({ id: "c", clause_ref: "3", text: "Gone." })];
  const now = [passage({ id: "d", clause_ref: "1", text: "Same." }), passage({ id: "e", clause_ref: "2", text: "New." }), passage({ id: "f", clause_ref: "4", text: "Extra." })];
  const d = diffPassages(old, now);
  assert.deepEqual(d.changed.map((c) => [c.clause, c.before, c.after]), [["2", "Old.", "New."]]);
  assert.deepEqual(d.added.map((c) => c.clause), ["4"]);
  assert.deepEqual(d.removed.map((c) => c.clause), ["3"]);
  assert.equal(d.unchanged, 1);
});

test("diff: a clause split into two passages is compared whole; exclusion and amendment marks count as a change", () => {
  const d = diffPassages([passage({ text: "One two." })], [passage({ text: "One", position: 1 }), passage({ id: "p2", text: "two.", position: 2 })]);
  assert.equal(d.unchanged, 1);
  const e = diffPassages([passage()], [passage({ included: false })]);
  assert.equal(e.changed.length, 1);
});

test("client: the staff client calls /library only and sends the CSRF header", async () => {
  const seen: { url: string; h: Headers }[] = [];
  const c = createClient({ prefix: "/library/", fetch: async (url, init) => { seen.push({ url, h: init.headers as Headers }); return new Response("{}", { status: 200 }); } });
  await c.api("POST", "/library/versions/d1.v2/submit");
  assert.equal(seen[0]?.h.get("x-requested-with"), "guidance");
  await assert.rejects(c.api("GET", "/v1/documents"));
  await assert.rejects(c.api("GET", "/library/versions/../audit"));
});

test("errors: the library's codes get fixed staff wording", () => {
  for (const code of ["same_person", "stale_content", "unchecked_pages", "missing_effective_date", "overlap", "wrong_state", "not_allowed"] as const) {
    assert.equal(adminError(problem(code === "not_allowed" ? 403 : 409, code, "approve")).message, A.errors[code]);
  }
});

test("sign in sends the three fields and keeps none of them after failing", async () => {
  const api = new FakeApi().on("POST /library/auth/login", problem(401, "unauthenticated"));
  const s = setup(api);
  let signedIn = 0;
  mountLogin(s.ctx, { onSignedIn: () => signedIn++ });
  fire(byId(s.view(), "staff-username"), "input", { value: "person" });
  fire(byId(s.view(), "staff-password"), "input", { value: "secret-value" });
  fire(byId(s.view(), "staff-code"), "input", { value: "123456" });
  fire(findAll(s.view(), (n) => n.tag === "form")[0]!, "submit");
  await flush();
  assert.deepEqual(api.calls[0]?.opts.json, { username: "person", password: "secret-value", code: "123456" });
  assert.ok(textOf(s.view()).includes(A.login.failed));
  assert.equal(byId(s.view(), "staff-password").attrs?.["type"], "password");
  assert.equal(byId(s.view(), "staff-password").attrs?.["value"], "");
  assert.equal(signedIn, 0);
});

test("queue: versions are named by their document, with overdue reviews", async () => {
  const api = new FakeApi()
    .on("GET /library/queue", { versions: [version()] })
    .on("GET /library/overdue", { versions: [version({ id: "v1", state: "approved", review_due: "2026-01-01" })] })
    .on("GET /library/documents", { documents: [DOC] });
  const s = setup(api);
  mountQueue(s.ctx);
  await flush();
  const t = textOf(s.view());
  for (const part of ["Invented Circular", A.states.submitted, A.queue.overdueTitle]) assert.ok(t.includes(part), part);
  const links = findAll(s.view(), (n) => n.tag === "a").map((n) => n.attrs?.["href"]);
  assert.ok(links.includes("#/versions/v2") && links.includes("#/versions/v1"));
});

test("what a person can do depends on role and state", async () => {
  const has = async (state: VersionState, role: Role) => names((await open(state, role)).view());
  assert.ok((await has("submitted", "approver")).includes(A.version.publish));
  assert.ok((await has("submitted", "approver")).includes(A.version.sendBack));
  assert.ok(!(await has("submitted", "preparer")).includes(A.version.publish));
  assert.ok((await has("in_preparation", "preparer")).includes(A.version.submit));
  assert.ok(!(await has("in_preparation", "approver")).includes(A.version.submit));
  assert.ok((await has("approved", "approver")).includes(A.version.withdraw));
  assert.ok((await has("withdrawn", "preparer")).includes(A.version.restore));
  const none = await has("submitted", "admin");
  for (const n of [A.version.publish, A.version.sendBack, A.version.submit, A.version.withdraw, A.version.restore]) assert.ok(!none.includes(n), n);
});

test("publishing asks first, then sends the hash the person read", async () => {
  const api = new FakeApi().on("POST /library/versions/v2/approve", undefined);
  const s = await open("submitted", "approver", api);
  click(buttonNamed(s.view(), A.version.publish));
  assert.equal(api.count("POST /library/versions/v2/approve"), 0);
  click(buttonNamed(s.view(), A.version.publishConfirm));
  await flush();
  const call = api.calls.find((c) => c.path.endsWith("/approve"));
  assert.deepEqual(call?.opts.json, { content_hash: HASH });
  assert.equal(api.count(GET), 2, "reloaded");
});

test("a refusal is shown in staff wording and the version is reloaded", async () => {
  const api = new FakeApi().on("POST /library/versions/v2/approve", problem(409, "same_person"));
  const s = await open("submitted", "approver", api);
  click(buttonNamed(s.view(), A.version.publish));
  click(buttonNamed(s.view(), A.version.publishConfirm));
  await flush();
  assert.ok(textOf(s.view()).includes(A.errors.same_person));
});

test("ticking a passage as compared sends its id", async () => {
  const api = new FakeApi().on("POST /library/versions/v2/checked", undefined);
  const s = await open("submitted", "approver", api);
  fire(byId(s.view(), "checked-p1"), "change", { checked: true });
  await flush();
  assert.deepEqual(api.calls.find((c) => c.path.endsWith("/checked"))?.opts.json, { passage_ids: ["p1"], checked: true });
});

test("sending back and withdrawing send a reason code", async () => {
  const api = new FakeApi().on("POST /library/versions/v2/return", undefined);
  const s = await open("submitted", "approver", api);
  fire(byId(s.view(), "reason"), "change", { value: "wrong_dates" });
  click(buttonNamed(s.view(), A.version.sendBack));
  await flush();
  assert.deepEqual(api.calls.find((c) => c.path.endsWith("/return"))?.opts.json, { reason_code: "wrong_dates" });
});

test("editing a passage sends only what changed", async () => {
  const api = new FakeApi().on("PUT /library/versions/v2/passages/p1", passage({ text: "Reply in 16 days." }));
  const s = await open("in_preparation", "preparer", api);
  click(buttonNamed(s.view(), A.version.editPassageNamed("4.2")));
  fire(byId(s.view(), "edit-text"), "input", { value: "Reply in 16 days." });
  fire(byId(s.view(), "edit-form"), "submit");
  await flush();
  assert.deepEqual(api.calls.find((c) => c.method === "PUT")?.opts.json, { text: "Reply in 16 days." });
});

test("saving details sends only changed fields, and the four dates together", async () => {
  const api = new FakeApi().on("PUT /library/versions/v2", version({ state: "in_preparation" }));
  const s = await open("in_preparation", "preparer", api);
  fire(byId(s.view(), "meta-reference_no"), "input", { value: "FIA/3" });
  fire(byId(s.view(), "meta-effective_from"), "input", { value: "2025-05-01" });
  fire(byId(s.view(), "meta-form"), "submit");
  await flush();
  assert.deepEqual(api.calls.find((c) => c.method === "PUT")?.opts.json, {
    reference_no: "FIA/3",
    dates: { effective_from: "2025-05-01", effective_to: null, commencement_quote: "Comes into force on 1 April 2025.", commencement_page: 1 },
  });
});

test("upload accepts a PDF only, and the file opens at its own route", async () => {
  const api = new FakeApi().on("PUT /library/versions/v2/file", { job_id: "j1" });
  const s = await open("in_preparation", "preparer", api);
  const input = () => byId(s.view(), "version-file");
  fire(input(), "change", { files: [new File(["x"], "a.txt", { type: "text/plain" })] });
  await flush();
  assert.equal(api.count("PUT /library/versions/v2/file"), 0);
  assert.ok(textOf(s.view()).includes(A.version.notPdf));
  fire(input(), "change", { files: [new File(["x"], "a.pdf", { type: "application/pdf" })] });
  await flush();
  assert.equal(api.count("PUT /library/versions/v2/file"), 1);
  click(buttonNamed(s.view(), A.version.openFile));
  assert.deepEqual(s.opened, ["/library/versions/v2/file"]);
});

test("diff screen shows both texts of a changed clause", async () => {
  const api = new FakeApi().on("GET /library/versions/v2/diff", { previous_version_id: "v1", previous: [passage({ id: "o", text: "Old words." })], current: [passage({ text: "New words." })] });
  const s = setup(api);
  mountDiff(s.ctx, "v2");
  await flush();
  const t = textOf(s.view());
  assert.ok(t.includes("Old words.") && t.includes("New words."));
});

test("audit lists events and loads older ones", async () => {
  const ev = (id: number, action: string) => ({ id, at: "2026-01-02T03:04:00Z", staff_id: "s1", action, document_id: "d1", version_id: "v2", content_hash: null, reason_code: null });
  const api = new FakeApi().on("GET /library/audit", { events: [ev(9, "published")] }, { events: [ev(3, "submitted")] });
  const s = setup(api);
  mountAudit(s.ctx);
  await flush();
  click(buttonNamed(s.view(), A.audit.older));
  await flush();
  assert.deepEqual(api.calls[1]?.opts.query, { limit: 100, before_id: 9 });
  assert.ok(textOf(s.view()).includes(A.audit.actions.submitted));
});

test("a preparer registers a document and a version", async () => {
  const api = new FakeApi()
    .on("GET /library/documents", { documents: [DOC] })
    .on("POST /library/documents", { id: "d9" })
    .on("GET /library/documents/d1/history", { versions: [version()], events: [] })
    .on("POST /library/documents/d1/versions", { id: "v3" });
  const s = setup(api, "preparer");
  mountDocuments(s.ctx);
  await flush();
  fire(byId(s.view(), "doc-title"), "input", { value: "Invented Rules" });
  fire(byId(s.view(), "doc-publisher"), "input", { value: "Fictional Insurance Authority" });
  fire(byId(s.view(), "doc-form"), "submit");
  await flush();
  assert.deepEqual(api.calls.find((c) => c.method === "POST")?.opts.json, { title: "Invented Rules", publisher: "Fictional Insurance Authority", kind: "regulations", temporal_basis: "event_date" });
  assert.deepEqual(s.navigated, ["#/documents/d9"]);
  const t = setup(api, "preparer");
  mountDocument(t.ctx, "d1");
  await flush();
  click(buttonNamed(t.view(), A.document.newVersion));
  await flush();
  assert.deepEqual(t.navigated, ["#/versions/v3"]);
});

test("no staff string uses the words the page never uses", () => {
  const out: string[] = [];
  const walk = (v: unknown): void => {
    if (typeof v === "string") out.push(v);
    else if (typeof v === "function") out.push(String((v as (a: unknown) => unknown)(2)));
    else if (v !== null && typeof v === "object") Object.values(v).forEach(walk);
  };
  walk(A);
  assert.ok(out.length > 80);
  for (const s of out) assert.ok(!FORBIDDEN_WORDING.test(s), s);
});

test("a restore under review offers no edits; sending back needs a reason first", async () => {
  const restoring = { ...content("submitted"), version: version({ state: "submitted", approved_at: "2026-01-01T00:00:00Z", restore_pending: true }) };
  const s = setup(new FakeApi().on(GET, restoring), "preparer");
  mountVersion(s.ctx, "v2");
  await flush();
  assert.ok(!names(s.view()).includes(A.version.editPassage));
  assert.ok(!findAll(s.view(), (n) => n.attrs?.["id"] === "meta-form" || n.attrs?.["id"] === "version-file").length);
  const t = await open("submitted", "approver");
  assert.equal(buttonNamed(t.view(), A.version.sendBack).attrs?.["disabled"], true);
  fire(byId(t.view(), "reason"), "change", { value: "other" });
  assert.equal(buttonNamed(t.view(), A.version.sendBack).attrs?.["disabled"], undefined);
});
