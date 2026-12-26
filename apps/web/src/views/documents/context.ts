// What a document view needs from its host. Everything is injected so views run in plain Node tests.
// The host (main.ts) builds one context per route and aborts `signal` when the route changes.
import { api as realApi, type ApiOptions, type Method } from "../../api/client.js";
import { isAbort } from "../../api/errors.js";
import type { VNode } from "../../ui/h.js";

export const HEADING_ID = "view-heading";
export const ALERT_ID = "view-alert";

export type ApiCall = <T>(method: Method, path: string, opts?: ApiOptions) => Promise<T>;

export type Timers = {
  setTimeout(fn: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
};

export type ViewContext = {
  api?: ApiCall;
  /** Replace the view's content with this tree. */
  update(node: VNode): void;
  /** Move keyboard focus to the element with this id, after the last update. */
  focus(id: string): void;
  /** Aborted by the host on route change. */
  signal: AbortSignal;
  timers?: Timers;
  /** False while the tab is hidden: polling then waits instead of calling the server. */
  visible?: () => boolean;
};

export type ViewHandle = { dispose(): void };

export const defaultTimers: Timers = {
  setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimeout: (h) => globalThis.clearTimeout(h as number),
};

export function callOf(ctx: ViewContext): ApiCall {
  return ctx.api ?? realApi;
}

/** Poll delays in ms: quick at first, then slower, never faster again until something changes. */
export const POLL_DELAYS_MS = [2000, 4000, 8000, 15000] as const;

export function pollDelay(step: number): number {
  return POLL_DELAYS_MS[Math.min(Math.max(step, 0), POLL_DELAYS_MS.length - 1)] as number;
}

/** Own controller linked to the host's signal, so dispose() and a route change both stop everything. */
export function linkedController(parent: AbortSignal): AbortController {
  const c = new AbortController();
  if (parent.aborted) c.abort();
  else parent.addEventListener("abort", () => c.abort(), { once: true });
  return c;
}

export { isAbort };

const DATE_FMT = new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeZone: "UTC" });

/** Display only: the calendar date of an ISO timestamp, no time zone arithmetic. "" when unreadable. */
export function formatDate(iso: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  if (m === null) return "";
  const d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  return Number.isNaN(d.getTime()) ? "" : DATE_FMT.format(d);
}

/** Add an id to an existing node (used to make the shared error box focusable by id). */
export function withId(node: VNode, id: string): VNode {
  return { ...node, attrs: { ...(node.attrs ?? {}), id } };
}
