// One claim checklist (#/claims/{id}): polls while it is being built, then shows the checklist, the
// user's own tick control, dates, refresh and delete. The page says only what the server says about
// the checklist; it adds no sentence about coverage, eligibility, likelihood or payment.
import { isAbort } from "../../api/errors.js";
import type { ClaimCase, ClaimCitation, ClaimItem, Citation, DocumentList, ItemState } from "../../api/types.js";
import { S } from "../../strings.js";
import { citationCard } from "../../ui/citation/index.js";
import { errorBox } from "../../ui/errorBox.js";
import { h, type VNode } from "../../ui/h.js";
import { ALERT_ID, HEADING_ID, callOf, defaultTimers, formatDate, linkedController, withId, type ViewHandle } from "../documents/context.js";
import { documentLabel } from "../documents/index.js";
import { claimError, claimTypeLabel, goTo, type ClaimViewContext } from "./shared.js";

export type { ClaimViewContext } from "./shared.js";

const STATES: readonly ItemState[] = ["todo", "done", "not_applicable"];
const SLOW_AFTER_MS = 180_000;
const GIVE_UP_MS = 900_000;
const LIVE_EVERY_MS = 5_000;

/** Poll delay for how long we have been waiting: 2 s for 20 s, 4 s to 60 s, 5 s to 3 min, then 10 s. */
export function claimPollDelay(waitedMs: number): number {
  if (waitedMs < 20_000) return 2000;
  if (waitedMs < 60_000) return 4000;
  if (waitedMs < SLOW_AFTER_MS) return 5000;
  return 10_000;
}

const toCitation = (id: string, c: ClaimCitation): Citation => ({
  id, source_type: c.source, document_id: c.document_id, version: c.version, page: c.page, bbox: null, quote: c.quote, passage_id: c.passage_id, read_by: c.read_by,
  publisher: c.publisher, reference_no: c.reference_no, issued_on: c.issued_on, effective_from: c.effective_from, effective_to: c.effective_to, clause_ref: c.clause_ref, source_url: c.source_url,
});

type Dates = { admission: string; discharge: string; event: string };
const datesOf = (c: ClaimCase): Dates => ({ admission: c.admission_date ?? "", discharge: c.discharge_date ?? "", event: c.event_date ?? "" });

type State = {
  c: ClaimCase | null;
  loadError: unknown;
  rowError: unknown;
  retry: (() => void) | null;
  notice: string;
  labels: Map<string, string>;
  pending: Set<string>;
  dates: Dates;
  confirmDelete: boolean;
  working: "" | "refreshing" | "saving" | "retrying";
  slow: boolean;
  stopped: boolean;
  liveText: string;
};

