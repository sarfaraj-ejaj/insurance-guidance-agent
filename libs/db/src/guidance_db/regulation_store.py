"""Read-only search of published regulatory text (``regulation_passage``, migration 0008).

Works with the ``guidance_public`` or ``guidance_app`` engine. Row level security hides withdrawn
rows from both, and neither can write. Only the reviewed, published copy is read here; the staging
tables are not reachable.

Dates: a document with ``temporal_basis = 'event_date'`` is searched as of ``as_of`` (None means
today, in India); a ``current`` document is always searched as of today (Slice 9, D5). Intervals are
``[effective_from, effective_to)``. A date no version covers returns nothing.
"""

import asyncio
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from guidance_domain import Passage
from sqlalchemy import Engine, text

from guidance_db.knowledge_store import KnowledgeHit, vector_literal

_TODAY = "(now() AT TIME ZONE 'Asia/Kolkata')::date"
_AS_OF = (
    "(CASE WHEN temporal_basis = 'current' THEN "  # noqa: S608 (fixed fragments only)
    f"{_TODAY} ELSE COALESCE(CAST(:as_of AS date), {_TODAY}) END)"
)
_IN_FORCE = (
    f"withdrawn_at IS NULL AND effective_from <= {_AS_OF} "
    f"AND (effective_to IS NULL OR effective_to > {_AS_OF})"
)
_COLUMNS = (
    "passage_id, document_id, version_id, title, publisher, line_of_business, reference_no, "
    "issued_on, effective_from, effective_to, language, source_url, clause_ref, page, heading, "
    "text, text_source, quality"
)
# One passage per clause; text that has no clause number stays separate.
_ONE_PER_CLAUSE = "DISTINCT ON (document_id, COALESCE(clause_ref, passage_id))"
_GROUP_ORDER = "ORDER BY document_id, COALESCE(clause_ref, passage_id), score DESC, passage_id"


def _passage(row: Mapping[Any, Any], score: float | None) -> Passage:
    return Passage(
        id=row["passage_id"],
        source_id=row["document_id"],
        title=row["title"],
        section=row["heading"],
        text=row["text"],
        version=row["version_id"],
        language=row["language"],
        line_of_business=row["line_of_business"],
        source_type="regulation",  # type: ignore[arg-type]
        score=score,
        text_source=row["text_source"],
        quality=row["quality"],
        page=row["page"],
        publisher=row["publisher"],
        reference_no=row["reference_no"],
        issued_on=row["issued_on"],
        effective_from=row["effective_from"],
        effective_to=row["effective_to"],
        clause_ref=row["clause_ref"],
        source_url=row["source_url"],
    )


def _filters(
    as_of: date | None, line_of_business: str | None, temporal_basis: str | None
) -> tuple[str, dict[str, Any]]:
    clauses = [_IN_FORCE]
    params: dict[str, Any] = {"as_of": as_of}
    if line_of_business is not None:  # a document with no line of business applies to all
        clauses.append("(line_of_business IS NULL OR line_of_business = :lob)")
        params["lob"] = str(line_of_business)
    if temporal_basis is not None:
        clauses.append("temporal_basis = :basis")
        params["basis"] = str(temporal_basis)
    return " AND ".join(clauses), params


class PgRegulationStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _rows(self, sql: str, params: Mapping[str, Any]) -> list[Mapping[Any, Any]]:
        with self._engine.connect() as conn:
            # RLS and dates filter after the HNSW scan: keep scanning until enough rows match.
            conn.execute(text("SELECT set_config('hnsw.iterative_scan', 'relaxed_order', true)"))
            return list(conn.execute(text(sql), params).mappings().all())

    async def _search(self, sql: str, params: Mapping[str, Any]) -> list[KnowledgeHit]:
        rows = await asyncio.to_thread(self._rows, sql, params)
        return [
            KnowledgeHit(passage=_passage(r, float(r["score"])), rank_score=float(r["score"]))
            for r in rows
        ]

    async def fulltext(
        self,
        query: str,
        *,
        as_of: date | None,
        limit: int,
        line_of_business: str | None = None,
        temporal_basis: str | None = None,
    ) -> list[KnowledgeHit]:
        where, params = _filters(as_of, line_of_business, temporal_basis)
        sql = (
            f"SELECT * FROM (SELECT {_ONE_PER_CLAUSE} {_COLUMNS}, "  # noqa: S608
            "ts_rank_cd(tsv, q)::float8 AS score "
            "FROM regulation_passage, websearch_to_tsquery('english', :query) AS q "
            f"WHERE tsv @@ q AND {where} {_GROUP_ORDER}) t "
            "ORDER BY score DESC, passage_id LIMIT :limit"
        )
        return await self._search(sql, params | {"query": query, "limit": limit})

    async def vector(
        self,
        embedding: Sequence[float],
        *,
        as_of: date | None,
        limit: int,
        line_of_business: str | None = None,
        temporal_basis: str | None = None,
    ) -> list[KnowledgeHit]:
        where, params = _filters(as_of, line_of_business, temporal_basis)
        sql = (
            f"SELECT * FROM (SELECT {_ONE_PER_CLAUSE} {_COLUMNS}, "  # noqa: S608
            "(1 - (embedding <=> CAST(:emb AS vector)))::float8 AS score "
            f"FROM regulation_passage WHERE embedding IS NOT NULL AND {where} {_GROUP_ORDER}) t "
            "ORDER BY score DESC, passage_id LIMIT :limit"
        )
        return await self._search(sql, params | {"emb": vector_literal(embedding), "limit": limit})

    async def get(self, passage_id: str, version_id: str) -> Passage | None:
        """A published passage whatever its dates; None if unknown or withdrawn."""
        rows = await asyncio.to_thread(
            self._rows,
            f"SELECT {_COLUMNS} FROM regulation_passage "  # noqa: S608
            "WHERE passage_id = :p AND version_id = :v AND withdrawn_at IS NULL",
            {"p": passage_id, "v": version_id},
        )
        return _passage(rows[0], None) if rows else None

    async def current_versions(self, document_ids: Sequence[str]) -> dict[str, str]:
        """``document_id -> version_id`` in force today; documents with none are absent."""
        rows = await asyncio.to_thread(
            self._rows,
            "SELECT DISTINCT document_id, version_id FROM regulation_passage "  # noqa: S608
            "WHERE document_id = ANY(CAST(:d AS text[])) AND withdrawn_at IS NULL "
            f"AND effective_from <= {_TODAY} "
            f"AND (effective_to IS NULL OR effective_to > {_TODAY})",
            {"d": list(document_ids)},
        )
        return {r["document_id"]: r["version_id"] for r in rows}

    async def withdrawn_versions(self, version_ids: Sequence[str]) -> set[str]:
        """Which of these were published and are now withdrawn."""
        rows = await asyncio.to_thread(
            self._rows,
            "SELECT v AS version_id FROM library_withdrawn_versions(CAST(:v AS text[])) AS v",
            {"v": list(version_ids)},
        )
        return {r["version_id"] for r in rows}
