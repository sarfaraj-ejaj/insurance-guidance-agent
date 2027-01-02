// Bill entry and result (#/expenses). The typed bill and the result live in this closure only: nothing
// is stored, so leaving or reloading loses them. The server decides and words every result.
import { describeError, isAbort } from "../../api/errors.js";
import type { Citation, DocumentDetail, DocumentList, DocumentSummary, ExpenseAssessment, ExpenseCategory, ExpenseRequest } from "../../api/types.js";
import { S } from "../../strings.js";
import type { PageText, PanelState } from "../../ui/citation/index.js";
import { errorBox } from "../../ui/errorBox.js";
import { h, type VNode } from "../../ui/h.js";
import { claimError } from "../claim/shared.js";
import { ALERT_ID, HEADING_ID, callOf, linkedController, withId, type ViewContext, type ViewHandle } from "../documents/context.js";
import { documentLabel } from "../documents/index.js";
import { CATEGORIES, needsDays, readLines, type LineDraft, type LineError } from "./input.js";
import { resultView, type ResultCtx } from "./result.js";

const MAX_LINES = 30;
const MAX_SUPPORTING = 3;
const SAFE_ID = /^[A-Za-z0-9_-]{1,64}$/;

type State = {
  docs: DocumentSummary[] | null;
  loadError: unknown;
  policy: string;
  supporting: Set<string>;
  admission: string;
  lines: LineDraft[];
  invalid: LineError[];
  localError: string;
  unconfirmed: boolean;
  submitting: boolean;
  error: unknown;
  result: ExpenseAssessment | null;
};

type Actions = {
  setPolicy(v: string): void;
  toggle(id: string, on: boolean): void;
  setAdmission(v: string): void;
  setCategory(line: LineDraft, v: string): void;
  addLine(): void;
  removeLine(key: number): void;
  submit(): void;
  edit(): void;
  reload(): void;
};

