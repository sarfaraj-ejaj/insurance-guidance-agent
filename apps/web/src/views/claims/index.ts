// Claims list (#/claims) and the new-claim form (#/claims/new). Thin: the form sends enums, ids and
// ISO dates only; the server decides everything else and its fixed refusal text is shown as is.
import { describeError, isAbort } from "../../api/errors.js";
import type { ClaimList, ClaimSummary, ClaimType, DocumentDetail, DocumentList, DocumentSummary } from "../../api/types.js";
import { S } from "../../strings.js";
import { errorBox } from "../../ui/errorBox.js";
import { h, type VNode } from "../../ui/h.js";
import { claimError, claimTypeLabel, goTo, type ClaimViewContext } from "../claim/shared.js";
import { ALERT_ID, HEADING_ID, callOf, formatDate, linkedController, withId, type ViewHandle } from "../documents/context.js";
import { documentLabel } from "../documents/index.js";

export type { ClaimViewContext } from "../claim/shared.js";

const TYPES: readonly ClaimType[] = ["cashless", "reimbursement", "pre_authorisation"];
const MAX_SUPPORTING = 3;

export function claimStatusText(status: string): string {
  return Object.hasOwn(S.claims.statuses, status) ? S.claims.statuses[status as keyof typeof S.claims.statuses] : S.claims.statusUnknown;
}

// ---- list ---------------------------------------------------------------------------------------

type ListState = { list: ClaimList | null; error: unknown };

export function mountClaims(ctx: ClaimViewContext): ViewHandle {
  const call = callOf(ctx);
  const ctl = linkedController(ctx.signal);
  const st: ListState = { list: null, error: null };
  let pendingFocus: string | null = null;
  const live = (): boolean => !ctl.signal.aborted;
  const draw = (): void => {
    if (!live()) return;
    ctx.update(listView(st, load));
    if (pendingFocus !== null) {
      const f = pendingFocus;
      pendingFocus = null;
      ctx.focus(f);
    }
  };
  async function load(): Promise<void> {
    st.error = null;
    st.list = null;
    draw();
    try {
      const list = await call<ClaimList>("GET", "/v1/private/claims", { signal: ctl.signal });
      if (!live()) return;
      st.list = list;
    } catch (e) {
      if (isAbort(e) || !live()) return;
      st.error = e;
      pendingFocus = ALERT_ID;
    }
    draw();
  }
  void load();
  return { dispose: () => ctl.abort() };
}

function summaryRow(c: ClaimSummary): VNode {
  const total = c.counts["total"] ?? 0;
  const done = c.counts["done"] ?? 0;
  const date = formatDate(c.generated_at);
  const label = `${claimTypeLabel(c.claim_type)}${date !== "" ? `, ${date}` : ""}`;
  return h(
    "li",
    { class: "claim", id: `claim-${c.id}` },
    h("p", { class: "doc-title" }, claimTypeLabel(c.claim_type)),
    date !== "" ? h("p", { class: "doc-date" }, S.claims.builtOn(date)) : null,
    h("p", {}, h("span", { class: `chip chip-${Object.hasOwn(S.claims.statuses, c.status) ? c.status : "unknown"}` }, claimStatusText(c.status))),
    c.status === "ready" && total > 0 ? h("p", { class: "doc-meta" }, S.claims.itemCount(total), done > 0 ? `, ${S.claims.doneCount(done)}` : "") : null,
    h("a", { class: "button", href: `#/claims/${c.id}`, "aria-label": S.claims.openFor(label) }, S.claims.open),
  );
}

