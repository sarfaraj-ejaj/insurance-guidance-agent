// Documents screen (#/documents): kind picker, file picker (and a camera input on phones), one row per
// document with a text status chip, polling with backoff, read again, delete. The view is a function of
// its state; the controller owns the state and calls ctx.update with a fresh tree. No storage, no HTML.
import { describeError, isAbort, type ErrorView } from "../../api/errors.js";
import type { DocKind, DocStatus, DocumentCreated, DocumentDetail, DocumentList, DocumentSummary } from "../../api/types.js";
import { S } from "../../strings.js";
import { errorBox } from "../../ui/errorBox.js";
import { h, type VNode } from "../../ui/h.js";
import { ALERT_ID, HEADING_ID, callOf, defaultTimers, formatDate, linkedController, pollDelay, withId, type ViewContext, type ViewHandle } from "./context.js";

export const MAX_UPLOAD_BYTES = 10_000_000;
const ACCEPT = ".pdf,.jpg,.jpeg,.png,application/pdf,image/jpeg,image/png";
const ALLOWED_TYPES = new Set(["application/pdf", "image/jpeg", "image/png"]);
const KINDS: readonly DocKind[] = ["policy", "claim_form", "bill", "other"];
const ACTIVE = new Set<string>(["queued", "processing"]);

export function kindLabel(kind: string): string {
  return Object.hasOwn(S.documents.kinds, kind) ? S.documents.kinds[kind as DocKind] : S.documents.kindUnknown;
}

/** "Policy, 12 Dec 2026": the API stores no file name, so this is how a document is named on screen. */
export function documentLabel(d: { kind: string; created_at: string }): string {
  const date = formatDate(d.created_at);
  return date === "" ? kindLabel(d.kind) : `${kindLabel(d.kind)}, ${date}`;
}

export function statusText(status: string): string {
  return Object.hasOwn(S.documents.statuses, status) ? S.documents.statuses[status as DocStatus] : S.documents.statusUnknown;
}

/** A text chip: the status is always words, colour is only extra. */
export function statusChip(status: string): VNode {
  const cls = Object.hasOwn(S.documents.statuses, status) ? `chip chip-${status}` : "chip chip-unknown";
  return h("span", { class: cls }, statusText(status));
}

export function failureText(code: string | null | undefined): string {
  if (typeof code === "string" && Object.hasOwn(S.documents.failedCodes, code)) return S.documents.failedCodes[code as keyof typeof S.documents.failedCodes];
  return S.documents.failedGeneric;
}

function localError(message: string): ErrorView {
  return { kind: "rejected", message, requestId: null, retryAfterSeconds: null, canRetry: false, action: null, fields: [] };
}

type State = {
  docs: DocumentSummary[] | null;
  loadError: unknown;
  kind: DocKind;
  uploading: boolean;
  uploadError: ErrorView | null;
  rowError: unknown;
  notice: string;
  confirmDelete: string | null;
  failure: Record<string, string>;
  busy: Set<string>;
};

