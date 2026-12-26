import assert from "node:assert/strict";
import { test } from "node:test";
import { S } from "../../src/strings.js";
import { findAll, headings, textOf } from "../../src/ui/query.js";
import { mountClaims, mountNewClaim } from "../../src/views/claims/index.js";
import { FakeApi, byId, fire, flush, problem } from "./document-helpers.js";
import { makeClaimCtx } from "./claim-helpers.js";

const summary = (id: string, status: string, counts: Record<string, number> = { todo: 2, done: 1, total: 3 }) => ({ id, status, claim_type: "cashless", generated_at: "2026-12-12T10:00:00Z", counts, disclaimer: "LIST DISCLAIMER" });
const doc = (id: string, kind: string, status = "ready") => ({ id, kind, status, created_at: "2026-12-01T10:00:00Z" });
const field = (over: object = {}) => ({ name: "sum_insured", needs_confirmation: false, ...over });

test("list: status in words, counts, links, server disclaimer, one h1, new button", async () => {
  const api = new FakeApi().on("GET /v1/private/claims", { cases: [summary("c1", "ready"), summary("c2", "generating", { total: 0 }), summary("c3", "failed", {})], disclaimer: "LIST DISCLAIMER" });
  const c = makeClaimCtx(api);
  mountClaims(c.ctx);
  await flush();
  const t = textOf(c.view());
  for (const s of ["Cashless", "Ready", "Being built", "Could not be built", "3 items", "1 marked done", "LIST DISCLAIMER", "12 Dec 2026"]) assert.ok(t.includes(s), s);
  assert.deepEqual(headings(c.view()).filter((h) => h.level === 1).map((h) => h.text), [S.claims.title]);
  const links = findAll(c.view(), (n) => n.tag === "a").map((n) => String(n.attrs?.["href"]));
  assert.ok(links.includes("#/claims/c1") && links.includes("#/claims/new"));
});

test("list: empty and error with retry", async () => {
  const api = new FakeApi().on("GET /v1/private/claims", problem(0, "offline"), { cases: [], disclaimer: "D" });
  const c = makeClaimCtx(api);
  mountClaims(c.ctx);
  await flush();
  assert.ok(textOf(c.view()).includes(S.errors.offline));
  assert.equal(c.state.focused.at(-1), "view-alert");
  const retry = findAll(c.view(), (n) => n.tag === "button" && textOf(n) === S.common.tryAgain)[0];
  assert.ok(retry);
  retry.on?.["click"]?.({} as Event);
  await flush();
  assert.ok(textOf(c.view()).includes(S.claims.empty));
});

async function newForm(extra?: (a: FakeApi) => void, docs = [doc("p1", "policy"), doc("p2", "policy", "processing"), doc("b1", "bill"), doc("b2", "claim_form"), doc("o1", "other", "failed")]) {
  const api = new FakeApi().on("GET /v1/documents", { documents: docs }).on("GET /v1/documents/p1", { ...doc("p1", "policy"), fields: [field()] });
  extra?.(api);
  const c = makeClaimCtx(api);
  mountNewClaim(c.ctx);
  await flush();
  return { api, ...c };
}

test("new: only ready policies in the picker, other ready documents as optional choices, every control labelled", async () => {
  const { view } = await newForm();
  const policyOpts = findAll(byId(view(), "claim-policy"), (n) => n.tag === "option").map((o) => String(o.attrs?.["value"]));
  assert.deepEqual(policyOpts, ["p1"]);
  const boxes = findAll(view(), (n) => n.tag === "input" && n.attrs?.["type"] === "checkbox").map((n) => String(n.attrs?.["value"]));
  assert.deepEqual(boxes.sort(), ["b1", "b2"]);
  for (const id of ["claim-type", "claim-policy", "claim-admission", "claim-discharge", "claim-event"]) {
    assert.equal(findAll(view(), (n) => n.tag === "label" && n.attrs?.["for"] === id).length, 1, id);
  }
  assert.deepEqual(findAll(byId(view(), "claim-type"), (n) => n.tag === "option").map(textOf), ["Cashless", "Reimbursement", "Pre-authorisation"]);
});

test("new: no ready policy says so and offers the documents page, no submit", async () => {
  const { view } = await newForm(undefined, [doc("p2", "policy", "processing")]);
  assert.ok(textOf(view()).includes(S.claims.policyNone));
  assert.ok(findAll(view(), (n) => n.tag === "a" && n.attrs?.["href"] === "#/documents").length === 1);
  assert.equal(findAll(view(), (n) => n.tag === "button" && textOf(n) === S.claims.create).length, 0);
});

test("new: warns when the chosen policy has a field that needs confirmation, and links to it", async () => {
  const { view } = await newForm((a) => a.on("GET /v1/documents/p1", { ...doc("p1", "policy"), fields: [field({ needs_confirmation: true })] }));
  assert.ok(textOf(view()).includes(S.claims.unconfirmedWarning));
  assert.ok(findAll(view(), (n) => n.tag === "a" && n.attrs?.["href"] === "#/documents/p1").length >= 1);
  const { view: v2 } = await newForm();
  assert.ok(!textOf(v2()).includes(S.claims.unconfirmedWarning));
});

test("new: submit posts enums, ids and dates only, then goes to the new checklist", async () => {
  const { api, view, navigated } = await newForm((a) => a.on("POST /v1/private/claims", { case_id: "clm_9", status: "generating" }));
  fire(byId(view(), "claim-type"), "change", { value: "pre_authorisation" });
  fire(byId(view(), "claim-admission"), "change", { value: "2026-12-01" });
  const boxes = findAll(view(), (n) => n.tag === "input" && n.attrs?.["value"] === "b1");
  fire(boxes[0] as never, "change", { checked: true, value: "b1" });
  const form = findAll(view(), (n) => n.tag === "form")[0];
  assert.ok(form);
  fire(form, "submit");
  await flush();
  const post = api.calls.find((c) => c.method === "POST");
  assert.deepEqual(post?.opts.json, { claim_type: "pre_authorisation", policy_document_id: "p1", supporting_document_ids: ["b1"], admission_date: "2026-12-01", discharge_date: null, event_date: null });
  assert.deepEqual(navigated, ["#/claims/clm_9"]);
});

test("new: server refusals show the server's own fixed text and keep the form; no double submit", async () => {
  const { api, view, navigated } = await newForm((a) => a.on("POST /v1/private/claims", problem(409, "policy_not_ready", "A chosen document is not ready yet.")));
  const form = findAll(view(), (n) => n.tag === "form")[0] as never;
  fire(form, "submit");
  fire(form, "submit");
  await flush();
  assert.equal(api.count("POST /v1/private/claims"), 1);
  assert.ok(textOf(view()).includes("A chosen document is not ready yet."));
  assert.deepEqual(navigated, []);
  assert.ok(findAll(view(), (n) => n.tag === "select").length >= 2, "form still there");
});

test("new: more than 3 supporting documents is refused locally", async () => {
  const docs = [doc("p1", "policy"), doc("b1", "bill"), doc("b2", "bill"), doc("b3", "bill"), doc("b4", "bill")];
  const { api, view } = await newForm(undefined, docs);
  for (const id of ["b1", "b2", "b3", "b4"]) fire(findAll(view(), (n) => n.attrs?.["value"] === id && n.tag === "input")[0] as never, "change", { checked: true, value: id });
  fire(findAll(view(), (n) => n.tag === "form")[0] as never, "submit");
  await flush();
  assert.equal(api.count("POST /v1/private/claims"), 0);
  assert.ok(textOf(view()).includes(S.claims.supportingTooMany));
});
