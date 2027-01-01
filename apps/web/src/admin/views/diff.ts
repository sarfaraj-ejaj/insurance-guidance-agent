import { isAbort } from "../../api/errors.js";
import { admin as A } from "../../strings/admin.js";
import { h, type VNode } from "../../ui/h.js";
import { callOf, type ViewHandle } from "../../views/documents/context.js";
import type { AdminContext } from "../context.js";
import { diffPassages, type Clause } from "../diff.js";
import type { DiffOut } from "../types.js";
import { loading, page } from "../ui.js";

const name = (clause: string): string => (clause === "" ? A.version.noClause : A.version.clause(clause));

function section(title: string, items: VNode[]): VNode {
  return h("section", {}, h("h2", {}, title), items.length === 0 ? h("p", { class: "empty" }, A.diff.none) : h("ul", { class: "doc-list" }, items));
}
const plain = (c: Clause): VNode => h("li", { class: "doc" }, h("h3", {}, name(c.clause)), h("p", { class: "page-text" }, c.text));

function body(found: DiffOut): VNode {
  const d = diffPassages(found.previous, found.current);
  return h(
    "div",
    {},
    found.previous_version_id === null ? h("p", {}, A.diff.first) : h("p", { class: "help" }, A.diff.moreInfo),
    h("p", {}, A.diff.unchanged(d.unchanged)),
    section(A.diff.changed, d.changed.map((c) =>
      h("li", { class: "doc" }, h("h3", {}, name(c.clause)),
        h("p", { class: "doc-meta" }, A.diff.before), h("p", { class: "page-text" }, c.before),
        h("p", { class: "doc-meta" }, A.diff.after), h("p", { class: "page-text" }, c.after)))),
    section(A.diff.added, d.added.map(plain)),
    section(A.diff.removed, d.removed.map(plain)),
  );
}

export function mountDiff(ctx: AdminContext, id: string): ViewHandle {
  const call = callOf(ctx);
  const st = { found: null as DiffOut | null, error: null as unknown };
  let disposed = false;
  const draw = (): void => {
    if (disposed) return;
    ctx.update(
      page(
        A.diff.title,
        st.error,
        h("p", {}, h("a", { class: "link", href: `#/versions/${id}` }, A.diff.back)),
        st.found !== null ? body(st.found) : st.error === null ? loading() : null,
      ),
    );
  };
  draw();
  void (async () => {
    try {
      st.found = await call<DiffOut>("GET", `/library/versions/${id}/diff`, { signal: ctx.signal });
    } catch (e) {
      if (isAbort(e)) return;
      st.error = e;
    }
    draw();
  })();
  return { dispose: () => { disposed = true; } };
}
