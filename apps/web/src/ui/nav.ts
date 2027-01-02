import type { Route } from "../router.js";
import { S } from "../strings.js";
import { h, type VNode } from "./h.js";

type Item = { label: string; hash: string; names: Route["name"][] };

const PUBLIC_ITEMS: Item[] = [{ label: S.common.home, hash: "#/", names: ["home"] }];
const PRIVATE_ITEMS: Item[] = [
  { label: S.common.documents, hash: "#/documents", names: ["documents", "document"] },
  { label: S.common.chat, hash: "#/chat", names: ["chat"] },
  { label: S.common.claims, hash: "#/claims", names: ["claims", "claim_new", "claim"] },
  { label: S.common.expenses, hash: "#/expenses", names: ["expenses"] },
  { label: S.common.account, hash: "#/account", names: ["account"] },
];

/** The navigation bar: links to hash routes only. The current page is marked with aria-current. */
export function navBar(route: Route, signedIn: boolean): VNode {
  const items = signedIn ? [...PUBLIC_ITEMS, ...PRIVATE_ITEMS] : [...PUBLIC_ITEMS, { label: S.common.signIn, hash: "#/login", names: ["login"] as Route["name"][] }];
  return h(
    "nav",
    { "aria-label": S.common.navLabel, class: "nav" },
    h("span", { class: "brand" }, S.common.appName),
    h(
      "ul",
      { class: "nav-list" },
      items.map((it) => h("li", {}, h("a", { href: it.hash, "aria-current": it.names.includes(route.name) ? "page" : null }, it.label))),
    ),
  );
}
