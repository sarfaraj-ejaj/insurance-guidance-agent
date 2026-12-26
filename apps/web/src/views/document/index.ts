// Document detail screen (#/documents/{id}): the fields we found, where each came from, and the
// user's own confirm / correct / reject / history actions (D5). A value read from a scan is never
// shown as certain: it carries its own badge, is marked "needs your confirmation", and the page says
// it is not used until the user confirms it. Confidence is never shown.
// Only a ready document can be edited: needs_review means no page could be read (Slice 6, D4).
import { describeError, isAbort, type ErrorView } from "../../api/errors.js";
import type { DocumentCreated, DocumentDetail, FieldAction, FieldHistory, FieldOut, PageOut } from "../../api/types.js";
import { fieldLabel, S } from "../../strings.js";
import { errorBox } from "../../ui/errorBox.js";
import { h, type VNode } from "../../ui/h.js";
import { ALERT_ID, HEADING_ID, callOf, defaultTimers, formatDate, linkedController, pollDelay, withId, type ViewContext, type ViewHandle } from "../documents/context.js";
import { documentLabel, failureText, kindLabel, statusChip } from "../documents/index.js";

export type FieldKind = "confirmed" | "corrected" | "rejected" | "ocr" | "text_layer" | "unreadable";
export type FieldClass = { kind: FieldKind; badge: string; value: string | null; weRead: string | null };

/** The D5 table: which badge and which value a field gets. A confirmation always wins. */
export function classifyField(f: FieldOut): FieldClass {
  const c = f.confirmation;
  if (c !== null) {
    if (c.action === "confirmed") return { kind: "confirmed", badge: S.document.badges.confirmed, value: c.value, weRead: null };
    if (c.action === "corrected") return { kind: "corrected", badge: S.document.badges.corrected, value: c.value, weRead: f.read_value };
    return { kind: "rejected", badge: S.document.badges.rejected, value: null, weRead: null };
  }
  if (f.read_value === null) return { kind: "unreadable", badge: S.document.badges.unreadable, value: null, weRead: null };
  if (f.read_by === "ocr") return { kind: "ocr", badge: S.document.badges.ocr, value: f.read_value, weRead: null };
  return { kind: "text_layer", badge: S.document.badges.text_layer, value: f.read_value, weRead: null };
}

export function needsConfirmation(f: FieldOut): boolean {
  return f.confirmation === null && f.needs_confirmation;
}

/** Fields that still need the user's confirmation first; otherwise the server's order. */
export function sortFields(fields: FieldOut[]): FieldOut[] {
  return [...fields.filter(needsConfirmation), ...fields.filter((f) => !needsConfirmation(f))];
}

const ACTIVE = new Set<string>(["queued", "processing"]);
const safeId = (name: string): string => name.replace(/[^A-Za-z0-9_-]/g, "_");
const fid = (name: string, part: string): string => `field-${safeId(name)}${part === "" ? "" : `-${part}`}`;

function localError(message: string): ErrorView {
  return { kind: "rejected", message, requestId: null, retryAfterSeconds: null, canRetry: false, action: null, fields: [] };
}

type Editor = { value: string; error: ErrorView | null; saving: boolean };
type HistoryState = { open: boolean; loading: boolean; versions: FieldHistory["versions"] | null; error: unknown };
type State = {
  doc: DocumentDetail | null;
  loadError: unknown;
  alert: ErrorView | null;
  editors: Record<string, Editor>;
  history: Record<string, HistoryState>;
  saving: Set<string>;
  working: boolean;
};

