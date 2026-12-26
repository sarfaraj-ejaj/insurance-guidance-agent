// Login in two steps (D4, D11). `createLoginFlow` holds the state and returns a VNode from `view()`;
// it calls `rerender` after every state change. Typing never re-renders, so focus and caret stay put.
// The phone number and code live in this object only: never in storage, a URL, a log or the router.
import { describeError } from "../../api/errors.js";
import type { Client } from "../../api/client.js";
import type { OtpRequested, Verified, VerifyBody } from "../../api/types.js";
import { S } from "../../strings.js";
import { errorBox } from "../../ui/errorBox.js";
import { h, render, type DomNode, type VNode } from "../../ui/h.js";
import { normaliseCode, normalisePhone } from "./phone.js";
import { setSession } from "./session.js";

export { clearSession, getSession, onSessionChange, setSession } from "./session.js";
export type { Session } from "./session.js";

export type Api = Client["api"];
export type Timers = { setInterval(fn: () => void, ms: number): unknown; clearInterval(id: unknown): void };
export type FocusTarget = "phone" | "code" | "consent" | "error" | "heading" | null;

export type LoginDeps = {
  api: Api;
  /** Called once after a successful verify (the session is already stored in memory). */
  onVerified: (v: Verified) => void;
  /** "reauth" is the embedded form used before deleting an account: no consent, `h2`, no session reset. */
  mode?: "signin" | "reauth";
  /** One line shown above the form, e.g. "Please sign in again." */
  notice?: string;
  timers?: Timers;
};

type Step = "phone" | "code";
type State = {
  step: Step;
  phone: string;
  code: string;
  consent: boolean;
  consentVersion: string | null;
  consentFailed: boolean;
  consentNeeded: boolean;
  retryAfter: number;
  resendIn: number;
  busy: boolean;
  error: unknown;
  phoneInvalid: boolean;
  codeInvalid: boolean;
};

export type LoginFlow = {
  view(): VNode;
  focusTarget(): FocusTarget;
  /** Resolves when background requests (consent lookup) have settled. For tests and shells. */
  ready(): Promise<void>;
  dispose(): void;
};

const defaultTimers: Timers = {
  setInterval: (fn, ms) => globalThis.setInterval(fn, ms),
  clearInterval: (id) => globalThis.clearInterval(id as number),
};

