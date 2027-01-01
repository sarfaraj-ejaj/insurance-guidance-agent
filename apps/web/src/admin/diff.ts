// Compare two passage lists by clause number (ids carry the version, so they never match). A clause
// split over several passages is joined first; text without a clause number is matched by itself.
import type { PassageOut } from "./types.js";

export type Clause = { clause: string; text: string };
export type Change = { clause: string; before: string; after: string };
export type Diff = { added: Clause[]; removed: Clause[]; changed: Change[]; unchanged: number };

type Group = { clause: string; texts: string[]; marks: string };

function group(list: PassageOut[]): Map<string, Group> {
  const out = new Map<string, Group>();
  for (const p of [...list].sort((a, b) => a.position - b.position)) {
    const clause = p.clause_ref ?? "";
    const key = clause === "" ? `text:${p.text}` : `clause:${clause}`;
    const g = out.get(key) ?? { clause, texts: [], marks: "" };
    g.texts.push(p.text);
    if (!p.included) g.marks += "x";
    if (p.amendment_pending) g.marks += "a";
    out.set(key, g);
  }
  return out;
}

const textOfGroup = (g: Group): string => g.texts.join(" ").replace(/\s+/g, " ").trim();
const marked = (g: Group): string => `${[...new Set(g.marks)].sort().join("")}|${textOfGroup(g)}`;

export function diffPassages(previous: PassageOut[], current: PassageOut[]): Diff {
  const old = group(previous);
  const now = group(current);
  const out: Diff = { added: [], removed: [], changed: [], unchanged: 0 };
  for (const [key, g] of now) {
    const o = old.get(key);
    if (o === undefined) out.added.push({ clause: g.clause, text: textOfGroup(g) });
    else if (marked(o) === marked(g)) out.unchanged++;
    else out.changed.push({ clause: g.clause, before: textOfGroup(o), after: textOfGroup(g) });
  }
  for (const [key, g] of old) if (!now.has(key)) out.removed.push({ clause: g.clause, text: textOfGroup(g) });
  return out;
}
