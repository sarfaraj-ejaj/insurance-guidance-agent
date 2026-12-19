"""Build the checklist from verified evidence (Slice 5, D6/D10/D13). Pure; templates live elsewhere.

Every item is built by code. Model-supplied data is only a vocabulary code or a verified quote.
Due dates come from user-typed dates and a rule parsed from the verified quote, never otherwise.
"""

import re
from collections.abc import Mapping
from datetime import date

from guidance_domain import (
    Basis,
    ChecklistItem,
    Citation,
    ClaimType,
    ItemCategory,
    SourceType,
    TextSource,
)
from pydantic import BaseModel, ConfigDict

from guidance_reasoning.claim_catalogue import (
    CATEGORY_ORDER,
    DOCUMENT_VOCAB,
    DOCUMENTS_TOPIC,
    OTHER_DOCUMENT,
    Topic,
    doc_item_code,
    general_topics_for,
    topics_for,
)
from guidance_reasoning.claim_deadlines import DeadlineRule, compute_due_date, parse_deadline
from guidance_reasoning.claim_evidence import VerifiedEvidence
from guidance_reasoning.claim_wording import QUOTE_SEPARATOR

MAX_ITEMS = 40
MAX_OTHER_DOCS = 5
GENERAL_PREFIX = "general_"  # item_code of a general item; its label_code is the plain code
_NEGATIVE = re.compile(r"\b(?:not|no|never|without|need not|neither|nor|cannot|unnecessary)\b")


class ClaimDates(BaseModel):
    """Dates the user typed. Nothing else is ever used as an anchor."""

    model_config = ConfigDict(frozen=True)

    admission: date | None = None
    discharge: date | None = None
    event: date | None = None


class GeneralHit(BaseModel):
    """A passage from the public knowledge base for a curated general item code."""

    model_config = ConfigDict(frozen=True)

    item_code: str
    passage_id: str
    version: str
    quote: str


def _rule_for(topic: Topic, quote: str) -> DeadlineRule | None:
    rule = parse_deadline(quote)
    if rule is None:
        return None
    if topic.allowed_anchors and rule.anchor not in topic.allowed_anchors:
        return None
    if topic.allowed_relations and rule.relation not in topic.allowed_relations:
        return None
    return rule


def _rule_key(rule: DeadlineRule | None) -> str:
    return rule.model_dump_json() if rule else ""


def _polarity(quote: str) -> bool:
    return bool(_NEGATIVE.search(" ".join(quote.split()).casefold()))


def _scanned(e: VerifiedEvidence) -> bool:
    return e.read_by is TextSource.ocr


def _citation(item_code: str, ev: list[VerifiedEvidence]) -> Citation:
    first = ev[0]
    same_doc = all(e.document_id == first.document_id for e in ev)
    same_page = all(e.page == first.page for e in ev)
    return Citation(
        id=f"{item_code}:{first.passage_id}",
        source_type=SourceType.user_policy,
        document_id=first.document_id if same_doc else None,
        page=first.page if same_doc and same_page else None,
        quote=QUOTE_SEPARATOR.join(e.quote for e in ev),
        passage_id=first.passage_id if len(ev) == 1 else None,
        read_by=TextSource.ocr if any(_scanned(e) for e in ev) else TextSource.text_layer,
    )


def _policy_item(
    code: str, category: ItemCategory, ev: list[VerifiedEvidence], topic: Topic, dates: ClaimDates
) -> ChecklistItem:
    """One found item from one or more verified quotes for the same item code."""
    conflict = False
    rule: DeadlineRule | None = None
    chosen = ev[:1]
    if len(ev) > 1:
        if category is ItemCategory.deadline:
            rules = {_rule_key(_rule_for(topic, e.quote)) for e in ev}
            if len(rules) > 1:
                conflict, chosen = True, ev
            else:
                rule = _rule_for(topic, ev[0].quote)
        elif len({_polarity(e.quote) for e in ev}) > 1:
            conflict, chosen = True, ev
    elif category is ItemCategory.deadline:
        rule = _rule_for(topic, ev[0].quote)
    if any(_scanned(e) for e in chosen):
        rule = None  # D6: nothing is computed from clause text read by OCR
    due = None
    if rule is not None and not conflict:
        due = compute_due_date(
            rule, admission=dates.admission, discharge=dates.discharge, event=dates.event
        )
    return ChecklistItem(
        item_code=code,
        category=category,
        found=True,
        label_code=code,
        basis=Basis.policy_says,
        citation=_citation(code, chosen),
        rule=None if conflict or rule is None else rule.model_dump(),
        due_date=due,
        conflict=conflict,
    )


