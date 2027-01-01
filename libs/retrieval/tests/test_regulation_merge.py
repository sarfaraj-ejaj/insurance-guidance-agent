"""Two-index search: knowledge passages plus published regulatory text (Slice 9, D9).

All text here is invented.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from guidance_db.regulation_store import PgRegulationStore
from guidance_domain import LineOfBusiness, Passage, SourceType, TemporalBasis
from guidance_llm import FakeGateway
from guidance_retrieval import Filters, Hit, RegulationIndex, Retriever


def P(pid: str, source_type: SourceType = SourceType.public_info, **kw: Any) -> Passage:
    return Passage(id=pid, source_id=pid, title="t", text=pid, source_type=source_type, **kw)


def R(pid: str, score: float, **kw: Any) -> Hit:
    return Hit(P(pid, SourceType.regulation, **kw), score)


def K(pid: str, score: float) -> Hit:
    return Hit(P(pid), score)


class Knowledge:
    def __init__(self, text: Sequence[Hit] = (), vec: Sequence[Hit] = ()) -> None:
        self.text, self.vec = list(text), list(vec)

    async def fulltext(self, query: str, filters: Filters, limit: int) -> list[Hit]:
        return self.text[:limit]

    async def vector(self, embedding: list[float], filters: Filters, limit: int) -> list[Hit]:
        return self.vec[:limit]


@dataclass
class Regulation:
    text: list[Hit] = field(default_factory=list)
    vec: list[Hit] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def fulltext(
        self,
        query: str,
        *,
        as_of: date | None,
        limit: int,
        line_of_business: str | None = None,
        temporal_basis: str | None = None,
    ) -> list[Hit]:
        self.calls.append(
            {"as_of": as_of, "lob": line_of_business, "basis": temporal_basis, "limit": limit}
        )
        return self.text[:limit]

    async def vector(
        self,
        embedding: Sequence[float],
        *,
        as_of: date | None,
        limit: int,
        line_of_business: str | None = None,
        temporal_basis: str | None = None,
    ) -> list[Hit]:
        self.calls.append(
            {"as_of": as_of, "lob": line_of_business, "basis": temporal_basis, "limit": limit}
        )
        return self.vec[:limit]


def _the_real_store_fits(store: PgRegulationStore) -> RegulationIndex:
    return store  # checked by pyright


async def test_without_a_regulation_store_nothing_changes() -> None:
    knowledge = Knowledge([K("b", 0.1), K("a", 0.9)], [K("b", 0.4)])
    res = await Retriever(knowledge, FakeGateway()).search_detailed("q")
    assert [p.id for p in res.passages] == ["b", "a"]  # the index's own order is kept
    assert (res.top_similarity, res.fulltext_hits) == (0.4, 2)


async def test_both_indexes_are_merged_by_score() -> None:
    knowledge = Knowledge([K("k1", 0.5), K("k2", 0.1)], [K("k1", 0.6)])
    regulation = Regulation([R("r1", 0.8), R("r2", 0.2)], [R("r1", 0.9), R("r2", 0.3)])
    res = await Retriever(knowledge, FakeGateway(), regulation=regulation).search_detailed("q")
    # full text: r1 k1 r2 k2; vector: r1 k1 r2
    assert [p.id for p in res.passages] == ["r1", "k1", "r2", "k2"]
    assert res.top_similarity == 0.9
    assert res.fulltext_hits == 4


async def test_ties_break_by_id_and_each_list_is_limited() -> None:
    knowledge = Knowledge([K(f"k{n:02}", 0.5) for n in range(20)])
    regulation = Regulation([R("a", 0.5), R("z", 0.5)])
    res = await Retriever(knowledge, FakeGateway(), regulation=regulation).search_detailed("q", k=5)
    assert [p.id for p in res.passages] == ["a", "k00", "k01", "k02", "k03"]
    assert res.fulltext_hits == 20


async def test_filters_reach_the_regulation_store() -> None:
    regulation = Regulation()
    retriever = Retriever(Knowledge(), FakeGateway(), regulation=regulation)
    await retriever.search("q")
    assert regulation.calls == [{"as_of": None, "lob": None, "basis": None, "limit": 20}] * 2
    regulation.calls.clear()
    filters = Filters(
        as_of=date(2025, 3, 3),
        line_of_business=LineOfBusiness.health,
        temporal_basis=TemporalBasis.current,
    )
    await retriever.search_many(["q"], filters=filters)
    assert (
        regulation.calls
        == [{"as_of": date(2025, 3, 3), "lob": "health", "basis": "current", "limit": 20}] * 2
    )


async def test_source_type_and_language_filters() -> None:
    knowledge = Knowledge([K("k", 0.1)])
    regulation = Regulation([R("r", 0.9)])
    retriever = Retriever(knowledge, FakeGateway(), regulation=regulation)

    await retriever.search("q", filters=Filters(source_types=[SourceType.public_info]))
    assert regulation.calls == []

    out = await retriever.search("q", filters=Filters(source_types=[SourceType.regulation]))
    assert "r" in [p.id for p in out]

    out = await retriever.search("q", filters=Filters(language="hi"))
    assert "r" not in [p.id for p in out]


async def test_as_of_leaves_knowledge_passages_alone() -> None:
    assert Filters(as_of=date(2000, 1, 1)).matches(P("k"))


async def test_citation_fields_survive_the_merge() -> None:
    hit = R("r", 1.0, clause_ref="4.2", effective_from=date(2025, 1, 1), version="v2", page=3)
    out = await Retriever(Knowledge(), FakeGateway(), regulation=Regulation([hit])).search("q")
    assert (out[0].clause_ref, out[0].effective_from, out[0].version, out[0].page) == (
        "4.2",
        date(2025, 1, 1),
        "v2",
        3,
    )
