// Public and private chat views (D4, D7, D8, D12). `mountPrivateChat` / `mountPublicChat` draw into
// `root`, start nothing until the user asks, and return a dispose function the router calls on a route
// change: it aborts the request and clears timers and the in-memory page text.
import { isAbort } from "../../api/errors.js";
import type { ChatResponse, DocumentSummary, StageOrUnknown } from "../../api/types.js";
import { S, stageLabel } from "../../strings.js";
import type { PageText, PanelState } from "../../ui/citation/index.js";
import { errorBox } from "../../ui/errorBox.js";
import { h, render, type DomDocument, type DomNode, type VNode } from "../../ui/h.js";
import { citationDomId, responseView, type CitationHandlers } from "./response.js";

export { responseView, noticesFor, disclaimerFor } from "./response.js";

export const MAX_DOCUMENT_FILTER = 10;
export const LONG_WAIT_MS = 30_000;
const MAX_QUESTION = 2000;
const ID = /^[A-Za-z0-9_-]{1,64}$/;

export type Timers = { set(fn: () => void, ms: number): unknown; clear(handle: unknown): void };

export type ChatDeps = {
  chatStream(body: { question: string; document_ids?: string[] }, onStage: (s: StageOrUnknown) => void, signal: AbortSignal): Promise<ChatResponse>;
  publicChat(question: string, signal?: AbortSignal): Promise<ChatResponse>;
  listDocuments(signal: AbortSignal): Promise<DocumentSummary[]>;
  getPage(documentId: string, page: number, signal: AbortSignal): Promise<PageText>;
  doc?: DomDocument;
  timers?: Timers;
};

type Mode = "public" | "private";

type Phase =
  | { kind: "idle" }
  | { kind: "asking"; stage: string; long: boolean }
  | { kind: "done"; response: ChatResponse }
  | { kind: "error"; error: unknown };

function dateLabel(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : new Intl.DateTimeFormat("en-IN", { dateStyle: "medium" }).format(d);
}