def _missing(code: str, category: ItemCategory) -> ChecklistItem:
    return ChecklistItem(item_code=code, category=category, found=False, label_code=code)


def build_plan(
    claim_type: ClaimType,
    evidence: list[VerifiedEvidence],
    general: list[GeneralHit],
    dates: ClaimDates,
) -> list[ChecklistItem]:
    """Ordered checklist: deadlines, documents, steps, escalation, general (D10)."""
    topics = topics_for(claim_type)
    items: list[ChecklistItem] = []
    for topic in topics:
        # text-layer quotes first: they win over a scan's duplicate and keep their due date
        mine = sorted((e for e in evidence if e.topic_code == topic.code), key=_scanned)
        if topic.code == DOCUMENTS_TOPIC:
            by_code: dict[str, list[VerifiedEvidence]] = {}
            for e in mine:
                if e.code in DOCUMENT_VOCAB:
                    by_code.setdefault(e.code, []).append(e)
            for vocab_code in DOCUMENT_VOCAB:  # display order = vocabulary order
                if vocab_code == OTHER_DOCUMENT and vocab_code in by_code:
                    # each named phrase is its own item (verbatim phrase only), capped
                    for n, e in enumerate(_unique(by_code[vocab_code])[:MAX_OTHER_DOCS], start=1):
                        code = doc_item_code(vocab_code) + ("" if n == 1 else f"_{n}")
                        item = _policy_item(code, ItemCategory.document, [e], topic, dates)
                        items.append(
                            item.model_copy(update={"label_code": doc_item_code(vocab_code)})
                        )
                elif vocab_code in by_code:
                    items.append(
                        _policy_item(
                            doc_item_code(vocab_code),
                            ItemCategory.document,
                            _unique(by_code[vocab_code]),
                            topic,
                            dates,
                        )
                    )
            if not by_code:
                items.append(_missing(topic.code, topic.category))
        elif mine:
            items.append(_policy_item(topic.code, topic.category, _unique(mine), topic, dates))
        else:
            items.append(_missing(topic.code, topic.category))

    taken = {i.item_code for i in items if i.found}
    seen_general: set[str] = set()
    allowed = {g.code for g in general_topics_for(claim_type)}
    for hit in general:
        if hit.item_code not in allowed or hit.item_code in taken | seen_general:
            continue  # unknown code, or the policy item of the same code wins
        if not (hit.passage_id and hit.version and hit.quote.strip()):
            continue
        seen_general.add(hit.item_code)
        items.append(
            ChecklistItem(
                item_code=GENERAL_PREFIX + hit.item_code,
                category=ItemCategory.general,
                found=True,
                label_code=hit.item_code,
                basis=Basis.general_information,
                citation=Citation(
                    id=f"{hit.item_code}:{hit.passage_id}",
                    source_type=SourceType.public_info,
                    version=hit.version,
                    quote=hit.quote.strip(),
                    passage_id=hit.passage_id,
                ),
            )
        )
    order = {c: i for i, c in enumerate(CATEGORY_ORDER)}
    items.sort(key=lambda i: order[i.category])  # stable: catalogue order kept inside a category
    return items[:MAX_ITEMS]


def _unique(ev: list[VerifiedEvidence]) -> list[VerifiedEvidence]:
    seen: set[str] = set()
    out: list[VerifiedEvidence] = []
    for e in ev:
        key = " ".join(e.quote.split()).casefold()
        if key not in seen:
            seen.add(key)
            out.append(e)
    return out


def due_dates_for(
    rules: Mapping[str, Mapping[str, object] | None], dates: ClaimDates
) -> dict[str, date | None]:
    """Recompute due dates from stored rule dicts (PATCH dates, no model). Bad rules give None."""
    out: dict[str, date | None] = {}
    for code, raw in rules.items():
        rule = None
        if raw is not None:
            try:
                rule = DeadlineRule.model_validate(dict(raw))
            except ValueError:
                rule = None
        out[code] = compute_due_date(
            rule, admission=dates.admission, discharge=dates.discharge, event=dates.event
        )
    return out
