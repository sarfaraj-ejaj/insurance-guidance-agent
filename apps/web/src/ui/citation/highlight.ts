// Exact highlighter (D8). The only normalisation is collapsing runs of whitespace to one space and
// trimming the ends, on both the page text and the quote. No case folding, no fuzzy matching, no
// partial match: if the quote is not found exactly, nothing is marked.

export type Highlight = { before: string; match: string; after: string };
export type HighlightWindow = Highlight & { cutBefore: boolean; cutAfter: boolean };

export const WINDOW_RADIUS = 300;

export function collapse(s: string): string {
  return s.replace(/\s+/g, " ").trim();
}

export function highlight(pageText: string, quote: string): Highlight | null {
  const q = collapse(quote);
  if (q === "") return null;
  const text = collapse(pageText);
  const i = text.indexOf(q);
  if (i < 0) return null;
  return { before: text.slice(0, i), match: q, after: text.slice(i + q.length) };
}

/** About `radius` characters on each side of the match; says whether anything was cut. */
export function highlightWindow(r: Highlight, radius: number = WINDOW_RADIUS): HighlightWindow {
  const cutBefore = r.before.length > radius;
  const cutAfter = r.after.length > radius;
  return {
    before: cutBefore ? r.before.slice(r.before.length - radius) : r.before,
    match: r.match,
    after: cutAfter ? r.after.slice(0, radius) : r.after,
    cutBefore,
    cutAfter,
  };
}
