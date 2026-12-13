from guidance_db.knowledge_store import KnowledgeFilters, KnowledgeHit, PgPassageStore
from guidance_domain import LineOfBusiness, SourceType
from guidance_orchestration import PgIndexAdapter
from guidance_orchestration.adapters import to_knowledge_filters
from guidance_retrieval import Filters

from .conftest import passage


def test_filter_conversion() -> None:
    f = Filters(LineOfBusiness.health, "en", [SourceType.public_info])
    k = to_knowledge_filters(f)
    assert k == KnowledgeFilters("health", "en", ["public_info"])
    assert to_knowledge_filters(Filters()) == KnowledgeFilters(None, None, None)


async def test_adapter_converts_both_ways(monkeypatch) -> None:  # noqa: ANN001
    seen: dict[str, object] = {}
    p = passage("a.b.1", "T", "text")

    async def fake_fulltext(self, query, filters, limit):  # noqa: ANN001, ANN202
        seen["ft"] = (query, filters, limit)
        return [KnowledgeHit(p, 0.5)]

    async def fake_vector(self, embedding, filters, limit):  # noqa: ANN001, ANN202
        seen["vec"] = (embedding, filters, limit)
        return [KnowledgeHit(p, 0.9)]

    monkeypatch.setattr(PgPassageStore, "fulltext", fake_fulltext)
    monkeypatch.setattr(PgPassageStore, "vector", fake_vector)
    adapter = PgIndexAdapter(engine=None)  # type: ignore[arg-type]
    f = Filters(line_of_business=LineOfBusiness.motor)
    ft = await adapter.fulltext("q", f, 3)
    vec = await adapter.vector([0.1], f, 4)
    assert (ft[0].passage, ft[0].rank_score) == (p, 0.5)
    assert (vec[0].passage, vec[0].rank_score) == (p, 0.9)
    assert seen["ft"] == ("q", KnowledgeFilters("motor", None, None), 3)
    assert seen["vec"] == ([0.1], KnowledgeFilters("motor", None, None), 4)
