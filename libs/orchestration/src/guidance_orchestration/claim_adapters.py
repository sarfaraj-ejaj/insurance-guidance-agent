"""Public knowledge access for the claim checklist's GENERAL items (Slice 5, D6).

Same pattern as the public chat: the retriever reads only the shared knowledge store (read-only
role). Nothing here sees a user id or a user document. General items are curated: only a topic
whose ``knowledge_document_id`` was set by the knowledge owner is looked up, with fixed queries,
and only passages of that document count. No free retrieval, no deadlines, no escalation routes.
"""

import re
from collections.abc import Sequence
from typing import Protocol

from guidance_core import Settings, get_logger
from guidance_domain import ClaimType, Passage
from guidance_reasoning import GeneralHit
from guidance_reasoning.claim_catalogue import GeneralTopic, general_topics_for
from guidance_retrieval import Retriever

from guidance_orchestration.adapters import build_public_retriever
from guidance_orchestration.chat import MIN_TOP_SCORE

log = get_logger("guidance_orchestration")

GENERAL_K = 4
MAX_GENERAL_QUOTE_CHARS = 400
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


class KnowledgeRetriever(Protocol):
    """Public knowledge search (the public ``Retriever`` satisfies this)."""

    async def search(self, query: str, *, k: int = 5) -> list[Passage]: ...


def build_knowledge_retriever(
    settings: Settings | None = None,
) -> KnowledgeRetriever:
    """Retriever over the public knowledge table only (the ``guidance_public`` role)."""
    return build_public_retriever(settings, regulation=False)


def build_regulation_retriever(settings: Settings | None = None) -> Retriever:
    """For ``ClaimDeps.regulation``: searches the published library (and knowledge)."""
    return build_public_retriever(settings)


def excerpt(text: str, limit: int = MAX_GENERAL_QUOTE_CHARS) -> str:
    """Leading whole sentences of a knowledge passage, verbatim, at most ``limit`` characters."""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    out = ""
    for sentence in _SENTENCE_END.split(flat):
        if len(out) + len(sentence) + 1 > limit:
            break
        out = f"{out} {sentence}".strip()
    return out


async def fetch_general_hits(
    knowledge: KnowledgeRetriever,
    claim_type: ClaimType,
    *,
    topics: Sequence[GeneralTopic] | None = None,
) -> list[GeneralHit]:
    """One ``GeneralHit`` per curated general topic that has a good public passage."""
    chosen = list(topics) if topics is not None else general_topics_for(claim_type)
    hits: list[GeneralHit] = []
    for topic in chosen:
        if topic.knowledge_document_id is None:
            continue  # not curated yet: no free retrieval
        found: Passage | None = None
        for query in topic.queries:
            try:
                passages = await knowledge.search(query, k=GENERAL_K)
            except Exception as exc:  # general items are optional help
                log.warning("knowledge_failure", extra={"error": type(exc).__name__})
                continue
            found = next(
                (
                    p
                    for p in passages
                    if p.source_id == topic.knowledge_document_id
                    and p.version
                    and (p.score is None or p.score >= MIN_TOP_SCORE)
                    and excerpt(p.text)
                ),
                None,
            )
            if found is not None:
                break
        if found is not None and found.version:
            hits.append(
                GeneralHit(
                    item_code=topic.code,
                    passage_id=found.id,
                    version=found.version,
                    quote=excerpt(found.text),
                )
            )
    return hits
