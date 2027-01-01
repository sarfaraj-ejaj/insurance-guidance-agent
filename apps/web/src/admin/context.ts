// What a staff screen needs from its host, and the error wording for the library's own codes.
import { ApiError, describeError, type ErrorView } from "../api/errors.js";
import { admin as A } from "../strings/admin.js";
import type { ViewContext } from "../views/documents/context.js";
import type { StaffOut } from "./types.js";

export type AdminContext = ViewContext & {
  staff: StaffOut;
  navigate(hash: string): void;
  /** Open the version's file in the browser's viewer (a same-origin GET with the session cookie). */
  openFile(path: string): void;
};

export function adminError(e: unknown): ErrorView {
  const view = describeError(e);
  if (e instanceof ApiError && Object.hasOwn(A.errors, e.code)) {
    return { ...view, kind: "rejected", message: A.errors[e.code as keyof typeof A.errors], canRetry: false, action: null };
  }
  return view;
}

export const stateLabel = (s: string): string => (Object.hasOwn(A.states, s) ? A.states[s as keyof typeof A.states] : s);
export const roleLabel = (r: string): string => (Object.hasOwn(A.roles, r) ? A.roles[r as keyof typeof A.roles] : r);

export const valueOf = (e: Event): string => {
  const t = e.target as { value?: unknown } | null;
  return typeof t?.value === "string" ? t.value : "";
};
export const checkedOf = (e: Event): boolean => (e.target as { checked?: unknown } | null)?.checked === true;
