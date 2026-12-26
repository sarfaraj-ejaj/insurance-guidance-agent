// The smoke test never claims a pass it did not run.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const smoke = fileURLToPath(new URL("../../tools/smoke.mjs", import.meta.url));
const run = (args) => {
  const env = { ...process.env };
  for (const k of Object.keys(env)) if (k.startsWith("SMOKE_")) delete env[k];
  return spawnSync(process.execPath, [smoke, ...args], { env, encoding: "utf8", timeout: 60_000 });
};
const skipped = (r) => {
  assert.equal(r.status, 0, r.stderr);
  assert.match(r.stdout, /^skipped: /m);
  assert.ok(!/passed/i.test(r.stdout), r.stdout);
};

test("no servers given: skipped with a reason", () => skipped(run([])));
test("fixture server not reachable: skipped", () => skipped(run(["--app", "http://localhost:1", "--control", "http://127.0.0.1:1"])));
test("a non-local app is refused as skipped (the smoke signs in and uploads)", () => skipped(run(["--app", "https://example.com", "--control", "http://127.0.0.1:1"])));
