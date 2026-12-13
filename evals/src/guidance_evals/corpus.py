"""Build retrievers: the real Postgres corpus, or an in-memory copy of ``knowledge/synthetic``."""

from __future__ import annotations

from pathlib import Path

from guidance_domain import Passage
from guidance_knowledge import chunk, load_sources
from guidance_llm import ModelGateway
from guidance_orchestration import build_public_retriever
from guidance_retrieval import InMemoryIndex, Retriever


def find_corpus_dir() -> Path:
    for p in Path(__file__).resolve().parents:
        if (p / "knowledge" / "synthetic").is_dir():
            return p / "knowledge" / "synthetic"
    raise FileNotFoundError("knowledge/synthetic")


def build_db_retriever(gateway: ModelGateway) -> Retriever:
    return build_public_retriever(gateway=gateway)


async def build_memory_retriever(gateway: ModelGateway, directory: Path | None = None) -> Retriever:
    """Embed the parents of every synthetic source with the gateway (needs the embedding model)."""
    items: dict[str, tuple[Passage, str]] = {}
    for doc in load_sources(directory or find_corpus_dir()):
        for c in chunk(doc):
            items.setdefault(
                c.parent_id,
                (
                    Passage(
                        id=c.parent_id,
                        source_id=doc.id,
                        title=doc.title,
                        section=c.section,
                        text=c.parent_text,
                        version=doc.version,
                        language=doc.language,
                        line_of_business=doc.line_of_business,
                        source_type=doc.source_type,
                    ),
                    f"{doc.title}. {c.section}. {c.parent_text}",
                ),
            )
    values = list(items.values())
    vectors = await gateway.embed([text for _, text in values])
    index = InMemoryIndex()
    for (passage, _), vec in zip(values, vectors, strict=True):
        index.add(passage, vec)
    return Retriever(index, gateway)
