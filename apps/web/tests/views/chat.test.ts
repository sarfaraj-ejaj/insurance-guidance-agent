import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError } from "../../src/api/errors.js";
import type { Answer, ChatResponse, Citation, DocumentSummary } from "../../src/api/types.js";
import { S } from "../../src/strings.js";
import { h, type DomDocument, type DomNode } from "../../src/ui/h.js";
import { findAll, textOf } from "../../src/ui/query.js";
import { mountPrivateChat, mountPublicChat, responseView, type ChatDeps, type Timers } from "../../src/views/chat/index.js";

// ---- a tiny fake DOM ------------------------------------------------------------------------
class FakeNode {
  children: FakeNode[] = [];
  attrs = new Map<string, string>();
  listeners = new Map<string, (e: unknown) => void>();
  text: string | null = null;
  focused = false;
  tag: string;
  constructor(tag: string) { this.tag = tag; }
  setAttribute(k: string, v: string): void { this.attrs.set(k, v); }
  append(...n: FakeNode[]): void { this.children.push(...n); }
  replaceChildren(...n: FakeNode[]): void { this.children = n; }
  addEventListener(t: string, fn: (e: unknown) => void): void { this.listeners.set(t, fn); }
  focus(): void { this.focused = true; }
}
const doc: DomDocument = {
  createElement: (t) => new FakeNode(t) as never,
  createTextNode: (s) => { const n = new FakeNode("#text"); n.text = s; return n as never; },
};
const walk = (n: FakeNode, out: FakeNode[] = []): FakeNode[] => { out.push(n); for (const c of n.children) walk(c, out); return out; };
const all = (root: FakeNode, tag: string) => walk(root).filter((n) => n.tag === tag);
const textIn = (n: FakeNode): string => (n.text !== null ? n.text : n.children.map(textIn).join(" "));
const fire = (n: FakeNode, type: string, ev: Record<string, unknown> = {}) => n.listeners.get(type)?.({ preventDefault() {}, ...ev });
const tick = () => new Promise((r) => setTimeout(r, 0));

function fakeTimers() {
  const fns: (() => void)[] = [];
  const timers: Timers = { set: (fn) => { fns.push(fn); return fns.length; }, clear: () => {} };
  return { timers, fire: () => fns.splice(0).forEach((f) => f()) };
}

const answer = (citations: Citation[]): Answer => ({
  answer_id: "a", question_id: "q", outcome: "stated", support: "supported", claims: [], citations,
  missing: ["Waiting period"], assumptions: [], next_steps: ["Ask your insurer"], disclaimer: "SERVER DISCLAIMER", generated_at: "t",
});
const cite = (over: Partial<Citation> = {}): Citation => ({
  id: "c1", source_type: "your_document", document_id: "doc_1", version: null, page: 2, bbox: null,
  quote: "Room rent is limited.", passage_id: null, read_by: "text_layer", ...over,
});
const response = (over: Record<string, unknown> = {}): ChatResponse & Record<string, unknown> => ({
  behaviour: "answer", answer: answer([cite()]), message: "SERVER MESSAGE", disclaimer: "SERVER DISCLAIMER", request_id: "req_1", ...over,
});
const DOCS: DocumentSummary[] = [{ id: "doc_1", kind: "policy", status: "ready", created_at: "2026-01-05T00:00:00Z" }, { id: "doc_2", kind: "bill", status: "processing", created_at: "2026-01-06T00:00:00Z" }];

function deps(over: Partial<ChatDeps> = {}): ChatDeps {
  return {
    chatStream: async () => response(),
    publicChat: async () => response({ answer: null }),
    listDocuments: async () => DOCS,
    getPage: async () => ({ page: 2, text: "Intro. Room rent is limited. Outro.", text_source: "text_layer", quality: "good" }),
    doc,
    ...over,
  };
}
const mountP = (d: ChatDeps) => { const root = new FakeNode("root"); const dispose = mountPrivateChat(root as unknown as DomNode, d); return { root, dispose }; };
async function submit(root: FakeNode, q: string): Promise<void> {
  fire(all(root, "textarea")[0]!, "input", { target: { value: q } });
  fire(all(root, "form")[0]!, "submit");
  await tick();
}

// ---- responseView -----------------------------------------------------------------------------
test("responseView shows message, disclaimer and notices verbatim; no HTML parsing", () => {
  const evil = "<script>alert(1)</script><b>x</b>";
  const v = responseView(response({ message: evil, disclaimer: evil, notices: [evil], answer: answer([cite({ quote: evil })]) }), { kindLabel: () => "Policy" });
  const t = textOf(v);
  assert.ok(t.includes(evil));
  assert.equal(findAll(v, (n) => n.tag === "script" || n.tag === "b").length, 0);
});

test("responseView: disclaimer fallback and scan fallback line when missing", () => {
  const v = responseView(response({ disclaimer: "", answer: answer([cite({ read_by: "ocr" })]) }), { kindLabel: () => "Policy" });
  assert.ok(textOf(v).includes(S.common.guidanceOnly));
  assert.ok(textOf(v).includes(S.chat.scanNoticeFallback));
});

