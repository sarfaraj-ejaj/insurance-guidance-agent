// The shell: navigation, session check, and one mount per route. Every dependency on the browser is
// injected (`ShellEnv`) so the routing, 401 redirect and focus behaviour run in plain Node tests.
import { api as realApi, setUnauthenticatedHandler } from "./api/client.js";
import { navigate, requiresAuth, startRouter, type Route, type RouterWindow } from "./router.js";
import { S } from "./strings.js";
import { h, render, type DomDocument, type DomNode } from "./ui/h.js";
import { navBar } from "./ui/nav.js";
import { mountAccount } from "./views/account/index.js";
import { mountClaim } from "./views/claim/index.js";
import { defaultChatDeps } from "./views/chat/deps.js";
import { mountPrivateChat, mountPublicChat } from "./views/chat/index.js";
import { mountClaims, mountNewClaim } from "./views/claims/index.js";
import { mountDocument } from "./views/document/index.js";
import { HEADING_ID, type ViewContext } from "./views/documents/context.js";
import { mountDocuments } from "./views/documents/index.js";
import { mountExpenses } from "./views/expenses/index.js";
import { clearSession, getSession, mountLogin, onSessionChange, setSession, type LoginDeps } from "./views/login/index.js";
import type { ClaimViewContext } from "./views/claim/shared.js";

type Stop = () => void;

export type Mounts = {
  home(root: DomNode): Stop;
  chat(root: DomNode): Stop;
  login(root: DomNode, deps: LoginDeps): Stop;
  account(root: DomNode, onSignedOut: (reason: "signed_out" | "deleted") => void): Stop;
  documents(ctx: ViewContext): Stop;
  document(ctx: ViewContext, id: string): Stop;
  claims(ctx: ClaimViewContext): Stop;
  claimNew(ctx: ClaimViewContext): Stop;
  claim(ctx: ClaimViewContext, id: string): Stop;
  expenses(ctx: ViewContext): Stop;
};

type El = DomNode & { focus?(): void; hasAttribute?(n: string): boolean; setAttribute?(n: string, v: string): void; hidden?: boolean };

export type ShellEnv = {
  doc: { getElementById(id: string): El | null; querySelector(sel: string): El | null; hidden: boolean };
  domDoc?: DomDocument;
  win: RouterWindow;
  later(fn: () => void): void;
  mounts?: Partial<Mounts>;
  /** The session check at start (default: GET /v1/auth/me). Rejects when signed out. */
  checkSession?: () => Promise<{ user_id: string }>;
};

export function defaultMounts(): Mounts {
  const stop = (v: { dispose(): void }): Stop => () => v.dispose();
  return {
    home: (root) => mountPublicChat(root, defaultChatDeps()),
    chat: (root) => mountPrivateChat(root, defaultChatDeps()),
    login: (root, deps) => stop(mountLogin(root, deps)),
    account: (root, onSignedOut) => stop(mountAccount(root, { api: realApi, onSignedOut })),
    documents: (ctx) => stop(mountDocuments(ctx)),
    document: (ctx, id) => stop(mountDocument(ctx, id)),
    claims: (ctx) => stop(mountClaims(ctx)),
    claimNew: (ctx) => stop(mountNewClaim(ctx)),
    claim: (ctx, id) => stop(mountClaim(ctx, id)),
    expenses: (ctx) => stop(mountExpenses(ctx)),
  };
}

export function createShell(env: ShellEnv) {
  const mounts: Mounts = { ...defaultMounts(), ...env.mounts };
  const header = env.doc.getElementById("site-header");
  const view = env.doc.getElementById("view");
  let current: Route = { name: "home" };
  let dispose: Stop | null = null;
  let controller: AbortController | null = null;
  let notice: string | undefined;
  let started = false;

  const draw = (root: DomNode, node: Parameters<typeof render>[1]): void => render(root, node, env.domDoc);

  function drawNav(): void {
    if (header !== null) draw(header, navBar(current, getSession() !== null));
  }

  function goLogin(why?: string): void {
    notice = why;
    if (env.win.location.hash === "#/login") show({ name: "login" });
    else navigate(env.win, { name: "login" });
  }

  function focusHeading(): void {
    env.later(() => {
      const el = env.doc.getElementById(HEADING_ID) ?? env.doc.querySelector("#view h1");
      if (el === null) return;
      if (el.hasAttribute?.("tabindex") !== true) el.setAttribute?.("tabindex", "-1");
      el.focus?.();
    });
  }

  function context(content: DomNode, signal: AbortSignal): ClaimViewContext {
    return {
      update: (node) => draw(content, node),
      focus: (id) => env.doc.getElementById(id)?.focus?.(),
      signal,
      visible: () => !env.doc.hidden,
      navigate: (hash) => {
        env.win.location.hash = hash;
      },
    };
  }

  function show(route: Route): void {
    dispose?.();
    dispose = null;
    controller?.abort();
    const ctl = new AbortController();
    controller = ctl;
    current = route;
    drawNav();
    if (view === null) return;
    if (requiresAuth(route) && getSession() === null) {
      goLogin(S.errors.signInAgain);
      return;
    }
    // Chat views draw their own main#main; every other screen gets one here (one main per page).
    const own = route.name === "home" || route.name === "chat";
    let content: DomNode = view;
    if (!own) {
      draw(view, h("main", { id: "main", tabindex: "-1" }, h("div", { id: "content" })));
      content = env.doc.getElementById("content") ?? view;
    }
    const ctx = (): ClaimViewContext => context(content, ctl.signal);
    switch (route.name) {
      case "home": dispose = mounts.home(view); break;
      case "chat": dispose = mounts.chat(view); break;
      case "login": {
        const n = notice;
        notice = undefined;
        dispose = mounts.login(content, {
          api: realApi,
          ...(n !== undefined ? { notice: n } : {}),
          onVerified: () => navigate(env.win, { name: "documents" }),
        });
        break;
      }
      case "account":
        dispose = mounts.account(content, (reason) => {
          clearSession();
          goLogin(reason === "signed_out" ? S.account.signedOut : undefined);
        });
        break;
      case "documents": dispose = mounts.documents(ctx()); break;
      case "document": dispose = mounts.document(ctx(), route.id); break;
      case "claims": dispose = mounts.claims(ctx()); break;
      case "claim_new": dispose = mounts.claimNew(ctx()); break;
      case "claim": dispose = mounts.claim(ctx(), route.id); break;
      case "expenses": dispose = mounts.expenses(ctx()); break;
      case "not_found":
        draw(content, h("h1", { id: HEADING_ID, tabindex: "-1" }, S.common.notFoundTitle));
        break;
    }
    focusHeading();
  }

  /** What the API client calls on 401 unauthenticated. */
  function onUnauthenticated(): void {
    clearSession();
    if (!started) return; // the first /me check: a signed-out visitor is normal, not an expiry
    goLogin(S.errors.signInAgain);
  }

  async function start(): Promise<void> {
    setUnauthenticatedHandler(onUnauthenticated);
    onSessionChange(drawNav);
    try {
      const me = await (env.checkSession ?? (() => realApi<{ user_id: string }>("GET", "/v1/auth/me")))();
      setSession({ user_id: me.user_id, expires_at: "" });
    } catch {
      clearSession(); // signed out or offline: protected routes go to the login screen
    }
    started = true;
    startRouter(env.win, show);
  }

  return { show, start, onUnauthenticated, current: () => current };
}
