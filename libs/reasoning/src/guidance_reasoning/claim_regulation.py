"""Escalation items cited from regulation (Slice 9, D5/D9). Pure; no due date, rule or amount."""

from collections.abc import Sequence
from datetime import date

from guidance_domain import (
    Basis,
    ChecklistItem,
    Citation,
    ClaimType,
    ItemCategory,
    Passage,
    SourceType,
    TemporalBasis,
)
from pydantic import BaseModel, ConfigDict

from guidance_reasoning.as_of import as_of_for
from guidance_reasoning.claim_catalogue import has_stem, normalize_text, topics_for
from guidance_reasoning.claim_wording import NEED_EVENT_DATE, NO_VERSION_FOR_DATE

REGULATION_PREFIX = "regulation_"  # item_code of a regulation item; label_code is the topic code


class RegulationHit(BaseModel):
    """A retrieved regulation passage offered for one escalation topic."""

    model_config = ConfigDict(frozen=True)

    topic_code: str
    passage: Passage
    quote: str
    temporal_basis: TemporalBasis


class RegulationItems(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[ChecklistItem]
    notices: list[str]  # plan-level sentences that say why something was not cited


def _flat(text: str) -> str:
    return " ".join(text.split())


def regulation_items(
    claim_type: ClaimType,
    hits: Sequence[RegulationHit],
    *,
    event_date: date | None,
    admission_date: date | None,
    today: date,
) -> RegulationItems:
    """At most one item per escalation topic, the first usable hit in the order given.

    Everything is checked again here: verbatim quote, topic word, known version and start date,
    and that the version was in force on the as-of date. A document with two versions among the
    usable hits is not cited at all.
    """
    topics = {t.code: t for t in topics_for(claim_type) if t.category is ItemCategory.escalation}
    usable: list[RegulationHit] = []
    notices: list[str] = []
    for hit in hits:
        p, topic, quote = hit.passage, topics.get(hit.topic_code), hit.quote.strip()
        if (
            topic is None
            or p.source_type is not SourceType.regulation
            or not p.version
            or p.effective_from is None
            or not quote
            or _flat(quote) not in _flat(p.text)
            or not has_stem(normalize_text(quote), topic.stems)
        ):
            continue
        as_of = as_of_for(hit.temporal_basis, event_date, admission_date, today)
        if as_of is None:
            notices.append(NEED_EVENT_DATE)
        elif p.effective_from <= as_of and (p.effective_to is None or as_of < p.effective_to):
            usable.append(hit)
        else:
            notices.append(NO_VERSION_FOR_DATE)

    versions: dict[str, set[str | None]] = {}
    for hit in usable:
        versions.setdefault(hit.passage.source_id, set()).add(hit.passage.version)
    items: list[ChecklistItem] = []
    for code in topics:  # catalogue order
        for hit in usable:
            if hit.topic_code != code:
                continue
            if len(versions[hit.passage.source_id]) > 1:
                notices.append(NO_VERSION_FOR_DATE)
                continue
            items.append(_item(hit))
            break
    return RegulationItems(items=items, notices=list(dict.fromkeys(notices)))


def _item(hit: RegulationHit) -> ChecklistItem:
    p = hit.passage
    code = REGULATION_PREFIX + hit.topic_code
    return ChecklistItem(
        item_code=code,
        category=ItemCategory.escalation,
        found=True,
        label_code=hit.topic_code,
        basis=Basis.regulation_says,
        citation=Citation(
            id=f"{code}:{p.id}",
            source_type=SourceType.regulation,
            # no document_id: it means the user's own document
            version=p.version,
            page=p.page,
            quote=hit.quote.strip(),
            passage_id=p.id,
            read_by=p.text_source,
            publisher=p.publisher,
            reference_no=p.reference_no,
            issued_on=p.issued_on,
            effective_from=p.effective_from,
            effective_to=p.effective_to,
            clause_ref=p.clause_ref,
            source_url=p.source_url,
        ),
    )
