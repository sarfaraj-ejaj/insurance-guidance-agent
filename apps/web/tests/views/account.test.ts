import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError } from "../../src/api/errors.js";
import { FORBIDDEN_WORDING, S } from "../../src/strings.js";
import { findAll, textOf } from "../../src/ui/query.js";
import type { VNode } from "../../src/ui/h.js";
import { createAccountView } from "../../src/views/account/index.js";
import type { Api } from "../../src/views/login/index.js";
import { getSession, setSession } from "../../src/views/login/session.js";

type Call = { method: string; path: string; json: unknown };
const noTimers = { setInterval: () => 0, clearInterval: () => undefined };

function setup(handler: (c: Call, n: number) => unknown) {
  const calls: Call[] = [];
  const api = (async (method: string, path: string, opts?: { json?: unknown }) => {
    const c = { method, path, json: opts?.json };
    calls.push(c);
    return handler(c, calls.filter((x) => x.method === method && x.path === path).length);
  }) as Api;
  const out: string[] = [];
  const view = createAccountView({ api, timers: noTimers, onSignedOut: (why) => out.push(why) }, () => undefined);
  return { view, calls, out };
}

const button = (n: VNode, text: string) => findAll(n, (x) => x.tag === "button" && textOf(x) === text)[0];
const click = async (b: VNode | undefined) => {
  assert.ok(b, "button missing");
  await (b.on?.["click"]?.({} as Event) as unknown as Promise<void>);
};
const byId = (n: VNode, id: string) => findAll(n, (x) => x.attrs?.["id"] === id)[0];
const typeInto = (n: VNode | undefined, value: string) => n?.on?.["input"]?.({ target: { value } } as unknown as Event);
const submit = async (n: VNode) => {
  const form = findAll(n, (x) => x.tag === "form")[0];
  await (form?.on?.["submit"]?.({ preventDefault() {} } as unknown as Event) as unknown as Promise<void>);
};

const base = (c: Call): unknown => {
  if (c.path === "/v1/auth/me") return { user_id: "u1" };
  if (c.path === "/v1/auth/otp/request") return { status: "accepted", retry_after: 0 };
  if (c.path === "/v1/auth/otp/verify") return { user_id: "u1", new_user: false, expires_at: "2030-01-01T00:00:00Z" };
  return { status: "ok" };
};

test("loads me, shows one h1 and the actions", async () => {
  const { view, calls } = setup(base);
  await view.load();
  const v = view.view();
  assert.equal(findAll(v, (n) => n.tag === "h1").length, 1);
  assert.equal(calls[0]?.path, "/v1/auth/me");
  assert.match(textOf(v), new RegExp(S.account.signedInAs));
  for (const t of [S.account.logout, S.account.logoutAll, S.account.deleteAccount]) assert.ok(button(v, t), t);
});

test("me failure shows the error box with reference", async () => {
  const { view } = setup(() => {
    throw new ApiError(500, "service_unavailable", "", "req_5");
  });
  await view.load();
  assert.match(textOf(view.view()), /req_5/);
});

test("logout posts, clears memory session and reports", async () => {
  setSession({ user_id: "u1", expires_at: "x" });
  const { view, calls, out } = setup(base);
  await view.load();
  await click(button(view.view(), S.account.logout));
  assert.deepEqual(calls.at(-1), { method: "POST", path: "/v1/auth/logout", json: undefined });
  assert.equal(getSession(), null);
  assert.deepEqual(out, ["signed_out"]);
});

test("logout-all posts to logout-all", async () => {
  const { view, calls, out } = setup(base);
  await view.load();
  await click(button(view.view(), S.account.logoutAll));
  assert.equal(calls.at(-1)?.path, "/v1/auth/logout-all");
  assert.deepEqual(out, ["signed_out"]);
});

test("delete needs a confirm step, which can be cancelled", async () => {
  const { view, calls } = setup(base);
  await view.load();
  await click(button(view.view(), S.account.deleteAccount));
  const v = view.view();
  assert.match(textOf(v), new RegExp(S.account.deleteWarning.slice(0, 30)));
  assert.equal(calls.filter((c) => c.method === "DELETE").length, 0);
  await click(button(v, S.common.cancel));
  assert.ok(button(view.view(), S.account.deleteAccount));
});

test("delete succeeds directly when the session is fresh", async () => {
  setSession({ user_id: "u1", expires_at: "x" });
  const { view, calls, out } = setup(base);
  await view.load();
  await click(button(view.view(), S.account.deleteAccount));
  await click(button(view.view(), S.account.deleteConfirm));
  assert.equal(calls.filter((c) => c.method === "DELETE").length, 1);
  assert.equal(getSession(), null);
  assert.deepEqual(out, ["deleted"]);
});

test("reauth_required shows the login component, then repeats the delete once", async () => {
  const { view, calls, out } = setup((c, n) => {
    if (c.method === "DELETE" && n === 1) throw new ApiError(401, "reauth_required", "x", "req_9");
    return base(c);
  });
  await view.load();
  await click(button(view.view(), S.account.deleteAccount));
  await click(button(view.view(), S.account.deleteConfirm));
  let v = view.view();
  assert.ok(byId(v, "login-phone"), "login form embedded");
  assert.equal(findAll(v, (n) => n.tag === "h1").length, 1, "still one h1");
  typeInto(byId(v, "login-phone"), "9876543210");
  await submit(v);
  v = view.view();
  typeInto(byId(v, "login-code"), "123456");
  await submit(v);
  await view.settled();
  const dels = calls.filter((c) => c.method === "DELETE");
  assert.equal(dels.length, 2);
  assert.deepEqual(out, ["deleted"]);
  assert.equal(calls.some((c) => c.path === "/v1/auth/otp/verify" && JSON.stringify(c.json).includes("consent")), false);
});

test("a failed delete shows the error and no sign-out", async () => {
  const { view, out } = setup((c) => {
    if (c.method === "DELETE") throw new ApiError(500, "service_unavailable", "", "req_d");
    return base(c);
  });
  await view.load();
  await click(button(view.view(), S.account.deleteAccount));
  await click(button(view.view(), S.account.deleteConfirm));
  assert.match(textOf(view.view()), /req_d/);
  assert.deepEqual(out, []);
});

test("account strings pass the forbidden wording gate", () => {
  for (const v of Object.values(S.account)) assert.doesNotMatch(String(v), FORBIDDEN_WORDING);
});
