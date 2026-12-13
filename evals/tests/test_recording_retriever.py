from dataclasses import dataclass

from guidance_domain import Passage, SourceType
from guidance_evals.systems import RecordingRetriever


def _p(pid: str) -> Passage:
    return Passage(id=pid, source_id="s", title="t", text="x", source_type=SourceType.public_info)


@dataclass
class _Detailed:
    passages: list[Passage]
    top_similarity: float | None = 0.9


class _Inner:
    async def search(self, query, *, filters=None, k=5):  # noqa: ANN001, ANN201
        return [_p("a")]

    async def search_detailed(self, query, *, filters=None, k=5):  # noqa: ANN001, ANN201
        return _Detailed([_p(f"p{i}") for i in range(k)])


async def test_later_probe_does_not_overwrite_the_main_lookup() -> None:
    rec = RecordingRetriever(_Inner())  # type: ignore[arg-type]
    await rec.search_detailed("rewritten", k=4)  # type: ignore[attr-defined]
    await rec.search_detailed("raw question", k=1)  # type: ignore[attr-defined]
    assert [p.id for p in rec.last] == ["p0", "p1", "p2", "p3"]


async def test_no_search_detailed_when_inner_lacks_it() -> None:
    class Plain:
        async def search(self, query, *, filters=None, k=5):  # noqa: ANN001, ANN201
            return [_p("a")]

    rec = RecordingRetriever(Plain())  # type: ignore[arg-type]
    assert not hasattr(rec, "search_detailed")
    await rec.search("q")
    assert [p.id for p in rec.last] == ["a"]
