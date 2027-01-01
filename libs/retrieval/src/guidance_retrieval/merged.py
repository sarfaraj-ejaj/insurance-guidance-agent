"""One ``PassageIndex`` over the knowledge passages and the published regulatory text.

Both rank with the same English full-text function and the same cosine similarity, so their hits
are ordered together by raw score before fusion. That keeps ``top_similarity`` meaningful.
"""

import asyncio
from collections.abc import Sequence

from guidance_domain import SourceType

from guidance_retrieval.types import Filters, Hit, PassageIndex, RegulationIndex, ScoredPassage


class MergedIndex:
    def __init__(self, knowledge: PassageIndex, regulation: RegulationIndex) -> None:
        self._knowledge = knowledge
        self._regulation = regulation

    async def fulltext(self, query: str, filters: Filters, limit: int) -> list[Hit]:
        if not _wants_regulation(filters):
            return await self._knowledge.fulltext(query, filters, limit)
        knowledge, regulation = await asyncio.gather(
            self._knowledge.fulltext(query, filters, limit),
            self._regulation.fulltext(
                query,
                as_of=filters.as_of,
                limit=limit,
                line_of_business=filters.line_of_business,
                temporal_basis=filters.temporal_basis,
            ),
        )
        return _merge(knowledge, regulation, filters, limit)

    async def vector(self, embedding: list[float], filters: Filters, limit: int) -> list[Hit]:
        if not _wants_regulation(filters):
            return await self._knowledge.vector(embedding, filters, limit)
        knowledge, regulation = await asyncio.gather(
            self._knowledge.vector(embedding, filters, limit),
            self._regulation.vector(
                embedding,
                as_of=filters.as_of,
                limit=limit,
                line_of_business=filters.line_of_business,
                temporal_basis=filters.temporal_basis,
            ),
        )
        return _merge(knowledge, regulation, filters, limit)


def _wants_regulation(filters: Filters) -> bool:
    return filters.source_types is None or SourceType.regulation in filters.source_types


def _merge(
    knowledge: list[Hit], regulation: Sequence[ScoredPassage], filters: Filters, limit: int
) -> list[Hit]:
    # The store has no language filter, and its line of business filter also keeps documents
    # that apply to all lines, so ``Filters.matches`` is deliberately not used here.
    extra = [
        Hit(h.passage, h.rank_score)
        for h in regulation
        if filters.language is None or h.passage.language == filters.language
    ]
    return sorted([*knowledge, *extra], key=lambda h: (-h.rank_score, h.passage.id))[:limit]
