// Account screen (D4): who am I, sign out, sign out everywhere, delete. Delete needs a fresh code:
// on 401 reauth_required the login component is embedded (mode "reauth") and the call is repeated once.
import { describeError } from "../../api/errors.js";
import type { Verified } from "../../api/types.js";
import { S } from "../../strings.js";
import { errorBox } from "../../ui/errorBox.js";
import { h, render, type DomNode, type VNode } from "../../ui/h.js";
import { createLoginFlow, type Api, type LoginFlow, type Timers } from "../login/index.js";
import { clearSession } from "../login/session.js";

export type SignedOutReason = "signed_out" | "deleted";

export type AccountDeps = {
  api: Api;
  /** The shell goes to #/login (with a notice) when this fires; the in-memory session is already cleared. */
  onSignedOut: (reason: SignedOutReason) => void;
  timers?: Timers;
};

type Phase = "loading" | "ready" | "confirm" | "reauth" | "working";
export type FocusTarget = "heading" | "error" | "confirm" | "login" | null;

export type AccountView = {
  view(): VNode;
  load(): Promise<void>;
  /** Resolves when any in-flight delete/reauth chain has finished. */
  settled(): Promise<void>;
  focusTarget(): FocusTarget;
  dispose(): void;
};

export function createAccountView(deps: AccountDeps, rerender: () => void): AccountView {
  let phase: Phase = "loading";
  let error: unknown = null;
  let focus: FocusTarget = null;
  let login: LoginFlow | null = null;
  let chain: Promise<void> = Promise.resolve();
  let disposed = false;

  const update = (target: FocusTarget): void => {
    focus = target;
    if (!disposed) rerender();
  };

  async function load(): Promise<void> {
    phase = "loading";
    error = null;
    update(null);
    try {
      await deps.api("GET", "/v1/auth/me");
      phase = "ready";
      update(null);
    } catch (e) {
      phase = "ready";
      error = e;
      update("error");
    }
  }

  async function leave(path: string): Promise<void> {
    phase = "working";
    error = null;
    update(null);
    try {
      await deps.api("POST", path);
      clearSession();
      deps.onSignedOut("signed_out");
    } catch (e) {
      phase = "ready";
      error = e;
      update("error");
    }
  }

  async function remove(): Promise<void> {
    phase = "working";
    error = null;
    update(null);
    try {
      await deps.api("DELETE", "/v1/auth/account");
      clearSession();
      deps.onSignedOut("deleted");
    } catch (e) {
      const needsCode = describeError(e).kind === "reauth";
      if (needsCode) startReauth();
      else {
        phase = "ready";
        error = e;
        update("error");
      }
    }
  }

  function startReauth(): void {
    login?.dispose();
    phase = "reauth";
    login = createLoginFlow(
      {
        api: deps.api,
        mode: "reauth",
        ...(deps.timers ? { timers: deps.timers } : {}),
        onVerified: (_v: Verified) => {
          login?.dispose();
          login = null;
          chain = remove(); // repeat the call once with the fresh session
        },
      },
      () => update(focus),
    );
    update("login");
  }

  const refFor = (target: Exclude<FocusTarget, null>) => (el: Element): void => {
    if (focus !== target) return;
    focus = null;
    queueMicrotask(() => (el as HTMLElement).focus?.());
  };

  function view(): VNode {
    const busy = phase === "loading" || phase === "working";
    const err = error === null ? null : errorBox(describeError(error), { onRetry: () => void load() });
    if (err) err.ref = refFor("error");
    const heading = h("h1", { tabindex: "-1", ref: refFor("heading") }, S.account.title);
    let body: (VNode | null)[];
    if (phase === "reauth" && login) {
      body = [h("p", {}, S.account.reauthIntro), login.view(), h("button", { type: "button", on: { click: () => cancel() } }, S.common.cancel)];
    } else if (phase === "confirm") {
      body = [
        h(
          "div",
          { class: "confirm", role: "group", "aria-labelledby": "delete-warning" },
          h("p", { id: "delete-warning", tabindex: "-1", ref: refFor("confirm") }, S.account.deleteWarning),
          h("button", { type: "button", on: { click: () => void (chain = remove()) } }, S.account.deleteConfirm),
          h("button", { type: "button", on: { click: () => cancel() } }, S.common.cancel),
        ),
      ];
    } else {
      body = [
        phase === "loading" ? h("p", { role: "status" }, S.common.loading) : h("p", {}, S.account.signedInAs),
        h("div", { class: "actions" },
          h("button", { type: "button", disabled: busy, on: { click: () => void leave("/v1/auth/logout") } }, S.account.logout),
          h("button", { type: "button", disabled: busy, "aria-describedby": "logout-all-help", on: { click: () => void leave("/v1/auth/logout-all") } }, S.account.logoutAll),
          h("p", { id: "logout-all-help", class: "help" }, S.account.logoutAllHelp),
        ),
        h("div", { class: "danger" },
          h("button", { type: "button", disabled: busy, on: { click: () => { phase = "confirm"; error = null; update("confirm"); } } }, S.account.deleteAccount),
        ),
      ];
    }
    return h("section", { class: "account", "aria-busy": busy ? "true" : undefined }, heading, phase === "reauth" ? null : err, ...body, phase === "reauth" ? err : null);
  }

  function cancel(): void {
    login?.dispose();
    login = null;
    phase = "ready";
    update("heading");
  }

  return {
    view, load,
    settled: async () => {
      await chain;
    },
    focusTarget: () => focus,
    dispose: () => {
      disposed = true;
      login?.dispose();
    },
  };
}

/** Mounts the account screen into `root`, loads `me`, and keeps it drawn. */
export function mountAccount(root: DomNode, deps: AccountDeps): AccountView {
  const v: AccountView = createAccountView(deps, () => render(root, v.view()));
  render(root, v.view());
  void v.load();
  return v;
}
