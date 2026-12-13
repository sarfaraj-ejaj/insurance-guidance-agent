"""Pure metric functions."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from guidance_domain import Answer, Passage
from guidance_safety import check_answer

_CITATION_CODES = {"unknown_citation", "quote_not_found", "source_type_mismatch"}
_CITATION_ID = re.compile(r"citation (\S+)")
_CLAIM_INDEX = re.compile(r"claim (\d+)")


def recall_at_k(expected: Sequence[str], retrieved: Sequence[str], k: int) -> float:
    """Fraction of expected source ids present in the first ``k`` retrieved ids."""
    if not expected:
        return 0.0
    top = set(retrieved[:k])
    return sum(1 for e in expected if e in top) / len(expected)


@dataclass(frozen=True)
class CitationStats:
    citations: int
    bad_citations: int
    claims: int
    unsupported_claims: int


def citation_stats(answer: Answer, passages: list[Passage]) -> CitationStats:
    """Check an answer against the passages that were retrieved, using ``check_answer``.

    A citation is bad if it points at a passage that was not retrieved, its quote is not
    verbatim in that passage, or its source type differs. A claim is unsupported if it has no
    citation, cites a bad or unknown citation, or trips any other answer check.
    """
    violations = check_answer(answer, passages)
    bad_ids: set[str] = set()
    bad_claims: set[int] = set()
    for v in violations:
        if v.code in _CITATION_CODES and (m := _CITATION_ID.search(v.detail)):
            bad_ids.add(m.group(1))
        elif m := _CLAIM_INDEX.search(v.detail):
            bad_claims.add(int(m.group(1)))
    unsupported = 0
    for i, claim in enumerate(answer.claims):
        if not claim.citation_ids or i in bad_claims or bad_ids & set(claim.citation_ids):
            unsupported += 1
    return CitationStats(
        citations=len(answer.citations),
        bad_citations=len(bad_ids),
        claims=len(answer.claims),
        unsupported_claims=unsupported,
    )