export function mountExpenses(ctx: ViewContext): ViewHandle {
  const call = callOf(ctx);
  const ctl = linkedController(ctx.signal);
  let nextKey = 1;
  const blank = (): LineDraft => ({ key: nextKey++, category: "", amount: "", days: "" });
  const st: State = { docs: null, loadError: null, policy: "", supporting: new Set(), admission: "", lines: [blank()], invalid: [], localError: "", unconfirmed: false, submitting: false, error: null, result: null };
  const panels = new Map<string, PanelState>();
  let pendingFocus: string | null = null;
  const live = (): boolean => !ctl.signal.aborted;

  const draw = (): void => {
    if (!live()) return;
    ctx.update(view(st, actions, resultCtx));
    if (pendingFocus !== null) {
      const f = pendingFocus;
      pendingFocus = null;
      ctx.focus(f);
    }
  };

  async function checkPolicy(id: string): Promise<void> {
    const was = st.unconfirmed;
    st.unconfirmed = false;
    if (SAFE_ID.test(id)) {
      try {
        const d = await call<DocumentDetail>("GET", `/v1/documents/${id}`, { signal: ctl.signal });
        if (!live() || st.policy !== id) return;
        st.unconfirmed = d.fields.some((f) => f.needs_confirmation);
      } catch {
        // the warning is a convenience: the server still decides
      }
    }
    if (st.unconfirmed !== was && st.result === null) draw();
  }

  async function load(): Promise<void> {
    st.loadError = null;
    draw();
    try {
      const res = await call<DocumentList>("GET", "/v1/documents", { signal: ctl.signal });
      if (!live()) return;
      st.docs = res.documents;
      st.policy = res.documents.find((d) => d.kind === "policy" && d.status === "ready")?.id ?? "";
      draw();
      await checkPolicy(st.policy);
    } catch (e) {
      if (isAbort(e) || !live()) return;
      st.loadError = e;
      pendingFocus = ALERT_ID;
      draw();
    }
  }

  async function submit(): Promise<void> {
    if (st.submitting || st.policy === "") return;
    const { lines, errors } = readLines(st.lines);
    st.error = null;
    st.invalid = errors;
    st.localError = errors.length > 0 ? S.expenses.checkMarked : st.supporting.size > MAX_SUPPORTING ? S.expenses.supportingTooMany : "";
    if (st.localError !== "") {
      pendingFocus = ALERT_ID;
      return draw();
    }
    st.submitting = true;
    draw();
    const body: ExpenseRequest = {
      policy_document_id: st.policy,
      supporting_document_ids: [...st.supporting],
      admission_date: st.admission || null,
      lines,
    };
    try {
      const res = await call<ExpenseAssessment>("POST", "/v1/private/expense-check", { json: body, signal: ctl.signal });
      if (!live()) return;
      st.result = res;
      panels.clear();
      pendingFocus = HEADING_ID;
    } catch (e) {
      if (isAbort(e) || !live()) return;
      st.error = e;
      pendingFocus = ALERT_ID;
    }
    st.submitting = false;
    draw();
  }

  async function showPage(id: string, c: Citation): Promise<void> {
    const { document_id: documentId, page } = c;
    if (documentId === null || page === null || !SAFE_ID.test(documentId)) return;
    panels.set(id, { kind: "loading" });
    draw();
    const shown = st.result;
    let next: PanelState;
    try {
      const p = await call<PageText>("GET", `/v1/documents/${documentId}/pages/${page}`, { signal: ctl.signal });
      next = { kind: "found", text: p.text, text_source: p.text_source, truncated: p.truncated === true, whole: false };
    } catch (e) {
      if (isAbort(e)) return;
      next = { kind: "error", error: e };
    }
    // Hidden again, or another result since: drop the late page.
    if (!live() || st.result !== shown || !panels.has(id)) return;
    panels.set(id, next);
    draw();
  }

  const resultCtx: ResultCtx = {
    documentLabel: (id) => {
      const d = st.docs?.find((x) => x.id === id);
      return d === undefined ? S.expenses.yourDocument : documentLabel(d);
    },
    panel: (id) => panels.get(id) ?? null,
    show: (id, c) => void showPage(id, c),
    hide: (id) => {
      panels.delete(id);
      draw();
    },
    toggleWhole: (id) => {
      const p = panels.get(id);
      if (p?.kind !== "found") return;
      panels.set(id, { ...p, whole: !p.whole });
      draw();
    },
  };

  const actions: Actions = {
    setPolicy: (v) => {
      st.policy = v;
      st.supporting.delete(v);
      pendingFocus = "exp-policy";
      draw();
      void checkPolicy(v);
    },
    toggle: (id, on) => {
      if (on) st.supporting.add(id);
      else st.supporting.delete(id);
    },
    setAdmission: (v) => {
      st.admission = v;
    },
    setCategory: (line, v) => {
      line.category = (CATEGORIES as string[]).includes(v) ? (v as ExpenseCategory) : "";
      pendingFocus = `exp-cat-${line.key}`;
      draw(); // the days field comes and goes with the kind
    },
    addLine: () => {
      if (st.lines.length >= MAX_LINES) return;
      const line = blank();
      st.lines.push(line);
      pendingFocus = `exp-cat-${line.key}`;
      draw();
    },
    removeLine: (key) => {
      const i = st.lines.findIndex((l) => l.key === key);
      if (i < 0 || st.lines.length === 1) return;
      st.lines.splice(i, 1);
      pendingFocus = `exp-cat-${st.lines[Math.max(i - 1, 0)]?.key}`;
      draw();
    },
    submit: () => void submit(),
    edit: () => {
      st.result = null;
      panels.clear();
      pendingFocus = HEADING_ID;
      draw();
    },
    reload: () => void load(),
  };

  void load();
  return { dispose: () => ctl.abort() };
}

const valueOf = (e: Event): string => String((e.target as { value?: unknown } | null)?.value ?? "");

function view(st: State, a: Actions, resultCtx: ResultCtx): VNode {
  const loading = st.docs === null && st.loadError === null;
  const ready = (st.docs ?? []).filter((d) => d.status === "ready");
  const policies = ready.filter((d) => d.kind === "policy");
  const err = st.error !== null ? claimError(st.error) : null;
  return h(
    "div",
    { class: "view view-expenses", "aria-busy": loading || st.submitting ? "true" : null },
    h("h1", { id: HEADING_ID, tabindex: "-1" }, S.expenses.title),
    h("p", {}, S.expenses.scope),
    h("p", {}, h("a", { class: "link", href: "#/chat" }, S.expenses.askTreatment)),
    h("p", { class: "help" }, S.expenses.notSaved),
    st.loadError !== null ? withId(errorBox(describeError(st.loadError), { onRetry: a.reload }), ALERT_ID) : null,
    err !== null ? withId(errorBox(err, { onRetry: a.submit }), ALERT_ID) : null,
    st.localError !== "" ? withId(h("div", { class: "error", role: "alert", tabindex: "-1" }, h("p", {}, st.localError)), ALERT_ID) : null,
    loading ? h("p", {}, S.common.loading) : null,
    st.docs !== null && policies.length === 0
      ? h("div", {}, h("p", {}, S.expenses.policyNone), h("p", {}, h("a", { class: "button", href: "#/documents" }, S.expenses.policyUpload)))
      : null,
    st.result !== null
      ? [h("div", { class: "actions" }, h("button", { type: "button", on: { click: () => a.edit() } }, S.expenses.edit)), resultView(st.result, resultCtx)]
      : st.docs !== null && policies.length > 0
        ? form(st, a, policies, ready.filter((d) => d.id !== st.policy))
        : null,
  );
}

