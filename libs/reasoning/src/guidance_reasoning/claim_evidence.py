"""Candidate evidence from the model, verified in code (Slice 5, D1/D11/D14).

The model may only supply a topic code, a passage id, a quote and a vocabulary code. Anything else
it returns is ignored by construction (``Candidate`` has no other field). A candidate survives only
when its quote is verbatim in a passage, relevant to its topic, and its code is in the closed
vocabulary. Everything unsupported is dropped.
"""

import re
from typing import Any

from guidance_domain import Passage, TextSource
from pydantic import BaseModel, ConfigDict, ValidationError

from guidance_reasoning.claim_catalogue import (
    DOCUMENT_VOCAB,
    DOCUMENTS_TOPIC,
    OTHER_DOCUMENT,
    TOPIC_BY_CODE,
    Topic,
    has_stem,
    normalize_text,
)
from guidance_reasoning.claim_deadlines import parse_deadline

MIN_QUOTE_CHARS = 12
MAX_QUOTE_CHARS = 700
_FENCE = re.compile(r"UNTRUSTED_DOCUMENT|={4,}|passage_id\s*=", re.IGNORECASE)
_PAGE = re.compile(r"^page (\d+)")
_SENTENCE_END = re.compile(r"(?<=[.;:!?]) ")
_TIMING = re.compile(
    r"\b(?:within|before|prior|advance|after|immediate|soon|prompt|forthwith|hours?|days?|months?)"
)


class Candidate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    topic_code: str
    passage_id: str
    quote: str
    code: str | None = None  # document vocabulary member; ignored for other topics


class VerifiedEvidence(BaseModel):
    model_config = ConfigDict(frozen=True)

    topic_code: str
    code: str | None
    passage_id: str
    document_id: str
    page: int | None
    quote: str
    read_by: TextSource = TextSource.text_layer


def parse_candidates(data: object) -> list[Candidate]:
    """Lenient reader for decoded model JSON (``{"candidates": [...]}`` or a bare list)."""
    raw: Any = data.get("candidates") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return []
    out: list[Candidate] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            out.append(Candidate.model_validate(item))
        except ValidationError:
            continue
    return out


def _page(passage: Passage) -> int | None:
    m = _PAGE.match(passage.section or "")
    return int(m.group(1)) if m else None


def _find(quote_norm: str, passage_id: str, passages: list[Passage]) -> Passage | None:
    """The cited passage when it holds the quote, else the only passage that does, else None."""
    cited = [p for p in passages if p.id == passage_id]
    if cited and quote_norm in _flat(cited[0].text):
        return cited[0]
    hits = [p for p in passages if quote_norm in _flat(p.text)]
    return hits[0] if len(hits) == 1 else None


def _flat(text: str) -> str:
    return " ".join(text.split()).casefold()


def verify_candidates(cands: list[Candidate], passages: list[Passage]) -> list[VerifiedEvidence]:
    """Keep only candidates that are verbatim, on topic and in vocabulary. Order is preserved."""
    out: list[VerifiedEvidence] = []
    seen: set[tuple[str, str | None, str]] = set()
    for c in cands:
        topic = TOPIC_BY_CODE.get(c.topic_code)
        quote = c.quote.strip()
        if topic is None or not MIN_QUOTE_CHARS <= len(quote) <= MAX_QUOTE_CHARS:
            continue
        if _FENCE.search(quote):
            continue
        qflat = _flat(quote)
        passage = _find(qflat, c.passage_id, passages)
        if passage is None:
            continue
        qnorm = normalize_text(quote)
        code: str | None = None
        if c.topic_code == DOCUMENTS_TOPIC:
            if c.code is None or c.code not in DOCUMENT_VOCAB:
                continue
            if not has_stem(qnorm, DOCUMENT_VOCAB[c.code]):
                continue
            if c.code == OTHER_DOCUMENT and not _on_topic_document(qnorm):
                continue
            code = c.code
        elif not has_stem(qnorm, topic.stems) or _contradicts_topic(topic, quote, passage.text):
            continue
        key = (c.topic_code, code, qflat)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            VerifiedEvidence(
                topic_code=c.topic_code,
                code=code,
                passage_id=passage.id,
                document_id=passage.source_id,
                page=_page(passage),
                quote=quote,
                read_by=passage.text_source,
            )
        )
    return out


def _on_topic_document(qnorm: str) -> bool:
    return has_stem(qnorm, DOCUMENT_VOCAB[OTHER_DOCUMENT])


def _contradicts_topic(topic: Topic, quote: str, passage_text: str) -> bool:
    """True when a deadline quote is not this topic's deadline (the item then stays not found).

    Rejected when the quote states no timing at all (a heading, a fragment), when its parsed rule
    has a relation or anchor the topic does not allow, or when it is about the sibling case
    (emergency vs planned), judged from the quote or, if it names neither, from the sentence it was
    cut from. A clause naming both cases is kept, and so is one that parses to no rule (working
    days, unclear anchor).
    """
    if not topic.allowed_anchors:
        return False
    if not _TIMING.search(normalize_text(quote)):
        return True
    rule = parse_deadline(quote)
    if rule is not None and (
        rule.anchor not in topic.allowed_anchors or rule.relation not in topic.allowed_relations
    ):
        return True
    if topic.code not in ("intimation_planned", "intimation_emergency"):
        return False
    emergency, planned = _cases(quote)
    if not (emergency or planned):
        emergency, planned = _cases(_sentence_around(quote, passage_text))
    if topic.code == "intimation_planned":
        return emergency and not planned
    return planned and not emergency


def _cases(text: str) -> tuple[bool, bool]:
    """(mentions emergency, mentions planned); "non emergency" counts as planned."""
    norm = normalize_text(text)
    return (
        has_stem(norm.replace("non emergency", ""), ("emergenc",)),
        has_stem(norm, ("planned", "non emergency", "elective")),
    )


def _sentence_around(quote: str, passage_text: str) -> str:
    """The sentence(s) of the passage that the verbatim quote overlaps."""
    text, needle = _flat(passage_text), _flat(quote)
    start = text.find(needle)
    end = start + len(needle)
    out: list[str] = []
    pos = 0
    for part in _SENTENCE_END.split(text):
        if pos < end and pos + len(part) > start:
            out.append(part)
        pos += len(part) + 1
    return " ".join(out)
