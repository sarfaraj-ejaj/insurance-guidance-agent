// Contract (D13 item 3): the client's paths, methods, request and response types against docs/api/*.openapi.json.
import assert from "node:assert/strict";
import { test } from "node:test";
import { checkContract, loadSnapshots } from "../../tools/check-contract.mjs";

const snapshots = loadSnapshots();
const clone = () => structuredClone(snapshots);
const run = (opts = {}) => checkContract({ snapshots, ...opts });
const mismatch = (r, re) => assert.ok(r.mismatches.some((m) => re.test(m)), `expected ${re}, got:\n${r.mismatches.join("\n")}`);
const base = run();

test("every client call matches the snapshot", () => {
  assert.deepEqual(base.mismatches, []);
});

test("the checker really sees the client's calls", () => {
  const seen = new Set(base.calls.map((c) => `${c.method} ${c.path}`));
  for (const k of [
    "POST /v1/chat", "POST /v1/private/chat", "GET /v1/auth/me", "GET /v1/auth/consent", "POST /v1/auth/otp/verify",
    "GET /v1/documents", "POST /v1/documents", "PUT /v1/documents/{}/fields/{}", "GET /v1/documents/{}/pages/{}",
    "POST /v1/private/claims", "PATCH /v1/private/claims/{}/items/{}",
  ]) assert.ok(seen.has(k), `missing ${k} in ${[...seen].join(", ")}`);
});

test("broken variant: a route or method missing from the snapshot", () => {
  const s = clone();
  delete s.private.paths["/v1/documents"].get;
  mismatch(run({ snapshots: s }), /GET \/v1\/documents: no such operation/);
});

test("broken variant: a response field the page needs is gone, optional, or became nullable", () => {
  const gone = clone();
  delete gone.private.components.schemas.DocumentSummary.properties.kind;
  mismatch(run({ snapshots: gone }), /DocumentSummary|documents\[\]\.kind|\.kind/);
  const optional = clone();
  optional.private.components.schemas.VerifyOut.required = ["user_id", "new_user"];
  mismatch(run({ snapshots: optional }), /expires_at.*not required/);
  const nullable = clone();
  nullable.private.components.schemas.VerifyOut.properties.user_id = { anyOf: [{ type: "string" }, { type: "null" }] };
  mismatch(run({ snapshots: nullable }), /user_id.*null/);
});

test("broken variant: the server adds an enum value or changes a type", () => {
  const s = clone();
  s.private.components.schemas.ClaimStatus.enum.push("paused");
  mismatch(run({ snapshots: s }), /paused/);
  const t = clone();
  t.private.components.schemas.RequestAccepted.properties.retry_after = { type: "string" };
  mismatch(run({ snapshots: t }), /retry_after/);
});

test("broken variant: a request gains a required field, or loses one the page sends", () => {
  const s = clone();
  s.private.components.schemas.FieldRequest.required.push("reason");
  s.private.components.schemas.FieldRequest.properties.reason = { type: "string" };
  mismatch(run({ snapshots: s }), /reason/);
  const t = clone();
  delete t.private.components.schemas.CreateClaimRequest.properties.event_date;
  mismatch(run({ snapshots: t }), /event_date/);
});

test("broken variant: the page calls a path the server does not have", () => {
  const extra = { "src/zz_broken.ts": 'declare function api(m: string, p: string): void; declare const id: string; api("POST", `/v1/private/claims/${id}/submit`);' };
  mismatch(run({ extraSources: extra }), /POST \/v1\/private\/claims\/\{\}\/submit: no such operation/);
});