export function mountDocuments(ctx: ViewContext): ViewHandle {
  const call = callOf(ctx);
  const timers = ctx.timers ?? defaultTimers;
  const ctl = linkedController(ctx.signal);
  const st: State = { docs: null, loadError: null, kind: "policy", uploading: false, uploadError: null, rowError: null, notice: "", confirmDelete: null, failure: {}, busy: new Set() };
  let timer: unknown = null;
  let step = 0;
  let lastSig = "";
  let loadSeq = 0;
  let disposed = false;
  let pendingFocus: string | null = null;

  const live = (): boolean => !disposed && !ctl.signal.aborted;

  function draw(): void {
    if (!live()) return;
    ctx.update(documentsView(st, actions));
    if (pendingFocus !== null) {
      const id = pendingFocus;
      pendingFocus = null;
      ctx.focus(id);
    }
  }

  function clearTimer(): void {
    if (timer !== null) timers.clearTimeout(timer);
    timer = null;
  }

  function schedule(): void {
    clearTimer();
    if (!live() || st.docs === null || !st.docs.some((d) => ACTIVE.has(d.status))) return;
    timer = timers.setTimeout(tick, pollDelay(step));
  }

  function tick(): void {
    timer = null;
    if (!live()) return;
    if (ctx.visible !== undefined && !ctx.visible()) {
      timer = timers.setTimeout(tick, pollDelay(step)); // hidden: wait, do not call the server
      return;
    }
    void load(true);
  }

  async function loadFailures(): Promise<void> {
    for (const d of st.docs ?? []) {
      if (d.status !== "failed" || Object.hasOwn(st.failure, d.id)) continue;
      st.failure[d.id] = failureText(null); // placeholder so a row never waits on this
      try {
        const detail = await call<DocumentDetail>("GET", `/v1/documents/${d.id}`, { signal: ctl.signal });
        st.failure[d.id] = failureText(detail.error_code);
        draw();
      } catch (e) {
        if (isAbort(e)) return;
      }
    }
  }

  async function load(polling: boolean, focusOnError = true): Promise<void> {
    const seq = ++loadSeq;
    try {
      const res = await call<DocumentList>("GET", "/v1/documents", { signal: ctl.signal });
      if (!live() || seq !== loadSeq) return;
      st.loadError = null;
      st.docs = res.documents;
      const sig = JSON.stringify(res.documents.map((d) => [d.id, d.status]));
      const changed = sig !== lastSig;
      lastSig = sig;
      step = changed ? 0 : step + 1;
      if (changed || !polling) draw();
      schedule();
      void loadFailures();
    } catch (e) {
      if (isAbort(e) || !live() || seq !== loadSeq) return;
      st.loadError = e;
      clearTimer();
      if (focusOnError) pendingFocus = ALERT_ID;
      draw();
    }
  }

  async function upload(file: File): Promise<void> {
    st.notice = "";
    st.rowError = null;
    if (!ALLOWED_TYPES.has(file.type)) return fail(S.documents.wrongType);
    if (file.size > MAX_UPLOAD_BYTES) return fail(S.documents.tooLarge);
    st.uploadError = null;
    st.uploading = true;
    draw();
    try {
      await call<DocumentCreated>("POST", "/v1/documents", { body: file, query: { kind: st.kind }, signal: ctl.signal });
      if (!live()) return;
      st.uploading = false;
      st.notice = S.documents.uploaded;
      step = 0;
      lastSig = "";
      await load(false, false);
    } catch (e) {
      if (isAbort(e) || !live()) return;
      st.uploading = false;
      const v = describeError(e);
      st.uploadError = v;
      pendingFocus = v.kind === "rejected" ? "doc-file" : ALERT_ID;
      draw();
    }
  }

  function fail(message: string): void {
    st.uploadError = localError(message);
    pendingFocus = "doc-file";
    draw();
  }

  async function act(id: string, run: () => Promise<void>): Promise<void> {
    st.rowError = null;
    st.notice = "";
    st.busy.add(id);
    draw();
    try {
      await run();
    } catch (e) {
      if (isAbort(e) || !live()) return;
      st.rowError = e;
      pendingFocus = ALERT_ID;
    } finally {
      st.busy.delete(id);
    }
    draw();
  }

  const actions: Actions = {
    setKind: (k) => {
      if ((KINDS as readonly string[]).includes(k)) st.kind = k as DocKind;
    },
    pick: (file) => void upload(file),
    retryLoad: () => {
      st.loadError = null;
      st.docs = null;
      draw();
      void load(false);
    },
    reprocess: (id) =>
      void act(id, async () => {
        await call<DocumentCreated>("POST", `/v1/documents/${id}/reprocess`, { signal: ctl.signal });
        delete st.failure[id];
        step = 0;
        lastSig = "";
        await load(false, false);
      }),
    askDelete: (id) => {
      st.confirmDelete = id;
      draw();
    },
    cancelDelete: () => {
      st.confirmDelete = null;
      draw();
    },
    remove: (id) =>
      void act(id, async () => {
        await call<void>("DELETE", `/v1/documents/${id}`, { signal: ctl.signal });
        st.confirmDelete = null;
        st.docs = (st.docs ?? []).filter((d) => d.id !== id);
        st.notice = S.documents.removed;
        pendingFocus = HEADING_ID;
        lastSig = "";
        await load(false, false);
      }),
  };

  const stop = (): void => {
    disposed = true;
    clearTimer();
    ctl.abort();
  };
  ctl.signal.addEventListener("abort", () => {
    disposed = true;
    clearTimer();
  });

  draw();
  void load(false);
  return { dispose: stop };
}