test("responseView: server scan notice shown verbatim, fallback not added", () => {
  const notice = "Part of this was read from your scan. Check it.";
  const v = responseView(response({ notices: [notice], scan_notice: true }), { kindLabel: () => "Policy" });
  assert.ok(textOf(v).includes(notice));
  assert.ok(!textOf(v).includes(S.chat.scanNoticeFallback));
});

test("responseView: disclaimer shown for abstain with no answer; no scan line without a scan", () => {
  const v = responseView({ behaviour: "abstain", answer: null, message: "Cannot say.", disclaimer: "D", request_id: "r" }, { kindLabel: () => "Policy" });
  assert.ok(textOf(v).includes("D") && textOf(v).includes("Cannot say."));
  assert.ok(!textOf(v).includes(S.chat.scanNoticeFallback));
});

test("responseView: one heading level 2 is the focus target; subsections are h3", () => {
  const v = responseView(response(), { kindLabel: () => "Policy", focusRef: () => {} });
  const h2 = findAll(v, (n) => n.tag === "h2");
  assert.equal(h2.length, 1);
  assert.equal(h2[0]!.attrs?.["tabindex"], "-1");
  assert.ok(findAll(v, (n) => n.tag === "h3").length >= 2);
  void h;
});

// ---- private flow -----------------------------------------------------------------------------
test("private: streams stage labels into a polite live region, then shows the answer and focuses it", async () => {
  let resolve!: (r: ChatResponse) => void;
  let onStage!: (s: never) => void;
  const d = deps({ chatStream: (_b, st) => { onStage = st as never; return new Promise((r) => { resolve = r; }); } });
  const { root } = mountP(d);
  await submit(root, "What is room rent?");
  const live = walk(root).find((n) => n.attrs.get("aria-live") === "polite")!;
  assert.equal(textIn(live).trim(), S.chat.stageStarting);
  onStage("verifying" as never);
  assert.ok(textIn(walk(root).find((n) => n.attrs.get("aria-live") === "polite")!).includes(S.chat.stages.verifying));
  onStage("<b>weird</b>" as never);
  assert.ok(textIn(walk(root).find((n) => n.attrs.get("aria-live") === "polite")!).includes(S.chat.stageUnknown));
  resolve(response());
  await tick();
  const t = textIn(root);
  assert.ok(t.includes("SERVER MESSAGE") && t.includes("SERVER DISCLAIMER"));
  const h2 = all(root, "h2")[0]!;
  assert.equal(h2.focused, true);
  assert.equal(textIn(walk(root).find((n) => n.attrs.get("aria-live") === "polite")!).trim(), "");
});

test("private: only ready documents are offered; chosen ids are sent; max 10", async () => {
  let body: unknown;
  const many: DocumentSummary[] = Array.from({ length: 12 }, (_, i) => ({ id: `d${i}`, kind: "policy", status: "ready", created_at: "2026-01-05T00:00:00Z" }));
  const { root } = mountP(deps({ listDocuments: async () => [...many, DOCS[1]!], chatStream: async (b) => { body = b; return response(); } }));
  await tick();
  let boxes = all(root, "input");
  assert.equal(boxes.length, 12);
  for (let i = 0; i < 10; i++) { fire(all(root, "input")[i]!, "change", { target: { checked: true } }); }
  boxes = all(root, "input");
  assert.ok(boxes[10]!.attrs.has("disabled") && boxes[11]!.attrs.has("disabled"));
  assert.ok(!boxes[0]!.attrs.has("disabled"));
  await submit(root, "q");
  assert.deepEqual((body as { document_ids: string[] }).document_ids.length, 10);
});

test("private: a question with only spaces is not sent", async () => {
  let called = 0;
  const { root } = mountP(deps({ chatStream: async () => { called++; return response(); } }));
  await submit(root, "   ");
  assert.equal(called, 0);
});

test("errors: 503 busy shows server text, Retry-After and a manual retry; question stays", async () => {
  let n = 0;
  const d = deps({ chatStream: async () => { n++; if (n === 1) throw new ApiError(503, "gateway_busy", "The service is busy.", "req_b", 7); return response(); } });
  const { root } = mountP(d);
  await submit(root, "my question");
  const alert = all(root, "div").find((x) => x.attrs.get("role") === "alert")!;
  assert.ok(textIn(alert).includes("The service is busy."));
  assert.ok(textIn(alert).includes(S.errors.retryIn(7)));
  assert.equal(alert.focused, true);
  assert.equal(textIn(all(root, "textarea")[0]!), "my question");
  const retry = all(alert, "button")[0]!;
  fire(retry, "click");
  await tick();
  assert.ok(textIn(root).includes("SERVER MESSAGE"));
  assert.equal(n, 2);
});

