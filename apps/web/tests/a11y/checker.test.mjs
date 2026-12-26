// The built-in VNode accessibility checker (no axe-core): a clean page passes, each broken variant fails.
import assert from "node:assert/strict";
import { test } from "node:test";
import { checkPage } from "../../tools/check-a11y.mjs";

const n = (tag, attrs = {}, ...children) => ({ tag, attrs, children });
const page = (...main) =>
  n("body", {},
    n("a", { class: "skip", href: "#/" }, "Skip to main content"),
    n("header", { id: "site-header" }, n("nav", { "aria-label": "Main" }, n("a", { href: "#/" }, "Ask"))),
    n("div", { id: "view" }, n("main", { id: "main" }, n("h1", {}, "Title"), ...main)));
const bad = (rule, ...main) => {
  const found = checkPage(page(...main));
  assert.ok(found.some((v) => v.startsWith(`${rule}:`)), `${rule} not found in ${JSON.stringify(found)}`);
};

test("a clean page has no violations", () => {
  const ok = page(
    n("label", { for: "a" }, "A"), n("input", { id: "a" }),
    n("label", { class: "check" }, n("input", { type: "checkbox" }), "B"),
    n("button", { type: "button" }, "Go"), n("button", { "aria-label": "Close" }),
    n("h2", {}, "Sub"), n("div", { class: "error", role: "alert" }, n("p", {}, "x")),
    n("fieldset", {}, n("legend", {}, "L")),
  );
  assert.deepEqual(checkPage(ok), []);
});

test("broken variants", () => {
  bad("h1-count", n("h1", {}, "Again"));
  bad("heading-order", n("h3", {}, "Skipped level"));
  bad("input-label", n("input", { id: "a" }));
  bad("input-label", n("textarea", {}));
  bad("input-label", n("select", { "aria-label": "no visible label" }));
  bad("button-name", n("button", {}));
  bad("button-name", n("a", { href: "#/x" }));
  bad("image", n("img", { alt: "x" }));
  bad("image", n("svg", {}));
  bad("tabindex", n("div", { tabindex: "2" }, "x"));
  bad("error-role", n("div", { class: "error" }, "x"));
  bad("error-role", n("p", { class: "field-error", id: "e" }, "x"));
  bad("broken-ref", n("label", { for: "nothing" }, "x"));
  bad("broken-ref", n("div", { "aria-describedby": "nothing" }, "x"));
  bad("duplicate-id", n("div", { id: "d" }), n("div", { id: "d" }));
  bad("fieldset-legend", n("fieldset", {}));
  bad("progress-name", n("progress", {}));
  bad("landmark", n("main", {}, "second main"));
  bad("nav-name", n("nav", {}, "x"));
});

test("missing header, main or skip link", () => {
  const found = checkPage(n("body", {}, n("h1", {}, "t")));
  for (const what of ["header", "main", "nav", "skip link"]) assert.ok(found.some((v) => v.includes(what)), what);
});
