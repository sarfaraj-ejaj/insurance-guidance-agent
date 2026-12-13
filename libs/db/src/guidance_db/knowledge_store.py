"""Public knowledge passages in Postgres: upsert, delete and hybrid search.

The engine is synchronous (like ``session.py``); the async methods run the blocking
calls in a worker thread so they fit an async ``PassageIndex``. Search returns the
PARENT text: child matches of one parent collapse to the best-scoring child.
"""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from guidance_domain import Passage
from sqlalchemy import Engine, text

from guidance_db.session import make_engine
from guidance_db.urls import get_public_database_url

_COLUMNS = (
    "id",
    "parent_id",
    "source_id",
    "title",
    "section",
    "version",
    "language",
    "line_of_business",
    "source_type",
    "text",
    "parent_text",
    "content_hash",
    "embedding",
    "status",
)
_REQUIRED = ("id", "parent_id", "source_id", "title", "source_type", "text", "parent_text")
_DEFAULTS: dict[str, Any] = {"language": "en", "status": "synthetic"}


@dataclass(frozen=True)
class KnowledgeFilters:
    line_of_business: str | None = None
    language: str | None = None
    source_types: Sequence[str] | None = None


@dataclass(frozen=True)
class KnowledgeHit:
    passage: Passage
    rank_score: float = field(default=0.0)


def public_engine(url: str | None = None) -> Engine:
    """Engine for the read-only ``guidance_public`` role."""
    return make_engine(url or get_public_database_url())


def vector_literal(embedding: Sequence[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in embedding) + "]"


def _where(filters: KnowledgeFilters | None) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if filters is not None:
        if filters.line_of_business is not None:
            clauses.append("AND line_of_business = :lob")
            params["lob"] = str(filters.line_of_business)
        if filters.language is not None:
            clauses.append("AND language = :language")
            params["language"] = filters.language
        if filters.source_types is not None:
            clauses.append("AND source_type = ANY(CAST(:source_types AS text[]))")
            params["source_types"] = [str(s) for s in filters.source_types]
    return " ".join(clauses), params


_OUTER = "ORDER BY score DESC, id LIMIT :limit"
_SELECT = (
    "SELECT DISTINCT ON (parent_id) parent_id AS id, source_id, title, section, version, "
    "language, line_of_business, source_type, parent_text AS text, "
)


def build_fulltext_sql(filters: KnowledgeFilters | None) -> tuple[str, dict[str, Any]]:
    where, params = _where(filters)
    sql = (
        "SELECT * FROM (" + _SELECT + "ts_rank_cd(tsv, q)::float8 AS score "  # noqa: S608 (fixed fragments; values are bound)
        "FROM knowledge_passage, websearch_to_tsquery('english', :query) AS q "
        f"WHERE tsv @@ q {where} ORDER BY parent_id, score DESC, id"
        f") t {_OUTER}"
    )
    return sql, params


def build_vector_sql(filters: KnowledgeFilters | None) -> tuple[str, dict[str, Any]]:
    where, params = _where(filters)
    sql = (
        "SELECT * FROM (" + _SELECT + "(1 - (embedding <=> CAST(:emb AS vector)))::float8 AS score "  # noqa: S608
        f"FROM knowledge_passage WHERE embedding IS NOT NULL {where} "
        "ORDER BY parent_id, score DESC, id"
        f") t {_OUTER}"
    )
    return sql, params


def _hit(row: Mapping[Any, Any]) -> KnowledgeHit:
    score = float(row["score"])
    passage = Passage(
        id=row["id"],
        source_id=row["source_id"],
        title=row["title"],
        section=row["section"],
        text=row["text"],
        version=row["version"],
        language=row["language"],
        line_of_business=row["line_of_business"],
        source_type=row["source_type"],
        score=score,
    )
    return KnowledgeHit(passage=passage, rank_score=score)


def _normalise(row: Any) -> dict[str, Any]:
    get = row.get if isinstance(row, Mapping) else lambda k, d=None: getattr(row, k, d)
    out: dict[str, Any] = {}
    for col in _COLUMNS:
        value = get(col, None)
        if value is None:
            value = _DEFAULTS.get(col)
        out[col] = value
    for col in _REQUIRED:
        if out[col] is None:
            raise ValueError(f"knowledge row is missing {col!r}")
    if out["content_hash"] is None:
        raise ValueError("knowledge row is missing 'content_hash'")
    emb = out["embedding"]
    out["embedding"] = None if emb is None else vector_literal(emb)
    for col in ("line_of_business", "source_type"):
        if out[col] is not None:
            out[col] = str(out[col])
    return out


_UPSERT = text(
    "INSERT INTO knowledge_passage ("  # noqa: S608
    + ", ".join(_COLUMNS)
    + ") VALUES ("
    + ", ".join("CAST(:embedding AS vector)" if c == "embedding" else f":{c}" for c in _COLUMNS)
    + ") ON CONFLICT (id) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in _COLUMNS if c != "id")
)


class PgPassageStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _upsert(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            with self._engine.begin() as conn:
                conn.execute(_UPSERT, rows)

    def _delete_source(self, source_id: str) -> int:
        with self._engine.begin() as conn:
            res = conn.execute(
                text("DELETE FROM knowledge_passage WHERE source_id = :s"), {"s": source_id}
            )
            return res.rowcount

    def _search(self, sql: str, params: dict[str, Any]) -> list[KnowledgeHit]:
        with self._engine.connect() as conn:
            rows = conn.execute(text(sql), params).mappings().all()
        return [_hit(r) for r in rows]

    def _content_hashes(self, source_id: str) -> dict[str, str]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, content_hash FROM knowledge_passage WHERE source_id = :s"),
                {"s": source_id},
            ).all()
        return {r[0]: r[1] for r in rows}

    async def content_hashes(self, source_id: str) -> dict[str, str]:
        """Map child id to content_hash for one source (empty if unknown)."""
        return await asyncio.to_thread(self._content_hashes, source_id)

    async def upsert(self, rows: Sequence[Any]) -> None:
        """Insert or update child rows by id (dicts or objects with the table's columns)."""
        data = [_normalise(r) for r in rows]
        await asyncio.to_thread(self._upsert, data)

    async def delete_source(self, source_id: str) -> int:
        """Delete every row of a source; returns the number of rows removed."""
        return await asyncio.to_thread(self._delete_source, source_id)

    async def fulltext(
        self, query: str, filters: KnowledgeFilters | None, limit: int
    ) -> list[KnowledgeHit]:
        sql, params = build_fulltext_sql(filters)
        params |= {"query": query, "limit": limit}
        return await asyncio.to_thread(self._search, sql, params)

    async def vector(
        self, embedding: list[float], filters: KnowledgeFilters | None, limit: int
    ) -> list[KnowledgeHit]:
        sql, params = build_vector_sql(filters)
        params |= {"emb": vector_literal(embedding), "limit": limit}
        return await asyncio.to_thread(self._search, sql, params)
