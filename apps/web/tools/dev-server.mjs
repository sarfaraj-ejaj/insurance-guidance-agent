// Dev server for the web front end (Node built-ins only). One origin for page and API:
//   - serves dist/ with the security headers of Slice 8 D9 (exact CSP, no unsafe-inline);
//   - reverse-proxies by path: /v1/chat -> public app (:8000); /v1/auth, /v1/documents, /v1/private
//     -> private app (:8001). Origin, Cookie and X-Requested-With pass through unchanged, so the
//     API's CSRF check sees the browser's real Origin (http://localhost:3000). Streams are piped.
// With --admin it serves the staff bundle instead (port 3002, dist-admin/) and proxies only /library
// to the library app (LIBRARY_API, :8002), which must list this origin in
// GUIDANCE_LIBRARY_ALLOWED_ORIGINS (http://localhost:3002).
// Env: PORT (3000), HOST (127.0.0.1; use 0.0.0.0 inside a container), PUBLIC_API, PRIVATE_API, DIST.
import { createReadStream, statSync } from "node:fs";
import http from "node:http";
import { dirname, extname, join, resolve, sep } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

export const CSP = [
  "default-src 'none'",
  "script-src 'self'",
  "style-src 'self'",
  "img-src 'self'",
  "connect-src 'self'",
  "font-src 'self'",
  "form-action 'self'",
  "base-uri 'none'",
  "frame-ancestors 'none'",
  "object-src 'none'",
].join("; ");

export const SECURITY_HEADERS = Object.freeze({
  "Content-Security-Policy": CSP,
  "Referrer-Policy": "no-referrer",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Permissions-Policy": "camera=(self), geolocation=(), microphone=()",
});

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".ico": "image/x-icon",
  ".txt": "text/plain; charset=utf-8",
};

const HOP_BY_HOP = new Set(["connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade", "host"]);

/** Which API app owns a path: "public", "private", or null (not an API path). */
export function routeFor(url) {
  const path = url.split("?")[0];
  if (path === "/v1/chat") return "public";
  for (const p of ["/v1/auth", "/v1/documents", "/v1/private"]) {
    if (path === p || path.startsWith(`${p}/`)) return "private";
  }
  return null;
}

function send(res, status, body, extra = {}) {
  res.writeHead(status, { ...SECURITY_HEADERS, "Cache-Control": "no-store", ...extra });
  res.end(body);
}

function problem(res, status, code, detail) {
  send(res, status, JSON.stringify({ type: `urn:guidance:error:${code}`, title: code, status, detail, instance: "", request_id: null }), {
    "Content-Type": "application/problem+json",
  });
}

function serveStatic(req, res, distDir) {
  if (req.method !== "GET" && req.method !== "HEAD") return send(res, 405, "Method not allowed", { Allow: "GET, HEAD" });
  let path;
  try {
    path = decodeURIComponent(req.url.split("?")[0]);
  } catch {
    return send(res, 404, "Not found");
  }
  if (path.includes("\0") || path.split(/[\\/]/).includes("..")) return send(res, 404, "Not found");
  if (path.endsWith("/")) path += "index.html";
  const root = resolve(distDir);
  const file = resolve(join(root, path));
  if (!file.startsWith(root + sep)) return send(res, 404, "Not found");
  let st;
  try {
    st = statSync(file);
  } catch {
    return send(res, 404, "Not found");
  }
  if (!st.isFile()) return send(res, 404, "Not found");
  res.writeHead(200, {
    ...SECURITY_HEADERS,
    "Content-Type": MIME[extname(file)] ?? "application/octet-stream",
    "Content-Length": st.size,
    "Cache-Control": "no-cache",
  });
  if (req.method === "HEAD") return res.end();
  createReadStream(file).pipe(res);
}

function proxy(req, res, target) {
  const headers = {};
  for (const [k, v] of Object.entries(req.headers)) if (!HOP_BY_HOP.has(k)) headers[k] = v;
  const up = http.request(
    { hostname: target.hostname, port: target.port, path: req.url, method: req.method, headers },
    (upRes) => {
      const out = {};
      for (const [k, v] of Object.entries(upRes.headers)) if (!HOP_BY_HOP.has(k)) out[k] = v;
      out["x-content-type-options"] = "nosniff";
      res.writeHead(upRes.statusCode ?? 502, out);
      upRes.pipe(res);
      res.on("close", () => upRes.destroy());
    },
  );
  up.on("error", () => {
    if (res.headersSent) res.destroy();
    else problem(res, 502, "upstream_unavailable", "The service is not reachable.");
  });
  res.on("close", () => up.destroy());
  req.pipe(up);
}

export function createDevServer({ distDir, publicApi = "http://127.0.0.1:8000", privateApi = "http://127.0.0.1:8001", libraryApi }) {
  const library = libraryApi === undefined ? null : new URL(libraryApi);
  const targets = { public: new URL(publicApi), private: new URL(privateApi) };
  return http.createServer((req, res) => {
    const url = req.url ?? "/";
    if (library !== null && url.startsWith("/library/")) return proxy(req, res, library);
    if (url.startsWith("/v1/") || url === "/v1") {
      if (library !== null) return problem(res, 404, "not_found", "The requested resource was not found.");
      const which = routeFor(url);
      if (which === null) return problem(res, 404, "not_found", "The requested resource was not found.");
      return proxy(req, res, targets[which]);
    }
    serveStatic(req, res, distDir);
  });
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const here = dirname(fileURLToPath(import.meta.url));
  const admin = process.argv.includes("--admin");
  const port = Number(process.env.PORT ?? (admin ? 3002 : 3000));
  const host = process.env.HOST ?? "127.0.0.1";
  const server = createDevServer({
    distDir: process.env.DIST ?? join(here, "..", admin ? "dist-admin" : "dist"),
    publicApi: process.env.PUBLIC_API ?? "http://127.0.0.1:8000",
    privateApi: process.env.PRIVATE_API ?? "http://127.0.0.1:8001",
    ...(admin ? { libraryApi: process.env.LIBRARY_API ?? "http://127.0.0.1:8002" } : {}),
  });
  server.listen(port, host, () => console.info(`web dev server on http://${host}:${port} (open http://localhost:${port})`));
}
