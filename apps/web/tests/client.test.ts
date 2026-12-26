import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError } from "../src/api/errors.js";
import { createClient } from "../src/api/client.js";
import type { ChatResponse } from "../src/api/types.js";

type Call = { url: string; init: RequestInit; headers: Headers };

function setup(handler: (c: Call) => Response | Promise<Response>) {
  const calls: Call[] = [];
  const unauth: number[] = [];
  const client = createClient({
    fetch: async (url, init) => {
      const call = { url, init, headers: new Headers(init.headers) };
      calls.push(call);
      return handler(call);
    },
    onUnauthenticated: () => unauth.push(1),
  });
  return { client, calls, unauth };
}

const problem = (status: number, code: string, extra: Record<string, unknown> = {}, headers: Record<string, string> = {}) =>
  new Response(
    JSON.stringify({ type: `urn:guidance:error:${code}`, title: "t", status, detail: `detail ${code}`, instance: "/x", request_id: "req_9", ...extra }),
    { status, headers: { "content-type": "application/problem+json", "x-request-id": "req_9", ...headers } },
  );
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

const FINAL: ChatResponse = { behaviour: "answer", answer: null, message: "m", disclaimer: "d", request_id: "req_1" };

function sseResponse(chunks: string[], status = 200): Response {
  const enc = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(c) { for (const x of chunks) c.enqueue(enc.encode(x)); c.close(); },
  });
  return new Response(body, { status, headers: { "content-type": "text/event-stream", "x-request-id": "req_s" } });
}
const ev = (name: string, data: unknown) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;

test("GET: same-origin credentials, no CSRF header, never X-Client", async () => {
  const { client, calls } = setup(() => json({ ok: 1 }));
  const r = await client.api<{ ok: number }>("GET", "/v1/auth/me");
  assert.deepEqual(r, { ok: 1 });
  const c = calls[0]!;
  assert.equal(c.init.credentials, "same-origin");
  assert.equal(c.headers.get("x-requested-with"), null);
  assert.equal(c.headers.get("x-client"), null);
  assert.equal(c.url, "/v1/auth/me");
});

test("every non-GET carries X-Requested-With: guidance and never X-Client", async () => {
  const { client, calls } = setup(() => json({}, 200));
  for (const m of ["POST", "PUT", "PATCH", "DELETE"] as const) {
    await client.api(m, "/v1/private/claims", { json: { a: 1 } });
  }
  assert.equal(calls.length, 4);
  for (const c of calls) {
    assert.equal(c.headers.get("x-requested-with"), "guidance");
    assert.equal(c.headers.get("x-client"), null);
    assert.equal(c.headers.get("content-type"), "application/json");
    assert.equal(c.init.body, '{"a":1}');
  }
});

test("file upload sends the raw file as the body with its own content type, query built safely", async () => {
  const { client, calls } = setup(() => json({ id: "doc_1", status: "queued" }, 202));
  const file = new File([new Uint8Array([1, 2, 3])], "secret-name.pdf", { type: "application/pdf" });
  await client.api("POST", "/v1/documents", { body: file, query: { kind: "policy" } });
  const c = calls[0]!;
  assert.equal(c.url, "/v1/documents?kind=policy");
  assert.equal(c.init.body, file);
  assert.equal(c.headers.get("content-type"), "application/pdf");
  assert.ok(!c.url.includes("secret-name"));
});

test("204 resolves to undefined", async () => {
  const { client } = setup(() => new Response(null, { status: 204 }));
  assert.equal(await client.api("DELETE", "/v1/documents/doc_1"), undefined);
});

test("refuses a path that leaves the API origin or the /v1 prefix", async () => {
  const { client, calls } = setup(() => json({}));
  for (const p of ["https://evil.example/v1/x", "//evil.example/v1/x", "/other", "v1/x"]) {
    await assert.rejects(client.api("GET", p));
  }
  assert.equal(calls.length, 0);
});

test("problem+json is mapped to ApiError with request id and Retry-After", async () => {
  const { client } = setup(() => problem(503, "gateway_busy", {}, { "retry-after": "5" }));
  await assert.rejects(client.api("POST", "/v1/chat", { json: { question: "q" } }), (e: unknown) => {
    assert.ok(e instanceof ApiError);
    assert.equal(e.status, 503);
    assert.equal(e.code, "gateway_busy");
    assert.equal(e.requestId, "req_9");
    assert.equal(e.retryAfterSeconds, 5);
    return true;
  });
});

test("validation errors keep field names and kinds only", async () => {
  const { client } = setup(() => problem(422, "validation_error", { errors: [{ field: "body.phone", type: "missing" }] }));
  await assert.rejects(client.api("POST", "/v1/auth/otp/request", { json: {} }), (e: unknown) => {
    assert.ok(e instanceof ApiError);
    assert.deepEqual(e.fields, [{ field: "body.phone", type: "missing" }]);
    return true;
  });
});

test("non-JSON error body: generic code from status, body never kept", async () => {
  const { client } = setup(() => new Response("<html>secret</html>", { status: 502 }));
  await assert.rejects(client.api("GET", "/v1/documents"), (e: unknown) => {
    assert.ok(e instanceof ApiError);
    assert.equal(e.status, 502);
    assert.equal(e.code, "http_error");
    assert.ok(!e.detail.includes("secret"));
    return true;
  });
});