export function mountDocument(ctx: ViewContext, id: string): ViewHandle {
  const call = callOf(ctx);
  const timers = ctx.timers ?? defaultTimers;
  const ctl = linkedController(ctx.signal);
  const st: State = { doc: null, loadError: null, alert: null, editors: {}, history: {}, saving: new Set(), working: false };
  const path = `/v1/documents/${id}`;
  let timer: unknown = null;
  let step = 0;
  let lastStatus = "";
  let disposed = false;
  let seq = 0;
  let pendingFocus: string | null = null;

  const live = (): boolean => !disposed && !ctl.signal.aborted;
  function draw(): void {
    if (!live()) return;
    ctx.update(detailView(st, actions));
    if (pendingFocus !== null) {
      const f = pendingFocus;
      pendingFocus = null;
      ctx.focus(f);
    }
  }
  function clearTimer(): void {
    if (timer !== null) timers.clearTimeout(timer);
    timer = null;
  }
  function schedule(): void {
    clearTimer();
    if (!live() || st.doc === null || !ACTIVE.has(st.doc.status)) return;
    timer = timers.setTimeout(tick, pollDelay(step));
  }
  function tick(): void {
    timer = null;
    if (!live()) return;
    if (ctx.visible !== undefined && !ctx.visible()) {
      timer = timers.setTimeout(tick, pollDelay(step));
      return;
    }
    void load();
  }

  async function load(): Promise<void> {
    const mine = ++seq;
    try {
      const d = await call<DocumentDetail>("GET", path, { signal: ctl.signal });
      if (!live() || mine !== seq) return;
      st.doc = d;
      st.loadError = null;
      step = d.status !== lastStatus ? 0 : step + 1;
      lastStatus = d.status;
      draw();
      schedule();
    } catch (e) {
      if (isAbort(e) || !live() || mine !== seq) return;
      st.loadError = e;
      clearTimer();
      pendingFocus = ALERT_ID;
      draw();
    }
  }

  function replaceField(f: FieldOut): void {
    if (st.doc === null) return;
    st.doc = { ...st.doc, fields: st.doc.fields.map((x) => (x.name === f.name ? f : x)) };
  }

  async function save(name: string, action: FieldAction, value?: string): Promise<void> {
    const f = st.doc?.fields.find((x) => x.name === name);
    if (f === undefined || st.saving.has(name)) return;
    st.alert = null;
    st.saving.add(name);
    const ed = st.editors[name];
    if (ed !== undefined) {
      ed.saving = true;
      ed.error = null;
    }
    draw();
    const body: { action: FieldAction; value?: string; expected_version: number } = { action, expected_version: f.version };
    if (value !== undefined) body.value = value;
    try {
      const updated = await call<FieldOut>("PUT", `${path}/fields/${encodeURIComponent(name)}`, { json: body, signal: ctl.signal });
      if (!live()) return;
      replaceField(updated);
      delete st.editors[name];
      st.history[name] = { open: false, loading: false, versions: null, error: null };
      pendingFocus = fid(name, "title");
    } catch (e) {
      if (isAbort(e) || !live()) return;
      const v = describeError(e);
      if (v.kind === "conflict" || v.kind === "not_ready") {
        // someone (or another tab) changed it: show the fresh state, never retry silently
        st.editors = {};
        st.alert = v;
        pendingFocus = ALERT_ID;
        st.saving.delete(name);
        await load();
        // "still being read" would be wrong for a document that turned out to be unreadable
        if (live()) {
          const unreadable = v.kind === "not_ready" && st.doc?.status === "needs_review";
          st.alert = unreadable ? null : v;
          pendingFocus = unreadable ? null : ALERT_ID;
          draw();
        }
        return;
      }
      const open = st.editors[name];
      if (open !== undefined) {
        open.error = v;
        open.saving = false;
        pendingFocus = fid(name, "value");
      } else {
        st.alert = v;
        pendingFocus = ALERT_ID;
      }
    } finally {
      st.saving.delete(name);
      const e2 = st.editors[name];
      if (e2 !== undefined) e2.saving = false;
    }
    draw();
  }

  async function toggleHistory(name: string): Promise<void> {
    const cur = st.history[name];
    if (cur?.open === true) {
      cur.open = false;
      draw();
      return;
    }
    const hs: HistoryState = { open: true, loading: true, versions: null, error: null };
    st.history[name] = hs;
    draw();
    try {
      const res = await call<FieldHistory>("GET", `${path}/fields/${encodeURIComponent(name)}/history`, { signal: ctl.signal });
      if (!live()) return;
      hs.versions = res.versions;
    } catch (e) {
      if (isAbort(e) || !live()) return;
      hs.error = e;
    }
    hs.loading = false;
    draw();
  }

  const actions: Actions = {
    refresh: () => void load(),
    retryLoad: () => {
      st.loadError = null;
      st.doc = null;
      draw();
      void load();
    },
    reprocess: () => {
      void (async () => {
        st.alert = null;
        st.working = true;
        draw();
        try {
          await call<DocumentCreated>("POST", `${path}/reprocess`, { signal: ctl.signal });
          if (!live()) return;
          step = 0;
          lastStatus = "";
          st.working = false;
          await load();
        } catch (e) {
          if (isAbort(e) || !live()) return;
          st.working = false;
          st.alert = describeError(e);
          pendingFocus = ALERT_ID;
          draw();
        }
      })();
    },
    confirm: (name) => void save(name, "confirmed"),
    reject: (name) => void save(name, "rejected"),
    openEditor: (name) => {
      const f = st.doc?.fields.find((x) => x.name === name);
      if (f === undefined) return;
      st.editors[name] = { value: f.confirmation?.value ?? f.read_value ?? "", error: null, saving: false };
      pendingFocus = fid(name, "value");
      draw();
    },
    typeValue: (name, v) => {
      const ed = st.editors[name];
      if (ed !== undefined) ed.value = v;
    },
    cancelEditor: (name) => {
      delete st.editors[name];
      pendingFocus = fid(name, "title");
      draw();
    },
    submitEditor: (name) => {
      const ed = st.editors[name];
      if (ed === undefined) return;
      const v = ed.value.trim();
      if (v === "") {
        ed.error = localError(S.errors.fieldInvalid);
        pendingFocus = fid(name, "value");
        draw();
        return;
      }
      void save(name, "corrected", v);
    },
    history: (name) => void toggleHistory(name),
  };

  ctl.signal.addEventListener("abort", () => {
    disposed = true;
    clearTimer();
  });
  draw();
  void load();
  return {
    dispose: () => {
      disposed = true;
      clearTimer();
      ctl.abort();
    },
  };
}

