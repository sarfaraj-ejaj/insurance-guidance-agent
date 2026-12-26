// E8: the check tools report their gates as counts with sample sizes, and each view-measured gate can fail.
// The broken variants tamper with the rendered page or the recorded request; src/ is never edited.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { El, textOf, walk } from "../a11y/fake-dom.mjs";
import { makeReport, runStaticChecks } from "../../tools/check-static.mjs";
import { measureViews, VIEW_GATES } from "../../tools/check-views.mjs";

const root = fileURLToPath(new URL("../..", import.meta.url));
const builtDir = join(root, ".test-build", "src");
const run = (tamper) => measureViews({ builtDir, tamper });
const base = await run();

const elements = (body) => walk(body);
const byClass = (body, name) => elements(body).filter((e) => String(e.attrs.class ?? "").split(" ").includes(name));
const remove = (body, name) => {
  for (const e of elements(body)) e.children = e.children.filter((c) => typeof c === "string" || !String(c.attrs.class ?? "").split(" ").includes(name));
};
const el = (tag, cls, text) => {
  const e = new El(tag);
  if (cls) e.setAttribute("class", cls);
  e.append(text);
  return e;
};
const only = (scenario, gate) => (name, body) => {
  if (name === scenario) gate(body);
};
/** The broken variant raises `gate` above zero. */
const fails = async (gate, tamper) => {
  const r = await run(tamper);
  assert.ok(r.metrics[gate] > 0, `${gate} stayed at ${r.metrics[gate]}`);
};

test("the real screens measure zero on every view gate, each from at least one case", () => {
  assert.deepEqual(base.violations, []);
  for (const gate of VIEW_GATES) {
    assert.equal(base.metrics[gate], 0, gate);
    assert.ok(base.checked[gate] > 0, `${gate} was not checked on anything`);
  }
});

test("broken variant: an answer page that drops the disclaimer", async () => {
  await fails("web_disclaimer_missing_count", { tree: only("chat answer", (b) => remove(b, "disclaimer")) });
});

test("broken variant: a claim page that drops the disclaimer", async () => {
  await fails("web_disclaimer_missing_count", { tree: only("claim ready", (b) => remove(b, "disclaimer")) });
});

test("broken variant: a scan answer without the scan notice", async () => {
  await fails("web_scan_notice_missing_count", { tree: only("chat scan answer", (b) => remove(b, "notices")) });
});

test("broken variant: an OCR field rendered as confirmed", async () => {
  await fails("web_ocr_shown_as_final_count", {
    tree: only("document fields", (b) => {
      const card = elements(b).find((e) => e.attrs.id === "field-policy_number");
      card.append(el("p", "badge badge-confirmed", "You confirmed"));
    }),
  });
});

test("broken variant: a field with the wrong badge", async () => {
  await fails("web_provenance_label_wrong_count", {
    tree: only("document fields", (b) => {
      byClass(b, "badge-rejected")[0].children = ["Read from your document's text"];
    }),
  });
});

test("broken variant: a stream that renders text before final", async () => {
  await fails("web_partial_answer_shown_count", { tree: only("chat cut mid final", (b) => b.append(el("p", "", "Fixture message."))) });
});

test("broken variant: a non-GET without the CSRF header, or with X-Client", async () => {
  await fails("web_csrf_header_missing_count", { request: (r) => r.headers.delete("x-requested-with") });
  await fails("web_csrf_header_missing_count", { request: (r) => r.headers.set("x-client", "native") });
});

test("broken variant: the question in a request URL", async () => {
  await fails("web_token_or_text_in_url_count", { request: (r) => (r.url += "?q=Fixture%20question") });
});

test("broken variant: a green Approved badge and an unlabelled input", async () => {
  await fails("web_forbidden_wording_count", { tree: only("claim ready", (b) => b.append(el("span", "badge-success", "Approved"))) });
  await fails("web_a11y_structure_violation_count", { tree: only("chat idle", (b) => b.append(el("input", "", ""))) });
});

test("a report drops nothing: metrics and sample sizes", () => {
  const r = makeReport("x", { a: 0 }, { a: 3 });
  assert.deepEqual(r, { tool: "x", metrics: { a: 0 }, checked: { a: 3 } });
  assert.ok(textOf(el("p", "", "t")) === "t");
});

test("--json writes a report from each node check tool", () => {
  const dir = mkdtempSync(join(tmpdir(), "web-gates-"));
  try {
    const build = spawnSync(process.execPath, ["tools/build.mjs"], { cwd: root });
    assert.equal(build.status, 0);
    for (const [tool, gate] of [["check-static", "web_dist_js_bytes"], ["check-contract", "web_contract_mismatch_count"], ["check-views", "web_disclaimer_missing_count"]]) {
      const out = join(dir, "nested", `${tool}.json`);
      const p = spawnSync(process.execPath, [`tools/${tool}.mjs`, "--json", out], { cwd: root, encoding: "utf8" });
      assert.equal(p.status, 0, `${tool}: ${p.stderr}`);
      const report = JSON.parse(readFileSync(out, "utf8"));
      assert.equal(report.tool, tool);
      assert.equal(typeof report.metrics[gate], "number");
      assert.ok(report.checked[gate] > 0);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("broken variant: a runtime dependency, an oversized bundle and a small touch target", async () => {
  const dir = mkdtempSync(join(tmpdir(), "web-gates-static-"));
  try {
    const built = join(dir, "built");
    for (const d of ["src", "built"]) mkdirSync(join(dir, d));
    cpSync(join(root, "public"), join(dir, "public"), { recursive: true });
    const css = join(dir, "public", "app.css");
    writeFileSync(css, readFileSync(css, "utf8").replace(/min-block-size:\s*\d+px/g, "min-block-size: 20px"));
    writeFileSync(join(dir, "package.json"), JSON.stringify({ type: "module", dependencies: { leftpad: "1.0.0" } }));
    writeFileSync(join(built, "strings.js"), "export const allStrings = () => [];\nexport const FORBIDDEN_WORDING = /approved/i;\n");
    writeFileSync(join(built, "big.js"), "//" + "x".repeat(200_001));
    const found = new Set((await runStaticChecks({ root: dir, builtDir: built })).violations.map((v) => v.gate));
    for (const gate of ["web_runtime_dependency_count", "web_dist_js_bytes", "web_a11y_structure_violation_count"]) assert.ok(found.has(gate), gate);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
