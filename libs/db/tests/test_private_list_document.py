"""PgPrivatePassageStore.list_document: every passage of the caller's own document, in order."""

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from guidance_db.document_store import PgDocumentStore, PgPrivatePassageStore
from guidance_db.session import make_engine
from sqlalchemy import Engine

pytestmark = pytest.mark.db


@pytest.fixture(scope="module")
def app(migrated_db: tuple[str, str]) -> Iterator[Engine]:
    engine = make_engine(migrated_db[1])
    yield engine
    engine.dispose()


def uid(prefix: str = "u") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def doc_dict() -> dict[str, Any]:
    return {
        "kind": "policy", "content_type": "application/pdf", "size_bytes": 10,
        "page_count": 2, "sha256": "ab" * 32, "blob_key": "ab" * 32,
    }  # fmt: skip


def test_list_document_returns_every_passage_of_that_document_in_order(app: Engine) -> None:
    docs, passages = PgDocumentStore(app), PgPrivatePassageStore(app)
    a = uid("a")

    async def go() -> None:
        doc = (await docs.create(a, doc_dict()))["id"]
        other = (await docs.create(a, doc_dict()))["id"]
        empty = (await docs.create(a, doc_dict()))["id"]
        texts = [f"FAKE clause {i}" for i in range(60)]  # more than any search limit
        rows: list[dict[str, Any]] = [{"page": 1, "text": t} for t in texts]
        rows.append(
            {"text": "FAKE scanned", "heading": "H", "text_source": "ocr", "quality": "poor"}
        )
        await passages.replace_document(a, doc, rows)
        await passages.replace_document(a, other, [{"text": "FAKE other document"}])

        got = await passages.list_document(a, doc)
        assert [r["text"] for r in got] == [*texts, "FAKE scanned"]
        assert {r["document_id"] for r in got} == {doc}
        assert got[0]["page"] == 1 and got[0]["text_source"] == "text_layer"
        last = got[-1]
        assert last == {
            "id": last["id"], "document_id": doc, "page": None, "heading": "H",
            "text": "FAKE scanned", "text_source": "ocr", "quality": "poor",
        }  # fmt: skip
        assert await passages.list_document(a, empty) == []
        assert await passages.list_document(a, "no-such-doc") == []

        await docs.delete(a, doc)
        assert await passages.list_document(a, doc) == []  # erased

    asyncio.run(go())


def test_list_document_never_returns_another_users_passages(app: Engine) -> None:
    docs, passages = PgDocumentStore(app), PgPrivatePassageStore(app)
    a, b = uid("a"), uid("b")

    async def go() -> None:
        da = (await docs.create(a, doc_dict()))["id"]
        db_ = (await docs.create(b, doc_dict()))["id"]
        await passages.replace_document(a, da, [{"text": "FAKE clause of A"}])
        await passages.replace_document(b, db_, [{"text": "FAKE clause of B"}])

        assert await passages.list_document(a, db_) == []
        assert await passages.list_document(b, da) == []
        assert await passages.list_document(uid("c"), da) == []
        assert await passages.list_document("", da) == []
        assert [r["text"] for r in await passages.list_document(b, db_)] == ["FAKE clause of B"]

    asyncio.run(go())
