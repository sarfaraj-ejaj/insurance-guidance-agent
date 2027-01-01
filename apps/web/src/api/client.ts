// The only module that calls fetch. Same-origin, cookie session: the page never sees the token and
// never sends `X-Client: native`. Every non-GET carries X-Requested-With: guidance (the API's CSRF
// check); the browser adds Origin itself. No CORS, no absolute URLs, no secrets or text in URLs.
import { log } from "../log.js";
import { ApiError, isAbort } from "./errors.js";
import { interpretEvent, isChatResponse, readEvents } from "./sse.js";
import type { ChatRequest, ChatResponse, StageOrUnknown } from "./types.js";

export type Method = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
export type Fetch = (url: string, init: RequestInit) => Promise<Response>;
export type QueryValue = string | number | boolean | undefined;
export type ApiOptions = { json?: unknown; body?: File; signal?: AbortSignal; query?: Record<string, QueryValue> };

/** `prefix` is the API the client may call: the customer apps, or (staff bundle) the library app. */
export type ClientConfig = { fetch?: Fetch; onUnauthenticated?: () => void; prefix?: "/v1/" | "/library/" };

const CSRF_HEADER = "X-Requested-With";
const CSRF_VALUE = "guidance";

// Library ids hold dots; a "." or ".." segment is still refused.
const PATHS = { "/v1/": /^\/v1\/[A-Za-z0-9_\-/]*$/, "/library/": /^\/library\/(?!(?:.*\/)?\.{1,2}(?:\/|$))[A-Za-z0-9_\-./]*$/ };

function buildUrl(prefix: "/v1/" | "/library/", path: string, query?: Record<string, QueryValue>): string {
  if (!PATHS[prefix].test(path)) throw new Error(`api: path must be an ${prefix} route on this origin`);
  const pairs = Object.entries(query ?? {}).filter((e): e is [string, string | number | boolean] => e[1] !== undefined);
  if (pairs.length === 0) return path;
  const qs = new URLSearchParams(pairs.map(([k, v]) => [k, String(v)]));
  return `${path}?${qs.toString()}`;
}

function retryAfter(res: Response): number | null {
  const raw = res.headers.get("retry-after");
  if (raw === null) return null;
  const n = Number(raw);
  return Number.isFinite(n) && n >= 0 ? Math.ceil(n) : null;
}

async function toApiError(res: Response): Promise<ApiError> {
  const requestId = res.headers.get("x-request-id");
  let code = "http_error";
  let detail = "";
  let fields: { field: string; type: string }[] | undefined;
  let rid = requestId;
  try {
    const p = (await res.json()) as Record<string, unknown>;
    const type = typeof p["type"] === "string" ? p["type"] : "";
    const m = /^urn:guidance:error:([a-z0-9_]{1,40})$/.exec(type);
    if (m?.[1]) code = m[1];
    if (typeof p["detail"] === "string") detail = p["detail"];
    if (rid === null && typeof p["request_id"] === "string") rid = p["request_id"];
    if (Array.isArray(p["errors"])) {
      fields = (p["errors"] as unknown[]).flatMap((e) => {
        const o = e as Record<string, unknown>;
        return typeof o["field"] === "string" && typeof o["type"] === "string" ? [{ field: o["field"], type: o["type"] }] : [];
      });
    }
  } catch {
    // not JSON: keep the generic code and drop the body
  }
  return new ApiError(res.status, code, detail, rid, retryAfter(res), fields);
}

