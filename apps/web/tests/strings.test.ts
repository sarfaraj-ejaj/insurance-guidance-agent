import assert from "node:assert/strict";
import { test } from "node:test";
import { S, allStrings, STAGE_LABELS, stageLabel, fieldLabel, FORBIDDEN_WORDING } from "../src/strings.js";

test("no page-owned string says or implies approval or payment", () => {
  const all = allStrings();
  assert.ok(all.length > 100, "the table should be enumerated");
  for (const s of all) assert.ok(!FORBIDDEN_WORDING.test(s), `forbidden wording in: ${s}`);
});

test("the wording gate can fail", () => {
  for (const bad of ["Approved", "Your claim will be paid", "payout", "You are entitled", "guaranteed", "eligible", "settled", "reimbursed you"]) {
    assert.ok(FORBIDDEN_WORDING.test(bad), bad);
  }
});

test("stage table has one fixed label per stage and a generic fallback", () => {
  assert.deepEqual(Object.keys(STAGE_LABELS).sort(), ["analysing", "classifying", "composing", "retrieving", "verifying"]);
  assert.equal(stageLabel("classifying"), "Understanding your question");
  assert.equal(stageLabel("verifying"), "Checking the answer against your own text");
  assert.equal(stageLabel("unknown"), S.chat.stageUnknown);
  assert.equal(stageLabel("<b>x</b>"), S.chat.stageUnknown);
});

test("field labels: fixed map, humanised fallback", () => {
  assert.equal(fieldLabel("sum_insured"), "Sum insured");
  assert.equal(fieldLabel("some_new_field"), "Some new field");
});

test("counts use functions, no hand-made plurals", () => {
  assert.equal(S.claim.stepOf(2, 5), "Step 2 of 5");
  assert.ok(S.claim.newerDocuments(1).includes("1"));
  assert.notEqual(S.claim.newerDocuments(1), S.claim.newerDocuments(2));
});

test("every string is non-empty and has no leading or trailing space", () => {
  for (const s of allStrings()) {
    assert.ok(s.length > 0);
    assert.equal(s, s.trim());
  }
});
