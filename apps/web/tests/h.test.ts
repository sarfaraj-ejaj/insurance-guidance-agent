import assert from "node:assert/strict";
import { test } from "node:test";
import { h, mount, render, type DomDocument } from "../src/ui/h.js";
import { findAll, headings, textOf } from "../src/ui/query.js";

class FakeNode {
  children: FakeNode[] = [];
  attrs = new Map<string, string>();
  listeners = new Map<string, (e: unknown) => void>();
  text: string | null = null;
  tag: string;
  constructor(tag: string) { this.tag = tag; }
  setAttribute(k: string, v: string): void { this.attrs.set(k, v); }
  append(...n: FakeNode[]): void { this.children.push(...n); }
  replaceChildren(...n: FakeNode[]): void { this.children = n; }
  addEventListener(t: string, fn: (e: unknown) => void): void { this.listeners.set(t, fn); }
}
const doc: DomDocument = {
  createElement: (t) => new FakeNode(t) as never,
  createTextNode: (s) => { const n = new FakeNode("#text"); n.text = s; return n as never; },
};

test("h builds a tree; strings are text, never markup", () => {
  const n = h("p", { class: "x" }, "<b>hi</b>", 3, null, false, ["a", h("em", {}, "b")]);
  assert.equal(n.tag, "p");
  assert.deepEqual(n.attrs, { class: "x" });
  assert.equal(n.children?.length, 4);
  assert.equal(textOf(n), "<b>hi</b>3ab");
});

test("h accepts children without attrs", () => {
  const n = h("div", "text", h("span", "x"));
  assert.equal(textOf(n), "textx");
});

test("h refuses unsafe attributes and tags", () => {
  assert.throws(() => h("p", { onclick: "x()" }));
  assert.throws(() => h("p", { style: "color:red" }));
  assert.throws(() => h("a", { href: "https://evil.example/" }));
  assert.throws(() => h("a", { href: "javascript:alert(1)" }));
  assert.throws(() => h("img", { src: "/x.png" }));
  assert.throws(() => h("form", { action: "/x" }));
  assert.throws(() => h("script"));
  assert.throws(() => h("iframe"));
  assert.throws(() => h("p", { "bad name": "x" }));
  assert.doesNotThrow(() => h("a", { href: "#/documents/doc_1" }));
});

test("mount uses the DOM API only: text nodes, attributes, listeners", () => {
  let clicked = 0;
  let refd = "";
  const tree = h(
    "button",
    { type: "button", disabled: true, hidden: false, on: { click: () => { clicked += 1; } }, ref: (el) => { refd = (el as unknown as FakeNode).tag; } },
    "Go <i>",
  );
  const el = mount(tree, doc) as unknown as FakeNode;
  assert.equal(el.tag, "button");
  assert.equal(el.attrs.get("type"), "button");
  assert.equal(el.attrs.get("disabled"), "");
  assert.equal(el.attrs.has("hidden"), false);
  assert.equal(el.children[0]?.text, "Go <i>");
  el.listeners.get("click")?.({});
  assert.equal(clicked, 1);
  assert.equal(refd, "button");
});

test("render replaces the children of the root", () => {
  const root = new FakeNode("main");
  root.children = [new FakeNode("old")];
  render(root as never, h("h1", "Title"), doc);
  assert.equal(root.children.length, 1);
  assert.equal(root.children[0]?.tag, "h1");
});

test("query helpers", () => {
  const t = h("main", h("h1", "A"), h("section", h("h2", "B"), h("p", "x")), h("h3", "C"));
  assert.deepEqual(headings(t), [
    { level: 1, text: "A" },
    { level: 2, text: "B" },
    { level: 3, text: "C" },
  ]);
  assert.equal(findAll(t, (n) => n.tag === "p").length, 1);
});
