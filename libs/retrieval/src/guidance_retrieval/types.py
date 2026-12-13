"""Plain types and Protocols. The Postgres index (``guidance_db``) matches these structurally."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from guidance_domain import LineOfBusiness, Passage, SourceType


@dataclass(frozen=True)
class Filters:
    line_of_business: LineOfBusiness | None = None
    language: str | None = None
    source_types: Sequence[SourceType] | None = None

    def matches(self, p: Passage) -> bool:
        if self.line_of_business is not None and p.line_of_business != self.line_of_business:
            return False
        if self.language is not None and p.language != self.language:
            return False
        return self.source_types is None or p.source_type in self.source_types


@dataclass(frozen=True)
class Hit:
    """A passage (the full parent clause) with the index's own score; higher is better."""

    passage: Passage
    rank_score: float


class PassageIndex(Protocol):
    """Each method returns hits best first, at most ``limit``, one hit per parent passage id."""

    async def fulltext(self, query: str, filters: Filters, limit: int) -> list[Hit]: ...

    async def vector(self, embedding: list[float], filters: Filters, limit: int) -> list[Hit]: ...


class Reranker(Protocol):
    async def rerank(self, query: str, passages: list[Passage]) -> list[Passage]: ...


class NoopReranker:
    async def rerank(self, query: str, passages: list[Passage]) -> list[Passage]:
        return passages
