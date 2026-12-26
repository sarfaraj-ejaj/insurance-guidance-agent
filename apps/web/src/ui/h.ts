// A tiny renderer. Views return a VNode tree (plain data, testable in Node with no DOM). `mount` and
// `render` are the only code that touches `document`, and they use createElement, createTextNode,
// setAttribute and addEventListener only: no HTML string is ever parsed (no HTML-string sinks at all),
// so server text (answers, quotes, field values) can never become markup.

export type Attr = string | number | boolean | null | undefined;
export type Handlers = Record<string, (event: Event) => void>;
export type RefFn = (el: Element) => void;

export type VNode = {
  tag: string;
  attrs?: Record<string, string | boolean>;
  children?: (VNode | string)[];
  on?: Handlers;
  ref?: RefFn;
};

export type HProps = { on?: Handlers; ref?: RefFn } & { [name: string]: Attr | Handlers | RefFn };
export type Child = VNode | string | number | null | undefined | false | Child[];

const BAD_TAGS = new Set(["script", "style", "iframe", "frame", "object", "embed", "link", "meta", "base", "img", "svg", "math", "template", "portal"]);
const ATTR_NAME = /^[a-zA-Z][a-zA-Z0-9-]*$/;
const NEVER_ATTR = new Set(["style", "srcdoc", "src", "srcset", "action", "formaction", "data", "ping", "xlink:href"]);

function checkAttr(name: string, value: string | boolean): void {
  if (!ATTR_NAME.test(name)) throw new Error("h: invalid attribute name");
  const n = name.toLowerCase();
  if (n.startsWith("on") || NEVER_ATTR.has(n)) throw new Error(`h: attribute not allowed: ${n}`);
  if (n === "tabindex" && Number(value) > 0) throw new Error("h: tabindex above 0 is not allowed");
  // The only links are hash routes (no external links, no javascript: URLs).
  if (n === "href" && !(typeof value === "string" && value.startsWith("#"))) throw new Error("h: href must be a hash route");
}

function isVNode(x: unknown): x is VNode {
  return typeof x === "object" && x !== null && typeof (x as VNode).tag === "string";
}

function isChild(x: unknown): x is Child {
  return x === null || x === undefined || x === false || typeof x === "string" || typeof x === "number" || Array.isArray(x) || isVNode(x);
}

function flatten(list: Child[], out: (VNode | string)[]): void {
  for (const c of list) {
    if (c === null || c === undefined || c === false) continue;
    if (Array.isArray(c)) flatten(c, out);
    else if (typeof c === "number") out.push(String(c));
    else out.push(c);
  }
}

/** h(tag, attrs?, ...children). Strings become text nodes. `on` and `ref` are reserved keys. */
export function h(tag: string, ...rest: [HProps | Child, ...Child[]] | []): VNode {
  const t = tag.toLowerCase();
  if (!ATTR_NAME.test(t) || BAD_TAGS.has(t)) throw new Error(`h: tag not allowed: ${t}`);
  const node: VNode = { tag: t };
  let childArgs: Child[] = rest as Child[];
  const first = rest[0];
  if (first !== undefined && !isChild(first)) {
    const props = first as HProps;
    const attrs: Record<string, string | boolean> = {};
    for (const [k, v] of Object.entries(props)) {
      if (k === "on") node.on = v as Handlers;
      else if (k === "ref") node.ref = v as RefFn;
      else if (v === undefined || v === null || v === false) continue;
      else {
        const value = v === true ? true : String(v);
        checkAttr(k, value);
        attrs[k] = value;
      }
    }
    if (Object.keys(attrs).length > 0) node.attrs = attrs;
    childArgs = rest.slice(1) as Child[];
  }
  const kids: (VNode | string)[] = [];
  flatten(childArgs, kids);
  if (kids.length > 0) node.children = kids;
  return node;
}

// ---- the only code that touches a document ------------------------------------------------------

export type DomNode = {
  append(...nodes: never[]): void;
  replaceChildren(...nodes: never[]): void;
};
export type DomElement = DomNode & {
  setAttribute(name: string, value: string): void;
  addEventListener(type: string, fn: (event: Event) => void): void;
};
export type DomDocument = {
  createElement(tag: string): DomElement;
  createTextNode(text: string): unknown;
};

export function mount(node: VNode | string, doc: DomDocument = globalThis.document as unknown as DomDocument): unknown {
  if (typeof node === "string") return doc.createTextNode(node);
  const el = doc.createElement(node.tag);
  for (const [k, v] of Object.entries(node.attrs ?? {})) el.setAttribute(k, v === true ? "" : v === false ? "" : v);
  for (const [type, fn] of Object.entries(node.on ?? {})) el.addEventListener(type, fn);
  for (const child of node.children ?? []) (el.append as (...n: unknown[]) => void)(mount(child, doc));
  node.ref?.(el as unknown as Element);
  return el;
}

/** Replace everything inside `root` with the rendered tree. */
export function render(root: DomNode, node: VNode | string, doc?: DomDocument): void {
  (root.replaceChildren as (...n: unknown[]) => void)(mount(node, doc));
}
