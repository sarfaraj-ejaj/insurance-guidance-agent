import { isAbort } from "../../api/errors.js";
import { admin as A } from "../../strings/admin.js";
import { h, type VNode } from "../../ui/h.js";
import { callOf, formatDate, type ViewHandle } from "../../views/documents/context.js";
import type { AdminContext } from "../context.js";
import type { AuditList, AuditOut } from "../types.js";
import { loading, page } from "../ui.js";

const LIMIT = 100;

/** Who did what, when. Ids and codes only: the audit holds no document text. */
export function eventList(events: AuditOut[]): VNode {
  if (events.length === 0) return h("p", { class: "empty" }, A.audit.none);
  const actions: Readonly<Record<string, string>> = A.audit.actions;
  return h(
    "ul",
    { class: "events" },
    events.map((e) =>
      h(
        "li",
        {},
        [
          `${formatDate(e.at)} ${e.at.slice(11, 16)}`,
          Object.hasOwn(actions, e.action) ? (actions[e.action] as string) : e.action,
          e.version_id ?? e.document_id,
          e.staff_id === null ? null : A.audit.by(e.staff_id),
          e.reason_code === null ? null : A.audit.reason(e.reason_code),
        ].filter((x) => x !== null).join(", "),
      ),
    ),
  );
}

export function mountAudit(ctx: AdminContext): ViewHandle {
  const call = callOf(ctx);
  const st = { events: null as AuditOut[] | null, more: false, error: null as unknown, busy: false };
  let disposed = false;

  function draw(): void {
    if (disposed) return;
    ctx.update(
      page(
        A.audit.title,
        st.error,
        st.events === null ? (st.error === null ? loading() : null) : eventList(st.events),
        st.more ? h("button", { type: "button", disabled: st.busy, on: { click: () => void load() } }, A.audit.older) : null,
      ),
    );
  }

  async function load(): Promise<void> {
    if (st.busy) return;
    st.busy = true;
    st.error = null;
    try {
      const out = await call<AuditList>("GET", "/library/audit", { query: { limit: LIMIT, before_id: st.events?.at(-1)?.id }, signal: ctx.signal });
      st.events = [...(st.events ?? []), ...out.events];
      // Ids count up from 1, so anything left above 1 is older.
      st.more = out.events.length > 0 && (out.events.at(-1)?.id ?? 1) > 1;
    } catch (e) {
      if (isAbort(e)) return;
      st.error = e;
    }
    st.busy = false;
    draw();
  }

  draw();
  void load();
  return { dispose: () => { disposed = true; } };
}
