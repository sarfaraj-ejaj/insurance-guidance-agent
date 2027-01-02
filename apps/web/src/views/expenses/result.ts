// The result of one check. Every sentence about the bill is the server's, shown verbatim: the page
// adds labels only, and no total.
import type { Citation, ExpenseAssessment, ExpenseLineResult } from "../../api/types.js";
import { S } from "../../strings.js";
import { citationCard, type PanelState } from "../../ui/citation/index.js";
import { h, type VNode } from "../../ui/h.js";
import { rupees } from "./format.js";

export type ResultCtx = {
  documentLabel(id: string | null): string;
  panel(id: string): PanelState | null;
  show(id: string, c: Citation): void;
  hide(id: string): void;
  toggleWhole(id: string): void;
};

function quotes(prefix: string, ids: readonly string[], res: ExpenseAssessment, ctx: ResultCtx): VNode | null {
  const cited = [...new Set(ids)].flatMap((id) => res.citations.filter((c) => c.id === id));
  if (cited.length === 0) return null;
  return h(
    "div",
    { class: "citations" },
    cited.map((c, i) => {
      const id = `${prefix}-${i}`;
      // No link to the document screen: leaving this page would lose the typed bill.
      return citationCard(c, {
        documentLabel: ctx.documentLabel(c.document_id),
        id,
        hideDocumentLink: true,
        panel: ctx.panel(id),
        onShowInPage: () => ctx.show(id, c),
        onHidePage: () => ctx.hide(id),
        onToggleWhole: () => ctx.toggleWhole(id),
        onRetry: () => ctx.show(id, c),
      });
    }),
  );
}

function lineItem(line: ExpenseLineResult, extraIds: string[], res: ExpenseAssessment, ctx: ResultCtx): VNode {
  return h(
    "li",
    { class: "expense-line" },
    h("h3", {}, `${S.expenses.lineNumber(line.index + 1)}: ${S.expenses.categories[line.category]}`),
    h("p", { class: "doc-meta" }, S.expenses.typed(rupees(line.amount)), line.days !== null ? `, ${S.expenses.days(line.days)}` : ""),
    line.texts.map((t) => h("p", {}, t)),
    quotes(`cite-l${line.index}`, [...line.citation_ids, ...extraIds], res, ctx),
  );
}

export function resultView(res: ExpenseAssessment, ctx: ResultCtx): VNode {
  const told = new Set<string>(); // a category's cap is quoted once, on that category's first line
  const lines = res.lines.map((line) => {
    const caps = told.has(line.category) ? [] : res.category_limits.filter((c) => c.category === line.category);
    told.add(line.category);
    return lineItem(line, caps.flatMap((c) => c.citation_ids), res, ctx);
  });
  return h(
    "div",
    { class: "expense-result" },
    res.notices.length > 0 ? h("div", { class: "notices", role: "note" }, res.notices.map((n) => h("p", {}, n))) : null,
    h("h2", {}, S.expenses.resultHeading),
    h("ol", { class: "expense-lines" }, lines),
    res.bill_notes.length > 0
      ? [
          h("h2", {}, S.expenses.notesHeading),
          res.bill_notes.map((n, i) =>
            h("div", { class: "notice" }, h("h3", {}, S.expenses.noteTitles[n.code]), h("p", {}, n.text), quotes(`cite-n${i}`, n.citation_ids, res, ctx))),
        ]
      : null,
    h("p", { class: "disclaimer" }, res.disclaimer),
  );
}
