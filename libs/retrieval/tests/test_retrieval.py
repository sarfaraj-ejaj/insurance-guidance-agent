import asyncio
import logging

import pytest
from guidance_domain import LineOfBusiness, Passage, SourceType
from guidance_llm import FakeGateway, GatewayError
from guidance_retrieval import Filters, Hit, InMemoryIndex, Retriever, fuse

SECRET = "zebra-quokka-secret-query"


def P(pid: str, text: str, **kw: object) -> Passage:
    return Passage(
        id=pid,
        source_id="s",
        title="t",
        text=text,
        source_type=SourceType.public_info,
        **kw,  # type: ignore[arg-type]
    )


def hits(*ids: str) -> list[Hit]:
    return [Hit(P(i, i), 1.0) for i in ids]


def test_fusion_order_and_scores() -> None:
    out = fuse([hits("a", "b", "c"), hits("b", "a", "d")])
    # a and b tie on score (1/61+1/62); tie breaks by id
    assert [p.id for p in out] == ["a", "b", "c", "d"]
    assert out[0].score == pytest.approx(1 / 61 + 1 / 62)
    assert out[2].score == pytest.approx(1 / 63)
    # a doc in both lists beats one that tops only one list
    out = fuse([hits("x", "y"), hits("z", "y")])
    assert out[0].id == "y"


def test_fusion_dedupes_by_id() -> None:
    out = fuse([hits("a", "a", "b")])
    assert [p.id for p in out] == ["a", "b"]
    assert out[0].score == pytest.approx(1 / 61 + 1 / 62)


async def make() -> tuple[InMemoryIndex, FakeGateway]:
    gw = FakeGateway(dim=8)
    idx = InMemoryIndex()
    docs = [
        P("p1", "a deductible is the amount you pay first", line_of_business=LineOfBusiness.health),
        P(
            "p2",
            "cashless claim process at network hospital",
            line_of_business=LineOfBusiness.health,
        ),
        P("p3", "motor deductible for vehicle damage", line_of_business=LineOfBusiness.motor),
        P("p4", "waiting period explained", language="hi"),
    ]
    embs = await gw.embed([d.text for d in docs])
    for d, e in zip(docs, embs, strict=True):
        idx.add(d, e)
    return idx, gw


async def test_search_ranks_and_sets_score() -> None:
    idx, gw = await make()
    out = await Retriever(idx, gw).search("deductible amount", k=3)
    assert out[0].id == "p1"
    assert all(p.score is not None and p.score > 0 for p in out)
    assert len(out) <= 3
    assert len({p.id for p in out}) == len(out)


async def test_filters() -> None:
    idx, gw = await make()
    r = Retriever(idx, gw)
    out = await r.search("deductible", filters=Filters(line_of_business=LineOfBusiness.motor))
    assert {p.id for p in out} == {"p3"}
    out = await r.search("waiting period", filters=Filters(language="hi"))
    assert {p.id for p in out} == {"p4"}
    out = await r.search("deductible", filters=Filters(source_types=[SourceType.regulation]))
    assert out == []


async def test_empty_result() -> None:
    gw = FakeGateway()
    assert await Retriever(InMemoryIndex(), gw).search("anything") == []


async def test_fallback_when_embed_fails(caplog: pytest.LogCaptureFixture) -> None:
    idx, _ = await make()

    class Broken(FakeGateway):
        async def embed(self, texts: list[str]) -> list[list[float]]:
            raise GatewayError(f"boom {texts[0]}")

    with caplog.at_level(logging.DEBUG):
        out = await Retriever(idx, Broken()).search(f"deductible {SECRET}")
    assert {p.id for p in out} == {"p1", "p3"}
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert SECRET not in caplog.text


async def test_logs_never_contain_query(caplog: pytest.LogCaptureFixture) -> None:
    idx, gw = await make()
    with caplog.at_level(logging.DEBUG):
        await Retriever(idx, gw).search(f"deductible {SECRET}")
    assert SECRET not in caplog.text


async def test_concurrent_searches() -> None:
    started: set[str] = set()
    both = asyncio.Event()

    class Gate:
        async def _go(self, name: str) -> list[Hit]:
            started.add(name)
            if len(started) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 1)  # deadlocks if run sequentially
            return hits(name)

        async def fulltext(self, query: str, filters: Filters, limit: int) -> list[Hit]:
            return await self._go("ft")

        async def vector(self, embedding: list[float], filters: Filters, limit: int) -> list[Hit]:
            return await self._go("vec")

    out = await Retriever(Gate(), FakeGateway()).search("q")
    assert {p.id for p in out} == {"ft", "vec"}


async def test_reranker_applied_and_k_limit() -> None:
    idx, gw = await make()

    class Reverse:
        async def rerank(self, query: str, passages: list[Passage]) -> list[Passage]:
            return list(reversed(passages))

    plain = await Retriever(idx, gw).search("deductible claim", k=10)
    out = await Retriever(idx, gw, Reverse()).search("deductible claim", k=2)
    assert [p.id for p in out] == [p.id for p in reversed(plain)][:2]


async def test_search_detailed_exposes_raw_similarity() -> None:
    idx = InMemoryIndex()
    idx.add(P("a", "alpha beta"), [1.0, 0.0])
    idx.add(P("b", "gamma"), [0.0, 1.0])
    gw = FakeGateway()
    gw.embed = lambda texts: _embed([[0.6, 0.8]])  # type: ignore[method-assign,assignment]
    r = Retriever(idx, gw)
    res = await r.search_detailed("alpha", k=2)
    assert res.top_similarity == pytest.approx(0.8)
    assert res.fulltext_hits == 1
    assert [p.id for p in res.passages] == [p.id for p in await r.search("alpha", k=2)]


async def _embed(v: list[list[float]]) -> list[list[float]]:
    return v


async def test_search_detailed_no_vector_hits() -> None:
    res = await Retriever(InMemoryIndex(), FakeGateway()).search_detailed("x", k=0)
    assert res.passages == [] and res.top_similarity is None
