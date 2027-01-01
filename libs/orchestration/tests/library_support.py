"""A fake published library of the invented Fictional Insurance Authority."""

from dataclasses import dataclass
from datetime import date
from typing import Any

from guidance_domain import Passage, SourceType, TemporalBasis
from guidance_retrieval import Hit

TODAY = date(2044, 6, 1)
CHANGE = date(2044, 1, 1)


def law(
    pid: str,
    text: str,
    *,
    document: str = "claims-rules",
    version: str = "v2",
    start: date = CHANGE,
    end: date | None = None,
    clause: str | None = "4.1",
    basis: TemporalBasis = TemporalBasis.event_date,
) -> tuple[Passage, TemporalBasis]:
    return (
        Passage(
            id=pid,
            source_id=document,
            title="Fictional claims rules",
            text=text,
            version=version,
            source_type=SourceType.regulation,
            publisher="Fictional Insurance Authority",
            reference_no="FIA/1",
            effective_from=start,
            effective_to=end,
            clause_ref=clause,
            page=2,
        ),
        basis,
    )


@dataclass
class FakeLibrary:
    """``RegulationIndex`` with the store's date rules; every passage matches every query."""

    entries: list[tuple[Passage, TemporalBasis]]

    def _hits(self, as_of: date | None, temporal_basis: str | None, limit: int) -> list[Hit]:
        out = []
        for p, basis in self.entries:
            day = TODAY if basis is TemporalBasis.current else (as_of or TODAY)
            start, end = p.effective_from, p.effective_to
            if temporal_basis is not None and basis != temporal_basis:
                continue
            if start is not None and start <= day and (end is None or day < end):
                out.append(Hit(p, 0.9))
        return out[:limit]

    async def fulltext(self, query: str, *, as_of: date | None, limit: int, **kw: Any) -> list[Hit]:
        return self._hits(as_of, kw.get("temporal_basis"), limit)

    async def vector(
        self, embedding: list[float], *, as_of: date | None, limit: int, **kw: Any
    ) -> list[Hit]:
        return self._hits(as_of, kw.get("temporal_basis"), limit)
