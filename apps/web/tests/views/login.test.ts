import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError } from "../../src/api/errors.js";
import { FORBIDDEN_WORDING, S } from "../../src/strings.js";
import { findAll, textOf } from "../../src/ui/query.js";
import type { VNode } from "../../src/ui/h.js";
import { createLoginFlow, type Api } from "../../src/views/login/index.js";
import { normaliseCode, normalisePhone } from "../../src/views/login/phone.js";
import { clearSession, getSession, setSession } from "../../src/views/login/session.js";

type Call = { method: string; path: string; json: unknown };

function fakeApi(handler: (c: Call) => unknown): { api: Api; calls: Call[] } {
  const calls: Call[] = [];
  const api = (async (method: string, path: string, opts?: { json?: unknown }) => {
    const c = { method, path, json: opts?.json };
    calls.push(c);
    return handler(c);
  }) as Api;
  return { api, calls };
}

const ok = (c: Call): unknown => {
  if (c.path === "/v1/auth/consent") return { version: "v-test", text_ref: "consent/v-test" };
  if (c.path === "/v1/auth/otp/request") return { status: "accepted", retry_after: 30 };
  if (c.path === "/v1/auth/otp/verify") return { user_id: "u1", new_user: false, expires_at: "2030-01-01T00:00:00Z" };
  return {};
};

const noTimers = { setInterval: () => 0, clearInterval: () => undefined };

function make(handler: (c: Call) => unknown = ok, extra: Record<string, unknown> = {}) {
  const { api, calls } = fakeApi(handler);
  const verified: unknown[] = [];
  let renders = 0;
  const flow = createLoginFlow({ api, onVerified: (v) => verified.push(v), timers: noTimers, ...extra }, () => renders++);
  return { flow, calls, verified, renders: () => renders };
}

const byId = (n: VNode, id: string) => findAll(n, (x) => x.attrs?.["id"] === id)[0];
const typeInto = (n: VNode | undefined, value: string) => n?.on?.["input"]?.({ target: { value } } as unknown as Event);
const submit = async (flow: ReturnType<typeof make>["flow"]) => {
  const form = findAll(flow.view(), (x) => x.tag === "form")[0];
  await (form?.on?.["submit"]?.({ preventDefault() {} } as unknown as Event) as unknown as Promise<void>);
};

test("phone and code normalisation", () => {
  assert.equal(normalisePhone("98765 43210"), "+919876543210");
  assert.equal(normalisePhone("+91-98765-43210"), "+919876543210");
  assert.equal(normalisePhone("09876543210"), "+919876543210");
  assert.equal(normalisePhone("1234567890"), null);
  assert.equal(normalisePhone(""), null);
  assert.equal(normaliseCode("123 456"), "123456");
  assert.equal(normaliseCode("12345"), null);
  assert.equal(normaliseCode("12345a"), null);
});

test("step 1: labelled phone input with tel attributes, one h1, no request yet", () => {
  const { flow, calls } = make();
  const v = flow.view();
  const input = byId(v, "login-phone");
  assert.equal(input?.attrs?.["inputmode"], "tel");
  assert.equal(input?.attrs?.["autocomplete"], "tel");
  assert.equal(input?.attrs?.["type"], "tel");
  const label = findAll(v, (n) => n.tag === "label" && n.attrs?.["for"] === "login-phone")[0];
  assert.equal(textOf(label as VNode), S.login.phoneLabel);
  assert.equal(findAll(v, (n) => n.tag === "h1").length, 1);
  assert.equal(calls.length, 0);
});

test("bad phone: field error, no request, focus goes to the phone input", async () => {
  const { flow, calls } = make();
  typeInto(byId(flow.view(), "login-phone"), "12345");
  await submit(flow);
  assert.equal(calls.length, 0);
  const v = flow.view();
  assert.equal(byId(v, "login-phone")?.attrs?.["aria-invalid"], "true");
  assert.match(textOf(v), new RegExp(S.login.phoneError));
  assert.equal(flow.focusTarget(), "phone");
});

