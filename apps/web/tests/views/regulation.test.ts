// W9: citations from the public sources and from the regulatory library (invented regulator only).
import assert from "node:assert/strict";
import { test } from "node:test";
import type { Answer, ChatResponse, Citation, ClaimCitation } from "../../src/api/types.js";
import { S } from "../../src/strings.js";
import { findAll, textOf } from "../../src/ui/query.js";
import { citationCard } from "../../src/ui/citation/index.js";
import { responseView } from "../../src/views/chat/index.js";
import { mountClaim } from "../../src/views/claim/index.js";
import { FakeApi, flush } from "./document-helpers.js";
import { DOCS, item, kase, makeClaimCtx } from "./claim-helpers.js";

const cite = (over: Partial<Citation> = {}): Citation => ({
  id: "c1", source_type: "regulation", document_id: null, version: "v2", page: 7, bbox: null,
  quote: "An invented insurer is to reply within 15 days.", passage_id: "p1", read_by: "text_layer",
  publisher: "Fictional Insurance Authority", reference_no: "FIA/CIR/2/2025", issued_on: "2025-02-01",
  effective_from: "2025-04-01", effective_to: "2026-04-01", clause_ref: "4.2", source_url: "https://fia.invalid/c2", ...over,
});
const links = (n: ReturnType<typeof citationCard>) => findAll(n, (x) => x.tag === "a");

test("a public-info citation carries no document link and is not called the user's document", () => {
  const n = citationCard(cite({ source_type: "public_info", document_id: "claims-guide", publisher: null }), { documentLabel: "document", onShowInPage: () => {} });
  assert.equal(links(n).length, 0);
  assert.equal(findAll(n, (x) => x.tag === "button").length, 0);
  assert.ok(textOf(n).includes(S.chat.generalSource));
  assert.ok(!textOf(n).includes("Your "));
});

test("a regulation citation shows publisher, reference, version, dates, clause, page and the source as text", () => {
  const n = citationCard(cite({ document_id: "fia-circular" }), { documentLabel: "document", onShowInPage: () => {} });
  const t = textOf(n);
  for (const part of [
    "Fictional Insurance Authority", S.chat.reference("FIA/CIR/2/2025"), S.chat.version("v2"), S.chat.issuedOn("1 Feb 2025"),
    S.chat.inForceFrom("1 Apr 2025"), S.chat.inForceBefore("1 Apr 2026"), S.chat.clause("4.2"), S.chat.page(7), S.chat.sourceUrl("https://fia.invalid/c2"),
  ]) assert.ok(t.includes(part), `missing "${part}" in ${t}`);
  assert.equal(links(n).length, 0, "the source address is text, never a link");
  assert.equal(findAll(n, (x) => x.tag === "button").length, 0);
});

test("missing regulation details are left out, not invented", () => {
  const t = textOf(citationCard(cite({ reference_no: null, issued_on: null, effective_to: null, source_url: null }), { documentLabel: "document" }));
  assert.ok(t.includes(S.chat.inForceFrom("1 Apr 2025")));
  for (const absent of ["Reference", "Issued", "not including", "Source:", "null", "undefined"]) assert.ok(!t.includes(absent), absent);
});

test("a scanned regulation quote does not claim to be the user's scan", () => {
  const t = textOf(citationCard(cite({ read_by: "ocr" }), { documentLabel: "document" }));
  assert.ok(t.includes(S.chat.ocrQuoteLibrary));
  assert.ok(!t.includes(S.chat.ocrQuote));
});

const answer = (citations: Citation[]): Answer => ({
  answer_id: "a", question_id: "q", outcome: "cannot_determine", support: "partly_supported", claims: [], citations,
  missing: [], assumptions: [], next_steps: [], disclaimer: "D", generated_at: "t",
});
const res = (citations: Citation[]): ChatResponse => ({ behaviour: "answer", message: "M", disclaimer: "D", request_id: "r", answer: answer(citations) });

test("the sources heading says 'your documents' only when every source is the user's own", () => {
  const own = cite({ source_type: "user_policy", document_id: "d1" });
  const headings = (c: Citation[]) => findAll(responseView(res(c), { kindLabel: () => "policy" }), (x) => x.tag === "h3").map(textOf);
  assert.ok(headings([own]).includes(S.chat.citationsHeading));
  assert.ok(headings([cite()]).includes(S.chat.sourcesHeading));
  assert.ok(headings([own, cite({ id: "c2" })]).includes(S.chat.sourcesHeading));
});

test("a checklist item shows its regulation citation and version note", async () => {
  const citation: ClaimCitation = {
    source: "regulation", document_id: null, page: 7, quote: "Invented rule.", passage_id: "p1", version: "v2", read_by: "text_layer",
    publisher: "Fictional Insurance Authority", reference_no: "FIA/CIR/2/2025", issued_on: null, effective_from: "2025-04-01", effective_to: null, clause_ref: "4.2", source_url: null,
  };
  const api = new FakeApi()
    .on("GET /v1/private/claims/clm_1", kase({ items: [item({ basis: "regulation_says", citation, version_note: "VERSION NOTE FROM SERVER" })] }))
    .on("GET /v1/documents", DOCS);
  const c = makeClaimCtx(api);
  mountClaim(c.ctx, "clm_1");
  await flush();
  const t = textOf(c.view());
  for (const part of ["VERSION NOTE FROM SERVER", "Fictional Insurance Authority", S.chat.version("v2"), S.chat.clause("4.2"), S.chat.inForceFrom("1 Apr 2025")]) {
    assert.ok(t.includes(part), part);
  }
});