type Actions = {
  refresh(): void;
  retryLoad(): void;
  reprocess(): void;
  confirm(name: string): void;
  reject(name: string): void;
  openEditor(name: string): void;
  typeValue(name: string, v: string): void;
  cancelEditor(name: string): void;
  submitEditor(name: string): void;
  history(name: string): void;
};

function detailView(st: State, a: Actions): VNode {
  const d = st.doc;
  const loading = d === null && st.loadError === null;
  return h(
    "div",
    { class: "view view-document", "aria-busy": loading ? "true" : null },
    h("p", {}, h("a", { href: "#/documents" }, S.document.backToDocuments)),
    h("h1", { id: HEADING_ID, tabindex: "-1" }, S.document.title),
    st.loadError !== null ? withId(errorBox(describeError(st.loadError), { onRetry: a.retryLoad }), ALERT_ID) : null,
    st.alert !== null ? withId(errorBox(st.alert), ALERT_ID) : null,
    loading ? h("p", {}, S.common.loading) : null,
    d !== null ? body(d, st, a) : null,
  );
}

function body(d: DocumentDetail, st: State, a: Actions): VNode {
  const label = documentLabel(d);
  const date = formatDate(d.created_at);
  const active = ACTIVE.has(d.status);
  return h(
    "div",
    {},
    h("p", { class: "doc-meta" }, `${kindLabel(d.kind)}${date !== "" ? `, ${S.documents.uploadedOn(date)}` : ""}`),
    h("p", {}, statusChip(d.status)),
    active
      ? h("div", { class: "reading" },
          h("p", { role: "status", "aria-live": "polite" }, S.document.stillReading),
          h("button", { type: "button", on: { click: () => a.refresh() } }, S.document.refresh))
      : null,
    d.status === "failed"
      ? h("div", { class: "doc-failed" },
          h("p", {}, S.document.failed),
          h("p", {}, failureText(d.error_code)))
      : null,
    !active
      ? h("button", { type: "button", disabled: st.working, "aria-label": S.documents.reprocessFor(label), on: { click: () => a.reprocess() } }, S.document.reprocess)
      : null,
    d.status === "ready" ? fieldsSection(d, st, a) : null,
    d.status === "needs_review" ? unreadableSection(d, st, a) : null,
    pagesSection(d.pages),
  );
}

function fieldsSection(d: DocumentDetail, st: State, a: Actions): VNode {
  const fields = sortFields(d.fields);
  const open = d.fields.filter(needsConfirmation).length;
  const fromScan = d.fields.some((f) => f.read_by === "ocr") || d.pages.some((p) => p.text_source === "ocr");
  return h(
    "section",
    { "aria-labelledby": "fields-heading" },
    h("h2", { id: "fields-heading" }, S.document.fieldsHeading),
    fromScan ? h("p", { class: "scan-notice" }, S.document.scanNotice) : null,
    open > 0 ? h("p", { class: "needs-count", role: "status" }, S.document.needsCheckCount(open)) : null,
    fields.length === 0 ? h("p", {}, S.document.noFields) : h("ul", { class: "fields" }, fields.map((f) => fieldCard(f, st, a))),
  );
}

/** Nothing could be read, so there is nothing to check. Earlier answers are shown, not editable. */
function unreadableSection(d: DocumentDetail, st: State, a: Actions): VNode {
  const answered = d.fields.filter((f) => f.confirmation !== null);
  return h(
    "div",
    {},
    h("p", {}, S.document.needsReviewIntro),
    answered.length === 0
      ? null
      : h("section", { "aria-labelledby": "fields-heading" },
          h("h2", { id: "fields-heading" }, S.document.earlierAnswers),
          h("p", {}, S.document.earlierAnswersNote),
          h("ul", { class: "fields" }, answered.map((f) => fieldCard(f, st, a, false)))),
  );
}

