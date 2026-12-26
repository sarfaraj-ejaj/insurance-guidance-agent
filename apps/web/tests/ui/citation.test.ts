import assert from "node:assert/strict";
import { test } from "node:test";
import type { Citation } from "../../src/api/types.js";
import { h } from "../../src/ui/h.js";
import { findAll, textOf } from "../../src/ui/query.js";
import { citationCard, highlight, highlightWindow, pagePanel } from "../../src/ui/citation/index.js";

const cite = (over: Partial<Citation> = {}): Citation => ({
  id: "c1", source_type: "your_document", document_id: "doc_1", version: null, page: 3, bbox: null,
  quote: "Room rent is limited to 1% of the sum insured.", passage_id: "p1", read_by: "text_layer", ...over,
});

test("highlight: exact match splits before / match / after", () => {
  const r = highlight("Intro. Room rent is limited to 1% of the sum insured. Outro.", "Room rent is limited to 1% of the sum insured.");
  assert.deepEqual(r, { before: "Intro. ", match: "Room rent is limited to 1% of the sum insured.", after: " Outro." });
});

test("highlight: whitespace is collapsed on both sides, nothing else", () => {
  const r = highlight("A\n\n  Room   rent\tis limited.\nB", "Room rent  is\nlimited.");
  assert.ok(r);
  assert.equal(r.match, "Room rent is limited.");
});

test("highlight: no case folding, no fuzzy matching, no partial match", () => {
  assert.equal(highlight("Room rent is limited.", "room rent is limited."), null);
  assert.equal(highlight("Room rent is limited.", "Room rent is limitd."), null);
  assert.equal(highlight("Room rent is limited.", "Room rent is limited. Plus more"), null);
  assert.equal(highlight("Room rent is limited.", "Room, rent is limited."), null);
  assert.equal(highlight("Room rent", ""), null);
  assert.equal(highlight("Room rent", "   "), null);
});

test("highlight: the first match wins", () => {
  const r = highlight("x abc y abc z", "abc");
  assert.equal(r?.before, "x ");
  assert.equal(r?.after, " y abc z");
});

test("highlightWindow cuts about 300 characters each side and says so", () => {
  const long = "a".repeat(1000) + " QUOTE " + "b".repeat(1000);
  const r = highlight(long, "QUOTE");
  assert.ok(r);
  const w = highlightWindow(r, 300);
  assert.equal(w.before.length, 300);
  assert.equal(w.after.length, 300);
  assert.ok(w.cutBefore && w.cutAfter);
  const s = highlightWindow({ before: "ab", match: "m", after: "cd" }, 300);
  assert.deepEqual(s, { before: "ab", match: "m", after: "cd", cutBefore: false, cutAfter: false });
});

test("citationCard: quote in blockquote, page label, open link, no OCR note for a text layer", () => {
  const n = citationCard(cite(), { documentLabel: "Policy" });
  const bq = findAll(n, (x) => x.tag === "blockquote");
  assert.equal(bq.length, 1);
  assert.equal(textOf(bq[0]!), "Room rent is limited to 1% of the sum insured.");
  assert.ok(textOf(n).includes("Your Policy, page 3"));
  const link = findAll(n, (x) => x.tag === "a")[0]!;
  assert.equal(link.attrs?.["href"], "#/documents/doc_1");
  assert.ok(!textOf(n).includes("our reading of your scan"));
});

test("citationCard: OCR citation carries the scan note", () => {
  const n = citationCard(cite({ read_by: "ocr" }), { documentLabel: "Policy" });
  assert.ok(textOf(n).includes("our reading of your scan"));
});

test("citationCard: a quote that looks like HTML stays text", () => {
  const evil = `<img src=x onerror=alert(1)><script>alert(2)</script>`;
  const n = citationCard(cite({ quote: evil }), { documentLabel: "Policy" });
  const bq = findAll(n, (x) => x.tag === "blockquote")[0]!;
  assert.deepEqual(bq.children, [evil]);
  assert.equal(findAll(n, (x) => x.tag === "img" || x.tag === "script").length, 0);
});

test("citationCard: unsafe document id gets no link; general source has no page button", () => {
  const n = citationCard(cite({ document_id: "../x" }), { documentLabel: "Policy" });
  assert.equal(findAll(n, (x) => x.tag === "a").length, 0);
  assert.equal(findAll(n, (x) => x.tag === "button").length, 0);
  const g = citationCard(cite({ document_id: null, page: null }), { documentLabel: "Policy" });
  assert.equal(findAll(g, (x) => x.tag === "button").length, 0);
  assert.ok(!textOf(g).includes("page"));
});

test("citationCard: show-in-page button calls the handler", () => {
  let n = 0;
  const card = citationCard(cite(), { documentLabel: "Policy", onShowInPage: () => { n++; } });
  const b = findAll(card, (x) => x.tag === "button")[0]!;
  (b.on?.["click"] as (e: Event) => void)({} as Event);
  assert.equal(n, 1);
});

test("pagePanel: match is built from nodes; HTML-looking page text stays text", () => {
  const page = `x <b>bold</b> ${"<i>q</i>"} y`;
  const panel = pagePanel({ kind: "found", text: page, text_source: "text_layer", truncated: false, whole: false }, cite({ quote: "<i>q</i>" }), {});
  const marks = findAll(panel, (x) => x.tag === "mark");
  assert.equal(marks.length, 1);
  assert.ok(textOf(marks[0]!).includes("<i>q</i>"));
  assert.equal(findAll(panel, (x) => x.tag === "b" || x.tag === "i").length, 0);
  assert.ok(textOf(panel).includes("highlight starts") && textOf(panel).includes("highlight ends"));
});

test("pagePanel: no exact match marks nothing and says so", () => {
  const panel = pagePanel({ kind: "found", text: "Totally different text", text_source: "text_layer", truncated: false, whole: false }, cite(), {});
  assert.equal(findAll(panel, (x) => x.tag === "mark").length, 0);
  assert.ok(textOf(panel).includes("could not find this exact text"));
  assert.ok(!textOf(panel).includes("Totally different"));
});

test("pagePanel: OCR page shows the scan notice above the text; whole page toggle", () => {
  const long = "p".repeat(900) + " Room rent is limited to 1% of the sum insured. " + "q".repeat(900);
  const st = { kind: "found" as const, text: long, text_source: "ocr", truncated: true, whole: false };
  const part = pagePanel(st, cite(), { onToggleWhole: () => {} });
  assert.ok(textOf(part).includes("Please check it against your original"));
  assert.ok(textOf(part).includes("Show whole page"));
  assert.ok(textOf(part).length < long.length);
  const whole = pagePanel({ ...st, whole: true }, cite(), { onToggleWhole: () => {} });
  assert.ok(textOf(whole).length > long.length);
  assert.ok(textOf(whole).includes("Show less"));
});

test("pagePanel: loading and error states", () => {
  assert.ok(textOf(pagePanel({ kind: "loading" }, cite(), {})).includes("Loading"));
  const e = pagePanel({ kind: "error", error: new Error("x") }, cite(), {});
  assert.equal(findAll(e, (x) => x.attrs?.["role"] === "alert").length, 1);
  void h;
});
