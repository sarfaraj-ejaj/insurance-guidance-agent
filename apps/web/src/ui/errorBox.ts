import { describeError, type ErrorView } from "../api/errors.js";
import { S } from "../strings.js";
import { h, type VNode } from "./h.js";

/** The single error component: role=alert, focusable (the view moves focus here), fixed text only. */
export function errorBox(view: ErrorView | unknown, opts: { onRetry?: () => void } = {}): VNode {
  const v: ErrorView = isView(view) ? view : describeError(view);
  return h(
    "div",
    { class: "error", role: "alert", tabindex: "-1" },
    h("p", {}, v.message),
    v.kind === "busy" && v.retryAfterSeconds !== null ? h("p", {}, S.errors.retryIn(v.retryAfterSeconds)) : null,
    v.requestId !== null ? h("p", { class: "reference" }, S.errors.reference(v.requestId)) : null,
    v.canRetry && opts.onRetry !== undefined ? h("button", { type: "button", on: { click: () => opts.onRetry?.() } }, S.common.tryAgain) : null,
  );
}

function isView(x: unknown): x is ErrorView {
  return typeof x === "object" && x !== null && "kind" in x && "canRetry" in x && "fields" in x;
}
