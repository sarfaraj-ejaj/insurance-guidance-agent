// The signed-in state, in memory only: no localStorage, sessionStorage, IndexedDB or cookies written
// by the page (the cookie is HttpOnly and set by the server). A reload starts signed out until the
// shell asks the server (`GET /v1/auth/me`).
import type { Verified } from "../../api/types.js";

export type Session = Pick<Verified, "user_id" | "expires_at">;

let current: Session | null = null;
const listeners = new Set<(s: Session | null) => void>();

export function getSession(): Session | null {
  return current;
}

export function setSession(s: Session | null): void {
  current = s === null ? null : { user_id: s.user_id, expires_at: s.expires_at };
  for (const fn of [...listeners]) fn(current);
}

export function clearSession(): void {
  setSession(null);
}

/** Returns an unsubscribe function. */
export function onSessionChange(fn: (s: Session | null) => void): () => void {
  listeners.add(fn);
  return () => void listeners.delete(fn);
}
