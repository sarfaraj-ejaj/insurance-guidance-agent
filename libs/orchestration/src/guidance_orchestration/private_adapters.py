"""Postgres wiring for the PRIVATE flow. Kept apart from ``adapters`` so the public path never
imports private-data code (see the ``public-api-no-private-data`` import contract).

``user_id`` is always an explicit argument that ends up in ``session_scope(user_id)``: row level
security is the real guard, filtering by ``document_ids`` only narrows within the user's rows.
"""

from collections.abc import Sequence
from typing import Any

from guidance_db.document_store import PgDocumentStore, PgPrivatePassageStore
from guidance_domain import Passage
from guidance_llm import ModelGateway
from guidance_retrieval import Hit, fuse

from guidance_orchestration.private_passages import row_to_passage

CANDIDATES = 20


class PgPrivateRetriever:
    """Hybrid (full text + vector, rank fusion) search over ONE user's private passages."""

    def __init__(self, store: PgPrivatePassageStore, gateway: ModelGateway) -> None:
        self._store = store
        self._gateway = gateway

    async def search(
        self, user_id: str, query: str, *, document_ids: Sequence[str] | None = None, k: int = 5
    ) -> list[Passage]:
        if k <= 0:
            return []
        text_rows = await self._store.fulltext(user_id, query, CANDIDATES)
        try:
            embedding = (await self._gateway.embed([query]))[0]
            vec_rows = await self._store.vector(user_id, embedding, CANDIDATES)
        except Exception:  # embedding down: full text only, like the public retriever
            vec_rows = []
        allowed = None if document_ids is None else set(document_ids)

        def hits(rows: list[dict[str, Any]]) -> list[Hit]:
            out = [Hit(row_to_passage(r), float(r.get("score") or 0.0)) for r in rows]
            return [h for h in out if allowed is None or h.passage.source_id in allowed]

        return fuse([hits(text_rows), hits(vec_rows)])[:k]


class PgFieldsProvider:
    def __init__(self, store: PgDocumentStore) -> None:
        self._store = store

    async def get_fields(self, user_id: str, document_id: str) -> list[dict[str, Any]]:
        return await self._store.get_fields(user_id, document_id)