test("a network failure becomes status 0 / offline; abort passes through", async () => {
  const c1 = createClient({ fetch: async () => { throw new TypeError("fetch failed"); } });
  await assert.rejects(c1.api("GET", "/v1/documents"), (e: unknown) => e instanceof ApiError && e.status === 0 && e.code === "offline");
  const c2 = createClient({ fetch: async () => { throw new DOMException("aborted", "AbortError"); } });
  await assert.rejects(c2.api("GET", "/v1/documents"), (e: unknown) => e instanceof DOMException && e.name === "AbortError");
});

test("401 unauthenticated calls the handler once; other 401 codes do not", async () => {
  const a = setup(() => problem(401, "unauthenticated"));
  await assert.rejects(a.client.api("GET", "/v1/auth/me"));
  assert.equal(a.unauth.length, 1);
  const b = setup(() => problem(401, "invalid_or_expired_code"));
  await assert.rejects(b.client.api("POST", "/v1/auth/otp/verify", { json: {} }));
  assert.equal(b.unauth.length, 0);
  const c = setup(() => problem(401, "reauth_required"));
  await assert.rejects(c.client.api("DELETE", "/v1/auth/account"));
  assert.equal(c.unauth.length, 0);
});

test("chatStream: stages in order, resolves only on final", async () => {
  const { client, calls } = setup(() =>
    sseResponse([ev("stage", { stage: "classifying" }), ev("stage", { stage: "retrieving" }), ev("stage", { stage: "weird" }), ev("final", FINAL)]),
  );
  const stages: string[] = [];
  const r = await client.chatStream({ question: "q", document_ids: ["doc_1"] }, (s) => stages.push(s), new AbortController().signal);
  assert.deepEqual(stages, ["classifying", "retrieving", "unknown"]);
  assert.deepEqual(r, FINAL);
  const c = calls[0]!;
  assert.equal(c.url, "/v1/private/chat?stream=1");
  assert.equal(c.headers.get("x-requested-with"), "guidance");
  assert.equal(c.headers.get("x-client"), null);
  assert.equal(c.headers.get("accept"), "text/event-stream");
});

test("chatStream: an error event throws ApiError with the fixed code", async () => {
  const { client } = setup(() => sseResponse([ev("stage", { stage: "analysing" }), ev("error", { code: "request_timeout", status: 504, detail: "slow" })]));
  await assert.rejects(client.chatStream({ question: "q" }, () => {}, new AbortController().signal), (e: unknown) => {
    assert.ok(e instanceof ApiError);
    assert.equal(e.code, "request_timeout");
    assert.equal(e.status, 504);
    assert.equal(e.requestId, "req_s");
    return true;
  });
});

test("chatStream: stream ends without final or error -> stream_interrupted, nothing returned", async () => {
  const { client } = setup(() => sseResponse([ev("stage", { stage: "composing" })]));
  await assert.rejects(client.chatStream({ question: "q" }, () => {}, new AbortController().signal), (e: unknown) => e instanceof ApiError && e.code === "stream_interrupted");
});

test("chatStream: a final cut in half is not accepted", async () => {
  const half = ev("final", FINAL).slice(0, 40);
  const { client } = setup(() => sseResponse([half]));
  await assert.rejects(client.chatStream({ question: "q" }, () => {}, new AbortController().signal), (e: unknown) => e instanceof ApiError && e.code === "stream_interrupted");
});

test("chatStream: a final that is not a chat response is a bad_response", async () => {
  const { client } = setup(() => sseResponse([ev("final", { oops: 1 })]));
  await assert.rejects(client.chatStream({ question: "q" }, () => {}, new AbortController().signal), (e: unknown) => e instanceof ApiError && e.code === "bad_response");
});

test("chatStream: HTTP errors before the stream starts map like api()", async () => {
  const { client } = setup(() => problem(503, "gateway_busy", {}, { "retry-after": "5" }));
  await assert.rejects(client.chatStream({ question: "q" }, () => {}, new AbortController().signal), (e: unknown) => e instanceof ApiError && e.code === "gateway_busy" && e.retryAfterSeconds === 5);
});

test("chatStream: events after final are ignored", async () => {
  const { client } = setup(() => sseResponse([ev("final", FINAL), ev("error", { code: "x", status: 500, detail: "y" })]));
  const r = await client.chatStream({ question: "q" }, () => {}, new AbortController().signal);
  assert.equal(r.request_id, "req_1");
});

test("publicChat posts the question to /v1/chat", async () => {
  const { client, calls } = setup(() => json(FINAL));
  const r = await client.publicChat("what is a waiting period?", new AbortController().signal);
  assert.equal(r.message, "m");
  assert.equal(calls[0]!.url, "/v1/chat");
  assert.equal(calls[0]!.headers.get("x-requested-with"), "guidance");
});

test("question text never appears in a URL", async () => {
  const { client, calls } = setup(() => sseResponse([ev("final", FINAL)]));
  await client.chatStream({ question: "my secret question" }, () => {}, new AbortController().signal);
  assert.ok(!calls[0]!.url.includes("secret"));
});
