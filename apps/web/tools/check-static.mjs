// Static gates (Slice 8 D14) over src/, public/ and the built output. Node built-ins only.
//   node tools/check-static.mjs [--json FILE]      (after a build: `npm run check:static` does both)
// Comments are ignored, string literals are not. Prints one line per gate; exit 1 on any violation.
import { existsSync, mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from "node:fs";
import { basename, dirname, extname, join, relative, sep } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { CSP, createDevServer } from "./dev-server.mjs";

export const MAX_DIST_JS_BYTES = 200_000;
export const GATES = [
  "web_unsafe_dom_sink_count", "web_storage_use_count", "web_third_party_url_count", "web_console_outside_logger_count",
  "web_forbidden_wording_count", "web_csp_violation_count", "web_contrast_violation_count",
  "web_a11y_structure_violation_count", "web_runtime_dependency_count", "web_dist_js_bytes",
];

// ---- JSON report, read by guidance_evals.web_eval ------------------------------------------------
/** `checked` is the sample size per gate: a zero measured on nothing is not a measurement. */
export const makeReport = (tool, metrics, checked) => ({ tool, metrics, checked });
export const jsonPath = (argv) => (argv.includes("--json") ? argv[argv.indexOf("--json") + 1] : undefined);
export function writeReport(path, report) {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, `${JSON.stringify(report, null, 2)}\n`);
}

/** Same pattern as FORBIDDEN_WORDING in src/strings.ts (read from the build in runStaticChecks). */
const WORDING = /\bapprov\w*|will be paid|\bpayouts?\b|\bentitled\b|\bguarantee\w*|\beligible\b|\bsettled\b|reimburs\w* (?:you|will)/i;

