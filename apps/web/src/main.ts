// Entry point: builds the shell from the real browser objects.
import { setLogVerbose } from "./log.js";
import { createShell } from "./shell.js";

setLogVerbose(location.hostname === "localhost");

const doc = globalThis.document;
doc.querySelector(".skip")?.addEventListener("click", (e) => {
  e.preventDefault();
  doc.getElementById("main")?.focus();
});

void createShell({
  doc,
  win: globalThis.window,
  later: (fn) => void globalThis.setTimeout(fn, 0),
}).start();
