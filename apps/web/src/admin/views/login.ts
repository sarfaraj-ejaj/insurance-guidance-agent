import { isAbort } from "../../api/errors.js";
import { admin as A } from "../../strings/admin.js";
import { h } from "../../ui/h.js";
import { errorBox } from "../../ui/errorBox.js";
import { ALERT_ID, HEADING_ID, callOf, withId, type ViewContext, type ViewHandle } from "../../views/documents/context.js";
import { adminError } from "../context.js";
import type { StaffOut } from "../types.js";
import { input } from "../ui.js";

export function mountLogin(ctx: ViewContext, deps: { onSignedIn(staff: StaffOut): void; notice?: string }): ViewHandle {
  const call = callOf(ctx);
  const st = { username: "", password: "", code: "", busy: false, error: null as unknown };
  let disposed = false;

  function draw(): void {
    if (disposed) return;
    const failed = (st.error as { status?: number } | null)?.status === 401;
    ctx.update(
      h(
        "div",
        { class: "view view-login" },
        h("h1", { id: HEADING_ID, tabindex: "-1" }, A.login.title),
        deps.notice !== undefined && st.error === null ? h("p", { role: "status" }, deps.notice) : null,
        st.error === null
          ? null
          : failed
            ? h("div", { class: "error", role: "alert", tabindex: "-1", id: ALERT_ID }, h("p", {}, A.login.failed))
            : withId(errorBox(adminError(st.error)), ALERT_ID),
        h(
          "form",
          { on: { submit: (e) => { e.preventDefault(); void submit(); } } },
          input("staff-username", A.login.username, st.username, (v) => { st.username = v; }),
          input("staff-password", A.login.password, st.password, (v) => { st.password = v; }, "password"),
          input("staff-code", A.login.code, st.code, (v) => { st.code = v; }),
          h("button", { type: "submit", disabled: st.busy }, A.login.submit),
        ),
      ),
    );
  }

  async function submit(): Promise<void> {
    if (st.busy || st.username === "" || st.password === "" || st.code === "") return;
    st.busy = true;
    st.error = null;
    draw();
    try {
      const staff = await call<StaffOut>("POST", "/library/auth/login", { json: { username: st.username, password: st.password, code: st.code }, signal: ctx.signal });
      st.password = st.code = "";
      if (!disposed) deps.onSignedIn(staff);
    } catch (e) {
      st.password = st.code = "";
      st.busy = false;
      if (isAbort(e)) return;
      st.error = e;
      draw();
      ctx.focus(ALERT_ID);
    }
  }

  draw();
  return { dispose: () => { disposed = true; } };
}