export function createClient(config: ClientConfig = {}) {
  const doFetch: Fetch = config.fetch ?? ((url, init) => globalThis.fetch(url, init));

  async function send(method: Method, path: string, opts: ApiOptions, accept: string): Promise<Response> {
    const url = buildUrl(config.prefix ?? "/v1/", path, opts.query);
    const headers = new Headers({ Accept: accept });
    if (method !== "GET") headers.set(CSRF_HEADER, CSRF_VALUE);
    const init: RequestInit = { method, headers, credentials: "same-origin", cache: "no-store" };
    if (opts.json !== undefined) {
      headers.set("Content-Type", "application/json");
      init.body = JSON.stringify(opts.json);
    } else if (opts.body !== undefined) {
      headers.set("Content-Type", opts.body.type === "" ? "application/octet-stream" : opts.body.type);
      init.body = opts.body;
    }
    if (opts.signal) init.signal = opts.signal;
    const route = path;
    const t0 = Date.now();
    let res: Response;
    try {
      res = await doFetch(url, init);
    } catch (e) {
      if (isAbort(e)) throw e;
      log("api_offline", { route, ms: Date.now() - t0 });
      throw new ApiError(0, "offline", "", null);
    }
    if (!res.ok) {
      const err = await toApiError(res);
      log("api_error", { route, status: err.status, code: err.code, requestId: err.requestId ?? undefined, ms: Date.now() - t0 });
      if (err.status === 401 && err.code === "unauthenticated") config.onUnauthenticated?.();
      throw err;
    }
    log("api_ok", { route, status: res.status, ms: Date.now() - t0 });
    return res;
  }

  async function api<T>(method: Method, path: string, opts: ApiOptions = {}): Promise<T> {
    const res = await send(method, path, opts, "application/json");
    if (res.status === 204) return undefined as T;
    try {
      return (await res.json()) as T;
    } catch {
      throw new ApiError(res.status, "bad_response", "", res.headers.get("x-request-id"));
    }
  }

  /** Private chat as a stream. Resolves only on a `final` event; an `error` event or an early close
   *  throws. Nothing is returned or shown before `final`, so no partial answer can leak. */
  async function chatStream(body: ChatRequest, onStage: (s: StageOrUnknown) => void, signal: AbortSignal): Promise<ChatResponse> {
    const res = await send("POST", "/v1/private/chat", { json: body, query: { stream: 1 }, signal }, "text/event-stream");
    const requestId = res.headers.get("x-request-id");
    if ((res.headers.get("content-type") ?? "").includes("application/json")) {
      const j = (await res.json()) as unknown;
      if (isChatResponse(j)) return j;
      throw new ApiError(res.status, "bad_response", "", requestId);
    }
    if (res.body === null) throw new ApiError(0, "stream_interrupted", "", requestId);
    try {
      for await (const ev of readEvents(res.body)) {
        const m = interpretEvent(ev);
        if (m.kind === "stage") onStage(m.stage);
        else if (m.kind === "final") return m.response;
        else if (m.kind === "error") throw new ApiError(m.status, m.code, m.detail, requestId);
        else if (m.kind === "malformed") {
          if (ev.event === "final") throw new ApiError(res.status, "bad_response", "", requestId);
        }
      }
    } catch (e) {
      if (e instanceof ApiError || isAbort(e)) throw e;
      throw new ApiError(0, "stream_interrupted", "", requestId);
    }
    throw new ApiError(0, "stream_interrupted", "", requestId);
  }

  /** Signed-out question on the public app. */
  function publicChat(question: string, signal?: AbortSignal): Promise<ChatResponse> {
    const opts: ApiOptions = { json: { question } };
    if (signal) opts.signal = signal;
    return api<ChatResponse>("POST", "/v1/chat", opts);
  }

  return { api, chatStream, publicChat };
}

export type Client = ReturnType<typeof createClient>;

let onUnauthenticated: (() => void) | undefined;
/** main.ts registers one handler: clear in-memory state and go to #/login. */
export function setUnauthenticatedHandler(fn: () => void): void {
  onUnauthenticated = fn;
}

const defaultClient = createClient({ onUnauthenticated: () => onUnauthenticated?.() });
export const api = defaultClient.api;
export const chatStream = defaultClient.chatStream;
export const publicChat = defaultClient.publicChat;
