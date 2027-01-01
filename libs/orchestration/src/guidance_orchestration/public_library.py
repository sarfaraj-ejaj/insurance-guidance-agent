"""Published regulation in the public chat (Slice 9, D5/D9). No private data, no model.

A library passage is recognised by its start date; everything here does nothing when the retrieved
passages hold none, so an install without published regulations behaves as before.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Protocol

from guidance_domain import Answer, Passage, SourceType, TemporalBasis
from guidance_reasoning import version_change_note
from guidance_retrieval import Filters
from guidance_safety import check_library_answer

INDIA = timezone(timedelta(hours=5, minutes=30))
BASIS_K = 20


class _Search(Protocol):
    async def search(
        self, query: str, *, filters: Filters | None = None, k: int = 5
    ) -> list[Passage]: ...


def india_today(now: datetime | None = None) -> date:
    return (now or datetime.now(INDIA)).astimezone(INDIA).date()


def is_library(p: Passage) -> bool:
    return p.source_type is SourceType.regulation and p.effective_from is not None


def _in_force(p: Passage, day: date) -> bool:
    start, end = p.effective_from, p.effective_to
    return start is not None and start <= day and (end is None or day < end)


def library_only(as_of: date, basis: TemporalBasis | None = None) -> Filters:
    return Filters(source_types=[SourceType.regulation], as_of=as_of, temporal_basis=basis)


def without_library() -> Filters:
    return Filters(source_types=[s for s in SourceType if s is not SourceType.regulation])


async def library_applies_today(retriever: _Search, query: str, today: date) -> bool:
    """Is there published regulation on this at all? Used to word a refusal, never to cite."""
    found = await retriever.search(query, filters=library_only(today), k=1)
    return any(is_library(p) for p in found)


@dataclass(frozen=True)
class Usable:
    passages: list[Passage]
    current_ids: frozenset[str]  # of documents always read as of today


async def usable_passages(
    retriever: _Search, query: str, passages: list[Passage], *, as_of: date, today: date
) -> Usable:
    """Drop library passages that cannot be cited or are not the version for ``as_of``.

    A passage outside ``as_of`` is kept only if it belongs to a ``current`` document. Unnumbered
    text (no clause) would fail the citation check, so it is not offered to the model at all.
    """
    kept = [
        p
        for p in passages
        if not is_library(p) or (p.clause_ref and p.page is not None and p.version)
    ]
    current: frozenset[str] = frozenset()
    if any(is_library(p) and not _in_force(p, as_of) for p in kept):
        found = await retriever.search(
            query, filters=library_only(today, TemporalBasis.current), k=BASIS_K
        )
        current = frozenset(p.id for p in found)
        kept = [p for p in kept if not is_library(p) or _in_force(p, as_of) or p.id in current]
    return Usable(kept, current)


@dataclass(frozen=True)
class Checked:
    answer: Answer | None  # None: every claim was dropped
    codes: list[str]
    note: str | None  # "... has changed since", already inside the answer's disclaimer


def check_answer_against_library(
    answer: Answer, usable: Usable, *, as_of: date, today: date
) -> Checked:
    """Run the library checks claim by claim, drop failing claims, add the version label."""
    library = {p.id: p for p in usable.passages if is_library(p)}
    cites = {c.id: c for c in answer.citations}
    kept, codes, notes = [], set[str](), dict[str, None]()
    for claim in answer.claims:
        cited = [cites[i] for i in claim.citation_ids]
        passages = [library[c.passage_id] for c in cited if c.passage_id in library]
        if not passages:
            kept.append(claim)
            continue
        claim_date = today if passages[0].id in usable.current_ids else as_of
        note = version_change_note(
            claim_date, passages[0].effective_from, passages[0].effective_to, today
        )
        disclaimer = f"{answer.disclaimer} {note}" if note else answer.disclaimer
        alone = answer.model_copy(
            update={"claims": [claim], "citations": cited, "disclaimer": disclaimer}
        )
        found = check_library_answer(
            alone, passages, today=today, as_of=claim_date, change_note=note
        )
        if found:
            codes.update(v.code for v in found)
            continue
        kept.append(claim)
        if note:
            notes[note] = None
    note = " ".join(notes) or None
    if not kept:
        return Checked(None, sorted(codes), None)
    used = {i for claim in kept for i in claim.citation_ids}
    result = answer.model_copy(
        update={
            "claims": kept,
            "citations": [c for c in answer.citations if c.id in used],
            "disclaimer": f"{answer.disclaimer} {note}" if note else answer.disclaimer,
        }
    )
    # Never two versions of one document in one answer (the other codes were judged above).
    whole = check_library_answer(
        result, list(library.values()), today=today, as_of=as_of, change_note=note
    )
    if any(v.code == "mixed_versions" for v in whole):
        return Checked(None, ["mixed_versions"], None)
    return Checked(result, sorted(codes), note)