function listView(st: ListState, reload: () => void): VNode {
  const loading = st.list === null && st.error === null;
  return h(
    "div",
    { class: "view view-claims", "aria-busy": loading ? "true" : null },
    h("h1", { id: HEADING_ID, tabindex: "-1" }, S.claims.title),
    h("p", {}, h("a", { class: "button", href: "#/claims/new" }, S.claims.start)),
    st.error !== null ? withId(errorBox(describeError(st.error), { onRetry: reload }), ALERT_ID) : null,
    loading ? h("p", {}, S.claims.loadingList) : null,
    st.list !== null && st.list.cases.length === 0 ? h("p", { class: "empty" }, S.claims.empty) : null,
    st.list !== null && st.list.cases.length > 0 ? h("ul", { class: "claims", "aria-label": S.claims.listLabel }, st.list.cases.map(summaryRow)) : null,
    st.list !== null ? h("p", { class: "disclaimer" }, st.list.disclaimer) : null,
  );
}

// ---- new claim ----------------------------------------------------------------------------------

type FormState = {
  docs: DocumentSummary[] | null;
  loadError: unknown;
  type: ClaimType;
  policy: string;
  supporting: Set<string>;
  dates: { admission: string; discharge: string; event: string };
  unconfirmed: boolean;
  submitting: boolean;
  error: unknown;
  localError: string;
};