type Actions = {
  setKind(k: string): void;
  pick(file: File): void;
  retryLoad(): void;
  reprocess(id: string): void;
  askDelete(id: string): void;
  cancelDelete(): void;
  remove(id: string): void;
};

function fileFrom(e: Event): File | undefined {
  const t = e.target as { files?: ArrayLike<File> | null } | null;
  return t?.files?.[0];
}

function documentsView(st: State, a: Actions): VNode {
  const loading = st.docs === null && st.loadError === null;
  const topError = st.rowError ?? st.loadError;
  return h(
    "div",
    { class: "view view-documents", "aria-busy": loading ? "true" : null },
    h("h1", { id: HEADING_ID, tabindex: "-1" }, S.documents.title),
    topError !== null
      ? withId(errorBox(describeError(topError), st.loadError !== null ? { onRetry: a.retryLoad } : {}), ALERT_ID)
      : null,
    uploadForm(st, a),
    h("p", { class: "status", role: "status", "aria-live": "polite" }, st.uploading ? S.documents.uploading : st.notice),
    loading ? h("p", {}, S.common.loading) : null,
    st.docs !== null && st.docs.length === 0 ? h("p", { class: "empty" }, S.documents.empty) : null,
    st.docs !== null && st.docs.length > 0
      ? h("ul", { class: "doc-list", "aria-label": S.documents.listLabel }, st.docs.map((d) => row(d, st, a)))
      : null,
  );
}

function uploadForm(st: State, a: Actions): VNode {
  return h(
    "form",
    { class: "upload", on: { submit: (e) => e.preventDefault() } },
    h("div", { class: "field" },
      h("label", { for: "doc-kind" }, S.documents.kindLabel),
      h("select", { id: "doc-kind", on: { change: (e) => a.setKind(String((e.target as { value?: unknown } | null)?.value ?? "")) } },
        KINDS.map((k) => h("option", { value: k, selected: k === st.kind }, S.documents.kinds[k])))),
    h("div", { class: "field" },
      h("label", { for: "doc-file" }, S.documents.fileLabel),
      h("input", { id: "doc-file", type: "file", accept: ACCEPT, disabled: st.uploading, "aria-describedby": st.uploadError !== null ? "doc-upload-error" : null, on: { change: (e) => { const f = fileFrom(e); if (f !== undefined) a.pick(f); } } }),
      st.uploadError !== null ? withId(errorBox(st.uploadError), "doc-upload-error") : null),
    h("div", { class: "field" },
      h("label", { for: "doc-photo" }, S.documents.photoLabel),
      h("input", { id: "doc-photo", type: "file", accept: "image/*", capture: "environment", disabled: st.uploading, on: { change: (e) => { const f = fileFrom(e); if (f !== undefined) a.pick(f); } } })),
  );
}

function row(d: DocumentSummary, st: State, a: Actions): VNode {
  const label = documentLabel(d);
  const busy = st.busy.has(d.id) || ACTIVE.has(d.status);
  const confirming = st.confirmDelete === d.id;
  const date = formatDate(d.created_at);
  return h(
    "li",
    { class: "doc", id: `doc-${d.id}` },
    h("p", { class: "doc-title" }, kindLabel(d.kind)),
    date !== "" ? h("p", { class: "doc-date" }, S.documents.uploadedOn(date)) : null,
    h("p", {}, statusChip(d.status)),
    d.status === "failed" ? h("p", { class: "doc-failed" }, st.failure[d.id] ?? S.documents.failedGeneric) : null,
    h("div", { class: "actions" },
      h("a", { class: "button", href: `#/documents/${d.id}`, "aria-label": S.documents.openFor(label) }, S.documents.open),
      h("button", { type: "button", disabled: busy, "aria-label": S.documents.reprocessFor(label), on: { click: () => a.reprocess(d.id) } }, S.documents.reprocess),
      h("button", { type: "button", disabled: st.busy.has(d.id), "aria-label": S.documents.removeFor(label), on: { click: () => a.askDelete(d.id) } }, S.documents.remove)),
    confirming
      ? h("div", { class: "confirm", role: "group", "aria-label": S.documents.removeConfirm },
          h("p", {}, S.documents.removeConfirm),
          h("button", { type: "button", "aria-label": S.documents.removeConfirmFor(label), on: { click: () => a.remove(d.id) } }, S.common.delete),
          h("button", { type: "button", on: { click: () => a.cancelDelete() } }, S.common.cancel))
      : null,
  );
}
