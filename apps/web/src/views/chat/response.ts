// The answer card. Server text (message, disclaimer, notices, quotes) is shown verbatim as text nodes;
// the page adds labels only, and no sentence about coverage, eligibility, likelihood or payment.
import type { ChatResponse, Citation } from "../../api/types.js";
import { S } from "../../strings.js";
import { citationCard, isOwnDocument, type CardCtx, type PanelState } from "../../ui/citation/index.js";
import { h, type RefFn, type VNode } from "../../ui/h.js";

/** ChatResponse plus the structured fields A7 added (api/types.ts is W1's; see the report). */
export type ChatResult = ChatResponse;

export type CitationHandlers = {
  panel(index: number): PanelState | null;
  show(index: number, c: Citation): void;
  hide(index: number): void;
  toggleWhole(index: number): void;
};

export type ResponseCtx = {
  kindLabel(documentId: string | null): string;
  citations?: CitationHandlers;
  focusRef?: RefFn;
};

export function citationDomId(index: number): string {
  return `citation-${index + 1}`;
}

/** Notices to show: the server's, verbatim and de-duplicated; the fixed fallback when a scan is involved and none came. */
export function noticesFor(res: ChatResult): string[] {
  const out: string[] = [];
  for (const n of res.notices ?? []) if (typeof n === "string" && n.trim() !== "" && !out.includes(n)) out.push(n);
  const fromScan = res.scan_notice === true || (res.answer?.citations ?? []).some((c) => c.read_by === "ocr");
  if (fromScan && out.length === 0) out.push(S.chat.scanNoticeFallback);
  return out;
}

export function disclaimerFor(res: ChatResult): string {
  const d = typeof res.disclaimer === "string" ? res.disclaimer : "";
  return d.trim() === "" ? S.common.guidanceOnly : d;
}

function list(heading: string, items: string[]): VNode | null {
  if (items.length === 0) return null;
  return h("section", {}, h("h3", {}, heading), h("ul", {}, items.map((t) => h("li", {}, t))));
}

export function responseView(res: ChatResult, ctx: ResponseCtx): VNode {
  const a = res.answer;
  const cites = a?.citations ?? [];
  const notices = noticesFor(res);
  const ids = cites.map((_, i) => citationDomId(i));
  const headingAttrs = { tabindex: "-1", ...(ctx.focusRef !== undefined ? { ref: ctx.focusRef } : {}) };
  return h(
    "section",
    { class: "answer-card", "aria-labelledby": "answer-heading" },
    h("h2", { id: "answer-heading", ...headingAttrs }, S.chat.answerHeading),
    res.message.trim() !== "" ? h("p", { class: "answer-message" }, res.message) : null,
    // The composed message already holds the answer; claims are shown only if the message is empty.
    res.message.trim() === "" && a !== null && a.claims.length > 0
      ? h(
          "ul",
          { class: "claims" },
          a.claims.map((cl) => {
            const refs = cl.citation_ids.map((id) => cites.findIndex((c) => c.id === id)).filter((i) => i >= 0).map((i) => ids[i] as string);
            return h("li", { ...(refs.length > 0 ? { "aria-describedby": refs.join(" ") } : {}) }, cl.text);
          }),
        )
      : null,
    a !== null ? list(S.chat.missingHeading, a.missing) : null,
    a !== null ? list(S.chat.assumptionsHeading, a.assumptions) : null,
    a !== null ? list(S.chat.nextStepsHeading, a.next_steps) : null,
    notices.length > 0 ? h("div", { class: "notices", role: "note" }, notices.map((n) => h("p", {}, n))) : null,
    h("p", { class: "disclaimer" }, disclaimerFor(res)),
    cites.length > 0
      ? h(
          "section",
          { class: "citations" },
          h("h3", {}, cites.every(isOwnDocument) ? S.chat.citationsHeading : S.chat.sourcesHeading),
          cites.map((c, i) => {
            const cc: CardCtx = { documentLabel: ctx.kindLabel(c.document_id), id: ids[i] as string, panel: ctx.citations?.panel(i) ?? null };
            if (ctx.citations !== undefined) {
              const hd = ctx.citations;
              cc.onShowInPage = () => hd.show(i, c);
              cc.onHidePage = () => hd.hide(i);
              cc.onToggleWhole = () => hd.toggleWhole(i);
              cc.onRetry = () => hd.show(i, c);
            }
            return citationCard(c, cc);
          }),
        )
      : null,
  );
}