function mountChat(mode: Mode, root: DomNode, deps: ChatDeps): () => void {
  const timers: Timers = deps.timers ?? { set: (fn, ms) => globalThis.setTimeout(fn, ms), clear: (x) => globalThis.clearTimeout(x as number) };
  let question = "";
  let phase: Phase = { kind: "idle" };
  let docs: DocumentSummary[] = [];
  const selected = new Set<string>();
  const panels = new Map<number, PanelState>();
  const pageCache = new Map<string, PageText>();
  let controller: AbortController | null = null;
  let pageController: AbortController | null = null;
  let timer: unknown = null;
  let disposed = false;
  let pendingFocus: Element | null = null;
  let formEl: DomNode | null = null;
  let statusEl: DomNode | null = null;
  let resultEl: DomNode | null = null;

  const title = mode === "public" ? S.home.title : S.chat.title;
  const label = mode === "public" ? S.home.questionLabel : S.chat.questionLabel;
  const askText = mode === "public" ? S.home.ask : S.chat.ask;

  const kindLabel = (documentId: string | null): string => {
    const d = documentId === null ? undefined : docs.find((x) => x.id === documentId);
    return d !== undefined ? (S.documents.kinds[d.kind] ?? S.chat.unknownKind) : S.chat.unknownKind;
  };

  const focusRef = (el: Element): void => { pendingFocus = el; };

  function draw(): void {
    if (disposed) return;
    pendingFocus = null;
    if (formEl) render(formEl, formView(), deps.doc);
    if (statusEl) render(statusEl, statusView(), deps.doc);
    if (resultEl) render(resultEl, resultNode(), deps.doc);
    const el = pendingFocus as (Element & { focus?: () => void }) | null;
    el?.focus?.();
  }

  function busy(): boolean { return phase.kind === "asking"; }

  function formView(): VNode {
    const b = busy();
    const full = selected.size >= MAX_DOCUMENT_FILTER;
    return h(
      "form",
      { on: { submit: onSubmit } },
      h("label", { for: "question" }, label),
      mode === "public" ? h("p", { id: "question-help", class: "help" }, S.home.questionHelp) : null,
      h("textarea", { id: "question", name: "question", rows: "4", maxlength: String(MAX_QUESTION), ...(mode === "public" ? { "aria-describedby": "question-help" } : {}), ...(b ? { readonly: true } : {}), on: { input: (e: Event) => { question = valueOf(e); } } }, question),
      mode === "private" && docs.length > 0
        ? h(
            "fieldset",
            {},
            h("legend", {}, S.chat.documentFilter),
            h("p", { class: "help" }, S.chat.documentFilterMax),
            docs.map((d) =>
              h(
                "label",
                { class: "check" },
                h("input", {
                  type: "checkbox",
                  value: d.id,
                  ...(selected.has(d.id) ? { checked: true } : {}),
                  ...(b || (full && !selected.has(d.id)) ? { disabled: true } : {}),
                  on: { change: (e: Event) => { toggleDoc(d.id, checkedOf(e)); } },
                }),
                S.chat.documentOption(S.documents.kinds[d.kind] ?? S.chat.unknownKind, dateLabel(d.created_at)),
              ),
            ),
          )
        : null,
      b
        ? h("button", { type: "button", on: { click: () => cancel() } }, S.chat.cancelAsk)
        : h("button", { type: "submit" }, askText),
      mode === "public" ? h("p", {}, h("a", { href: "#/login" }, S.home.signInPrompt)) : null,
    );
  }

  function statusView(): VNode {
    const p = phase;
    return h(
      "div",
      { class: "status", role: "status", "aria-live": "polite", "aria-busy": p.kind === "asking" ? "true" : "false" },
      p.kind === "asking" ? h("p", {}, p.stage === "" ? S.chat.stageStarting : stageLabel(p.stage)) : null,
      p.kind === "asking" && p.long ? h("p", {}, S.chat.longWait) : null,
    );
  }

  const citationHandlers: CitationHandlers = {
    panel: (i) => panels.get(i) ?? null,
    show: (i, c) => { void showPage(i, c.document_id, c.page); },
    hide: (i) => { panels.delete(i); draw(); },
    toggleWhole: (i) => {
      const p = panels.get(i);
      if (p?.kind === "found") { panels.set(i, { ...p, whole: !p.whole }); draw(); }
    },
  };

  function resultNode(): VNode {
    const p = phase;
    if (p.kind === "error") {
      const box = errorBox(p.error, { onRetry: () => { void ask(); } });
      box.ref = focusRef;
      return h("div", {}, box);
    }
    if (p.kind !== "done") return h("div", {});
    return h("div", {}, responseView(p.response, { kindLabel, citations: mode === "private" ? citationHandlers : undefined, focusRef }));
  }

  function toggleDoc(id: string, on: boolean): void {
    if (on && selected.size < MAX_DOCUMENT_FILTER) selected.add(id);
    else if (!on) selected.delete(id);
    draw();
  }

  function onSubmit(e: Event): void {
    e.preventDefault();
    void ask();
  }

  function cancel(): void {
    controller?.abort();
    clearTimer();
    phase = { kind: "idle" };
    draw();
  }

  function clearTimer(): void {
    if (timer !== null) { timers.clear(timer); timer = null; }
  }

  async function ask(): Promise<void> {
    const q = question.trim();
    if (q === "" || busy() || disposed) return;
    panels.clear();
    controller = new AbortController();
    const mine = controller;
    phase = { kind: "asking", stage: "", long: false };
    clearTimer();
    timer = timers.set(() => {
      if (phase.kind === "asking" && controller === mine) { phase = { ...phase, long: true }; draw(); }
    }, LONG_WAIT_MS);
    draw();
    try {
      let res: ChatResponse;
      if (mode === "public") res = await deps.publicChat(q, mine.signal);
      else {
        const body: { question: string; document_ids?: string[] } = { question: q };
        if (selected.size > 0) body.document_ids = [...selected];
        res = await deps.chatStream(body, (s) => {
          if (controller === mine && phase.kind === "asking") { phase = { ...phase, stage: s }; draw(); }
        }, mine.signal);
      }
      if (disposed || mine.signal.aborted) return;
      phase = { kind: "done", response: res };
    } catch (e) {
      if (disposed || mine.signal.aborted || isAbort(e)) return;
      phase = { kind: "error", error: e };
    } finally {
      if (controller === mine) clearTimer();
    }
    draw();
  }

  async function showPage(index: number, documentId: string | null, page: number | null): Promise<void> {
    if (documentId === null || page === null || !ID.test(documentId)) return;
    const key = `${documentId}:${page}`;
    const cached = pageCache.get(key);
    if (cached !== undefined) {
      panels.set(index, { kind: "found", text: cached.text, text_source: cached.text_source, truncated: cached.truncated === true, whole: false });
      draw();
      return;
    }
    panels.set(index, { kind: "loading" });
    draw();
    pageController ??= new AbortController();
    const signal = pageController.signal;
    try {
      const p = await deps.getPage(documentId, page, signal);
      if (disposed || signal.aborted) return;
      pageCache.set(key, p);
      panels.set(index, { kind: "found", text: p.text, text_source: p.text_source, truncated: p.truncated === true, whole: false });
    } catch (e) {
      if (disposed || signal.aborted || isAbort(e)) return;
      panels.set(index, { kind: "error", error: e });
    }
    draw();
  }

  // ---- first draw: a stable skeleton (so the live region persists), then the three parts ----------
  const skeleton = h(
    "main",
    { id: "main", tabindex: "-1" },
    h("h1", {}, title),
    h("div", { ref: (el) => { formEl = el as unknown as DomNode; } }),
    h("div", { ref: (el) => { statusEl = el as unknown as DomNode; } }),
    h("div", { ref: (el) => { resultEl = el as unknown as DomNode; } }),
  );
  render(root, skeleton, deps.doc);
  draw();

  if (mode === "private") {
    const c = new AbortController();
    pageController = c;
    deps.listDocuments(c.signal).then(
      (list) => { if (!disposed) { docs = list.filter((d) => d.status === "ready"); draw(); } },
      () => { /* the filter is optional: without the list, citations just say "document" */ },
    );
  }

  return () => {
    disposed = true;
    controller?.abort();
    pageController?.abort();
    clearTimer();
    panels.clear();
    pageCache.clear();
  };
}

function valueOf(e: Event): string {
  const t = e.target as { value?: unknown } | null;
  return typeof t?.value === "string" ? t.value : "";
}
function checkedOf(e: Event): boolean {
  return (e.target as { checked?: unknown } | null)?.checked === true;
}

export function mountPrivateChat(root: DomNode, deps: ChatDeps): () => void { return mountChat("private", root, deps); }
export function mountPublicChat(root: DomNode, deps: ChatDeps): () => void { return mountChat("public", root, deps); }