export function mountClaim(ctx: ClaimViewContext, id: string): ViewHandle {
  const call = callOf(ctx);
  const timers = ctx.timers ?? defaultTimers;
  const ctl = linkedController(ctx.signal);
  const st: State = { c: null, loadError: null, rowError: null, retry: null, notice: "", labels: new Map(), pending: new Set(), dates: { admission: "", discharge: "", event: "" }, confirmDelete: false, working: "", slow: false, stopped: false, liveText: "" };
  const path = `/v1/private/claims/${id}`;
  let timer: unknown = null;
  let waited = 0;
  let liveAt = -LIVE_EVERY_MS;
  let loadSeq = 0;
  let disposed = false;
  let pendingFocus: string | null = null;
  const live = (): boolean => !disposed && !ctl.signal.aborted;

  function draw(): void {
    if (!live()) return;
    ctx.update(claimView(st, actions));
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
  function setCase(c: ClaimCase): void {
    st.c = c;
    st.loadError = null;
    st.dates = datesOf(c);
    if (c.status === "generating") {
      const text = c.progress !== null ? S.claim.stepOf(c.progress.done, c.progress.total) : S.claim.building;
      if (st.liveText === "" || waited - liveAt >= LIVE_EVERY_MS) {
        st.liveText = text;
        liveAt = waited;
      }
    }
  }
  function schedule(): void {
    clearTimer();
    if (!live() || st.c === null || st.c.status !== "generating") return;
    if (waited >= GIVE_UP_MS) {
      st.stopped = true;
      return;
    }
    const delay = claimPollDelay(waited);
    timer = timers.setTimeout(() => tick(delay), delay);
  }
  function tick(delay: number): void {
    timer = null;
    if (!live()) return;
    if (ctx.visible !== undefined && !ctx.visible()) {
      timer = timers.setTimeout(() => tick(delay), delay); // hidden: wait, do not call the server
      return;
    }
    waited += delay;
    st.slow = waited >= SLOW_AFTER_MS;
    void load(true);
  }

  async function load(polling: boolean): Promise<void> {
    const seq = ++loadSeq;
    try {
      const c = await call<ClaimCase>("GET", path, { signal: ctl.signal });
      if (!live() || seq !== loadSeq) return;
      setCase(c);
      if (c.status !== "generating") st.slow = false;
      schedule();
      draw();
    } catch (e) {
      if (isAbort(e) || !live() || seq !== loadSeq) return;
      st.loadError = e; // never retried silently: the user decides (no queue storms)
      clearTimer();
      pendingFocus = ALERT_ID;
      draw();
    }
  }

  async function loadLabels(): Promise<void> {
    try {
      const res = await call<DocumentList>("GET", "/v1/documents", { signal: ctl.signal });
      if (!live()) return;
      for (const d of res.documents) st.labels.set(d.id, documentLabel(d));
      draw();
    } catch {
      // labels are optional: a citation then names "Your document"
    }
  }

  async function run(work: State["working"], retry: (() => void) | null, fn: () => Promise<void>): Promise<void> {
    st.rowError = null;
    st.notice = "";
    st.retry = retry;
    st.working = work;
    draw();
    try {
      await fn();
    } catch (e) {
      if (isAbort(e) || !live()) return;
      st.rowError = e;
      pendingFocus = ALERT_ID;
    } finally {
      st.working = "";
    }
    draw();
  }

  const actions: Actions = {
    reload: () => {
      st.loadError = null;
      waited = 0;
      st.stopped = false;
      draw();
      void load(false);
    },
    tick: (itemId, value) => {
      const c = st.c;
      const it = c?.items.find((i) => i.id === itemId);
      if (c === null || it === undefined || st.pending.has(itemId) || !(STATES as readonly string[]).includes(value)) return;
      const prev = it.state;
      it.state = value as ItemState;
      st.pending.add(itemId);
      st.rowError = null;
      st.notice = "";
      draw();
      void (async () => {
        try {
          const out = await call<ClaimItem>("PATCH", `${path}/items/${itemId}`, { json: { state: value }, signal: ctl.signal });
          if (!live()) return;
          if (out !== undefined && (STATES as readonly string[]).includes(out.state)) it.state = out.state;
        } catch (e) {
          if (isAbort(e) || !live()) return;
          it.state = prev; // roll back: the screen never shows a mark the server did not keep
          st.rowError = e;
          st.retry = null;
          pendingFocus = ALERT_ID;
          st.pending.delete(itemId);
          const conflict = (e as { status?: number }).status === 409;
          draw();
          if (conflict) await load(false);
          return;
        }
        st.pending.delete(itemId);
        draw();
      })();
    },
    setDate: (which, value) => {
      st.dates = { ...st.dates, [which]: value };
    },
    saveDates: () =>
      void run("saving", null, async () => {
        const body = { admission_date: st.dates.admission || null, discharge_date: st.dates.discharge || null, event_date: st.dates.event || null };
        const c = await call<ClaimCase>("PATCH", path, { json: body, signal: ctl.signal });
        if (!live()) return;
        setCase(c);
        st.notice = S.claim.saved;
      }),
    refresh: () =>
      void run("refreshing", () => actions.refresh(), async () => {
        const c = await call<ClaimCase>("POST", `${path}/refresh`, { signal: ctl.signal });
        if (!live()) return;
        setCase(c);
        st.notice = S.claim.refreshed;
        schedule();
      }),
    retryBuild: () =>
      void run("retrying", () => actions.retryBuild(), async () => {
        const c = st.c;
        if (c === null) return;
        const body = { claim_type: c.claim_type, policy_document_id: c.policy_document_id, admission_date: c.admission_date, discharge_date: c.discharge_date, event_date: c.event_date };
        const out = await call<{ case_id: string; status: string }>("POST", "/v1/private/claims", { json: body, signal: ctl.signal });
        if (live()) goTo(ctx, `#/claims/${out.case_id}`);
      }),
    askDelete: () => {
      st.confirmDelete = true;
      draw();
    },
    cancelDelete: () => {
      st.confirmDelete = false;
      draw();
    },
    remove: () =>
      void run("", null, async () => {
        await call<void>("DELETE", path, { signal: ctl.signal });
        if (live()) goTo(ctx, "#/claims");
      }),
  };

  ctl.signal.addEventListener("abort", () => {
    disposed = true;
    clearTimer();
  });
  draw();
  void load(false);
  void loadLabels();
  return {
    dispose: () => {
      disposed = true;
      clearTimer();
      ctl.abort();
    },
  };
}

type Actions = {
  reload(): void;
  tick(itemId: string, value: string): void;
  setDate(which: keyof Dates, value: string): void;
  saveDates(): void;
  refresh(): void;
  retryBuild(): void;
  askDelete(): void;
  cancelDelete(): void;
  remove(): void;
};

function humanise(code: string): string {
  const words = code.replace(/[^A-Za-z0-9]+/g, " ").trim().toLowerCase();
  return words === "" ? S.common.notFound : words.charAt(0).toUpperCase() + words.slice(1);
}

function claimView(st: State, a: Actions): VNode {
  const c = st.c;
  const loading = c === null && st.loadError === null;
  const topError = st.rowError ?? st.loadError;
  const onRetry = st.rowError !== null ? st.retry : a.reload;
  return h(
    "div",
    { class: "view view-claim", "aria-busy": loading || (c !== null && c.status === "generating") ? "true" : null },
    h("p", {}, h("a", { href: "#/claims" }, S.claim.allClaims)),
    h("h1", { id: HEADING_ID, tabindex: "-1" }, S.claim.title),
    c !== null ? h("p", { class: "claim-meta" }, claimTypeLabel(c.claim_type), formatDate(c.generated_at) !== "" ? `, ${S.claims.builtOn(formatDate(c.generated_at))}` : "") : null,
    topError !== null ? withId(errorBox(claimError(topError), onRetry !== null ? { onRetry } : {}), ALERT_ID) : null,
    loading ? h("p", {}, S.claim.loading) : null,
    h("p", { class: "status", role: "status", "aria-live": "polite" }, st.working === "refreshing" ? S.claim.refreshing : st.working === "saving" ? S.claim.saving : st.working === "retrying" ? S.claim.retrying : st.notice),
    c === null ? null : c.status === "generating" ? generating(c, st, a) : c.status === "failed" ? failed(c, st, a) : ready(c, st, a),
  );
}

function generating(c: ClaimCase, st: State, a: Actions): VNode {
  const p = c.progress;
  const text = p !== null ? S.claim.stepOf(p.done, p.total) : S.claim.building;
  return h(
    "section",
    { class: "generating" },
    h("h2", {}, S.claim.building),
    h("progress", {
      role: "progressbar",
      ...(p !== null ? { value: p.done, max: p.total, "aria-valuenow": p.done, "aria-valuemin": 0, "aria-valuemax": p.total } : {}),
      "aria-valuetext": text,
      "aria-label": S.claim.building,
    }),
    h("div", { class: "status", "aria-live": "polite" }, h("p", {}, st.liveText !== "" ? st.liveText : text)),
    st.slow ? h("p", { class: "slow" }, S.claim.longerThanUsual) : null,
    st.stopped
      ? h("div", {}, h("p", {}, S.claim.stoppedChecking), h("button", { type: "button", on: { click: () => a.reload() } }, S.claim.checkAgain))
      : null,
    h("p", { class: "disclaimer" }, c.disclaimer),
  );
}

function failed(c: ClaimCase, st: State, a: Actions): VNode {
  return h(
    "section",
    { class: "failed" },
    h("h2", {}, S.claim.failedTitle),
    c.message !== null && c.message !== "" ? h("p", {}, c.message) : null,
    h("div", { class: "actions" },
      h("button", { type: "button", disabled: st.working !== "", on: { click: () => a.retryBuild() } }, S.claim.failedTryAgain),
      removeControls(st, a)),
    h("p", { class: "disclaimer" }, c.disclaimer),
  );
}

function removeControls(st: State, a: Actions): VNode {
  return h(
    "div",
    { class: "remove" },
    h("button", { type: "button", disabled: st.working !== "", on: { click: () => a.askDelete() } }, S.claim.remove),
    st.confirmDelete
      ? h("div", { class: "confirm", role: "group", "aria-label": S.claim.removeConfirm },
          h("p", {}, S.claim.removeConfirm),
          h("button", { type: "button", on: { click: () => a.remove() } }, S.claim.removeConfirmFor),
          h("button", { type: "button", on: { click: () => a.cancelDelete() } }, S.common.cancel))
      : null,
  );
}

function ready(c: ClaimCase, st: State, a: Actions): VNode {
  const groups = new Map<string, ClaimItem[]>();
  for (const it of c.items) groups.set(it.category, [...(groups.get(it.category) ?? []), it]);
  const done = c.items.filter((i) => i.state === "done").length;
  return h(
    "div",
    { class: "ready" },
    c.notices.length > 0 ? h("div", { class: "notices" }, c.notices.map((n) => h("p", { class: "notice" }, n))) : null,
    h("p", { class: "checklist-note" }, c.checklist_note),
    h("p", { class: "tick-note" }, c.tick_note),
    c.items.length > 0 ? h("p", { class: "summary" }, S.claim.summary(done, c.items.length)) : null,
    [...groups.entries()].map(([category, items]) =>
      h("section", { class: "group" },
        h("h2", {}, Object.hasOwn(c.headings, category) ? (c.headings[category] as string) : humanise(category)),
        h("ul", { class: "claims" }, items.map((it) => itemRow(it, st, a)))),
    ),
    c.newer_documents_since > 0
      ? h("div", { class: "newer" },
          h("p", {}, S.claim.newerDocuments(c.newer_documents_since)),
          h("button", { type: "button", disabled: st.working !== "", on: { click: () => a.refresh() } }, S.claim.refresh))
      : null,
    datesForm(st, a),
    removeControls(st, a),
    h("p", { class: "disclaimer" }, c.disclaimer),
  );
}

function itemRow(it: ClaimItem, st: State, a: Actions): VNode {
  const due = it.due_date !== null ? formatDate(it.due_date) : "";
  const cite = it.citation;
  const label = cite?.document_id != null ? (st.labels.get(cite.document_id) ?? S.claim.yourDocument) : "";
  return h(
    "li",
    { class: "claim-item", id: `item-${it.id}` },
    h("h3", {}, it.label),
    it.detail !== "" ? h("p", {}, it.detail) : null,
    !it.found ? h("p", { class: "not-found" }, S.claim.notFoundInDocuments) : null,
    due !== "" ? h("p", { class: "due" }, S.claim.dueOn(due), it.due_basis !== null && it.due_basis !== "" ? ` (${it.due_basis})` : "") : null,
    it.conflict ? h("p", { class: "conflict" }, S.claim.conflict) : null,
    it.version_note ? h("p", { class: "version-note" }, it.version_note) : null,
    cite !== null ? citationCard(toCitation(`cite-${it.id}`, cite), { documentLabel: label, id: `cite-${it.id}` }) : null,
    h("div", { class: "field" },
      h("label", { for: `state-${it.id}` }, S.claim.stateLabel(it.label)),
      h("select", { id: `state-${it.id}`, disabled: st.pending.has(it.id), on: { change: (e) => a.tick(it.id, String((e.target as { value?: unknown } | null)?.value ?? "")) } },
        STATES.map((s) => h("option", { value: s, selected: s === it.state }, S.claim.states[s])))),
  );
}

function datesForm(st: State, a: Actions): VNode {
  const input = (key: keyof Dates, id: string, label: string): VNode =>
    h("div", { class: "field" },
      h("label", { for: id }, label),
      h("input", { id, type: "date", value: st.dates[key], on: { change: (e) => a.setDate(key, String((e.target as { value?: unknown } | null)?.value ?? "")) } }));
  return h(
    "form",
    { class: "dates", on: { submit: (e) => { e.preventDefault(); a.saveDates(); } } },
    h("h2", {}, S.claim.dates),
    input("admission", "claim-admission", S.claim.admissionDate),
    input("discharge", "claim-discharge", S.claim.dischargeDate),
    input("event", "claim-event", S.claim.eventDate),
    h("button", { type: "submit", disabled: st.working !== "" }, S.claim.save),
  );
}