function fieldCard(f: FieldOut, st: State, a: Actions, editable = true): VNode {
  const label = fieldLabel(f.name);
  const c = classifyField(f);
  const needs = needsConfirmation(f);
  const ed = st.editors[f.name];
  const hist = st.history[f.name];
  const saving = st.saving.has(f.name);
  const valueClass = c.kind === "ocr" ? "value value-unconfirmed" : "value";
  const showWeRead = c.weRead !== null && !f.source_label.includes(c.weRead);
  return h(
    "li",
    { class: needs ? "field field-needs" : "field", id: fid(f.name, "") },
    h("h3", { id: fid(f.name, "title"), tabindex: "-1" }, label),
    needs ? h("p", { class: "needs" }, S.document.needsConfirmation) : null,
    h("p", { class: `badge badge-${c.kind}` }, c.badge),
    c.kind === "unreadable" ? h("p", { class: "value value-none" }, S.document.notFoundValue) : null,
    c.value !== null ? h("p", { class: valueClass }, c.value) : null,
    c.kind === "ocr" ? h("p", { class: "note" }, S.document.ocrNotUsed) : null,
    showWeRead && c.weRead !== null ? h("p", { class: "note" }, S.document.weRead(c.weRead)) : null,
    f.source_label !== "" ? h("p", { class: "source" }, f.source_label) : null,
    !editable
      ? null
      : ed === undefined
      ? h("div", { class: "actions" },
          f.read_value !== null
            ? h("button", { type: "button", disabled: saving, "aria-label": S.document.confirmFor(label), on: { click: () => a.confirm(f.name) } }, S.document.confirm)
            : null,
          h("button", { type: "button", disabled: saving, "aria-label": S.document.changeFor(label), on: { click: () => a.openEditor(f.name) } }, S.document.change),
          h("button", { type: "button", disabled: saving, "aria-label": S.document.rejectFor(label), on: { click: () => a.reject(f.name) } }, S.document.reject))
      : editor(f, ed, a),
    h("button", {
      type: "button", class: "link", "aria-expanded": hist?.open === true ? "true" : "false", "aria-controls": fid(f.name, "history"),
      "aria-label": S.document.historyFor(label), on: { click: () => a.history(f.name) },
    }, S.document.history),
    hist?.open === true ? historyPanel(f, hist) : null,
  );
}

function editor(f: FieldOut, ed: Editor, a: Actions): VNode {
  const inputId = fid(f.name, "value");
  const errId = fid(f.name, "error");
  return h(
    "form",
    { id: fid(f.name, "form"), class: "editor", on: { submit: (e) => { e.preventDefault(); a.submitEditor(f.name); } } },
    h("label", { for: inputId }, S.document.newValueLabel),
    h("input", {
      id: inputId, type: "text", value: ed.value, autocomplete: "off", spellcheck: "false", autocapitalize: "off",
      "aria-describedby": ed.error !== null ? errId : null, "aria-invalid": ed.error !== null ? "true" : null,
      on: { input: (e) => a.typeValue(f.name, String((e.target as { value?: unknown } | null)?.value ?? "")) },
    }),
    ed.error !== null ? withId(errorBox(ed.error), errId) : null,
    h("button", { type: "submit", disabled: ed.saving }, S.common.save),
    h("button", { type: "button", on: { click: () => a.cancelEditor(f.name) } }, S.common.cancel),
  );
}

function historyPanel(f: FieldOut, hs: HistoryState): VNode {
  return h(
    "div",
    { class: "history", id: fid(f.name, "history") },
    hs.loading ? h("p", { role: "status" }, S.common.loading) : null,
    hs.error !== null ? errorBox(describeError(hs.error)) : null,
    hs.versions !== null && hs.versions.length === 0 ? h("p", {}, S.document.historyEmpty) : null,
    hs.versions !== null && hs.versions.length > 0
      ? h("ol", {}, hs.versions.map((v) => {
          const date = formatDate(v.created_at);
          const badge = Object.hasOwn(S.document.badges, v.action) ? S.document.badges[v.action] : "";
          return h("li", {},
            h("p", {}, `${S.document.historyVersion(v.version)}${date !== "" ? `, ${date}` : ""}`),
            h("p", {}, badge),
            v.value !== null ? h("p", { class: "value" }, v.value) : null,
            v.read_value !== null && v.action === "corrected" ? h("p", { class: "note" }, S.document.weRead(v.read_value)) : null);
        }))
      : null,
  );
}

function pagesSection(pages: PageOut[]): VNode | null {
  const poor = pages.filter((p) => p.quality === "poor" || p.quality === "unreadable");
  if (poor.length === 0) return null;
  return h(
    "section",
    { "aria-labelledby": "pages-heading" },
    h("h2", { id: "pages-heading" }, S.document.poorPages),
    h("ul", {}, poor.map((p) => h("li", {}, h("p", {}, S.document.page(p.page)), p.reasons.length > 0 ? h("ul", {}, p.reasons.map((r) => h("li", {}, r))) : null))),
  );
}
