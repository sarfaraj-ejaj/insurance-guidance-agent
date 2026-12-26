import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError, describeError } from "../src/api/errors.js";
import { errorBox } from "../src/ui/errorBox.js";
import { findAll, textOf } from "../src/ui/query.js";
import { S } from "../src/strings.js";

const err = (status: number, code: string, extra: Partial<ApiError> = {}) =>
  Object.assign(new ApiError(status, code, `server says ${code}`, "req_7", null), extra);

test("401 unauthenticated -> sign in again", () => {
  const v = describeError(err(401, "unauthenticated"));
  assert.equal(v.kind, "unauthenticated");
  assert.equal(v.action, "sign_in");
  assert.equal(v.message, S.errors.signInAgain);
});

test("401 invalid_or_expired_code shows the server's generic text", () => {
  const v = describeError(err(401, "invalid_or_expired_code"));
  assert.equal(v.kind, "rejected");
  assert.equal(v.message, "server says invalid_or_expired_code");
});

test("401 reauth_required -> reauth action with fixed text", () => {
  const v = describeError(err(401, "reauth_required"));
  assert.equal(v.action, "reauth");
  assert.equal(v.message, S.errors.reauth);
});

test("403 csrf_failed -> reload", () => {
  const v = describeError(err(403, "csrf_failed"));
  assert.equal(v.action, "reload");
  assert.equal(v.message, S.errors.reload);
});

test("409 document_not_ready vs other conflicts", () => {
  assert.equal(describeError(err(409, "document_not_ready")).message, S.errors.documentNotReady);
  assert.equal(describeError(err(409, "version_conflict")).message, S.errors.changed);
});

test("422 validation_error lists field names only, with fixed text", () => {
  const e = err(422, "validation_error", { fields: [{ field: "body.phone", type: "missing" }] });
  const v = describeError(e);
  assert.equal(v.kind, "validation");
  assert.equal(v.message, S.errors.checkInput);
  assert.deepEqual(v.fields, [{ field: "body.phone", message: S.errors.fieldInvalid }]);
});

test("other 422 codes show the server's fixed detail", () => {
  const v = describeError(err(422, "too_large"));
  assert.equal(v.kind, "rejected");
  assert.equal(v.message, "server says too_large");
});

test("503 gateway_busy and 429: server text, retry seconds, default 5", () => {
  const busy = describeError(err(503, "gateway_busy", { retryAfterSeconds: 7 }));
  assert.equal(busy.kind, "busy");
  assert.equal(busy.retryAfterSeconds, 7);
  assert.equal(busy.canRetry, true);
  assert.equal(describeError(err(503, "gateway_busy")).retryAfterSeconds, 5);
  assert.equal(describeError(err(429, "too_many_requests", { retryAfterSeconds: 30 })).retryAfterSeconds, 30);
});

test("504 request_timeout shows server text and can retry", () => {
  const v = describeError(err(504, "request_timeout"));
  assert.equal(v.kind, "timeout");
  assert.equal(v.message, "server says request_timeout");
  assert.equal(v.canRetry, true);
});

test("500 / 503 service_unavailable never show server text", () => {
  for (const e of [err(500, "internal_error"), err(503, "service_unavailable"), err(502, "http_error")]) {
    const v = describeError(e);
    assert.equal(v.kind, "server");
    assert.equal(v.message, S.errors.server);
    assert.equal(v.requestId, "req_7");
  }
});

test("offline, interrupted, 404, unknown values", () => {
  assert.equal(describeError(err(0, "offline")).message, S.errors.offline);
  assert.equal(describeError(err(0, "stream_interrupted")).message, S.errors.interrupted);
  assert.equal(describeError(err(404, "not_found")).message, S.errors.notFound);
  assert.equal(describeError(new Error("secret text")).message, S.errors.server);
  assert.equal(describeError("x").message, S.errors.server);
});

test("server detail is capped and cannot be long", () => {
  const v = describeError(Object.assign(err(504, "request_timeout"), { detail: "x".repeat(5000) }));
  assert.ok(v.message.length <= 301);
});

test("errorBox: role=alert, focusable, message, reference, retry only when allowed", () => {
  let retried = 0;
  const box = errorBox(describeError(err(504, "request_timeout")), { onRetry: () => { retried += 1; } });
  assert.equal(box.attrs?.["role"], "alert");
  assert.equal(box.attrs?.["tabindex"], "-1");
  const text = textOf(box);
  assert.ok(text.includes("server says request_timeout"));
  assert.ok(text.includes(S.errors.reference("req_7")));
  const buttons = findAll(box, (n) => n.tag === "button");
  assert.equal(buttons.length, 1);
  buttons[0]?.on?.["click"]?.(new Event("click"));
  assert.equal(retried, 1);
  const noRetry = errorBox(describeError(err(404, "not_found")), { onRetry: () => {} });
  assert.equal(findAll(noRetry, (n) => n.tag === "button").length, 0);
});
