import assert from "node:assert/strict";
import { test } from "node:test";
import { SseParser, interpretEvent, readEvents } from "../src/api/sse.js";

const FINAL = {
  behaviour: "answer",
  answer: null,
  message: "m",
  disclaimer: "d",
  request_id: "req_1",
};

test("parses events split across arbitrary chunk boundaries", () => {
  const raw = 'event: stage\ndata: {"stage":"classifying"}\n\nevent: final\ndata: {"a":1}\n\n';
  for (let size = 1; size <= raw.length; size += 3) {
    const p = new SseParser();
    const out = [];
    for (let i = 0; i < raw.length; i += size) out.push(...p.push(raw.slice(i, i + size)));
    assert.deepEqual(out, [
      { event: "stage", data: '{"stage":"classifying"}' },
      { event: "final", data: '{"a":1}' },
    ]);
  }
});

test("handles CRLF, CR, a CR/LF pair split across chunks, comments and multi-line data", () => {
  const p = new SseParser();
  assert.deepEqual(p.push("event: x\r"), []);
  assert.deepEqual(p.push("\ndata: a\r\ndata: b\r\n\r"), []);
  assert.deepEqual(p.push("\n: comment\nevent: y\rdata: c\r\r"), [{ event: "x", data: "a\nb" }]);
  // a trailing CR may be half of a CRLF, so the event waits for the next byte
  assert.deepEqual(p.push("\n"), [{ event: "y", data: "c" }]);
});

test("an event without a blank line at the end of the stream is never dispatched", () => {
  const p = new SseParser();
  assert.deepEqual(p.push('event: final\ndata: {"x":1}\n'), []);
});

test("message is the default event name; only one leading space is removed", () => {
  const p = new SseParser();
  assert.deepEqual(p.push("data:  two\n\n"), [{ event: "message", data: " two" }]);
});

test("readEvents decodes UTF-8 split inside a character", async () => {
  const bytes = new TextEncoder().encode('event: final\ndata: {"m":"₹ 5"}\n\n');
  const cut = bytes.indexOf(0xe2) + 1; // inside the 3-byte rupee sign
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      c.enqueue(bytes.slice(0, cut));
      c.enqueue(bytes.slice(cut));
      c.close();
    },
  });
  const got = [];
  for await (const e of readEvents(body)) got.push(e);
  assert.deepEqual(got, [{ event: "final", data: '{"m":"₹ 5"}' }]);
});

test("interpretEvent: stage, unknown stage, final, error, unknown event", () => {
  assert.deepEqual(interpretEvent({ event: "stage", data: '{"stage":"verifying"}' }), { kind: "stage", stage: "verifying" });
  assert.deepEqual(interpretEvent({ event: "stage", data: '{"stage":"new_thing"}' }), { kind: "stage", stage: "unknown" });
  assert.deepEqual(interpretEvent({ event: "stage", data: "not json" }), { kind: "ignored" });
  const f = interpretEvent({ event: "final", data: JSON.stringify(FINAL) });
  assert.equal(f.kind, "final");
  assert.deepEqual(
    interpretEvent({ event: "error", data: '{"code":"gateway_busy","status":503,"detail":"busy"}' }),
    { kind: "error", code: "gateway_busy", status: 503, detail: "busy" },
  );
  assert.deepEqual(interpretEvent({ event: "ping", data: "{}" }), { kind: "ignored" });
  // a final that is not a chat response is not accepted
  assert.deepEqual(interpretEvent({ event: "final", data: '{"x":1}' }), { kind: "malformed" });
});
