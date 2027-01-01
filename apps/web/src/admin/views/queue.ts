import { isAbort } from "../../api/errors.js";
import { admin as A } from "../../strings/admin.js";
import { h, type VNode } from "../../ui/h.js";
import { callOf, formatDate, type ViewHandle } from "../../views/documents/context.js";
import { stateLabel, type AdminContext } from "../context.js";
import type { DocumentList, DocumentOut, VersionList, VersionOut } from "../types.js";
import { loading, page, select } from "../ui.js";

export function versionList(versions: VersionOut[], docs: DocumentOut[], extra: (v: VersionOut) => string): VNode {
  if (versions.length === 0) return h("p", { class: "empty" }, A.queue.empty);
  return h(
    "ul",
    { class: "doc-list" },
    versions.map((v) =>
      h(
        "li",
        { class: "doc" },
        h("a", { class: "link doc-title", href: `#/versions/${v.id}` }, `${docs.find((d) => d.id === v.document_id)?.title ?? v.document_id} (${v.reference_no ?? v.id})`),
        h("p", { class: "doc-meta" }, `${stateLabel(v.state)}. ${extra(v)}`),
      ),
    ),
  );
}

export function mountQueue(ctx: AdminContext): ViewHandle {
  const call = callOf(ctx);
  const st = { filter: "", queue: null as VersionOut[] | null, overdue: [] as VersionOut[], docs: [] as DocumentOut[], error: null as unknown };
  let disposed = false;
  let seq = 0;
  const date = (iso: string | null, label: (d: string) => string): string => (iso === null ? "" : label(formatDate(iso)));

  function draw(): void {
    if (disposed) return;
    ctx.update(
      page(
        A.queue.title,
        st.error,
        select("queue-filter", A.queue.filter, st.filter, [["", A.queue.open], ["approved", A.states.approved], ["superseded", A.states.superseded], ["withdrawn", A.states.withdrawn]], (v) => {
          st.filter = v;
          void load();
        }),
        st.queue === null ? (st.error === null ? loading() : null) : versionList(st.queue, st.docs, (v) => date(v.created_at, A.queue.created)),
        st.overdue.length > 0
          ? h("section", {}, h("h2", {}, A.queue.overdueTitle), versionList(st.overdue, st.docs, (v) => date(v.review_due, A.queue.reviewDue)))
          : null,
      ),
    );
  }

  async function load(): Promise<void> {
    const mine = ++seq;
    st.error = null;
    try {
      const [queue, overdue, docs] = await Promise.all([
        call<VersionList>("GET", "/library/queue", { query: { state: st.filter === "" ? undefined : st.filter }, signal: ctx.signal }),
        call<VersionList>("GET", "/library/overdue", { signal: ctx.signal }),
        call<DocumentList>("GET", "/library/documents", { signal: ctx.signal }),
      ]);
      if (mine !== seq) return;
      st.queue = queue.versions;
      st.overdue = overdue.versions;
      st.docs = docs.documents;
    } catch (e) {
      if (isAbort(e) || mine !== seq) return;
      st.error = e;
    }
    draw();
  }

  draw();
  void load();
  return { dispose: () => { disposed = true; } };
}