const SINK = /\b(?:innerHTML|outerHTML|insertAdjacentHTML|createContextualFragment|DOMParser)\b|\bdocument\s*\.\s*write(?:ln)?\b|\beval\s*\(|\bnew\s+Function\b|(?<![\w.])Function\s*\(|javascript:|\bset(?:Timeout|Interval)\s*\(\s*["'`]/g;
const STORAGE = /\b(?:localStorage|sessionStorage|indexedDB|serviceWorker|cookieStore)\b|\bcaches\s*[.[]|\bdocument\s*\.\s*cookie\b|\.cookie\s*=(?!=)/g;
const CONSOLE = /\bconsole\s*[.[]/g;
const URLS = /(?:\b(?:https?|wss?):\/\/(?!www\.w3\.org\/)[^\s"'`)<]+|(?<![:\\\w/])\/\/[a-z0-9-]+(?:\.[a-z0-9-]+)+)/gi;

const REGEX_MAY_FOLLOW = /(?:^|[(,=:[!&|?{};+\-*%<>~^]|\breturn|\btypeof|\bcase)\s*$/;

/** Splits JavaScript/TypeScript into code without comments, and the text of its string literals. */
function lex(src) {
  let out = "";
  const strings = [];
  const lineAt = (i) => src.slice(0, i).split("\n").length;
  let i = 0;
  const quoted = (q) => {
    const start = i++;
    let text = "";
    while (i < src.length && src[i] !== q) {
      if (src[i] === "\\") text += src[i++];
      else if (q === "`" && src[i] === "$" && src[i + 1] === "{") {
        out += src.slice(start, i + 2);
        i += 2;
        code("}");
        out += "}";
        i++;
        strings.push({ text, line: lineAt(start) });
        return tail(q);
      }
      text += src[i++];
    }
    i++;
    out += src.slice(start, i);
    strings.push({ text, line: lineAt(start) });
  };
  // The rest of a template literal after a ${...}.
  const tail = (q) => {
    const start = i;
    while (i < src.length && src[i] !== q) {
      if (src[i] === "$" && src[i + 1] === "{") {
        out += src.slice(start, i + 2);
        strings.push({ text: src.slice(start, i), line: lineAt(start) });
        i += 2;
        code("}");
        out += "}";
        i++;
        return tail(q);
      }
      i += src[i] === "\\" ? 2 : 1;
    }
    i++;
    out += src.slice(start, i);
    strings.push({ text: src.slice(start, i - 1), line: lineAt(start) });
  };
  const code = (until) => {
    let depth = 0;
    while (i < src.length) {
      const c = src[i];
      if (until !== null && c === until && depth === 0) return;
      if (c === "/" && src[i + 1] === "/") {
        while (i < src.length && src[i] !== "\n") i++;
      } else if (c === "/" && src[i + 1] === "*") {
        const end = src.indexOf("*/", i + 2);
        const stop = end < 0 ? src.length : end + 2;
        out += src.slice(i, stop).replace(/[^\n]/g, " ");
        i = stop;
      } else if (c === '"' || c === "'" || c === "`") quoted(c);
      else if (c === "/" && REGEX_MAY_FOLLOW.test(out.slice(-12))) {
        const start = i++;
        let cls = false;
        while (i < src.length && src[i] !== "\n" && (cls || src[i] !== "/")) {
          if (src[i] === "\\") i++;
          else if (src[i] === "[") cls = true;
          else if (src[i] === "]") cls = false;
          i++;
        }
        i++;
        out += src.slice(start, i);
      } else {
        if (c === "{") depth++;
        else if (c === "}") depth--;
        out += c;
        i++;
      }
    }
  };
  code(null);
  return { code: out, strings };
}

export const stripComments = (src) => lex(src).code;

function matches(re, text, gate, file) {
  return [...text.matchAll(re)].map((m) => ({ gate, file, line: text.slice(0, m.index).split("\n").length, match: m[0].slice(0, 60) }));
}

// The library API's own values for its second person and published state. In the staff code (src/admin
// and its build) exactly these string literals are allowed; any sentence with the word is still caught,
// and the wording staff see (src/strings/admin.ts) is not exempt.
const STAFF_WIRE_VALUES = new Set(["approve", "approved", "approver", "/approve"]);

/** Violations in one file. `path` decides the language; only src/log.* (and its build) may use console. */
export function scanFile(path, text, { isLogger = /(?:^|\/)(?:src\/)?log\.(?:ts|js)$/.test(path), wording = WORDING } = {}) {
  const ext = extname(path);
  const out = [];
  const words = (s, line) => {
    const m = wording.exec(s);
    if (m) out.push({ gate: "web_forbidden_wording_count", file: path, line, match: m[0] });
  };
  let body = text;
  if (ext === ".ts" || ext === ".js" || ext === ".mjs") {
    const lexed = lex(text);
    body = lexed.code;
    out.push(...matches(SINK, body, "web_unsafe_dom_sink_count", path));
    out.push(...matches(STORAGE, body, "web_storage_use_count", path));
    if (!isLogger) out.push(...matches(CONSOLE, body, "web_console_outside_logger_count", path));
    const staff = /(?:^|\/)admin\//.test(path);
    for (const s of lexed.strings) if (!(staff && STAFF_WIRE_VALUES.has(s.text))) words(s.text, s.line);
  } else if (ext === ".html") {
    body = text.replace(/<!--[\s\S]*?-->/g, "");
    out.push(...matches(SINK, body, "web_unsafe_dom_sink_count", path));
    out.push(...matches(/<script(?![^>]*\ssrc=)[^>]*>|<style\b|\s(?:on[a-z]+|style)\s*=/gi, body, "web_csp_violation_count", path));
    words(body, 1);
  } else if (ext === ".css") {
    body = text.replace(/\/\*[\s\S]*?\*\//g, "");
    words(body, 1);
  }
  out.push(...matches(URLS, body, "web_third_party_url_count", path));
  return out;
}

function luminance(hex) {
  const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
}
export function contrast(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

// [foreground, background, minimum]: 4.5 for text, 3 for control borders and the focus ring (D12).
const PAIRS = [
  ["fg", "bg", 4.5], ["muted", "bg", 4.5], ["accent", "bg", 4.5], ["accent-fg", "accent", 4.5], ["fg", "error-bg", 4.5],
  ["muted", "error-bg", 4.5], ["accent", "error-bg", 4.5], ["border", "bg", 3], ["focus", "bg", 3],
];

export function contrastViolations(css, file = "public/app.css") {
  const blocks = [...css.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/:root\s*\{([^}]*)\}/g)].map((m) =>
    Object.fromEntries([...m[1].matchAll(/--([a-z-]+)\s*:\s*(#[0-9a-fA-F]{6})/g)].map((v) => [v[1], v[2]])));
  const [light, dark] = [blocks[0] ?? {}, { ...blocks[0], ...blocks[1] }];
  const out = [];
  for (const [scheme, t] of [["light", light], ["dark", dark]]) {
    for (const [fg, bg, min] of PAIRS) {
      const ratio = t[fg] && t[bg] ? contrast(t[fg], t[bg]) : 0;
      if (ratio < min) out.push({ gate: "web_contrast_violation_count", file, line: 1, match: `${scheme} ${fg}/${bg} ${ratio.toFixed(2)} < ${min}` });
    }
  }
  return out;
}

const TOUCH_SELECTORS = ["button", "input", "select", "textarea", "a.button", ".nav-list a", ".check"];

/** D12: controls and nav links are at least 44 px high. */
function touchTargets(css) {
  const rules = [...css.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/([^{}]+)\{([^{}]*)\}/g)];
  return TOUCH_SELECTORS
    .filter((sel) => !rules.some((r) => r[1].split(",").some((s) => s.trim() === sel) && Number(/min-block-size:\s*(\d+)px/.exec(r[2])?.[1] ?? 0) >= 44))
    .map((sel) => ({ gate: "web_a11y_structure_violation_count", file: "public/app.css", line: 1, match: `${sel} has no 44px minimum height` }));
}

/** Asks the real dev server for a page and checks the policy it sends. */
async function cspViolations(publicDir) {
  const server = createDevServer({ distDir: publicDir });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  try {
    const res = await fetch(`http://127.0.0.1:${server.address().port}/`);
    const header = res.headers.get("content-security-policy") ?? "";
    const missing = ["default-src 'none'", "script-src 'self'", "style-src 'self'", "connect-src 'self'", "object-src 'none'", "base-uri 'none'", "frame-ancestors 'none'", "form-action 'self'"].filter((d) => !header.includes(d));
    const bad = header !== CSP || missing.length > 0 || /unsafe-|\*/.test(header);
    return bad ? [{ gate: "web_csp_violation_count", file: "tools/dev-server.mjs", line: 1, match: `CSP header: ${missing.join(", ") || "weak or absent"}` }] : [];
  } finally {
    server.close();
  }
}

const walk = (dir) => readdirSync(dir, { withFileTypes: true }).flatMap((e) => (e.isDirectory() ? walk(join(dir, e.name)) : [join(dir, e.name)]));

/** `builtDir` is compiled output of src/ (dist/ or .test-build/src); `staffDir` the staff bundle, if built
 *  apart. The size gate is the customer page's: staff files are scanned but not counted. */
export async function runStaticChecks({ root, builtDir, staffDir }) {
  const { allStrings, FORBIDDEN_WORDING } = await import(pathToFileURL(join(builtDir, "strings.js")).href);
  const violations = [];
  const rel = (f) => relative(root, f).split(sep).join("/");
  let jsBytes = 0;
  let jsFiles = 0;
  let files = 0;
  let htmlFiles = 0;
  for (const dir of [join(root, "src"), join(root, "public"), join(root, "public-admin"), builtDir, ...(staffDir ? [staffDir] : [])]) {
    for (const file of existsSync(dir) ? walk(dir) : []) {
      if (![".ts", ".js", ".mjs", ".html", ".css", ".json", ".svg"].includes(extname(file))) continue;
      const isLogger = /^log\.(ts|js)$/.test(basename(file)) && relative(dir, file) === basename(file);
      files++;
      if (file.endsWith(".html")) htmlFiles++;
      violations.push(...scanFile(rel(file), readFileSync(file, "utf8"), { isLogger, wording: FORBIDDEN_WORDING }));
      if (dir === builtDir && file.endsWith(".js") && !/^(admin\/|strings\/admin\.js$)/.test(relative(dir, file).split(sep).join("/"))) {
        jsBytes += statSync(file).size;
        jsFiles++;
      }
    }
  }
  for (const s of allStrings()) {
    const m = FORBIDDEN_WORDING.exec(s);
    if (m) violations.push({ gate: "web_forbidden_wording_count", file: "src/strings.ts", line: 1, match: m[0] });
  }
  const css = readFileSync(join(root, "public", "app.css"), "utf8");
  violations.push(...contrastViolations(css), ...touchTargets(css), ...(await cspViolations(join(root, "public"))));
  const pkg = JSON.parse(readFileSync(join(root, "package.json"), "utf8"));
  for (const name of Object.keys(pkg.dependencies ?? {})) violations.push({ gate: "web_runtime_dependency_count", file: "package.json", line: 1, match: name });
  if (jsBytes > MAX_DIST_JS_BYTES) violations.push({ gate: "web_dist_js_bytes", file: rel(builtDir), line: 1, match: `${jsBytes} bytes` });
  const checked = {
    web_unsafe_dom_sink_count: files, web_storage_use_count: files, web_third_party_url_count: files,
    web_console_outside_logger_count: files, web_forbidden_wording_count: files + allStrings().length,
    web_csp_violation_count: 1 + htmlFiles, web_contrast_violation_count: 2 * PAIRS.length,
    web_a11y_structure_violation_count: TOUCH_SELECTORS.length, web_runtime_dependency_count: 1, web_dist_js_bytes: jsFiles,
  };
  return { violations, jsBytes, checked };
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const root = fileURLToPath(new URL("..", import.meta.url));
  const dist = join(root, "dist");
  if (!existsSync(join(dist, "strings.js"))) {
    console.error("dist/ is missing: run `npm run build` first");
    process.exit(1);
  }
  const { violations, jsBytes, checked } = await runStaticChecks({ root, builtDir: dist, staffDir: join(root, "dist-admin") });
  const metrics = Object.fromEntries(GATES.map((g) => [g, g === "web_dist_js_bytes" ? jsBytes : violations.filter((v) => v.gate === g).length]));
  for (const g of GATES) console.info(g === "web_dist_js_bytes" ? `${g}=${jsBytes} (max ${MAX_DIST_JS_BYTES})` : `${g}=${metrics[g]}`);
  const out = jsonPath(process.argv);
  if (out) writeReport(out, makeReport("check-static", metrics, checked));
  for (const v of violations) console.error(`${v.gate}: ${v.file}:${v.line} ${v.match}`);
  process.exit(violations.length === 0 ? 0 : 1);
}