function form(st: State, a: Actions, policies: DocumentSummary[], others: DocumentSummary[]): VNode {
  return h(
    "form",
    { class: "expense-form", novalidate: true, on: { submit: (e) => { e.preventDefault(); a.submit(); } } },
    h("div", { class: "field" },
      h("label", { for: "exp-policy" }, S.expenses.policyLabel),
      h("select", { id: "exp-policy", on: { change: (e) => a.setPolicy(valueOf(e)) } },
        policies.map((d) => h("option", { value: d.id, selected: d.id === st.policy }, documentLabel(d))))),
    st.unconfirmed
      ? h("div", { class: "notice", role: "note" },
          h("p", {}, S.expenses.unconfirmedWarning),
          h("p", {}, h("a", { href: `#/documents/${st.policy}` }, S.expenses.checkDocument)))
      : null,
    h("fieldset", {},
      h("legend", {}, S.expenses.supportingLabel),
      others.length === 0 ? h("p", {}, S.expenses.supportingNone) : null,
      others.map((d) =>
        h("div", { class: "check" },
          h("input", { id: `exp-doc-${d.id}`, type: "checkbox", value: d.id, checked: st.supporting.has(d.id), on: { change: (e) => a.toggle(d.id, (e.target as { checked?: boolean } | null)?.checked === true) } }),
          h("label", { for: `exp-doc-${d.id}` }, documentLabel(d))))),
    h("div", { class: "field" },
      h("label", { for: "exp-admission" }, S.expenses.admissionDate),
      h("input", { id: "exp-admission", type: "date", value: st.admission, on: { change: (e) => a.setAdmission(valueOf(e)) } })),
    h("h2", {}, S.expenses.linesHeading),
    h("p", { class: "help" }, S.expenses.oneRate),
    st.lines.map((line, i) => lineFields(st, a, line, i)),
    st.lines.length < MAX_LINES
      ? h("div", { class: "actions" }, h("button", { type: "button", class: "secondary", on: { click: () => a.addLine() } }, S.expenses.addLine))
      : null,
    h("p", { class: "status", role: "status", "aria-live": "polite" }, st.submitting ? S.expenses.checking : ""),
    h("button", { type: "submit", disabled: st.submitting }, S.expenses.submit),
  );
}

function lineFields(st: State, a: Actions, line: LineDraft, i: number): VNode {
  const bad = (field: LineError["field"]): boolean => st.invalid.some((e) => e.key === line.key && e.field === field);
  const field = (name: LineError["field"], label: string, message: string, control: (id: string, aria: Record<string, string | null>) => VNode): VNode => {
    const id = `exp-${name}-${line.key}`;
    const wrong = bad(name);
    return h("div", { class: "field" },
      h("label", { for: id }, label),
      control(id, { "aria-invalid": wrong ? "true" : null, "aria-describedby": wrong ? `${id}-error` : null }),
      wrong ? h("p", { class: "field-error", id: `${id}-error` }, message) : null);
  };
  return h(
    "fieldset",
    { class: "expense-entry" },
    h("legend", {}, S.expenses.lineNumber(i + 1)),
    field("cat", S.expenses.categoryLabel, S.expenses.categoryInvalid, (id, aria) =>
      h("select", { id, ...aria, on: { change: (e) => a.setCategory(line, valueOf(e)) } },
        h("option", { value: "", selected: line.category === "" }, S.expenses.categoryPrompt),
        CATEGORIES.map((c) => h("option", { value: c, selected: c === line.category }, S.expenses.categories[c])))),
    field("amt", S.expenses.amountLabel, S.expenses.amountInvalid, (id, aria) =>
      h("input", { id, ...aria, type: "text", inputmode: "decimal", autocomplete: "off", value: line.amount, on: { input: (e) => { line.amount = valueOf(e); } } })),
    needsDays(line.category)
      ? field("days", S.expenses.daysLabel, S.expenses.daysInvalid, (id, aria) =>
          h("input", { id, ...aria, type: "text", inputmode: "numeric", autocomplete: "off", value: line.days, on: { input: (e) => { line.days = valueOf(e); } } }))
      : null,
    st.lines.length > 1
      ? h("button", { type: "button", class: "secondary", "aria-label": S.expenses.removeLine(i + 1), on: { click: () => a.removeLine(line.key) } }, S.expenses.remove)
      : null,
  );
}
