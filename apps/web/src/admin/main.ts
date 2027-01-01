// Entry point of the staff bundle. Served only by the library app, at its own origin.
import { createClient } from "../api/client.js";
import { setLogVerbose } from "../log.js";
import { createAdmin } from "./app.js";

setLogVerbose(location.hostname === "localhost");

const doc = globalThis.document;
doc.querySelector(".skip")?.addEventListener("click", (e) => {
  e.preventDefault();
  doc.getElementById("main")?.focus();
});

const client = createClient({ prefix: "/library/", onUnauthenticated: () => app.signedOut() });
const app = createAdmin({
  doc,
  win: globalThis.window,
  later: (fn) => void globalThis.setTimeout(fn, 0),
  api: client.api,
  openFile: (path) => void globalThis.window.open(path, "_blank", "noopener"),
});
void app.start();
