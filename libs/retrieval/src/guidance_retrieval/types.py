"""Plain types and Protocols. The Postgres index (``guidance_db``) matches these structurally."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from guidance_domain import LineOfBusiness, Passage, SourceType, TemporalBasis


@dataclass(frozen=True)
class Filters:
    line_of_business: LineOfBusiness | None = None
    language: str | None = None
    source_types: Sequence[SourceType] | None = None
    # Regulation passages only; ``matches`` ignores both.
    as_of: date | None = None  # None means today
    temporal_basis: TemporalBasis | None = None  # None means documents of either basis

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


class ScoredPassage(Protocol):
    @property
    def passage(self) -> Passage: ...

    @property
    def rank_score(self) -> float: ...


class RegulationIndex(Protocol):
    """Published regulatory text in force on ``as_of``; ``guidance_db``'s store matches this."""

    async def fulltext(
        self,
        query: str,
        *,
        as_of: date | None,
        limit: int,
        line_of_business: str | None = None,
        temporal_basis: str | None = None,
    ) -> Sequence[ScoredPassage]: ...

    async def vector(
        self,
        embedding: list[float],
        *,
        as_of: date | None,
        limit: int,
        line_of_business: str | None = None,
        temporal_basis: str | None = None,
    ) -> Sequence[ScoredPassage]: ...


class Reranker(Protocol):
    async def rerank(self, query: str, passages: list[Passage]) -> list[Passage]: ...


class NoopReranker:
    async def rerank(self, query: str, passages: list[Passage]) -> list[Passage]:
        return passages
