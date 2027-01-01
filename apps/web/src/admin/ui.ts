// Small pieces shared by the staff screens.
import { S } from "../strings.js";
import { errorBox } from "../ui/errorBox.js";
import { h, type Child, type VNode } from "../ui/h.js";
import { ALERT_ID, HEADING_ID, withId } from "../views/documents/context.js";
import { adminError, valueOf } from "./context.js";

export function page(title: string, error: unknown, ...children: Child[]): VNode {
  return h(
    "div",
    { class: "view view-admin" },
    h("h1", { id: HEADING_ID, tabindex: "-1" }, title),
    error !== null ? withId(errorBox(adminError(error)), ALERT_ID) : null,
    ...children,
  );
}

export const loading = (): VNode => h("p", { role: "status" }, S.common.loading);

export function input(id: string, label: string, value: string, set: (v: string) => void, type = "text"): VNode {
  return h("div", { class: "field" }, h("label", { for: id }, label), h("input", { id, type, value, autocomplete: "off", on: { input: (e) => set(valueOf(e)) } }));
}

export function select(id: string, label: string, value: string, options: readonly (readonly [string, string])[], set: (v: string) => void): VNode {
  return h(
    "div",
    { class: "field" },
    h("label", { for: id }, label),
    h("select", { id, on: { change: (e) => set(valueOf(e)) } }, options.map(([v, text]) => h("option", { value: v, selected: v === value }, text))),
  );
}
