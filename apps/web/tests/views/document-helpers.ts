// Shared fakes for the documents and document view tests: a scripted API, manual timers, a context
// that records updates and focus calls, and small helpers to find and "click" nodes in a VNode tree.
import { ApiError } from "../../src/api/errors.js";
import type { ApiOptions, Method } from "../../src/api/client.js";
import type { ViewContext } from "../../src/views/documents/context.js";
import { findAll, textOf } from "../../src/ui/query.js";
import type { VNode } from "../../src/ui/h.js";

export type Call = { method: string; path: string; opts: ApiOptions };
export type Reply = unknown | ((call: Call) => unknown);

export class FakeApi {
  calls: Call[] = [];
  private routes = new Map<string, Reply[]>();
  /** Queue replies for "METHOD /path"; the last one repeats. An ApiError (or function that throws) fails the call. */
  on(key: string, ...replies: Reply[]): this {
    this.routes.set(key, replies);
    return this;
  }
  fn = async <T>(method: Method, path: string, opts: ApiOptions = {}): Promise<T> => {
    const call = { method, path, opts };
    this.calls.push(call);
    const q = this.routes.get(`${method} ${path}`);
    if (q === undefined || q.length === 0) throw new Error(`unscripted call: ${method} ${path}`);
    const r = q.length > 1 ? q.shift() : q[0];
    const v = typeof r === "function" ? (r as (c: Call) => unknown)(call) : r;
    if (v instanceof Error) throw v;
    return v as T;
  };
  count(key: string): number {
    return this.calls.filter((c) => `${c.method} ${c.path}` === key).length;
  }
}

export class FakeTimers {
  now = 0;
  private next = 1;
  pending = new Map<number, { at: number; fn: () => void }>();
  setTimeout = (fn: () => void, ms: number): unknown => {
    const id = this.next++;
    this.pending.set(id, { at: this.now + ms, fn });
    return id;
  };
  clearTimeout = (h: unknown): void => {
    this.pending.delete(h as number);
  };
  delays(): number[] {
    return [...this.pending.values()].map((p) => p.at - this.now);
  }
  /** Fire the earliest timer and return its delay (null when none). */
  async fireNext(): Promise<number | null> {
    const first = [...this.pending.entries()].sort((a, b) => a[1].at - b[1].at)[0];
    if (first === undefined) return null;
    const [id, t] = first;
    this.pending.delete(id);
    const d = t.at - this.now;
    this.now = t.at;
    t.fn();
    await flush();
    return d;
  }
}

export async function flush(): Promise<void> {
  for (let i = 0; i < 10; i++) await new Promise<void>((r) => setImmediate(r));
}

export function makeCtx(api: FakeApi, timers = new FakeTimers()) {
  const ac = new AbortController();
  const state = { node: null as VNode | null, focused: [] as string[], updates: 0 };
  const ctx: ViewContext = {
    api: api.fn,
    update: (n) => {
      state.node = n;
      state.updates++;
    },
    focus: (id) => void state.focused.push(id),
    signal: ac.signal,
    timers,
  };
  return { ctx, state, ac, timers, view: (): VNode => state.node as VNode };
}

export function byId(root: VNode, id: string): VNode {
  const n = findAll(root, (x) => x.attrs?.["id"] === id)[0];
  if (n === undefined) throw new Error(`no element with id ${id}`);
  return n;
}
export function hasId(root: VNode, id: string): boolean {
  return findAll(root, (x) => x.attrs?.["id"] === id).length > 0;
}
export function buttons(root: VNode): VNode[] {
  return findAll(root, (n) => n.tag === "button");
}
export function buttonNamed(root: VNode, name: string | RegExp): VNode {
  const b = buttons(root).find((x) => {
    const label = String(x.attrs?.["aria-label"] ?? textOf(x));
    return typeof name === "string" ? label === name : name.test(label);
  });
  if (b === undefined) throw new Error(`no button ${String(name)}; have: ${buttons(root).map((x) => String(x.attrs?.["aria-label"] ?? textOf(x))).join(" | ")}`);
  return b;
}
export function click(n: VNode): void {
  const fn = n.on?.["click"];
  if (fn === undefined) throw new Error("no click handler");
  fn({} as Event);
}
export function fire(n: VNode, type: string, target: unknown = {}): void {
  const fn = n.on?.[type];
  if (fn === undefined) throw new Error(`no ${type} handler`);
  fn({ target, preventDefault: () => undefined } as unknown as Event);
}
export function problem(status: number, code: string, detail = "", extra: { requestId?: string; fields?: { field: string; type: string }[] } = {}): ApiError {
  return new ApiError(status, code, detail, extra.requestId ?? null, null, extra.fields);
}
export function pdf(size = 1000, type = "application/pdf"): File {
  return new File([new Uint8Array(size)], "x", { type });
}
