// The register: all documents (and, for a preparer, a form to add one), and one document's versions
// with its history.
import { isAbort } from "../../api/errors.js";
import { admin as A } from "../../strings/admin.js";
import { h, type VNode } from "../../ui/h.js";
import { ALERT_ID, callOf, type ViewHandle } from "../../views/documents/context.js";
import type { AdminContext } from "../context.js";
import type { Created, DocumentCreate, DocumentKind, DocumentList, DocumentOut, HistoryOut, LineOfBusiness, TemporalBasis } from "../types.js";
import { input, loading, page, select } from "../ui.js";
import { eventList } from "./audit.js";
import { versionList } from "./queue.js";

export function mountDocuments(ctx: AdminContext): ViewHandle {
  const call = callOf(ctx);
  const st = { docs: null as DocumentOut[] | null, error: null as unknown, busy: false, title: "", publisher: "", kind: "regulations", basis: "event_date", line: "" };
  let disposed = false;

  function form(): VNode {
    const entries = (o: Readonly<Record<string, string>>) => Object.entries(o);
    return h(
      "form",
      { id: "doc-form", on: { submit: (e) => { e.preventDefault(); void create(); } } },
      h("h2", {}, A.documents.newTitle),
      input("doc-title", A.documents.name, st.title, (v) => { st.title = v; }),
      input("doc-publisher", A.documents.publisher, st.publisher, (v) => { st.publisher = v; }),
      select("doc-kind", A.documents.kind, st.kind, entries(A.documents.kinds), (v) => { st.kind = v; }),
      select("doc-basis", A.documents.basis, st.basis, entries(A.documents.bases), (v) => { st.basis = v; }),
      select("doc-line", A.documents.line, st.line, [["", A.documents.lineNone], ...entries(A.documents.lines)], (v) => { st.line = v; }),
      h("button", { type: "submit", disabled: st.busy }, A.documents.create),
    );
  }

  function draw(): void {
    if (disposed) return;
    ctx.update(
      page(
        A.documents.title,
        st.error,
        st.docs === null
          ? st.error === null ? loading() : null
          : st.docs.length === 0
            ? h("p", { class: "empty" }, A.documents.none)
            : h("ul", { class: "doc-list" }, st.docs.map((d) => h("li", { class: "doc" }, h("a", { class: "link doc-title", href: `#/documents/${d.id}` }, d.title), h("p", { class: "doc-meta" }, d.publisher)))),
        ctx.staff.role === "preparer" ? form() : null,
      ),
    );
  }

  async function create(): Promise<void> {
    if (st.busy || st.title.trim() === "" || st.publisher.trim() === "") return;
    st.busy = true;
    st.error = null;
    const body: DocumentCreate = { title: st.title.trim(), publisher: st.publisher.trim(), kind: st.kind as DocumentKind, temporal_basis: st.basis as TemporalBasis };
    if (st.line !== "") body.line_of_business = st.line as LineOfBusiness;
    try {
      const out = await call<Created>("POST", "/library/documents", { json: body, signal: ctx.signal });
      if (!disposed) ctx.navigate(`#/documents/${out.id}`);
    } catch (e) {
      if (isAbort(e)) return;
      st.busy = false;
      st.error = e;
      draw();
      ctx.focus(ALERT_ID);
    }
  }

  draw();
  void (async () => {
    try {
      st.docs = (await call<DocumentList>("GET", "/library/documents", { signal: ctx.signal })).documents;
    } catch (e) {
      if (isAbort(e)) return;
      st.error = e;
    }
    draw();
  })();
  return { dispose: () => { disposed = true; } };
}

export function mountDocument(ctx: AdminContext, id: string): ViewHandle {
  const call = callOf(ctx);
  const st = { doc: null as DocumentOut | null, history: null as HistoryOut | null, error: null as unknown, busy: false };
  let disposed = false;

  function draw(): void {
    if (disposed) return;
    const found = st.history;
    ctx.update(
      page(
        st.doc?.title ?? A.documents.title,
        st.error,
        found === null
          ? st.error === null ? loading() : null
          : h(
              "div",
              {},
              st.doc !== null ? h("p", { class: "doc-meta" }, st.doc.publisher) : null,
              h("h2", {}, A.document.versions),
              found.versions.length === 0 ? h("p", { class: "empty" }, A.document.noVersions) : versionList(found.versions, st.doc !== null ? [st.doc] : [], () => ""),
              ctx.staff.role === "preparer" ? h("button", { type: "button", disabled: st.busy, on: { click: () => void add() } }, A.document.newVersion) : null,
              h("h2", {}, A.document.history),
              eventList(found.events),
            ),
      ),
    );
  }

  async function add(): Promise<void> {
    if (st.busy) return;
    st.busy = true;
    st.error = null;
    draw();
    try {
      const out = await call<Created>("POST", `/library/documents/${id}/versions`, { json: {}, signal: ctx.signal });
      if (!disposed) ctx.navigate(`#/versions/${out.id}`);
    } catch (e) {
      if (isAbort(e)) return;
      st.busy = false;
      st.error = e;
      draw();
      ctx.focus(ALERT_ID);
    }
  }

  draw();
  void (async () => {
    try {
      const [list, history] = await Promise.all([
        call<DocumentList>("GET", "/library/documents", { signal: ctx.signal }),
        call<HistoryOut>("GET", `/library/documents/${id}/history`, { signal: ctx.signal }),
      ]);
      st.doc = list.documents.find((d) => d.id === id) ?? null;
      st.history = history;
    } catch (e) {
      if (isAbort(e)) return;
      st.error = e;
    }
    draw();
  })();
  return { dispose: () => { disposed = true; } };
}
