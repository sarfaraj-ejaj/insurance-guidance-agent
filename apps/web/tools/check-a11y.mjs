// A small structural accessibility check over a VNode tree ({tag, attrs, children}). Not an audit and
// not axe-core: it covers the D12 structure rules that can be read from the tree.

const isEl = (n) => typeof n !== "string";
const attrs = (n) => n.attrs ?? {};
const kids = (n) => n.children ?? [];
const classes = (n) => String(attrs(n).class ?? "").split(" ");
const textOf = (n) => (isEl(n) ? kids(n).map(textOf).join("") : n);
const all = (n, out = []) => {
  if (!isEl(n)) return out;
  out.push(n);
  for (const c of kids(n)) all(c, out);
  return out;
};

/** Returns "rule: detail" strings; an empty list means the structure is fine. Takes a whole page. */
export function checkPage(root) {
  const nodes = all(root);
  const out = [];
  const add = (rule, detail) => out.push(`${rule}: ${detail}`);
  const tags = (t) => nodes.filter((n) => n.tag === t);
  const ids = new Map();
  for (const n of nodes) if (attrs(n).id !== undefined) ids.set(attrs(n).id, (ids.get(attrs(n).id) ?? 0) + 1);
  for (const [id, count] of ids) if (count > 1) add("duplicate-id", id);

  if (tags("h1").length !== 1) add("h1-count", `${tags("h1").length} h1 elements`);
  let level = 0;
  for (const n of nodes.filter((x) => /^h[1-6]$/.test(x.tag))) {
    const l = Number(n.tag[1]);
    if (l > level + 1) add("heading-order", `${n.tag} after h${level}`);
    level = l;
  }

  if (tags("main").length !== 1) add("landmark", `${tags("main").length} main elements`);
  if (tags("header").length === 0) add("landmark", "no header");
  if (tags("nav").length === 0) add("landmark", "no nav");
  if (!tags("a").some((a) => classes(a).includes("skip"))) add("landmark", "no skip link");
  for (const n of tags("nav")) if (!attrs(n)["aria-label"]) add("nav-name", "nav without aria-label");

  const labels = tags("label").filter((l) => !classes(l).includes("sr-only") && textOf(l).trim() !== "");
  for (const n of nodes) {
    const a = attrs(n);
    if (["input", "select", "textarea"].includes(n.tag) && !["hidden", "submit", "button"].includes(a.type)) {
      if (!labels.some((l) => (a.id !== undefined && attrs(l).for === a.id) || all(l).includes(n))) add("input-label", `${n.tag} ${a.id ?? a.type ?? ""} has no visible label`);
    }
    if ((n.tag === "button" || (n.tag === "a" && a.href !== undefined)) && textOf(n).trim() === "" && !a["aria-label"]) add("button-name", `${n.tag} without a name`);
    if (["img", "svg", "picture", "canvas"].includes(n.tag)) add("image", n.tag);
    if (a.tabindex !== undefined && Number(a.tabindex) > 0) add("tabindex", `${n.tag} tabindex=${a.tabindex}`);
    if (n.tag === "fieldset" && !kids(n).some((c) => isEl(c) && c.tag === "legend" && textOf(c).trim() !== "")) add("fieldset-legend", "fieldset without legend");
    if (n.tag === "progress" && !a["aria-label"] && !labels.some((l) => a.id !== undefined && attrs(l).for === a.id)) add("progress-name", "progress without a name");

    // An error box announces itself; a per-field message is tied to its control instead.
    const described = a.id !== undefined && nodes.some((m) => String(attrs(m)["aria-describedby"] ?? "").split(" ").includes(a.id));
    if (classes(n).includes("error") && a.role !== "alert") add("error-role", `${n.tag}.error without role=alert`);
    if (classes(n).includes("field-error") && a.role !== "alert" && !described) add("error-role", "field-error neither alert nor described");

    // aria-controls may name a panel that is not drawn while collapsed.
    const refs = [a["aria-describedby"], a["aria-labelledby"], n.tag === "label" ? a.for : undefined, a["aria-expanded"] === "false" ? undefined : a["aria-controls"]];
    for (const ref of refs.filter(Boolean)) for (const id of String(ref).split(" ")) if (!ids.has(id)) add("broken-ref", `${n.tag} points at missing #${id}`);
  }
  return out;
}