test("errors: 504 timeout, stream cut and offline map to the error box; nothing partial", async () => {
  for (const [e, expect] of [
    [new ApiError(504, "request_timeout", "Took too long.", "req_t"), "Took too long."],
    [new ApiError(0, "stream_interrupted", "", null), S.errors.interrupted],
    [new ApiError(0, "offline", "", null), S.errors.offline],
  ] as const) {
    const { root } = mountP(deps({ chatStream: async (_b, st) => { st("analysing"); throw e; } }));
    await submit(root, "q");
    const alert = all(root, "div").find((x) => x.attrs.get("role") === "alert")!;
    assert.ok(textIn(alert).includes(expect));
    assert.equal(all(root, "h2").length, 0);
  }
});

test("long wait: the minute note appears after the timer fires", async () => {
  const t = fakeTimers();
  const { root } = mountP(deps({ timers: t.timers, chatStream: () => new Promise(() => {}) }));
  await submit(root, "q");
  assert.ok(!textIn(root).includes(S.chat.longWait));
  t.fire();
  assert.ok(textIn(root).includes(S.chat.longWait));
});

test("route change (dispose) aborts the request and draws nothing afterwards", async () => {
  let signal!: AbortSignal;
  let resolve!: (r: ChatResponse) => void;
  const { root, dispose } = mountP(deps({ chatStream: (_b, _s, sig) => { signal = sig; return new Promise((r) => { resolve = r; }); } }));
  await submit(root, "q");
  dispose();
  assert.equal(signal.aborted, true);
  resolve(response());
  await tick();
  assert.ok(!textIn(root).includes("SERVER MESSAGE"));
});

test("the Stop button aborts and returns to the form", async () => {
  let signal!: AbortSignal;
  const { root } = mountP(deps({ chatStream: (_b, _s, sig) => { signal = sig; return new Promise(() => {}); } }));
  await submit(root, "q");
  const stop = all(root, "button").find((b) => textIn(b) === S.chat.cancelAsk)!;
  fire(stop, "click");
  assert.equal(signal.aborted, true);
  assert.ok(all(root, "button").some((b) => textIn(b) === S.chat.ask));
});

// ---- citations in the flow --------------------------------------------------------------------
test("citation: show in page text marks the exact quote; label uses the document kind", async () => {
  const { root } = mountP(deps());
  await tick();
  await submit(root, "q");
  assert.ok(textIn(root).includes("Your Policy, page 2"));
  const show = all(root, "button").find((b) => textIn(b) === S.chat.showInPage)!;
  fire(show, "click");
  await tick();
  const marks = all(root, "mark");
  assert.equal(marks.length, 1);
  assert.ok(textIn(marks[0]!).includes("Room rent is limited."));
});

test("citation: HTML-looking page text and quote stay text; no match marks nothing", async () => {
  const evil = "<img src=x onerror=alert(1)>";
  const d = deps({
    chatStream: async () => response({ answer: answer([cite({ quote: evil })]) }),
    getPage: async () => ({ page: 2, text: `before ${evil} after`, text_source: "text_layer", quality: "good" }),
  });
  const { root } = mountP(d);
  await submit(root, "q");
  fire(all(root, "button").find((b) => textIn(b) === S.chat.showInPage)!, "click");
  await tick();
  assert.equal(all(root, "mark").length, 1);
  assert.equal(walk(root).filter((n) => n.tag === "img").length, 0);

  const d2 = deps({ getPage: async () => ({ page: 2, text: "nothing alike", text_source: "text_layer", quality: "good" }) });
  const m2 = mountP(d2);
  await submit(m2.root, "q");
  fire(all(m2.root, "button").find((b) => textIn(b) === S.chat.showInPage)!, "click");
  await tick();
  assert.equal(all(m2.root, "mark").length, 0);
  assert.ok(textIn(m2.root).includes(S.chat.notFoundAgain));
});

test("citation: page fetch failure shows the error box inside the card", async () => {
  const { root } = mountP(deps({ getPage: async () => { throw new ApiError(404, "not_found", "", "req_n"); } }));
  await submit(root, "q");
  fire(all(root, "button").find((b) => textIn(b) === S.chat.showInPage)!, "click");
  await tick();
  assert.ok(textIn(root).includes(S.errors.notFound));
});

// ---- public flow ------------------------------------------------------------------------------
test("public: asks via publicChat, shows message and disclaimer, offers sign-in", async () => {
  let asked = "";
  const root = new FakeNode("root");
  mountPublicChat(root as unknown as DomNode, deps({ publicChat: async (q) => { asked = q; return { behaviour: "answer", answer: null, message: "PUB", disclaimer: "PUBD", request_id: "r" }; } }));
  assert.ok(textIn(root).includes(S.home.signInPrompt));
  assert.equal(all(root, "input").length, 0);
  await submit(root, "hello");
  assert.equal(asked, "hello");
  assert.ok(textIn(root).includes("PUB") && textIn(root).includes("PUBD"));
});

test("public: a 504 shows the error box", async () => {
  const root = new FakeNode("root");
  mountPublicChat(root as unknown as DomNode, deps({ publicChat: async () => { throw new ApiError(504, "request_timeout", "Slow.", "r"); } }));
  await submit(root, "hello");
  assert.ok(textIn(root).includes("Slow."));
});
