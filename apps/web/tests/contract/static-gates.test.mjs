// Static gates (D14): the real sources must be clean, and each gate must be shown able to fail.
import assert from "node:assert/strict";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { contrastViolations, runStaticChecks, scanFile, stripComments } from "../../tools/check-static.mjs";

const root = fileURLToPath(new URL("../..", import.meta.url));
const gatesOf = (path, text) => [...new Set(scanFile(path, text).map((v) => v.gate))];

test("the real src/, public/ and built output pass every static gate", async () => {
  // .test-build/src is the compiler's output of src/ (npm test builds it); dist/ is checked by `npm run check:static`.
  const r = await runStaticChecks({ root, builtDir: join(root, ".test-build", "src") });
  assert.deepEqual(r.violations, []);
});

test("broken variants: each DOM sink is caught", () => {
  for (const bad of [
    "el.innerHTML = x", "el.outerHTML = x", 'el.insertAdjacentHTML("beforeend", x)', "document.write(x)",
    "eval(x)", 'new Function("a")', 'el["innerHTML"] = x', 'a.href = "javascript:void 0"', 'setTimeout("go()", 1)',
  ]) assert.deepEqual(gatesOf("src/a.ts", bad), ["web_unsafe_dom_sink_count"], bad);
});

test("broken variants: storage, cookie writes, console, URLs, wording", () => {
  for (const bad of ["localStorage.setItem('a', b)", "sessionStorage.a", "indexedDB.open('x')", "caches.open('x')", "navigator.serviceWorker.register(u)", "document.cookie = c", "doc.cookie = c"]) {
    assert.deepEqual(gatesOf("src/a.ts", bad), ["web_storage_use_count"], bad);
  }
  assert.deepEqual(gatesOf("src/a.ts", "console.log(1)"), ["web_console_outside_logger_count"]);
  assert.deepEqual(gatesOf("src/log.ts", "console.info(line)"), []);
  assert.deepEqual(gatesOf("src/a.ts", 'fetch("https://evil.example.com/x")'), ["web_third_party_url_count"]);
  assert.deepEqual(gatesOf("public/index.html", '<script src="//cdn.example.com/a.js"></script>'), ["web_third_party_url_count"]);
  assert.deepEqual(gatesOf("public/app.css", "@import url(https://fonts.example.com/a.css);"), ["web_third_party_url_count"]);
  assert.deepEqual(gatesOf("public/index.html", "<script>alert(1)</script>"), ["web_csp_violation_count"]);
  assert.deepEqual(gatesOf("public/index.html", '<p style="color:red" onclick="x()">a</p>'), ["web_csp_violation_count"]);
  for (const s of ['const a = "Your claim is approved";', "const a = `You will be paid ${n}`;", "const a = 'Payout soon';"]) {
    assert.deepEqual(gatesOf("src/views/x.ts", s), ["web_forbidden_wording_count"], s);
  }
  assert.deepEqual(gatesOf("public/index.html", "<p>You are eligible</p>"), ["web_forbidden_wording_count"]);
});

test("comments do not count, strings containing // survive comment stripping", () => {
  assert.deepEqual(gatesOf("src/a.ts", "// innerHTML, eval(x), console.log, approved\n/* localStorage */\nconst r = /\\/\\/x['\"]/;\n"), []);
  assert.ok(stripComments('const u = "http://x"; // gone').includes('"http://x"'));
  assert.ok(!stripComments('const u = 1; // gone').includes("gone"));
});

test("broken variant: low contrast tokens are caught in either colour scheme", () => {
  const css = (light, dark) => `:root { --bg: #ffffff; --fg: ${light}; --muted: #4a4a4a; --border: #767676; --accent: #0b4f9c; --accent-fg: #ffffff; --error-bg: #fdecea; --focus: #0b4f9c; }
  @media (prefers-color-scheme: dark) { :root { --bg: #121212; --fg: ${dark}; --muted: #c4c4c4; --border: #8c8c8c; --accent: #8ab8f0; --accent-fg: #101010; --error-bg: #3b1f1c; --focus: #8ab8f0; } }`;
  assert.deepEqual(contrastViolations(css("#1a1a1a", "#f1f1f1")), []);
  assert.ok(contrastViolations(css("#bbbbbb", "#f1f1f1")).some((v) => v.match.startsWith("light")));
  assert.ok(contrastViolations(css("#1a1a1a", "#333333")).some((v) => v.match.startsWith("dark")));
});

test("staff code may name the API's values, and nothing else may", () => {
  for (const ok of ['const s = "approved";', 'const r = "approver";', "const p = `${path}/approve`;"]) {
    assert.deepEqual(gatesOf("src/admin/a.ts", ok), [], ok);
    assert.deepEqual(gatesOf("src/views/a.ts", ok), ["web_forbidden_wording_count"], ok);
  }
  assert.deepEqual(gatesOf("src/admin/a.ts", 'const s = "Your claim is approved";'), ["web_forbidden_wording_count"]);
  assert.deepEqual(gatesOf("src/strings/admin.ts", 'const s = "approved";'), ["web_forbidden_wording_count"]);
});
