// What the user typed, turned into the request's values. Anything unclear is refused, never repaired.
import type { ExpenseCategory, ExpenseLineInput } from "../../api/types.js";
import { S } from "../../strings.js";

export type LineDraft = { key: number; category: ExpenseCategory | ""; amount: string; days: string };
export type LineError = { field: "cat" | "amt" | "days"; key: number };

export const CATEGORIES = Object.keys(S.expenses.categories) as ExpenseCategory[];
export const needsDays = (c: string): boolean => c === "room_rent" || c === "icu";

const MAX_AMOUNT = 100_000_000; // 10 crore, as the server
// Commas only where they group digits: "1,5" is not 15.
const AMOUNT = /^(?:\d+|\d{1,3}(?:,\d{2,3})*,\d{3})(?:\.\d{1,2})?$/;

function amountOf(typed: string): string | null {
  const t = typed.trim();
  if (!AMOUNT.test(t)) return null;
  const plain = t.replaceAll(",", "");
  const n = Number(plain); // range check only; the string itself is what is sent
  return n > 0 && n <= MAX_AMOUNT ? plain : null;
}

function daysOf(typed: string): number | null {
  const t = typed.trim();
  const n = /^\d{1,3}$/.test(t) ? Number(t) : 0;
  return n >= 1 && n <= 365 ? n : null;
}

export function readLines(drafts: readonly LineDraft[]): { lines: ExpenseLineInput[]; errors: LineError[] } {
  const lines: ExpenseLineInput[] = [];
  const errors: LineError[] = [];
  for (const d of drafts) {
    const amount = amountOf(d.amount);
    const days = needsDays(d.category) ? daysOf(d.days) : null;
    if (d.category === "") errors.push({ field: "cat", key: d.key });
    if (amount === null) errors.push({ field: "amt", key: d.key });
    if (needsDays(d.category) && days === null) errors.push({ field: "days", key: d.key });
    if (d.category !== "" && amount !== null) {
      lines.push(days === null ? { category: d.category, amount } : { category: d.category, amount, days });
    }
  }
  return { lines, errors };
}
