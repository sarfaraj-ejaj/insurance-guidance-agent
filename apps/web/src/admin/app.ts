// The staff shell: session gate, hash routes and navigation. Browser dependencies are injected.
import { describeError, isAbort } from "../api/errors.js";
import { admin as A } from "../strings/admin.js";
import { S } from "../strings.js";
import { startRouter, type RouterWindow } from "../router.js";
import { h, render, type DomDocument, type DomNode, type VNode } from "../ui/h.js";
import { HEADING_ID, type ApiCall, type ViewHandle } from "../views/documents/context.js";
import { roleLabel, type AdminContext } from "./context.js";
import type { StaffOut } from "./types.js";
import { mountAudit } from "./views/audit.js";
import { mountDiff } from "./views/diff.js";
import { mountDocument, mountDocuments } from "./views/documents.js";
import { mountLogin } from "./views/login.js";
import { mountQueue } from "./views/queue.js";
import { mountVersion } from "./views/version.js";

export type AdminRoute =
  | { name: "queue" }
  | { name: "documents" }
  | { name: "document"; id: string }
  | { name: "version"; id: string }
  | { name: "diff"; id: string }
  | { name: "audit" }
  | { name: "not_found" };

// Library ids may hold dots; "." and ".." alone are refused.
const ID = /^(?!\.+$)[A-Za-z0-9._-]{1,200}$/;

export function parseAdminRoute(hash: string): AdminRoute {
  const [a, b, c, ...rest] = hash.replace(/^#\/?/, "").replace(/\?.*$/, "").replace(/\/$/, "").split("/");
  if (rest.length === 0 && c === undefined) {
    if (a === "" || a === undefined) return { name: "queue" };
    if (b === undefined && a === "documents") return { name: "documents" };
    if (b === undefined && a === "audit") return { name: "audit" };
  }
  if (b !== undefined && ID.test(b) && rest.length === 0) {
    if (a === "documents" && c === undefined) return { name: "document", id: b };
    if (a === "versions" && c === undefined) return { name: "version", id: b };
    if (a === "versions" && c === "diff") return { name: "diff", id: b };
  }
  return { name: "not_found" };
}

type El = DomNode & { focus?(): void };

export type AdminEnv = {
  doc: { getElementById(id: string): El | null };
  domDoc?: DomDocument;
  win: RouterWindow;
  later(fn: () => void): void;
  api: ApiCall;
  openFile(path: string): void;
};

export function createAdmin(env: AdminEnv) {
  const header = env.doc.getElementById("site-header");
  const view = env.doc.getElementById("view");
  let staff: StaffOut | null = null;
  let handle: ViewHandle | null = null;
  let controller: AbortController | null = null;
  let stopRouter: (() => void) | null = null;
  let notice: string | undefined;

  const draw = (root: DomNode, node: VNode): void => render(root, node, env.domDoc);

  function navBar(route: AdminRoute): VNode {
    const link = (label: string, hash: string, name: AdminRoute["name"]): VNode =>
      h("li", {}, h("a", { href: hash, "aria-current": route.name === name ? "page" : null }, label));
    return h(
      "nav",
      { "aria-label": A.navLabel, class: "nav" },
      h("span", { class: "brand" }, A.appName),
      staff === null
        ? null
        : h("ul", { class: "nav-list" }, link(A.nav.queue, "#/", "queue"), link(A.nav.documents, "#/documents", "documents"), link(A.nav.audit, "#/audit", "audit")),
      staff === null ? null : h("span", {}, A.signedInAs(staff.display_name, roleLabel(staff.role))),
      staff === null ? null : h("button", { type: "button", on: { click: () => void signOut() } }, A.nav.signOut),
    );
  }

  function show(): void {
    handle?.dispose();
    handle = null;
    controller?.abort();
    controller = new AbortController();
    const route = parseAdminRoute(env.win.location.hash);
    if (header !== null) draw(header, navBar(route));
    if (view === null) return;
    draw(view, h("main", { id: "main", tabindex: "-1" }, h("div", { id: "content" })));
    const content = env.doc.getElementById("content") ?? view;
    const base = {
      api: env.api,
      update: (node: VNode) => draw(content, node),
      focus: (id: string) => env.doc.getElementById(id)?.focus?.(),
      signal: controller.signal,
    };
    if (staff === null) {
      const n = notice;
      notice = undefined;
      handle = mountLogin(base, {
        ...(n !== undefined ? { notice: n } : {}),
        onSignedIn: (s) => {
          staff = s;
          show();
        },
      });
    } else {
      const ctx: AdminContext = {
        ...base,
        staff,
        navigate: (hash) => { env.win.location.hash = hash; },
        openFile: env.openFile,
      };
      switch (route.name) {
        case "queue": handle = mountQueue(ctx); break;
        case "documents": handle = mountDocuments(ctx); break;
        case "document": handle = mountDocument(ctx, route.id); break;
        case "version": handle = mountVersion(ctx, route.id); break;
        case "diff": handle = mountDiff(ctx, route.id); break;
        case "audit": handle = mountAudit(ctx); break;
        case "not_found": ctx.update(h("h1", { id: HEADING_ID, tabindex: "-1" }, S.common.notFoundTitle)); break;
      }
    }
    env.later(() => env.doc.getElementById(HEADING_ID)?.focus?.());
  }

  /** The server says the session is over (a failed sign-in also lands here and changes nothing). */
  function signedOut(): void {
    if (staff === null) return;
    staff = null;
    notice = S.errors.signInAgain;
    show();
  }

  async function signOut(): Promise<void> {
    try {
      await env.api<void>("POST", "/library/auth/logout");
    } catch (e) {
      // Still signed in on the server: say nothing false, leave the screen as it is.
      if (isAbort(e) || describeError(e).kind !== "unauthenticated") return;
    }
    staff = null;
    show();
  }

  async function start(): Promise<void> {
    try {
      staff = await env.api<StaffOut>("GET", "/library/auth/session");
    } catch {
      staff = null;
    }
    stopRouter = startRouter(env.win, () => show());
  }

  function stop(): void {
    stopRouter?.();
    handle?.dispose();
    controller?.abort();
  }

  return { start, stop, signedOut };
}
