import assert from "node:assert/strict";
import { test } from "node:test";
import { navBar } from "../src/ui/nav.js";
import { findAll, textOf } from "../src/ui/query.js";

test("signed out: ask and sign in only; links are hash routes", () => {
  const n = navBar({ name: "home" }, false);
  const links = findAll(n, (x) => x.tag === "a");
  assert.deepEqual(links.map((l) => l.attrs?.["href"]), ["#/", "#/login"]);
  assert.equal(links[0]?.attrs?.["aria-current"], "page");
});

test("signed in: every link is a hash route and the current one is marked", () => {
  const n = navBar({ name: "document", id: "d1" }, true);
  const links = findAll(n, (x) => x.tag === "a");
  assert.ok(links.length >= 5);
  for (const l of links) assert.match(String(l.attrs?.["href"]), /^#\//);
  const current = links.filter((l) => l.attrs?.["aria-current"] === "page");
  assert.equal(current.length, 1);
  assert.equal(textOf(current[0]!), "My documents");
});
