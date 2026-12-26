// Read helpers for VNode trees. Used by view tests and the structure checks, never by the browser path.
import type { VNode } from "./h.js";

export function textOf(node: VNode | string): string {
  if (typeof node === "string") return node;
  return (node.children ?? []).map(textOf).join("");
}

export function findAll(node: VNode | string, pred: (n: VNode) => boolean, out: VNode[] = []): VNode[] {
  if (typeof node === "string") return out;
  if (pred(node)) out.push(node);
  for (const c of node.children ?? []) findAll(c, pred, out);
  return out;
}

export function headings(node: VNode): { level: number; text: string }[] {
  return findAll(node, (n) => /^h[1-6]$/.test(n.tag)).map((n) => ({ level: Number(n.tag.slice(1)), text: textOf(n) }));
}
