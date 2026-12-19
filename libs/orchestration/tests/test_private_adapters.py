from guidance_domain import SourceType
from guidance_llm import FakeGateway
from guidance_orchestration.private_adapters import PgFieldsProvider, PgPrivateRetriever
from guidance_orchestration.private_passages import page_of, row_to_passage


def row(i: str, doc: str, page: int | None, score: float) -> dict:
    return {
        "id": i,
        "document_id": doc,
        "page": page,
        "heading": "H",
        "text": f"t {i}",
        "score": score,
    }


class Store:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def fulltext(self, user_id, query, limit):  # noqa: ANN001, ANN201
        self.calls.append(("fulltext", user_id))
        return [row("a", "d1", 2, 0.9), row("b", "d2", None, 0.5)]

    async def vector(self, user_id, embedding, limit):  # noqa: ANN001, ANN201
        self.calls.append(("vector", user_id))
        return [row("b", "d2", None, 0.8), row("a", "d1", 2, 0.7)]

    async def get_field_states(self, user_id, doc_id):  # noqa: ANN001, ANN201
        self.calls.append(("fields", user_id))
        state = {"name": "n", "read_value": "v", "read_by": "text_layer", "confidence": None}
        return [{**state, "action": None, "user_value": None, "version": 0, "page": 1}]


def test_row_to_passage_encodes_document_and_page() -> None:
    p = row_to_passage(row("a", "d1", 2, 0.9))
    assert p.source_id == "d1" and p.source_type is SourceType.user_policy
    assert page_of(p) == 2 and p.section == "page 2 / H"
    assert page_of(row_to_passage(row("b", "d2", None, 0.1))) is None


async def test_retriever_passes_user_id_and_fuses() -> None:
    store = Store()
    r = PgPrivateRetriever(store, FakeGateway())  # type: ignore[arg-type]
    out = await r.search("u1", "q", k=5)
    assert [p.id for p in out] == ["a", "b"] and out[0].score and out[0].score > 0.03
    assert store.calls == [("fulltext", "u1"), ("vector", "u1")]


async def test_retriever_filters_document_ids() -> None:
    r = PgPrivateRetriever(Store(), FakeGateway())  # type: ignore[arg-type]
    out = await r.search("u1", "q", document_ids=["d2"], k=5)
    assert [p.id for p in out] == ["b"]


async def test_fields_provider_passes_user_id() -> None:
    store = Store()
    rows = await PgFieldsProvider(store).get_fields("u9", "d1")  # type: ignore[arg-type]
    assert rows[0]["name"] == "n" and rows[0]["value"] == "v"
    assert store.calls == [("fields", "u9")]
