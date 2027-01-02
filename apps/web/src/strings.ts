// One typed table per view in src/strings/<view>.ts, merged here. Fixed wording only: the page adds no
// sentence about coverage, eligibility, likelihood or payment (the operator is an insurer). Server text
// (disclaimers, answers, notices) is shown verbatim by the views and is not in these tables.
// A function takes a count or an id; sentences are never built by joining fragments elsewhere.
import { account } from "./strings/account.js";
import { chat } from "./strings/chat.js";
import { claim } from "./strings/claim.js";
import { claims } from "./strings/claims.js";
import { common } from "./strings/common.js";
import { document } from "./strings/document.js";
import { documents } from "./strings/documents.js";
import { errors } from "./strings/errors.js";
import { expenses } from "./strings/expenses.js";
import { home } from "./strings/home.js";
import { login } from "./strings/login.js";

export const S = { common, errors, login, home, documents, document, chat, claims, claim, expenses, account } as const;

/** Words the page itself must never use (web_forbidden_wording_count). Applied to page-owned text only. */
export const FORBIDDEN_WORDING =
  /\bapprov\w*|will be paid|\bpayouts?\b|\bentitled\b|\bguarantee\w*|\beligible\b|\bsettled\b|reimburs\w* (?:you|will)/i;

export const STAGE_LABELS: Readonly<Record<string, string>> = S.chat.stages;

/** A fixed label for a stage; anything else (including unknown server values) gets the generic one. */
export function stageLabel(stage: string): string {
  return Object.hasOwn(STAGE_LABELS, stage) ? (STAGE_LABELS[stage] as string) : S.chat.stageUnknown;
}

const FIELD_LABELS: Readonly<Record<string, string>> = {
  sum_insured: "Sum insured",
  policy_start_date: "Policy start date",
  policy_end_date: "Policy end date",
  insured_name: "Insured name",
  policy_number: "Policy number",
  product_name: "Product name",
};

export function fieldLabel(name: string): string {
  if (Object.hasOwn(FIELD_LABELS, name)) return FIELD_LABELS[name] as string;
  const words = name.replace(/[^A-Za-z0-9]+/g, " ").trim().toLowerCase();
  return words === "" ? S.common.notFound : words.charAt(0).toUpperCase() + words.slice(1);
}

/** Every page-owned string, with functions called on sample numbers (used by the wording gate). */
export function allStrings(): string[] {
  const out: string[] = [];
  const walk = (v: unknown): void => {
    if (typeof v === "string") out.push(v);
    else if (typeof v === "function") {
      for (const n of [1, 2, 5]) {
        const r = (v as (a: unknown, b: unknown) => unknown)(n, 5);
        if (typeof r === "string") out.push(r);
      }
    } else if (v !== null && typeof v === "object") for (const x of Object.values(v)) walk(x);
  };
  walk(S);
  for (const l of Object.values(FIELD_LABELS)) out.push(l);
  return out;
}
