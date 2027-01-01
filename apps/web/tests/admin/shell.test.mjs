// The staff bundle as a whole: sign-in gate, routing and structure of every screen.
import assert from "node:assert/strict";
import { test } from "node:test";
import { checkPage } from "../../tools/check-a11y.mjs";
import { fakeDocument, textOf, walk } from "../a11y/fake-dom.mjs";

const built = new URL("../../.test-build/", import.meta.url);
const { createAdmin, parseAdminRoute } = await import(new URL("src/admin/app.js", built).href);
const { admin: A } = await import(new URL("src/strings/admin.js", built).href);
const { FakeApi, flush, problem } = await import(new URL("tests/views/document-helpers.js", built).href);

test("routes", () => {
  assert.deepEqual(parseAdminRoute(""), { name: "queue" });
  assert.deepEqual(parseAdminRoute("#/versions/d1.v2"), { name: "version", id: "d1.v2" });
  assert.deepEqual(parseAdminRoute("#/versions/d1.v2/diff"), { name: "diff", id: "d1.v2" });
  assert.deepEqual(parseAdminRoute("#/versions/.."), { name: "not_found" });
  assert.deepEqual(parseAdminRoute("#/audit"), { name: "audit" });
});

const V = { id: "v2", document_id: "d1", state: "submitted", reference_no: null, issued_on: null, effective_from: null, declared_effective_to: null, effective_to: null, commencement_quote: null, commencement_page: null, language: "en", source_url: null, licence_basis: null, file_sha256: null, revision: 1, content_hash: null, prepared_by: null, approved_by: null, restore_pending: false, created_at: null, submitted_at: null, approved_at: null, withdrawn_at: null, review_due: null, supersedes_version_id: null };
const D = { id: "d1", title: "Invented Circular", publisher: "Fictional Insurance Authority", kind: "circular", temporal_basis: "current", line_of_business: null };
const P = { id: "p1", version_id: "v2", position: 1, clause_ref: "1", page: 1, heading: null, text: "Invented.", reading_text: "Invented", text_source: "ocr", quality: "poor", included: true, amendment_pending: false, effective_from: null, embedding_missing: false, edited_by: null, checked_by: null };

const api = () => new FakeApi()
  .on("GET /library/queue", { versions: [V] })
  .on("GET /library/overdue", { versions: [] })
  .on("GET /library/documents", { documents: [D] })
  .on("GET /library/documents/d1/history", { versions: [V], events: [] })
  .on("GET /library/versions/v2", { version: V, document: D, passages: [P], content_hash: "a".repeat(64) })
  .on("GET /library/versions/v2/diff", { previous_version_id: null, previous: [], current: [P] })
  .on("GET /library/audit", { events: [] });

async function boot(hash, fake, role) {
  const doc = fakeDocument("../../public-admin/index.html");
  fake.on("GET /library/auth/session", role === null ? problem(401, "unauthenticated") : { staff_id: "s1", role, display_name: "Test Person" });
  const win = { location: { hash }, addEventListener() {}, removeEventListener() {} };
  const app = createAdmin({ doc, domDoc: doc, win, later: (fn) => void setImmediate(fn), api: fake.fn, openFile: () => {} });
  await app.start();
  await flush();
  return { doc, app };
}

test("signed out: every route shows the sign-in form and asks the server for nothing else", async () => {
  const fake = api();
  const { doc } = await boot("#/versions/v2", fake, null);
  assert.ok(textOf(doc.body).includes(A.login.title));
  assert.equal(fake.calls.length, 1);
  assert.deepEqual(checkPage(doc.body), []);
});

for (const role of ["preparer", "approver"]) {
  for (const hash of ["#/", "#/documents", "#/documents/d1", "#/versions/v2", "#/versions/v2/diff", "#/audit", "#/nothing/here/at/all"]) {
    test(`${role} ${hash}: structure`, async () => {
      const { doc, app } = await boot(hash, api(), role);
      assert.deepEqual(checkPage(doc.body), []);
      assert.ok(walk(doc.body).some((e) => e.tag === "h1"));
      app.stop();
    });
  }
}