export function createLoginFlow(deps: LoginDeps, rerender: () => void): LoginFlow {
  const reauth = deps.mode === "reauth";
  const timers = deps.timers ?? defaultTimers;
  const s: State = {
    step: "phone", phone: "", code: "", consent: false, consentVersion: null, consentFailed: false, consentNeeded: false,
    retryAfter: 0, resendIn: 0, busy: false, error: null, phoneInvalid: false, codeInvalid: false,
  };
  let focus: FocusTarget = null;
  let timer: unknown = null;
  let pending: Promise<void> = Promise.resolve();
  let disposed = false;

  const update = (target: FocusTarget): void => {
    focus = target;
    if (!disposed) rerender();
  };

  function stopTimer(): void {
    if (timer !== null) timers.clearInterval(timer);
    timer = null;
  }

  function startCountdown(seconds: number): void {
    stopTimer();
    s.retryAfter = seconds;
    s.resendIn = seconds;
    if (seconds <= 0) return;
    timer = timers.setInterval(() => {
      s.resendIn -= 1;
      if (s.resendIn <= 0) {
        s.resendIn = 0;
        stopTimer();
        if (!disposed) rerender(); // the only tick that redraws: it enables the resend button
      }
    }, 1000);
  }

  async function loadConsent(): Promise<void> {
    if (reauth || s.consentVersion !== null) return;
    try {
      const c = await deps.api<{ version: string }>("GET", "/v1/auth/consent");
      if (typeof c.version === "string" && c.version !== "") s.consentVersion = c.version;
      else s.consentFailed = true;
    } catch {
      s.consentFailed = true;
    }
    if (s.step === "code") update(focus);
  }

  async function requestCode(): Promise<boolean> {
    const phone = normalisePhone(s.phone);
    if (phone === null) {
      s.phoneInvalid = true;
      s.error = null;
      update("phone");
      return false;
    }
    s.phoneInvalid = false;
    s.busy = true;
    s.error = null;
    update(null);
    try {
      const r = await deps.api<OtpRequested>("POST", "/v1/auth/otp/request", { json: { phone } });
      s.busy = false;
      startCountdown(Number.isFinite(r.retry_after) ? Math.max(0, Math.ceil(r.retry_after)) : 0);
      return true;
    } catch (e) {
      s.busy = false;
      s.error = e;
      update("error");
      return false;
    }
  }

  async function submitPhone(): Promise<void> {
    if (s.busy) return;
    if (await requestCode()) {
      s.step = "code";
      s.code = "";
      s.codeInvalid = false;
      pending = loadConsent();
      update("code");
    }
  }

  async function resend(): Promise<void> {
    if (s.busy || s.resendIn > 0) return;
    if (await requestCode()) update("code");
  }

  async function submitCode(): Promise<void> {
    if (s.busy) return;
    const phone = normalisePhone(s.phone);
    const code = normaliseCode(s.code);
    if (phone === null || code === null) {
      s.codeInvalid = true;
      s.error = null;
      update("code");
      return;
    }
    s.codeInvalid = false;
    s.consentNeeded = false;
    s.busy = true;
    s.error = null;
    update(null);
    const body: VerifyBody = { phone, code };
    if (!reauth && s.consent && s.consentVersion !== null) body.consent = { version: s.consentVersion, accepted: true };
    try {
      const v = await deps.api<Verified>("POST", "/v1/auth/otp/verify", { json: body });
      s.busy = false;
      stopTimer();
      s.phone = "";
      s.code = "";
      setSession(v);
      deps.onVerified(v);
    } catch (e) {
      s.busy = false;
      s.error = e;
      const code422 = (e as { code?: unknown }).code;
      if (code422 === "consent_required") {
        s.consentNeeded = true;
        s.error = null;
        update("consent");
      } else update("error");
    }
  }

  function changeNumber(): void {
    stopTimer();
    s.step = "phone";
    s.code = "";
    s.error = null;
    s.consentNeeded = false;
    update("phone");
  }

  const valueOf = (e: Event): string => String((e.target as { value?: unknown } | null)?.value ?? "");
  const focusRef = (target: Exclude<FocusTarget, null>) => (el: Element): void => {
    if (focus !== target) return;
    focus = null;
    // After the new tree is attached (mount calls refs before it is inserted).
    queueMicrotask(() => (el as HTMLElement).focus?.());
  };

  function errorNode(): VNode | null {
    if (s.error === null) return null;
    const box = errorBox(describeError(s.error));
    box.ref = focusRef("error");
    box.attrs = { ...(box.attrs ?? {}), id: "login-error" };
    return box;
  }

  function field(opts: {
    id: string; label: string; help: string; error: string; invalid: boolean; value: string;
    attrs: Record<string, string>; onInput: (v: string) => void; focusKey: "phone" | "code";
  }): VNode {
    const describedBy = opts.invalid ? `${opts.id}-help ${opts.id}-error` : `${opts.id}-help`;
    return h(
      "div",
      { class: "field" },
      h("label", { for: opts.id }, opts.label),
      h("p", { id: `${opts.id}-help`, class: "help" }, opts.help),
      opts.invalid ? h("p", { id: `${opts.id}-error`, class: "field-error" }, opts.error) : null,
      h("input", {
        id: opts.id, name: opts.id, value: opts.value, required: true, "aria-describedby": describedBy,
        "aria-invalid": opts.invalid ? "true" : undefined, ...opts.attrs, ref: focusRef(opts.focusKey),
        on: { input: (e: Event) => opts.onInput(valueOf(e)) },
      }),
    );
  }

  function consentBlock(): VNode | null {
    if (reauth) return null;
    return h(
      "div",
      { class: "consent" },
      s.consentFailed ? h("p", { class: "help" }, S.login.consentMissing) : null,
      s.consentVersion !== null ? h("p", { class: "help" }, S.login.consentVersion(s.consentVersion)) : null,
      h("p", { class: "placeholder", id: "login-consent-text" }, S.login.consentPlaceholder, " ", h("em", {}, S.login.placeholderTag)),
      s.consentNeeded ? h("p", { class: "field-error", id: "login-consent-error" }, S.login.consentNeeded) : null,
      h(
        "div",
        { class: "check" },
        h("input", {
          type: "checkbox", id: "login-consent", name: "consent", checked: s.consent,
          "aria-describedby": s.consentNeeded ? "login-consent-text login-consent-hint login-consent-error" : "login-consent-text login-consent-hint",
          "aria-invalid": s.consentNeeded ? "true" : undefined,
          disabled: s.consentVersion === null,
          ref: focusRef("consent"),
          on: { change: (e: Event) => void (s.consent = (e.target as { checked?: boolean } | null)?.checked === true) },
        }),
        h("label", { for: "login-consent" }, S.login.consentLabel),
      ),
      h("p", { id: "login-consent-hint", class: "help" }, S.login.consentHint),
    );
  }

  function view(): VNode {
    const heading = h(reauth ? "h2" : "h1", { tabindex: "-1", ref: focusRef("heading") }, reauth ? S.account.reauthTitle : S.login.title);
    const notice = deps.notice !== undefined && s.step === "phone" ? h("p", { class: "notice", role: "status" }, deps.notice) : null;
    const submitText = s.busy ? S.login.working : s.step === "phone" ? S.login.sendCode : S.login.verify;
    const submit = (e: Event): Promise<void> => {
      e.preventDefault();
      return s.step === "phone" ? submitPhone() : submitCode();
    };
    const form = h(
      "form",
      { novalidate: true, "aria-busy": s.busy ? "true" : undefined, on: { submit } },
      s.step === "phone"
        ? field({
            id: "login-phone", label: S.login.phoneLabel, help: S.login.phoneHelp, error: S.login.phoneError, invalid: s.phoneInvalid,
            value: s.phone, focusKey: "phone", onInput: (v) => void (s.phone = v),
            attrs: { type: "tel", inputmode: "tel", autocomplete: "tel" },
          })
        : [
            field({
              id: "login-code", label: S.login.codeLabel, help: S.login.codeHelp, error: S.login.codeError, invalid: s.codeInvalid,
              value: s.code, focusKey: "code", onInput: (v) => void (s.code = v),
              attrs: { type: "text", inputmode: "numeric", autocomplete: "one-time-code", maxlength: "12" },
            }),
            consentBlock(),
          ],
      errorNode(),
      h("button", { type: "submit", disabled: s.busy }, submitText),
    );
    const extras = s.step === "code"
      ? h(
          "div",
          { class: "actions" },
          h("p", { class: "help" }, s.resendIn > 0 ? S.login.resendIn(s.retryAfter) : ""),
          h("button", { type: "button", disabled: s.busy || s.resendIn > 0, on: { click: () => resend() } }, S.login.resend),
          h("button", { type: "button", on: { click: () => changeNumber() } }, S.login.changeNumber),
        )
      : null;
    return h("section", { class: "login" }, heading, notice, form, extras);
  }

  return {
    view,
    focusTarget: () => focus,
    ready: async () => {
      await pending;
    },
    dispose: () => {
      disposed = true;
      stopTimer();
    },
  };
}

/** Mounts a login flow into `root` and keeps it drawn. Returns the flow (call `dispose()` on route change). */
export function mountLogin(root: DomNode, deps: LoginDeps): LoginFlow {
  const flow: LoginFlow = createLoginFlow(deps, () => render(root, flow.view()));
  render(root, flow.view());
  return flow;
}
