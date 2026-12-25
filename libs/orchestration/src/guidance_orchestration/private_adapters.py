"""Postgres wiring for the PRIVATE flow. Kept apart from ``adapters`` so the public path never
imports private-data code (see the ``public-api-no-private-data`` import contract).

``user_id`` is always an explicit argument that ends up in ``session_scope(user_id)``: row level
security is the real guard, filtering by ``document_ids`` only narrows within the user's rows.
"""

from collections.abc import Sequence
from typing import Any

from guidance_db.document_store import PgDocumentStore, PgPrivatePassageStore
from guidance_domain import FieldAction, FieldState, PageQuality, Passage
from guidance_llm import ModelGateway
from guidance_retrieval import Hit, fuse

from guidance_orchestration.cache import EmbeddingCache
from guidance_orchestration.private_passages import row_to_passage

CANDIDATES = 20


class PgPrivateRetriever:
    """Hybrid (full text + vector, rank fusion) search over ONE user's private passages."""

    def __init__(
        self,
        store: PgPrivatePassageStore,
        gateway: ModelGateway,
        embedding_cache: EmbeddingCache | None = None,
    ) -> None:
        self._store = store
        self._gateway = gateway
        self._cache = embedding_cache  # query text -> vector; process memory only (D8)

    async def search(
        self, user_id: str, query: str, *, document_ids: Sequence[str] | None = None, k: int = 5
    ) -> list[Passage]:
        if k <= 0:
            return []
        return (await self._search(user_id, [query], document_ids, k))[0]

    async def search_many(
        self,
        user_id: str,
        queries: Sequence[str],
        *,
        document_ids: Sequence[str] | None = None,
        k: int = 5,
    ) -> list[list[Passage]]:
        """``search`` for each query, with ONE embedding call for all of them (in query order)."""
        if k <= 0:
            return [[] for _ in queries]
        return await self._search(user_id, list(queries), document_ids, k)

    async def _embed(self, queries: list[str]) -> list[list[float] | None]:
        """One vector per query (None when embedding is down), asking the model only for misses."""
        out: list[list[float] | None] = [
            self._cache.get(q) if self._cache is not None else None for q in queries
        ]
        missing = [i for i, v in enumerate(out) if v is None]
        if not missing:
            return out
        try:
            fresh = await self._gateway.embed([queries[i] for i in missing])
        except Exception:  # embedding down: full text only, like the public retriever
            return out
        if len(fresh) != len(missing):
            return out
        for i, vec in zip(missing, fresh, strict=True):
            out[i] = vec
            if self._cache is not None:
                self._cache.put(queries[i], vec)
        return out

    async def _search(
        self, user_id: str, queries: list[str], document_ids: Sequence[str] | None, k: int
    ) -> list[list[Passage]]:
        embeddings = await self._embed(queries)
        allowed = None if document_ids is None else set(document_ids)

        def hits(rows: list[dict[str, Any]]) -> list[Hit]:
            out = [Hit(row_to_passage(r), float(r.get("score") or 0.0)) for r in rows]
            return [h for h in out if allowed is None or h.passage.source_id in allowed]

        results: list[list[Passage]] = []
        for query, embedding in zip(queries, embeddings, strict=True):
            text_rows = await self._store.fulltext(user_id, query, CANDIDATES)
            try:
                vec_rows = (
                    []
                    if embedding is None
                    else await self._store.vector(user_id, embedding, CANDIDATES)
                )
            except Exception:  # vector search down: full text only
                vec_rows = []
            results.append(fuse([hits(text_rows), hits(vec_rows)])[:k])
        return results


class PgFieldsProvider:
    def __init__(self, store: PgDocumentStore) -> None:
        self._store = store

    async def get_fields(self, user_id: str, document_id: str) -> list[dict[str, Any]]:
        """Usable values only (Slice 6, D5). ``value`` is None for an unconfirmed scan reading;
        ``needs_confirmation`` says to ask, ``from_user`` that the user gave the value."""
        out: list[dict[str, Any]] = []
        for row in await self._store.get_field_states(user_id, document_id):
            state = FieldState.model_validate({k: row.get(k) for k in FieldState.model_fields})
            out.append(
                {
                    "name": state.name,
                    "value": state.usable_value,
                    "page": row.get("page"),
                    "quote": row.get("quote"),
                    "needs_confirmation": state.needs_confirmation,
                    "from_user": state.action in (FieldAction.confirmed, FieldAction.corrected),
                }
            )
        return out

    async def has_unreadable_pages(self, user_id: str, document_id: str) -> bool:
        pages = await self._store.get_pages(user_id, document_id)
        return any(p.get("quality") == PageQuality.unreadable for p in pages)
