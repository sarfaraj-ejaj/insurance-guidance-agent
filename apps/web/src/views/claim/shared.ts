// Small things the claims list, the new-claim form and the claim detail all need.
import { ApiError, describeError, type ErrorView } from "../../api/errors.js";
import { S } from "../../strings.js";
import type { ViewContext } from "../documents/context.js";

/** A view context plus how to go to another screen (a hash route). Tests record the calls. */
export type ClaimViewContext = ViewContext & { navigate?: (hash: string) => void };

export function goTo(ctx: ClaimViewContext, hash: string): void {
  if (ctx.navigate !== undefined) return ctx.navigate(hash);
  const loc = (globalThis as { location?: { hash: string } }).location;
  if (loc !== undefined) loc.hash = hash;
}

/** The page's error table, except that the server's own fixed refusal text is kept for the claim
 *  codes (limit reached, policy not ready, ...): the generic "this changed" would hide the reason. */
const OWN_TEXT_409 = new Set(["policy_required", "policy_not_ready", "claim_limit", "claim_generating"]);
export function claimError(e: unknown): ErrorView {
  if (e instanceof ApiError && e.status === 409 && OWN_TEXT_409.has(e.code) && e.detail.trim() !== "") {
    return { kind: "rejected", message: e.detail.trim().slice(0, 300), requestId: e.requestId, retryAfterSeconds: null, canRetry: false, action: null, fields: [] };
  }
  return describeError(e);
}

export function claimTypeLabel(t: string): string {
  return Object.hasOwn(S.claims.claimTypes, t) ? S.claims.claimTypes[t as keyof typeof S.claims.claimTypes] : S.claims.claimTypeUnknown;
}
