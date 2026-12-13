"""Hybrid retriever.

Indexes return *parents* (``Passage.text`` is the full parent clause, ``Passage.id`` the parent
id), so hits that share a parent are collapsed by passage id: fusion is keyed by id.
Never log query or passage text: ids and counts only.
"""

import asyncio
import logging
from dataclasses import dataclass

from guidance_domain import Passage
from guidance_llm import ModelGateway

from guidance_retrieval.types import Filters, Hit, NoopReranker, PassageIndex, Reranker

log = logging.getLogger(__name__)

RRF_K = 60


def fuse(rankings: list[list[Hit]], k: int = RRF_K) -> list[Passage]:
    """Reciprocal rank fusion. Same passage id across lists is summed; ties break by id."""
    scores: dict[str, float] = {}
    passages: dict[str, Passage] = {}
    for hits in rankings:
        for rank, hit in enumerate(hits, start=1):
            pid = hit.passage.id
            scores[pid] = scores.get(pid, 0.0) + 1.0 / (k + rank)
            passages.setdefault(pid, hit.passage)
    order = sorted(scores, key=lambda pid: (-scores[pid], pid))
    return [passages[pid].model_copy(update={"score": scores[pid]}) for pid in order]


@dataclass(frozen=True)
class SearchResult:
    """Passages plus raw index signals (not RRF scores) for relevance decisions."""

    passages: list[Passage]
    top_similarity: float | None  # best vector cosine similarity, None if no vector hits
    fulltext_hits: int  # number of passages the full-text branch matched


class Retriever:
    def __init__(
        self, index: PassageIndex, gateway: ModelGateway, reranker: Reranker | None = None
    ) -> None:
        self._index = index
        self._gateway = gateway
        self._reranker: Reranker = reranker or NoopReranker()

    async def search(
        self, query: str, *, filters: Filters | None = None, k: int = 5
    ) -> list[Passage]:
        return (await self.search_detailed(query, filters=filters, k=k)).passages

    async def search_detailed(
        self, query: str, *, filters: Filters | None = None, k: int = 5
    ) -> SearchResult:
        if k <= 0:
            return SearchResult([], None, 0)
        f = filters or Filters()
        limit = max(k * 4, 20)
        text_hits, vec_hits = await asyncio.gather(
            self._index.fulltext(query, f, limit), self._vector_branch(query, f, limit)
        )
        top_sim = max((h.rank_score for h in vec_hits), default=None)
        fused = fuse([text_hits, vec_hits])
        if not fused:
            return SearchResult([], top_sim, len(text_hits))
        ranked = await self._reranker.rerank(query, fused)
        return SearchResult(ranked[:k], top_sim, len(text_hits))

    async def _vector_branch(self, query: str, filters: Filters, limit: int) -> list[Hit]:
        try:
            embedding = (await self._gateway.embed([query]))[0]
        except Exception as exc:
            log.warning("query embedding failed, using full text only: %s", type(exc).__name__)
            return []
        return await self._index.vector(embedding, filters, limit)
