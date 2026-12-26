"""PgDocumentStore.page_text: one page of the caller's own document, in passage order."""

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


def test_page_text_returns_own_page_in_order_and_none_otherwise(app: Engine) -> None:
    docs, passages = PgDocumentStore(app), PgPrivatePassageStore(app)
    a, b = uid("a"), uid("b")

    async def go() -> None:
        doc = (await docs.create(a, doc_dict()))["id"]
        texts = [f"FAKE clause {i}" for i in range(12)]
        rows = [{"page": 1, "text": t} for t in texts]
        rows.append({"page": 2, "text": "FAKE page two"})
        rows.append({"page": None, "text": "FAKE pageless"})
        await passages.replace_document(a, doc, rows)

        assert await docs.page_text(a, doc, 1) == "\n\n".join(texts)
        assert await docs.page_text(a, doc, 2) == "FAKE page two"
        assert await docs.page_text(a, doc, 3) is None  # unknown page
        assert await docs.page_text(a, "no-such-doc", 1) is None  # missing document
        assert await docs.page_text(b, doc, 1) is None  # another user's document

        await docs.delete(a, doc)
        assert await docs.page_text(a, doc, 1) is None  # erased

    asyncio.run(go())
