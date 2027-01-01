"""Published regulation in the claim checklist (Slice 9, D5/D9): escalation routes only.

No model call, no due date, no amount. Nothing here sees a user id or a user document: the queries
are the catalogue's fixed ones. Never log passages or dates.
"""

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from guidance_core import get_logger
from guidance_domain import (
    Basis,
    ChecklistItem,
    ClaimType,
    ItemCategory,
    Passage,
    SourceType,
    TemporalBasis,
)
from guidance_reasoning import (
    ClaimDates,
    RegulationHit,
    RenderedItem,
    as_of_for,
    regulation_items,
    render,
    topics_for,
    version_change_note,
)
from guidance_reasoning.claim_catalogue import Topic, has_stem, normalize_text
from guidance_retrieval import Filters
from guidance_safety import ClaimTextItem, check_claim_plan, check_library_items

log = get_logger("guidance_orchestration")

REGULATION_K = 3
MAX_QUOTE_CHARS = 400
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


class RegulationRetriever(Protocol):
    """``guidance_retrieval.Retriever`` built with a regulation index."""

    async def search(
        self, query: str, *, filters: Filters | None = None, k: int = 5
    ) -> list[Passage]: ...


class RegulationReader(Protocol):
    """``guidance_db.regulation_store.PgRegulationStore``."""

    async def get(self, passage_id: str, version_id: str) -> Passage | None: ...

    async def withdrawn_versions(self, version_ids: Sequence[str]) -> set[str]: ...


@dataclass(frozen=True)
class LibraryItems:
    items: list[ChecklistItem] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


def as_text_item(r: RenderedItem) -> ClaimTextItem:
    """For the wording check: the version label is checked like any other computed text."""
    return ClaimTextItem(
        item_code=r.item_code,
        label=r.label,
        detail=r.detail,
        computed=[t for t in (r.due_note, r.version_note) if t],
        quotes=[r.quote] if r.quote else [],
    )


def _quote(passage: Passage, topic: Topic) -> str:
    """Whole sentences, verbatim, from the first one that names the topic; "" if none does."""
    sentences = _SENTENCE_END.split(" ".join(passage.text.split()))
    out = ""
    for sentence in sentences:
        if not out and not has_stem(normalize_text(sentence), topic.stems):
            continue
        if len(out) + len(sentence) + 1 > MAX_QUOTE_CHARS:
            break
        out = f"{out} {sentence}".strip()
    return out


async def _search(
    retriever: RegulationRetriever,
    topic: Topic,
    basis: TemporalBasis,
    as_of: date,
) -> list[RegulationHit]:
    filters = Filters(source_types=[SourceType.regulation], as_of=as_of, temporal_basis=basis)
    hits: list[RegulationHit] = []
    for query in topic.queries:
        for p in await retriever.search(query, filters=filters, k=REGULATION_K):
            quote = _quote(p, topic)
            if p.effective_from is None or not p.clause_ref or p.page is None or not quote:
                continue  # not citable
            hits.append(
                RegulationHit(topic_code=topic.code, passage=p, quote=quote, temporal_basis=basis)
            )
    return hits


async def _hits(
    retriever: RegulationRetriever, claim_type: ClaimType, dates: ClaimDates, today: date
) -> list[RegulationHit]:
    hits: list[RegulationHit] = []
    for topic in topics_for(claim_type):
        if topic.category is not ItemCategory.escalation:
            continue
        hits += await _search(retriever, topic, TemporalBasis.current, today)
        basis = TemporalBasis.event_date
        as_of = as_of_for(basis, dates.event, dates.admission, today)
        found = await _search(retriever, topic, basis, as_of) if as_of else []
        # Nothing for that date (or no date): today's hits are passed on only so that
        # ``regulation_items`` can say why nothing is cited. It never cites them.
        if not found and as_of != today:
            found = await _search(retriever, topic, basis, today)
        hits += found
    return hits


def _passes(item: ChecklistItem, passage: Passage, as_of: date | None, today: date) -> bool:
    shown = render(item, as_of=as_of, today=today)
    note = (
        version_change_note(as_of, passage.effective_from, passage.effective_to, today)
        if (as_of)
        else None
    )
    strings = [t for t in (shown.label, shown.detail, shown.version_note, shown.quote) if t]
    return not check_claim_plan([as_text_item(shown)]) and not check_library_items(
        [item], {item.item_code: strings}, today=today, passages=[passage], change_note=note
    )


async def library_items(
    retriever: RegulationRetriever | None,
    claim_type: ClaimType,
    dates: ClaimDates,
    today: date,
) -> LibraryItems:
    """Checked escalation items from the library. Optional help: a failure yields nothing."""
    if retriever is None:
        return LibraryItems()
    try:
        hits = await _hits(retriever, claim_type, dates, today)
    except Exception as exc:
        log.warning("claim_library_failure", extra={"error": type(exc).__name__})
        return LibraryItems()
    found = regulation_items(
        claim_type,
        hits,
        event_date=dates.event,
        admission_date=dates.admission,
        today=today,
    )
    passages = {h.passage.id: h.passage for h in hits}
    basis = {h.passage.id: h.temporal_basis for h in hits}
    kept: list[ChecklistItem] = []
    for item in found.items:
        assert item.citation is not None and item.citation.passage_id is not None
        pid = item.citation.passage_id
        as_of = as_of_for(basis[pid], dates.event, dates.admission, today)
        if _passes(item, passages[pid], as_of, today):
            kept.append(item)
        else:
            log.warning("claim_library_item_dropped", extra={"item_code": item.item_code})
    return LibraryItems(kept, found.notices)


# ---- reading stored items back (no model) ----------------------------------------------------


@dataclass(frozen=True)
class RegulationSources:
    passages: dict[str, Passage]  # by passage id; withdrawn ones are absent
    withdrawn: set[str]  # version ids


async def load_regulation_sources(
    rows: Sequence[Mapping[str, Any]], store: RegulationReader
) -> RegulationSources:
    """What stored ``regulation_says`` rows cite: pass to ``item_from_row`` and the renderer."""
    passages: dict[str, Passage] = {}
    versions: list[str] = []
    for row in rows:
        if row.get("basis") != Basis.regulation_says.value:
            continue
        pid, version = str(row["knowledge_passage_id"]), str(row["regulation_version_id"])
        versions.append(version)
        passage = await store.get(pid, version)
        if passage is not None:
            passages[pid] = passage
    withdrawn = await store.withdrawn_versions(versions) if versions else set()
    return RegulationSources(passages, set(withdrawn))


def render_claim_item(
    item: ChecklistItem,
    *,
    event_date: date | None = None,
    admission_date: date | None = None,
    today: date,
    withdrawn_version_ids: Collection[str] = (),
) -> RenderedItem:
    """``render`` with the version label of a stored or new item.

    The label "has changed since" is made only when the case date falls inside the cited version.
    """
    version = item.citation.version if item.citation else None
    return render(
        item,
        as_of=event_date or admission_date,
        today=today,
        withdrawn=version is not None and version in withdrawn_version_ids,
    )
