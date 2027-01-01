"""Wiring: make the Postgres store satisfy ``guidance_retrieval.PassageIndex``."""

import os

from guidance_core import Settings, get_settings
from guidance_db.knowledge_store import (
    KnowledgeFilters,
    KnowledgeHit,
    PgPassageStore,
    public_engine,
)
from guidance_db.regulation_store import PgRegulationStore
from guidance_llm import ModelGateway, OllamaGateway, load_profile
from guidance_retrieval import Filters, Hit, Retriever


def to_knowledge_filters(f: Filters) -> KnowledgeFilters:
    return KnowledgeFilters(
        line_of_business=f.line_of_business.value if f.line_of_business else None,
        language=f.language,
        source_types=[s.value for s in f.source_types] if f.source_types is not None else None,
    )


def to_hit(h: KnowledgeHit) -> Hit:
    return Hit(passage=h.passage, rank_score=h.rank_score)


# "0": an install with real regulation hides the invented explainers (Slice 9, D9).
SYNTHETIC_ENV = "GUIDANCE_SYNTHETIC_KNOWLEDGE"


class PgIndexAdapter(PgPassageStore):
    async def fulltext(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, query: str, filters: Filters, limit: int
    ) -> list[Hit]:
        if os.environ.get(SYNTHETIC_ENV) == "0":
            return []
        hits = await super().fulltext(query, to_knowledge_filters(filters), limit)
        return [to_hit(h) for h in hits]

    async def vector(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, embedding: list[float], filters: Filters, limit: int
    ) -> list[Hit]:
        if os.environ.get(SYNTHETIC_ENV) == "0":
            return []
        hits = await super().vector(embedding, to_knowledge_filters(filters), limit)
        return [to_hit(h) for h in hits]


def build_public_retriever(
    settings: Settings | None = None,
    gateway: ModelGateway | None = None,
    *,
    regulation: bool = True,
) -> Retriever:
    """Retriever over the public (read-only role) tables and the Ollama embedder.

    ``regulation=False`` leaves the published library out.
    """
    s = settings or get_settings()
    gw = gateway or OllamaGateway(load_profile(s.model_profile), s.ollama_base_url)
    engine = public_engine()
    library = PgRegulationStore(engine) if regulation else None
    return Retriever(PgIndexAdapter(engine), gw, regulation=library)
