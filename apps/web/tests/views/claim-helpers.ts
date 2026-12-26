// Fixtures for the claim views: a case builder and a context with a recording navigate().
import type { ClaimCase, ClaimItem } from "../../src/api/types.js";
import type { ClaimViewContext } from "../../src/views/claim/index.js";
import { FakeApi, FakeTimers, makeCtx } from "./document-helpers.js";

export const item = (over: Partial<ClaimItem> = {}): ClaimItem => ({
  id: "it1", item_code: "claim_form", category: "forms", found: true, label: "Claim form", detail: "Fill in the claim form.",
  basis: "policy_says", citation: null, due_date: null, due_basis: null, conflict: false, state: "todo", ...over,
});

export const kase = (over: Partial<ClaimCase> = {}): ClaimCase => ({
  id: "clm_1", status: "ready", progress: null, message: null, claim_type: "reimbursement", policy_document_id: "d1",
  admission_date: null, discharge_date: null, event_date: null, generated_at: "2026-12-12T10:00:00Z", newer_documents_since: 0,
  headings: { forms: "Forms to fill in", bills: "Bills and reports" }, items: [item()], notices: [],
  checklist_note: "CHECKLIST NOTE FROM SERVER", tick_note: "TICK NOTE FROM SERVER", disclaimer: "DISCLAIMER FROM SERVER", ...over,
});

export function makeClaimCtx(api: FakeApi, timers = new FakeTimers()) {
  const base = makeCtx(api, timers);
  const navigated: string[] = [];
  const ctx: ClaimViewContext = { ...base.ctx, navigate: (hash) => void navigated.push(hash) };
  return { ...base, ctx, navigated };
}

export const DOCS = { documents: [{ id: "d1", kind: "policy", status: "ready", created_at: "2026-12-01T10:00:00Z" }] };
