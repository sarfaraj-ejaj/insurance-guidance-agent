"""Trim a passage to the sentence window around its best-matching sentence.

Pure and deterministic. The result is always a verbatim substring of the stored text, cut only at
sentence boundaries. The stored passage is never modified: quote checks keep using it in full.
Never log text.
"""

import re
from dataclasses import dataclass

from guidance_domain import Passage

DEFAULT_MAX_CHARS = 700
DEFAULT_NEIGHBOURS = 1

# A sentence ends at . ! ? ; : followed by whitespace, or at a line break.
_BOUNDARY = re.compile(r"(?<=[.!?])\s+|\n+")
_WORD = re.compile(r"\w+", re.UNICODE)
_STOP = frozenset(
    {
        *("the", "and", "for", "are", "was", "were", "with", "that", "this", "from"),
        *("have", "has", "not", "you", "your", "what", "when", "which", "who", "how"),
        *("can", "does", "will", "would", "should", "could", "any", "all", "into"),
        *("than", "then", "they", "them", "its", "our", "out"),
    }
)


@dataclass(frozen=True)
class TrimmedPassage:
    passage: Passage  # the stored passage, unchanged (full text)
    text: str  # verbatim substring of ``passage.text`` for the prompt


def _terms(query: str) -> frozenset[str]:
    return frozenset(
        w
        for w in (m.group(0).lower() for m in _WORD.finditer(query))
        if len(w) >= 3 and w not in _STOP
    )


def _sentences(text: str) -> list[tuple[int, int]]:
    """Non-empty ``(start, end)`` spans of sentences, in order, without the separators."""
    spans: list[tuple[int, int]] = []
    pos = 0
    for m in _BOUNDARY.finditer(text):
        if m.start() > pos:
            spans.append((pos, m.start()))
        pos = m.end()
    if pos < len(text):
        spans.append((pos, len(text)))
    return spans


def trim_text(
    text: str,
    query: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    neighbours: int = DEFAULT_NEIGHBOURS,
) -> str:
    """Return the sentence window around the sentence that best matches ``query`` terms.

    Text up to ``max_chars`` is returned unchanged. Otherwise the best sentence (most distinct
    query terms; ties go to the earliest; no match goes to the first sentence) plus up to
    ``neighbours`` sentences on each side, dropping the farthest neighbours until it fits. A best
    sentence longer than ``max_chars`` is returned whole rather than cut.
    """
    if len(text) <= max_chars:
        return text
    spans = _sentences(text)
    if not spans:
        return text
    terms = _terms(query)

    def score(span: tuple[int, int]) -> int:
        words = {m.group(0).lower() for m in _WORD.finditer(text, span[0], span[1])}
        return len(terms & words)

    best = max(range(len(spans)), key=lambda i: (score(spans[i]), -i))
    n = max(neighbours, 0)
    while True:
        lo, hi = max(best - n, 0), min(best + n, len(spans) - 1)
        start, end = spans[lo][0], spans[hi][1]
        if end - start <= max_chars or n == 0:
            return text[start:end]
        n -= 1


def trim_passage(
    passage: Passage,
    query: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    neighbours: int = DEFAULT_NEIGHBOURS,
) -> TrimmedPassage:
    return TrimmedPassage(
        passage, trim_text(passage.text, query, max_chars=max_chars, neighbours=neighbours)
    )
