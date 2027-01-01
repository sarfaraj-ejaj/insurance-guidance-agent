// One version: details, file, passages and the decision. The buttons shown follow the role and state;
// the database decides what is really allowed, and a refusal is shown with the library's own reason.
import { isAbort } from "../../api/errors.js";
import { admin as A } from "../../strings/admin.js";
import { S } from "../../strings.js";
import { h, type VNode } from "../../ui/h.js";
import { ALERT_ID, callOf, formatDate, type ViewHandle } from "../../views/documents/context.js";
import { checkedOf, stateLabel, valueOf, type AdminContext } from "../context.js";
import type { Dates, JobOut, PassageEdit, PassageOut, Submitted, VersionContentOut, VersionOut, VersionState, VersionUpdate } from "../types.js";
import { input, loading, page, select } from "../ui.js";

// Preparer: a change moves submitted and returned versions back to preparation; published ones are fixed.
const DETAILS: readonly VersionState[] = ["draft", "in_preparation", "submitted", "returned"];
const PASSAGES: readonly VersionState[] = ["in_preparation", "submitted", "returned"];
const SUBMIT: readonly VersionState[] = ["in_preparation", "returned"];
const WITHDRAW: readonly VersionState[] = ["approved", "superseded"];

const META = ["reference_no", "issued_on", "language", "source_url", "licence_basis", "supersedes_version_id"] as const;
const DATE_FIELDS = ["effective_from", "effective_to", "commencement_quote", "commencement_page"] as const;
type Meta = Record<(typeof META)[number] | (typeof DATE_FIELDS)[number], string>;

function metaOf(v: VersionOut): Meta {
  return {
    reference_no: v.reference_no ?? "", issued_on: v.issued_on ?? "", language: v.language ?? "", source_url: v.source_url ?? "",
    licence_basis: v.licence_basis ?? "", supersedes_version_id: v.supersedes_version_id ?? "",
    effective_from: v.effective_from ?? "", effective_to: v.declared_effective_to ?? "",
    commencement_quote: v.commencement_quote ?? "", commencement_page: v.commencement_page === null ? "" : String(v.commencement_page),
  };
}

const orNull = (s: string): string | null => (s.trim() === "" ? null : s.trim());
const pageNumber = (s: string): number | null => (/^\d+$/.test(s.trim()) ? Number(s.trim()) : null);

/** Only what changed; the four dates travel together. `null` when nothing changed. */
function metaChanges(v: VersionOut, now: Meta): VersionUpdate | null {
  const was = metaOf(v);
  const out: VersionUpdate = {};
  for (const k of META) {
    if (now[k] === was[k]) continue;
    if (k === "language") {
      if (now[k].trim() !== "") out.language = now[k].trim();
    } else out[k] = orNull(now[k]);
  }
  if (DATE_FIELDS.some((k) => now[k] !== was[k])) {
    const dates: Dates = {
      effective_from: orNull(now.effective_from), effective_to: orNull(now.effective_to),
      commencement_quote: orNull(now.commencement_quote), commencement_page: pageNumber(now.commencement_page),
    };
    out.dates = dates;
  }
  return Object.keys(out).length === 0 ? null : out;
}

type Draft = { id: string; clause_ref: string; page: string; heading: string; text: string; included: boolean; amendment_pending: boolean; effective_from: string };
const draftOf = (p: PassageOut): Draft => ({
  id: p.id, clause_ref: p.clause_ref ?? "", page: p.page === null ? "" : String(p.page), heading: p.heading ?? "", text: p.text,
  included: p.included, amendment_pending: p.amendment_pending, effective_from: p.effective_from ?? "",
});

function passageChanges(p: PassageOut, d: Draft): PassageEdit | null {
  const was = draftOf(p);
  const out: PassageEdit = {};
  if (d.clause_ref !== was.clause_ref) out.clause_ref = orNull(d.clause_ref);
  if (d.page !== was.page) out.page = pageNumber(d.page);
  if (d.heading !== was.heading) out.heading = orNull(d.heading);
  if (d.text !== was.text) out.text = d.text;
  if (d.included !== was.included) out.included = d.included;
  if (d.amendment_pending !== was.amendment_pending) out.amendment_pending = d.amendment_pending;
  if (d.effective_from !== was.effective_from) out.effective_from = orNull(d.effective_from);
  return Object.keys(out).length === 0 ? null : out;
}

