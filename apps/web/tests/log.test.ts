import assert from "node:assert/strict";
import { test } from "node:test";
import { log, setLogSink, setLogVerbose } from "../src/log.js";

test("silent unless verbose", () => {
  const lines: string[] = [];
  setLogSink((l) => lines.push(l));
  setLogVerbose(false);
  log("api_error", { status: 500 });
  assert.equal(lines.length, 0);
  setLogVerbose(true);
  log("api_error", { status: 500, code: "internal_error", requestId: "req_1", route: "/v1/documents", ms: 12 });
  assert.equal(lines.length, 1);
  assert.ok(lines[0]!.includes("req_1"));
  setLogVerbose(false);
});

test("only well-formed ids and codes get through; free text is dropped", () => {
  const lines: string[] = [];
  setLogSink((l) => lines.push(l));
  setLogVerbose(true);
  log("what is my sum insured?", {
    code: "My policy says 5 lakh",
    requestId: "req 1 secret",
    route: "/v1/chat?question=secret",
    status: 200,
  } as never);
  setLogVerbose(false);
  assert.equal(lines.length, 1);
  const out = lines[0]!;
  assert.ok(!/secret|policy|lakh|sum insured/.test(out), out);
  assert.ok(out.includes("200"));
});
