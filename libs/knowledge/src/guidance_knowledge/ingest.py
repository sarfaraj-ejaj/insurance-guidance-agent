"""Embed children and write them to a ``PassageStore``."""

import inspect
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from guidance_llm import ModelGateway

from guidance_knowledge.chunking import Chunk, chunk
from guidance_knowledge.sources import SourceDoc


@dataclass(frozen=True)
class PassageRow:
    """One child passage. ``id`` is the stable child id (the table's primary key)."""

    id: str
    text: str
    parent_text: str
    parent_id: str
    source_id: str
    title: str
    section: str
    version: str
    language: str
    line_of_business: str
    source_type: str
    content_hash: str
    embedding: list[float]
    status: str


async def _resolve[T](value: T | Awaitable[T]) -> T:
    """Stores may be sync (in-memory) or async (Postgres); accept both."""
    if inspect.isawaitable(value):
        return await value
    return value


class PassageStore(Protocol):
    def upsert(self, rows: list[PassageRow]) -> Awaitable[object] | object: ...

    def delete_source(self, source_id: str) -> Awaitable[object] | object: ...


@runtime_checkable
class HashLookup(Protocol):
    """Optional store capability: enables skipping unchanged children."""

    def content_hashes(self, source_id: str) -> Awaitable[dict[str, str]] | dict[str, str]:
        """Return ``{child id: content_hash}`` currently stored for the source."""
        ...


class InMemoryStore:
    def __init__(self) -> None:
        self.rows: dict[str, PassageRow] = {}

    def upsert(self, rows: list[PassageRow]) -> None:
        for r in rows:
            self.rows[r.id] = r

    def delete_source(self, source_id: str) -> None:
        self.rows = {k: v for k, v in self.rows.items() if v.source_id != source_id}

    def content_hashes(self, source_id: str) -> dict[str, str]:
        return {k: v.content_hash for k, v in self.rows.items() if v.source_id == source_id}


@dataclass(frozen=True)
class IngestReport:
    sources: int
    chunks: int
    embedded: int
    skipped: int
    deleted_sources: int


async def ingest(
    docs: list[SourceDoc],
    store: PassageStore,
    gateway: ModelGateway,
    batch_size: int = 16,
) -> IngestReport:
    """Chunk, embed and upsert. Unchanged children (same hash) are skipped.

    If a source lost children (ids no longer present), it is deleted and re-written whole.
    """
    total = embedded = skipped = deleted = 0
    for doc in docs:
        chunks = chunk(doc)
        total += len(chunks)
        existing: dict[str, str] = {}
        if isinstance(store, HashLookup):
            existing = await _resolve(store.content_hashes(doc.id))
            if set(existing) - {c.id for c in chunks}:
                await _resolve(store.delete_source(doc.id))
                deleted += 1
                existing = {}
        todo = [c for c in chunks if existing.get(c.id) != c.content_hash]
        skipped += len(chunks) - len(todo)
        for i in range(0, len(todo), batch_size):
            batch = todo[i : i + batch_size]
            vectors = await gateway.embed([c.text for c in batch])
            if len(vectors) != len(batch):
                raise ValueError("gateway returned a different number of embeddings than inputs")
            rows = [_row(doc, c, v) for c, v in zip(batch, vectors, strict=True)]
            await _resolve(store.upsert(rows))
            embedded += len(batch)
    return IngestReport(len(docs), total, embedded, skipped, deleted)


def _row(doc: SourceDoc, c: Chunk, embedding: list[float]) -> PassageRow:
    return PassageRow(
        id=c.id,
        text=c.text,
        parent_text=c.parent_text,
        parent_id=c.parent_id,
        source_id=c.source_id,
        title=c.title,
        section=c.section,
        version=c.version,
        language=doc.language,
        line_of_business=doc.line_of_business.value,
        source_type=doc.source_type.value,
        content_hash=c.content_hash,
        embedding=embedding,
        status=doc.status,
    )
