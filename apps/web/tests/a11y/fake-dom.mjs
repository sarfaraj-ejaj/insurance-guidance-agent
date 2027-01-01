// Just enough DOM for the real shell and views to run in Node. Elements have the VNode shape
// ({tag, attrs, children}) so checkPage() reads the rendered page directly. Text nodes are strings.
import { readFileSync } from "node:fs";

export class El {
  constructor(tag) {
    this.tag = tag;
    this.attrs = {};
    this.children = [];
    this.on = {};
    this.hidden = false;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  hasAttribute(k) { return k in this.attrs; }
  append(...n) { this.children.push(...n); }
  replaceChildren(...n) { this.children = n; }
  addEventListener(type, fn) { this.on[type] = fn; }
  focus() {}
}

export function walk(node, out = []) {
  if (typeof node === "string") return out;
  out.push(node);
  for (const c of node.children) walk(c, out);
  return out;
}
export const textOf = (node) => (typeof node === "string" ? node : node.children.map(textOf).join(" "));

/** The skeleton of public/index.html (read from the file, so a lost landmark there is seen). */
export function fakeDocument(page = "../../public/index.html") {
  const html = readFileSync(new URL(page, import.meta.url), "utf8");
  const body = new El("body");
  const inner = /<body>([\s\S]*)<\/body>/.exec(html)[1].replace(/<noscript>[\s\S]*?<\/noscript>/g, "");
  for (const m of inner.matchAll(/<([a-z]+)([^>]*)>([^<]*)<\/\1>/g)) {
    const el = new El(m[1]);
    for (const a of m[2].matchAll(/([a-z-]+)="([^"]*)"/g)) el.setAttribute(a[1], a[2]);
    if (m[3] !== "") el.append(m[3]);
    body.append(el);
  }
  const byId = (id) => walk(body).find((e) => e.attrs.id === id) ?? null;
  return {
    body,
    hidden: false,
    createElement: (t) => new El(t),
    createTextNode: (s) => s,
    getElementById: byId,
    querySelector(sel) {
      if (sel === "#view h1") return walk(byId("view")).find((e) => e.tag === "h1") ?? null;
      if (sel.startsWith(".")) return walk(body).find((e) => (e.attrs.class ?? "").split(" ").includes(sel.slice(1))) ?? null;
      return null;
    },
  };
}