test("request then step 2: code input has numeric attributes, consent version loaded, resend disabled", async () => {
  const { flow, calls } = make();
  typeInto(byId(flow.view(), "login-phone"), "98765 43210");
  await submit(flow);
  assert.equal(calls[0]?.path, "/v1/auth/otp/request");
  assert.deepEqual(calls[0]?.json, { phone: "+919876543210" });
  await flow.ready();
  const v = flow.view();
  const code = byId(v, "login-code");
  assert.equal(code?.attrs?.["inputmode"], "numeric");
  assert.equal(code?.attrs?.["autocomplete"], "one-time-code");
  assert.equal(flow.focusTarget(), "code");
  const resend = findAll(v, (n) => n.tag === "button" && textOf(n) === S.login.resend)[0];
  assert.equal(resend?.attrs?.["disabled"], true);
  assert.match(textOf(v), new RegExp(S.login.resendIn(30)));
  assert.match(textOf(v), /v-test/);
  assert.ok(calls.some((c) => c.path === "/v1/auth/consent" && c.method === "GET"));
});

test("consent text is a marked placeholder and the box starts unchecked", async () => {
  const { flow } = make();
  typeInto(byId(flow.view(), "login-phone"), "9876543210");
  await submit(flow);
  await flow.ready();
  const v = flow.view();
  const box = byId(v, "login-consent");
  assert.equal(box?.attrs?.["type"], "checkbox");
  assert.equal(box?.attrs?.["checked"], undefined);
  assert.match(textOf(v), new RegExp(S.login.consentPlaceholder.slice(0, 20).replace(/[[\]]/g, "\\$&")));
  assert.match(textOf(v), new RegExp(S.login.placeholderTag));
});

test("verify sends consent only when ticked, then reports the session once", async () => {
  const { flow, calls, verified } = make();
  typeInto(byId(flow.view(), "login-phone"), "9876543210");
  await submit(flow);
  await flow.ready();
  typeInto(byId(flow.view(), "login-code"), "123 456");
  byId(flow.view(), "login-consent")?.on?.["change"]?.({ target: { checked: true } } as unknown as Event);
  await submit(flow);
  const verify = calls.find((c) => c.path === "/v1/auth/otp/verify");
  assert.deepEqual(verify?.json, { phone: "+919876543210", code: "123456", consent: { version: "v-test", accepted: true } });
  assert.equal(verified.length, 1);
});

test("verify without ticking sends no consent field", async () => {
  const { flow, calls } = make();
  typeInto(byId(flow.view(), "login-phone"), "9876543210");
  await submit(flow);
  await flow.ready();
  typeInto(byId(flow.view(), "login-code"), "123456");
  await submit(flow);
  assert.deepEqual(calls.find((c) => c.path === "/v1/auth/otp/verify")?.json, { phone: "+919876543210", code: "123456" });
});

test("consent_required shows the consent message and focuses the checkbox", async () => {
  const { flow } = make((c) => {
    if (c.path === "/v1/auth/otp/verify") throw new ApiError(422, "consent_required", "server text", "req_1");
    return ok(c);
  });
  typeInto(byId(flow.view(), "login-phone"), "9876543210");
  await submit(flow);
  await flow.ready();
  typeInto(byId(flow.view(), "login-code"), "123456");
  await submit(flow);
  const v = flow.view();
  assert.match(textOf(v), new RegExp(S.login.consentNeeded));
  assert.equal(flow.focusTarget(), "consent");
});

test("wrong code: error box with request id, code kept, focus on the error", async () => {
  const { flow, verified } = make((c) => {
    if (c.path === "/v1/auth/otp/verify") throw new ApiError(401, "invalid_or_expired_code", "That code did not work.", "req_77");
    return ok(c);
  });
  typeInto(byId(flow.view(), "login-phone"), "9876543210");
  await submit(flow);
  await flow.ready();
  typeInto(byId(flow.view(), "login-code"), "000000");
  await submit(flow);
  const v = flow.view();
  const alert = findAll(v, (n) => n.attrs?.["role"] === "alert")[0];
  assert.match(textOf(alert as VNode), /That code did not work/);
  assert.match(textOf(alert as VNode), /req_77/);
  assert.equal(flow.focusTarget(), "error");
  assert.equal(verified.length, 0);
  assert.equal(byId(v, "login-code")?.attrs?.["value"], "000000");
});

