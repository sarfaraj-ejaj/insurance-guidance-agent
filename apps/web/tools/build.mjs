// Build: tsc (pure JavaScript compiler, dev dependency) -> dist/*.js, plus public/* copied as is.
// No bundler, no minifier: dist/ contains only our code. Run from anywhere: node tools/build.mjs
import { spawnSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, rmSync, statSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const dist = join(root, "dist");
const tsc = createRequire(join(root, "package.json")).resolve("typescript/lib/tsc.js");

rmSync(dist, { recursive: true, force: true });
mkdirSync(dist, { recursive: true });
const r = spawnSync(process.execPath, [tsc, "-p", join(root, "tsconfig.json")], { cwd: root, stdio: "inherit" });
if (r.status !== 0) process.exit(r.status ?? 1);
if (existsSync(join(root, "public"))) cpSync(join(root, "public"), dist, { recursive: true });

function walk(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((e) => (e.isDirectory() ? walk(join(dir, e.name)) : [join(dir, e.name)]));
}
const files = walk(dist);
let jsBytes = 0;
for (const f of files) {
  if (f.endsWith(".js")) jsBytes += statSync(f).size;
  // A shipped file must not point at a third party (gate web_third_party_url_count).
  if (/\.(js|html|css)$/.test(f) && /(?:https?:)?\/\/[a-z0-9.-]+\.[a-z]{2,}/i.test(readFileSync(f, "utf8").replace(/http:\/\/www\.w3\.org\/\d+\/\w+/g, ""))) {
    console.error(`third-party URL in ${f}`);
    process.exit(1);
  }
}
console.info(`built ${files.length} files, ${jsBytes} bytes of JavaScript in dist/`);