export function mountNewClaim(ctx: ClaimViewContext): ViewHandle {
  const call = callOf(ctx);
  const ctl = linkedController(ctx.signal);
  const st: FormState = { docs: null, loadError: null, type: "cashless", policy: "", supporting: new Set(), dates: { admission: "", discharge: "", event: "" }, unconfirmed: false, submitting: false, error: null, localError: "" };
  let pendingFocus: string | null = null;
  const live = (): boolean => !ctl.signal.aborted;
  const draw = (): void => {
    if (!live()) return;
    ctx.update(formView(st, actions));
    if (pendingFocus !== null) {
      const f = pendingFocus;
      pendingFocus = null;
      ctx.focus(f);
    }
  };

  async function checkPolicy(id: string): Promise<void> {
    st.unconfirmed = false;
    if (id === "") return draw();
    try {
      const d = await call<DocumentDetail>("GET", `/v1/documents/${id}`, { signal: ctl.signal });
      if (!live() || st.policy !== id) return;
      st.unconfirmed = d.fields.some((f) => f.needs_confirmation);
    } catch {
      // the warning is a convenience: the server still decides
    }
    draw();
  }

  async function load(): Promise<void> {
    st.loadError = null;
    try {
      const res = await call<DocumentList>("GET", "/v1/documents", { signal: ctl.signal });
      if (!live()) return;
      st.docs = res.documents;
      const first = res.documents.find((d) => d.kind === "policy" && d.status === "ready");
      st.policy = first?.id ?? "";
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
    st.localError = "";
    st.error = null;
    if (st.supporting.size > MAX_SUPPORTING) {
      st.localError = S.claims.supportingTooMany;
      pendingFocus = ALERT_ID;
      return draw();
    }
    st.submitting = true;
    draw();
    const body = {
      claim_type: st.type,
      policy_document_id: st.policy,
      supporting_document_ids: [...st.supporting],
      admission_date: st.dates.admission || null,
      discharge_date: st.dates.discharge || null,
      event_date: st.dates.event || null,
    };
    try {
      const out = await call<{ case_id: string; status: string }>("POST", "/v1/private/claims", { json: body, signal: ctl.signal });
      if (!live()) return;
      goTo(ctx, `#/claims/${out.case_id}`);
    } catch (e) {
      if (isAbort(e) || !live()) return;
      st.submitting = false;
      st.error = e;
      pendingFocus = ALERT_ID;
      draw();
    }
  }

  const actions: FormActions = {
    setType: (v) => {
      if ((TYPES as readonly string[]).includes(v)) st.type = v as ClaimType;
    },
    setPolicy: (v) => {
      st.policy = v;
      void checkPolicy(v);
    },
    toggle: (id, on) => {
      if (on) st.supporting.add(id);
      else st.supporting.delete(id);
    },
    setDate: (k, v) => {
      st.dates = { ...st.dates, [k]: v };
    },
    submit: () => void submit(),
    reload: () => void load(),
  };
  draw();
  void load();
  return { dispose: () => ctl.abort() };
}

type FormActions = {
  setType(v: string): void;
  setPolicy(v: string): void;
  toggle(id: string, on: boolean): void;
  setDate(k: "admission" | "discharge" | "event", v: string): void;
  submit(): void;
  reload(): void;
};

const valueOf = (e: Event): string => String((e.target as { value?: unknown } | null)?.value ?? "");

function formView(st: FormState, a: FormActions): VNode {
  const loading = st.docs === null && st.loadError === null;
  const ready = (st.docs ?? []).filter((d) => d.status === "ready");
  const policies = ready.filter((d) => d.kind === "policy");
  const others = ready.filter((d) => d.id !== st.policy);
  const err = st.error !== null ? claimError(st.error) : null;
  return h(
    "div",
    { class: "view view-claim-new", "aria-busy": loading ? "true" : null },
    h("p", {}, h("a", { href: "#/claims" }, S.claim.allClaims)),
    h("h1", { id: HEADING_ID, tabindex: "-1" }, S.claims.newTitle),
    st.loadError !== null ? withId(errorBox(describeError(st.loadError), { onRetry: a.reload }), ALERT_ID) : null,
    err !== null ? withId(errorBox(err), ALERT_ID) : null,
    st.localError !== "" ? withId(h("div", { class: "error", role: "alert", tabindex: "-1" }, h("p", {}, st.localError)), ALERT_ID) : null,
    loading ? h("p", {}, S.common.loading) : null,
    st.docs !== null && policies.length === 0
      ? h("div", {}, h("p", {}, S.claims.policyNone), h("p", {}, h("a", { class: "button", href: "#/documents" }, S.claims.policyUpload)))
      : null,
    st.docs !== null && policies.length > 0 ? form(st, a, policies, others) : null,
  );
}

function form(st: FormState, a: FormActions, policies: DocumentSummary[], others: DocumentSummary[]): VNode {
  const dateField = (k: "admission" | "discharge" | "event", id: string, label: string): VNode =>
    h("div", { class: "field" },
      h("label", { for: id }, label),
      h("input", { id, type: "date", value: st.dates[k], on: { change: (e) => a.setDate(k, valueOf(e)) } }));
  return h(
    "form",
    { class: "claim-form", on: { submit: (e) => { e.preventDefault(); a.submit(); } } },
    h("div", { class: "field" },
      h("label", { for: "claim-type" }, S.claims.claimTypeLabel),
      h("select", { id: "claim-type", on: { change: (e) => a.setType(valueOf(e)) } },
        TYPES.map((t) => h("option", { value: t, selected: t === st.type }, S.claims.claimTypes[t])))),
    h("div", { class: "field" },
      h("label", { for: "claim-policy" }, S.claims.policyLabel),
      h("select", { id: "claim-policy", on: { change: (e) => a.setPolicy(valueOf(e)) } },
        policies.map((d) => h("option", { value: d.id, selected: d.id === st.policy }, documentLabel(d))))),
    st.unconfirmed
      ? h("div", { class: "notice", role: "note" },
          h("p", {}, S.claims.unconfirmedWarning),
          h("p", {}, h("a", { href: `#/documents/${st.policy}` }, S.claims.checkDocument)))
      : null,
    h("fieldset", {},
      h("legend", {}, S.claims.supportingLabel),
      others.length === 0 ? h("p", {}, S.claims.supportingNone) : null,
      others.map((d) =>
        h("div", { class: "check" },
          h("input", { id: `claim-doc-${d.id}`, type: "checkbox", value: d.id, checked: st.supporting.has(d.id), on: { change: (e) => a.toggle(d.id, (e.target as { checked?: boolean } | null)?.checked === true) } }),
          h("label", { for: `claim-doc-${d.id}` }, documentLabel(d))))),
    dateField("admission", "claim-admission", S.claims.admissionDate),
    dateField("discharge", "claim-discharge", S.claims.dischargeDate),
    dateField("event", "claim-event", S.claims.eventDate),
    h("p", { class: "status", role: "status", "aria-live": "polite" }, st.submitting ? S.claims.creating : ""),
    h("button", { type: "submit", disabled: st.submitting }, S.claims.create),
  );
}
