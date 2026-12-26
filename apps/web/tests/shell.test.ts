import assert from "node:assert/strict";
import { test } from "node:test";
import { createShell, type Mounts, type ShellEnv } from "../src/shell.js";
import { S } from "../src/strings.js";
import type { DomDocument } from "../src/ui/h.js";
import { clearSession, getSession, setSession } from "../src/views/login/index.js";

class El {
  tag: string;
  attrs = new Map<string, string>();
  kids: El[] = [];
  focused = 0;
  hidden = false;
  constructor(tag: string) { this.tag = tag; }
  setAttribute(k: string, v: string): void { this.attrs.set(k, v); }
  hasAttribute(k: string): boolean { return this.attrs.has(k); }
  append(...n: El[]): void { this.kids.push(...n); }
  replaceChildren(...n: El[]): void { this.kids = n; }
  addEventListener(): void {}
  focus(): void { this.focused += 1; }
  find(pred: (e: El) => boolean): El | null {
    if (pred(this)) return this;
    for (const k of this.kids) { const f = k.find(pred); if (f) return f; }
    return null;
  }
}
const domDoc: DomDocument = {
  createElement: (t) => new El(t) as never,
  createTextNode: () => new El("#text") as never,
};

function setup(hash = "#/", checkSession?: () => Promise<{ user_id: string }>) {
  const header = new El("header");
  const view = new El("div");
  const page = new El("body");
  page.kids = [header, view];
  header.attrs.set("id", "site-header");
  view.attrs.set("id", "view");
  const win = { location: { hash }, handler: null as (() => void) | null, addEventListener(_t: string, fn: () => void) { this.handler = fn; }, removeEventListener() {} };
  const calls: string[] = [];
  const queue: (() => void)[] = [];
  const spy = (name: string) => (...a: unknown[]) => { calls.push(`${name}${a.length > 1 && typeof a[1] === "string" ? ":" + a[1] : ""}`); return () => { calls.push(`dispose:${name}`); }; };
  const logins: { notice?: string }[] = [];
  const mounts: Partial<Mounts> = {
    home: spy("home"),
    chat: spy("chat"),
    documents: spy("documents"),
    claims: spy("claims"),
    claimNew: spy("claimNew"),
    claim: spy("claim") as Mounts["claim"],
    login: (_r, deps) => { logins.push(deps.notice === undefined ? {} : { notice: deps.notice }); return () => {}; },
  };
  const env: ShellEnv = {
    doc: {
      getElementById: (id) => page.find((e) => e.attrs.get("id") === id) as never,
      querySelector: () => (view.find((e) => e.tag === "h1") as never),
      hidden: false,
    },
    domDoc,
    win: win as never,
    later: (fn) => queue.push(fn),
    mounts,
    ...(checkSession ? { checkSession } : {}),
  };
  const shell = createShell(env);
  return { shell, win, calls, queue, logins, view };
}

test("claim routes mount their views and dispose on route change", () => {
  setSession({ user_id: "u1", expires_at: "" });
  const s = setup();
  s.shell.show({ name: "claims" });
  s.shell.show({ name: "claim_new" });
  s.shell.show({ name: "claim", id: "clm_1" });
  s.shell.show({ name: "documents" });
  assert.deepEqual(s.calls, ["claims", "dispose:claims", "claimNew", "dispose:claimNew", "claim:clm_1", "dispose:claim", "documents"]);
  clearSession();
});

test("a protected route without a session goes to #/login with the notice", () => {
  clearSession();
  const s = setup("#/claims");
  s.shell.show({ name: "claims" });
  assert.equal(s.win.location.hash, "#/login");
  s.win.handler?.(); // the hash change the browser would fire
  s.shell.show({ name: "login" });
  assert.equal(s.logins.at(-1)?.notice, S.errors.signInAgain);
  assert.deepEqual(s.calls, []);
});

test("a 401 after start clears the session and shows the notice on the login screen", async () => {
  setSession({ user_id: "u1", expires_at: "" });
  const s = setup("#/documents", () => Promise.resolve({ user_id: "u1" }));
  await s.shell.start();
  assert.equal(s.shell.current().name, "documents");
  s.shell.onUnauthenticated();
  assert.equal(getSession(), null);
  assert.equal(s.win.location.hash, "#/login");
  s.shell.show({ name: "login" });
  assert.equal(s.logins.at(-1)?.notice, S.errors.signInAgain);
});

test("the first session check failing is not a session expiry (no redirect, no notice)", async () => {
  clearSession();
  const s = setup("#/", () => Promise.reject(new Error("401")));
  s.shell.onUnauthenticated(); // before start
  assert.equal(s.win.location.hash, "#/");
  await s.shell.start();
  assert.equal(s.shell.current().name, "home");
  assert.equal(s.logins.length, 0);
});

test("focus moves to the heading after each route change", () => {
  setSession({ user_id: "u1", expires_at: "" });
  const s = setup();
  s.shell.show({ name: "not_found" });
  assert.equal(s.queue.length, 1);
  s.queue.shift()?.();
  const h1 = s.view.find((e) => e.tag === "h1");
  assert.ok(h1);
  assert.equal(h1.attrs.get("id"), "view-heading");
  assert.equal(h1.focused, 1);
  clearSession();
});
