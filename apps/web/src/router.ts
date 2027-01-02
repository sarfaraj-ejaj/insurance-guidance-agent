// Hash router. Routes carry opaque ids only (never a phone number, code, token, question or text).

export type Route =
  | { name: "home" }
  | { name: "login" }
  | { name: "documents" }
  | { name: "document"; id: string }
  | { name: "chat" }
  | { name: "claims" }
  | { name: "claim_new" }
  | { name: "claim"; id: string }
  | { name: "expenses" }
  | { name: "account" }
  | { name: "not_found" };

const ID = /^[A-Za-z0-9_-]{1,64}$/;

export function parseRoute(hash: string): Route {
  let h = hash.startsWith("#") ? hash.slice(1) : hash;
  const q = h.indexOf("?");
  if (q >= 0) h = h.slice(0, q); // never read anything from a query string
  const parts = h.split("/").filter((p, i) => !(i === 0 && p === ""));
  if (parts.length > 0 && parts[parts.length - 1] === "") parts.pop();
  const [a, b, ...rest] = parts;
  if (rest.length > 0) return { name: "not_found" };
  if (a === undefined) return { name: "home" };
  if (b === undefined) {
    switch (a) {
      case "login": return { name: "login" };
      case "documents": return { name: "documents" };
      case "chat": return { name: "chat" };
      case "claims": return { name: "claims" };
      case "expenses": return { name: "expenses" };
      case "account": return { name: "account" };
      default: return { name: "not_found" };
    }
  }
  if (a === "documents" && ID.test(b)) return { name: "document", id: b };
  if (a === "claims" && b === "new") return { name: "claim_new" };
  if (a === "claims" && ID.test(b)) return { name: "claim", id: b };
  return { name: "not_found" };
}

export function routeToHash(r: Route): string {
  switch (r.name) {
    case "home": return "#/";
    case "login": return "#/login";
    case "documents": return "#/documents";
    case "document": return `#/documents/${r.id}`;
    case "chat": return "#/chat";
    case "claims": return "#/claims";
    case "claim_new": return "#/claims/new";
    case "claim": return `#/claims/${r.id}`;
    case "expenses": return "#/expenses";
    case "account": return "#/account";
    case "not_found": return "#/";
  }
}

export function requiresAuth(r: Route): boolean {
  return r.name !== "home" && r.name !== "login" && r.name !== "not_found";
}

export type RouterWindow = {
  location: { hash: string };
  addEventListener(type: "hashchange", fn: () => void): void;
  removeEventListener(type: "hashchange", fn: () => void): void;
};

/** Calls `onRoute` now and on every hash change. Returns a stop function. */
export function startRouter(win: RouterWindow, onRoute: (r: Route) => void): () => void {
  const fire = (): void => onRoute(parseRoute(win.location.hash));
  win.addEventListener("hashchange", fire);
  fire();
  return () => win.removeEventListener("hashchange", fire);
}

export function navigate(win: { location: { hash: string } }, r: Route): void {
  win.location.hash = routeToHash(r);
}
