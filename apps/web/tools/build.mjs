// Build: tsc (pure JavaScript compiler, dev dependency) -> dist/*.js, plus public/* copied as is.
// Two bundles: dist/ is the customer page, dist-admin/ the staff screens (served only by the library app).
// No bundler, no minifier: dist/ contains only our code. Run from anywhere: node tools/build.mjs
import { spawnSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, readdirSync, readFileSync, rmSync, statSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const tsc = createRequire(join(root, "package.json")).resolve("typescript/lib/tsc.js");

function walk(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((e) => (e.isDirectory() ? walk(join(dir, e.name)) : [join(dir, e.name)]));
}

function build(out, config, assets) {
  const dist = join(root, out);
  rmSync(dist, { recursive: true, force: true });
  mkdirSync(dist, { recursive: true });
  const r = spawnSync(process.execPath, [tsc, "-p", join(root, config)], { cwd: root, stdio: "inherit" });
  if (r.status !== 0) process.exit(r.status ?? 1);
  for (const a of assets) if (existsSync(join(root, a))) cpSync(join(root, a), a.endsWith(".css") ? join(dist, "app.css") : dist, { recursive: true });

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
  console.info(`built ${files.length} files, ${jsBytes} bytes of JavaScript in ${out}/`);
}

build("dist", "tsconfig.build.json", ["public"]);
build("dist-admin", "tsconfig.admin.json", ["public-admin", "public/app.css"]);
