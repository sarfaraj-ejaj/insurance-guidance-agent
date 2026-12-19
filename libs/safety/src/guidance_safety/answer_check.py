"""Verify a composed answer against the passages it was built from."""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from guidance_domain import Answer, Basis, Passage, SourceType

from guidance_safety.banned import find_banned

UNKNOWN_CITATION = "unknown_citation"
UNKNOWN_CLAIM_CITATION = "unknown_claim_citation"
QUOTE_NOT_FOUND = "quote_not_found"
SOURCE_TYPE_MISMATCH = "source_type_mismatch"
BANNED_CONCLUSION = "banned_conclusion"
BASIS_SOURCE_MISSING = "basis_source_missing"
# Raised by check_coverage_answer and check_claim_plan, not by check_answer.
MISSING_SCAN_NOTICE = "missing_scan_notice"

VIOLATION_CODES: tuple[str, ...] = (
    UNKNOWN_CITATION,
    UNKNOWN_CLAIM_CITATION,
    QUOTE_NOT_FOUND,
    SOURCE_TYPE_MISMATCH,
    BANNED_CONCLUSION,
    BASIS_SOURCE_MISSING,
)


@dataclass(frozen=True)
class Violation:
    code: str
    detail: str


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).casefold().strip()


def has_notice(notice: str | None, texts: Iterable[str]) -> bool:
    """True when ``notice`` appears whole in one of ``texts``; a blank notice never does."""
    wanted = _norm(notice or "")
    return bool(wanted) and any(wanted in _norm(t) for t in texts)


_NEEDS: dict[Basis, set[SourceType]] = {
    Basis.policy_says: {SourceType.user_policy, SourceType.user_schedule},
    Basis.regulation_says: {SourceType.regulation},
    Basis.based_on_documents: {
        SourceType.user_policy,
        SourceType.user_schedule,
        SourceType.user_document,
    },
}


def check_answer(answer: Answer, passages: list[Passage]) -> list[Violation]:
    by_pid = {p.id: p for p in passages}
    by_cid = {c.id: c for c in answer.citations}
    out: list[Violation] = []
    quotes: list[str] = []

    for c in answer.citations:
        passage = by_pid.get(c.passage_id) if c.passage_id else None
        if passage is None:
            out.append(Violation(UNKNOWN_CITATION, f"citation {c.id} cites unknown passage"))
            continue
        if c.source_type != passage.source_type:
            out.append(Violation(SOURCE_TYPE_MISMATCH, f"citation {c.id} source_type differs"))
        quote = _norm(c.quote)
        if not quote or quote not in _norm(passage.text):
            out.append(Violation(QUOTE_NOT_FOUND, f"citation {c.id} quote not in {passage.id}"))
        else:
            quotes.append(c.quote)

    for i, claim in enumerate(answer.claims):
        labels = find_banned(claim.text, quotes)
        if labels:
            out.append(Violation(BANNED_CONCLUSION, f"claim {i} contains {', '.join(labels)}"))
        unknown = [cid for cid in claim.citation_ids if cid not in by_cid]
        for cid in unknown:
            out.append(Violation(UNKNOWN_CLAIM_CITATION, f"claim {i} cites unknown id {cid}"))
        needed = _NEEDS.get(claim.basis)
        if needed:
            types = {
                by_pid[p].source_type
                for cid in claim.citation_ids
                if cid in by_cid and (p := by_cid[cid].passage_id) in by_pid
            }
            if not types & needed:
                out.append(
                    Violation(
                        BASIS_SOURCE_MISSING,
                        f"claim {i} basis {claim.basis.value} lacks a matching source type",
                    )
                )
    return out