test("a short code is rejected locally", async () => {
  const { flow, calls } = make();
  typeInto(byId(flow.view(), "login-phone"), "9876543210");
  await submit(flow);
  await flow.ready();
  typeInto(byId(flow.view(), "login-code"), "123");
  await submit(flow);
  assert.equal(calls.filter((c) => c.path.endsWith("/verify")).length, 0);
  assert.equal(byId(flow.view(), "login-code")?.attrs?.["aria-invalid"], "true");
});

test("resend is enabled after retry_after and asks for a new code", async () => {
  let tick: (() => void) | undefined;
  const { api, calls } = fakeApi(ok);
  const flow = createLoginFlow(
    { api, onVerified: () => undefined, timers: { ...noTimers, setInterval: (fn: () => void) => { tick = fn; return 1; } } },
    () => undefined,
  );
  typeInto(byId(flow.view(), "login-phone"), "9876543210");
  await submit(flow);
  await flow.ready();
  for (let i = 0; i < 30; i++) tick?.();
  const resend = findAll(flow.view(), (n) => n.tag === "button" && textOf(n) === S.login.resend)[0];
  assert.equal(resend?.attrs?.["disabled"], undefined);
  await (resend?.on?.["click"]?.({} as Event) as unknown as Promise<void>);
  assert.equal(calls.filter((c) => c.path === "/v1/auth/otp/request").length, 2);
});

test("change number returns to step 1 with the phone kept and focus on it", async () => {
  const { flow } = make();
  typeInto(byId(flow.view(), "login-phone"), "9876543210");
  await submit(flow);
  await flow.ready();
  const change = findAll(flow.view(), (n) => n.tag === "button" && textOf(n) === S.login.changeNumber)[0];
  change?.on?.["click"]?.({} as Event);
  assert.ok(byId(flow.view(), "login-phone"));
  assert.equal(flow.focusTarget(), "phone");
});

test("consent load failure does not block sign-in of existing users", async () => {
  const { flow, verified } = make((c) => {
    if (c.path === "/v1/auth/consent") throw new ApiError(500, "service_unavailable", "", "req_c");
    return ok(c);
  });
  typeInto(byId(flow.view(), "login-phone"), "9876543210");
  await submit(flow);
  await flow.ready();
  assert.match(textOf(flow.view()), new RegExp(S.login.consentMissing));
  typeInto(byId(flow.view(), "login-code"), "123456");
  await submit(flow);
  assert.equal(verified.length, 1);
});

test("reauth mode hides consent and uses h2", async () => {
  const { flow } = make(ok, { mode: "reauth" });
  assert.equal(findAll(flow.view(), (n) => n.tag === "h1").length, 0);
  typeInto(byId(flow.view(), "login-phone"), "9876543210");
  await submit(flow);
  await flow.ready();
  assert.equal(byId(flow.view(), "login-consent"), undefined);
});

test("notice is shown on step 1", () => {
  const { flow } = make(ok, { notice: "Please sign in again." });
  assert.match(textOf(flow.view()), /Please sign in again/);
});

test("session store is in memory and clearable", () => {
  setSession({ user_id: "u1", expires_at: "x" });
  assert.equal(getSession()?.user_id, "u1");
  clearSession();
  assert.equal(getSession(), null);
});

test("login strings pass the forbidden wording gate", () => {
  const out: string[] = [];
  for (const v of Object.values(S.login)) out.push(typeof v === "function" ? (v as (n: number) => string)(3) : v);
  for (const s of out) assert.doesNotMatch(s, FORBIDDEN_WORDING);
});
