// Citation quote card and the optional "show in page text" panel (D8). Everything is built with h():
// quotes and page text are text nodes, so text that looks like HTML can never become markup.
import { describeError, type ErrorView } from "../../api/errors.js";
import type { Citation } from "../../api/types.js";
import { S } from "../../strings.js";
import { formatDate } from "../date.js";
import { errorBox } from "../errorBox.js";
import { h, type VNode } from "../h.js";
import { highlight, highlightWindow } from "./highlight.js";

export { highlight, highlightWindow, collapse } from "./highlight.js";
export type { Highlight, HighlightWindow } from "./highlight.js";

/** What GET /v1/documents/{id}/pages/{n} returns (only what the page uses). */
export type PageText = { page: number; text: string; text_source: string; quality: string; truncated?: boolean };

export type PanelState =
  | { kind: "loading" }
  | { kind: "error"; error: unknown }
  | { kind: "found"; text: string; text_source: string; truncated: boolean; whole: boolean };

export type CardCtx = {
  documentLabel: string;
  /** For screens that lose their content when left. */
  hideDocumentLink?: boolean;
  /** DOM id for the card (so a claim can point at it with aria-describedby). */
  id?: string;
  panel?: PanelState | null;
  onShowInPage?: () => void;
  onHidePage?: () => void;
  onToggleWhole?: () => void;
  onRetry?: () => void;
};

const SAFE_ID = /^[A-Za-z0-9_-]{1,64}$/;

// "your_document" is the claim checklist's name for the same thing.
const OWN_SOURCES = new Set(["user_policy", "user_schedule", "user_document", "your_document"]);

/** The user's own upload. A public source has a document id too, but not one the page can open. */
export function isOwnDocument(c: Citation): boolean {
  return OWN_SOURCES.has(c.source_type);
}

/** Which text of which regulation this is. The source address is text, never a link (D9). */
function regulationLines(c: Citation): VNode {
  const date = (iso: string | null | undefined, label: (d: string) => string): string | null => {
    const d = formatDate(iso ?? "");
    return d === "" ? null : label(d);
  };
  const lines = [
    c.publisher ?? S.chat.regulationSource,
    c.reference_no ? S.chat.reference(c.reference_no) : null,
    c.version ? S.chat.version(c.version) : null,
    date(c.issued_on, S.chat.issuedOn),
    date(c.effective_from, S.chat.inForceFrom),
    date(c.effective_to, S.chat.inForceBefore),
    c.clause_ref ? S.chat.clause(c.clause_ref) : null,
    c.page !== null ? S.chat.page(c.page) : null,
    c.source_url ? S.chat.sourceUrl(c.source_url) : null,
  ];
  return h("ul", { class: "citation-details" }, lines.filter((l) => l !== null).map((l) => h("li", {}, l)));
}

/** Visually hidden text for screen readers (class defined in the stylesheet). */
const srOnly = (text: string): VNode => h("span", { class: "sr-only" }, text);

export function citationCard(c: Citation, ctx: CardCtx): VNode {
  const own = isOwnDocument(c);
  const hasDoc = own && c.document_id !== null && SAFE_ID.test(c.document_id);
  const place =
    !own || c.document_id === null
      ? S.chat.generalSource
      : c.page !== null
        ? S.chat.yourDocumentPage(ctx.documentLabel, c.page)
        : ctx.documentLabel;
  const canShow = hasDoc && c.page !== null && ctx.onShowInPage !== undefined;
  const open = ctx.panel !== undefined && ctx.panel !== null;
  return h(
    "article",
    { class: "citation", ...(ctx.id !== undefined ? { id: ctx.id } : {}) },
    h("blockquote", {}, c.quote),
    c.source_type === "regulation" ? regulationLines(c) : h("p", { class: "citation-place" }, place),
    c.read_by === "ocr" ? h("p", { class: "citation-note" }, own ? S.chat.ocrQuote : S.chat.ocrQuoteLibrary) : null,
    hasDoc && ctx.hideDocumentLink !== true ? h("p", {}, h("a", { href: `#/documents/${c.document_id}` }, S.chat.openDocument)) : null,
    canShow
      ? h(
          "button",
          { type: "button", "aria-expanded": open ? "true" : "false", on: { click: () => (open ? ctx.onHidePage?.() : ctx.onShowInPage?.()) } },
          open ? S.chat.hidePage : S.chat.showInPage,
        )
      : null,
    open ? pagePanel(ctx.panel as PanelState, c, ctx) : null,
  );
}

/** The page-text panel for one citation. Marks the quote only on an exact whitespace-collapsed match. */
export function pagePanel(state: PanelState, c: Citation, handlers: Pick<CardCtx, "onToggleWhole" | "onRetry">): VNode {
  if (state.kind === "loading") return h("div", { class: "page-panel", "aria-busy": "true" }, h("p", {}, S.chat.pageLoading));
  if (state.kind === "error") {
    const view: ErrorView = describeError(state.error);
    return h("div", { class: "page-panel" }, errorBox(view, handlers.onRetry !== undefined ? { onRetry: handlers.onRetry } : {}));
  }
  const found = highlight(state.text, c.quote);
  const scan = state.text_source === "ocr" ? h("p", { class: "citation-note" }, S.chat.scanNoticeFallback) : null;
  const truncated = state.truncated ? h("p", { class: "citation-note" }, S.chat.pageTruncated) : null;
  if (found === null) {
    return h("div", { class: "page-panel" }, scan, h("p", {}, S.chat.notFoundAgain));
  }
  const w = state.whole ? { ...found, cutBefore: false, cutAfter: false } : highlightWindow(found);
  return h(
    "div",
    { class: "page-panel" },
    h("h4", {}, S.chat.pageTextHeading),
    scan,
    truncated,
    h(
      "p",
      { class: "page-text" },
      w.cutBefore ? "… " : "",
      w.before,
      h("mark", {}, srOnly(S.chat.highlightStarts), w.match, srOnly(S.chat.highlightEnds)),
      w.after,
      w.cutAfter ? " …" : "",
    ),
    handlers.onToggleWhole !== undefined
      ? h("button", { type: "button", on: { click: () => handlers.onToggleWhole?.() } }, state.whole ? S.chat.showLess : S.chat.showWholePage)
      : null,
  );
}
