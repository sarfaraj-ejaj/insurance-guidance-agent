import assert from "node:assert/strict";
import { test } from "node:test";
import { parseRoute, routeToHash, requiresAuth, startRouter, type Route } from "../src/router.js";

test("parseRoute covers every screen", () => {
  assert.deepEqual(parseRoute(""), { name: "home" });
  assert.deepEqual(parseRoute("#/"), { name: "home" });
  assert.deepEqual(parseRoute("#/login"), { name: "login" });
  assert.deepEqual(parseRoute("#/documents"), { name: "documents" });
  assert.deepEqual(parseRoute("#/documents/doc_x1"), { name: "document", id: "doc_x1" });
  assert.deepEqual(parseRoute("#/chat"), { name: "chat" });
  assert.deepEqual(parseRoute("#/claims"), { name: "claims" });
  assert.deepEqual(parseRoute("#/claims/new"), { name: "claim_new" });
  assert.deepEqual(parseRoute("#/claims/clm_0123abcd"), { name: "claim", id: "clm_0123abcd" });
  assert.deepEqual(parseRoute("#/account"), { name: "account" });
  assert.deepEqual(parseRoute("#/expenses"), { name: "expenses" });
  assert.equal(requiresAuth({ name: "expenses" }), true);
});

test("unknown paths, odd ids, query strings and extra segments are not found", () => {
  for (const h of ["#/nope", "#/documents/a b", "#/documents/<x>", "#/documents/x/y", "#/claims/new/x", "#/documents/" + "a".repeat(65)]) {
    assert.equal(parseRoute(h).name, "not_found", h);
  }
  assert.equal(parseRoute("#/login?phone=123").name, "login");
});

test("routeToHash round-trips", () => {
  const routes: Route[] = [{ name: "home" }, { name: "login" }, { name: "documents" }, { name: "document", id: "d_1" }, { name: "chat" }, { name: "claims" }, { name: "claim_new" }, { name: "claim", id: "c-1" }, { name: "account" }, { name: "expenses" }];
  for (const r of routes) assert.deepEqual(parseRoute(routeToHash(r)), r);
});

test("only home and login are public", () => {
  assert.equal(requiresAuth({ name: "home" }), false);
  assert.equal(requiresAuth({ name: "login" }), false);
  assert.equal(requiresAuth({ name: "documents" }), true);
  assert.equal(requiresAuth({ name: "chat" }), true);
});

test("startRouter calls back now and on hashchange; stop removes the listener", () => {
  let hash = "#/documents";
  const box: { handler: (() => void) | null } = { handler: null };
  const win = {
    location: { get hash() { return hash; } },
    addEventListener: (_t: string, fn: () => void) => { box.handler = fn; },
    removeEventListener: () => { box.handler = null; },
  };
  const seen: string[] = [];
  const stop = startRouter(win, (r) => seen.push(r.name));
  hash = "#/chat";
  box.handler?.();
  stop();
  assert.equal(box.handler, null);
  assert.deepEqual(seen, ["documents", "chat"]);
});
