import { S } from "../strings.js";

/** An API failure. `status` 0 means the request never got an HTTP answer (offline, cut stream). */
export class ApiError extends Error {
  status: number;
  code: string;
  detail: string;
  requestId: string | null;
  retryAfterSeconds: number | null;
  fields?: { field: string; type: string }[];

  constructor(status: number, code: string, detail: string, requestId: string | null, retryAfterSeconds: number | null = null, fields?: { field: string; type: string }[]) {
    super(`${status} ${code}`); // never the server's text: it must not reach a log by accident
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.detail = detail;
    this.requestId = requestId;
    this.retryAfterSeconds = retryAfterSeconds;
    if (fields !== undefined) this.fields = fields;
  }
}

export function isAbort(e: unknown): boolean {
  return typeof e === "object" && e !== null && (e as { name?: unknown }).name === "AbortError";
}

export type ErrorKind =
  | "unauthenticated" | "reauth" | "csrf" | "not_ready" | "conflict" | "validation" | "rejected"
  | "busy" | "timeout" | "server" | "offline" | "interrupted" | "not_found" | "unknown";

export type ErrorView = {
  kind: ErrorKind;
  message: string;
  requestId: string | null;
  retryAfterSeconds: number | null;
  canRetry: boolean;
  action: "sign_in" | "reauth" | "reload" | null;
  fields: { field: string; message: string }[];
};

export const DEFAULT_BUSY_RETRY_S = 5;
const MAX_DETAIL = 300;

/** The server's own fixed text for its own enumerated codes, trimmed in length. Shown as text only. */
function serverText(e: ApiError): string {
  const d = e.detail.trim();
  return d === "" ? S.errors.generic : d.length > MAX_DETAIL ? d.slice(0, MAX_DETAIL) : d;
}

/** The one error table (D7). Anything not listed gets fixed page text, never the response body. */
export function describeError(e: unknown): ErrorView {
  const base: ErrorView = { kind: "server", message: S.errors.server, requestId: null, retryAfterSeconds: null, canRetry: true, action: null, fields: [] };
  if (!(e instanceof ApiError)) return { ...base, kind: "unknown" };
  const v: ErrorView = { ...base, requestId: e.requestId };
  const { status, code } = e;
  if (status === 0) {
    return code === "stream_interrupted" ? { ...v, kind: "interrupted", message: S.errors.interrupted } : { ...v, kind: "offline", message: S.errors.offline };
  }
  if (status === 401 && code === "unauthenticated") return { ...v, kind: "unauthenticated", message: S.errors.signInAgain, canRetry: false, action: "sign_in" };
  if (status === 401 && code === "reauth_required") return { ...v, kind: "reauth", message: S.errors.reauth, canRetry: false, action: "reauth" };
  if (status === 401) return { ...v, kind: "rejected", message: serverText(e), canRetry: false };
  if (status === 403) return { ...v, kind: "csrf", message: S.errors.reload, canRetry: false, action: "reload" };
  if (status === 404) return { ...v, kind: "not_found", message: S.errors.notFound, canRetry: false };
  if (status === 409) {
    return code === "document_not_ready"
      ? { ...v, kind: "not_ready", message: S.errors.documentNotReady }
      : { ...v, kind: "conflict", message: S.errors.changed };
  }
  if (status === 422) {
    if (code === "validation_error") {
      return { ...v, kind: "validation", message: S.errors.checkInput, canRetry: false, fields: (e.fields ?? []).map((f) => ({ field: f.field, message: S.errors.fieldInvalid })) };
    }
    return { ...v, kind: "rejected", message: serverText(e), canRetry: false };
  }
  if (status === 429 || (status === 503 && code === "gateway_busy")) {
    return { ...v, kind: "busy", message: serverText(e), retryAfterSeconds: e.retryAfterSeconds ?? DEFAULT_BUSY_RETRY_S };
  }
  if (status === 504 && code === "request_timeout") return { ...v, kind: "timeout", message: serverText(e) };
  return v; // 500, 503 service_unavailable, anything else
}