type State = {
  c: VersionContentOut | null;
  error: unknown;
  notice: string;
  busy: boolean;
  meta: Meta | null;
  draft: Draft | null;
  confirm: "publish" | "withdraw" | null;
  reason: string;
};

export function mountVersion(ctx: AdminContext, id: string): ViewHandle {
  const call = callOf(ctx);
  const path = `/library/versions/${id}`;
  const st: State = { c: null, error: null, notice: "", busy: false, meta: null, draft: null, confirm: null, reason: "" };
  let disposed = false;
  const role = ctx.staff.role;
  // A version that was ever published is fixed, also while its restore is waiting for review.
  const canChange = (s: VersionOut, states: readonly VersionState[]): boolean => role === "preparer" && s.approved_at === null && states.includes(s.state);

  function draw(): void {
    if (disposed) return;
    ctx.update(view());
  }

  async function load(): Promise<void> {
    const c = await call<VersionContentOut>("GET", path, { signal: ctx.signal });
    st.c = c;
    st.meta = metaOf(c.version);
    st.draft = null;
    st.confirm = null;
  }

  /** One action, then the version as the server has it now (also after a refusal). */
  async function run(work: () => Promise<unknown>, notice: string = A.version.done): Promise<void> {
    if (st.busy) return;
    st.busy = true;
    st.error = null;
    st.notice = "";
    st.confirm = null;
    draw();
    let failed: unknown = null;
    try {
      await work();
    } catch (e) {
      if (isAbort(e)) return;
      failed = e;
    }
    try {
      // After a failed save the typed values stay, so that nothing has to be typed again.
      const keep = failed !== null && (st.draft !== null || (st.c !== null && st.meta !== null && metaChanges(st.c.version, st.meta) !== null));
      if (!keep) await load();
    } catch (e) {
      if (isAbort(e)) return;
      failed ??= e;
    }
    st.busy = false;
    st.error = failed;
    st.notice = failed === null ? notice : "";
    draw();
    if (failed !== null) ctx.focus(ALERT_ID);
  }

  function upload(e: Event): void {
    const file = (e.target as { files?: ArrayLike<File> } | null)?.files?.[0];
    if (file === undefined) return;
    if (file.type !== "application/pdf") {
      st.notice = A.version.notPdf;
      draw();
      return;
    }
    void run(() => call<JobOut>("PUT", `${path}/file`, { body: file, signal: ctx.signal }));
  }

  function tick(p: PassageOut, checked: boolean): void {
    if (st.busy) return;
    st.busy = true;
    st.error = null;
    void (async () => {
      try {
        await call<void>("POST", `${path}/checked`, { json: { passage_ids: [p.id], checked }, signal: ctx.signal });
        p.checked_by = checked ? ctx.staff.staff_id : null;
      } catch (e) {
        if (isAbort(e)) return;
        st.error = e;
      }
      st.busy = false;
      draw();
      ctx.focus(st.error === null ? `checked-${p.id}` : ALERT_ID);
    })();
  }

  function save(): void {
    const c = st.c;
    if (c === null || st.meta === null) return;
    const body = metaChanges(c.version, st.meta);
    if (body !== null) void run(() => call<VersionOut>("PUT", path, { json: body, signal: ctx.signal }));
  }

  function savePassage(p: PassageOut, d: Draft): void {
    const body = passageChanges(p, d);
    if (body === null) {
      st.draft = null;
      draw();
      return;
    }
    void run(() => call<PassageOut>("PUT", `${path}/passages/${p.id}`, { json: body, signal: ctx.signal }));
  }

  const button = (label: string, onClick: () => void, off = false): VNode =>
    h("button", { type: "button", disabled: st.busy || off, on: { click: onClick } }, label);

  function details(v: VersionOut, meta: Meta): VNode {
    const editable = canChange(v, DETAILS);
    const fields: [keyof Meta, string, string][] = [
      ["reference_no", A.version.referenceNo, "text"], ["issued_on", A.version.issuedOn, "date"], ["language", A.version.language, "text"],
      ["source_url", A.version.sourceUrl, "text"], ["licence_basis", A.version.licence, "text"], ["supersedes_version_id", A.version.supersedes, "text"],
      ["effective_from", A.version.effectiveFrom, "date"], ["effective_to", A.version.effectiveTo, "date"],
      ["commencement_quote", A.version.quote, "text"], ["commencement_page", A.version.quotePage, "number"],
    ];
    return h(
      "section",
      {},
      h("h2", {}, A.version.details),
      editable
        ? h(
            "form",
            { id: "meta-form", on: { submit: (e) => { e.preventDefault(); save(); } } },
            fields.map(([key, label, type]) => input(`meta-${key}`, label, meta[key], (x) => { meta[key] = x; }, type)),
            h("button", { type: "submit", disabled: st.busy }, A.version.saveDetails),
          )
        : h("ul", { class: "citation-details" }, fields.map(([key, label]) => h("li", {}, `${label}: ${meta[key] === "" ? "-" : meta[key]}`))),
    );
  }

  function file(v: VersionOut): VNode {
    const uploadable = canChange(v, DETAILS);
    return h(
      "section",
      {},
      h("h2", {}, A.version.file),
      v.file_sha256 !== null ? button(A.version.openFile, () => ctx.openFile(`${path}/file`)) : h("p", { class: "empty" }, A.version.noFile),
      uploadable
        ? h("div", { class: "field" },
            h("label", { for: "version-file" }, A.version.upload),
            h("p", { class: "help", id: "version-file-help" }, A.version.uploadHelp),
            h("input", { id: "version-file", type: "file", accept: "application/pdf", disabled: st.busy, "aria-describedby": "version-file-help", on: { change: upload } }))
        : null,
    );
  }

  function editor(p: PassageOut, d: Draft): VNode {
    const box = (bid: string, label: string, on: boolean, set: (v: boolean) => void): VNode =>
      h("label", { class: "check", for: bid }, h("input", { id: bid, type: "checkbox", checked: on, on: { change: (e) => set(checkedOf(e)) } }), label);
    return h(
      "form",
      { id: "edit-form", class: "editor", on: { submit: (e) => { e.preventDefault(); savePassage(p, d); } } },
      input("edit-clause", A.version.clauseField, d.clause_ref, (x) => { d.clause_ref = x; }),
      input("edit-page", A.version.pageField, d.page, (x) => { d.page = x; }, "number"),
      input("edit-heading", A.version.headingField, d.heading, (x) => { d.heading = x; }),
      h("div", { class: "field" }, h("label", { for: "edit-text" }, A.version.textField), h("textarea", { id: "edit-text", rows: "8", on: { input: (e) => { d.text = valueOf(e); } } }, d.text)),
      input("edit-start", A.version.startField, d.effective_from, (x) => { d.effective_from = x; }, "date"),
      box("edit-included", A.version.includedField, d.included, (x) => { d.included = x; }),
      box("edit-amendment", A.version.amendmentField, d.amendment_pending, (x) => { d.amendment_pending = x; }),
      h("div", { class: "actions" },
        h("button", { type: "submit", disabled: st.busy }, A.version.savePassage),
        button(S.common.cancel, () => { st.draft = null; draw(); })),
    );
  }

  function passage(p: PassageOut, v: VersionOut): VNode {
    const ref = p.clause_ref ?? "";
    const title = [ref === "" ? A.version.noClause : A.version.clause(ref), p.page === null ? null : A.version.page(p.page)].filter((x) => x !== null).join(", ");
    const marks = [
      p.text_source === "ocr" ? A.version.scanned : null,
      p.quality === "poor" ? A.version.poor : null,
      p.included ? null : A.version.excluded,
      p.amendment_pending ? A.version.amendment : null,
      p.effective_from === null ? null : A.version.ownStart(formatDate(p.effective_from)),
    ].filter((x) => x !== null);
    const editing = st.draft?.id === p.id ? st.draft : null;
    return h(
      "li",
      { class: "doc" },
      h("h3", {}, title),
      p.heading !== null && p.heading !== "" ? h("p", { class: "doc-meta" }, p.heading) : null,
      marks.length > 0 ? h("p", {}, marks.map((m) => h("span", { class: "chip" }, m))) : null,
      editing !== null
        ? editor(p, editing)
        : h("div", {},
            h("p", { class: "page-text" }, p.text),
            p.reading_text !== null && p.reading_text !== p.text
              ? h("div", { class: "needs" }, h("p", { class: "doc-meta" }, A.version.original), h("p", { class: "page-text" }, p.reading_text))
              : null,
            canChange(v, PASSAGES)
              ? h("button", { type: "button", disabled: st.busy, "aria-label": ref === "" ? null : A.version.editPassageNamed(ref), on: { click: () => { st.draft = draftOf(p); draw(); ctx.focus("edit-text"); } } }, A.version.editPassage)
              : null),
      role === "approver" && v.state === "submitted"
        ? h("label", { class: "check", for: `checked-${p.id}` },
            h("input", { id: `checked-${p.id}`, type: "checkbox", checked: p.checked_by === ctx.staff.staff_id, on: { change: (e) => tick(p, checkedOf(e)) } }),
            A.version.comparedBox)
        : null,
    );
  }

  function decision(c: VersionContentOut): VNode | null {
    const v = c.version;
    const post = (action: () => Promise<unknown>): void => void run(action);
    const reason = (): VNode =>
      select("reason", A.version.reason, st.reason, [["", "-"], ...Object.entries(A.version.reasons)], (x) => { st.reason = x; draw(); ctx.focus("reason"); });
    const items: VNode[] = [];
    if (role === "preparer" && SUBMIT.includes(v.state)) {
      items.push(button(A.version.submit, () => post(() => call<Submitted>("POST", `${path}/submit`, { signal: ctx.signal }))));
    }
    if (role === "preparer" && v.state === "withdrawn") {
      items.push(button(A.version.restore, () => post(() => call<void>("POST", `${path}/restore`, { signal: ctx.signal }))));
    }
    if (role === "approver" && v.state === "submitted") {
      items.push(
        st.confirm === "publish"
          ? h("div", { class: "confirm", role: "group", "aria-label": A.version.publish },
              h("p", {}, A.version.publishWarning),
              button(A.version.publishConfirm, () => post(() => call<void>("POST", `${path}/approve`, { json: { content_hash: c.content_hash }, signal: ctx.signal }))),
              button(S.common.cancel, () => { st.confirm = null; draw(); }))
          : button(A.version.publish, () => { st.confirm = "publish"; draw(); }),
        reason(),
        button(A.version.sendBack, () => post(() => call<void>("POST", `${path}/return`, { json: { reason_code: st.reason }, signal: ctx.signal })), st.reason === ""),
      );
    }
    if (role === "approver" && WITHDRAW.includes(v.state)) {
      items.push(
        reason(),
        st.confirm === "withdraw"
          ? h("div", { class: "confirm", role: "group", "aria-label": A.version.withdraw },
              h("p", {}, A.version.withdrawWarning),
              button(A.version.withdrawConfirm, () => post(() => call<void>("POST", `${path}/withdraw`, { json: { reason_code: st.reason }, signal: ctx.signal }))),
              button(S.common.cancel, () => { st.confirm = null; draw(); }))
          : button(A.version.withdraw, () => { st.confirm = "withdraw"; draw(); }, st.reason === ""),
      );
    }
    return items.length === 0 ? null : h("section", {}, h("h2", {}, A.version.actions), ...items);
  }

  function view(): VNode {
    const c = st.c;
    if (c === null || st.meta === null) return page(A.version.title, st.error, st.error === null ? loading() : null);
    const v = c.version;
    const done = c.passages.filter((p) => p.checked_by !== null).length;
    return page(
      `${c.document.title} (${v.reference_no ?? v.id})`,
      st.error,
      h("p", { class: "doc-meta" }, `${c.document.publisher}. ${stateLabel(v.state)}.`),
      h("p", {}, h("a", { class: "link", href: `#/documents/${v.document_id}` }, A.version.documentLink)),
      h("p", {}, h("a", { class: "link", href: `#/versions/${v.id}/diff` }, A.version.diffLink)),
      h("p", { class: "status", role: "status", "aria-live": "polite" }, st.notice),
      v.state === "processing" ? h("div", {}, h("p", {}, A.version.processing), button(A.version.reload, () => void run(async () => {}, ""))) : null,
      canChange(v, ["submitted"]) ? h("p", { class: "notice" }, A.version.editWarning) : null,
      details(v, st.meta),
      file(v),
      h(
        "section",
        {},
        h("h2", {}, A.version.passages),
        v.state === "submitted" ? h("p", {}, A.version.compared(done, c.passages.length)) : null,
        c.passages.length === 0 ? h("p", { class: "empty" }, A.version.noPassages) : h("ul", { class: "doc-list" }, c.passages.map((p) => passage(p, v))),
      ),
      decision(c),
    );
  }

  draw();
  void (async () => {
    try {
      await load();
    } catch (e) {
      if (isAbort(e)) return;
      st.error = e;
    }
    draw();
  })();
  return { dispose: () => { disposed = true; } };
}
